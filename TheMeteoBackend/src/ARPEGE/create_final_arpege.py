#!/usr/bin/env python3
"""
TheMeteo — Générateur final ARPEGE Europe 0.1° (EURAT01) 100% C.

Enchaîne en une passe directe C (zéro fichier .npy intermédiaire) :
  1. Décodage GRIB2 CCSDS/libaec mmap de SP1 + SP2 (suppression progressive des bruts)
  2. Désaccumulation anticipative + interpolation CAPE 3h->1h
  3. PoP spatiale 3x3 style AROME + probabilité d'orage 3x3x(+-1h) + WMO physique
  4. Assemblage 72h (-12h .. +59h UTC) avec historique compact arpege_short_history.tar.zst
  5. Sérialisation Protobuf 3 directe (0.5°C, model_name="ARPEGE") vers arpege_short_term.bin
"""

import gc
import json
import os
import re
import struct
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from src.c_bridge.short_term import (
    ARPEGE_N_LAT,
    ARPEGE_N_LON,
    ARPEGE_N_POINTS,
    process_arpege_run_c,
)
from src.utils.short_term_history import (
    COMPACT_HISTORY_DTYPE,
    cleanup_history_temp_dir,
    load_short_term_history,
    save_short_term_history,
)

HISTORY_MODEL_NAME = "arpege_short"
TARGET_WINDOW_HOURS = 72
MAX_HIST_KEEP = 42

LAT_MAX_ARPEGE = 72.0
LAT_MIN_ARPEGE = 20.0
LON_MIN_ARPEGE = -32.0
LON_MAX_ARPEGE = 42.0
RES_ARPEGE = 0.1

_RUN_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")


def _extract_run_iso(path: Path) -> Optional[str]:
    m = _RUN_RE.search(path.name.replace(".", ":"))
    return m.group(1) if m else None


def _resolve_grib_files(raw_dir: Path, target_run: Optional[str]) -> Tuple[str, List[Path]]:
    all_gribs = sorted(raw_dir.glob("*.grib2"))
    if not all_gribs:
        raise FileNotFoundError(f"Aucun fichier GRIB2 ARPEGE trouvé dans {raw_dir}")

    if target_run:
        run_iso = str(target_run).replace(".", ":")
        matched = [p for p in all_gribs if _extract_run_iso(p) == run_iso]
        if matched:
            return run_iso, matched

    detected_runs = sorted({r for p in all_gribs if (r := _extract_run_iso(p)) is not None})
    if not detected_runs:
        raise ValueError(f"Impossible de déterminer le timestamp du run ARPEGE dans {raw_dir}")
    latest = detected_runs[-1]
    return latest, [p for p in all_gribs if _extract_run_iso(p) == latest]


