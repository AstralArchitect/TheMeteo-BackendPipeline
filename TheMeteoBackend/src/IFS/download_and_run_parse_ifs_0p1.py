#!/usr/bin/env python3
"""
Pilote Python pour IFS Short 0.1° :
  1. Telechargement multi-miroirs (download_ifs_short_0p1.py)
  2. Parsing en C (libthemeteo.so via create_short_term_parser("ifs"))
  3. Ecriture directe en RAM tmpfs (data_3h.npy + metadata.json) puis purge des GRIB bruts
"""

import argparse
import json
import logging
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "TheMeteoBackend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from src.c_bridge import SHORT_TERM_POINT_DTYPE, create_short_term_parser
from src.download_scripts.download_ifs_short_0p1 import download_ifs_short_0p1_all
from src.utils.ram_storage import get_ram_path
from src.utils.variable_mesh_0p1 import load_or_build_variable_mesh_0p1


def parse_ifs_0p1_downloaded(
    ymd: str,
    run_hour: int,
    dl_results: Dict[int, Dict[str, Any]],
    dl_summary: Dict[str, Any],
    output_root: Optional[Path] = None,
    c_threads: int = 0,
    use_variable_mesh: bool = True,
    keep_grib: bool = False,
) -> Path:
    """
    Parse en C les fichiers GRIB2 IFS 0.1° deja telecharges vers data_3h.npy + metadata.json,
    puis purge les GRIB bruts en RAM. Retourne le dossier du run (<output_root>/<YYYYMMDD_HHz>).
    """
    t_total_0 = time.perf_counter()

    if output_root is None:
        output_root = get_ram_path("ifs_short_0p1")
    output_root = Path(output_root)
    output_root.mkdir(parents=True, exist_ok=True)

    steps: List[int] = dl_summary["steps"]
    grib_run_dir: Path = Path(dl_summary["cache_dir"])

    # 2. Masque maillage variable (terres + iles en 0.1° / oceans en 0.5°) ou grille complete 0.1°
    active_indices: Optional[np.ndarray] = None
    if use_variable_mesh:
        mesh = load_or_build_variable_mesh_0p1()
        active_indices = mesh["active_indices"]
        n_points = int(active_indices.size)
    else:
        n_points = 1801 * 3600

    run_tag = f"{ymd}_{run_hour:02d}z"
    run_out_dir = output_root / run_tag
    run_out_dir.mkdir(parents=True, exist_ok=True)
    npy_path = run_out_dir / "data_3h.npy"

    print("=" * 88)
    print(f"PARSE IFS SHORT 0.1° (C core) — Run {ymd} {run_hour:02d}z | {len(steps)} steps (0h..{steps[-1]}h)")
    print(f"Maillage : {'Variable 0.1°/0.5°' if use_variable_mesh else 'Global 0.1°'} ({n_points:,} pts)")
    print(f"Sortie   : {run_out_dir}")
    print("=" * 88)

    # 3. Pre-allocation memmap directe de data_3h.npy (zero copie en RAM)
    data_3h = np.lib.format.open_memmap(
        str(npy_path),
        mode="w+",
        dtype=SHORT_TERM_POINT_DTYPE,
        shape=(len(steps), n_points),
    )

    step_timings: List[Dict[str, Any]] = []
    t_parse_0 = time.perf_counter()

    try:
        with create_short_term_parser(
            "ifs",
            max_points=1801 * 3600,
            max_ens_members=50,
            n_threads=c_threads,
        ) as c_parser:
            if active_indices is not None:
                c_parser.set_active_mask(active_indices)

            for idx, s in enumerate(steps):
                r = dl_results[s]
                arr, st = c_parser.parse_step_files(
                    step_hours=s,
                    dt_hours=3.0,
                    file_paths={"oper": r["oper_path"], "enfo": r["enfo_path"]},
                    out=data_3h[idx],
                )
                assert arr.size == n_points
                step_timings.append({
                    "step": int(s),
                    "scan_ms": st["scan_ms"],
                    "decode_ms": st["decode_ms"],
                    "compute_ms": st["compute_ms"],
                    "total_ms": st["total_ms"],
                    "n_ens_members": st["n_ens_members_found"],
                })
                print(
                    f"  H+{s:03d}h | decode={st['decode_ms']:5.1f}ms | comp={st['compute_ms']:5.1f}ms | "
                    f"total={st['total_ms']:5.1f}ms | mem={st['n_ens_members_found']:2d}/50 | "
                    f"T=[{st['t_min']:.1f},{st['t_max']:.1f}]° | PoPmax={st['pop_max']:.0f}%"
                )

        data_3h.flush()
    finally:
        del data_3h

    parse_wall_s = time.perf_counter() - t_parse_0

    # 4. Ecriture metadata.json du run parse
    meta = {
        "model": "IFS_0P1",
        "ymd": ymd,
        "run_hour": int(run_hour),
        "run_datetime_utc": f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}T{run_hour:02d}:00:00Z",
        "steps": [int(s) for s in steps],
        "n_points": int(n_points),
        "use_variable_mesh": bool(use_variable_mesh),
        "download_summary": {
            "resolve_s": dl_summary["resolve_s"],
            "dl_wall_s": dl_summary["dl_wall_s"],
            "total_bytes": dl_summary["total_bytes"],
            "agg_mbps": dl_summary["agg_mbps"],
            "mirror_counts": dl_summary["mirror_counts"],
        },
        "parse_wall_s": parse_wall_s,
        "step_timings": step_timings,
    }
    with open(run_out_dir / "metadata.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)

    # 5. Purge immediate des GRIB bruts en RAM
    if not keep_grib and grib_run_dir.exists():
        shutil.rmtree(grib_run_dir, ignore_errors=True)

    total_s = time.perf_counter() - t_total_0
    print(
        f"\n✓ Parsing IFS 0.1° termine en {total_s:.2f}s "
        f"(DL: {dl_summary['dl_wall_s']:.2f}s | Parse C: {parse_wall_s:.2f}s) -> {npy_path}"
    )
    return run_out_dir


def download_and_parse_ifs_0p1(
    output_root: Optional[Path] = None,
    source: str = "google",
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    max_step: int = 0,
    threads: int = 8,
    c_threads: int = 0,
    use_variable_mesh: bool = True,
    keep_grib: bool = False,
    force_download: bool = False,
) -> Path:
    """
    Telecharge le run IFS 0.1° Court Terme et le parse en C directement dans tmpfs.
    Retourne le chemin du dossier de run cree (<output_root>/<YYYYMMDD_HHz>).
    """
    grib_cache_root = get_ram_path("_tmp_ifs_0p1_grib")

    # 1. Telechargement multi-miroirs 0p1
    ymd, run_hour, dl_results, dl_summary = download_ifs_short_0p1_all(
        cache_root=grib_cache_root,
        source=source,
        date_arg=date_arg,
        time_arg=time_arg,
        max_step_override=max_step,
        threads=threads,
        force_download=force_download,
    )
    return parse_ifs_0p1_downloaded(
        ymd=ymd,
        run_hour=run_hour,
        dl_results=dl_results,
        dl_summary=dl_summary,
        output_root=output_root,
        c_threads=c_threads,
        use_variable_mesh=use_variable_mesh,
        keep_grib=keep_grib,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Download + Parse C IFS Short 0.1° vers tmpfs.")
    parser.add_argument("--output-root", type=str, default=None, help="Dossier de sortie tmpfs (defaut: RAM)")
    parser.add_argument("--source", choices=["google", "ecmwf", "aws", "azure"], default="google")
    parser.add_argument("--date", type=str, default=None, help="Date YYYYMMDD")
    parser.add_argument("--time", type=int, choices=[0, 6, 12, 18], default=None, help="Run UTC")
    parser.add_argument("--max-step", type=int, default=0, help="Echeance max (defaut: 60 - run_time)")
    parser.add_argument("--threads", type=int, default=8, help="Threads download")
    parser.add_argument("--c-threads", type=int, default=0, help="Threads OpenMP C (0=auto)")
    parser.add_argument("--full-grid", action="store_true", help="Desactiver le maillage variable (6.48M pts)")
    parser.add_argument("--keep-grib", action="store_true", help="Conserver les GRIB bruts apres parsing")
    parser.add_argument("--force-download", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    download_and_parse_ifs_0p1(
        output_root=Path(args.output_root) if args.output_root else None,
        source=args.source,
        date_arg=args.date,
        time_arg=args.time,
        max_step=args.max_step,
        threads=args.threads,
        c_threads=args.c_threads,
        use_variable_mesh=not args.full_grid,
        keep_grib=args.keep_grib,
        force_download=args.force_download,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
