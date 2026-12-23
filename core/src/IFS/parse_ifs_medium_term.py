#!/usr/bin/env python3
"""
Script principal d'exécution du parser ECMWF IFS Ensemble Moyen Terme (H+48 à H+168).
Affiche les résultats ensemblistes par centiles (P10 / Médiane P50 / P90).
"""

import json
import sys
from pathlib import Path
from typing import Tuple, Union, Optional, Dict, Any
from datetime import datetime, timedelta, timezone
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
# ALGORITHME WMO & TEMPS SENSIBLE IFS (MOYENNE ÉCHÉANCE J+2 À J+8)
# ==============================================================================

def set_ifs_wmo(step_data: Dict[str, np.ndarray]) -> Tuple[np.ndarray, np.ndarray]:
    """
    Détermine le code WMO moyen terme (régimes médians sans extrêmes trompeurs).
    Conformément aux spécifications, aucun calcul d'orage n'est effectué à moyen terme (probability_of_instability = 0.0%).
    
    Entrée :
      • step_data : Dictionnaire des matrices 2D/3D du pas de temps (surface uniquement).
    
    Sorties :
      • wmo_grid               : Matrice 2D [lat, lon] d'entiers (Codes WMO 0 à 86)
      • instability_prob_grid  : Matrice 2D [lat, lon] de flottants (0.0% constant)
    """
    pop = step_data['probability_of_precip']
    total_precip = step_data['total_precipitation']
    snow_precip = step_data['snow_precipitation']
    temp = step_data['temperature']
    humidity = step_data['relative_humidity']
    wind_speed = step_data['wind_speed']
    cloud_cover = step_data['total_cloud_cover']

    # Moyen terme : Aucun calcul d'orage, probabilité d'instabilité fixée à 0.0%
    prob_instability = np.zeros_like(pop, dtype=np.float32)

    wmo = np.zeros_like(pop, dtype=np.int32)

    # ==============================================================================
    # 1. TEMPS PRÉCIPITANT (PoP >= 45% OU pluie mesurable total_precip >= 0.1 mm/h)
    # ==============================================================================
    precip = (pop >= 45.0) | (total_precip >= 0.1)

    # 1.A NEIGE
    snow = precip & (((temp <= 0.5) & (snow_precip >= 0.1)) | ((temp <= 1.0) & (snow_precip > 0.0)))
    snow_showers = snow & ((total_precip < 1.0) | (cloud_cover < 75.0))
    wmo[snow_showers & (total_precip < 1.0)] = 85             # Averse de neige faible
    wmo[snow_showers & (total_precip >= 1.0)] = 86            # Averse de neige modérée / forte
    wmo[snow & ~snow_showers & (total_precip < 3.0)] = 71     # Neige continue faible
    wmo[snow & ~snow_showers & (total_precip >= 3.0) & (total_precip < 8.0)] = 73  # Neige continue modérée
    wmo[snow & ~snow_showers & (total_precip >= 8.0)] = 75    # Neige continue forte

    # 1.B PLUIE ET NEIGE MÊLÉES
    mix = precip & ~snow & (temp > 0.5) & (temp <= 2.5) & (snow_precip > 0.05)
    wmo[mix & (total_precip < 3.0)] = 68                     # Pluie et neige mêlées faible
    wmo[mix & (total_precip >= 3.0)] = 69                    # Pluie et neige mêlées forte

    # 1.C PLUIE LIQUIDE
    liquid = precip & ~snow & ~mix

    # Fortes intensités convectives vs Pluie continue stratiforme
    is_heavy = (total_precip >= 2.0)
    is_stratiform = (cloud_cover >= 75.0) & ~is_heavy

    # Bruine (très faible précipitation sous ciel couvert)
    drizzle = liquid & is_stratiform & (total_precip < 0.4)
    wmo[drizzle] = 51
    wmo[liquid & is_stratiform & ~drizzle & (total_precip < 2.5)] = 61        # Pluie faible continue
    wmo[liquid & is_stratiform & ~drizzle & (total_precip >= 2.5) & (total_precip < 8.0)] = 63  # Pluie modérée continue
    wmo[liquid & is_stratiform & ~drizzle & (total_precip >= 8.0)] = 65       # Pluie forte continue

    # Averses de pluie liquide (ondée / passage rapide ou forte intensité)
    showers = liquid & ~is_stratiform
    wmo[showers & ~is_heavy] = 80                            # Averse de pluie faible (ondée 🌦️)
    wmo[showers & is_heavy] = 81                             # Averse modérée à forte 🌧️

    # ==============================================================================
    # 2. TEMPS NON PRÉCIPITANT (~precip) : selon nébulosité totale (tcc)
    # ==============================================================================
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

    wmo[dry_clouds & (cloud_cover < 15.0)] = 0                          # Ciel clair / Ensoleillé (0 octa)
    wmo[dry_clouds & (cloud_cover >= 15.0) & (cloud_cover < 35.0)] = 1     # Peu nuageux (1-2 octas)
    wmo[dry_clouds & (cloud_cover >= 35.0) & (cloud_cover < 75.0)] = 2     # Partiellement nuageux / Éclaircies (3-5 octas)
    wmo[dry_clouds & (cloud_cover >= 75.0)] = 3                         # Couvert (6-8 octas)

    return wmo, prob_instability


