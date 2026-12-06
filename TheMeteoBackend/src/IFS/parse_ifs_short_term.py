#!/usr/bin/env python3
"""
Script de traitement court terme ECMWF IFS Ensemble (H+00 à H+48).
Approche déterministe haute réactivité "AROME-like" (sans centiles P10/P90) :
  • Extraction des variables physiques directes à haute certitude
  • Détection directe des orages (codes 95/96) et du risque d'orage (%)
  • Averses de pluie (80/81/82) vs Pluie continue (61/63/65)
  • Bruine (51), Brouillard (45/48), Brume (10)
  • Chutes de neige (71/73/75/85/86), Pluie & neige mêlées (68/69/83), Pluie verglaçante (66/67)
"""

import sys
from pathlib import Path
from typing import Tuple, Union, Optional, Dict, Any
import json
from datetime import datetime, timezone, timedelta
import numpy as np

# Compatibilité exécution directe ou en module package
project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    from src.IFS.parse_ifs_utils import parse_ifs_parallel_stream, find_grid_indices, get_grib_base_time
except ImportError:
    try:
        from IFS.parse_ifs_utils import parse_ifs_parallel_stream, find_grid_indices, get_grib_base_time
    except ImportError:
        from parse_ifs_utils import parse_ifs_parallel_stream, find_grid_indices, get_grib_base_time

grib_path = "data/ifs_medium_term.grib"



# ==============================================================================
# ALGORITHME WMO DÉTERMINISTE COURT TERME (H+00 À H+48 - AROME-LIKE)
# ==============================================================================

