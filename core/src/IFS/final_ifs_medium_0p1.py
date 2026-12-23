#!/usr/bin/env python3
"""
Assembleur final IFS Moyen Terme 0.1° (maillage variable 2,841,504 pts) :
  1. Lit data_mid_raw.npy en mmap zero-copie
  2. Finalise par tranches en C (finalize_mid_term_3h_grid : 6h->3h + shift 3h + re-WMO + neige)
  3. Serialise directement en Protobuf 3 en C (serialize_medium_term_buf -> ifs_medium_term_0p1.bin)
  4. Genere ifs_medium_term_0p1_metadata.json avec descripteur variable_mesh
  5. Valide un point Protobuf reel (Paris) avec ExtendedForecastPointPayload
"""

import argparse
import gc
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.c_bridge.mid_term import MID_TERM_POINT_DTYPE, finalize_mid_term_3h_grid
from src.c_bridge.serializer import (
    downscale_bin_by_index_map,
    serialize_medium_term_buf,
    splice_extended_bin,
)
from src.proto.themeteo_pb2 import ExtendedForecastPointPayload
from src.utils.ram_storage import get_ram_base_dir
from src.utils.variable_mesh_0p1 import (
    build_0p25_to_0p1_index_map,
    build_metadata_mesh_descriptor,
    load_or_build_variable_mesh_0p1,
    lookup_point_index,
)

CHUNK_POINTS = 262_144


def _find_latest_parsed_run(parsed_root: Path) -> Path:
    if not parsed_root.exists():
        raise FileNotFoundError(f"Dossier parsed introuvable : {parsed_root}")
    candidates = []
    for d in sorted(parsed_root.iterdir(), reverse=True):
        if not d.is_dir() or not (d / "metadata.json").exists():
            continue
        if (d / "data_mid_raw.npy").exists():
            candidates.append(d)
            continue
        try:
            meta = json.loads((d / "metadata.json").read_text(encoding="utf-8"))
            if meta.get("streamed_bin") and meta.get("bin_path") and Path(meta["bin_path"]).exists():
                candidates.append(d)
        except Exception:
            pass
    if not candidates:
        raise FileNotFoundError(f"Aucun run valide trouve dans {parsed_root}")
    return candidates[0]


