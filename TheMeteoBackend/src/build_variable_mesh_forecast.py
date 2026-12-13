#!/usr/bin/env python3
"""
Moteur de fusion à maille variable (Multi-Résolution) TheMeteo.
Assemble la matrice globale unique (721, 1440) avec DTYPE Timeline :
- Court Terme : 49 pas horaires (0h à 48h) avec interpolation horaire IFS (3h -> 1h) et injection AROME.
- Moyen Terme : 41 pas de temps (H+48 à H+168) IFS par centiles P10/P50/P90.
- Long Terme : 8 jours (J+7 à J+14) x 5 scénarios AIFS-ENS (4 pas de 6h par jour).
"""

import sys
from pathlib import Path
from typing import Dict, Any, Optional, Tuple, List, Union
import json
import time
import os
import multiprocessing as mp
import numpy as np
from datetime import datetime

try:
    from src.utils.rounding import round_half_up, round_half_up_int
except ImportError:
    from utils.rounding import round_half_up, round_half_up_int

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    from src.IFS.parse_ifs_short_term import FINAL_WEATHER_POINT_DTYPE as SHORT_TERM_DTYPE
    from src.IFS.parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MEDIUM_TERM_DTYPE
    from src.AIFS.generate_aifs_global_forecast import SCENARIO_DTYPE, MAX_SCENARIOS, N_STEPS_DAY
except ImportError:
    try:
        from IFS.parse_ifs_short_term import FINAL_WEATHER_POINT_DTYPE as SHORT_TERM_DTYPE
        from IFS.parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MEDIUM_TERM_DTYPE
        from AIFS.generate_aifs_global_forecast import SCENARIO_DTYPE, MAX_SCENARIOS, N_STEPS_DAY
    except ImportError:
        from parse_ifs_short_term import FINAL_WEATHER_POINT_DTYPE as SHORT_TERM_DTYPE
        from parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MEDIUM_TERM_DTYPE
        from generate_aifs_global_forecast import SCENARIO_DTYPE, MAX_SCENARIOS, N_STEPS_DAY



# ==============================================================================
# 1. DTYPE COMPOSITE UNIQUE PAR POINT GPS EUROPE (153, 281)
# ==============================================================================

N_HOURLY_STEPS = 49   # Valeur max par défaut (H+00 à H+48)
N_MEDIUM_STEPS = 37   # H+48 à H+144 (33 pas de 3h) + H+150 à H+168 (4 pas de 6h)
N_LONG_DAYS    = 7    # J+8 à J+14

def get_forecast_point_dtype(n_short_steps: int = N_HOURLY_STEPS, n_med_steps: int = N_MEDIUM_STEPS, n_long_days: int = N_LONG_DAYS) -> np.dtype:
    """Génère le DTYPE composite TheMeteo avec un nombre dynamique d'échéances court et moyen terme."""
    return np.dtype([
        ('latitude', 'f4'),
        ('longitude', 'f4'),
        ('is_arome_domain', 'bool'),
        ('short_term', SHORT_TERM_DTYPE, (n_short_steps,)),
        ('medium_term', MEDIUM_TERM_DTYPE, (n_med_steps,)),
        ('long_term', SCENARIO_DTYPE, (n_long_days, MAX_SCENARIOS))
    ])

FORECAST_POINT_DTYPE = get_forecast_point_dtype(N_HOURLY_STEPS, N_MEDIUM_STEPS, N_LONG_DAYS)


# ==============================================================================
# 2. INTERPOLATION TEMPORELLE HORAIRE CONTINUE D'IFS (3H -> 1H)
# ==============================================================================