def set_ifs_wmo_short_term(step_data: Dict[str, np.ndarray]) -> Tuple[np.ndarray, np.ndarray]:
    """
    Détermine le code WMO déterministe court terme IFS par vectorisation NumPy pure (0 boucle, 0 overhead).
    Détection directe des orages (codes WMO 95/96/99) via CAPE + dynamique convective, sans probabilité d'orage (0.0%).
    
    Entrée :
      • step_data : Dictionnaire des matrices 2D/3D du pas de temps.
    
    Sorties :
      • wmo_grid               : Matrice 2D [lat, lon] d'entiers (Codes WMO 0 à 99)
      • thunderstorm_prob_grid : Matrice 2D [lat, lon] de flottants (0.0% constant)
    """
    temp = step_data['temperature']
    humidity = step_data['relative_humidity']
    wind_speed = step_data['wind_speed']
    gust_speed = step_data['wind_gust_speed']
    total_precip = step_data['total_precipitation']
    snow_precip = step_data['snow_precipitation']
    cloud_cover = step_data['total_cloud_cover']
    cape = step_data['cape']  # Cube 3D [50 membres, lat, lon] ou 2D
    
    cape0 = cape[0] if cape.ndim == 3 else cape
    storm_prob = np.zeros_like(temp, dtype=np.float32)

    wmo = np.zeros_like(temp, dtype=np.int32)

    # 1. Caractère convectif de la masse d'air (rafales ou instabilité marquée)
    is_convective = ((gust_speed - wind_speed) > 6.0) | (gust_speed > 16.0) | (cape0 >= 300.0)

    # 2. PRÉCIPITATIONS ACTIVES (total_precip >= 0.05 mm/h)
    precip = (total_precip >= 0.05)

    # A. Diagnostic des variables d'altitude déterministes (w700, w500, t850, t500)
    w700 = step_data.get('w_700')
    w700_0 = w700[0] if (w700 is not None and getattr(w700, 'ndim', 0) == 3) else w700
    has_w700 = w700_0 is not None

    t850 = step_data.get('t_850')
    t850_0 = t850[0] if (t850 is not None and getattr(t850, 'ndim', 0) == 3) else t850
    t500 = step_data.get('t_500')
    t500_0 = t500[0] if (t500 is not None and getattr(t500, 'ndim', 0) == 3) else t500
    has_levels = (t850_0 is not None) and (t500_0 is not None)
    
    dt_850_500 = (t850_0 - t500_0) if has_levels else np.zeros_like(temp)
    has_dyn_updraft = (w700_0 <= -0.3) if has_w700 else False

    # 1. Caractère convectif de la masse d'air (rafales, forte CAPE ou ascendance dynamique verticale)
    is_convective = is_convective | (has_dyn_updraft if isinstance(has_dyn_updraft, np.ndarray) else False)

    # 2. Déclenchement orageux déterministe
    storm_trigger = (cape0 >= 800.0) | ((cape0 >= 400.0) & (has_dyn_updraft if isinstance(has_dyn_updraft, np.ndarray) else False))
    storm = precip & storm_trigger & (total_precip >= 0.5) & is_convective

    # 3. Discrimination sévérité : Orage fort (99) / Grêle (96) vs Orage standard (95)
    # Grêle / grésil (WMO 96)
    is_hail = storm & (
        ((temp <= 3.0) & (snow_precip > 0.1)) |
        ((cape0 >= 1200.0) & (w700_0 <= -0.4 if has_w700 else False) & (dt_850_500 >= 28.0) & (temp <= 6.0))
    )
    # Orage violent / fort (WMO 99)
    severe_criteria = (
        (total_precip >= 5.0) |
        (gust_speed >= 25.0) |
        (cape0 >= 1800.0) |
        ((w700_0 <= -0.4 if has_w700 else False) & (cape0 >= 1000.0)) |
        ((dt_850_500 >= 28.0) & (w700_0 <= -0.2 if has_w700 else False) & (total_precip >= 3.0))
    )
    is_severe_storm = storm & ~is_hail & severe_criteria

    wmo[is_hail] = 96                              # Orage avec grêle/grésil
    wmo[is_severe_storm] = 99                      # Orage violent avec forte pluie/rafales
    wmo[storm & ~is_hail & ~is_severe_storm] = 95  # Orage standard faible à modéré

    non_storm = precip & ~storm

    # B. Neige pure
    snow_ratio = snow_precip / np.maximum(total_precip, 0.01)
    snow = non_storm & ((snow_ratio > 0.50) | ((temp <= 0.5) & (snow_precip > 0.0)))
    
    # Averses de neige (régime convectif) vs Neige continue
    wmo[snow & is_convective & (total_precip < 1.0)] = 85
    wmo[snow & is_convective & (total_precip >= 1.0)] = 86
    wmo[snow & ~is_convective & (total_precip < 1.0)] = 71
    wmo[snow & ~is_convective & (total_precip >= 1.0) & (total_precip < 3.0)] = 73
    wmo[snow & ~is_convective & (total_precip >= 3.0)] = 75

    # C. Pluie et Neige mêlées
    mix = non_storm & ~snow & (temp > 0.5) & (temp <= 2.5) & (snow_precip > 0.05)
    wmo[mix & is_convective] = 83
    wmo[mix & ~is_convective & (total_precip < 2.0)] = 68
    wmo[mix & ~is_convective & (total_precip >= 2.0)] = 69

    # D. Pluie verglaçante (T <= 0°C et pluie liquide)
    fz_rain = non_storm & ~snow & ~mix & (temp <= 0.0)
    wmo[fz_rain & (total_precip < 2.5)] = 66
    wmo[fz_rain & (total_precip >= 2.5)] = 67

    # E. Pluie Liquide (Averses convectives vs Pluie continue stratiforme)
    rain = non_storm & ~snow & ~mix & ~fz_rain
    drizzle = rain & (total_precip <= 0.30) & (~is_convective)
    wmo[drizzle] = 51

    # Cas F — Averses de pluie liquide (régime convectif)
    conv_rain = rain & ~drizzle & is_convective
    wmo[conv_rain & (total_precip < 2.0)] = 80                               # Averse faible
    wmo[conv_rain & (total_precip >= 2.0) & (total_precip < 6.0)] = 81       # Averse modérée
    wmo[conv_rain & (total_precip >= 6.0)] = 82                              # Forte averse / Grain

    # Cas G — Pluie stratiforme continue
    strat_rain = rain & ~drizzle & ~is_convective
    wmo[strat_rain & (total_precip < 2.0)] = 61                              # Pluie faible continue
    wmo[strat_rain & (total_precip >= 2.0) & (total_precip < 6.0)] = 63      # Pluie modérée continue
    wmo[strat_rain & (total_precip >= 6.0)] = 65                             # Pluie forte continue

    # 4. TEMPS SEC (total_precip < 0.05 mm/h) : selon nébulosité totale (tcc)
    dry = ~precip
    dry_clouds = dry.copy()

    # Ciel voilé (Code 4) si high_cloud_cover est disponible et significatif
    has_hcc = ('high_cloud_cover' in step_data) and not np.all(np.isnan(step_data['high_cloud_cover']))
    if has_hcc:
        hcc = np.nan_to_num(step_data['high_cloud_cover'], nan=0.0)
        lcc = np.nan_to_num(step_data.get('low_cloud_cover', 0.0), nan=0.0)
        mcc = np.nan_to_num(step_data.get('medium_cloud_cover', 0.0), nan=0.0)
        voile = dry & (hcc >= 50.0) & (lcc < 25.0) & (mcc < 30.0)
        wmo[voile] = 4
        dry_clouds = dry_clouds & ~voile

    wmo[dry_clouds & (cloud_cover < 15.0)] = 0                                      # Ciel clair / Dégagé (0 octa)
    wmo[dry_clouds & (cloud_cover >= 15.0) & (cloud_cover < 35.0)] = 1              # Peu nuageux (1-2 octas)
    wmo[dry_clouds & (cloud_cover >= 35.0) & (cloud_cover < 75.0)] = 2              # Éclaircies (3-5 octas)
    wmo[dry_clouds & (cloud_cover >= 75.0)] = 3                                     # Couvert (6-8 octas)

    # Brouillard (45 / 48) & Brume (10) — seuils rehaussés pour le brouillard afin de ne pas masquer la brume
    valid_t = ~np.isnan(temp)
    temp_clean = np.nan_to_num(temp, nan=0.0)
    rh_clean = np.clip(np.nan_to_num(humidity, nan=0.0), 0.0, 100.0)
    rh_safe = np.clip(rh_clean, 1.0, 100.0)
    ws_clean = np.maximum(0.0, np.nan_to_num(wind_speed, nan=0.0))
    gust_clean = np.maximum(0.0, np.nan_to_num(gust_speed, nan=0.0))
    tcc_clean = np.nan_to_num(cloud_cover, nan=0.0)

    alpha = (17.625 * temp_clean) / (243.04 + temp_clean) + np.log(rh_safe / 100.0)
    dew_point = (243.04 * alpha) / (17.625 - alpha)
    dew_point_spread = np.maximum(0.0, temp_clean - dew_point)

    fog_rad = (rh_clean >= 98.0) & (dew_point_spread <= 0.35) & (tcc_clean >= 65.0) & (ws_clean <= 2.0) & (gust_clean <= 4.5)
    fog_adv = (rh_clean >= 99.0) & (dew_point_spread <= 0.20) & (tcc_clean >= 90.0) & (ws_clean <= 3.2) & (gust_clean <= 5.5)
    fog = dry & valid_t & (fog_rad | fog_adv)

    mist_rad = (rh_clean >= 92.0) & (dew_point_spread <= 1.3) & (tcc_clean >= 30.0) & (ws_clean <= 3.0) & (gust_clean <= 6.0)
    mist_clear = (rh_clean >= 95.0) & (dew_point_spread <= 0.8) & (ws_clean <= 2.5) & (gust_clean <= 5.0)
    mist = dry & valid_t & (~fog) & (mist_rad | mist_clear)

    wmo[mist] = 10                                                                  # Brume
    wmo[fog & (temp <= 0.0)] = 48                                                   # Brouillard givrant
    wmo[fog & (temp > 0.0)] = 45                                                    # Brouillard

    return wmo, storm_prob

