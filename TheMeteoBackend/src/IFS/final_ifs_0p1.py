#!/usr/bin/env python3
"""
Assembleur final IFS Short 0.1° (-12h a +60h UTC) :
  1. Lit data_3h.npy (sortie de download_and_run_parse_ifs_0p1.py) en mmap
  2. Interpole 3h -> 1h en Python par tranches de points (faible RAM)
  3. Comble les heures passees [-12h .. run[ via data/ifs_short_0p1_history.tar.zst
  4. Serialise en Protobuf 3 via le serialiseur C universel (serialize_short_term_buf)
  5. Genere ifs_short_term_0p1_metadata.json (avec descripteur + formule maillage variable)
"""

import argparse
import gc
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "TheMeteoBackend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.c_bridge import (
    SHORT_TERM_POINT_DTYPE,
    TM_LAYOUT_STEP_POINTS,
    interpolate_short_term_3h_to_1h,
    serialize_short_term_buf,
)
from src.c_bridge.serializer import downscale_bin_by_index_map
from src.c_bridge.short_term import (
    pack_short_history_c,
    unpack_short_history_c,
)
from src.proto.themeteo_pb2 import ShortTermPointPayload
from src.utils.ram_storage import get_ram_path
from src.utils.short_term_history import (
    COMPACT_HISTORY_DTYPE,
    cleanup_history_temp_dir,
    fill_past_hours_from_history,
    load_short_term_history,
    save_short_term_history,
)
from src.utils.variable_mesh_0p1 import (
    build_0p25_to_0p1_index_map,
    build_grid_to_0p1_index_map,
    build_metadata_mesh_descriptor,
    load_or_build_variable_mesh_0p1,
    lookup_point_index,
)

TARGET_WINDOW_HOURS = 72
HISTORY_MODEL_NAME = "ifs_short_0p1"
CHUNK_POINTS = 16_384


def _find_latest_parsed_run(parsed_root: Path) -> Path:
    candidates = [
        d for d in sorted(parsed_root.iterdir(), reverse=True)
        if d.is_dir() and (d / "data_3h.npy").exists() and (d / "metadata.json").exists()
    ]
    if not candidates:
        raise FileNotFoundError(f"Aucun run parse IFS 0.1° trouve dans {parsed_root}")
    return candidates[0]


def _interpolate_3h_to_1h_chunk(
    raw_chunk: np.ndarray,
    steps: List[int],
    start_hour_idx: int,
    run_hour: int,
    dst_72: np.ndarray,
) -> None:
    """
    Interpole une tranche (n_steps_3h, chunk_pts) vers dst_72[start_hour_idx:72, chunk_pts].
    """
    n_steps_3h, chunk_pts = raw_chunk.shape
    lat_arr = raw_chunk[0]["latitude"]
    lon_arr = raw_chunk[0]["longitude"]
    max_step_h = steps[-1]

    for h_win in range(start_hour_idx, TARGET_WINDOW_HOURS):
        hour_rel_00z = h_win - 12
        forecast_h = hour_rel_00z - run_hour
        if forecast_h <= 0:
            s0 = 0
            s1 = 0
            alpha = 0.0
        elif forecast_h >= max_step_h:
            s0 = n_steps_3h - 1
            s1 = n_steps_3h - 1
            alpha = 0.0
        else:
            s0 = forecast_h // 3
            s1 = min(s0 + 1, n_steps_3h - 1)
            alpha = (forecast_h - s0 * 3) / 3.0

        tgt = dst_72[h_win]
        tgt["latitude"] = lat_arr
        tgt["longitude"] = lon_arr
        tgt["valid_point"] = True

        if alpha == 0.0 or s0 == s1:
            tgt[:] = raw_chunk[s0]
            continue

        p0 = raw_chunk[s0]
        p1 = raw_chunk[s1]
        w0_lin = 1.0 - alpha
        w1_lin = alpha

        for f in (
            "temperature",
            "apparent_temperature",
            "pressure",
            "wind_gust_speed",
            "probability_of_precip",
            "probability_of_thunderstorm",
        ):
            tgt[f] = w0_lin * p0[f] + w1_lin * p1[f]

        for f in (
            "relative_humidity",
            "total_cloud_cover",
            "low_cloud_cover",
            "medium_cloud_cover",
            "high_cloud_cover",
        ):
            tgt[f] = np.clip(w0_lin * p0[f] + w1_lin * p1[f], 0.0, 100.0)

        # Interpolation vectorielle du vent (u, v)
        ws0 = np.maximum(0.0, p0["wind_speed"])
        ws1 = np.maximum(0.0, p1["wind_speed"])
        rad0 = np.deg2rad(p0["wind_direction"])
        rad1 = np.deg2rad(p1["wind_direction"])
        u = w0_lin * (-ws0 * np.sin(rad0)) + w1_lin * (-ws1 * np.sin(rad1))
        v = w0_lin * (-ws0 * np.cos(rad0)) + w1_lin * (-ws1 * np.cos(rad1))
        tgt["wind_speed"] = np.hypot(u, v)
        tgt["wind_direction"] = (np.rad2deg(np.arctan2(-u, -v)) + 360.0) % 360.0

        # Precipitations & WMO : plus proche / continuites
        nearest = p0 if alpha < 0.5 else p1
        tgt["wmo_int"] = nearest["wmo_int"]
        tgt["total_precipitation"] = w0_lin * p0["total_precipitation"] + w1_lin * p1["total_precipitation"]
        tgt["precipitation_q90"] = w0_lin * p0["precipitation_q90"] + w1_lin * p1["precipitation_q90"]
        tgt["precipitation_cond"] = w0_lin * p0["precipitation_cond"] + w1_lin * p1["precipitation_cond"]
        tgt["snow_precipitation"] = w0_lin * p0["snow_precipitation"] + w1_lin * p1["snow_precipitation"]

        # Coherence brouillard (45 / 48) avec la temperature interpolee
        is_fog = (tgt["wmo_int"] == 45) | (tgt["wmo_int"] == 48)
        if np.any(is_fog):
            tgt["wmo_int"][is_fog] = np.where(tgt["temperature"][is_fog] <= 0.0, 48, 45)