def interpolate_ifs_to_hourly(ifs_short_3h: np.ndarray, n_hourly_steps: int = N_HOURLY_STEPS) -> np.ndarray:
    """
    Interpole temporellement les N pas de 3h d'IFS en n_hourly_steps pas horaires continus.
    ifs_short_3h : (N_3h, n_pts) avec dtype SHORT_TERM_DTYPE.
    Sortie : (n_hourly_steps, n_pts) avec dtype SHORT_TERM_DTYPE.
    """
    n_input_steps, n_pts = ifs_short_3h.shape
    hourly_arr = np.zeros((n_hourly_steps, n_pts), dtype=SHORT_TERM_DTYPE)

    for h in range(n_hourly_steps):
        s0 = h // 3
        s1 = min(s0 + 1, n_input_steps - 1)
        alpha = (h - s0 * 3) / 3.0

        if alpha == 0.0 or s0 == s1:
            hourly_arr[h] = ifs_short_3h[s0]
            continue

        pt0 = ifs_short_3h[s0]
        pt1 = ifs_short_3h[s1]

        target = hourly_arr[h]
        target['latitude'] = pt0['latitude']
        target['longitude'] = pt0['longitude']
        target['valid_point'] = True

        # Interpolation thermodynamique linéaire
        target['temperature'] = (1.0 - alpha) * pt0['temperature'] + alpha * pt1['temperature']
        target['apparent_temperature'] = (1.0 - alpha) * pt0['apparent_temperature'] + alpha * pt1['apparent_temperature']
        target['relative_humidity'] = np.clip((1.0 - alpha) * pt0['relative_humidity'] + alpha * pt1['relative_humidity'], 0.0, 100.0)
        target['pressure'] = (1.0 - alpha) * pt0['pressure'] + alpha * pt1['pressure']

        # Interpolation vectorielle du vent (préservation de la dynamique et rotation)
        w0 = np.maximum(0.0, np.nan_to_num(pt0['wind_speed'], nan=0.0))
        w1 = np.maximum(0.0, np.nan_to_num(pt1['wind_speed'], nan=0.0))
        d0 = np.nan_to_num(pt0['wind_direction'], nan=0.0)
        d1 = np.nan_to_num(pt1['wind_direction'], nan=0.0)
        wdir0 = np.radians(d0)
        wdir1 = np.radians(d1)
        u0, v0 = -w0 * np.sin(wdir0), -w0 * np.cos(wdir0)
        u1, v1 = -w1 * np.sin(wdir1), -w1 * np.cos(wdir1)
        u_interp = (1.0 - alpha) * u0 + alpha * u1
        v_interp = (1.0 - alpha) * v0 + alpha * v1

        target['wind_speed'] = np.maximum(0.0, np.hypot(u_interp, v_interp))
        dir_val = (270.0 - np.rad2deg(np.arctan2(v_interp, u_interp))) % 360.0
        target['wind_direction'] = np.where(np.isnan(dir_val), 0.0, dir_val)
        wg0 = np.maximum(w0, np.maximum(0.0, np.nan_to_num(pt0['wind_gust_speed'], nan=w0)))
        wg1 = np.maximum(w1, np.maximum(0.0, np.nan_to_num(pt1['wind_gust_speed'], nan=w1)))
        target['wind_gust_speed'] = np.maximum(target['wind_speed'], (1.0 - alpha) * wg0 + alpha * wg1)

        # Précipitations cumulées (interpolation monotone) - règle > 2mm toujours arrondie à l'unité
        tp_interp = np.maximum(0.0, (1.0 - alpha) * pt0['total_precipitation'] + alpha * pt1['total_precipitation'])
        target['total_precipitation'] = np.where(tp_interp > 2.0, round_half_up(tp_interp), tp_interp)
        if 'precipitation_q90' in target.dtype.names:
            q90_interp = np.maximum(
                target['total_precipitation'],
                (1.0 - alpha) * pt0['precipitation_q90'] + alpha * pt1['precipitation_q90']
            )
            target['precipitation_q90'] = np.where(q90_interp > 2.0, round_half_up(q90_interp), q90_interp)
        if 'precipitation_cond' in target.dtype.names:
            cond_interp = np.maximum(
                target['total_precipitation'],
                (1.0 - alpha) * pt0['precipitation_cond'] + alpha * pt1['precipitation_cond']
            )
            target['precipitation_cond'] = np.where(cond_interp > 2.0, round_half_up(cond_interp), cond_interp)
        sp_interp = np.maximum(0.0, (1.0 - alpha) * pt0['snow_precipitation'] + alpha * pt1['snow_precipitation'])
        target['snow_precipitation'] = np.where(sp_interp > 2.0, round_half_up(sp_interp), sp_interp)
        target['total_cloud_cover'] = np.clip((1.0 - alpha) * pt0['total_cloud_cover'] + alpha * pt1['total_cloud_cover'], 0.0, 100.0)

        # Probabilités
        target['probability_of_precip'] = np.clip((1.0 - alpha) * pt0['probability_of_precip'] + alpha * pt1['probability_of_precip'], 0.0, 100.0)
        target['probability_of_thunderstorm'] = np.clip((1.0 - alpha) * pt0['probability_of_thunderstorm'] + alpha * pt1['probability_of_thunderstorm'], 0.0, 100.0)

        # Temps sensible WMO (seuil au plus proche)
        target['wmo_int'] = np.where(alpha < 0.5, pt0['wmo_int'], pt1['wmo_int'])

        # Cohérence stricte Brouillard (45) / Brouillard givrant (48) avec la température interpolée
        wmo_h = target['wmo_int']
        t_h = target['temperature']
        is_fog_h = (~np.isnan(t_h)) & ((wmo_h == 45) | (wmo_h == 48))
        if np.any(is_fog_h):
            wmo_h[is_fog_h] = np.where(t_h[is_fog_h] <= 0.0, 48, 45)

        # Étages nuageux (non disponibles dans IFS -> NaN)
        target['low_cloud_cover'] = np.nan
        target['medium_cloud_cover'] = np.nan
        target['high_cloud_cover'] = np.nan

    return hourly_arr


