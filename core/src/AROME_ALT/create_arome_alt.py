#!/usr/bin/env python3
"""
TheMeteo — Générateur final AROME_ALT (arome_alt.bin + arome_alt_metadata.json).

Architecture binaire O(1) à 2 sections spatiales × 2 messages Protobuf 3 distincts par point :
  - Section LOW  (0.025°, 717×1121, 12 niv. AGL HP1/HP2) : [AltProfileMeteoPayload (3141 B)][AltProfileAeroPayload (1875 B)] = 5016 B/pt
  - Section HIGH (0.1°,   180×281,   9 niv. PL  IP1/IP2/IP4) : [AltProfileMeteoPayload (2361 B)][AltProfileAeroPayload (1407 B)] = 3768 B/pt
Fenêtre fixe H00..H+51 par rapport au 00:00 UTC du jour du run (52 pas horaires).
"""

import argparse
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from src.c_bridge.short_term.arome_alt_c import (
    AROME_ALT_FIRST_STEP_HOUR,
    AROME_ALT_LAT_MAX,
    AROME_ALT_LAT_MIN,
    AROME_ALT_LON_MAX,
    AROME_ALT_LON_MIN,
    AROME_ALT_N_HOURS,
    AROME_ALT_SCALES,
    AROME_ALT_TOTAL_BYTES,
    HIGH_AERO_BYTE_SIZE,
    HIGH_LEVEL_SPECS,
    HIGH_METEO_BYTE_SIZE,
    HIGH_N_LAT,
    HIGH_N_LON,
    HIGH_POINT_BYTE_SIZE,
    HIGH_RES,
    HIGH_SECTION_OFFSET,
    LOW_AERO_BYTE_SIZE,
    LOW_LEVEL_SPECS,
    LOW_METEO_BYTE_SIZE,
    LOW_N_LAT,
    LOW_N_LON,
    LOW_POINT_BYTE_SIZE,
    LOW_RES,
    LOW_SECTION_OFFSET,
    AromeAltCWriter,
)
from src.download_scripts.download_arome_alt import (
    detect_latest_arome_alt_s3_run,
    eff_max_hours_for_run_hour,
    stream_arome_alt_run_to_writer,
)


def _coords_to_yx(section: Dict[str, Any], lat: float, lon: float) -> Tuple[int, int]:
    ny, nx = section["spatial_shape"]
    b = section["bounds"]
    res = float(b["resolution"])
    y = int(round((float(b["lat_max"]) - lat) / res))
    x = int(round((lon - float(b["lon_min"])) / res))
    return max(0, min(ny - 1, y)), max(0, min(nx - 1, x))


def _skip_varint(buf: bytes, pos: int) -> int:
    while pos < len(buf) and (buf[pos] & 0x80):
        pos += 1
    return pos + 1


def _read_varint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("Varint tronqué dans le message Aero")


def _decode_aero_wire_cube(raw: bytes) -> bytes:
    """Parse AltProfileAeroPayload wire bytes (tag 1, length-delimited bytes) without requiring aero_proto import."""
    if not raw or raw[0] != 0x0A:
        raise ValueError(f"Tag Protobuf Aero inattendu : {raw[:4]!r}")
    length, pos = _read_varint(raw, 1)
    if pos + length != len(raw):
        raise ValueError(f"Longueur Protobuf Aero incohérente : {pos + length} != {len(raw)}")
    return raw[pos : pos + length]