def create_final_ifs_medium_0p1_bin(
    parsed_root: Optional[Path] = None,
    output_bin: Optional[Path] = None,
    output_meta: Optional[Path] = None,
    n_threads: int = 0,
) -> Dict[str, Any]:
    t_start = time.perf_counter()
    ram_base = get_ram_base_dir()
    if parsed_root is None:
        parsed_root = ram_base / "ifs_medium_0p1"
    if output_bin is None:
        output_bin = ram_base / "ifs_medium_term_0p1.bin"
    if output_meta is None:
        output_meta = ram_base / "ifs_medium_term_0p1_metadata.json"

    run_dir = _find_latest_parsed_run(Path(parsed_root))
    meta_in = json.loads((run_dir / "metadata.json").read_text(encoding="utf-8"))
    ymd = meta_in["ymd"]
    run_hour = int(meta_in["run_hour"])
    src_steps: List[int] = [int(s) for s in meta_in["steps"]]
    target_steps: List[int] = [int(s) for s in meta_in["target_steps"]]
    reference_00z_ts = int(meta_in["reference_00z_timestamp_utc"])
    hour_offsets = [int(s + run_hour) for s in target_steps]

    run_dt = datetime.strptime(ymd, "%Y%m%d").replace(hour=run_hour, tzinfo=timezone.utc)
    ref_00z_dt = datetime.fromtimestamp(reference_00z_ts, tz=timezone.utc)
    n_tgt_steps = len(target_steps)
    output_bin = Path(output_bin)
    output_bin.parent.mkdir(parents=True, exist_ok=True)

    if meta_in.get("streamed_bin"):
        streamed_path = Path(meta_in["bin_path"])
        if not streamed_path.exists():
            raise FileNotFoundError(f"Binaire streame introuvable : {streamed_path}")
        n_points = int(meta_in["n_points"])
        point_byte_size = int(meta_in["point_byte_size"])
        total_expected_bytes = int(meta_in["total_file_size_bytes"])
        if streamed_path.resolve() != output_bin.resolve():
            os.replace(streamed_path, output_bin)
        actual_size = output_bin.stat().st_size
        if actual_size != total_expected_bytes:
            raise ValueError(f"Taille .bin streame incoherente: {actual_size} != {total_expected_bytes}")
        print("=" * 88, flush=True)
        print(f"FINAL IFS MOYEN TERME 0.1° (STREAMED) — Run {ymd} {run_hour:02d}z | {n_points:,} pts | {point_byte_size} B/pt", flush=True)
        print(f"Sortie .bin : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go) | {n_tgt_steps} pas 3h (ecriture C: {meta_in.get('stream_write_s', 0.0):.2f}s)", flush=True)
        print("=" * 88, flush=True)
    else:
        raw_mid = np.load(run_dir / "data_mid_raw.npy", mmap_mode="r")
        n_src_steps, n_points = raw_mid.shape
        if n_src_steps != len(src_steps):
            raise ValueError(f"Incoherence steps: {n_src_steps} != {len(src_steps)}")

        # Sonde taille exacte Protobuf sur 1 point
        probe_grid = np.zeros((n_tgt_steps, 1), dtype=MID_TERM_POINT_DTYPE)
        probe_buf = np.empty(16384, dtype=np.uint8)
        probe_res = serialize_medium_term_buf(
            probe_grid, probe_buf, reference_00z_ts, hour_offsets, n_threads=1
        )
        point_byte_size = int(probe_res["point_byte_size"])
        total_expected_bytes = n_points * point_byte_size

        print("=" * 88, flush=True)
        print(f"FINAL IFS MOYEN TERME 0.1° — Run {ymd} {run_hour:02d}z | {n_points:,} pts | {point_byte_size} B/pt", flush=True)
        print(f"Sortie .bin : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go) | {n_tgt_steps} pas 3h", flush=True)
        print("=" * 88, flush=True)

        import shutil
        try:
            free_b = shutil.disk_usage(output_bin.parent).free
            if free_b < total_expected_bytes + 256 * 1024 * 1024:
                print(
                    f"⚠️  Espace faible dans {output_bin.parent} : {free_b / (1024**3):.2f} Go libres pour {total_expected_bytes / (1024**3):.2f} Go requis.",
                    flush=True,
                )
        except Exception:
            pass

        chunk_3h = np.empty((n_tgt_steps, CHUNK_POINTS), dtype=MID_TERM_POINT_DTYPE)
        chunk_bin = np.empty(CHUNK_POINTS * point_byte_size, dtype=np.uint8)

        t_read_s = t_fin_s = t_ser_s = t_write_s = 0.0
        t_stream_0 = time.perf_counter()

        with open(output_bin, "wb", buffering=16 * 1024 * 1024) as f_bin:
            for p0 in range(0, n_points, CHUNK_POINTS):
                p1 = min(n_points, p0 + CHUNK_POINTS)
                cur_pts = p1 - p0
                sub_3h = chunk_3h.ravel()[: n_tgt_steps * cur_pts].reshape((n_tgt_steps, cur_pts))
                sub_bin = chunk_bin[: cur_pts * point_byte_size]

                t0 = time.perf_counter()
                raw_chunk = np.array(raw_mid[:, p0:p1], copy=True)
                t1 = time.perf_counter()
                t_read_s += (t1 - t0)

                finalize_mid_term_3h_grid(
                    raw_chunk, src_steps, target_steps, dst=sub_3h, n_threads=n_threads
                )
                t2 = time.perf_counter()
                t_fin_s += (t2 - t1)

                serialize_medium_term_buf(
                    sub_3h, sub_bin, reference_00z_ts, hour_offsets, n_threads=n_threads
                )
                t3 = time.perf_counter()
                t_ser_s += (t3 - t2)

                f_bin.write(memoryview(sub_bin))
                t4 = time.perf_counter()
                t_write_s += (t4 - t3)
                del raw_chunk

            t_flush0 = time.perf_counter()
            f_bin.flush()
            t_write_s += (time.perf_counter() - t_flush0)
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(f_bin.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except Exception:
                    pass

        del raw_mid
        gc.collect()

        stream_s = time.perf_counter() - t_stream_0
        print(
            f"  ✓ Streaming + Serialisation C termines en {stream_s:.2f}s "
            f"(read={t_read_s:.2f}s | fin={t_fin_s:.2f}s | ser={t_ser_s:.2f}s | write={t_write_s:.2f}s)",
            flush=True,
        )

    mesh = load_or_build_variable_mesh_0p1()
    paris_idx, _, _, _ = lookup_point_index(48.85, 2.35, mesh["tile_mask"], mesh["tile_offsets"])

    export_metadata: Dict[str, Any] = {
        "format": "protobuf",
        "version": 3,
        "format_version": 4,
        "model": "IFS_MEDIUM_0P1",
        "domain": "global",
        "point_byte_size": point_byte_size,
        "total_file_size_bytes": total_expected_bytes,
        "total_points": n_points,
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": ref_00z_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_run_datetime_utc": run_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n_medium_steps": n_tgt_steps,
        "min_hour_offset_from_00z": int(hour_offsets[0]),
        "max_hour_offset_from_00z": int(hour_offsets[-1]),
        "hour_offsets_from_00z": hour_offsets,
        "has_aifs_long_term": False,
        "variable_mesh": build_metadata_mesh_descriptor(mesh["tile_mask"], mesh["active_indices"]),
    }

    output_meta = Path(output_meta)
    with open(output_meta, "w", encoding="utf-8") as f:
        json.dump(export_metadata, f, indent=2, ensure_ascii=False)

    # Validation Protobuf sur Paris
    with open(output_bin, "rb") as f_chk:
        f_chk.seek(paris_idx * point_byte_size)
        raw_pt = f_chk.read(point_byte_size)
    pb = ExtendedForecastPointPayload.FromString(raw_pt)
    assert len(pb.medium_term_steps) == n_tgt_steps
    assert abs(pb.latitude - 48.9) < 0.2, f"Latitude Paris invalide: {pb.latitude}"
    assert abs(pb.longitude - 2.3) < 0.2, f"Longitude Paris invalide: {pb.longitude}"

    total_s = time.perf_counter() - t_start
    print(f"  ✓ Validation Protobuf Paris (#{paris_idx:,}, {pb.latitude:.2f}°N, {pb.longitude:.2f}°E) : {n_tgt_steps} pas OK", flush=True)
    print(f"  ✓ Metadata : {output_meta}", flush=True)
    print(f"✅ FINAL IFS MOYEN TERME 0.1° TERMINE en {total_s:.2f}s !", flush=True)

    return {
        "output_bin": str(output_bin),
        "output_meta": str(output_meta),
        "point_byte_size": point_byte_size,
        "total_bytes": total_expected_bytes,
        "elapsed_s": total_s,
    }


def downscale_ifs_medium_0p1_to_0p25(
    src_bin_0p1: Path,
    src_meta_0p1: Union[Path, Dict[str, Any]],
    dst_bin_0p25: Path,
    dst_meta_0p25: Path,
    n_threads: int = 0,
) -> Dict[str, Any]:
    """Downscale ifs_medium_term_0p1.bin -> cache 0.25° (721x1440) en memoire avant splice AIFS."""
    meta = (
        json.loads(Path(src_meta_0p1).read_text(encoding="utf-8"))
        if not isinstance(src_meta_0p1, dict)
        else src_meta_0p1
    )
    n_lat, n_lon = 721, 1440
    total_0p25 = n_lat * n_lon
    pt_size = int(meta["point_byte_size"])
    src_n_points = int(meta["total_points"])

    mesh = load_or_build_variable_mesh_0p1()
    idx_map = build_0p25_to_0p1_index_map(
        mesh["tile_mask"], mesh["tile_offsets"], n_lat=n_lat, n_lon=n_lon
    )

    t0 = time.perf_counter()
    res = downscale_bin_by_index_map(
        src_bin_path=src_bin_0p1,
        dst_bin_path=dst_bin_0p25,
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

    meta_0p25 = {
        "model": "ifs_medium_0p25_from_0p1",
        "point_byte_size": pt_size,
        "total_points": total_0p25,
        "total_file_size_bytes": total_0p25 * pt_size,
        "spatial_shape": [n_lat, n_lon],
        "reference_00z_timestamp_utc": int(meta["reference_00z_timestamp_utc"]),
        "reference_00z_datetime_utc": meta["reference_00z_datetime_utc"],
        "latest_run_datetime_utc": meta["latest_run_datetime_utc"],
        "n_medium_steps": int(meta["n_medium_steps"]),
        "min_hour_offset_from_00z": int(meta["min_hour_offset_from_00z"]),
        "max_hour_offset_from_00z": int(meta["max_hour_offset_from_00z"]),
        "hour_offsets_from_00z": [int(h) for h in meta["hour_offsets_from_00z"]],
    }
    dst_meta_0p25 = Path(dst_meta_0p25)
    dst_meta_0p25.parent.mkdir(parents=True, exist_ok=True)
    with open(dst_meta_0p25, "w", encoding="utf-8") as f:
        json.dump(meta_0p25, f, indent=2, ensure_ascii=False)

    print(
        f"  ✓ Downscale IFS Moyen 0.1° -> 0.25° ({total_0p25:,} pts, "
        f"{(total_0p25 * pt_size) / (1024**3):.2f} Go) en {dt_s:.2f}s -> {dst_bin_0p25}",
        flush=True,
    )
    return {
        "output_bin": str(dst_bin_0p25),
        "output_meta": str(dst_meta_0p25),
        "total_bytes": int(res["total_bytes"]),
        "elapsed_s": dt_s,
    }


def assemble_spliced_extended_bin(
    med_0p25_bin: Path,
    med_0p25_meta: Union[Path, Dict[str, Any]],
    aifs_bin: Path,
    aifs_meta: Union[Path, Dict[str, Any]],
    output_bin: Path,
    output_meta: Path,
    consume_inputs: bool = True,
    n_threads: int = 0,
) -> Dict[str, Any]:
    """Assemble IFS Moyen 0.25° (downgrade) + AIFS Long Terme -> global_extended_forecast.bin."""
    m_med = (
        json.loads(Path(med_0p25_meta).read_text(encoding="utf-8"))
        if not isinstance(med_0p25_meta, dict)
        else med_0p25_meta
    )
    m_aifs = (
        json.loads(Path(aifs_meta).read_text(encoding="utf-8"))
        if not isinstance(aifs_meta, dict)
        else aifs_meta
    )

    n_lat, n_lon = 721, 1440
    total_points = n_lat * n_lon
    med_pt_size = int(m_med["point_byte_size"])
    aifs_pt_size = int(m_aifs["point_byte_size"])
    aifs_header_skip = 16

    t0 = time.perf_counter()
    res = splice_extended_bin(
        med_0p25_bin_path=med_0p25_bin,
        med_point_byte_size=med_pt_size,
        aifs_bin_path=aifs_bin,
        aifs_point_byte_size=aifs_pt_size,
        out_bin_path=output_bin,
        n_points=total_points,
        aifs_header_skip=aifs_header_skip,
        consume_inputs=consume_inputs,
        n_threads=n_threads,
    )
    dt_s = time.perf_counter() - t0
    out_pt_size = int(res["point_byte_size"])
    total_bytes = int(res["total_bytes"])

    hour_offsets = [int(h) for h in m_med["hour_offsets_from_00z"]]
    aifs_days = [int(d) for d in m_aifs.get("aifs_days", list(range(8, 15)))]
    export_metadata = {
        "format": "themeteo_binary_v1",
        "version": 3,
        "format_version": 3,
        "aifs_steps_per_day": 4,
        "model": "extended_forecast",
        "domain": "global",
        "point_byte_size": out_pt_size,
        "total_file_size_bytes": total_bytes,
        "spatial_shape": [n_lat, n_lon],
        "bounds": {
            "lat_max": 90.0,
            "lat_min": -90.0,
            "lon_min": -180.0,
            "lon_max": 179.75,
            "resolution": 0.25,
            "latitude_resolution": 0.25,
        },
        "reference_00z_timestamp_utc": int(m_med["reference_00z_timestamp_utc"]),
        "reference_00z_datetime_utc": m_med["reference_00z_datetime_utc"],
        "latest_run_datetime_utc": m_med["latest_run_datetime_utc"],
        "n_medium_steps": int(m_med["n_medium_steps"]),
        "min_hour_offset_from_00z": int(hour_offsets[0]),
        "max_hour_offset_from_00z": int(hour_offsets[-1]),
        "hour_offsets_from_00z": hour_offsets,
        "has_aifs_long_term": True,
        "aifs_days": aifs_days,
        "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)",
    }

    output_meta = Path(output_meta)
    output_meta.parent.mkdir(parents=True, exist_ok=True)
    with open(output_meta, "w", encoding="utf-8") as f:
        json.dump(export_metadata, f, indent=2, ensure_ascii=False)

    # Validation Protobuf sur Paris (48.75N, 2.25E -> y=165, x=729)
    paris_idx = 165 * n_lon + 729
    with open(output_bin, "rb") as f_chk:
        f_chk.seek(paris_idx * out_pt_size)
        pb = ExtendedForecastPointPayload.FromString(f_chk.read(out_pt_size))
    assert len(pb.medium_term_steps) == int(m_med["n_medium_steps"])
    assert len(pb.long_term_days) == len(aifs_days)
    assert abs(pb.latitude - 48.75) < 0.01 and abs(pb.longitude - 2.25) < 0.01

    print(
        f"  ✓ Splice C global_extended_forecast.bin ({out_pt_size} B/pt, "
        f"{total_bytes / (1024**3):.2f} Go, {len(pb.medium_term_steps)} med + {len(pb.long_term_days)} j AIFS) "
        f"en {dt_s:.2f}s !",
        flush=True,
    )
    return {
        "output_bin": str(output_bin),
        "output_meta": str(output_meta),
        "point_byte_size": out_pt_size,
        "total_bytes": total_bytes,
        "elapsed_s": dt_s,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Genere ifs_medium_term_0p1.bin + metadata")
    ap.add_argument("--parsed-root", type=str, default=None)
    ap.add_argument("--output-bin", type=str, default=None)
    ap.add_argument("--output-meta", type=str, default=None)
    ap.add_argument("--threads", type=int, default=0)
    args = ap.parse_args()

    create_final_ifs_medium_0p1_bin(
        parsed_root=Path(args.parsed_root) if args.parsed_root else None,
        output_bin=Path(args.output_bin) if args.output_bin else None,
        output_meta=Path(args.output_meta) if args.output_meta else None,
        n_threads=args.threads,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
