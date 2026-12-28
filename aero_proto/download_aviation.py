#!/usr/bin/env python3
"""Download AROME 0.025 deg (48h default) and compile O(1) aviation Protobuf 3 binaries."""

import argparse
from datetime import datetime, timezone
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aero_proto.airports import download_and_build_airports
from aero_proto.constants import DATA_DIR
from aero_proto.grib_stream import download_and_build_aviation_binaries


def _parse_run_arg(run_str: str) -> datetime:
    cleaned = run_str.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Télécharge AROME 0.025° (OVH S3) et compile les binaires O(1) TheMeteo Aero."
    )
    parser.add_argument(
        "--hours",
        type=int,
        default=48,
        help="Horizon en heures (défaut: 48, ex: 6 pour un test rapide, 51 max).",
    )
    parser.add_argument(
        "--run",
        type=str,
        default=None,
        help="Run UTC explicite (ex: 2026-12-27T09:00:00Z). Défaut: détection auto du dernier run complet.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=7,
        help="Nombre de téléchargements GRIB2 parallèles par bloc (défaut: 7).",
    )
    parser.add_argument(
        "--skip-past-rain",
        action="store_true",
        help="Ne pas récupérer l'historique pluie J-1/J-2/J-3 (pistes en herbe).",
    )
    parser.add_argument(
        "--skip-airports",
        action="store_true",
        help="Ne pas rafraîchir le catalogue OurAirports France.",
    )
    parser.add_argument(
        "--airports-only",
        action="store_true",
        help="Mettre à jour uniquement le catalogue OurAirports sans télécharger AROME.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DATA_DIR,
        help="Dossier de sortie des binaires (défaut: aero_proto/data).",
    )
    parser.add_argument(
        "--max-new-blocks",
        type=int,
        default=None,
        help="Nombre maximal de nouveaux blocs de 6h à télécharger avant pause (reprise auto grâce au cache).",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Désactiver le cache de reprise par bloc.",
    )
    args = parser.parse_args()

    if not args.skip_airports or args.airports_only:
        download_and_build_airports(out_dir=args.out_dir)
    if args.airports_only:
        return

    hours = max(6, min(51, int(args.hours)))
    run_dt = _parse_run_arg(args.run) if args.run else None

    meta = download_and_build_aviation_binaries(
        target_hours=hours,
        run_dt=run_dt,
        workers=args.workers,
        skip_past_rain=args.skip_past_rain,
        out_dir=args.out_dir,
        use_cache=not args.no_cache,
        max_new_blocks=args.max_new_blocks,
    )
    if meta.get("partial"):
        print(f"\n=== Lot en cache terminé (prochain bloc : {meta['next_block']}) ===")
        return
    print("\n=== Résumé O(1) ===")
    print(f"  Run UTC         : {meta['sfc']['run_utc']}")
    print(f"  Heures          : {meta['sfc']['n_hours']}h (H+{meta['sfc']['first_step_hour']}..H+{meta['sfc']['first_step_hour'] + meta['sfc']['n_hours'] - 1})")
    print(f"  Surface (SFC)   : {meta['sfc']['file_size_bytes']:,} octets ({meta['sfc']['point_byte_size']} B/pt, {meta['sfc']['spatial_shape']})")
    print(f"  Profil (PROF)   : {meta['prof']['file_size_bytes']:,} octets ({meta['prof']['point_byte_size']} B/pt, {meta['prof']['spatial_shape']})")
    print(f"  Débit moyen     : {meta['stats']['avg_mb_s']} MB/s ({meta['stats']['streamed_mb']} MB en {meta['stats']['elapsed_s']}s)")


if __name__ == "__main__":
    main()