def downscale_ifs_short_0p1_to_0p25(
    src_bin: Path,
    src_meta: Dict[str, Any],
    output_bin_0p25: Path,
    output_meta_0p25: Path,
    n_threads: int = 0,
) -> Dict[str, Any]:
    """Downscale ifs_short_term_0p1.bin -> ifs_short_term.bin (721x1440 0.25°) en C OpenMP."""
    n_lat, n_lon = 721, 1440
    total_0p25 = n_lat * n_lon
    pt_size = int(src_meta["point_byte_size"])
    src_n_points = int(src_meta["total_points"])

    mesh = load_or_build_variable_mesh_0p1()
    idx_map = build_0p25_to_0p1_index_map(
        mesh["tile_mask"], mesh["tile_offsets"], n_lat=n_lat, n_lon=n_lon
    )

    t0 = time.perf_counter()
    res = downscale_bin_by_index_map(
        src_bin_path=src_bin,
        dst_bin_path=output_bin_0p25,
        src_n_points=src_n_points,
        point_byte_size=pt_size,
        dst_to_src_idx=idx_map,
        n_lat=n_lat,
        n_lon=n_lon,
        lat_max=90.0,
        lon_min=-180.0,
        grid_step_deg=0.25,
        overwrite_lat_lon=True,
        n_threads=n_threads,
    )
    dt_s = time.perf_counter() - t0

    meta_0p25: Dict[str, Any] = {
        "format": "themeteo_binary_v1",
        "model": "ifs_short",
        "domain": "global",
        "point_byte_size": pt_size,
        "total_file_size_bytes": total_0p25 * pt_size,
        "spatial_shape": [n_lat, n_lon],
        "bounds": {
            "lat_max": 90.0,
            "lat_min": -90.0,
            "lon_min": -180.0,
            "lon_max": 179.75,
            "resolution": 0.25,
            "latitude_resolution": 0.25,
        },
        "reference_00z_timestamp_utc": int(src_meta["reference_00z_timestamp_utc"]),
        "reference_00z_datetime_utc": src_meta["reference_00z_datetime_utc"],
        "latest_run_datetime_utc": src_meta["latest_run_datetime_utc"],
        "window_hours": int(src_meta["window_hours"]),
        "window_offset_utc": int(src_meta["window_offset_utc"]),
        "n_steps": int(src_meta["n_steps"]),
        "base_timestamp_utc": int(src_meta["base_timestamp_utc"]),
        "base_datetime_utc": src_meta["base_datetime_utc"],
    }
    output_meta_0p25 = Path(output_meta_0p25)
    output_meta_0p25.parent.mkdir(parents=True, exist_ok=True)
    with open(output_meta_0p25, "w", encoding="utf-8") as f:
        json.dump(meta_0p25, f, indent=2, ensure_ascii=False)

    # Validation Protobuf rapide sur Paris (48.75N, 2.25E -> y=165, x=729)
    paris_0p25_idx = 165 * n_lon + 729
    with open(output_bin_0p25, "rb") as f_chk:
        f_chk.seek(paris_0p25_idx * pt_size)
        pb = ShortTermPointPayload.FromString(f_chk.read(pt_size))
    assert len(pb.steps) == TARGET_WINDOW_HOURS
    assert abs(pb.latitude - 48.75) < 0.01 and abs(pb.longitude - 2.25) < 0.01

    print(
        f"  ✓ Downscale IFS Short 0.1° -> 0.25° ({total_0p25:,} pts, "
        f"{(total_0p25 * pt_size) / (1024**3):.2f} Go) en {dt_s:.2f}s -> {output_bin_0p25}",
        flush=True,
    )
    return {
        "output_bin": str(output_bin_0p25),
        "output_meta": str(output_meta_0p25),
        "total_bytes": int(res["total_bytes"]),
        "elapsed_s": dt_s,
    }