def _validate_arome_alt_bin_protobuf(bin_path: Path, meta: Dict[str, Any]) -> None:
    """Validate exact file size and O(1) Protobuf decoding of both Msg 1 and Msg 2 across key points."""
    from src.proto.themeteo_pb2 import AltProfileMeteoPayload

    expected_size = int(meta["total_file_size_bytes"])
    actual_size = bin_path.stat().st_size
    if actual_size != expected_size:
        raise RuntimeError(f"Taille arome_alt.bin incohérente : {actual_size} != {expected_size}")

    checks: List[Tuple[str, float, float]] = [
        ("NW_corner", 55.4, -12.0),
        ("Greenwich", 48.8, 0.0),
        ("Paris", 48.85, 2.35),
        ("Chamonix", 45.92, 6.87),
        ("SE_corner", 37.5, 16.0),
    ]

    with open(bin_path, "rb") as f:
        for sec_name in ("low", "high"):
            sec = meta["sections"][sec_name]
            sec_off = int(sec["offset_bytes"])
            _, nx = sec["spatial_shape"]
            m_size = int(sec["meteo_byte_size"])
            a_size = int(sec["aero_byte_size"])
            pt_size = int(sec["point_byte_size"])
            n_levels = len(sec["levels"])
            n_hours = int(meta["n_hours"])

            for label, lat, lon in checks:
                y, x = _coords_to_yx(sec, lat, lon)
                off = sec_off + (y * nx + x) * pt_size
                f.seek(off)
                raw_pt = f.read(pt_size)
                if len(raw_pt) != pt_size:
                    raise RuntimeError(f"Lecture courte ({sec_name}/{label}) : {len(raw_pt)} != {pt_size}")

                msg1 = AltProfileMeteoPayload.FromString(raw_pt[:m_size])
                if len(msg1.header) != 16:
                    raise RuntimeError(f"Header invalide ({sec_name}/{label}) : {len(msg1.header)} != 16")
                if len(msg1.profile_cube) != n_hours * n_levels * 5:
                    raise RuntimeError(
                        f"profile_cube invalide ({sec_name}/{label}) : {len(msg1.profile_cube)} != {n_hours * n_levels * 5}"
                    )

                plat, plon, run_ts, orog_u16, first_h, flags = struct.unpack("<ffIHBB", msg1.header)
                if abs(plat - lat) > float(sec["bounds"]["resolution"]) + 1e-3:
                    raise RuntimeError(f"Latitude inattendue ({sec_name}/{label}) : {plat} vs {lat}")
                if abs(plon - lon) > float(sec["bounds"]["resolution"]) + 1e-3:
                    raise RuntimeError(f"Longitude inattendue ({sec_name}/{label}) : {plon} vs {lon}")
                if first_h != 0:
                    raise RuntimeError(f"first_step_hour invalide ({sec_name}/{label}) : {first_h}")
                if run_ts == 0:
                    raise RuntimeError(f"run_ts nul ({sec_name}/{label})")
                if not (flags & 0x08):
                    raise RuntimeError(f"Flag has_aero_suffix manquant ({sec_name}/{label}) : {flags:#x}")

                aero_cube = _decode_aero_wire_cube(raw_pt[m_size : m_size + a_size])
                if len(aero_cube) != n_hours * n_levels * 3:
                    raise RuntimeError(
                        f"aero_cube invalide ({sec_name}/{label}) : {len(aero_cube)} != {n_hours * n_levels * 3}"
                    )


def build_metadata_dict(
    run_iso: str,
    run_ts_utc: int,
    ref_00z_dt: datetime,
    eff_max_hours: int,
    c_stats: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "format": "themeteo_alt_binary_v1",
        "model": "arome_0025",
        "reference_00z_timestamp_utc": int(ref_00z_dt.timestamp()),
        "reference_00z_datetime_utc": ref_00z_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "latest_run_datetime_utc": run_iso,
        "latest_run_timestamp_utc": int(run_ts_utc),
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "first_step_hour": int(AROME_ALT_FIRST_STEP_HOUR),
        "n_hours": int(AROME_ALT_N_HOURS),
        "window_offset_utc": 0,
        "effective_max_step_hours": int(eff_max_hours),
        "total_file_size_bytes": int(AROME_ALT_TOTAL_BYTES),
        "has_orog": bool(c_stats.get("has_orog", False)),
        "scales": AROME_ALT_SCALES,
        "sections": {
            "low": {
                "offset_bytes": int(LOW_SECTION_OFFSET),
                "spatial_shape": [int(LOW_N_LAT), int(LOW_N_LON)],
                "bounds": {
                    "lat_max": float(AROME_ALT_LAT_MAX),
                    "lat_min": float(AROME_ALT_LAT_MIN),
                    "lon_min": float(AROME_ALT_LON_MIN),
                    "lon_max": float(AROME_ALT_LON_MAX),
                    "resolution": float(LOW_RES),
                },
                "meteo_byte_size": int(LOW_METEO_BYTE_SIZE),
                "aero_byte_size": int(LOW_AERO_BYTE_SIZE),
                "point_byte_size": int(LOW_POINT_BYTE_SIZE),
                "levels": LOW_LEVEL_SPECS,
            },
            "high": {
                "offset_bytes": int(HIGH_SECTION_OFFSET),
                "spatial_shape": [int(HIGH_N_LAT), int(HIGH_N_LON)],
                "bounds": {
                    "lat_max": float(AROME_ALT_LAT_MAX),
                    "lat_min": float(AROME_ALT_LAT_MIN),
                    "lon_min": float(AROME_ALT_LON_MIN),
                    "lon_max": float(AROME_ALT_LON_MAX),
                    "resolution": float(HIGH_RES),
                },
                "meteo_byte_size": int(HIGH_METEO_BYTE_SIZE),
                "aero_byte_size": int(HIGH_AERO_BYTE_SIZE),
                "point_byte_size": int(HIGH_POINT_BYTE_SIZE),
                "levels": HIGH_LEVEL_SPECS,
            },
        },
    }