# ==============================================================================
# STRUCTURE FINALE MOYEN TERME (H+48 À H+168) - FORMAT COMPACT FLOAT16 (F2)
# Réduction de 50% de la RAM tmpfs (3.7 Go au lieu de 7.3 Go pour 57 pas de temps)
# ==============================================================================
FINAL_WEATHER_POINT_DTYPE = np.dtype([
    ('latitude', 'f4'),
    ('longitude', 'f4'),

    # Temps sensible & Risques Moyen Terme
    ('wmo_int', 'i2'),                          # Code WMO moyen terme (0 à 75, -1 si invalide)

    ('probability_of_precip', 'f2'),            # Probabilité de pluie PoP (0-100%)
    ('probability_of_instability', 'f2'),       # % de membres avec forte instabilité / risque orageux

    # Températures (°C)
    ('temperature_p10', 'f2'),
    ('temperature', 'f2'),
    ('temperature_p90', 'f2'),

    # Températures ressenties (°C)
    ('apparent_temperature_p10', 'f2'),
    ('apparent_temperature', 'f2'),
    ('apparent_temperature_p90', 'f2'),

    # Humidité (%) & Pression (hPa)
    ('relative_humidity_p10', 'f2'),
    ('relative_humidity', 'f2'),
    ('relative_humidity_p90', 'f2'),
    ('pressure_p10', 'f2'),
    ('pressure', 'f2'),
    ('pressure_p90', 'f2'),

    # Vent moyen à 10m (m/s) & Direction
    ('wind_speed_p10', 'f2'),
    ('wind_speed', 'f2'),
    ('wind_speed_p90', 'f2'),
    ('wind_direction', 'f2'),

    # Rafales (m/s)
    ('wind_gust_speed_p10', 'f2'),
    ('wind_gust_speed', 'f2'),
    ('wind_gust_speed_p90', 'f2'),

    # Précipitations (mm)
    ('total_precipitation_p10', 'f2'),
    ('total_precipitation', 'f2'),
    ('total_precipitation_p90', 'f2'),
    ('snow_precipitation', 'f2'),

    # Nébulosité (%)
    ('total_cloud_cover_p10', 'f2'),
    ('total_cloud_cover', 'f2'),
    ('total_cloud_cover_p90', 'f2')
])