def _validate_arpege_bin_protobuf(bin_path: Path, point_byte_size: int) -> None:
    """Valide rapidement la conformité Google Protobuf sur quelques villes européennes."""
    from src.proto.themeteo_pb2 import ShortTermPointPayload

    checks = [
        ("Paris", 48.8, 2.3),
        ("Berlin", 52.5, 13.4),
        ("Madrid", 40.4, -3.7),
        ("Rome", 41.9, 12.5),
    ]
    with open(bin_path, "rb") as f:
        for city, lat, lon in checks:
            row_y = int(np.clip(round((LAT_MAX_ARPEGE - lat) / RES_ARPEGE), 0, ARPEGE_N_LAT - 1))
            col_x = int(np.clip(round((lon - LON_MIN_ARPEGE) / RES_ARPEGE), 0, ARPEGE_N_LON - 1))
            idx = row_y * ARPEGE_N_LON + col_x
            f.seek(idx * point_byte_size)
            pb = ShortTermPointPayload.FromString(f.read(point_byte_size))
            if pb.model_name != "ARPEGE":
                raise RuntimeError(f"model_name invalide pour {city}: {pb.model_name!r}")
            if len(pb.steps) != TARGET_WINDOW_HOURS:
                raise RuntimeError(f"Nombre de pas invalide pour {city}: {len(pb.steps)} != {TARGET_WINDOW_HOURS}")
            if abs(pb.latitude - lat) > 0.11 or abs(pb.longitude - lon) > 0.11:
                raise RuntimeError(f"Coordonnées inattendues pour {city}: ({pb.latitude}, {pb.longitude})")
            s_mid = pb.steps[len(pb.steps) // 2]
            t_c = struct.unpack("b", bytes([s_mid.packed_bytes_i8[1]]))[0] / 2.0
            p_hpa = 850 + s_mid.packed_bytes_i8[3]
            if not (-65.0 <= t_c <= 64.0) or not (850 <= p_hpa <= 1105):
                raise RuntimeError(f"Valeurs physiques incohérentes à {city}: T={t_c}°C, P={p_hpa} hPa")


def build_final_arpege_bin(
    raw_dir: Path,
    output_bin: Path,
    output_meta: Path,
    data_dir: Path = Path("data"),
    target_run: Optional[str] = None,
    n_threads: int = 0,
    unlink_raw: bool = True,
) -> Dict[str, Any]:
    """
    Traite un run complet ARPEGE Europe 0.1° en C et génère arpege_short_term.bin + JSON.
    """
    t0 = time.perf_counter()
    raw_dir = Path(raw_dir)
    output_bin = Path(output_bin)
    output_meta = Path(output_meta)
    data_dir = Path(data_dir)
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    output_meta.parent.mkdir(parents=True, exist_ok=True)

    if n_threads <= 0:
        n_threads = int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    run_iso, grib_files = _resolve_grib_files(raw_dir, target_run)
    run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    run_hour = run_dt.hour
    ref_00z_dt = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(ref_00z_dt.timestamp())
    base_window_ts_utc = reference_00z_ts - 12 * 3600
    start_idx = 12 + run_hour
    n_hist_keep = min(MAX_HIST_KEEP, TARGET_WINDOW_HOURS)
    timestamps_72 = [base_window_ts_utc + h * 3600 for h in range(TARGET_WINDOW_HOURS)]

    print("=" * 88)
    print(f"🚀 TRAITEMENT 100% C ARPEGE EUROPE 0.1° (EURAT01) — Run {run_iso}")
    print(f"📁 {len(grib_files)} paquets GRIB2 | {n_threads} threads OpenMP | PoP spatiale 3x3")
    print("=" * 88, flush=True)

    # Chargement historique compact existant (si présent)
    hist_arr, ts_to_idx, hist_tmp_dir = load_short_term_history(
        model_name=HISTORY_MODEL_NAME,
        cutoff_ts=base_window_ts_utc,
        data_dir=data_dir,
    )

    past_hist_steps: Optional[np.ndarray] = None
    past_slot_to_hist_idx = [-1] * start_idx
    if hist_arr is not None and hist_arr.dtype == COMPACT_HISTORY_DTYPE and hist_arr.shape[1] == ARPEGE_N_POINTS:
        past_hist_steps = hist_arr
        for h in range(start_idx):
            ts = timestamps_72[h]
            if ts in ts_to_idx:
                past_slot_to_hist_idx[h] = int(ts_to_idx[ts])

    hist_compact = np.empty((n_hist_keep, ARPEGE_N_POINTS, 1), dtype=COMPACT_HISTORY_DTYPE)
    try:
        stats = process_arpege_run_c(
            grib_paths=grib_files,
            run_hour=run_hour,
            reference_00z_ts=reference_00z_ts,
            out_bin_path=output_bin,
            unlink_grib_after_read=unlink_raw,
            past_hist_steps=past_hist_steps,
            past_slot_to_hist_idx=past_slot_to_hist_idx,
            out_hist_compact=hist_compact,
            n_hist_keep=n_hist_keep,
            n_threads=n_threads,
        )
    finally:
        del hist_arr, past_hist_steps
        cleanup_history_temp_dir(hist_tmp_dir)
        gc.collect()

    print(
        f"  ✓ Moteur C terminé en {stats['total_ms'] / 1000.0:.2f}s "
        f"[decode={stats['decode_ms']:.0f}ms, phys/decum={stats['physics_ms']:.0f}ms, "
        f"pop3x3+storm+wmo={stats['pop_storm_ms']:.0f}ms, "
        f"assemble+pb={stats['assemble_serialize_ms']:.0f}ms]",
        flush=True,
    )
    print(
        f"    • Messages décodés : {stats['n_messages_decoded']} ({stats['n_files_decoded']} fichiers) | "
        f"Futur={stats['n_steps_future']}h | Passé={stats['past_hours_filled']}/{start_idx}h",
        flush=True,
    )
    print(
        f"    • Plages physiques : T=[{stats['t_min']:.1f}, {stats['t_max']:.1f}]°C | "
        f"PoP_max={stats['pop_max']:.0f}% | TP_max={stats['tp_max']:.2f} mm/h | "
        f"Storm_max={stats['storm_max']:.0f}%",
        flush=True,
    )

    # Sauvegarde historique glissant compact
    save_short_term_history(
        model_name=HISTORY_MODEL_NAME,
        mat_72=hist_compact,
        timestamps_72=timestamps_72[:n_hist_keep],
        cutoff_ts=base_window_ts_utc,
        data_dir=data_dir,
        time_axis=0,
        max_history_hours=MAX_HIST_KEEP,
    )
    del hist_compact
    gc.collect()

    point_byte_size = int(stats["point_byte_size"])
    total_bytes = int(stats["total_bin_bytes"])
    actual_size = output_bin.stat().st_size
    if actual_size != total_bytes:
        raise RuntimeError(f"Taille arpege_short_term.bin incohérente : {actual_size} != {total_bytes}")

    export_metadata: Dict[str, Any] = {
        "format": "themeteo_binary_v1",
        "model": "arpege",
        "domain": "europe",
        "point_byte_size": point_byte_size,
        "total_file_size_bytes": total_bytes,
        "spatial_shape": [ARPEGE_N_LAT, ARPEGE_N_LON],
        "bounds": {
            "lat_max": float(LAT_MAX_ARPEGE),
            "lat_min": float(LAT_MIN_ARPEGE),
            "lon_min": float(LON_MIN_ARPEGE),
            "lon_max": float(LON_MAX_ARPEGE),
            "resolution": float(RES_ARPEGE),
        },
        "reference_00z_timestamp_utc": int(reference_00z_ts),
        "reference_00z_datetime_utc": ref_00z_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_run_datetime_utc": run_iso,
        "window_hours": TARGET_WINDOW_HOURS,
        "window_offset_utc": -12,
        "n_steps": TARGET_WINDOW_HOURS,
        "base_timestamp_utc": int(base_window_ts_utc),
        "base_datetime_utc": datetime.fromtimestamp(base_window_ts_utc, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    output_meta.write_text(json.dumps(export_metadata, indent=2, ensure_ascii=False), encoding="utf-8")

    _validate_arpege_bin_protobuf(output_bin, point_byte_size)
    dt_total = time.perf_counter() - t0
    print(
        f"  ✓ ARPEGE 0.1° validé Protobuf : {total_bytes / (1024 * 1024):.1f} Mo "
        f"({ARPEGE_N_POINTS:,} pts × {point_byte_size} B) en {dt_total:.2f}s -> {output_bin}",
        flush=True,
    )
    return {
        "runtime": run_iso,
        "output_bin": str(output_bin),
        "output_meta": str(output_meta),
        "stats": stats,
        "elapsed_s": dt_total,
    }
