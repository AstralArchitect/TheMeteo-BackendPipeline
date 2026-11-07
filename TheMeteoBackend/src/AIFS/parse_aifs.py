#!/usr/bin/env python3
"""
Script principal de parsing ECMWF AIFS Ensemble Long Terme (J+8 à J+14).
Exécute la chaîne complète :
  1. Calcul point-par-point des scénarios physiques locaux (1 038 240 points x 7 jours x 3 scénarios)
     - Regroupement de tous les membres pluvieux (mm/h >= 0.1) en un seul scénario
     - Traitement 100% individuel au point p (aucun découpage en blocs surfaciques)
  2. Injection directe par offsets déterministes dans 'global_extended_forecast.bin' (0 fichier .npy créé)
"""

import sys
import time
from pathlib import Path
from typing import Optional, Dict, Any

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.AIFS.generate_aifs_global_forecast import (
    run_global_forecast_generation,
    parse_aifs_stream,
)


def parse_aifs_full(
    grib_path: Optional[Path] = None,
    aifs_dir: Optional[Path] = None,
    output_bin_path: Optional[Path] = None,
    delete_grib_after: bool = False
) -> Dict[str, Any]:
    if aifs_dir is None:
        from src.utils.ram_storage import get_ram_base_dir
        aifs_dir = get_ram_base_dir("aifs")
    if output_bin_path is None:
        from src.utils.ram_storage import get_ram_path
        output_bin_path = get_ram_path("global_extended_forecast.bin")
    if grib_path is None:
        from src.utils.ram_storage import get_ram_path
        tmp_cand = get_ram_path("aifs_ensemble.grib")
        disk_cand = Path("data/aifs_ensemble.grib")
        grib_path = tmp_cand if tmp_cand.exists() else disk_cand

    t_start = time.time()
    print("=" * 88)
    print(f"🚀 PARSING COMPLET AIFS ENSEMBLE LONG TERME (J+8 À J+14) : {grib_path}")
    print("=" * 88)

    if not grib_path.exists():
        raise FileNotFoundError(
            f"Fichier GRIB AIFS introuvable : {grib_path}. Exécutez 'python src/download_scripts/download_ifs.py --no-ifs' d'abord."
        )

    try:
        print("\n--- Calcul Point-par-Point & Injection Directe par Offsets AIFS ---")
        meta = run_global_forecast_generation(
            grib_path=grib_path,
            aifs_dir=aifs_dir,
            output_bin_path=output_bin_path
        )
    finally:
        if delete_grib_after and grib_path.exists():
            try:
                grib_sz_gb = grib_path.stat().st_size / (1024 ** 3)
                grib_path.unlink()
                print(f"🧹 [AIFS] GRIB supprimé ({grib_path}) : {grib_sz_gb:.1f} Go libérés.")
                idx_f = Path(str(grib_path) + ".idx.json")
                if idx_f.exists():
                    idx_f.unlink()
            except Exception as e:
                print(f"⚠️ [AIFS] Erreur suppression GRIB : {e}")

    elapsed = time.time() - t_start
    print("\n" + "=" * 88)
    print(f"✅ PARSING & INJECTION DIRECTE AIFS TERMINÉS AVEC SUCCÈS en {elapsed:.2f}s !")
    print("=" * 88)
    return meta


if __name__ == "__main__":
    parse_aifs_full()