# ==============================================================================
# 3. CONFIGURATION DU DOMAINE EUROPE (0.25°)
# ==============================================================================

LAT_MAX_EU = 72.0   # Cap Nord / Islande
LAT_MIN_EU = 34.0   # Sud Méditerranée
LON_MIN_EU = -25.0  # Atlantique / Açores
LON_MAX_EU = 45.0   # Europe de l'Est / Mer Noire

# Indices sur la grille mère mondiale 0.25° (721 x 1440)
Y_START_EU = round_half_up_int((90.0 - LAT_MAX_EU) / 0.25)   # 72
Y_END_EU   = round_half_up_int((90.0 - LAT_MIN_EU) / 0.25)   # 224
N_LAT_EU   = Y_END_EU - Y_START_EU + 1                # 153

X_START_EU = round_half_up_int((LON_MIN_EU + 180.0) / 0.25)  # 620
X_END_EU   = round_half_up_int((LON_MAX_EU + 180.0) / 0.25)  # 900
N_LON_EU   = X_END_EU - X_START_EU + 1                # 281


# ==============================================================================
# 4. WORKER MULTIPROCESSUS PAR LIGNE DE LATITUDE EUROPE
# ==============================================================================

GLOBAL_AROME_DATA: Optional[np.ndarray] = None
GLOBAL_AROME_LATS: Optional[np.ndarray] = None
GLOBAL_AROME_LONS: Optional[np.ndarray] = None
GLOBAL_AROME_OFFSET: int = 0
GLOBAL_IFS_SHORT: Optional[np.ndarray] = None
GLOBAL_IFS_SHORT_Y_INDICES: Optional[np.ndarray] = None
GLOBAL_IFS_SHORT_X_INDICES: Optional[np.ndarray] = None
GLOBAL_IFS_MEDIUM: Optional[np.ndarray] = None
GLOBAL_AIFS_LONG: Optional[np.ndarray] = None
GLOBAL_FINAL_MAP: Optional[np.ndarray] = None
GLOBAL_N_HOURLY_STEPS: int = N_HOURLY_STEPS
GLOBAL_N_MED_STEPS: int = N_MEDIUM_STEPS


