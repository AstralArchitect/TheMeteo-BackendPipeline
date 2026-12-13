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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.c_bridge.mid_term import MID_TERM_POINT_DTYPE, create_mid_term_parser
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
    span_workers: int = 6,
    c_threads: int = 0,
    prefetch: int = 2,
    keep_grib: bool = False,
    force_download: bool = False,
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

    with create_mid_term_parser(
        "ifs",
        max_points=1801 * 3600,
        max_ens_members=50,
        n_threads=c_threads,
    ) as parser:
        parser.set_active_mask(active_indices)
        prev_s: Optional[int] = None

        with ThreadPoolExecutor(max_workers=max(1, prefetch), thread_name_prefix="IFSMid0p1DL") as pool:
            pending_futs: Dict[int, Any] = {}
            next_submit = 0

            def _submit_next():
                nonlocal next_submit
                if next_submit < n_steps:
                    s_val = steps[next_submit]
                    next_submit += 1
                    pending_futs[s_val] = pool.submit(
                        download_ifs_medium_step,
                        s_val,
                        ymd,
                        run_hour,
                        grib_dir,
                        controller.preferred_source,
                        DEFAULT_MAX_RETRIES,
                        force_download,
                        "0p1",
                        span_workers,
                        controller,
                        abort_event,
                    )

            for _ in range(max(1, prefetch)):
                _submit_next()

            try:
                for idx_s, s in enumerate(steps):
                    fut = pending_futs.pop(s)
                    dl_res = fut.result()
                    _submit_next()

                    if not dl_res["from_cache"]:
                        controller.on_step_completed(
                            s,
                            dl_res["total_bytes"] / (1024.0 * 1024.0),
                            dl_res["total_s"],
                            str(grib_dir),
                            0,
                        )
                    t_dl_sum += dl_res["total_s"]
                    total_dl_bytes += dl_res["total_bytes"]

                    grib_path = Path(dl_res["enfo_path"])
                    enfo_buf = grib_path.read_bytes()
                    if not keep_grib and grib_path.exists():
                        try:
                            os.remove(grib_path)
                        except Exception:
                            pass

                    dt_h = float(s - prev_s) if prev_s is not None else 3.0
                    prev_s = s
                    _, st = parser.parse_step(s, dt_h, {"enfo": enfo_buf}, out=arr_out[idx_s])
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

                    print(
                        f"  H+{s:03d}h | {dl_res['mirror']:>6} {dl_res['total_bytes']/(1024*1024):6.1f}Mo ({dl_res['total_s']:4.1f}s) | "
                        f"C={st['total_ms']:6.1f}ms (dec={st['decode_ms']:5.1f} comp={st['compute_ms']:5.1f}) | "
                        f"mem={st['n_ens_members_found']:2d}/50 | T=[{st['t_min']:5.1f},{st['t_max']:5.1f}]° | "
                        f"PoPmax={st['pop_max']:3.0f}%",
                        flush=True,
                    )
            except Exception:
                abort_event.set()
                raise

    arr_out.flush()
    del arr_out

    if not keep_grib:
        try:
            grib_dir.rmdir()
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
    }
    with open(out_meta, "w", encoding="utf-8") as f:
        json.dump(meta_dict, f, indent=2, ensure_ascii=False)

    wall_s = time.perf_counter() - t_start
    print(
        f"✓ Parsing IFS Moyen Terme 0.1° termine en {wall_s:.2f}s "
        f"(Volume={total_dl_bytes/(1024**3):.2f} Go | Parse C={t_c_sum:.2f}s) -> {out_npy}",
        flush=True,
    )
    return run_out_dir


def main() -> int:
    ap = argparse.ArgumentParser(description="Telecharge et parse IFS Moyen Terme 0.1° (C core)")
    ap.add_argument("--output-root", type=str, default=None)
    ap.add_argument("--grib-cache", type=str, default=None)
    ap.add_argument("--source", type=str, default="google", choices=["google", "ecmwf", "aws"])
    ap.add_argument("--date", type=str, default=None)
    ap.add_argument("--time", type=int, default=None, choices=[0, 12])
    ap.add_argument("--dl-threads", type=int, default=4)
    ap.add_argument("--span-workers", type=int, default=6)
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--prefetch", type=int, default=2)
    ap.add_argument("--keep-grib", action="store_true")
    ap.add_argument("--force-download", action="store_true")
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
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