def parse_ifs_medium_term_full(
    grib_path: Union[str, Path] = Path("data/ifs_medium_term.grib"),
    ifs_dir: Optional[Union[str, Path]] = None
):
    """Exécute le parsing complet d'IFS Moyen Terme (H+36..H+204) 100% en RAM tmpfs (ZÉRO écriture SSD)."""
    from src.utils.ram_storage import get_ram_base_dir
    grib_path = Path(grib_path)
    if ifs_dir is None:
        ifs_dir = get_ram_base_dir() / "ifs_medium"
    else:
        ifs_dir = Path(ifs_dir)
    start_global = datetime.now()
    output_npy = "data/ifs_medium_term_final.npy"
    print(f"Parsing IFS Moyen Terme (Calage Calendrier Minuit UTC) : {grib_path}...")

    if not grib_path.exists():
        raise FileNotFoundError(f"Fichier GRIB IFS introuvable : {grib_path}")

    # Détection dynamique instantanée de l'heure du run (<1ms) pour caler le début à H+36 et la fin à J+8 12:00 UTC (H+204)
    base_time_str, run_hour = get_grib_base_time(grib_path)
    dt_base = None
    if base_time_str and base_time_str != "N/A":
        cleaned_bt = str(base_time_str).replace('Z', '').replace(' UTC', '').strip()
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H"]:
            try:
                dt_base = datetime.strptime(cleaned_bt, fmt)
                run_hour = dt_base.hour
                break
            except ValueError:
                pass

    if dt_base is None:
        dt_base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
        run_hour = dt_base.hour

    day0_midnight_utc = datetime(dt_base.year, dt_base.month, dt_base.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    # Début Moyen Terme : H+36 par rapport à 00:00 UTC de J0 (J+1 à 12:00 UTC)
    # Fin Moyen Terme   : H+204 par rapport à 00:00 UTC de J0 (J+8 à 12:00 UTC)
    min_med_step = max(0, 36 - run_hour)
    max_med_step = max(min_med_step, 204 - run_hour)

    # Construction des échéances GRIB téléchargées : pas de 3h (jusqu'à 144h) puis pas de 6h (jusqu'à max_med_step)
    expected_medium_steps = [s for s in range(min_med_step, min(144, max_med_step) + 1, 3)]
    if max_med_step > 144:
        start_6h = max(150, ((min_med_step + 5) // 6) * 6 if min_med_step > 144 else 150)
        expected_medium_steps += [s for s in range(start_6h, max_med_step + 1, 6)]

    # Échéances cibles uniformes : strictement pas de 3h sur l'intégralité du moyen terme (H+36 à H+204, soit 57 pas)
    target_medium_steps = [s for s in range(min_med_step, max_med_step + 1, 3)]

    # Détermination du dossier de run <runtime> avant parsing pour écrire directement au bon endroit
    runtime_str = dt_base.strftime("%Y-%m-%dT%H:00:00Z")
    run_dir = ifs_dir / runtime_str
    run_dir.mkdir(parents=True, exist_ok=True)
    run_npy = run_dir / "ifs_medium_term_final.npy"
    run_meta = run_dir / "ifs_medium_metadata.json"

    print(f"⏱️ Run IFS : {base_time_str} UTC ({run_hour:02d}z)")
    print(f"   • Début Moyen Terme : H+{min_med_step:02d} (J+1 à 12:00 UTC -> H+36 relatif à 00z)")
    print(f"   • Fin Moyen Terme   : H+{max_med_step:02d} (J+8 à 12:00 UTC -> H+204 relatif à 00z)")
    print(f"   • Échéances GRIB ({len(expected_medium_steps)} pas)   : {expected_medium_steps}")
    print(f"   • Échéances Cibles ({len(target_medium_steps)} pas 3h) : {target_medium_steps}")

    final_data, meta = parse_ifs_parallel_stream(
        grib_path=grib_path,
        output_npy=run_npy,
        output_dtype=FINAL_WEATHER_POINT_DTYPE,
        min_step=min_med_step,
        max_step=max_med_step,
        max_workers=8,
        wmo_func=set_ifs_wmo,
        expected_steps=expected_medium_steps,
        target_steps=target_medium_steps
    )

    # Décalage anticipatif : chaque pas s (3h) donne les précipitations tombant entre s et s+3h
    # Le dernier pas est artificiellement fixé à 0.0
    precip_fields = ['total_precipitation', 'snow_precipitation', 'precipitation_q90', 'precipitation_cond', 'probability_of_precip']
    n_med_steps = len(target_medium_steps)
    for f in precip_fields:
        if f in final_data.dtype.names:
            final_data[f][:n_med_steps - 1] = final_data[f][1:n_med_steps]
            final_data[f][-1] = 0.0

    # Cohérence physique neige / précipitations totales après le décalage 3h
    if 'total_precipitation' in final_data.dtype.names and 'snow_precipitation' in final_data.dtype.names:
        tp_all = np.asarray(final_data['total_precipitation'], dtype=np.float32)
        sf_all = np.clip(np.asarray(final_data['snow_precipitation'], dtype=np.float32), 0.0, np.maximum(0.0, tp_all))
        t_med = np.asarray(final_data['temperature'], dtype=np.float32) if 'temperature' in final_data.dtype.names else np.zeros_like(tp_all)
        t_p90 = np.asarray(final_data['temperature_p90'], dtype=np.float32) if 'temperature_p90' in final_data.dtype.names else t_med
        cold_all = (t_p90 <= -1.0) | (t_med <= -2.0)
        near_zero_snap = (t_med <= 0.5) & (sf_all >= 0.80 * tp_all)
        tiny_resid = ((tp_all - sf_all) < 0.05) & (sf_all > 0.50 * tp_all)
        sf_all = np.where(cold_all | near_zero_snap | tiny_resid, tp_all, sf_all)
        sf_all = np.where((sf_all < 0.05) & (t_med > 2.5), 0.0, sf_all)
        sf_all = np.where(tp_all <= 0.0, 0.0, sf_all)
        final_data['snow_precipitation'] = sf_all.astype(final_data['snow_precipitation'].dtype)

    # Réévaluation vectorisée du code WMO moyen terme avec les précipitations décalées
    for s_idx in range(n_med_steps):
        step_dict = {f: final_data[f][s_idx] for f in final_data.dtype.names}
        wmo_g, _ = set_ifs_wmo(step_dict)
        final_data['wmo_int'][s_idx] = wmo_g

    root_npy = Path("data/ifs_medium_term_final.npy")
    try:
        if root_npy.is_symlink() or root_npy.exists():
            root_npy.unlink()
    except Exception:
        pass

    valid_times_list = []
    hour_offsets_from_00z = []
    for s in target_medium_steps:
        vt = dt_base + timedelta(hours=s)
        valid_times_list.append(vt.strftime("%Y-%m-%d %H:%M:%S"))
        hour_offsets_from_00z.append(s + run_hour)

    metadata_dict = {
        "model": "ifs_medium",
        "runtime": runtime_str,
        "base_time": base_time_str,
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "min_hour_offset_from_00z": 36,
        "max_hour_offset_from_00z": 204,
        "n_steps": len(target_medium_steps),
        "steps": target_medium_steps,
        "hour_offsets_from_00z": hour_offsets_from_00z,
        "valid_times": valid_times_list,
        "spatial_shape": [721, 1440]
    }

    with open(run_meta, "w", encoding="utf-8") as f:
        json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

    total_elapsed = (datetime.now() - start_global).total_seconds()
    print(f"✓ IFS Moyen Terme [{runtime_str}] terminé en {total_elapsed:.1f}s -> {run_npy} {final_data.shape}")
    print(f"✓ Métadonnées exportées -> {run_meta}")
    return final_data, metadata_dict


if __name__ == '__main__':
    parse_ifs_medium_term_full()