# Structure de données finale court terme (100% identique à AROME)
FINAL_WEATHER_POINT_DTYPE = np.dtype([
    ('latitude', 'f4'),             # Degrés Nord (-90.0 à 90.0)
    ('longitude', 'f4'),            # Degrés Est (-180.0 à 180.0)
    ('valid_point', 'bool'),        # Booléen indiquant si le point est valide

    # WMO & Probabilités
    ('wmo_int', 'i4'),                      # Code WMO OMM 4677 (-1 à 99)
    ('probability_of_precip', 'f4'),        # Probabilité de précipitations (0-100%)
    ('probability_of_thunderstorm', 'f4'),  # Probabilité d'orage (0-100%)

    # Paramètres thermodynamiques
    ('temperature', 'f4'),          # Température réelle à 2m (°C)
    ('apparent_temperature', 'f4'), # Température ressentie (°C)
    ('relative_humidity', 'f4'),    # Humidité relative à 2m (%)
    ('pressure', 'f4'),             # Pression au niveau de la mer (hPa)

    # Vent moyen à 10m
    ('wind_speed', 'f4'),           # Vitesse scalaire du vent (m/s)
    ('wind_direction', 'f4'),       # Direction d'où vient le vent (0-360°)

    # Rafales de vent
    ('wind_gust_speed', 'f4'),      # Vitesse maximale des rafales (m/s)

    # Précipitations et nuages
    ('total_precipitation', 'f4'),        # Précipitations cumulées totales (mm)
    ('precipitation_q90', 'f4'),          # Précipitation Q90 (mm)
    ('precipitation_cond', 'f4'),         # Précipitation conditionnelle (mm)
    ('snow_precipitation', 'f4'),         # Précipitations de neige (mm)
    ('low_cloud_cover', 'f4'),      # Nébulosité basse (NaN pour IFS)
    ('medium_cloud_cover', 'f4'),   # Nébulosité moyenne (NaN pour IFS)
    ('high_cloud_cover', 'f4'),     # Nébulosité haute (NaN pour IFS)
    ('total_cloud_cover', 'f4'),    # Nébulosité totale (0-100%)
])