def init_builder_worker(
    arome_path: str,
    ifs_short_path: str,
    ifs_medium_path: str,
    aifs_long_path: str,
    output_path: str,
    arome_offset_hours: int = 0,
    n_hourly_steps: int = N_HOURLY_STEPS,
    n_med_steps: int = N_MEDIUM_STEPS
):
    global GLOBAL_AROME_DATA, GLOBAL_AROME_LATS, GLOBAL_AROME_LONS, GLOBAL_AROME_OFFSET
    global GLOBAL_IFS_SHORT, GLOBAL_IFS_SHORT_Y_INDICES, GLOBAL_IFS_SHORT_X_INDICES
    global GLOBAL_IFS_MEDIUM, GLOBAL_AIFS_LONG, GLOBAL_FINAL_MAP
    global GLOBAL_N_HOURLY_STEPS, GLOBAL_N_MED_STEPS

    GLOBAL_AROME_OFFSET = arome_offset_hours
    GLOBAL_N_HOURLY_STEPS = n_hourly_steps
    GLOBAL_N_MED_STEPS = n_med_steps

    target_dtype = get_forecast_point_dtype(n_hourly_steps, n_med_steps)

    if arome_path and Path(arome_path).exists():
        GLOBAL_AROME_DATA = np.load(arome_path, mmap_mode='r')
        if GLOBAL_AROME_DATA.ndim == 3 and GLOBAL_AROME_DATA.shape[0] > GLOBAL_AROME_DATA.shape[2]:
            GLOBAL_AROME_DATA = np.transpose(GLOBAL_AROME_DATA, (2, 0, 1))
        sample = GLOBAL_AROME_DATA[0]
        GLOBAL_AROME_LATS = sample['latitude']
        GLOBAL_AROME_LONS = sample['longitude']

    if ifs_short_path and Path(ifs_short_path).exists():
        GLOBAL_IFS_SHORT = np.load(ifs_short_path, mmap_mode='r')
        short_grid = GLOBAL_IFS_SHORT[0]
        short_lats = np.asarray(short_grid['latitude'][:, 0], dtype=np.float32)
        short_lons = np.asarray(short_grid['longitude'][0, :], dtype=np.float32)
        short_lons = (short_lons + 180.0) % 360.0 - 180.0
        target_lats = 90.0 - np.arange(Y_START_EU, Y_END_EU + 1, dtype=np.float32) * 0.25
        target_lons = -180.0 + np.arange(X_START_EU, X_END_EU + 1, dtype=np.float32) * 0.25
        GLOBAL_IFS_SHORT_Y_INDICES = np.abs(short_lats[:, None] - target_lats[None, :]).argmin(axis=0)
        lon_delta = np.abs((short_lons[:, None] - target_lons[None, :] + 180.0) % 360.0 - 180.0)
        GLOBAL_IFS_SHORT_X_INDICES = lon_delta.argmin(axis=0)

    if ifs_medium_path and Path(ifs_medium_path).exists():
        GLOBAL_IFS_MEDIUM = np.load(ifs_medium_path, mmap_mode='r')

    if aifs_long_path and Path(aifs_long_path).exists():
        GLOBAL_AIFS_LONG = np.load(aifs_long_path, mmap_mode='r')

    GLOBAL_FINAL_MAP = np.lib.format.open_memmap(
        output_path,
        mode='r+',
        dtype=target_dtype,
        shape=(N_LAT_EU, N_LON_EU)
    )


