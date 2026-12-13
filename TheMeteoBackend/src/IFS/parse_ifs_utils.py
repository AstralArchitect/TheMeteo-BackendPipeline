#!/usr/bin/env python3
"""
Module d'utilitaires et de parsing des données météorologiques ECMWF IFS Ensemble.

Ce module implémente :
1. IFS_MEMBER_DTYPE : Structure de données pour chaque membre d'ensemble brut.
2. IFS_FINAL_POINT_DTYPE : Structure agrégée par centiles (P10 / Médiane P50 / P90).
3. set_ifs_wmo() : Détermination du temps sensible adapté à la moyenne échéance (J+3 à J+7).
4. compute_ifs_percentiles() : Calcul des centiles (10% min, Médiane, 10% max) sur l'ensemble des membres.
5. load_ifs_ensemble() : Chargement robuste multi-hypercubes du fichier GRIB IFS ECMWF via cfgrib.open_datasets.
6. find_grid_indices() : Recherche des coordonnées géographiques (y, x).
"""

import os
import sys
import json
import time
import mmap
import struct
import logging
import threading
from pathlib import Path
from typing import Dict, Any, Optional, Tuple, Union, List, Callable, Set
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
# pyrefly: ignore [missing-import]



import numpy as np
from datetime import datetime, timedelta, timezone

try:
    from src.utils.rounding import round_half_up, round_half_up_numba
except ImportError:
    from utils.rounding import round_half_up, round_half_up_numba


# Configuration Windows pour les bibliothèques ecCodes si nécessaire
if sys.platform == 'win32':
    meteo_env_lib = r'C:\Users\matth\Miniconda3\envs\meteo_env\Library\bin'
    if os.path.exists(meteo_env_lib):
        os.environ['PATH'] = meteo_env_lib + ';' + os.environ.get('PATH', '')

try:
    import cfgrib
    import xarray as xr
    # Active la nouvelle convention de fusion xarray pour éviter les conflits et warnings
    xr.set_options(use_new_combine_kwarg_defaults=True)
except ImportError:
    cfgrib = None
    xr = None


# ==============================================================================
# 1. STRUCTURES DE DONNÉES NUMPY (DTYPES)
# ==============================================================================

# Structure brute pour 1 membre à 1 point de grille
IFS_MEMBER_DTYPE = np.dtype([
    ('latitude', 'f4'),
    ('longitude', 'f4'),
    ('temperature', 'f4'),              # Température à 2m (°C)
    ('dewpoint_temperature', 'f4'),     # Point de rosée (°C)
    ('relative_humidity', 'f4'),        # Humidité relative à 2m (%)
    ('apparent_temperature', 'f4'),     # Température ressentie (°C)
    ('pressure', 'f4'),                 # Pression niveau mer (hPa)
    ('wind_u', 'f4'),                   # Vent U à 10m (m/s)
    ('wind_v', 'f4'),                   # Vent V à 10m (m/s)
    ('wind_speed', 'f4'),               # Vitesse du vent (m/s)
    ('wind_direction', 'f4'),           # Direction du vent (0-360°)
    ('wind_gust_speed', 'f4'),          # Rafales (m/s)
    ('total_precipitation', 'f4'),      # Précipitations totales (mm)
    ('snow_precipitation', 'f4'),       # Précipitations neigeuses (mm)
    ('convective_precip', 'f4'),        # Précipitations convectives / averses (mm)
    ('large_scale_precip', 'f4'),       # Précipitations stratiformes / continues (mm)
    ('total_cloud_cover', 'f4'),        # Nébulosité totale (%)
    ('cape', 'f4')                      # Convective Available Potential Energy (J/kg)
])


# ==============================================================================
# 2. FORMULES MÉTÉOROLOGIQUES DE CONVERSION
# ==============================================================================

def compute_relative_humidity(t_celsius: np.ndarray, td_celsius: np.ndarray) -> np.ndarray:
    """
    Calcule l'humidité relative (%) à partir de la température et du point de rosée (formule de Magnus).
    """
    # 1 seul calcul exponentiel direct sans masques lents
    factor = 17.67 * ((td_celsius / (td_celsius + 243.5)) - (t_celsius / (t_celsius + 243.5)))
    return np.clip(100.0 * np.exp(factor, dtype=np.float32), 0.0, 100.0)


def compute_apparent_temperature(temp_c: np.ndarray, rh_pct: np.ndarray, wind_speed_ms: np.ndarray) -> np.ndarray:
    """
    Calcule la température ressentie (°C) universelle (formule Steadman / BOM).
    """
    # Formule directe sans allocation de masques
    e_hpa = (rh_pct / 100.0) * 6.105 * np.exp((17.27 * temp_c) / (237.7 + temp_c), dtype=np.float32)
    return temp_c + 0.33 * e_hpa - 0.70 * wind_speed_ms - 4.00

# ==============================================================================
# 5. CHARGEMENT DU GRIB IFS VIA STREAM PARALLÈLE PAR OFFSETS (OPTION B+)
# ==============================================================================

def get_grib_base_time(grib_path: Union[str, Path]) -> Tuple[str, int]:
    """
    Lit uniquement l'en-tête du premier message GRIB pour extraire instantanément (<1ms)
    la date de référence ('YYYY-MM-DD HH:MM') et l'heure du run (ex: 0, 6, 12, 18).
    Évite de scanner des dizaines de gigaoctets pour obtenir une métadonnée d'en-tête.
    """
    import eccodes
    grib_path = Path(grib_path)
    if not grib_path.exists():
        return "N/A", 0
    with open(str(grib_path), 'rb') as f:
        gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
        if gid is None:
            return "N/A", 0
        date_val = str(eccodes.codes_get(gid, 'dataDate'))
        time_val = str(eccodes.codes_get(gid, 'dataTime')).zfill(4)
        ref_time_str = f"{date_val[:4]}-{date_val[4:6]}-{date_val[6:8]} {time_val[:2]}:{time_val[2:]}"
        run_hour = int(time_val[:2])
        eccodes.codes_release(gid)
    return ref_time_str, run_hour


def scan_grib_step_offsets(
    grib_path: Union[str, Path],
    min_step: int = 0,
    max_step: Optional[int] = None
) -> Tuple[List[Tuple[int, int, int, Optional[Tuple[int, int, int]]]], Dict[str, Any]]:
    """
    Scanne ou charge depuis le cache index (.idx.json) les offsets binaires de chaque échéance.
    Permet de filtrer une plage d'échéances [min_step, max_step] instantanément (<1ms) sans re-scanner 50+ Go.
    """
    import eccodes
    grib_file = Path(grib_path)
    if not grib_file.exists():
        raise FileNotFoundError(f"Fichier GRIB introuvable : {grib_file}")

    file_size = grib_file.stat().st_size
    idx_path = grib_file.with_name(grib_file.name + ".idx.json")

    all_step_offsets = []
    ref_time_str = "N/A"

    # 1. Tentative de lecture de l'index sidecar (.idx.json) en < 1ms
    if idx_path.exists():
        try:
            with open(idx_path, 'r', encoding='utf-8') as f_idx:
                cached = json.load(f_idx)
            if cached.get('file_size') == file_size and 'step_offsets' in cached:
                all_step_offsets = [tuple(item) for item in cached['step_offsets']]
                ref_time_str = cached.get('base_time', 'N/A')
        except Exception:
            all_step_offsets = []

    # 2. Si aucun index valide, scan complet une seule fois et génération automatique du cache
    if not all_step_offsets:
        f = open(str(grib_path), 'rb')
        current_step = None
        first_offset = 0

        while True:
            offset = f.tell()
            try:
                gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
            except Exception:
                break

            if gid is None:
                break

            step = eccodes.codes_get(gid, 'step')
            if current_step is None:
                current_step = step
                first_offset = offset
                date_val = str(eccodes.codes_get(gid, 'dataDate'))
                time_val = str(eccodes.codes_get(gid, 'dataTime')).zfill(4)
                ref_time_str = f"{date_val[:4]}-{date_val[4:6]}-{date_val[6:8]} {time_val[:2]}:{time_val[2:]}"
            elif step != current_step:
                all_step_offsets.append((current_step, first_offset, offset))
                current_step = step
                first_offset = offset

            eccodes.codes_release(gid)

        if current_step is not None:
            all_step_offsets.append((current_step, first_offset, f.tell()))

        f.close()

        # Sauvegarde automatique de l'index pour que toutes les exécutions futures soient instantanées
        try:
            cache_payload = {
                'file_size': file_size,
                'base_time': ref_time_str,
                'step_offsets': all_step_offsets
            }
            tmp_idx = idx_path.with_suffix('.tmp.json')
            with open(tmp_idx, 'w', encoding='utf-8') as f_tmp:
                json.dump(cache_payload, f_tmp, indent=2)
            tmp_idx.replace(idx_path)
        except Exception:
            pass

    # Dictionnaire de tous les offsets par échéance pour retrouver le prédécesseur de n'importe quelle échéance
    all_steps_dict = {s[0]: (s[1], s[2]) for s in all_step_offsets}
    sorted_all_steps = sorted(all_steps_dict.keys())

    # Filtrage des échéances demandées et liaison avec l'échéance précédente pour désaccumulation
    step_offsets = []
    for s_step, s_start, s_end in all_step_offsets:
        if s_step >= min_step and (max_step is None or s_step <= max_step):
            idx_in_all = sorted_all_steps.index(s_step)
            if idx_in_all > 0:
                prev_step_val = sorted_all_steps[idx_in_all - 1]
                prev_start_end = all_steps_dict[prev_step_val]
                prev_offsets = (prev_step_val, prev_start_end[0], prev_start_end[1])
            else:
                prev_offsets = None
            step_offsets.append((s_step, s_start, s_end, prev_offsets))

    n_lat, n_lon = 721, 1440
    lats = np.linspace(90.0, -90.0, n_lat, dtype=np.float32)
    lons = np.linspace(-180.0, 179.75, n_lon, dtype=np.float32)

    meta = {
        'latitudes': lats,
        'longitudes': lons,
        'steps': [s[0] for s in step_offsets],
        'n_steps': len(step_offsets),
        'base_time': ref_time_str,
        'spatial_shape': (n_lat, n_lon)
    }

    return step_offsets, meta


# ==============================================================================
# MOTEUR DE DÉCODAGE & COORDINATION STREAMING IFS (ZÉRO ÉCRITURE SSD)
# ==============================================================================

def compute_deterministic_pop(
    tp: np.ndarray,
    rh: np.ndarray,
    tcc: np.ndarray
) -> np.ndarray:
    """
    Calcule la probabilité de précipitation (0-100%) en mode déterministe IFS.
    Calcul strictement ponctuel à la maille (0.25° ~28 km, aucun lissage de voisinage 3x3) :
      1. Intensité physique directe de pluie par cellule.
      2. A priori d'air saturé sous couverture nuageuse totale (risque de bruine locale).
    """
    tp_clean = np.maximum(0.0, np.nan_to_num(tp, nan=0.0))
    rh_clean = np.nan_to_num(rh, nan=0.0)
    tcc_clean = np.nan_to_num(tcc, nan=0.0)

    # 1. Probabilité ponctuelle directe à la maille selon le taux horaire (mm/h)
    # Démarre à 25% dès le seuil de détection (0.05 mm/h), 50% à 0.25 mm/h, 80% à 1.0 mm/h, 95-100% dès 2.0 mm/h
    p_point = np.zeros_like(tp_clean, dtype=np.float32)
    precip_mask = (tp_clean >= 0.05)
    p_point[precip_mask] = np.clip(
        25.0 + (tp_clean[precip_mask] - 0.05) / 1.95 * 75.0,
        25.0,
        100.0
    )

    # 2. A priori d'air saturé (RH >= 88%) sous ciel très couvert (TCC >= 80%) sans pluie explicite
    moisture_prior = (
        np.clip((rh_clean - 88.0) / 12.0, 0.0, 1.0) *
        np.clip((tcc_clean - 80.0) / 20.0, 0.0, 1.0) * 15.0
    )

    # Évaluation ponctuelle pure à la maille (0.25°)
    pop_det = np.where(precip_mask, p_point, moisture_prior)

    return np.clip(pop_det, 0.0, 100.0).astype(np.float32)

try:
    import numba as nb
    from numba.core import types as _nb_types
    from numba.extending import intrinsic as _nb_intrinsic
    HAS_NUMBA = True
except ImportError:
    nb = None
    HAS_NUMBA = False