def parse_ifs_short_term_full(
    grib_path: Union[str, Path] = Path("data/ifs_medium_term.grib"),
    ifs_dir: Union[str, Path] = Path("data/ifs_short")
):
    """Exécute le parsing complet d'IFS Court Terme (0..60h) et l'enregistre sous ifs_dir/<runtime>/."""
    grib_path = Path(grib_path)
    ifs_dir = Path(ifs_dir)
    start_global = datetime.now()
    output_npy = "data/ifs_short_term_final.npy"
    print(f"Parsing IFS Court Terme (Calage Minuit UTC) : {grib_path}...")

    if not grib_path.exists():
        raise FileNotFoundError(f"Fichier GRIB IFS introuvable : {grib_path}")

    # Détection dynamique instantanée de l'heure du run (<1ms) pour caler l'horizon à minuit UTC (J+2 00:00 UTC)
    base_time_str, run_hour = get_grib_base_time(grib_path)

    eff_max_short_hours = max(0, 60 - run_hour)
    expected_short_steps = list(range(0, eff_max_short_hours + 1, 3))
    print(f"⏱️ Run IFS : {base_time_str} UTC ({run_hour:02d}z) -> Horizon Court Terme étendu : H+{eff_max_short_hours:02d} ({len(expected_short_steps)} pas de 3h, calé à +60h UTC)")

    # Détermination du dossier du run <runtime> avant parsing pour écrire directement au bon endroit
    runtime_str = None
    if base_time_str:
        cleaned = base_time_str.strip()
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H", "%Y-%m-%d"]:
            try:
                dt_run = datetime.strptime(cleaned, fmt)
                runtime_str = dt_run.strftime("%Y-%m-%dT%H:%M:%SZ")
                break
            except ValueError:
                pass
        if not runtime_str:
            runtime_str = base_time_str.replace(' ', 'T') + 'Z'
    if not runtime_str:
        runtime_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")

    run_dir = ifs_dir / runtime_str
    run_dir.mkdir(parents=True, exist_ok=True)
    run_npy = run_dir / "ifs_short_term_final.npy"
    run_meta = run_dir / "ifs_short_metadata.json"

    final_data, meta = parse_ifs_parallel_stream(
        grib_path=grib_path,
        output_npy=run_npy,
        output_dtype=FINAL_WEATHER_POINT_DTYPE,
        min_step=0,
        max_step=eff_max_short_hours,
        max_workers=3,
        wmo_func=set_ifs_wmo_short_term,
        expected_steps=expected_short_steps
    )

    # Création du lien symbolique racine vers le dernier run uniquement si sur disque
    from src.utils.ram_storage import is_ram_path
    if not is_ram_path(ifs_dir):
        root_npy = Path("data/ifs_short_term_final.npy")
        try:
            if root_npy.is_symlink() or root_npy.exists():
                root_npy.unlink()
            root_npy.symlink_to(run_npy.resolve())
        except Exception:
            pass

    # Valid times pour chaque pas
    valid_times_list = []
    if base_time_str:
        dt_base = None
        cleaned = base_time_str.strip()
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H", "%Y-%m-%d"]:
            try:
                dt_base = datetime.strptime(cleaned, fmt)
                break
            except ValueError:
                pass
        if dt_base is not None:
            for s in expected_short_steps:
                vt = dt_base + timedelta(hours=s)
                valid_times_list.append(vt.strftime("%Y-%m-%d %H:%M:%S"))

    metadata_dict = {
        "model": "ifs_short",
        "runtime": runtime_str,
        "base_time": base_time_str,
        "n_steps": len(expected_short_steps),
        "steps": expected_short_steps,
        "valid_times": valid_times_list,
        "spatial_shape": [721, 1440]
    }

    with open(run_meta, "w", encoding="utf-8") as f:
        json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

    total_duration = (datetime.now() - start_global).total_seconds()
    print(f"✓ IFS Court Terme [{runtime_str}] terminé en {total_duration:.1f}s -> {run_npy} {final_data.shape}")
    print(f"✓ Métadonnées exportées -> {run_meta}")
    return final_data, metadata_dict


if __name__ == '__main__':
    parse_ifs_short_term_full()




