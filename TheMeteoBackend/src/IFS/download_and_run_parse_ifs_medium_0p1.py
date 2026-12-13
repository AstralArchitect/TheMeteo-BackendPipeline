#!/usr/bin/env python3
"""
Pilote Python pour IFS Moyen Terme 0.1° (maillage variable 2,841,504 pts) :
  1. Resout le dernier run 0p1/enfo complet (H+36..H+204)
  2. Charge le masque du maillage variable (terres+iles 0.1°, oceans 0.5°)
  3. Telecharge en streaming borne (prefetch=2 pas d'avance) avec AdaptiveBandwidthController
     et parse chaque echeance en C pur (50 membres, dont precipitations tp et chutes de neige sf)
     dans l'ordre chronologique exact pour la decumulation.
  4. Supprime chaque .grib2 immediatement apres parsing (zero saturation /dev/shm)
     et ecrit data_mid_raw.npy + metadata.json en RAM (/tmp/themeteo_ram/ifs_medium_0p1/<run>/).
"""

import argparse
import json
import logging
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.c_bridge.mid_term import MID_TERM_POINT_DTYPE, create_mid_term_parser
from src.c_bridge.serializer import MediumBinStream
from src.download_scripts.download_ifs import (
    DEFAULT_MAX_RETRIES,
    FAST_STRIPED_MIRRORS,
    AdaptiveBandwidthController,
)
from src.download_scripts.download_ifs_medium import (
    compute_medium_steps,
    download_ifs_medium_step,
    resolve_latest_complete_medium_run,
)
from src.utils.ram_storage import get_ram_base_dir
from src.utils.variable_mesh_0p1 import load_or_build_variable_mesh_0p1