def save_ifs_0p1_arome_completion_cache(
    raw_3h: np.ndarray,
    steps: List[int],
    run_dt: datetime,
    data_dir: Path,
    use_variable_mesh: bool = True,
) -> Path:
    """
    Sauvegarde un cache non compresse (~86 Mo) du domaine AROME (55.4..37.5N, -12.0..16.0E)
    depuis data_3h.npy pour completer instantanement la fin d'AROME jusqu'a +60h UTC.
    """
    t0 = time.perf_counter()
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    out_path = data_dir / "ifs_0p1_arome_completion.npz"

    lats = np.round(55.4 - np.arange(180, dtype=np.float64) * 0.1, 2)
    lons = np.round(-12.0 + np.arange(281, dtype=np.float64) * 0.1, 2)

    if use_variable_mesh:
        mesh = load_or_build_variable_mesh_0p1()
        idx_2d = build_grid_to_0p1_index_map(
            mesh["tile_mask"], mesh["tile_offsets"], lats_1d=lats, lons_1d=lons
        )
        crop_3h = np.ascontiguousarray(raw_3h[:, idx_2d])
    else:
        y_idx = np.clip(np.round((90.0 - lats) * 10.0).astype(np.int32), 0, 1800)
        x_idx = np.mod(np.round((lons + 180.0) * 10.0).astype(np.int32), 3600)
        flat_idx = (y_idx[:, None] * 3600 + x_idx[None, :])
        crop_3h = np.ascontiguousarray(raw_3h[:, flat_idx])

    step_timestamps_utc = np.array(
        [int(run_dt.timestamp()) + int(s) * 3600 for s in steps], dtype=np.int64
    )

    tmp_path = out_path.with_name(f".{out_path.stem}.tmp.{os.getpid()}.npz")
    try:
        np.savez(
            tmp_path,
            data_3h=crop_3h,
            lats=lats.astype(np.float32),
            lons=lons.astype(np.float32),
            step_timestamps_utc=step_timestamps_utc,
        )
        os.replace(tmp_path, out_path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

    dt_s = time.perf_counter() - t0
    sz_mb = out_path.stat().st_size / (1024 * 1024)
    print(
        f"  ✓ Cache completion AROME exporte ({sz_mb:.1f} Mo) en {dt_s:.2f}s -> {out_path}",
        flush=True,
    )
    return out_path


def create_final_ifs_0p1_bin(
    parsed_root: Optional[Path] = None,
    output_bin: Optional[Path] = None,
    output_meta: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    n_threads: int = 0,
    output_bin_0p25: Optional[Path] = None,
    output_meta_0p25: Optional[Path] = None,
) -> Dict[str, Any]:
    t_start = time.perf_counter()

    if parsed_root is None:
        parsed_root = get_ram_path("ifs_short_0p1")
    if output_bin is None:
        output_bin = get_ram_path("ifs_short_term_0p1.bin")
    if output_meta is None:
        output_meta = get_ram_path("ifs_short_term_0p1_metadata.json")
    if data_dir is None:
        data_dir = BACKEND_ROOT / "data"

    run_dir = _find_latest_parsed_run(Path(parsed_root))
    meta_in = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
    ymd = str(meta_in["ymd"])
    run_hour = int(meta_in["run_hour"])
    steps: List[int] = [int(s) for s in meta_in["steps"]]
    n_points = int(meta_in["n_points"])
    use_variable_mesh = bool(meta_in.get("use_variable_mesh", True))

    run_dt = datetime.strptime(ymd, "%Y%m%d").replace(hour=run_hour, tzinfo=timezone.utc)
    ref_00z_dt = run_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    reference_00z_ts = int(ref_00z_dt.timestamp())
    base_window_ts_utc = reference_00z_ts - 12 * 3600
    start_hour_idx = 12 + run_hour
    n_hist_keep = min(42, TARGET_WINDOW_HOURS)
    timestamps_72 = [base_window_ts_utc + h * 3600 for h in range(TARGET_WINDOW_HOURS)]

    raw_3h = np.load(run_dir / "data_3h.npy", mmap_mode="r")
    if raw_3h.shape != (len(steps), n_points):
        raise RuntimeError(f"Forme data_3h.npy inattendue : {raw_3h.shape} != {(len(steps), n_points)}")

    # Chargement historique dedie 0.1°
    hist_arr, ts_to_idx, hist_tmp_dir = load_short_term_history(
        model_name=HISTORY_MODEL_NAME,
        cutoff_ts=base_window_ts_utc,
        data_dir=data_dir,
    )
    if hist_arr is not None and hist_arr.shape[1] != n_points:
        print(
            f"⚠️ Historique {HISTORY_MODEL_NAME} ignore (shape {hist_arr.shape[1]} != {n_points} pts)",
            flush=True,
        )
        hist_arr = None
        ts_to_idx = {}

    # Determination de la taille exacte d'un point Protobuf via une tranche test de 1 point
    probe_out = np.empty(4096, dtype=np.uint8)
    probe_grid = np.zeros((TARGET_WINDOW_HOURS, 1), dtype=SHORT_TERM_POINT_DTYPE)
    probe_res = serialize_short_term_buf(
        probe_grid,
        probe_out,
        model_name="IFS",
        reference_00z_ts=reference_00z_ts,
        temp_scale=1.0,
        layout=TM_LAYOUT_STEP_POINTS,
        n_threads=1,
    )
    point_byte_size = int(probe_res["point_byte_size"])
    total_expected_bytes = n_points * point_byte_size

    print("=" * 88)
    print(f"FINAL IFS SHORT 0.1° — Run {ymd} {run_hour:02d}z | {n_points:,} pts | {point_byte_size} B/pt")
    print(f"Sortie .bin : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go)")
    print("=" * 88)

    output_bin = Path(output_bin)
    output_bin.parent.mkdir(parents=True, exist_ok=True)

    chunk_72 = np.zeros((TARGET_WINDOW_HOURS, CHUNK_POINTS), dtype=SHORT_TERM_POINT_DTYPE)
    chunk_bin = np.empty(CHUNK_POINTS * point_byte_size, dtype=np.uint8)
    hist_compact = np.empty((n_hist_keep, n_points, 1), dtype=COMPACT_HISTORY_DTYPE)

    t_read_raw_s = 0.0
    t_hist_fill_s = 0.0
    t_interp_s = 0.0
    t_hist_pack_s = 0.0
    t_ser_wall_s = 0.0
    t_ser_c_ms = 0.0
    t_write_s = 0.0

    t_stream_0 = time.perf_counter()
    try:
        with open(output_bin, "wb", buffering=16 * 1024 * 1024) as f_bin:
            for p0 in range(0, n_points, CHUNK_POINTS):
                p1 = min(n_points, p0 + CHUNK_POINTS)
                cur_pts = p1 - p0
                sub_72 = chunk_72.ravel()[: TARGET_WINDOW_HOURS * cur_pts].reshape((TARGET_WINDOW_HOURS, cur_pts))
                sub_bin = chunk_bin[: cur_pts * point_byte_size]

                t0 = time.perf_counter()
                raw_chunk = np.array(raw_3h[:, p0:p1], copy=True)
                t1 = time.perf_counter()
                t_read_raw_s += (t1 - t0)

                # Comble les heures passees avec l'historique C OpenMP+F16C ou le pas 0
                if start_hour_idx > 0:
                    sub_72[:start_hour_idx]["latitude"] = raw_chunk[0]["latitude"]
                    sub_72[:start_hour_idx]["longitude"] = raw_chunk[0]["longitude"]
                if hist_arr is not None:
                    if hist_arr.dtype == COMPACT_HISTORY_DTYPE:
                        for h in range(start_hour_idx):
                            target_ts = base_window_ts_utc + (h * 3600)
                            if target_ts in ts_to_idx:
                                h_idx = ts_to_idx[target_ts]
                                unpack_short_history_c(
                                    hist_arr[h_idx, p0:p1, 0],
                                    sub_72[h],
                                    n_threads=n_threads,
                                )
                            else:
                                sub_72[h] = raw_chunk[0]
                    else:
                        sub_72_3d = sub_72[:, :, None]
                        fill_past_hours_from_history(
                            mat_72=sub_72_3d,
                            history_arr=hist_arr,
                            ts_to_idx=ts_to_idx,
                            start_idx=0,
                            end_idx=start_hour_idx,
                            base_window_ts_utc=base_window_ts_utc,
                            time_axis=0,
                            lat_slice=(p0, p1),
                        )
                else:
                    for h in range(start_hour_idx):
                        sub_72[h] = raw_chunk[0]
                t2 = time.perf_counter()
                t_hist_fill_s += (t2 - t1)

                interpolate_short_term_3h_to_1h(
                    raw_chunk, steps, start_hour_idx, run_hour, sub_72, n_threads=n_threads
                )
                t3 = time.perf_counter()
                t_interp_s += (t3 - t2)

                for h in range(n_hist_keep):
                    pack_short_history_c(sub_72[h], hist_compact[h, p0:p1, 0], n_threads=n_threads)
                t4 = time.perf_counter()
                t_hist_pack_s += (t4 - t3)

                ser_res = serialize_short_term_buf(
                    grid=sub_72,
                    out_buf=sub_bin,
                    model_name="IFS",
                    reference_00z_ts=reference_00z_ts,
                    temp_scale=1.0,
                    layout=TM_LAYOUT_STEP_POINTS,
                    n_threads=n_threads,
                )
                t5 = time.perf_counter()
                t_ser_wall_s += (t5 - t4)
                t_ser_c_ms += ser_res["elapsed_ms"]

                f_bin.write(memoryview(sub_bin))
                t6 = time.perf_counter()
                t_write_s += (t6 - t5)
                del raw_chunk

            t_flush_0 = time.perf_counter()
            f_bin.flush()
            t_write_s += (time.perf_counter() - t_flush_0)
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(f_bin.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except Exception:
                    pass
    finally:
        del hist_arr
        cleanup_history_temp_dir(hist_tmp_dir)

    stream_s = time.perf_counter() - t_stream_0
    print(f"  ✓ Streaming + Serialisation C termines en {stream_s:.2f}s ({(total_expected_bytes / 1e6) / max(0.01, stream_s):.1f} Mo/s)")
    print(
        f"    - Lecture data_3h.npy  : {t_read_raw_s:6.2f}s ({100.0 * t_read_raw_s / max(1e-6, stream_s):4.1f}%)\n"
        f"    - Comblement passe     : {t_hist_fill_s:6.2f}s ({100.0 * t_hist_fill_s / max(1e-6, stream_s):4.1f}%)\n"
        f"    - Interpolation 3h->1h : {t_interp_s:6.2f}s ({100.0 * t_interp_s / max(1e-6, stream_s):4.1f}%)\n"
        f"    - Pack historique      : {t_hist_pack_s:6.2f}s ({100.0 * t_hist_pack_s / max(1e-6, stream_s):4.1f}%)\n"
        f"    - Serialisation C      : {t_ser_wall_s:6.2f}s ({100.0 * t_ser_wall_s / max(1e-6, stream_s):4.1f}%) [C pur: {t_ser_c_ms / 1000.0:.2f}s]\n"
        f"    - Ecriture .bin + flush: {t_write_s:6.2f}s ({100.0 * t_write_s / max(1e-6, stream_s):4.1f}%)"
    )

    try:
        save_ifs_0p1_arome_completion_cache(
            raw_3h=raw_3h,
            steps=steps,
            run_dt=run_dt,
            data_dir=data_dir,
            use_variable_mesh=use_variable_mesh,
        )
    except Exception as e:
        print(f"  ⚠️ Echec export cache completion AROME (non bloquant) : {e}", flush=True)

    del chunk_72, chunk_bin, raw_3h
    gc.collect()

    # Sauvegarde historique dedie 0.1°
    save_short_term_history(
        model_name=HISTORY_MODEL_NAME,
        mat_72=hist_compact,
        timestamps_72=timestamps_72[:n_hist_keep],
        cutoff_ts=base_window_ts_utc,
        data_dir=data_dir,
        time_axis=0,
    )
    del hist_compact
    gc.collect()

    # Generation ifs_short_term_0p1_metadata.json
    export_metadata: Dict[str, Any] = {
        "model": "IFS_0P1",
        "domain": "global",
        "point_byte_size": point_byte_size,
        "total_file_size_bytes": total_expected_bytes,
        "total_points": n_points,
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": ref_00z_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_run_datetime_utc": run_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window_hours": TARGET_WINDOW_HOURS,
        "window_offset_utc": -12,
        "n_steps": TARGET_WINDOW_HOURS,
        "base_timestamp_utc": base_window_ts_utc,
        "base_datetime_utc": datetime.fromtimestamp(base_window_ts_utc, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if use_variable_mesh:
        mesh = load_or_build_variable_mesh_0p1()
        export_metadata["variable_mesh"] = build_metadata_mesh_descriptor(
            mesh["tile_mask"], mesh["active_indices"]
        )
        paris_idx, _, _, _ = lookup_point_index(48.85, 2.35, mesh["tile_mask"], mesh["tile_offsets"])
    else:
        export_metadata["spatial_shape"] = [1801, 3600]
        export_metadata["bounds"] = {
            "lat_max": 90.0,
            "lat_min": -90.0,
            "lon_min": -180.0,
            "lon_max": 179.9,
            "resolution": 0.1,
            "latitude_resolution": 0.1,
        }
        paris_idx = 412 * 3600 + 1824

    output_meta = Path(output_meta)
    with open(output_meta, "w", encoding="utf-8") as f:
        json.dump(export_metadata, f, indent=2, ensure_ascii=False)

    # Validation Protobuf sur Paris
    with open(output_bin, "rb") as f_chk:
        f_chk.seek(paris_idx * point_byte_size)
        raw_pt = f_chk.read(point_byte_size)
    pb = ShortTermPointPayload.FromString(raw_pt)
    assert len(pb.steps) == TARGET_WINDOW_HOURS
    assert pb.steps[0].hour_offset_from_00z == -12
    assert abs(pb.latitude - 48.9) < 0.2, f"Latitude Paris invalide: {pb.latitude}"
    assert abs(pb.longitude - 2.3) < 0.2, f"Longitude Paris invalide: {pb.longitude}"

    total_s = time.perf_counter() - t_start
    print(f"  ✓ Validation Protobuf Paris (#{paris_idx:,}, {pb.latitude:.2f}°N, {pb.longitude:.2f}°E) : 72 pas OK")
    print(f"  ✓ Metadata : {output_meta}")
    print(f"✅ FINAL IFS 0.1° TERMINE en {total_s:.2f}s !")

    if output_bin_0p25 is not None and output_meta_0p25 is not None:
        downscale_ifs_short_0p1_to_0p25(
            src_bin=output_bin,
            src_meta=export_metadata,
            output_bin_0p25=Path(output_bin_0p25),
            output_meta_0p25=Path(output_meta_0p25),
            n_threads=n_threads,
        )

    return {
        "output_bin": str(output_bin),
        "output_meta": str(output_meta),
        "point_byte_size": point_byte_size,
        "total_bytes": total_expected_bytes,
        "elapsed_s": total_s,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Assembleur final IFS Short 0.1° (.bin + metadata.json).")
    parser.add_argument("--parsed-root", type=str, default=None, help="Dossier contenant le run parse (defaut: RAM)")
    parser.add_argument("--output-bin", type=str, default=None, help="Chemin du .bin final")
    parser.add_argument("--output-meta", type=str, default=None, help="Chemin du metadata.json final")
    parser.add_argument("--data-dir", type=str, default=None, help="Dossier data pour l'historique")
    parser.add_argument("--threads", type=int, default=0, help="Threads OpenMP C (0=auto)")
    args = parser.parse_args()

    create_final_ifs_0p1_bin(
        parsed_root=Path(args.parsed_root) if args.parsed_root else None,
        output_bin=Path(args.output_bin) if args.output_bin else None,
        output_meta=Path(args.output_meta) if args.output_meta else None,
        data_dir=Path(args.data_dir) if args.data_dir else None,
        n_threads=args.threads,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