def build_final_arome_alt_bin(
    output_bin: Path,
    output_meta: Path,
    target_run: Optional[str] = None,
    threads: int = 6,
    max_hours: Optional[int] = None,
    max_blocks: Optional[int] = None,
    stop_event: Optional[threading.Event] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Stream AROME 0.025° vertical profiles from OVH S3 directly into arome_alt.bin (C mmap)."""
    t0 = time.perf_counter()
    output_bin = Path(output_bin)
    output_meta = Path(output_meta)
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    output_meta.parent.mkdir(parents=True, exist_ok=True)

    if not target_run:
        target_run, _ = detect_latest_arome_alt_s3_run(logger=logger)
    run_iso = str(target_run).replace(".", ":")
    run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    run_ts_utc = int(run_dt.timestamp())
    run_hour = run_dt.hour
    ref_00z_dt = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    eff_max = eff_max_hours_for_run_hour(run_hour) if max_hours is None else min(int(max_hours), eff_max_hours_for_run_hour(run_hour))

    n_threads = int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4
    tmp_bin = output_bin.with_suffix(".bin.tmp")

    print("=" * 88)
    print(f"🚀 BUILD AROME_ALT (C mmap + OVH S3 streaming) — Run {run_iso}")
    print(
        f"📁 Fenêtre H00..H+51 (52 h, run_hour={run_hour:02d}z, eff_max={eff_max}h) | "
        f"LOW=0.025° ({LOW_N_LAT}×{LOW_N_LON}) + HIGH=0.1° ({HIGH_N_LAT}×{HIGH_N_LON})"
    )
    print("=" * 88, flush=True)

    writer = AromeAltCWriter(
        out_bin_path=tmp_bin,
        run_ts_utc=run_ts_utc,
        run_hour=run_hour,
        n_threads=n_threads,
    )
    try:
        stream_stats = stream_arome_alt_run_to_writer(
            target_run=run_iso,
            writer=writer,
            max_hours=eff_max,
            workers=max(1, int(threads)),
            max_blocks=max_blocks,
            stop_event=stop_event,
            logger=logger,
        )
        c_stats = writer.close()
    except Exception:
        writer.close()
        if tmp_bin.exists():
            try:
                tmp_bin.unlink()
            except Exception:
                pass
        raise

    tmp_bin.replace(output_bin)

    meta = build_metadata_dict(
        run_iso=run_iso,
        run_ts_utc=run_ts_utc,
        ref_00z_dt=ref_00z_dt,
        eff_max_hours=eff_max,
        c_stats=c_stats,
    )
    tmp_meta = output_meta.with_suffix(".json.tmp")
    tmp_meta.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp_meta.replace(output_meta)

    _validate_arome_alt_bin_protobuf(output_bin, meta)

    elapsed = time.perf_counter() - t0
    print(
        f"  ✓ AROME_ALT validé Protobuf : {AROME_ALT_TOTAL_BYTES / (1024 ** 3):.2f} Gio "
        f"({c_stats['n_messages_ingested']} msgs, {stream_stats['streamed_mb']:.1f} Mo streamés, "
        f"T=[{c_stats['t_min']:.1f}, {c_stats['t_max']:.1f}]°C) en {elapsed:.1f}s "
        f"[init={c_stats['init_ms']/1000:.1f}s, decode={c_stats['decode_ms']/1000:.1f}s, scatter={c_stats['scatter_ms']/1000:.1f}s]",
        flush=True,
    )
    return {
        "runtime": run_iso,
        "output_bin": str(output_bin),
        "output_meta": str(output_meta),
        "meta": meta,
        "stream_stats": stream_stats,
        "c_stats": c_stats,
        "elapsed_s": elapsed,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Construit arome_alt.bin (LOW 0.025° + HIGH 0.1°, 52h) en C.")
    parser.add_argument("--output-dir", type=Path, default=Path("data"), help="Dossier de sortie.")
    parser.add_argument("--run", type=str, default=None, help="Run UTC explicite (ex: 2026-12-31T15:00:00Z).")
    parser.add_argument("--threads", type=int, default=6, help="Téléchargements parallèles par bloc (défaut: 6).")
    parser.add_argument("--max-hours", type=int, default=None, help="Plafond optionnel d'échéances AROME.")
    parser.add_argument("--max-blocks", type=int, default=None, help="Nombre maximal de blocs 6h (test rapide).")
    args = parser.parse_args()

    out_bin = args.output_dir / "arome_alt.bin"
    out_meta = args.output_dir / "arome_alt_metadata.json"
    build_final_arome_alt_bin(
        output_bin=out_bin,
        output_meta=out_meta,
        target_run=args.run,
        threads=args.threads,
        max_hours=args.max_hours,
        max_blocks=args.max_blocks,
    )


if __name__ == "__main__":
    main()