def process_europe_latitude_row_worker(y_eu: int) -> int:
    """Traite et fusionne tous les points d'une ligne de latitude Europe y_eu (N_LON_EU points)."""
    y_global = Y_START_EU + y_eu
    lat_val = float(90.0 - y_global * 0.25)
    x_indices_global = [X_START_EU + x_eu for x_eu in range(N_LON_EU)]
    lons_val = np.array([-180.0 + x_g * 0.25 for x_g in x_indices_global], dtype=np.float32)

    # 1. Remplissage des coordonnées
    GLOBAL_FINAL_MAP['latitude'][y_eu, :] = lat_val
    GLOBAL_FINAL_MAP['longitude'][y_eu, :] = lons_val

    # 2. Moyen Terme IFS (calé J3 00h..J7 00h)
    if GLOBAL_IFS_MEDIUM is not None:
        n_med_actual = min(GLOBAL_N_MED_STEPS, GLOBAL_IFS_MEDIUM.shape[0])
        med_row = GLOBAL_IFS_MEDIUM[:n_med_actual, y_global, X_START_EU:X_END_EU+1]  # (n_med_actual, N_LON_EU)
        GLOBAL_FINAL_MAP['medium_term'][y_eu, :, :n_med_actual] = med_row.T

    # 3. Long Terme AIFS (J+8..J+14)
    if GLOBAL_AIFS_LONG is not None:
        aifs_row = GLOBAL_AIFS_LONG[:, y_global, X_START_EU:X_END_EU+1, :]     # (n_days, N_LON_EU, n_scen)
        GLOBAL_FINAL_MAP['long_term'][y_eu, :, :, :] = np.transpose(aifs_row, (1, 0, 2))

    # 4. Court Terme : Interpolation horaire IFS Europe de base (n_hourly_steps, N_LON_EU)
    if GLOBAL_IFS_SHORT is not None:
        short_y = GLOBAL_IFS_SHORT_Y_INDICES[y_eu]
        ifs_row_3h = GLOBAL_IFS_SHORT[:, short_y, GLOBAL_IFS_SHORT_X_INDICES]
        hourly_ifs_row = interpolate_ifs_to_hourly(ifs_row_3h, GLOBAL_N_HOURLY_STEPS) # (n_hourly_steps, N_LON_EU)
        GLOBAL_FINAL_MAP['short_term'][y_eu, :, :] = hourly_ifs_row.T
        GLOBAL_FINAL_MAP['is_arome_domain'][y_eu, :] = False

    # 5. Injection haute résolution AROME sur les points du domaine France/Europe
    if GLOBAL_AROME_DATA is not None and GLOBAL_AROME_LATS is not None and GLOBAL_AROME_LONS is not None:
        lat_min_a = float(np.nanmin(GLOBAL_AROME_LATS))
        lat_max_a = float(np.nanmax(GLOBAL_AROME_LATS))

        if lat_min_a <= lat_val <= lat_max_a:
            for x_eu in range(N_LON_EU):
                lon_val = float(lons_val[x_eu])

                if GLOBAL_AROME_LATS.ndim == 1 and GLOBAL_AROME_LONS.ndim == 1:
                    if GLOBAL_AROME_LONS.min() <= lon_val <= GLOBAL_AROME_LONS.max():
                        y_a = int(np.argmin(np.abs(GLOBAL_AROME_LATS - lat_val)))
                        x_a = int(np.argmin(np.abs(GLOBAL_AROME_LONS - lon_val)))
                        if bool(GLOBAL_AROME_DATA[0, y_a, x_a]['valid_point']):
                            for h in range(GLOBAL_N_HOURLY_STEPS):
                                s_a = h - GLOBAL_AROME_OFFSET
                                if 0 <= s_a < GLOBAL_AROME_DATA.shape[0]:
                                    arome_pt = GLOBAL_AROME_DATA[s_a, y_a, x_a]
                                    ifs_pres = float(GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h]['pressure'])
                                    GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h] = arome_pt
                                    if np.isnan(arome_pt['pressure']) or arome_pt['pressure'] == 1013.25:
                                        GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h]['pressure'] = ifs_pres
                                    if s_a == 0 and GLOBAL_AROME_DATA.shape[0] > 1:
                                        for cf in ['low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover']:
                                            if np.isnan(GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h][cf]):
                                                next_cf = GLOBAL_AROME_DATA[1, y_a, x_a][cf]
                                                if not np.isnan(next_cf):
                                                    GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h][cf] = next_cf
                            GLOBAL_FINAL_MAP['is_arome_domain'][y_eu, x_eu] = True
                elif GLOBAL_AROME_LATS.ndim == 2:
                    lon_min_a = float(np.nanmin(GLOBAL_AROME_LONS))
                    lon_max_a = float(np.nanmax(GLOBAL_AROME_LONS))
                    if lon_min_a <= lon_val <= lon_max_a:
                        dist_sq = (GLOBAL_AROME_LATS - lat_val)**2 + (GLOBAL_AROME_LONS - lon_val)**2
                        y_a, x_a = np.unravel_index(np.nanargmin(dist_sq), GLOBAL_AROME_LATS.shape)
                        if bool(GLOBAL_AROME_DATA[0, y_a, x_a]['valid_point']):
                            for h in range(GLOBAL_N_HOURLY_STEPS):
                                s_a = h - GLOBAL_AROME_OFFSET
                                if 0 <= s_a < GLOBAL_AROME_DATA.shape[0]:
                                    arome_pt = GLOBAL_AROME_DATA[s_a, y_a, x_a]
                                    ifs_pres = float(GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h]['pressure'])
                                    GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h] = arome_pt
                                    if np.isnan(arome_pt['pressure']) or arome_pt['pressure'] == 1013.25:
                                        GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h]['pressure'] = ifs_pres
                                    if s_a == 0 and GLOBAL_AROME_DATA.shape[0] > 1:
                                        for cf in ['low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover']:
                                            if np.isnan(GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h][cf]):
                                                next_cf = GLOBAL_AROME_DATA[1, y_a, x_a][cf]
                                                if not np.isnan(next_cf):
                                                    GLOBAL_FINAL_MAP['short_term'][y_eu, x_eu, h][cf] = next_cf
                            GLOBAL_FINAL_MAP['is_arome_domain'][y_eu, x_eu] = True

    return N_LON_EU