def download_and_parse_ifs_medium_0p1(
    output_root: Optional[Path] = None,
    grib_cache_root: Optional[Path] = None,
    source: str = "google",
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    dl_threads: int = 4,
    span_workers: int = 20,
    c_threads: int = 0,
    prefetch: int = 3,
    keep_grib: bool = False,
    force_download: bool = False,
    direct_bin_path: Optional[Path] = None,
    stream_to_bin: bool = True,
) -> Path:
    t_start = time.perf_counter()

    ram_base = get_ram_base_dir()
    if output_root is None:
        output_root = ram_base / "ifs_medium_0p1"
    if grib_cache_root is None:
        grib_cache_root = ram_base / "ifs_medium_0p1_grib_cache"

    mirrors_pref = [source] + [m for m in FAST_STRIPED_MIRRORS if m != source]
    ymd, run_hour = resolve_latest_complete_medium_run(
        date_arg=date_arg,
        time_arg=time_arg,
        resolution="0p1",
        mirrors=mirrors_pref,
    )
    steps, target_3h_steps = compute_medium_steps(run_hour)
    n_steps = len(steps)

    mesh = load_or_build_variable_mesh_0p1()
    active_indices = mesh["active_indices"]
    n_points = int(active_indices.size)

    run_tag = f"{ymd}_{run_hour:02d}z"
    run_out_dir = Path(output_root) / run_tag
    run_out_dir.mkdir(parents=True, exist_ok=True)
    grib_dir = Path(grib_cache_root) / run_tag
    grib_dir.mkdir(parents=True, exist_ok=True)

    run_dt = datetime.strptime(ymd, "%Y%m%d").replace(hour=run_hour, tzinfo=timezone.utc)
    day0_midnight_utc = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    print("=" * 88, flush=True)
    print(f"PARSE IFS MOYEN TERME 0.1° (C core) — Run {ymd} {run_hour:02d}z | {n_steps} pas ({steps[0]}h..{steps[-1]}h)", flush=True)
    print(f"Maillage : Variable 0.1°/0.5° ({n_points:,} pts) | Prefetch={prefetch} | Cible={run_out_dir}", flush=True)
    print("=" * 88, flush=True)

    out_npy = run_out_dir / "data_mid_raw.npy"
    out_meta = run_out_dir / "metadata.json"
    target_bin = Path(direct_bin_path) if direct_bin_path is not None else (ram_base / "ifs_medium_term_0p1.bin")
    hour_offsets = [int(s + run_hour) for s in target_3h_steps]

    arr_out: Optional[np.memmap] = None
    step_buf: Optional[np.ndarray] = None
    bin_stream: Optional[MediumBinStream] = None
    stream_res: Optional[Dict[str, Any]] = None

    if stream_to_bin:
        step_buf = np.empty(n_points, dtype=MID_TERM_POINT_DTYPE)
        bin_stream = MediumBinStream(
            target_bin,
            n_points=n_points,
            reference_00z_ts=reference_00z_ts,
            target_steps=target_3h_steps,
            hour_offsets=hour_offsets,
            n_threads=c_threads,
        )
        print(
            f"⚡ Streaming direct dans .bin active : {target_bin} "
            f"({bin_stream.layout['total_bytes'] / (1024**3):.2f} Go, zero data_mid_raw.npy)",
            flush=True,
        )
    else:
        arr_out = np.lib.format.open_memmap(
            str(out_npy),
            mode="w+",
            dtype=MID_TERM_POINT_DTYPE,
            shape=(n_steps, n_points),
        )

    logger = logging.getLogger("ifs_mid_0p1_dl")
    controller = AdaptiveBandwidthController(
        model_label="IFS-0p1-Medium",
        initial_source=source,
        min_threads=2,
        max_threads=max(2, min(8, dl_threads)),
        reuse_calibration=False,
        logger=logger,
    )
    abort_event = threading.Event()

    t_dl_sum = 0.0
    t_c_sum = 0.0
    total_dl_bytes = 0
    step_timings: List[Dict[str, Any]] = []

    use_interm_fallback = (run_hour in (6, 18)) and any(s > 144 for s in steps)
    base_ymd: Optional[str] = None
    base_run: Optional[int] = None
    base_grib_dir: Optional[Path] = None
    step_offset = 6
    if use_interm_fallback:
        base_dt = run_dt - timedelta(hours=step_offset)
        base_ymd = base_dt.strftime("%Y%m%d")
        base_run = base_dt.hour
        base_grib_dir = Path(grib_cache_root) / f"{run_tag}_base_{base_ymd}_{base_run:02d}z"
        base_grib_dir.mkdir(parents=True, exist_ok=True)
        print(
            f"ℹ️  Run intermediaire {run_hour:02d}z : H+150..H+{steps[-1]} completes via run {base_ymd} {base_run:02d}z (+{step_offset}h)",
            flush=True,
        )

    # Liste ordonnee des jobs de telechargement/parsing :
    # (job_id, target_idx, target_step, dl_ymd, dl_run, dl_step, dl_dir, is_pivot)
    parse_jobs: List[Tuple[str, Optional[int], int, str, int, int, Path, bool]] = []
    pivot_inserted = False
    for idx_s, s in enumerate(steps):
        if use_interm_fallback and s > 144 and base_ymd is not None and base_run is not None and base_grib_dir is not None:
            if not pivot_inserted:
                parse_jobs.append((
                    "pivot_144",
                    None,
                    144,
                    base_ymd,
                    base_run,
                    144 + step_offset,
                    base_grib_dir,
                    True,
                ))
                pivot_inserted = True
            parse_jobs.append((
                f"step_{s}",
                idx_s,
                s,
                base_ymd,
                base_run,
                s + step_offset,
                base_grib_dir,
                False,
            ))
        else:
            parse_jobs.append((
                f"step_{s}",
                idx_s,
                s,
                ymd,
                run_hour,
                s,
                grib_dir,
                False,
            ))

    with create_mid_term_parser(
        "ifs",
        max_points=1801 * 3600,
        max_ens_members=50,
        n_threads=c_threads,
    ) as parser:
        parser.set_active_mask(active_indices)
        prev_s: Optional[int] = None

        with ThreadPoolExecutor(max_workers=max(1, prefetch), thread_name_prefix="IFSMid0p1DL") as pool:
            pending_futs: Dict[str, Any] = {}
            next_submit = 0

            def _submit_next():
                nonlocal next_submit
                if next_submit < len(parse_jobs):
                    job_id, _, _, dl_ymd, dl_run, dl_step, dl_dir, _ = parse_jobs[next_submit]
                    next_submit += 1
                    pending_futs[job_id] = pool.submit(
                        download_ifs_medium_step,
                        dl_step,
                        dl_ymd,
                        dl_run,
                        dl_dir,
                        controller.preferred_source,
                        DEFAULT_MAX_RETRIES,
                        force_download,
                        "0p1",
                        span_workers,
                        controller,
                        abort_event,
                        not keep_grib,
                    )

            for _ in range(max(1, prefetch)):
                _submit_next()

            try:
                for job_id, target_idx, s, _, dl_run, dl_step, _, is_pivot in parse_jobs:
                    fut = pending_futs.pop(job_id)
                    dl_res = fut.result()
                    _submit_next()

                    if not dl_res["from_cache"]:
                        controller.on_step_completed(
                            dl_step,
                            dl_res["total_bytes"] / (1024.0 * 1024.0),
                            dl_res["total_s"],
                            str(grib_dir),
                            0,
                        )
                    t_dl_sum += dl_res["total_s"]
                    total_dl_bytes += dl_res["total_bytes"]

                    mem_buf = dl_res.get("enfo_bytes_data")
                    if mem_buf is not None:
                        enfo_buf = mem_buf
                    else:
                        grib_path = Path(dl_res["enfo_path"])
                        enfo_buf = grib_path.read_bytes()
                        if not keep_grib and grib_path.exists():
                            try:
                                os.remove(grib_path)
                            except Exception:
                                pass

                    if is_pivot:
                        parser.reset_run()
                        pivot_scratch = np.empty(n_points, dtype=MID_TERM_POINT_DTYPE)
                        _, st_piv = parser.parse_step(144, 3.0, {"enfo": enfo_buf}, out=pivot_scratch)
                        del enfo_buf, pivot_scratch
                        t_c_sum += st_piv["total_ms"] / 1000.0
                        prev_s = 144
                        print(
                            f"  PIVOT | {dl_res['mirror']:>6} {dl_res['total_bytes']/(1024*1024):6.1f}Mo ({dl_res['total_s']:4.1f}s) | "
                            f"Recalage decumul {base_run:02d}z H+{dl_step:03d}h (C={st_piv['total_ms']:6.1f}ms)",
                            flush=True,
                        )
                        continue

                    dt_h = float(s - prev_s) if prev_s is not None else 3.0
                    prev_s = s
                    if bin_stream is not None and step_buf is not None:
                        _, st = parser.parse_step(s, dt_h, {"enfo": enfo_buf}, out=step_buf)
                        del enfo_buf
                        bin_stream.push_step(s, step_buf)
                    else:
                        assert arr_out is not None
                        _, st = parser.parse_step(s, dt_h, {"enfo": enfo_buf}, out=arr_out[target_idx])
                        del enfo_buf

                    t_c_sum += st["total_ms"] / 1000.0
                    step_timings.append({
                        "step": s,
                        "mirror": dl_res["mirror"],
                        "mb": dl_res["total_bytes"] / (1024.0 * 1024.0),
                        "dl_s": dl_res["total_s"],
                        "c_ms": st["total_ms"],
                        "members": st["n_ens_members_found"],
                    })

                    fb_tag = f" [fallback {base_run:02d}z H+{dl_step:03d}h]" if dl_run != run_hour else ""
                    print(
                        f"  H+{s:03d}h | {dl_res['mirror']:>6} {dl_res['total_bytes']/(1024*1024):6.1f}Mo ({dl_res['total_s']:4.1f}s) | "
                        f"C={st['total_ms']:6.1f}ms (dec={st['decode_ms']:5.1f} comp={st['compute_ms']:5.1f}) | "
                        f"mem={st['n_ens_members_found']:2d}/50 | T=[{st['t_min']:5.1f},{st['t_max']:5.1f}]° | "
                        f"PoPmax={st['pop_max']:3.0f}%{fb_tag}",
                        flush=True,
                    )
            except Exception:
                abort_event.set()
                if bin_stream is not None:
                    bin_stream.abort()
                raise

    if bin_stream is not None:
        stream_res = bin_stream.finish()
        del step_buf
    elif arr_out is not None:
        arr_out.flush()
        del arr_out

    if not keep_grib:
        try:
            grib_dir.rmdir()
        except Exception:
            pass
        if base_grib_dir is not None:
            try:
                base_grib_dir.rmdir()
            except Exception:
                pass

    meta_dict = {
        "model": "ifs_medium_0p1",
        "ymd": ymd,
        "run_hour": run_hour,
        "run_datetime_utc": run_dt.strftime("%Y-%m-%dT%H:00:00Z"),
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "steps": steps,
        "target_steps": target_3h_steps,
        "n_steps": n_steps,
        "n_points": n_points,
        "mesh_type": "variable_tile_1deg_0p1_0p5",
        "total_dl_gb": total_dl_bytes / (1024.0 ** 3),
        "c_parse_s": t_c_sum,
        "wall_s": time.perf_counter() - t_start,
        "streamed_bin": bool(stream_res is not None),
    }
    if stream_res is not None:
        meta_dict["bin_path"] = str(target_bin)
        meta_dict["point_byte_size"] = int(stream_res["point_byte_size"])
        meta_dict["total_file_size_bytes"] = int(stream_res["total_bytes"])
        meta_dict["stream_write_s"] = float(stream_res["elapsed_ms"]) / 1000.0
    if use_interm_fallback and base_ymd is not None and base_run is not None:
        meta_dict["fallback_parent_run"] = f"{base_ymd}_{base_run:02d}z"
    with open(out_meta, "w", encoding="utf-8") as f:
        json.dump(meta_dict, f, indent=2, ensure_ascii=False)

    wall_s = time.perf_counter() - t_start
    dest_label = str(target_bin) if stream_res is not None else str(out_npy)
    print(
        f"✓ Parsing IFS Moyen Terme 0.1° termine en {wall_s:.2f}s "
        f"(Volume={total_dl_bytes/(1024**3):.2f} Go | Parse C={t_c_sum:.2f}s) -> {dest_label}",
        flush=True,
    )
    return run_out_dir