if HAS_NUMBA:
    @_nb_intrinsic
    def _u32_bits_to_f32(typingctx, val):
        sig = _nb_types.float32(_nb_types.uint32)
        def codegen(ctx, builder, sig, args):
            return builder.bitcast(args[0], ctx.get_value_type(_nb_types.float32))
        return sig, codegen

    @_nb_intrinsic
    def _f32_to_u32_bits(typingctx, val):
        sig = _nb_types.uint32(_nb_types.float32)
        def codegen(ctx, builder, sig, args):
            return builder.bitcast(args[0], ctx.get_value_type(_nb_types.uint32))
        return sig, codegen

    @nb.njit
    def _fp16_u16_to_f32(h: np.uint16) -> np.float32:
        u = np.uint32(h)
        sign = (u & np.uint32(0x8000)) << np.uint32(16)
        exp = (u >> np.uint32(10)) & np.uint32(0x1F)
        mant = u & np.uint32(0x03FF)
        if exp == 0:
            if mant == 0:
                return _u32_bits_to_f32(sign)
            while (mant & np.uint32(0x0400)) == 0:
                mant <<= np.uint32(1)
                exp -= np.uint32(1)
            exp += np.uint32(1)
            mant &= np.uint32(0x03FF)
            return _u32_bits_to_f32(sign | ((exp + np.uint32(112)) << np.uint32(23)) | (mant << np.uint32(13)))
        elif exp == 31:
            return _u32_bits_to_f32(sign | np.uint32(0x7F800000) | (mant << np.uint32(13)))
        return _u32_bits_to_f32(sign | ((exp + np.uint32(112)) << np.uint32(23)) | (mant << np.uint32(13)))

    @nb.njit
    def _f32_to_fp16_u16(val: float) -> np.uint16:
        u = _f32_to_u32_bits(np.float32(val))
        sign = (u >> np.uint32(16)) & np.uint32(0x8000)
        exp = int((u >> np.uint32(23)) & np.uint32(0xFF)) - 127 + 15
        mant = u & np.uint32(0x7FFFFF)
        if exp <= 0:
            if exp < -10:
                return np.uint16(sign)
            return np.uint16(sign | (((mant | np.uint32(0x800000)) + (np.uint32(1) << np.uint32(13 - exp))) >> np.uint32(14 - exp)))
        elif exp >= 31:
            if mant != 0 and exp == 143:
                return np.uint16(sign | np.uint32(0x7E00))
            return np.uint16(sign | np.uint32(0x7C00))
        mant = (mant + np.uint32(0x0FFF) + ((mant >> np.uint32(13)) & np.uint32(1))) >> np.uint32(13)
        if mant > np.uint32(0x3FF):
            mant = np.uint32(0)
            exp += 1
            if exp >= 31:
                return np.uint16(sign | np.uint32(0x7C00))
        return np.uint16(sign | (np.uint32(exp) << np.uint32(10)) | mant)

    @nb.njit(inline='always')
    def _steadman_at(tc: float, rh: float, ws: float) -> float:
        e_hpa = (rh / 100.0) * 6.105 * np.exp((17.27 * tc) / (237.7 + tc))
        return tc + 0.33 * e_hpa - 0.70 * ws - 4.00

    @nb.njit(inline='always')
    def _ifs_med_wmo_scalar(pop: float, total_precip: float, snow_precip: float, temp: float, cloud_cover: float) -> np.int16:
        precip = (pop >= 45.0) or (total_precip >= 0.1)
        if precip:
            snow = ((temp <= 0.5) and (snow_precip >= 0.1)) or ((temp <= 1.0) and (snow_precip > 0.0))
            if snow:
                if (total_precip < 1.0) or (cloud_cover < 75.0):
                    return np.int16(85) if total_precip < 1.0 else np.int16(86)
                if total_precip < 3.0:
                    return np.int16(71)
                elif total_precip < 8.0:
                    return np.int16(73)
                return np.int16(75)
            if (temp > 0.5) and (temp <= 2.5) and (snow_precip > 0.05):
                return np.int16(68) if total_precip < 3.0 else np.int16(69)
            is_heavy = (total_precip >= 2.0)
            is_stratiform = (cloud_cover >= 75.0) and (not is_heavy)
            if is_stratiform:
                if total_precip < 0.4:
                    return np.int16(51)
                elif total_precip < 2.5:
                    return np.int16(61)
                elif total_precip < 8.0:
                    return np.int16(63)
                return np.int16(65)
            return np.int16(81) if is_heavy else np.int16(80)
        else:
            if cloud_cover < 15.0:
                return np.int16(0)
            elif cloud_cover < 35.0:
                return np.int16(1)
            elif cloud_cover < 75.0:
                return np.int16(2)
            return np.int16(3)

    @nb.njit(fastmath=True, inline='always')
    def _partition(arr, low, high):
        pivot = arr[high]
        i = low
        for j in range(low, high):
            if arr[j] <= pivot:
                arr[i], arr[j] = arr[j], arr[i]
                i += 1
        arr[i], arr[high] = arr[high], arr[i]
        return i

    @nb.njit(fastmath=True, inline='always')
    def _quickselect_kth(arr, k):
        low = 0
        high = len(arr) - 1
        while low < high:
            p = _partition(arr, low, high)
            if p == k:
                return arr[k]
            elif p < k:
                low = p + 1
            else:
                high = p - 1
        return arr[k]

    @nb.njit(fastmath=True, inline='always')
    def _select_10_50_90(arr, i10, i50, i90):
        _quickselect_kth(arr, i50)
        low = 0
        high = i50 - 1
        while low < high:
            p = _partition(arr, low, high)
            if p == i10:
                break
            elif p < i10:
                low = p + 1
            else:
                high = p - 1
        low = i50 + 1
        high = len(arr) - 1
        while low < high:
            p = _partition(arr, low, high)
            if p == i90:
                break
            elif p < i90:
                low = p + 1
            else:
                high = p - 1
        return arr[i10], arr[i50], arr[i90]

    @nb.njit(parallel=True, fastmath=True)
    def _build_ifs_medium_step_numba(
        t2m_u16: np.ndarray,
        d2m_u16: np.ndarray,
        msl_f32: np.ndarray,
        u10_u16: np.ndarray,
        v10_u16: np.ndarray,
        fg10_u16: np.ndarray,
        has_fg: bool,
        tp_f32: np.ndarray,
        sf_u16: np.ndarray,
        has_sf: bool,
        tcc_u16: np.ndarray,
        out_u16: np.ndarray,
        out_wmo: np.ndarray
    ):
        """
        Agrège en UNE SEULE passe parallèle par point (y, x) les 50 membres IFS Moyen Terme :
        zéro tableau 3D temporaire (économise ~1 Go de RAM) et ~20x plus rapide que 10 passes NumPy partition/median.
        """
        n_mem = t2m_u16.shape[0]
        ny = t2m_u16.shape[1]
        nx = t2m_u16.shape[2]

        if n_mem >= 50:
            i10, i50, i90 = 5, 25, 44
        else:
            i10 = max(0, int(0.10 * (n_mem - 1)))
            i50 = max(0, int(0.50 * (n_mem - 1)))
            i90 = min(n_mem - 1, int(0.90 * (n_mem - 1)))

        even_med = (n_mem >= 2) and ((n_mem % 2) == 0)
        mid_hi = n_mem // 2
        mid_lo = mid_hi - 1 if even_med else mid_hi

        for y in nb.prange(ny):
            # Tampons contigus L2 par ligne (1440 x 50 floats = 288 Ko/var, lecture séquentielle unitaire sur x)
            r_t = np.empty((nx, n_mem), dtype=np.float32)
            r_rh = np.empty((nx, n_mem), dtype=np.float32)
            r_p = np.empty((nx, n_mem), dtype=np.float32)
            r_ws = np.empty((nx, n_mem), dtype=np.float32)
            r_u = np.empty((nx, n_mem), dtype=np.float32)
            r_v = np.empty((nx, n_mem), dtype=np.float32)
            r_fg = np.empty((nx, n_mem), dtype=np.float32)
            r_tp = np.empty((nx, n_mem), dtype=np.float32)
            r_sf = np.empty((nx, n_mem), dtype=np.float32)
            r_tcc = np.empty((nx, n_mem), dtype=np.float32)
            rain_counts = np.zeros(nx, dtype=np.int32)
            tmp27 = np.empty(27, dtype=np.float32)

            for m in range(n_mem):
                for x in range(nx):
                    tc = _fp16_u16_to_f32(t2m_u16[m, y, x])
                    td = _fp16_u16_to_f32(d2m_u16[m, y, x])
                    fac = 17.67 * ((td / (td + 243.5)) - (tc / (tc + 243.5)))
                    rh_v = 100.0 * np.exp(fac)
                    if rh_v < 0.0:
                        rh_v = 0.0
                    elif rh_v > 100.0:
                        rh_v = 100.0

                    u_v = _fp16_u16_to_f32(u10_u16[m, y, x])
                    v_v = _fp16_u16_to_f32(v10_u16[m, y, x])
                    ws_v = np.sqrt(u_v * u_v + v_v * v_v)

                    tp_v = tp_f32[m, y, x]
                    if tp_v > 0.1:
                        rain_counts[x] += 1

                    r_t[x, m] = tc
                    r_rh[x, m] = rh_v
                    r_p[x, m] = msl_f32[m, y, x]
                    r_ws[x, m] = ws_v
                    r_u[x, m] = u_v
                    r_v[x, m] = v_v
                    if has_fg:
                        r_fg[x, m] = _fp16_u16_to_f32(fg10_u16[m, y, x])
                    r_tp[x, m] = tp_v
                    if has_sf:
                        r_sf[x, m] = _fp16_u16_to_f32(sf_u16[m, y, x])
                    r_tcc[x, m] = _fp16_u16_to_f32(tcc_u16[m, y, x])

            for x in range(nx):
                b_t = r_t[x]
                b_rh = r_rh[x]
                b_p = r_p[x]
                b_ws = r_ws[x]
                b_u = r_u[x]
                b_v = r_v[x]
                b_fg = r_fg[x]
                b_tp = r_tp[x]
                b_sf = r_sf[x]
                b_tcc = r_tcc[x]

                t_10, t_50, t_90 = _select_10_50_90(b_t, i10, i50, i90)
                rh_10, rh_50, rh_90 = _select_10_50_90(b_rh, i10, i50, i90)
                p_10, p_50, p_90 = _select_10_50_90(b_p, i10, i50, i90)
                ws_10, ws_50, ws_90 = _select_10_50_90(b_ws, i10, i50, i90)
                if has_fg:
                    fg_10, fg_50, fg_90 = _select_10_50_90(b_fg, i10, i50, i90)
                else:
                    fg_10, fg_50, fg_90 = 0.0, 0.0, 0.0
                tcc_10, tcc_50, tcc_90 = _select_10_50_90(b_tcc, i10, i50, i90)

                _quickselect_kth(b_u, mid_hi)
                if even_med:
                    _quickselect_kth(b_u, mid_lo)
                    u_med = 0.5 * (b_u[mid_lo] + b_u[mid_hi])
                else:
                    u_med = b_u[mid_hi]

                _quickselect_kth(b_v, mid_hi)
                if even_med:
                    _quickselect_kth(b_v, mid_lo)
                    v_med = 0.5 * (b_v[mid_lo] + b_v[mid_hi])
                else:
                    v_med = b_v[mid_hi]

                wdir = (270.0 - np.degrees(np.arctan2(v_med, u_med))) % 360.0

                at_50 = _steadman_at(t_50, rh_50, ws_50)
                at_10 = _steadman_at(t_10, rh_10, ws_90)
                at_90 = _steadman_at(t_90, rh_90, ws_10)

                pop = (float(rain_counts[x]) / float(n_mem)) * 100.0

                b_tp.sort()
                if pop >= 45.0 and rain_counts[x] > 0:
                    n_rain = rain_counts[x]
                    start_rain = n_mem - n_rain
                    mid_rain = start_rain + (n_rain // 2)
                    if (n_rain % 2) == 1:
                        tp_cond = b_tp[mid_rain]
                    else:
                        tp_cond = 0.5 * (b_tp[mid_rain - 1] + b_tp[mid_rain])
                    tp_50 = tp_cond
                else:
                    tp_50 = 0.0

                tp_10 = round_half_up_numba(b_tp[i10]) if b_tp[i10] > 2.0 else b_tp[i10]
                tp_90 = round_half_up_numba(b_tp[i90]) if b_tp[i90] > 2.0 else b_tp[i90]

                if has_sf:
                    _quickselect_kth(b_sf, mid_hi)
                    if even_med:
                        _quickselect_kth(b_sf, mid_lo)
                        sf_raw = 0.5 * (b_sf[mid_lo] + b_sf[mid_hi])
                    else:
                        sf_raw = b_sf[mid_hi]
                    sf_50 = round_half_up_numba(sf_raw) if sf_raw > 2.0 else sf_raw
                else:
                    sf_50 = 0.0

                wmo_code = _ifs_med_wmo_scalar(pop, tp_50, sf_50, t_50, tcc_50)

                tmp27[0] = pop
                tmp27[1] = t_10
                tmp27[2] = t_50
                tmp27[3] = t_90
                tmp27[4] = at_10
                tmp27[5] = at_50
                tmp27[6] = at_90
                tmp27[7] = rh_10
                tmp27[8] = rh_50
                tmp27[9] = rh_90
                tmp27[10] = p_10
                tmp27[11] = p_50
                tmp27[12] = p_90
                tmp27[13] = ws_10
                tmp27[14] = ws_50
                tmp27[15] = ws_90
                tmp27[16] = wdir
                tmp27[17] = fg_10
                tmp27[18] = fg_50
                tmp27[19] = fg_90
                tmp27[20] = tp_10
                tmp27[21] = tp_50
                tmp27[22] = tp_90
                tmp27[23] = sf_50
                tmp27[24] = tcc_10
                tmp27[25] = tcc_50
                tmp27[26] = tcc_90

                for k in range(27):
                    out_u16[k, y, x] = _f32_to_fp16_u16(tmp27[k])
                out_wmo[y, x] = wmo_code

    @nb.njit(parallel=True, fastmath=True)
    def _compute_median_daily_precip_kernel(
        delta_tp_50: np.ndarray,
        duration_scale: float,
        out_daily: np.ndarray
    ):
        """
        Calcule pour chaque point (y, x) la médiane inconditionnelle des 50 membres d'ensemble IFS sur 24h :
        - Règle d'arrondi : si med > 2.0mm -> arrondie à l'unité, sinon arrondie à 0.1mm.
        """
        ny = delta_tp_50.shape[1]
        nx = delta_tp_50.shape[2]
        for y in nb.prange(ny):
            buf = np.empty(50, dtype=np.float32)
            for x in range(nx):
                for m in range(50):
                    buf[m] = delta_tp_50[m, y, x] * duration_scale
                for i in range(1, 50):
                    key = buf[i]
                    j = i - 1
                    while j >= 0 and buf[j] > key:
                        buf[j + 1] = buf[j]
                        j -= 1
                    buf[j + 1] = key
                med = 0.5 * (buf[24] + buf[25])
                if med > 2.0:
                    out_daily[y, x] = round_half_up_numba(med)
                else:
                    out_daily[y, x] = round_half_up_numba(med * 10.0) / 10.0
else:
    def _compute_median_daily_precip_kernel(
        delta_tp_50: np.ndarray,
        duration_scale: float,
        out_daily: np.ndarray
    ):
        scaled = delta_tp_50 * duration_scale
        med = np.median(scaled, axis=0)
        out_daily[:] = np.where(med > 2.0, round_half_up(med), round_half_up(med * 10.0) / 10.0)


def _as_u16_view_f16(arr: np.ndarray) -> np.ndarray:
    arr_f16 = arr if arr.dtype == np.float16 else arr.astype(np.float16)
    if not arr_f16.flags['C_CONTIGUOUS']:
        arr_f16 = np.ascontiguousarray(arr_f16)
    return arr_f16.view(np.uint16)


def _as_c_f32(arr: np.ndarray) -> np.ndarray:
    arr_f32 = arr if arr.dtype == np.float32 else arr.astype(np.float32)
    return arr_f32 if arr_f32.flags['C_CONTIGUOUS'] else np.ascontiguousarray(arr_f32)


def build_step_array(
    var_buffers: Dict[str, np.ndarray],
    output_dtype: np.dtype,
    wmo_func: Optional[Callable] = None,
    in_place: bool = True,
    grid_latitudes: Optional[np.ndarray] = None,
    grid_longitudes: Optional[np.ndarray] = None
) -> np.ndarray:
    """
    Construit la matrice 2D [lat, lon] au format structuré 'output_dtype' à partir des buffers physiques bruts.
    Prend en charge de façon unifiée :
      • Mode Court Terme (Déterministe membre 0 / wmo_func court terme)
      • Mode Moyen Terme (Percentiles P10 / P50 / P90 via kernel Numba fusionné < 0.4s/pas, 0 copie 3D)
    """
    if not var_buffers:
        raise ValueError("Aucun champ IFS disponible pour construire l'échéance.")
    first_buffer = next(iter(var_buffers.values()))
    if first_buffer.ndim < 2:
        raise ValueError(f"Un champ IFS doit avoir au moins deux dimensions, reçu {first_buffer.shape}.")
    n_lat, n_lon = first_buffer.shape[-2:]

    if grid_latitudes is None:
        grid_latitudes = np.linspace(90.0, -90.0, n_lat, dtype=np.float32)
    if grid_longitudes is None:
        grid_longitudes = np.linspace(-180.0, 180.0, n_lon, endpoint=False, dtype=np.float32)
    if grid_latitudes.shape != (n_lat,) or grid_longitudes.shape != (n_lon,):
        raise ValueError(
            f"Axes de grille incompatibles avec les champs IFS {(n_lat, n_lon)} : "
            f"{grid_latitudes.shape}, {grid_longitudes.shape}."
        )

    step_arr = np.zeros((n_lat, n_lon), dtype=output_dtype)
    names = output_dtype.names

    # Coordonnées géographiques 2D
    if 'latitude' in names:
        step_arr['latitude'] = grid_latitudes[:, None]
    if 'longitude' in names:
        step_arr['longitude'] = grid_longitudes[None, :]
    if 'valid_point' in names:
        step_arr['valid_point'] = True
    if 'low_cloud_cover' in names:
        step_arr['low_cloud_cover'] = np.nan
    if 'medium_cloud_cover' in names:
        step_arr['medium_cloud_cover'] = np.nan
    if 'high_cloud_cover' in names:
        step_arr['high_cloud_cover'] = np.nan
    is_medium = ('temperature_p10' in names or 'temperature_p90' in names or 'probability_of_instability' in names)

    # Voie rapide Numba fusionnée pour IFS Moyen Terme (élimine 10 passes partition/median et ~1 Go de RAM temporaire)
    if (
        is_medium
        and HAS_NUMBA
        and all(k in var_buffers for k in ('2t', '2d', 'msl', '10u', '10v', 'tp', 'tcc'))
        and var_buffers['2t'].ndim == 3
    ):
        dummy_u16 = np.zeros((1, 1, 1), dtype=np.uint16)
        has_fg = ('10fg' in var_buffers) and (var_buffers['10fg'].shape[0] == var_buffers['2t'].shape[0])
        has_sf = ('sf' in var_buffers) and (var_buffers['sf'].shape[0] == var_buffers['2t'].shape[0])

        out_u16 = np.empty((27, n_lat, n_lon), dtype=np.uint16)
        out_wmo = np.empty((n_lat, n_lon), dtype=np.int16)

        # Les pas du Moyen Terme sont stockés en mm/3h (taux horaire mm/h * 3.0)
        tp_3h = _as_c_f32(var_buffers['tp'] * 3.0)
        sf_3h_buf = var_buffers['sf'] * 3.0 if has_sf else dummy_u16

        _build_ifs_medium_step_numba(
            _as_u16_view_f16(var_buffers['2t']),
            _as_u16_view_f16(var_buffers['2d']),
            _as_c_f32(var_buffers['msl']),
            _as_u16_view_f16(var_buffers['10u']),
            _as_u16_view_f16(var_buffers['10v']),
            _as_u16_view_f16(var_buffers['10fg']) if has_fg else dummy_u16,
            has_fg,
            tp_3h,
            _as_u16_view_f16(sf_3h_buf) if has_sf else dummy_u16,
            has_sf,
            _as_u16_view_f16(var_buffers['tcc']),
            out_u16,
            out_wmo
        )

        out_f16 = out_u16.view(np.float16)
        _field_map = (
            (0, ('probability_of_precip',)),
            (1, ('temperature_p10',)),
            (2, ('temperature', 'temperature_p50')),
            (3, ('temperature_p90',)),
            (4, ('apparent_temperature_p10',)),
            (5, ('apparent_temperature', 'apparent_temperature_p50')),
            (6, ('apparent_temperature_p90',)),
            (7, ('relative_humidity_p10',)),
            (8, ('relative_humidity', 'relative_humidity_p50')),
            (9, ('relative_humidity_p90',)),
            (10, ('pressure_p10',)),
            (11, ('pressure', 'pressure_p50')),
            (12, ('pressure_p90',)),
            (13, ('wind_speed_p10',)),
            (14, ('wind_speed', 'wind_speed_p50')),
            (15, ('wind_speed_p90',)),
            (16, ('wind_direction', 'wind_direction_p50')),
            (17, ('wind_gust_speed_p10',)),
            (18, ('wind_gust_speed', 'wind_gust_speed_p50')),
            (19, ('wind_gust_speed_p90',)),
            (20, ('total_precipitation_p10',)),
            (21, ('total_precipitation', 'total_precipitation_p50')),
            (22, ('total_precipitation_p90',)),
            (23, ('snow_precipitation', 'snow_precipitation_p50')),
            (24, ('total_cloud_cover_p10',)),
            (25, ('total_cloud_cover', 'total_cloud_cover_p50')),
            (26, ('total_cloud_cover_p90',)),
        )
        for ch_idx, cand_names in _field_map:
            for fn in cand_names:
                if fn in names:
                    step_arr[fn] = out_f16[ch_idx]

        if 'probability_of_instability' in names:
            step_arr['probability_of_instability'] = 0.0

        if wmo_func is not None and 'wmo_int' in names:
            if getattr(wmo_func, '__name__', '') == 'set_ifs_wmo':
                step_arr['wmo_int'] = out_wmo
            else:
                step_data = {
                    name: step_arr[name] for name in names
                    if name not in ('wmo_int', 'probability_of_thunderstorm', 'probability_of_instability')
                }
                for k, v in var_buffers.items():
                    step_data[k] = v
                wmo_grid, prob_grid = wmo_func(step_data)
                step_arr['wmo_int'] = wmo_grid
                if 'probability_of_instability' in names:
                    step_arr['probability_of_instability'] = prob_grid
                del step_data

        del out_f16, out_u16, out_wmo
        return step_arr

    # 1. Températures réelles (°C)
    if '2t' in var_buffers:
        if is_medium:
            t_buf = var_buffers['2t'] if in_place else var_buffers['2t'].copy()
            t_buf.partition((5, 25, 44), axis=0)
            t_med = t_buf[25]
            if 'temperature' in names:
                step_arr['temperature'] = t_med
            if 'temperature_p50' in names:
                step_arr['temperature_p50'] = t_med
            if 'temperature_p10' in names:
                step_arr['temperature_p10'] = t_buf[5]
            if 'temperature_p90' in names:
                step_arr['temperature_p90'] = t_buf[44]
        else:
            t0 = var_buffers['2t'][0]
            if 'temperature' in names:
                step_arr['temperature'] = t0
            if 'temperature_p50' in names:
                step_arr['temperature_p50'] = t0

    # 2. Humidité relative (%)
    if '2t' in var_buffers and '2d' in var_buffers:
        if is_medium:
            rh_all = compute_relative_humidity(var_buffers['2t'], var_buffers['2d'])
            rh_all.partition((5, 25, 44), axis=0)
            rh_med = rh_all[25]
            if 'relative_humidity' in names:
                step_arr['relative_humidity'] = rh_med
            if 'relative_humidity_p50' in names:
                step_arr['relative_humidity_p50'] = rh_med
            if 'relative_humidity_p10' in names:
                step_arr['relative_humidity_p10'] = rh_all[5]
            if 'relative_humidity_p90' in names:
                step_arr['relative_humidity_p90'] = rh_all[44]
            del rh_all
        else:
            rh0 = compute_relative_humidity(var_buffers['2t'][0], var_buffers['2d'][0])
            if 'relative_humidity' in names:
                step_arr['relative_humidity'] = rh0
            if 'relative_humidity_p50' in names:
                step_arr['relative_humidity_p50'] = rh0

    # 3. Pression au niveau de la mer (hPa)
    if 'msl' in var_buffers:
        if is_medium:
            msl_buf = var_buffers['msl'] if in_place else var_buffers['msl'].copy()
            msl_buf.partition((5, 25, 44), axis=0)
            p_med = msl_buf[25]
            if 'pressure' in names:
                step_arr['pressure'] = p_med
            if 'pressure_p50' in names:
                step_arr['pressure_p50'] = p_med
            if 'pressure_p10' in names:
                step_arr['pressure_p10'] = msl_buf[5]
            if 'pressure_p90' in names:
                step_arr['pressure_p90'] = msl_buf[44]
        else:
            p0 = var_buffers['msl'][0]
            if 'pressure' in names:
                step_arr['pressure'] = p0
            if 'pressure_p50' in names:
                step_arr['pressure_p50'] = p0

    # 4. Vent moyen à 10m (m/s) & Direction (°)
    if '10u' in var_buffers and '10v' in var_buffers:
        if is_medium:
            ws_all = np.hypot(var_buffers['10u'], var_buffers['10v'])
            ws_all.partition((5, 25, 44), axis=0)
            ws_med = ws_all[25]
            if 'wind_speed' in names:
                step_arr['wind_speed'] = ws_med
            if 'wind_speed_p50' in names:
                step_arr['wind_speed_p50'] = ws_med
            if 'wind_speed_p10' in names:
                step_arr['wind_speed_p10'] = ws_all[5]
            if 'wind_speed_p90' in names:
                step_arr['wind_speed_p90'] = ws_all[44]
            del ws_all

            u_med = np.median(var_buffers['10u'], axis=0)
            v_med = np.median(var_buffers['10v'], axis=0)
            wdir_med = (270.0 - np.rad2deg(np.arctan2(v_med, u_med))) % 360.0
            if 'wind_direction' in names:
                step_arr['wind_direction'] = wdir_med
            if 'wind_direction_p50' in names:
                step_arr['wind_direction_p50'] = wdir_med
            del u_med, v_med
        else:
            u0 = var_buffers['10u'][0]
            v0 = var_buffers['10v'][0]
            ws0 = np.hypot(u0, v0)
            wdir0 = (270.0 - np.rad2deg(np.arctan2(v0, u0))) % 360.0
            if 'wind_speed' in names:
                step_arr['wind_speed'] = ws0
            if 'wind_speed_p50' in names:
                step_arr['wind_speed_p50'] = ws0
            if 'wind_direction' in names:
                step_arr['wind_direction'] = wdir0
            if 'wind_direction_p50' in names:
                step_arr['wind_direction_p50'] = wdir0
            del u0, v0

    # 5. Températures ressenties (°C)
    if 'apparent_temperature' in names:
        step_arr['apparent_temperature'] = compute_apparent_temperature(
            step_arr['temperature'], step_arr['relative_humidity'], step_arr['wind_speed']
        )
    if 'apparent_temperature_p50' in names:
        step_arr['apparent_temperature_p50'] = compute_apparent_temperature(
            step_arr['temperature'], step_arr['relative_humidity'], step_arr['wind_speed']
        )
    if 'apparent_temperature_p10' in names:
        step_arr['apparent_temperature_p10'] = compute_apparent_temperature(
            step_arr['temperature_p10'], step_arr['relative_humidity_p10'], step_arr['wind_speed_p90']
        )
    if 'apparent_temperature_p90' in names:
        step_arr['apparent_temperature_p90'] = compute_apparent_temperature(
            step_arr['temperature_p90'], step_arr['relative_humidity_p90'], step_arr['wind_speed_p10']
        )

    # 6. Rafales de vent (m/s)
    if '10fg' in var_buffers:
        if is_medium:
            fg_buf = var_buffers['10fg'] if in_place else var_buffers['10fg'].copy()
            fg_buf.partition((5, 25, 44), axis=0)
            g_med = fg_buf[25]
            if 'wind_gust_speed' in names:
                step_arr['wind_gust_speed'] = g_med
            if 'wind_gust_speed_p50' in names:
                step_arr['wind_gust_speed_p50'] = g_med
            if 'wind_gust_speed_p10' in names:
                step_arr['wind_gust_speed_p10'] = fg_buf[5]
            if 'wind_gust_speed_p90' in names:
                step_arr['wind_gust_speed_p90'] = fg_buf[44]
        else:
            g0 = var_buffers['10fg'][0]
            if 'wind_gust_speed' in names:
                step_arr['wind_gust_speed'] = g0
            if 'wind_gust_speed_p50' in names:
                step_arr['wind_gust_speed_p50'] = g0

    # 7. Neige & Nébulosité (calculés AVANT PoP et WMO pour fournir total_cloud_cover et snow_precipitation)
    if 'sf' in var_buffers:
        sf_source = (var_buffers['sf'] * 3.0) if is_medium else var_buffers['sf']
        sf_raw = np.median(sf_source, axis=0) if is_medium else sf_source[0]
        sf_val = np.where(sf_raw > 2.0, round_half_up(sf_raw), sf_raw)
        if 'snow_precipitation' in names:
            step_arr['snow_precipitation'] = sf_val
        if 'snow_precipitation_p50' in names:
            step_arr['snow_precipitation_p50'] = sf_val

    if 'tcc' in var_buffers:
        if is_medium:
            tcc_buf = var_buffers['tcc'] if in_place else var_buffers['tcc'].copy()
            tcc_buf.partition((5, 25, 44), axis=0)
            tcc_med = tcc_buf[25]
            if 'total_cloud_cover' in names:
                step_arr['total_cloud_cover'] = tcc_med
            if 'total_cloud_cover_p50' in names:
                step_arr['total_cloud_cover_p50'] = tcc_med
            if 'total_cloud_cover_p10' in names:
                step_arr['total_cloud_cover_p10'] = tcc_buf[5]
            if 'total_cloud_cover_p90' in names:
                step_arr['total_cloud_cover_p90'] = tcc_buf[44]
        else:
            tcc_val = var_buffers['tcc'][0]
            if 'total_cloud_cover' in names:
                step_arr['total_cloud_cover'] = tcc_val
            if 'total_cloud_cover_p50' in names:
                step_arr['total_cloud_cover_p50'] = tcc_val

        # 8. Probabilité de pluie (%) : d'ensemble en Moyen Terme (seuil >= 0.1 mm/3h), déterministe pure en Court Terme
    if not is_medium and 'ensemble_pop' in var_buffers and 'probability_of_precip' in names:
        ensemble_pop = var_buffers['ensemble_pop']
        if ensemble_pop.ndim == 3:
            ensemble_pop = ensemble_pop[0]
        step_arr['probability_of_precip'] = np.clip(ensemble_pop, 0.0, 100.0)
    elif 'tp' in var_buffers and 'probability_of_precip' in names:
        if is_medium:
            step_arr['probability_of_precip'] = np.mean((var_buffers['tp'] * 3.0) > 0.1, axis=0, dtype=np.float32) * 100.0
        else:
            tp0 = var_buffers['tp'][0] if var_buffers['tp'].ndim == 3 else var_buffers['tp']
            rh0 = step_arr['relative_humidity']
            tcc0 = step_arr['total_cloud_cover']
            step_arr['probability_of_precip'] = compute_deterministic_pop(tp0, rh0, tcc0)

    # 9. Précipitations totales (mm/3h) - règle > 2mm arrondie à l'unité (assignées AVANT wmo_func)
    if 'tp' in var_buffers:
        if is_medium:
            tp_buf = (var_buffers['tp'] * 3.0) if in_place else (var_buffers['tp'] * 3.0).copy()
            tp_buf.sort(axis=0)
            # Calcul conditionnel : si PoP >= 45%, médiane des membres pluvieux (>= 0.1mm), sinon 0.0
            n_rain_grid = np.sum(tp_buf >= 0.1, axis=0)
            pop_grid = (n_rain_grid.astype(np.float32) / float(tp_buf.shape[0])) * 100.0

            tp_med = np.zeros_like(tp_buf[0])
            for y_i in range(tp_buf.shape[1]):
                for x_i in range(tp_buf.shape[2]):
                    nr = n_rain_grid[y_i, x_i]
                    if pop_grid[y_i, x_i] >= 45.0 and nr > 0:
                        start_r = tp_buf.shape[0] - nr
                        mid_r = start_r + (nr // 2)
                        val_c = tp_buf[mid_r, y_i, x_i] if (nr % 2) == 1 else 0.5 * (tp_buf[mid_r - 1, y_i, x_i] + tp_buf[mid_r, y_i, x_i])
                        tp_med[y_i, x_i] = val_c
                    else:
                        tp_med[y_i, x_i] = 0.0

            if 'total_precipitation' in names:
                step_arr['total_precipitation'] = tp_med
            if 'total_precipitation_p50' in names:
                step_arr['total_precipitation_p50'] = tp_med
            if 'snow_precipitation' in names:
                step_arr['snow_precipitation'] = np.minimum(step_arr['snow_precipitation'], tp_med)
            if 'snow_precipitation_p50' in names:
                step_arr['snow_precipitation_p50'] = np.minimum(step_arr['snow_precipitation_p50'], tp_med)
            if 'total_precipitation_p10' in names:
                p10 = tp_buf[5]
                step_arr['total_precipitation_p10'] = np.where(p10 > 2.0, round_half_up(p10), p10)
            if 'total_precipitation_p90' in names:
                p90 = tp_buf[44]
                step_arr['total_precipitation_p90'] = np.where(p90 > 2.0, round_half_up(p90), p90)
        else:
            tp0 = var_buffers['tp'][0]
            tp0_round = np.where(tp0 > 2.0, round_half_up(tp0), tp0)
            if 'total_precipitation' in names:
                step_arr['total_precipitation'] = tp0_round
            if 'precipitation_q90' in names:
                step_arr['precipitation_q90'] = tp0_round
            if 'precipitation_cond' in names:
                step_arr['precipitation_cond'] = tp0_round
            if 'max_possible_precipitation' in names:
                step_arr['max_possible_precipitation'] = tp0_round
            if 'total_precipitation_p50' in names:
                step_arr['total_precipitation_p50'] = tp0_round

    # 10. Calcul du temps sensible (WMO) et des risques orageux via wmo_func(step_data)
    if wmo_func is not None and 'wmo_int' in names:
        if not is_medium and 'cape' not in var_buffers:
            raise RuntimeError(
                "❌ Erreur critique : La variable physique brute 'cape' (ou 'mucape') est absente des données GRIB."
            )

        step_data = {
            name: step_arr[name] for name in names
            if name not in ['wmo_int', 'probability_of_thunderstorm', 'probability_of_instability']
        }
        for k, v in var_buffers.items():
            step_data[k] = v

        wmo_grid, prob_grid = wmo_func(step_data)
        step_arr['wmo_int'] = wmo_grid
        if 'probability_of_thunderstorm' in names:
            step_arr['probability_of_thunderstorm'] = prob_grid
        elif 'probability_of_instability' in names:
            step_arr['probability_of_instability'] = prob_grid

        del step_data

    return step_arr


def scan_offsets_in_range(
    grib_path: Union[str, Path],
    start_pos: int = 0,
    end_pos: Optional[int] = None
) -> List[Tuple[int, int]]:
    """
    Scanne rapidement (<1ms) les offsets et longueurs de tous les messages GRIB dans l'intervalle [start_pos, end_pos].
    Retourne une liste de tuples (offset, length).
    """
    offsets: List[Tuple[int, int]] = []
    file_size = os.path.getsize(grib_path)
    if end_pos is None or end_pos > file_size:
        end_pos = file_size
    if start_pos >= end_pos or (end_pos - start_pos) < 16:
        return offsets

    with open(grib_path, 'rb') as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            pos = start_pos
            while pos + 16 <= end_pos:
                if mm[pos:pos+4] != b'GRIB':
                    next_pos = mm.find(b'GRIB', pos, end_pos)
                    if next_pos == -1 or next_pos + 16 > end_pos:
                        break
                    pos = next_pos
                edition = mm[pos + 7]
                if edition == 2:
                    length = struct.unpack('>Q', mm[pos + 8:pos + 16])[0]
                elif edition == 1:
                    length = struct.unpack('>I', b'\x00' + mm[pos + 4:pos + 7])[0]
                else:
                    pos += 4
                    continue

                if length <= 0 or pos + length > end_pos:
                    pos += 4
                    continue

                if mm[pos + length - 4 : pos + length] == b'7777':
                    offsets.append((pos, length))
                    pos += length
                else:
                    pos += 4
        finally:
            mm.close()

    return offsets


_SHARED_GRIB_POOL: Optional[ThreadPoolExecutor] = None
_SHARED_GRIB_LOCK = threading.Lock()


def get_shared_grib_pool(max_workers: int) -> ThreadPoolExecutor:
    """Fournit un pool persistant de threads pour le décodage GRIB afin d'éviter le surcoût de spawn/teardown."""
    global _SHARED_GRIB_POOL
    with _SHARED_GRIB_LOCK:
        if _SHARED_GRIB_POOL is not None and getattr(_SHARED_GRIB_POOL, '_max_workers', None) != max_workers:
            _SHARED_GRIB_POOL.shutdown(wait=False)
            _SHARED_GRIB_POOL = None
        if _SHARED_GRIB_POOL is None:
            _SHARED_GRIB_POOL = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="GribDecoderPool")
        return _SHARED_GRIB_POOL


def decode_grib_messages_parallel(
    grib_path: Union[str, Path],
    message_offsets: List[Tuple[int, int]],
    n_lat: int = 721,
    n_lon: int = 1440,
    filter_vars: Optional[Set[str]] = None,
    max_workers: Optional[int] = None
) -> Dict[str, np.ndarray]:
    """
    Décode une liste de messages GRIB en parallèle à l'aide d'un ThreadPoolExecutor persistant et de mémoire mappée (mmap).
    Remplissage direct des tranches [50, n_lat, n_lon] sans copies intermédiaires superflues (in-place & zero-copy).
    """
    import eccodes
    if max_workers is None:
        max_workers = min(os.cpu_count() or 4, 16)

    var_buffers: Dict[str, np.ndarray] = {}
    lock = threading.Lock()

    with open(str(grib_path), 'rb') as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            def _worker(item: Tuple[int, int]):
                pos, length = item
                try:
                    mv = memoryview(mm)[pos : pos + length]
                    try:
                        gid = eccodes.codes_new_from_message(mv)
                    except (TypeError, ValueError):
                        gid = eccodes.codes_new_from_message(bytes(mv))
                except Exception:
                    return
                if gid is None:
                    return

                try:
                    sname = eccodes.codes_get(gid, 'shortName')
                    if sname == 'mucape':
                        sname = 'cape'
                    elif sname in ['10fg3', '10fg6']:
                        sname = '10fg'

                    is_needed_pl = False
                    key = sname
                    if sname in ('t', 'w'):
                        type_of_level = eccodes.codes_get(gid, 'typeOfLevel') if eccodes.codes_is_defined(gid, 'typeOfLevel') else ''
                        level = eccodes.codes_get(gid, 'level') if eccodes.codes_is_defined(gid, 'level') else None
                        if (
                            type_of_level in ('isobaricInhPa', 'pl') and
                            ((sname == 't' and level in (925, 850, 700, 500)) or (sname == 'w' and level in (700, 500)))
                        ):
                            is_needed_pl = True
                            key = f"{sname}_{level}"

                    if filter_vars is not None and key not in filter_vars and sname not in filter_vars:
                        return

                    num = 1
                    try:
                        num = eccodes.codes_get(gid, 'number')
                    except Exception:
                        pass
                    data_type = 'pf'
                    if num == 0:
                        try:
                            data_type = eccodes.codes_get(gid, 'dataType')
                        except Exception:
                            pass
                    m_idx = 0 if (data_type in ('cf', 'fc') or num == 0) else max(0, min(49, num - 1))
                    buf_members = 1 if len(message_offsets) <= 30 else 50

                    if is_needed_pl:
                        # Les niveaux pression ne sont téléchargés que sur le membre déterministe (m_idx=0)
                        if key not in var_buffers:
                            with lock:
                                if key not in var_buffers:
                                    var_buffers[key] = np.empty((1, n_lat, n_lon), dtype=np.float16)

                        vals = eccodes.codes_get_float_array(gid, 'values')
                        if sname == 't':
                            vals -= 273.15  # K -> °C (in-place)
                        if m_idx == 0:
                            var_buffers[key][0] = vals.reshape(n_lat, n_lon).astype(np.float16)

                    # Variables de surface (sfc) : tp et msl en f32, autres variables physiques en f16 pour alléger la RAM
                    elif sname in ['2t', '2d', '10u', '10v', '10fg', 'msl', 'tp', 'sf', 'tcc', 'cape']:
                        var_dtype = np.float32 if sname in ['tp', 'msl'] else np.float16
                        eff_members = 1 if sname == 'cape' else buf_members
                        if sname not in var_buffers:
                            with lock:
                                if sname not in var_buffers:
                                    var_buffers[sname] = np.empty((eff_members, n_lat, n_lon), dtype=var_dtype)

                        vals = eccodes.codes_get_float_array(gid, 'values')
                        if sname in ['2t', '2d']:
                            vals -= 273.15
                        elif sname == 'msl':
                            vals /= 100.0
                        elif sname in ['tp', 'sf']:
                            vals *= 1000.0
                        elif sname == 'tcc':
                            vals *= 100.0

                        target_m = 0 if eff_members == 1 else m_idx
                        if m_idx < eff_members:
                            var_buffers[sname][target_m] = vals.reshape(n_lat, n_lon).astype(var_dtype)
                finally:
                    eccodes.codes_release(gid)

            if len(message_offsets) > 1 and max_workers > 1:
                pool = get_shared_grib_pool(max_workers)
                list(pool.map(_worker, message_offsets))
            else:
                for item in message_offsets:
                    _worker(item)
        finally:
            mm.close()

    return var_buffers


def decode_single_step_file(
    step_file: Union[str, Path],
    target_step: int,
    prev_step_val: Optional[int] = None,
    prev_raw_cum: Optional[Dict[str, np.ndarray]] = None,
    max_workers: Optional[int] = None
) -> Tuple[Dict[str, np.ndarray], Dict[str, np.ndarray]]:
    """
    Lit et décode un fragment GRIB d'échéance unique en RAM (tmpfs) en multithreading parallèle.
    Effectue la désaccumulation exacte des précipitations (Delta TP / Delta SF) en mm/h.
    Retourne (var_buffers, raw_cum) où raw_cum contient les cumuls bruts non désaccumulés pour le pas suivant.
    """
    import eccodes
    n_lat, n_lon = 721, 1440
    var_buffers: Dict[str, np.ndarray] = {}

    # Tentative de scanning rapide et décodage parallèle multithreadé (mmap + ThreadPoolExecutor)
    parallel_success = False
    try:
        offsets = scan_offsets_in_range(step_file)
        if offsets:
            var_buffers = decode_grib_messages_parallel(
                grib_path=step_file,
                message_offsets=offsets,
                n_lat=n_lat,
                n_lon=n_lon,
                max_workers=max_workers
            )
            parallel_success = True
    except Exception:
        parallel_success = False

    # Fallback séquentiel strict si le scan ou le parallélisme échoue
    if not parallel_success:
        var_buffers = {}
        with open(str(step_file), 'rb') as f:
            while True:
                try:
                    gid = eccodes.codes_grib_new_from_file(f)
                except Exception:
                    break
                if gid is None:
                    break

                try:
                    sname = eccodes.codes_get(gid, 'shortName')
                    if sname == 'mucape':
                        sname = 'cape'
                    elif sname in ['10fg3', '10fg6']:
                        sname = '10fg'

                    type_of_level = eccodes.codes_get(gid, 'typeOfLevel') if eccodes.codes_is_defined(gid, 'typeOfLevel') else ''
                    level = eccodes.codes_get(gid, 'level') if eccodes.codes_is_defined(gid, 'level') else None

                    is_needed_pl = (
                        type_of_level in ('isobaricInhPa', 'pl') and
                        ((sname == 't' and level in (925, 850, 700, 500)) or (sname == 'w' and level in (700, 500)))
                    )
                    data_type = eccodes.codes_get(gid, 'dataType') if eccodes.codes_is_defined(gid, 'dataType') else 'pf'
                    num = eccodes.codes_get(gid, 'number') if eccodes.codes_is_defined(gid, 'number') else 1
                    m_idx = 0 if (data_type in ('cf', 'fc') or num == 0) else max(0, min(49, num - 1))
                    fsize = os.path.getsize(str(step_file)) if os.path.exists(str(step_file)) else 100_000_000
                    buf_members = 1 if fsize < 20_000_000 else 50

                    if is_needed_pl:
                        key = f"{sname}_{level}"
                        if key not in var_buffers:
                            var_buffers[key] = np.empty((1, n_lat, n_lon), dtype=np.float16)
                        vals = eccodes.codes_get_values(gid)
                        if sname == 't':
                            vals = vals - 273.15  # K -> °C
                        if m_idx == 0:
                            var_buffers[key][0] = vals.reshape(n_lat, n_lon).astype(np.float16)
                    elif sname in ['2t', '2d', '10u', '10v', '10fg', 'msl', 'tp', 'sf', 'tcc', 'cape']:
                        var_dtype = np.float32 if sname in ['tp', 'msl'] else np.float16
                        eff_members = 1 if sname == 'cape' else buf_members
                        if sname not in var_buffers:
                            var_buffers[sname] = np.empty((eff_members, n_lat, n_lon), dtype=var_dtype)
                        vals = eccodes.codes_get_values(gid)
                        if sname in ['2t', '2d']:
                            vals = vals - 273.15
                        elif sname == 'msl':
                            vals = vals / 100.0
                        elif sname in ['tp', 'sf']:
                            vals = vals * 1000.0
                        elif sname == 'tcc':
                            vals = vals * 100.0
                        if m_idx < eff_members:
                            var_buffers[sname][0 if eff_members == 1 else m_idx] = vals.reshape(n_lat, n_lon).astype(var_dtype)
                finally:
                    eccodes.codes_release(gid)

    # Règle #3 ai_rules.md : Contrôle des variables vitales
    required_core_vars = ['2t', '2d', 'msl', '10u', '10v', 'tp', 'tcc']
    missing_core = [v for v in required_core_vars if v not in var_buffers]
    if missing_core:
        raise RuntimeError(
            f"❌ Erreur critique : Variables physiques vitales manquantes dans le message GRIB IFS (Échéance H+{target_step:03d}) : {missing_core}\n"
            f"👉 Relancez 'python src/download_scripts/download_ifs.py' pour télécharger toutes les variables requises."
        )

    # Sauvegarde des cumuls bruts (avant désaccumulation) pour le pas suivant (tp en f32, sf en f16)
    raw_cum = {k: var_buffers[k].copy() for k in ['tp', 'sf'] if k in var_buffers}

    # Désaccumulation in-place exacte en mm/h (0 allocation temporaire superflue)
    delta_hours = max(1.0, float(target_step - prev_step_val)) if (prev_step_val is not None and target_step > prev_step_val) else 1.0
    for cum_var in ['tp', 'sf']:
        if cum_var in var_buffers:
            if prev_raw_cum is not None and cum_var in prev_raw_cum:
                np.subtract(var_buffers[cum_var], prev_raw_cum[cum_var], out=var_buffers[cum_var])
                np.maximum(var_buffers[cum_var], 0.0, out=var_buffers[cum_var])
                var_buffers[cum_var] /= delta_hours
            elif target_step == 0:
                var_buffers[cum_var][:] = 0.0

    return var_buffers, raw_cum


class IFSStreamCoordinator:
    """
    Coordonnateur Producteur/Consommateur avec backpressure intégrée pour le téléchargement
    et le parsing IFS / AIFS au fil de l'eau (maintient au plus quelques GRIBs en RAM /dev/shm).
    """
    def __init__(self, tmp_dir: Union[str, Path]):
        self.tmp_dir = Path(tmp_dir)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.ready_steps: Dict[int, Path] = {}
        self.cond = threading.Condition()
        self.download_finished = False
        self.error: Optional[Exception] = None

    def buffered_count(self) -> int:
        with self.cond:
            return len(self.ready_steps)

    def wait_for_buffer_space(self, max_buffered: int, timeout: float = 0.5) -> bool:
        with self.cond:
            if len(self.ready_steps) >= max_buffered and not self.download_finished and self.error is None:
                self.cond.wait(timeout=timeout)
            return len(self.ready_steps) < max_buffered

    def on_step_downloaded(self, step: int, step_path: Union[str, Path]):
        with self.cond:
            self.ready_steps[step] = Path(step_path)
            self.cond.notify_all()

    def on_download_finished(self, error: Optional[Exception] = None):
        with self.cond:
            self.download_finished = True
            self.error = error
            self.cond.notify_all()

    def get_step(self, step: int, timeout: float = 900.0) -> Path:
        with self.cond:
            start_t = time.time()
            while step not in self.ready_steps:
                if self.error:
                    raise RuntimeError(f"Échec dans le flux de téléchargement : {self.error}")
                if self.download_finished and step not in self.ready_steps:
                    raise RuntimeError(f"Échéance H+{step:03d} manquante à la fin du téléchargement !")
                rem = timeout - (time.time() - start_t)
                if rem <= 0:
                    raise TimeoutError(f"Délai d'attente dépassé (timeout={timeout}s) pour l'échéance H+{step:03d}")
                self.cond.wait(timeout=min(2.0, rem))
            return self.ready_steps[step]

    def release_step(self, step: int):
        with self.cond:
            path = self.ready_steps.pop(step, None)
            if path and path.exists():
                try:
                    path.unlink()
                except Exception:
                    pass
            self.cond.notify_all()

    def cleanup(self):
        with self.cond:
            for p in list(self.ready_steps.values()):
                if p.exists():
                    try:
                        p.unlink()
                    except Exception:
                        pass
            self.ready_steps.clear()
            if self.tmp_dir.exists():
                try:
                    import shutil
                    shutil.rmtree(self.tmp_dir, ignore_errors=True)
                except Exception:
                    pass
            self.cond.notify_all()


def parse_ifs_stream(
    coordinator: IFSStreamCoordinator,
    ifs_short_dir: Union[str, Path] = Path("data/ifs_short"),
    ifs_med_dir: Optional[Union[str, Path]] = None,
    start_event: Optional[threading.Event] = None,
    resume_medium_event: Optional[threading.Event] = None,
    stop_event: Optional[threading.Event] = None,
    on_short_term_done: Optional[Callable[[Path, Dict[str, Any]], None]] = None,
    on_medium_term_done: Optional[Callable[[Path, Dict[str, Any]], None]] = None,
    logger: Optional[logging.Logger] = None
) -> Tuple[Optional[Path], Optional[Path]]:
    """
    Moteur de parsing IFS 100% Streaming au fil de l'eau.
    Traite simultanément IFS Court Terme et IFS Moyen Terme directement depuis les fragments GRIB
    téléchargés en RAM (/dev/shm), avec :
      • Accumulation Moyen Terme 100% en RAM (2.49 Go) + 1 écriture séquentielle finale (0 amplification SSD).
      • Pause coordonnée dès la fin du Court Terme (H+054/H+060) pour laisser la génération binaire Court Terme
        s'exécuter à 100% CPU/RAM dédiés et purger sa matrice avant de reprendre H+057..H+204.
    """
    from src.IFS.parse_ifs_short_term import FINAL_WEATHER_POINT_DTYPE as SHORT_DTYPE, set_ifs_wmo_short_term
    from src.IFS.parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MED_DTYPE, set_ifs_wmo
    from src.utils.ram_storage import get_ram_base_dir

    ifs_short_dir = Path(ifs_short_dir)
    if ifs_med_dir is None:
        ifs_med_dir = get_ram_base_dir() / "ifs_medium"
    else:
        ifs_med_dir = Path(ifs_med_dir)

    # 1. Traitement streaming réactif : les échéances H+000..H+033 sont de légers fichiers déterministes
    # (0.5s/pas, très peu de CPU/RAM). On autorise leur décodage immédiat et on ne bloque sur AROME_PARSED
    # qu'à partir de H+036 (où les fichiers d'ensemble 50 membres nécessitent 100% du CPU).

    # 2. Détection du run et de la date de base à partir du premier step disponible (H+00)
    step0_path = coordinator.get_step(0)
    base_time_str, run_hour = get_grib_base_time(step0_path)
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
    runtime_str = dt_base.strftime("%Y-%m-%dT%H:00:00Z")

    print(f"⏱️ [IFS Stream] Run détecté : {base_time_str} UTC ({run_hour:02d}z) | Dossier : {runtime_str}", flush=True)

    # 3. Échéances Court Terme & Moyen Terme
    eff_max_short_hours = max(0, 60 - run_hour)
    expected_short_steps = list(range(0, eff_max_short_hours + 1, 3))

    min_med_step = max(0, 36 - run_hour)
    max_med_step = max(min_med_step, 204 - run_hour)
    expected_medium_steps = [s for s in range(min_med_step, min(144, max_med_step) + 1, 3)]
    if max_med_step > 144:
        start_6h = max(150, ((min_med_step + 5) // 6) * 6 if min_med_step > 144 else 150)
        expected_medium_steps += [s for s in range(start_6h, max_med_step + 1, 6)]
    target_medium_steps = [s for s in range(min_med_step, max_med_step + 1, 3)]

    all_steps = sorted(list(set(expected_short_steps + expected_medium_steps)))
    total_steps = len(all_steps)

    # 4. Allocation du Court Terme en memmap et du Moyen Terme en tampon RAM pur (0 écriture SSD pendant les 57 pas)
    run_dir_short = ifs_short_dir / runtime_str
    run_dir_short.mkdir(parents=True, exist_ok=True)
    run_npy_short = run_dir_short / "ifs_short_term_final.npy"
    run_meta_short = run_dir_short / "ifs_short_metadata.json"
    short_step_to_slot = {s: idx for idx, s in enumerate(expected_short_steps)}
    short_memmap = np.lib.format.open_memmap(
        str(run_npy_short),
        mode='w+',
        dtype=SHORT_DTYPE,
        shape=(len(expected_short_steps), 721, 1440)
    )

    run_dir_med = ifs_med_dir / runtime_str
    run_dir_med.mkdir(parents=True, exist_ok=True)
    run_meta_med = run_dir_med / "ifs_medium_metadata.json"
    med_step_to_slot = {s: idx for idx, s in enumerate(target_medium_steps)}

    from src.IFS.extended_stream_writer import ExtendedStreamWriter
    output_bin_med = get_ram_base_dir() / "global_extended_forecast.bin"
    has_aifs = os.environ.get("THEMETEO_NO_AIFS", "0").lower() not in ("1", "true", "yes")

    stream_writer = ExtendedStreamWriter(
        output_bin_path=output_bin_med,
        reference_00z_ts=reference_00z_ts,
        run_hour=run_hour,
        target_medium_steps=target_medium_steps,
        has_aifs=has_aifs
    )

    # 5. Boucle de consommation streaming
    prev_step_val = None
    prev_raw_cum = None
    prev_pivot_arr = None
    short_done_signaled = False
    completed_count = 0

    print(f"⚙️ [IFS Stream] Traitement séquentiel de {total_steps} échéances [H+{all_steps[0]:03d}h..H+{all_steps[-1]:03d}h] (Tampon RAM Moyen Terme -> {output_bin_med.name})...", flush=True)

    for step in all_steps:
        # Barrière CPU : avant de traiter les pas d'ensemble lourds (>= H+036, 50 membres),
        # on attend impérativement qu'AROME ait libéré le CPU
        if step >= 36 and start_event is not None and not start_event.is_set():
            print(f"⏳ [IFS Stream Parser] En attente de la libération CPU par AROME avant H+{step:03d} (mode ensemble 50 membres)...", flush=True)
            while not start_event.is_set():
                if stop_event is not None and stop_event.is_set():
                    if short_memmap is not None:
                        del short_memmap
                    coordinator.cleanup()
                    stream_writer.flush_and_close(discard_only=True)
                    return None, None
                start_event.wait(timeout=0.5)
            print(f"🚀 [IFS Stream Parser] AROME libéré ! Décodage des fichiers d'ensemble IFS au fil de l'eau dès H+{step:03d}...", flush=True)

        if stop_event is not None and stop_event.is_set():
            if short_memmap is not None:
                del short_memmap
            coordinator.cleanup()
            stream_writer.flush_and_close(discard_only=True)
            return None, None

        step_file = coordinator.get_step(step)
        t0_step = time.time()
        var_buffers = None

        try:
            var_buffers, raw_cum = decode_single_step_file(
                step_file=step_file,
                target_step=step,
                prev_step_val=prev_step_val,
                prev_raw_cum=prev_raw_cum
            )
            prev_raw_cum = raw_cum
            prev_step_val = step

            # Traitement Court Terme (0..60h) et Moyen Terme (36..204h)
            if step in short_step_to_slot and step in med_step_to_slot:
                slot_short = short_step_to_slot[step]
                slot_med = med_step_to_slot[step]
                # 1. Court Terme d'abord (membre déterministe 0)
                if short_memmap is not None:
                    short_memmap[slot_short, :, :] = build_step_array(var_buffers, SHORT_DTYPE, set_ifs_wmo_short_term, in_place=False)
                # 2. Moyen Terme ensuite (kernel Numba fusionné < 0.4s)
                curr_med_arr = build_step_array(var_buffers, MED_DTYPE, set_ifs_wmo, in_place=True)

                if step <= 144:
                    stream_writer.write_medium_step(slot_med, step + run_hour, curr_med_arr)
                    if step == 144:
                        prev_pivot_arr = curr_med_arr.copy()
                    del curr_med_arr
                else:
                    s_missing = step - 3
                    if s_missing in med_step_to_slot and prev_pivot_arr is not None:
                        slot_missing = med_step_to_slot[s_missing]
                        interp_arr = interpolate_ifs_medium_step(prev_pivot_arr, curr_med_arr)
                        stream_writer.write_medium_step(slot_missing, s_missing + run_hour, interp_arr)
                        del interp_arr
                    stream_writer.write_medium_step(slot_med, step + run_hour, curr_med_arr)
                    prev_pivot_arr = curr_med_arr.copy()
                    del curr_med_arr

            elif step in short_step_to_slot:
                slot = short_step_to_slot[step]
                if short_memmap is not None:
                    short_memmap[slot, :, :] = build_step_array(var_buffers, SHORT_DTYPE, set_ifs_wmo_short_term, in_place=False)
            elif step in med_step_to_slot:
                slot_med = med_step_to_slot[step]
                curr_med_arr = build_step_array(var_buffers, MED_DTYPE, set_ifs_wmo, in_place=True)

                if step <= 144:
                    stream_writer.write_medium_step(slot_med, step + run_hour, curr_med_arr)
                    if step == 144:
                        prev_pivot_arr = curr_med_arr.copy()
                    del curr_med_arr
                else:
                    s_missing = step - 3
                    if s_missing in med_step_to_slot and prev_pivot_arr is not None:
                        slot_missing = med_step_to_slot[s_missing]
                        interp_arr = interpolate_ifs_medium_step(prev_pivot_arr, curr_med_arr)
                        stream_writer.write_medium_step(slot_missing, s_missing + run_hour, interp_arr)
                        del interp_arr
                    stream_writer.write_medium_step(slot_med, step + run_hour, curr_med_arr)
                    prev_pivot_arr = curr_med_arr.copy()
                    del curr_med_arr
        finally:
            coordinator.release_step(step)
            del var_buffers

        completed_count += 1
        pct = int(completed_count / total_steps * 100)
        dt_s = time.time() - t0_step
        print(f"  [Progression Streaming IFS] [{completed_count:02d}/{total_steps:02d}] ({pct:3d}%) H+{step:03d} décodé ({dt_s:.1f}s) & agrégé en RAM.", flush=True)

        # Validation anticipée d'IFS Court Terme dès que H+60 (ex: H+054 pour 06z) est terminé
        if not short_done_signaled and step == expected_short_steps[-1]:
            if short_memmap is not None:
                short_memmap.flush()
                del short_memmap
                short_memmap = None

            valid_times_short = [(dt_base + timedelta(hours=s)).strftime("%Y-%m-%d %H:%M:%S") for s in expected_short_steps]
            metadata_dict_short = {
                "model": "ifs_short",
                "runtime": runtime_str,
                "base_time": base_time_str,
                "n_steps": len(expected_short_steps),
                "steps": expected_short_steps,
                "valid_times": valid_times_short,
                "spatial_shape": [721, 1440]
            }
            with open(run_meta_short, "w", encoding="utf-8") as f_meta:
                json.dump(metadata_dict_short, f_meta, indent=2, ensure_ascii=False)

            root_npy_short = Path("data/ifs_short_term_final.npy")
            try:
                if root_npy_short.is_symlink() or root_npy_short.exists():
                    root_npy_short.unlink()
            except Exception:
                pass

            print(f"\n🎉 [IFS Court Terme] 100% Terminé dès H+{step:03d} ! -> Signal IFS_SHORT_PARSED émis !", flush=True)
            short_done_signaled = True
            if on_short_term_done is not None:
                on_short_term_done(run_npy_short, metadata_dict_short)

            # Synchronisation anti-saturation : laisse Thread 2 assembler ifs_short_term.bin (~8s) et purger ram_ifs_short_dir
            if resume_medium_event is not None and not resume_medium_event.is_set() and step != all_steps[-1]:
                print("⏸️ [IFS Stream] Pause coordonnée du Moyen Terme pendant l'assemblage binaire Court Terme (zéro saturation RAM/SSD)...", flush=True)
                while not resume_medium_event.is_set():
                    if stop_event is not None and stop_event.is_set():
                        coordinator.cleanup()
                        stream_writer.flush_and_close(discard_only=True)
                        return None, None
                    resume_medium_event.wait(timeout=0.5)
                print("▶️ [IFS Stream] Binaire Court Terme finalisé & RAM purgée ! Reprise à pleine vitesse du Moyen Terme...", flush=True)

    # 6. Écriture séquentielle unique de 'global_extended_forecast.bin' et libération immédiate des 2.52 Go de RAM
    if prev_pivot_arr is not None:
        del prev_pivot_arr
    if prev_raw_cum is not None:
        del prev_raw_cum
    stream_writer.flush_and_close()

    valid_times_med = [(dt_base + timedelta(hours=s)).strftime("%Y-%m-%d %H:%M:%S") for s in target_medium_steps]
    hour_offsets_from_00z = [s + run_hour for s in target_medium_steps]
    metadata_dict_med = {
        "model": "ifs_medium",
        "runtime": runtime_str,
        "base_time": base_time_str,
        "run_hour": run_hour,
        "reference_00z_timestamp": reference_00z_ts,
        "n_steps": len(target_medium_steps),
        "steps": target_medium_steps,
        "hour_offsets_from_00z": hour_offsets_from_00z,
        "valid_times": valid_times_med,
        "spatial_shape": [721, 1440],
        "point_byte_size": stream_writer.point_byte_size,
        "has_aifs": stream_writer.has_aifs,
        "has_medium_daily_precip": True,
        "medium_daily_precip_days": list(range(2, 9)),
        "global_extended_bin": str(output_bin_med)
    }
    with open(run_meta_med, "w", encoding="utf-8") as f_meta:
        json.dump(metadata_dict_med, f_meta, indent=2, ensure_ascii=False)

    print(f"\n🎉 [IFS Moyen Terme] 100% Terminé & Directement Injecté dans {output_bin_med.name} ! (0 fichier .npy intermédiaire) -> Signal IFS_MED_PARSED émis !", flush=True)
    coordinator.cleanup()
    if on_medium_term_done is not None:
        on_medium_term_done(output_bin_med, metadata_dict_med)

    return run_npy_short, output_bin_med


def decode_step_worker(args: Tuple) -> Tuple[int, int, np.ndarray]:
    """
    Worker indépendant ultra-léger en RAM qui lit et traite une échéance complète depuis ses offsets binaires.
    Effectue automatiquement la désaccumulation exacte des précipitations (Delta TP / Delta SF)
    et leur conversion en intensité horaire (mm/h) par division par la durée du pas de temps.
    Utilise le multithreading interne pour décoder en parallèle les messages GRIB de l'échéance.
    """
    import eccodes
    if len(args) == 8:
        step_idx, target_step, start_off, end_off, prev_offsets, grib_path, output_dtype, wmo_func = args
    elif len(args) == 7:
        step_idx, target_step, start_off, end_off, grib_path, output_dtype, wmo_func = args
        prev_offsets = None
    else:
        step_idx, target_step, start_off, end_off, grib_path, output_dtype = args
        prev_offsets = None
        wmo_func = None

    n_lat, n_lon = 721, 1440
    var_buffers = {}
    prev_buffers = {}

    prev_step_val = None
    if prev_offsets is not None and target_step > 0:
        if len(prev_offsets) == 3:
            prev_step_val, prev_start, prev_end = prev_offsets
        else:
            prev_start, prev_end = prev_offsets
            prev_step_val = target_step - 3

    # Tentative de décodage parallèle multithreadé
    parallel_ok = False
    try:
        worker_threads = min(4, os.cpu_count() or 4)
        offsets = scan_offsets_in_range(grib_path, start_off, end_off)
        if offsets:
            var_buffers = decode_grib_messages_parallel(
                grib_path=grib_path,
                message_offsets=offsets,
                n_lat=n_lat,
                n_lon=n_lon,
                max_workers=worker_threads
            )
            if prev_offsets is not None and target_step > 0:
                prev_offsets_list = scan_offsets_in_range(grib_path, prev_start, prev_end)
                if prev_offsets_list:
                    prev_buffers = decode_grib_messages_parallel(
                        grib_path=grib_path,
                        message_offsets=prev_offsets_list,
                        n_lat=n_lat,
                        n_lon=n_lon,
                        filter_vars={'tp', 'sf', 'cp', 'lsp'},
                        max_workers=worker_threads
                    )
            parallel_ok = True
    except Exception:
        parallel_ok = False

    # Fallback séquentiel strict en cas d'erreur
    if not parallel_ok:
        var_buffers = {}
        prev_buffers = {}
        with open(grib_path, 'rb') as f:
            if prev_offsets is not None and target_step > 0:
                f.seek(prev_start)
                while f.tell() < prev_end:
                    try:
                        gid = eccodes.codes_grib_new_from_file(f)
                    except Exception:
                        break
                    if gid is None:
                        break
                    try:
                        sname = eccodes.codes_get(gid, 'shortName')
                        if sname in ['tp', 'sf', 'cp', 'lsp']:
                            if sname not in prev_buffers:
                                prev_buffers[sname] = np.zeros((50, n_lat, n_lon), dtype=np.float32)
                            data_type = eccodes.codes_get(gid, 'dataType') if eccodes.codes_is_defined(gid, 'dataType') else 'pf'
                            num = eccodes.codes_get(gid, 'number') if eccodes.codes_is_defined(gid, 'number') else 1
                            m_idx = 0 if (data_type == 'cf' or num == 0) else max(0, min(49, num - 1))
                            vals = eccodes.codes_get_values(gid) * 1000.0
                            prev_buffers[sname][m_idx] = vals.reshape(n_lat, n_lon)
                    finally:
                        eccodes.codes_release(gid)

            f.seek(start_off)
            while f.tell() < end_off:
                try:
                    gid = eccodes.codes_grib_new_from_file(f)
                except Exception:
                    break
                if gid is None:
                    break

                try:
                    step = eccodes.codes_get(gid, 'step')
                    if step != target_step:
                        break

                    sname = eccodes.codes_get(gid, 'shortName')
                    if sname == 'mucape':
                        sname = 'cape'
                    elif sname in ['10fg3', '10fg6']:
                        sname = '10fg'

                    type_of_level = eccodes.codes_get(gid, 'typeOfLevel') if eccodes.codes_is_defined(gid, 'typeOfLevel') else ''
                    level = eccodes.codes_get(gid, 'level') if eccodes.codes_is_defined(gid, 'level') else None

                    is_needed_pl = (
                        type_of_level in ('isobaricInhPa', 'pl') and
                        ((sname == 't' and level in (925, 850, 700)) or (sname == 'w' and level in (700, 500)))
                    )
                    data_type = eccodes.codes_get(gid, 'dataType') if eccodes.codes_is_defined(gid, 'dataType') else 'pf'
                    num = eccodes.codes_get(gid, 'number') if eccodes.codes_is_defined(gid, 'number') else 1
                    m_idx = 0 if (data_type == 'cf' or num == 0) else max(0, min(49, num - 1))

                    if is_needed_pl:
                        key = f"{sname}_{level}"
                        if key not in var_buffers:
                            var_buffers[key] = np.empty((50, n_lat, n_lon), dtype=np.float16)
                        vals = eccodes.codes_get_values(gid)
                        if sname == 't':
                            vals = vals - 273.15
                        var_buffers[key][m_idx] = vals.reshape(n_lat, n_lon).astype(np.float16)
                    elif sname in ['2t', '2d', '10u', '10v', '10fg', 'msl', 'tp', 'sf', 'tcc', 'cp', 'lsp', 'cape']:
                        if sname not in var_buffers:
                            var_buffers[sname] = np.empty((50, n_lat, n_lon), dtype=np.float32)
                        vals = eccodes.codes_get_values(gid)
                        if sname in ['2t', '2d']:
                            vals = vals - 273.15
                        elif sname == 'msl':
                            vals = vals / 100.0
                        elif sname in ['tp', 'sf', 'cp', 'lsp']:
                            vals = vals * 1000.0
                        elif sname == 'tcc':
                            vals = vals * 100.0
                        var_buffers[sname][m_idx] = vals.reshape(n_lat, n_lon).astype(np.float32)
                finally:
                    eccodes.codes_release(gid)

    # 3. DÉSACCUMULATION EXACTE ET NORMALISATION EN mm/h (Delta TP / delta_hours)
    delta_hours = max(1.0, float(target_step - prev_step_val)) if (prev_step_val is not None and target_step > prev_step_val) else 1.0

    for cum_var in ['tp', 'sf', 'cp', 'lsp']:
        if cum_var in var_buffers:
            if cum_var in prev_buffers:
                var_buffers[cum_var] = np.maximum(0.0, (var_buffers[cum_var] - prev_buffers[cum_var]) / delta_hours)
            elif target_step == 0:
                var_buffers[cum_var][:] = 0.0

    del prev_buffers

    step_arr = build_step_array(var_buffers, output_dtype, wmo_func)
    del var_buffers
    return step_idx, target_step, step_arr



def interpolate_ifs_medium_step(step_prev: np.ndarray, step_next: np.ndarray) -> np.ndarray:
    """
    Interpole un pas de temps 3h intermédiaire entre deux pas distants de 6h (step_prev et step_next).
    Gère la continuité physique :
      • Moyenne linéaire des variables scalaires (températures, pression, vent, rafales, probabilités)
      • Moyenne angulaire circulaire du vent (plus court arc sur 360°)
      • Re-détermination physique rigoureuse du code WMO (temps sensible)
    """
    out = np.empty_like(step_prev)
    names = step_prev.dtype.names

    # 1. Coordonnées géographiques & métadonnées
    for meta_col in ['latitude', 'longitude', 'valid_point']:
        if meta_col in names:
            out[meta_col] = step_prev[meta_col]

    # 2. Scalaires continus
    linear_fields = [
        'probability_of_precip', 'probability_of_instability',
        'temperature_p10', 'temperature', 'temperature_p90',
        'temperature_p50',
        'apparent_temperature_p10', 'apparent_temperature', 'apparent_temperature_p90',
        'apparent_temperature_p50',
        'pressure_p10', 'pressure', 'pressure_p90',
        'pressure_p50',
        'wind_speed_p10', 'wind_speed', 'wind_speed_p90',
        'wind_speed_p50',
        'wind_gust_speed_p10', 'wind_gust_speed', 'wind_gust_speed_p90',
        'wind_gust_speed_p50',
        'total_precipitation_p10', 'total_precipitation', 'total_precipitation_p90',
        'total_precipitation_p50',
        'snow_precipitation', 'snow_precipitation_p50'
    ]
    for f in linear_fields:
        if f in names:
            interp = 0.5 * (step_prev[f] + step_next[f])
            if 'precipitation' in f:
                interp = np.where(interp > 2.0, round_half_up(interp), interp)
            out[f] = interp

    # 3. Champs bornés [0, 100]%
    bounded_fields = [
        'relative_humidity_p10', 'relative_humidity', 'relative_humidity_p90',
        'relative_humidity_p50',
        'low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover',
        'total_cloud_cover_p10', 'total_cloud_cover', 'total_cloud_cover_p90',
        'total_cloud_cover_p50'
    ]
    for f in bounded_fields:
        if f in names:
            out[f] = np.clip(0.5 * (step_prev[f] + step_next[f]), 0.0, 100.0)

    # 4. Direction du vent (moyenne circulaire / plus court arc)
    for wdf in ['wind_direction', 'wind_direction_p50']:
        if wdf in names:
            diff = (step_next[wdf] - step_prev[wdf] + 180.0) % 360.0 - 180.0
            out[wdf] = (step_prev[wdf] + 0.5 * diff) % 360.0

    # 5. Détermination du code WMO moyen terme
    if 'wmo_int' in names:
        pop = out['probability_of_precip'] if 'probability_of_precip' in names else np.zeros_like(out['latitude'])
        cloud_cover = out['total_cloud_cover'] if 'total_cloud_cover' in names else np.zeros_like(out['latitude'])
        temp = out['temperature'] if 'temperature' in names else np.zeros_like(out['latitude'])
        snow_precip = out['snow_precipitation'] if 'snow_precipitation' in names else np.zeros_like(out['latitude'])
        total_precip = out['total_precipitation'] if 'total_precipitation' in names else np.zeros_like(out['latitude'])
        humidity = out['relative_humidity'] if 'relative_humidity' in names else np.zeros_like(out['latitude'])

        wmo = np.zeros_like(pop, dtype=np.int32)

        # 1. Précipitations (PoP >= 45% OU pluie mesurable total_precip >= 0.1 mm/h)
        precip = (pop >= 45.0) | (total_precip >= 0.1)
        snow = precip & (((temp <= 0.5) & (snow_precip >= 0.1)) | ((temp <= 1.0) & (snow_precip > 0.0)))
        snow_showers = snow & ((total_precip < 1.0) | (cloud_cover < 75.0))
        wmo[snow_showers & (total_precip < 1.0)] = 85             # Averse de neige faible
        wmo[snow_showers & (total_precip >= 1.0)] = 86            # Averse de neige modérée / forte
        wmo[snow & ~snow_showers & (total_precip < 3.0)] = 71     # Neige continue faible
        wmo[snow & ~snow_showers & (total_precip >= 3.0) & (total_precip < 8.0)] = 73  # Neige continue modérée
        wmo[snow & ~snow_showers & (total_precip >= 8.0)] = 75    # Neige continue forte

        mix = precip & ~snow & (temp > 0.5) & (temp <= 2.5) & (snow_precip > 0.05)
        wmo[mix & (total_precip < 3.0)] = 68                     # Pluie et neige mêlées faible
        wmo[mix & (total_precip >= 3.0)] = 69                    # Pluie et neige mêlées forte

        liquid = precip & ~snow & ~mix
        is_stormy = (total_precip >= 2.0)
        is_stratiform = (cloud_cover >= 75.0) & ~is_stormy

        drizzle = liquid & is_stratiform & (total_precip < 0.4)
        wmo[drizzle] = 51
        wmo[liquid & is_stratiform & ~drizzle & (total_precip < 2.5)] = 61        # Pluie faible continue
        wmo[liquid & is_stratiform & ~drizzle & (total_precip >= 2.5) & (total_precip < 8.0)] = 63  # Pluie modérée continue
        wmo[liquid & is_stratiform & ~drizzle & (total_precip >= 8.0)] = 65       # Pluie forte continue

        showers = liquid & ~is_stratiform
        wmo[showers & ~is_stormy] = 80                            # Averse de pluie faible (ondée / passage rapide 🌦️)
        wmo[showers & is_stormy] = 81                             # Averse modérée ou orageuse 🌧️⚡

        # 2. Temps non précipitant (~precip)
        dry = ~precip

        # Ciel voilé (Code 4) si présent précédemment ou ensuite et ciel sec
        prev_voile = (step_prev['wmo_int'] == 4) if 'wmo_int' in step_prev.dtype.names else False
        next_voile = (step_next['wmo_int'] == 4) if 'wmo_int' in step_next.dtype.names else False
        voile = dry & (prev_voile | next_voile) & (cloud_cover >= 40.0)
        wmo[voile] = 4
        dry_clouds = dry & ~voile

        wmo[dry_clouds & (cloud_cover < 15.0)] = 0                          # Ciel clair (0 octa)
        wmo[dry_clouds & (cloud_cover >= 15.0) & (cloud_cover < 35.0)] = 1     # Peu nuageux (1-2 octas)
        wmo[dry_clouds & (cloud_cover >= 35.0) & (cloud_cover < 75.0)] = 2     # Éclaircies (3-5 octas)
        wmo[dry_clouds & (cloud_cover >= 75.0)] = 3                         # Couvert (6-8 octas)

        out['wmo_int'] = wmo

    return out


def parse_ifs_parallel_stream(
    grib_path: Union[str, Path] = "data/ifs_medium_term.grib",
    output_npy: Union[str, Path] = "data/ifs_final.npy",
    output_dtype: Optional[np.dtype] = None,
    min_step: int = 0,
    max_step: Optional[int] = None,
    max_workers: int = 4,
    wmo_func: Optional[Any] = None,
    expected_steps: Optional[List[int]] = None,
    target_steps: Optional[List[int]] = None
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Décode les échéances filtrées en parallèle avec écriture séquentielle 100% contiguë sur disque via memmap.
    Vérifie rigoureusement l'intégrité et la complétude des échéances d'entrée.
    Si target_steps est spécifié, alloue directement la grille cible et interpole in-place les pas manquants (ex: pas de 3h).
    """
    grib_path = str(grib_path)
    output_npy = Path(output_npy)
    output_npy.parent.mkdir(parents=True, exist_ok=True)

    step_offsets, meta = scan_grib_step_offsets(grib_path, min_step=min_step, max_step=max_step)

    found_steps = meta['steps']
    if expected_steps is not None:
        missing = [s for s in expected_steps if s not in found_steps]
        if missing:
            raise ValueError(
                f"\n❌ ERREUR CRITIQUE : DONNÉES GRIB IFS INCOMPLÈTES DANS '{grib_path}' !\n"
                f"   • Échéances attendues manquantes : {missing}\n"
                f"   • Nombre d'échéances trouvées     : {len(found_steps)} / {len(expected_steps)}\n"
                f"   • Échéances présentes             : {found_steps}\n"
                f"   👉 Relancez le téléchargement avec : python src/download_scripts/download_ifs.py"
            )

    active_target_steps = list(target_steps) if target_steps is not None else found_steps
    step_to_slot = {s: idx for idx, s in enumerate(active_target_steps)}

    n_steps = len(active_target_steps)
    n_lat, n_lon = meta['spatial_shape']

    final_memmap = np.lib.format.open_memmap(
        str(output_npy),
        mode='w+',
        dtype=output_dtype,
        shape=(n_steps, n_lat, n_lon)
    )

    tasks = [
        (step_to_slot[s_info[0]], s_info[0], s_info[1], s_info[2], s_info[3], grib_path, output_dtype, wmo_func)
        for s_info in step_offsets
        if s_info[0] in step_to_slot
    ]

    total_steps = len(tasks)
    completed_steps = 0
    print(f"Parsing IFS ({total_steps} échéances validées depuis GRIB, {max_workers} workers)...", flush=True)

    with ProcessPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(decode_step_worker, task) for task in tasks]
        for f in as_completed(futures):
            s_idx, s_hour, step_res = f.result()
            final_memmap[s_idx, :, :] = step_res
            completed_steps += 1
            pct = int(completed_steps / total_steps * 100)
            print(f"  [Progression IFS] [{completed_steps:02d}/{total_steps:02d}] ({pct:3d}%) Échéance H+{s_hour:03d} traitée", flush=True)

    # Synthèse in-place des pas intermédiaires manquants (ex: pas 3h là où le GRIB est en 6h)
    missing_targets = [s for s in active_target_steps if s not in found_steps]
    if missing_targets:
        print(f"Interpolation continue in-place de {len(missing_targets)} pas manquants : {missing_targets}...", flush=True)
        for s_target in missing_targets:
            s_prev = s_target - 3
            s_next = s_target + 3
            if s_prev in step_to_slot and s_next in step_to_slot:
                prev_slot = step_to_slot[s_prev]
                next_slot = step_to_slot[s_next]
                target_slot = step_to_slot[s_target]
                final_memmap[target_slot, :, :] = interpolate_ifs_medium_step(
                    final_memmap[prev_slot],
                    final_memmap[next_slot]
                )
                print(f"  [Interpolation IFS] ✓ Échéance H+{s_target:03d} synthétisée (pas 3h entre H+{s_prev:03d} et H+{s_next:03d})", flush=True)
            else:
                print(f"  ⚠️ Impossible d'interpoler H+{s_target:03d} : voisins H+{s_prev:03d} ou H+{s_next:03d} absents.", flush=True)

    final_memmap.flush()
    meta['steps'] = active_target_steps
    meta['n_steps'] = len(active_target_steps)
    return final_memmap, meta


# ==============================================================================
# 5. CHARGEMENT DU GRIB IFS MULTI-HYPERCUBES OPTIMISÉ AVEC BUFFER & PRÉ-INDEXATION
# ==============================================================================


def open_ifs_datasets(grib_path: Union[str, Path]) -> Dict[str, Any]:
    """
    Ouvre et indexe tous les hypercubes du fichier GRIB une seule fois.
    Pré-calcule les tables de correspondance pour un accès O(1) sans scanner les métadonnées à chaque pas.
    """
    grib_path = Path(grib_path)
    if not grib_path.exists():
        raise FileNotFoundError(f"Fichier GRIB IFS introuvable : {grib_path}")
    if cfgrib is None:
        raise ImportError("Le module 'cfgrib' est requis. Installez-le avec : pip install cfgrib eccodes")

    datasets = cfgrib.open_datasets(str(grib_path))
    if not datasets:
        raise RuntimeError("Aucun dataset valide n'a pu être extrait du fichier GRIB.")

    ref_lats = None
    ref_lons = None
    ref_time = None
    all_steps_list = []
    max_member_num = 0

    var_map = {
        't2m': 'temperature', '2t': 'temperature',
        'd2m': 'dewpoint_temperature', '2d': 'dewpoint_temperature',
        'u10': 'wind_u', '10u': 'wind_u',
        'v10': 'wind_v', '10v': 'wind_v',
        'fg10': 'wind_gust_speed', '10fg': 'wind_gust_speed',
        'msl': 'pressure',
        'tp': 'total_precipitation',
        'sf': 'snow_precipitation',
        'cp': 'convective_precip',
        'lsp': 'large_scale_precip',
        'tcc': 'total_cloud_cover',
        'cape': 'cape'
    }

    step_tasks_map = {}

    for ds in datasets:
        if ref_time is None and 'time' in ds.coords:
            ref_time = ds['time'].values
        if ref_lats is None:
            for k in ['latitude', 'lat']:
                if k in ds.coords:
                    ref_lats = ds[k].values
                    break
        if ref_lons is None:
            for k in ['longitude', 'lon']:
                if k in ds.coords:
                    ref_lons = ds[k].values
                    break

        ds_steps_raw = ds['step'].values if 'step' in ds.coords else [0]
        if np.ndim(ds_steps_raw) == 0:
            ds_steps_hours = [int(ds_steps_raw / np.timedelta64(1, 'h')) if isinstance(ds_steps_raw, np.timedelta64) else int(ds_steps_raw)]
        else:
            ds_steps_hours = [int(s / np.timedelta64(1, 'h')) if isinstance(s, np.timedelta64) else int(s) for s in ds_steps_raw]
        all_steps_list.extend(ds_steps_hours)

        ds_members = ds['number'].values if 'number' in ds.coords else [0]
        if np.ndim(ds_members) == 0:
            ds_members = [int(ds_members)]
        max_member_num = max(max_member_num, int(np.max(ds_members)))

        for var_name, data_arr in ds.data_vars.items():
            field = var_map.get(var_name.lower())
            if field is None:
                continue
            has_step = 'step' in data_arr.dims
            for step_pos, s_hour in enumerate(ds_steps_hours):
                if s_hour not in step_tasks_map:
                    step_tasks_map[s_hour] = []
                step_tasks_map[s_hour].append((field, data_arr, step_pos, ds_members, has_step))

    lons_norm = np.where(ref_lons > 180.0, ref_lons - 360.0, ref_lons)
    unique_steps = sorted(list(set(all_steps_list)))
    if not unique_steps:
        unique_steps = [0]

    n_lat = len(ref_lats) if ref_lats.ndim == 1 else ref_lats.shape[0]
    n_lon = len(lons_norm) if lons_norm.ndim == 1 else lons_norm.shape[1]

    return {
        'datasets': datasets,
        'step_tasks_map': step_tasks_map,
        'latitudes': ref_lats,
        'longitudes': lons_norm,
        'ref_time': ref_time,
        'unique_steps': unique_steps,
        'steps': unique_steps,
        'n_steps': len(unique_steps),
        'n_members': max(51, max_member_num + 1),
        'spatial_shape': (n_lat, n_lon)
    }


def load_ifs_ensemble(
    grib_source: Union[str, Path, List[Any], Dict[str, Any]] = "data/ifs_medium_term.grib",
    step: int = 0,
    bbox: Optional[Tuple[float, float, float, float]] = None,
    buffer: Optional[np.ndarray] = None
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Charge une échéance spécifique (step) des 51 membres IFS Ensemble depuis le fichier GRIB
    dans une matrice 3D structurée ordonnée selon : [y, x, member].

    :param grib_source: Chemin vers le fichier GRIB, liste de datasets ou conteneur indexé open_ifs_datasets.
    :param step: Échéance à charger (indice 0..N ou valeur en heures ex: 0, 3, 6, 24...).
    :param bbox: Boîte géographique optionnelle (lat_min, lat_max, lon_min, lon_max).
    :param buffer: Buffer 3D persistant optionnel pour éviter toute réallocation mémoire (0 Page Fault).
    :return: (matrix_3d_step, metadata) de forme (n_lat, n_lon, n_members)
    """
    if isinstance(grib_source, dict) and 'step_tasks_map' in grib_source:
        idx_info = grib_source
    else:
        idx_info = open_ifs_datasets(grib_source)

    ref_lats = idx_info['latitudes']
    sliced_lons = idx_info['longitudes']
    sliced_lats = ref_lats
    unique_steps = idx_info['unique_steps']
    ref_time = idx_info['ref_time']
    n_lat, n_lon = idx_info['spatial_shape']
    n_members = idx_info['n_members']

    # Détermination de l'échéance cible (target_step en heures)
    if step in unique_steps:
        target_step = step
    elif 0 <= step < len(unique_steps):
        target_step = unique_steps[step]
    else:
        target_step = unique_steps[0]

    # Calcul de la date/heure de validité
    if ref_time is not None:
        valid_time_dt = ref_time + np.timedelta64(target_step, 'h')
        base_time_str = str(np.datetime_as_string(ref_time, unit='m'))
        valid_time_str = str(np.datetime_as_string(valid_time_dt, unit='m'))
    else:
        base_time_str, valid_time_str = "N/A", "N/A"

    # 3. Réutilisation du buffer persistant ou allocation
    if buffer is not None:
        step_matrix = buffer
    else:
        step_matrix = np.empty((n_lat, n_lon, n_members), dtype=IFS_MEMBER_DTYPE)

    # 4. Remplissage des variables depuis la table pré-indexée O(1)
    tasks = idx_info['step_tasks_map'].get(target_step, [])

    def _decode_and_fill_var(task):
        field, data_arr, step_pos, ds_members, has_step = task
        try:
            vals = data_arr.isel(step=step_pos).values if has_step else data_arr.values
        except Exception:
            vals = data_arr.values

        # Conversions physiques
        if field in ['temperature', 'dewpoint_temperature'] and np.nanmean(vals) > 100.0:
            vals = vals - 273.15
        elif field == 'pressure' and np.nanmean(vals) > 2000.0:
            vals = vals / 100.0
        elif field in ['total_precipitation', 'snow_precipitation', 'convective_precip', 'large_scale_precip'] and np.nanmax(vals) < 10.0:
            vals = vals * 1000.0  # m -> mm
        elif field == 'total_cloud_cover' and np.nanmax(vals) <= 1.0:
            vals = vals * 100.0

        target_field_arr = step_matrix[field]
        for m_idx, m_val in enumerate(ds_members):
            target_m = int(m_val)
            if target_m >= n_members:
                continue
            if vals.ndim == 3:
                target_field_arr[:, :, target_m] = vals[m_idx]
            else:
                target_field_arr[:, :, target_m] = vals

    if tasks:
        with ThreadPoolExecutor(max_workers=min(8, len(tasks))) as executor:
            list(executor.map(_decode_and_fill_var, tasks))

    # 5. Calcul in-place ultra-rapide des variables thermodynamiques et de vent
    t = step_matrix['temperature']
    td = step_matrix['dewpoint_temperature']
    u = step_matrix['wind_u']
    v = step_matrix['wind_v']

    np.hypot(u, v, out=step_matrix['wind_speed'])
    step_matrix['wind_direction'] = (270.0 - np.rad2deg(np.arctan2(v, u))) % 360.0
    step_matrix['relative_humidity'] = compute_relative_humidity(t, td)
    step_matrix['apparent_temperature'] = compute_apparent_temperature(t, step_matrix['relative_humidity'], step_matrix['wind_speed'])

    metadata = {
        'latitudes': sliced_lats,
        'longitudes': sliced_lons,
        'base_time': base_time_str,
        'valid_time': valid_time_str,
        'target_step': target_step,
        'steps': unique_steps,
        'n_steps': len(unique_steps),
        'n_members': n_members,
        'spatial_shape': (n_lat, n_lon)
    }

    return step_matrix, metadata


# ==============================================================================
# 6. RECHERCHE D'INDICES GÉOGRAPHIQUES
# ==============================================================================

def find_grid_indices(*args, **kwargs) -> Tuple[int, int]:
    """
    Trouve les indices (y, x) les plus proches d'une coordonnée GPS (lat, lon).
    Supporte toutes les combinaisons d'arguments positionnels ou nommés :
      • find_grid_indices(meta, target_lat, target_lon)
      • find_grid_indices(meta, target_lat=lat, target_lon=lon)
      • find_grid_indices(target_lat, target_lon, lats, lons)
      • find_grid_indices(target_lat, target_lon, meta)
    """
    target_lat = kwargs.get('target_lat', kwargs.get('lat', None))
    target_lon = kwargs.get('target_lon', kwargs.get('lon', None))
    meta = kwargs.get('meta', None)
    lats = kwargs.get('lats', kwargs.get('latitudes', None))
    lons = kwargs.get('lons', kwargs.get('longitudes', None))

    for a in args:
        if isinstance(a, dict):
            meta = a
        elif isinstance(a, (int, float, np.floating, np.integer)):
            if target_lat is None:
                target_lat = float(a)
            elif target_lon is None:
                target_lon = float(a)
        elif isinstance(a, (list, tuple, np.ndarray)):
            if lats is None:
                lats = a
            elif lons is None:
                lons = a

    if meta is not None:
        if lats is None and 'latitudes' in meta:
            lats = meta['latitudes']
        if lons is None and 'longitudes' in meta:
            lons = meta['longitudes']

    if target_lat is None:
        target_lat = 0.0
    if target_lon is None:
        target_lon = 0.0

    if lats is None or lons is None:
        return 0, 0

    lats = np.asarray(lats)
    lons = np.asarray(lons)

    if lats.ndim == 1 and lons.ndim == 1:
        target_lon_adj = target_lon
        if np.all(lons >= 0) and target_lon < 0:
            target_lon_adj = (target_lon + 360.0) % 360.0

        y_idx = int(np.argmin(np.abs(lats - target_lat)))
        x_idx = int(np.argmin(np.abs(lons - target_lon_adj)))
        return y_idx, x_idx
    elif lats.ndim == 2 and lons.ndim == 2:
        dist_sq = (lats - target_lat)**2 + (lons - target_lon)**2
        y_idx, x_idx = np.unravel_index(np.argmin(dist_sq), dist_sq.shape)
        return int(y_idx), int(x_idx)

    return 0, 0