# ==============================================================================
# 5. DÉTECTION DES DATES & HEURES DE RUN (AROME vs IFS / AIFS)
# ==============================================================================

def extract_grib_run_datetime(grib_path: Path) -> Optional[datetime]:
    """Extrait la date et l'heure de référence depuis le premier message d'un GRIB."""
    if not grib_path.exists():
        return None
    try:
        import eccodes
        with open(grib_path, 'rb') as f:
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is not None:
                try:
                    raw_date = int(eccodes.codes_get(gid, 'dataDate'))   # ex: 20260824
                    raw_time = int(eccodes.codes_get(gid, 'dataTime'))   # ex: 0, 600, 1200, 1800
                    run_h = (raw_time // 100) if raw_time > 24 else raw_time
                    run_m = (raw_time % 100) if raw_time > 24 else 0
                    y = raw_date // 10000
                    m = (raw_date % 10000) // 100
                    d = raw_date % 100
                    return datetime(y, m, d, run_h, run_m, 0)
                finally:
                    eccodes.codes_release(gid)
    except Exception:
        pass
    return None


def detect_model_run_datetime(model_type: str, data_dir: Path = Path("data")) -> Optional[datetime]:
    """Détecte la date et l'heure de référence (Run Date & Time) d'un modèle."""
    if model_type.lower() in ["ifs", "aifs", "ecmwf"]:
        for c in [data_dir / "ifs_medium_term.grib", data_dir / "aifs_ensemble.grib", data_dir / "ifs_short_term.grib"]:
            dt = extract_grib_run_datetime(c)
            if dt is not None:
                return dt

        for mc in [data_dir / "ifs_short_term_final_metadata.json", data_dir / "ifs_medium_term_final_metadata.json"]:
            if mc.exists():
                try:
                    with open(mc, 'r', encoding='utf-8') as f:
                        m = json.load(f)
                    if 'valid_times' in m and m['valid_times']:
                        return datetime.strptime(m['valid_times'][0][:19].replace('T', ' '), "%Y-%m-%d %H:%M:%S")
                except Exception:
                    pass

    elif model_type.lower() == "arome":
        meta_p = data_dir / "arome_metadata.json"
        if meta_p.exists():
            try:
                with open(meta_p, 'r', encoding='utf-8') as f:
                    m = json.load(f)
                vts = m.get('valid_times', [])
                if vts:
                    return datetime.strptime(vts[0][:19].replace('T', ' '), "%Y-%m-%d %H:%M:%S")
            except Exception:
                pass

        pearo_dir = data_dir / "arome" / "PEARO000"
        if pearo_dir.exists():
            for g in pearo_dir.glob("*.grib2"):
                dt = extract_grib_run_datetime(g)
                if dt is not None:
                    return dt

    return None


# ==============================================================================
# 6. GÉNÉRATION DE LA MATRICE EUROPE MULTI-RÉSOLUTION
# ==============================================================================

def resolve_latest_model_path(default_path: Union[str, Path], subfolder: str, filename: str) -> Optional[Path]:
    """Résout le chemin d'un modèle en cherchant en priorité dans le sous-dossier du dernier run."""
    p = Path(default_path)
    if p.exists():
        try:
            if p.stat().st_size > 1_000_000:
                return p
        except Exception:
            pass

    sub_dir = Path("data") / subfolder
    if sub_dir.exists():
        runs = sorted([d for d in sub_dir.iterdir() if d.is_dir() and (d / filename).exists()])
        if runs:
            cand = runs[-1] / filename
            try:
                if cand.stat().st_size > 1_000_000:
                    return cand
            except Exception:
                pass
    return p if p.exists() else None


def generate_themeteo_europe_matrix(
    arome_path: Union[str, Path] = "data/arome_final.npy",
    ifs_short_path: Union[str, Path] = "data/ifs_short_term_final.npy",
    ifs_medium_path: Union[str, Path] = "data/ifs_medium_term_final.npy",
    aifs_long_path: Union[str, Path] = "data/aifs_global_forecast_grid.npy",
    output_path: Union[str, Path] = "data/themeteo_europe_forecast.npy",
    num_proc: Optional[int] = None
):
    output_path = Path(output_path)
    data_dir = output_path.parent
    data_dir.mkdir(parents=True, exist_ok=True)
    num_proc = num_proc or os.cpu_count() or 4
    t_start = time.time()

    # Résolution automatique des chemins vers les derniers runs disponibles
    resolved_arome = resolve_latest_model_path(arome_path, "arome", "arome_final.npy")
    resolved_ifs_s = resolve_latest_model_path(ifs_short_path, "ifs_short", "ifs_short_term_final.npy")
    resolved_ifs_m = resolve_latest_model_path(ifs_medium_path, "ifs_medium", "ifs_medium_term_final.npy")
    resolved_aifs = resolve_latest_model_path(aifs_long_path, "aifs", "aifs_global_forecast_grid.npy")

    # 1. Validation stricte de l'intégrité des matrices d'entrée
    n_hourly_steps = N_HOURLY_STEPS
    if resolved_ifs_s and resolved_ifs_s.exists():
        ifs_s = np.load(resolved_ifs_s, mmap_mode='r')
        n_input_3h = ifs_s.shape[0]
        n_hourly_steps = (n_input_3h - 1) * 3 + 1
        print(f"📊 Court terme IFS : {n_input_3h} pas de 3h -> {n_hourly_steps} pas horaires continus (H+00 à H+{n_hourly_steps-1:02d}, calé à 00:00 UTC).")

    n_med_steps = N_MEDIUM_STEPS
    if resolved_ifs_m and resolved_ifs_m.exists():
        ifs_m = np.load(resolved_ifs_m, mmap_mode='r')
        n_med_steps = ifs_m.shape[0]
        print(f"📊 Moyen terme IFS : {n_med_steps} pas de temps (calé du Jour 3 00:00 UTC au Jour 7 00:00 UTC).")
        if n_med_steps < 20:
            raise ValueError(
                f"\n❌ ERREUR CRITIQUE : MATRICE IFS MOYEN TERME INCOMPLÈTE !\n"
                f"   • Pas trouvés : {n_med_steps} pas trouvés dans '{resolved_ifs_m}'\n"
                f"   👉 Relancez le téléchargement : python src/download_scripts/download_ifs.py\n"
                f"   👉 Puis re-parsez : python src/IFS/parse_ifs_medium_term.py"
            )

    if resolved_aifs and resolved_aifs.exists():
        aifs_l = np.load(resolved_aifs, mmap_mode='r')
        if aifs_l.shape[0] < N_LONG_DAYS:
            raise ValueError(f"❌ Données AIFS Long Terme incomplètes : {aifs_l.shape[0]}/{N_LONG_DAYS} jours trouvés dans '{resolved_aifs}'.")

    # 2. Détection automatique et calcul du décalage de run (IFS vs AROME)
    ifs_run_dt = detect_model_run_datetime("ifs", data_dir)
    arome_run_dt = detect_model_run_datetime("arome", data_dir)

    arome_offset = 0
    if ifs_run_dt is not None and arome_run_dt is not None:
        delta_seconds = (arome_run_dt - ifs_run_dt).total_seconds()
        arome_offset = round_half_up_int(delta_seconds / 3600.0)
        print(f"⏱️ Synchronisation des runs :")
        print(f"   • IFS / AIFS Run Base : {ifs_run_dt.strftime('%Y-%m-%d %H:%M')} UTC")
        print(f"   • AROME Run Base      : {arome_run_dt.strftime('%Y-%m-%d %H:%M')} UTC")
        print(f"   • Décalage temporel   : {arome_offset:+d}h ({'Synchrone' if arome_offset == 0 else f'AROME injecté à partir de H+{arome_offset:02d}'})")
    elif arome_run_dt is not None:
        arome_offset = arome_run_dt.hour % 24
        print(f"ℹ️ Run AROME détecté à {arome_run_dt.strftime('%Y-%m-%d %H:%M')} UTC (Décalage: {arome_offset:+d}h).")

    print("=" * 85)
    print(f"🌍 GÉNÉRATION DE LA MATRICE EUROPE (Lat [{LAT_MIN_EU}°N à {LAT_MAX_EU}°N], Lon [{LON_MIN_EU}°E à {LON_MAX_EU}°E])")
    print(f"📐 Grille : {N_LAT_EU} x {N_LON_EU} ({N_LAT_EU * N_LON_EU:,} points) | {num_proc} cœurs CPU")
    print("=" * 85)

    final_dtype = get_forecast_point_dtype(n_hourly_steps, n_med_steps)
    final_memmap = np.lib.format.open_memmap(
        str(output_path),
        mode='w+',
        dtype=final_dtype,
        shape=(N_LAT_EU, N_LON_EU)
    )

    tasks = list(range(N_LAT_EU))
    print("Assemblage parallèle et interpolation horaire Europe...")

    with mp.Pool(
        processes=num_proc,
        initializer=init_builder_worker,
        initargs=(str(resolved_arome or ""), str(resolved_ifs_s or ""), str(resolved_ifs_m or ""), str(resolved_aifs or ""), str(output_path), arome_offset, n_hourly_steps, n_med_steps)
    ) as pool:
        for _ in pool.imap_unordered(process_europe_latitude_row_worker, tasks, chunksize=8):
            pass

    final_memmap.flush()

    # 2. Sauvegarde des métadonnées de synchronisation
    meta_output = data_dir / "themeteo_europe_forecast_metadata.json"
    metadata_export = {
        "grid": "europe",
        "spatial_shape": [int(N_LAT_EU), int(N_LON_EU)],
        "extent": [float(LON_MIN_EU), float(LON_MAX_EU), float(LAT_MIN_EU), float(LAT_MAX_EU)],
        "ifs_run_datetime": ifs_run_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if ifs_run_dt else None,
        "arome_run_datetime": arome_run_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if arome_run_dt else None,
        "time_offset_hours": int(arome_offset),
        "n_short_term_hours": int(n_hourly_steps),
        "n_medium_term_steps": int(n_med_steps),
        "n_long_term_days": int(N_LONG_DAYS)
    }
    with open(meta_output, 'w', encoding='utf-8') as f:
        json.dump(metadata_export, f, indent=2)

    elapsed = time.time() - t_start
    print(f"Matrice Europe générée en {elapsed:.2f}s -> {output_path} {final_memmap.shape}")


if __name__ == "__main__":
    generate_themeteo_europe_matrix()