def main() -> int:
    ap = argparse.ArgumentParser(description="Telecharge et parse IFS Moyen Terme 0.1° (C core)")
    ap.add_argument("--output-root", type=str, default=None)
    ap.add_argument("--grib-cache", type=str, default=None)
    ap.add_argument("--source", type=str, default="google", choices=["google", "ecmwf", "aws"])
    ap.add_argument("--date", type=str, default=None)
    ap.add_argument("--time", type=int, default=None, choices=[0, 6, 12, 18])
    ap.add_argument("--dl-threads", type=int, default=4)
    ap.add_argument("--span-workers", type=int, default=20)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--prefetch", type=int, default=3)
    ap.add_argument("--keep-grib", action="store_true")
    ap.add_argument("--force-download", action="store_true")
    ap.add_argument("--output-bin", type=str, default=None)
    ap.add_argument("--write-raw-npy", action="store_true", help="Desactive le streaming .bin et ecrit data_mid_raw.npy")
    args = ap.parse_args()

    download_and_parse_ifs_medium_0p1(
        output_root=Path(args.output_root) if args.output_root else None,
        grib_cache_root=Path(args.grib_cache) if args.grib_cache else None,
        source=args.source,
        date_arg=args.date,
        time_arg=args.time,
        dl_threads=args.dl_threads,
        span_workers=args.span_workers,
        c_threads=args.threads,
        prefetch=args.prefetch,
        keep_grib=args.keep_grib,
        force_download=args.force_download,
        direct_bin_path=Path(args.output_bin) if args.output_bin else None,
        stream_to_bin=not args.write_raw_npy,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
