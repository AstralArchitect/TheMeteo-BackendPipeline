#!/usr/bin/env python3
"""
Script de parsing AROME pour TheMeteo.
Architecture 100% Déterministe (Open Data S3) avec moteur Spatio-Temporel d'Orages et PoP.
Assemble la matrice finale haute résolution (n_lat, n_lon, n_steps) au format FINAL_WEATHER_POINT_DTYPE.
"""

import re
import sys
import json
import warnings
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, Tuple, Dict, Any, Union, List
import numpy as np

try:
    from src.utils.rounding import round_half_up
except ImportError:
    from utils.rounding import round_half_up

try:
    from src.AROME.parse_arome_utils import load_arome_data, find_grid_indices
except ImportError:
    try:
        from AROME.parse_arome_utils import load_arome_data, find_grid_indices
    except ImportError:
        from parse_arome_utils import load_arome_data, find_grid_indices

try:
    from src.AROME.arome_numba_kernels import (
        HAS_NUMBA,
        set_wmo_step_numba,
        compute_single_member_spatial_score_numba,
        apply_temporal_tolerance_numba,
        compute_nominal_precip_numba,
        compute_max_possible_precip_numba,
        compute_ensemble_precip_episodes_numba,
        compute_thunderstorm_prob_numba,
        assemble_arome_step_direct_numba,
    )
except ImportError:
    try:
        from AROME.arome_numba_kernels import (
            HAS_NUMBA,
            set_wmo_step_numba,
            compute_single_member_spatial_score_numba,
            apply_temporal_tolerance_numba,
            compute_nominal_precip_numba,
            compute_max_possible_precip_numba,
            compute_ensemble_precip_episodes_numba,
            compute_thunderstorm_prob_numba,
            assemble_arome_step_direct_numba,
        )
    except ImportError:
        try:
            from arome_numba_kernels import (
                HAS_NUMBA,
                set_wmo_step_numba,
                compute_single_member_spatial_score_numba,
                apply_temporal_tolerance_numba,
                compute_nominal_precip_numba,
                compute_max_possible_precip_numba,
                compute_ensemble_precip_episodes_numba,
                compute_thunderstorm_prob_numba,
                assemble_arome_step_direct_numba,
            )
        except ImportError:
            HAS_NUMBA = False


def compute_spatio_temporal_thunderstorm_prob(member_0: np.ndarray) -> np.ndarray:
    """
    Calcule la probabilité d'orage spatio-temporelle (0.0% à 100.0%) sur l'ensemble du domaine [steps, y, x].
    S'appuie sur la physique convective explicite d'AROME :
      - Grésil / Graupel (graupel_precipitation) filtré thermiquement (évite la neige roulée hivernale)
      - Densité de foudre (lightning_density) si disponible (court-circuite le filtre thermique)
      - Intensité de pluie convective (total_precipitation)
      - Front de rafales / Downdraft (wind_gust_speed - wind_speed)
      - Décroissance spatiale (voisinage 5x5 mailles ~ 12.5 km)
      - Lissage temporel (fenêtre glissante +/- 1h avec anti-bavage sur heures sèches)
    """
    n_steps, ny, nx = member_0.shape
    graupel = member_0['graupel_precipitation'] if 'graupel_precipitation' in member_0.dtype.names else None
    temp = member_0['temperature'] if 'temperature' in member_0.dtype.names else None
    lightning = member_0['lightning_density'] if 'lightning_density' in member_0.dtype.names else None

    if HAS_NUMBA:
        out_storm = np.empty((n_steps, ny, nx), dtype=np.float32)
        compute_thunderstorm_prob_numba(
            graupel,
            member_0['total_precipitation'],
            member_0['wind_speed'],
            member_0['wind_gust_speed'],
            out_storm,
            temp_3d=temp,
            lightning_3d=lightning
        )
        return out_storm

    # 1. Extraction des grandeurs physiques
    graupel_arr = np.maximum(0.0, np.nan_to_num(graupel, nan=0.0)) if graupel is not None else np.zeros((n_steps, ny, nx), dtype=np.float32)
    total_precip = np.maximum(0.0, np.nan_to_num(member_0['total_precipitation'], nan=0.0))
    wind_speed = np.maximum(0.0, np.nan_to_num(member_0['wind_speed'], nan=0.0))
    gust_speed = np.maximum(0.0, np.nan_to_num(member_0['wind_gust_speed'], nan=0.0))

    if temp is not None:
        tc = np.nan_to_num(temp, nan=-99.0)
        f_therm = np.clip((tc - 2.0) / 8.0, 0.0, 1.0).astype(np.float32)
    else:
        f_therm = np.ones((n_steps, ny, nx), dtype=np.float32)

    f_precip = np.clip((total_precip - 0.10) / 0.20, 0.0, 1.0).astype(np.float32)

    # 2. Score convectif local unitaire (par point)
    c_graupel = np.clip(np.maximum(0.0, graupel_arr - 0.05) / 0.55, 0.0, 1.0)
    c_rain = np.clip(np.maximum(0.0, total_precip - 0.5) / 4.5, 0.0, 1.0)
    c_gust = np.clip(np.maximum(0.0, (gust_speed - wind_speed) - 5.0) / 8.0, 0.0, 1.0)

    # Formule convective physique vectorisée
    conv_score = (0.75 * c_graupel + 0.60 * (c_rain * c_gust) + 0.35 * c_rain * (c_graupel > 0.0)) * f_therm * f_precip
    if lightning is not None:
        lgt_arr = np.maximum(0.0, np.nan_to_num(lightning, nan=0.0))
        lgt_score = np.clip(lgt_arr / 0.05, 0.0, 1.0)
        conv_score = np.where(lgt_arr > 0.0, np.maximum(conv_score, lgt_score), conv_score)

    local_storm_score = np.clip(conv_score, 0.0, 1.0).astype(np.float32)

    # 3. Convolution Spatiale 2D (Fenêtre 5x5 mailles ~ 12.5 km de rayon)
    weights_5x5 = np.array([
        [0.02, 0.04, 0.06, 0.04, 0.02],
        [0.04, 0.08, 0.12, 0.08, 0.04],
        [0.06, 0.12, 0.20, 0.12, 0.06],
        [0.04, 0.08, 0.12, 0.08, 0.04],
        [0.02, 0.04, 0.06, 0.04, 0.02]
    ], dtype=np.float32)
    weights_5x5 = weights_5x5 / np.sum(weights_5x5)

    pad_score = np.pad(local_storm_score, ((0, 0), (2, 2), (2, 2)), mode='constant', constant_values=0.0)

    spatial_conv = np.zeros((n_steps, ny, nx), dtype=np.float32)
    spatial_max = None
    for dy in range(5):
        for dx in range(5):
            w = weights_5x5[dy, dx]
            sl = pad_score[:, dy:dy+ny, dx:dx+nx]
            spatial_conv += w * sl
            if spatial_max is None:
                spatial_max = np.copy(sl)
            else:
                np.maximum(spatial_max, sl, out=spatial_max)

    # Combinaison spatiale (densité environnante + pic convectif)
    spatial_prob = np.clip(0.60 * (spatial_conv * 3.0) + 0.40 * spatial_max, 0.0, 1.0)

    # 4. Intégration Temporelle (Fenêtre glissante +/- 1h : [0.20, 0.60, 0.20] + anti-bavage sur heures sèches)
    temporal_prob = np.zeros_like(spatial_prob)
    for t in range(n_steps):
        t_prev = max(0, t - 1)
        t_next = min(n_steps - 1, t + 1)
        sp_curr = spatial_prob[t]
        sp_prev = spatial_prob[t_prev]
        sp_next = spatial_prob[t_next]
        temp_p = 0.20 * sp_prev + 0.60 * sp_curr + 0.20 * sp_next
        neigh_max = np.maximum(sp_prev, sp_next)
        cap = np.maximum(sp_curr, 0.35 * neigh_max)
        dry_low = (total_precip[t] < 0.10) & (local_storm_score[t] < 0.25)
        temporal_prob[t] = np.where(dry_low, np.minimum(temp_p, cap), temp_p)

    # Rehaussement direct au cœur de la cellule convective active
    core_boost = np.where((local_storm_score >= 0.5), np.maximum(temporal_prob, 0.70), temporal_prob)
    final_storm_prob = np.clip(core_boost * 100.0, 0.0, 100.0)

    return final_storm_prob.astype(np.float32)


def _apply_spatial_box_sum(mask: np.ndarray, size: int = 5) -> np.ndarray:
    """
    Calcule la somme des valeurs dans une boîte glissante 2D ou 3D de taille (size x size).
    """
    try:
        from scipy.ndimage import uniform_filter
        if mask.ndim == 2:
            return uniform_filter(mask.astype(np.float32), size=size, mode='reflect') * float(size * size)
        elif mask.ndim == 3:
            res = np.zeros_like(mask, dtype=np.float32)
            for t in range(mask.shape[0]):
                res[t] = uniform_filter(mask[t].astype(np.float32), size=size, mode='reflect') * float(size * size)
            return res
    except ImportError:
        pass

    half = size // 2
    if mask.ndim == 2:
        ny, nx = mask.shape
        pad = np.pad(mask.astype(np.float32), ((half, half), (half, half)), mode='reflect')
        out = np.zeros((ny, nx), dtype=np.float32)
        for dy in range(size):
            for dx in range(size):
                out += pad[dy:dy+ny, dx:dx+nx]
        return out
    else:
        n_steps, ny, nx = mask.shape
        pad = np.pad(mask.astype(np.float32), ((0, 0), (half, half), (half, half)), mode='reflect')
        out = np.zeros((n_steps, ny, nx), dtype=np.float32)
        for dy in range(size):
            for dx in range(size):
                out += pad[:, dy:dy+ny, dx:dx+nx]
        return out


def _apply_spatial_neighborhood_filter(mask: np.ndarray, size: int = 5) -> np.ndarray:
    """
    Applique une convolution uniforme 2D/3D (voisinage 5x5 mailles ~12.5 km, Roberts & Lean 2008)
    avec accélération SciPy si disponible ou fallback vectorisé pur NumPy.
    """
    box_sum = _apply_spatial_box_sum(mask, size=size)
    return box_sum / float(size * size)


def _apply_spatial_max_filter(arr: np.ndarray, size: int = 5) -> np.ndarray:
    """
    Applique une dilatation/filtre de maximum 2D/3D (voisinage 5x5 mailles ~12.5 km)
    avec accélération SciPy si disponible ou fallback vectorisé pur NumPy.
    """
    try:
        from scipy.ndimage import maximum_filter
        if arr.ndim == 2:
            return maximum_filter(arr.astype(np.float32), size=size, mode='reflect')
        elif arr.ndim == 3:
            res = np.zeros_like(arr, dtype=np.float32)
            for t in range(arr.shape[0]):
                res[t] = maximum_filter(arr[t].astype(np.float32), size=size, mode='reflect')
            return res
    except ImportError:
        pass

    half = size // 2
    if arr.ndim == 2:
        ny, nx = arr.shape
        pad = np.pad(arr.astype(np.float32), ((half, half), (half, half)), mode='reflect')
        out = np.copy(pad[half:half+ny, half:half+nx])
        for dy in range(size):
            for dx in range(size):
                out = np.maximum(out, pad[dy:dy+ny, dx:dx+nx])
        return out
    else:
        n_steps, ny, nx = arr.shape
        pad = np.pad(arr.astype(np.float32), ((0, 0), (half, half), (half, half)), mode='reflect')
        out = np.copy(pad[:, half:half+ny, half:half+nx])
        for dy in range(size):
            for dx in range(size):
                out = np.maximum(out, pad[:, dy:dy+ny, dx:dx+nx])
        return out


def _compute_single_member_spatial_score(
    precip: np.ndarray,
    drizzle_mask: Optional[np.ndarray] = None
) -> np.ndarray:
    """
    Calcule le score spatial [0.0 - 1.0] pour un membre donné (2D ou 3D).
    
    Barème physique par anneaux de distance (indépendant de l'intensité ponctuelle, sans bavage horaire) :
      - Point p (d = 0, maille exacte) : +80% si pluie (R >= 0.1 mm/h ou bruine > 0.02 mm/h sous saturation)
      - Cercle 1 (d = 1, voisinage immédiat ~2.5 km, 8 mailles) :
          • 1 maille en pluie  : +5%
          • >= 2 mailles       : +15% (saturation)
      - Cercle 2 (d = 2, pourtour étendu ~5 km, 16 mailles) :
          • >= 1 maille en pluie : +5% (saturation)
    Propriété mathématique : si p = 0 mm sur tous les membres, PoP <= 20% strictement.
    """
    if HAS_NUMBA:
        out_score = np.empty_like(precip, dtype=np.float32)
        compute_single_member_spatial_score_numba(precip, drizzle_mask, out_score)
        return out_score

    precip_clean = np.maximum(0.0, np.nan_to_num(precip, nan=0.0)).astype(np.float32)

    # Pondération graduée alignée sur compute_single_member_spatial_score_numba
    hit = np.zeros_like(precip_clean, dtype=np.float32)
    hit = np.where(precip_clean >= 0.05, 0.45 * ((precip_clean - 0.05) / 0.05), hit)
    if drizzle_mask is not None:
        try:
            d_w = 0.25 + 0.50 * ((precip_clean - 0.04) / 0.06)
            hit = np.where(drizzle_mask & (precip_clean >= 0.04) & (precip_clean < 0.10), d_w, hit)
        except Exception:
            pass
    hit = np.where(precip_clean >= 0.10, 1.0, hit).astype(np.float32)

    sum_3 = _apply_spatial_box_sum(hit, size=3)
    sum_5 = _apply_spatial_box_sum(hit, size=5)

    # Maximum par anneau (d=1 et d=2) pour éviter la saturation par de faibles traces voisines
    if hit.ndim == 2:
        ny, nx = hit.shape
        pad = np.pad(hit, ((2, 2), (2, 2)), mode='reflect')
        max_v1 = np.zeros((ny, nx), dtype=np.float32)
        max_v2 = np.zeros((ny, nx), dtype=np.float32)
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                sl = pad[dy + 2:dy + 2 + ny, dx + 2:dx + 2 + nx]
                if -1 <= dy <= 1 and -1 <= dx <= 1:
                    if dy != 0 or dx != 0:
                        np.maximum(max_v1, sl, out=max_v1)
                else:
                    np.maximum(max_v2, sl, out=max_v2)
    else:
        n_steps, ny, nx = hit.shape
        pad = np.pad(hit, ((0, 0), (2, 2), (2, 2)), mode='reflect')
        max_v1 = np.zeros((n_steps, ny, nx), dtype=np.float32)
        max_v2 = np.zeros((n_steps, ny, nx), dtype=np.float32)
        for dy in range(-2, 3):
            for dx in range(-2, 3):
                sl = pad[:, dy + 2:dy + 2 + ny, dx + 2:dx + 2 + nx]
                if -1 <= dy <= 1 and -1 <= dx <= 1:
                    if dy != 0 or dx != 0:
                        np.maximum(max_v1, sl, out=max_v1)
                else:
                    np.maximum(max_v2, sl, out=max_v2)

    count_1 = np.maximum(0.0, sum_3 - hit)
    count_2 = np.maximum(0.0, sum_5 - sum_3)

    score_p = hit * 0.80
    raw_1 = np.where(count_1 >= 2.0, 0.15, np.where(count_1 >= 0.25, 0.05 * count_1, 0.0))
    score_1 = np.minimum(raw_1, 0.15 * max_v1)
    raw_2 = np.where(count_2 >= 0.25, 0.05 * np.minimum(count_2, 1.0), 0.0)
    score_2 = np.minimum(raw_2, 0.05 * max_v2)

    return np.clip(score_p + score_1 + score_2, 0.0, 1.0).astype(np.float32)


def _apply_member_temporal_tolerance(s_spatial: np.ndarray, w: float = 0.88) -> np.ndarray:
    """
    Applique la tolérance temporelle (+/- 1h) au niveau d'un membre donné (3D [n_steps, ny, nx]).
    Si le membre prévoit une averse à l'heure t, cette averse est reconnue avec une atténuation w (ex: 0.88)
    à t-1 et t+1 (avance ou retard de 30-45 minutes).
    """
    if s_spatial.ndim < 3 or s_spatial.shape[0] <= 1:
        return s_spatial

    if HAS_NUMBA:
        out_st = np.empty_like(s_spatial)
        apply_temporal_tolerance_numba(s_spatial, float(w), out_st)
        return out_st

    out = np.copy(s_spatial)
    # L'averse à t-1 influence l'heure t
    out[1:] = np.maximum(out[1:], w * s_spatial[:-1])
    # L'averse à t+1 influence l'heure t
    out[:-1] = np.maximum(out[:-1], w * s_spatial[1:])
    return out


def _compute_single_member_pop(
    precip: np.ndarray,
    size: int = 5,
    drizzle_mask: Optional[np.ndarray] = None
) -> np.ndarray:
    """Compatibilité ascendante : renvoie le score spatial par anneaux de distance."""
    return _compute_single_member_spatial_score(precip, drizzle_mask=drizzle_mask)


def compute_max_possible_precipitation(
    total_precip_3d: np.ndarray,
    pearo_hourly: Optional[np.ndarray] = None,
    nb_pearo: int = 0,
    max_ens_hour: int = 0,
    size: int = 5,
    pop_3d: Optional[np.ndarray] = None,
    rain_threshold: float = 0.02,
    pop_fallback_threshold: float = 25.0
) -> np.ndarray:
    """
    Calcule la précipitation maximale possible (mèche translucide, mm/h) sur [n_steps, ny, nx] :
      1. Si au moins un membre pleut sur le point exact p (multi_member_max > rain_threshold) :
         affiche uniquement le maximum des membres sur le point exact p.
      2. En secours uniquement (si tous les membres sont à 0 mm sur le point p mais que PoP >= 25%) :
         va chercher le maximum dans le voisinage 5x5 et +/- 1h ayant déclenché la PoP.
    """
    n_steps, ny, nx = total_precip_3d.shape

    if HAS_NUMBA:
        out_max = np.empty_like(total_precip_3d, dtype=np.float32)
        max_ens_step = min(n_steps, max_ens_hour + 1) if (pearo_hourly is not None and nb_pearo > 0 and max_ens_hour > 0) else 0
        compute_max_possible_precip_numba(
            total_precip_3d,
            pearo_hourly if (pearo_hourly is not None and nb_pearo > 0) else None,
            max_ens_step,
            out_max,
            pop_3d=pop_3d,
            rain_threshold=rain_threshold,
            pop_fallback_threshold=pop_fallback_threshold
        )
        return out_max

    precip_clean = np.maximum(0.0, np.nan_to_num(total_precip_3d, nan=0.0))

    if pearo_hourly is not None and nb_pearo > 0 and max_ens_hour > 0:
        max_ens_step = min(n_steps, max_ens_hour + 1)
        pearo_max = np.max(pearo_hourly, axis=0)
        multi_member_max = np.copy(precip_clean)
        multi_member_max[:max_ens_step] = np.maximum(precip_clean[:max_ens_step], pearo_max[:max_ens_step])
    else:
        multi_member_max = precip_clean

    max_spatial = _apply_spatial_max_filter(multi_member_max, size=size)
    max_spatio_temporal = _apply_member_temporal_tolerance(max_spatial, w=1.0)
    if pop_3d is not None:
        fallback_max = np.where(pop_3d >= pop_fallback_threshold, max_spatio_temporal, 0.0)
    else:
        fallback_max = max_spatio_temporal

    return np.where(multi_member_max > rain_threshold, multi_member_max, fallback_max).astype(np.float32)


def compute_nominal_precipitation(
    total_precip_3d: np.ndarray,
    pop_3d: np.ndarray,
    pearo_hourly: Optional[np.ndarray] = None,
    nb_pearo: int = 0,
    max_ens_hour: int = 0,
    pop_threshold: float = 50.0,
    rain_threshold: float = 0.02
) -> np.ndarray:
    """
    Calcule la précipitation nominale horaire (barre pleine, mm/h) sur chaque point exact (y, x) :
      - Si PoP < 50% : 0.0 mm (le temps sec reste majoritaire, seule la mèche translucide s'affiche).
      - Si PoP >= 50% : Médiane conditionnelle des membres pluvieux ({rain_m | rain_m > 0})
        sur le point exact (y, x) à l'heure t.
    """
    n_steps, ny, nx = total_precip_3d.shape

    if HAS_NUMBA:
        out_nominal = np.empty_like(total_precip_3d, dtype=np.float32)
        max_ens_step = min(n_steps, max_ens_hour + 1) if (pearo_hourly is not None and nb_pearo > 0 and max_ens_hour > 0) else 0
        compute_nominal_precip_numba(
            total_precip_3d,
            pearo_hourly if (pearo_hourly is not None and nb_pearo > 0) else None,
            pop_3d,
            max_ens_step,
            out_nominal,
            pop_threshold=pop_threshold,
            rain_threshold=rain_threshold
        )
        return out_nominal

    det_clean = np.maximum(0.0, np.nan_to_num(total_precip_3d, nan=0.0)).astype(np.float32)

    # Initialisation avec le déterministe seul (pour les échéances au-delà de PE-AROME ou fallback)
    cond_median = np.where(det_clean > rain_threshold, det_clean, 0.0).astype(np.float32)

    if pearo_hourly is not None and nb_pearo > 0 and max_ens_hour > 0:
        max_ens_step = min(n_steps, max_ens_hour + 1)
        total_members = 1 + nb_pearo
        step_stack = np.empty((total_members, ny, nx), dtype=np.float32)

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            for t in range(max_ens_step):
                step_stack[0] = det_clean[t]
                step_stack[1:] = np.maximum(0.0, np.nan_to_num(pearo_hourly[:, t], nan=0.0))
                rainy_only = np.where(step_stack > rain_threshold, step_stack, np.nan)
                cond_median[t] = np.nan_to_num(np.nanmedian(rainy_only, axis=0), nan=0.0).astype(np.float32)

    return np.where(pop_3d >= pop_threshold, cond_median, 0.0).astype(np.float32)


def find_pearo_ensemble_dir(
    runtime_str: Optional[str] = None,
    user_dir: Optional[Union[str, Path]] = None,
    raw_dir: Optional[Union[str, Path]] = None
) -> Optional[Path]:
    """Détecte automatiquement le dossier contenant les membres PE-AROME (y compris en RAM)."""
    if user_dir:
        p = Path(user_dir)
        if p.exists() and any(p.glob("PEARO*/*.grib2")):
            return p

    candidates: List[Path] = []

    # 1. Vérification prioritaire dans le raw_dir fourni (notamment en RAM)
    if raw_dir:
        p_raw = Path(raw_dir)
        candidates.append(p_raw / "pearo")
        if runtime_str:
            clean_rt = runtime_str.replace(":", "-")
            candidates.append(p_raw / runtime_str / "pearo")
            candidates.append(p_raw / clean_rt / "pearo")

    # 2. Vérification dans ram_storage 
    try:
        from src.utils.ram_storage import get_ram_base_dir
        ram_base = get_ram_base_dir()
        candidates.append(ram_base / "arome/raw/pearo")
        candidates.append(ram_base / "arome/pearo")
        if runtime_str:
            clean_rt = runtime_str.replace(":", "-")
            candidates.append(ram_base / f"arome/raw/{runtime_str}/pearo")
            candidates.append(ram_base / f"arome/raw/{clean_rt}/pearo")
    except Exception:
        pass

    # 3. Chemins standards data/
    candidates.extend([
        Path("data/arome/raw/pearo"),
        Path("data/arome/pearo"),
        Path("data/test_arome_pearo_precip"),
        Path("data/pearo"),
    ])
    if runtime_str:
        clean_rt = runtime_str.replace(":", "-")
        candidates.insert(len(candidates)-4, Path(f"data/arome/{runtime_str}/pearo"))
        candidates.insert(len(candidates)-4, Path(f"data/arome/{clean_rt}/pearo"))
        candidates.insert(len(candidates)-4, Path(f"data/arome/raw/{runtime_str}/pearo"))
        candidates.insert(len(candidates)-4, Path(f"data/arome/raw/{clean_rt}/pearo"))

    for c in candidates:
        if c.exists() and any(c.glob("PEARO*/*.grib2")):
            return c
    return None


def load_and_disaggregate_pearo(
    pearo_dir: Path,
    det_precip_3d: np.ndarray,
    n_steps: int
) -> Tuple[Optional[np.ndarray], int, int]:
    """
    Charge les membres PEARO perturbés disponibles (ex: 24h, 48h)
    et les désagrège à l'échelle horaire de façon 100% autonome et indépendante du membre 0.
    
    Architecture dynamique :
      - Détecte automatiquement les échéances disponibles sur disque (ex: 3h, 6h, ..., 48h).
      - Désagrège chaque bloc temporel de façon autonome (cumul divisé équitablement par la durée du bloc).
      - Retourne : (pearo_hourly_4d [n_members, n_steps, ny, nx], nb_members, max_hour_covered)
    """
    try:
        import xarray as xr
    except ImportError:
        return None, 0, 0

    member_dirs = sorted([d for d in pearo_dir.iterdir() if d.is_dir() and d.name.startswith("PEARO")])
    # Exclure explicitement PEARO000 s'il est présent (car déjà traité par member_0)
    member_dirs = [d for d in member_dirs if d.name != "PEARO000"]
    if not member_dirs:
        return None, 0, 0

    ny, nx = det_precip_3d.shape[1], det_precip_3d.shape[2]

    # Détection automatique de toutes les échéances H téléchargées (ex: 3h, 6h, ..., 48h)
    discovered_hours = set()
    for m_dir in member_dirs:
        for f in m_dir.glob("*.grib2"):
            m = re.search(r"_H(\d+)h_", f.name)
            if m:
                discovered_hours.add(int(m.group(1)))

    if discovered_hours:
        step_hours = sorted(list(discovered_hours))
    else:
        # Fallback standard à pas de 1h jusqu'à 48h
        step_hours = [h for h in range(1, 49) if h < n_steps]

    if not step_hours:
        return None, 0, 0

    n_blocks = len(step_hours)
    raw_pearo = np.zeros((len(member_dirs), n_blocks, ny, nx), dtype=np.float32)
    loaded_any = False
    max_hour_loaded = 0

    for m_idx, m_dir in enumerate(member_dirs):
        for s_idx, h in enumerate(step_hours):
            matches = list(m_dir.glob(f"*_H{h:02d}h_*.grib2"))
            if not matches:
                matches = list(m_dir.glob(f"*_H{h}h_*.grib2"))
            if matches and matches[0].stat().st_size > 500:
                loaded = False
                try:
                    import eccodes
                    with open(matches[0], "rb") as f_pearo:
                        gid_p = eccodes.codes_grib_new_from_file(f_pearo)
                        if gid_p is not None:
                            raw_vals = eccodes.codes_get_values(gid_p)
                            vals = np.nan_to_num(raw_vals.reshape((ny, nx)), nan=0.0)
                            vals = np.where(vals >= 9000.0, 0.0, vals)
                            if vals.shape == (ny, nx):
                                raw_pearo[m_idx, s_idx] = vals.astype(np.float32)
                                loaded_any = True
                                loaded = True
                                max_hour_loaded = max(max_hour_loaded, h)
                            eccodes.codes_release(gid_p)
                except Exception:
                    pass

                if not loaded:
                    try:
                        ds = xr.open_dataset(matches[0], engine="cfgrib")
                        vname = "tirf" if "tirf" in ds.data_vars else list(ds.data_vars.keys())[0]
                        vals = np.nan_to_num(ds[vname].values, nan=0.0)
                        if vals.shape == (ny, nx):
                            raw_pearo[m_idx, s_idx] = vals.astype(np.float32)
                            loaded_any = True
                            max_hour_loaded = max(max_hour_loaded, h)
                    except Exception:
                        pass

    if not loaded_any:
        return None, 0, 0

    # Désagrégation horaire physique 100% autonome et indépendante du membre 0
    pearo_hourly = np.zeros((len(member_dirs), n_steps, ny, nx), dtype=np.float32)
    max_hour_covered = min(n_steps - 1, max_hour_loaded)

    prev_h = 0
    for block_idx, h_end in enumerate(step_hours):
        h_start = prev_h + 1
        prev_h = h_end
        if h_start > max_hour_covered:
            break

        actual_h_end = min(h_end, n_steps - 1)
        block_steps = list(range(h_start, actual_h_end + 1))
        if not block_steps:
            continue

        n_block = float(len(block_steps))
        rate_hourly = raw_pearo[:, block_idx] / n_block

        for step_t in block_steps:
            pearo_hourly[:, step_t] = rate_hourly

    return pearo_hourly, len(member_dirs), max_hour_covered


def compute_ensemble_precipitation_episodes(
    total_precip_3d: np.ndarray,
    pop_3d: np.ndarray,
    pearo_hourly: Optional[np.ndarray] = None,
    nb_pearo: int = 0,
    max_ens_hour: int = 0,
    rain_threshold: float = 0.02,
    ep_pop_threshold: float = 15.0
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Calcule les 3 grandeurs de précipitation ensembliste par segmentation d'épisodes pluvieux (Wet Spells) :
      - nominal_precip (total_precipitation) : Intensité horaire recalibrée par PMM d'épisode (somme = Q_cible médian).
      - q90_precip     (precipitation_q90)   : 90e centile (Q90) de l'ensemble sur le point exact p.
      - cond_precip    (precipitation_cond)  : Médiane conditionnelle brute des membres pluvieux (>= 0.02 mm/h) sur p.
    """
    n_steps, ny, nx = total_precip_3d.shape
    out_nominal = np.zeros_like(total_precip_3d, dtype=np.float32)
    out_q90 = np.zeros_like(total_precip_3d, dtype=np.float32)
    out_cond = np.zeros_like(total_precip_3d, dtype=np.float32)

    max_ens_step = min(n_steps, max_ens_hour + 1) if (pearo_hourly is not None and nb_pearo > 0 and max_ens_hour > 0) else 0

    if HAS_NUMBA:
        compute_ensemble_precip_episodes_numba(
            total_precip_3d,
            pearo_hourly if (pearo_hourly is not None and nb_pearo > 0) else None,
            pop_3d,
            max_ens_step,
            out_nominal,
            out_q90,
            out_cond,
            rain_threshold=rain_threshold,
            ep_pop_threshold=ep_pop_threshold
        )
        return out_nominal, out_q90, out_cond

    # Repli NumPy (si Numba absent)
    det_clean = np.maximum(0.0, np.nan_to_num(total_precip_3d, nan=0.0)).astype(np.float32)
    out_nominal = np.where((det_clean >= rain_threshold) & (pop_3d >= 50.0), det_clean, 0.0).astype(np.float32)
    out_q90 = np.where((det_clean >= rain_threshold) & (pop_3d >= ep_pop_threshold), det_clean, 0.0).astype(np.float32)
    out_cond = np.where((det_clean >= rain_threshold) & (pop_3d >= ep_pop_threshold), det_clean, 0.0).astype(np.float32)
    return out_nominal, out_q90, out_cond


def compute_spatio_temporal_pop(
    member_0: np.ndarray,
    pearo_dir: Optional[Union[str, Path]] = None,
    runtime_str: Optional[str] = None,
    raw_dir: Optional[Union[str, Path]] = None,
    return_max_precip: bool = True,
    return_nominal_precip: bool = False,
    return_cond_precip: bool = False
) -> Union[np.ndarray, Tuple[np.ndarray, ...]]:
    """
    Calcule la probabilité de précipitation spatiale calibrée (PoP 0.0% à 100.0%, sans bavage horaire) :
      - Pondération spatiale par membre : +80% sur p (d=0), +15% (>=2 d=1) ou +5% (1 d=1), +5% (>=1 d=2).
      - Si p = 0 mm sur tous les membres à l'heure t, PoP <= 20% strictement.
      - Segmentation en épisodes continus (Wet Spells, PoP >= 15%) et allocation PMM Temporel :
        retourne (final_pop, precipitation_q90, precipitation_cond, nominal_precip).
    """
    n_steps, ny, nx = member_0.shape
    total_precip = np.maximum(0.0, np.nan_to_num(member_0['total_precipitation'], nan=0.0))

    humidity = np.nan_to_num(member_0['relative_humidity'], nan=0.0)
    cloud_cover = np.nan_to_num(member_0['total_cloud_cover'], nan=0.0) if 'total_cloud_cover' in member_0.dtype.names else np.zeros_like(humidity)
    if 'low_cloud_cover' in member_0.dtype.names and not np.all(np.isnan(member_0['low_cloud_cover'])):
        low_cloud = np.nan_to_num(member_0['low_cloud_cover'], nan=0.0)
    else:
        low_cloud = cloud_cover

    # Détection de bruine spécifique AROME : RH >= 90% et couverture nuageuse basse >= 85% prédite par le membre 0
    drizzle_mask_member_0 = (humidity >= 90.0) & (low_cloud >= 85.0)

    # Détection automatique de l'ensemble PE-AROME
    pearo_path = find_pearo_ensemble_dir(runtime_str=runtime_str, user_dir=pearo_dir, raw_dir=raw_dir)
    pearo_hourly = None
    nb_pearo = 0
    max_ens_hour = 0

    if pearo_path is not None:
        pearo_hourly, nb_pearo, max_ens_hour = load_and_disaggregate_pearo(pearo_path, total_precip, n_steps)

    # 1. Calcul spatial pur pour le Membre 0 (déterministe, sans bavage horaire)
    s_0_spatial = _compute_single_member_spatial_score(total_precip, drizzle_mask=drizzle_mask_member_0)

    if pearo_hourly is not None and nb_pearo > 0:
        total_members = 1 + nb_pearo
        max_ens_step = min(n_steps, max_ens_hour + 1)
        print(f"  ↪️ Moteur PoP & Wet Spells : Mode Ensemble Spatial activé avec {nb_pearo} membres PE-AROME + Membre 0 Déterministe ({total_members} membres au total, portée H+{max_ens_hour:02d})", flush=True)

        # Somme des scores spatiaux de tous les membres (sans bavage horaire)
        ens_prob_sum = np.copy(s_0_spatial)
        for m in range(nb_pearo):
            s_m_spatial = _compute_single_member_spatial_score(pearo_hourly[m], drizzle_mask=drizzle_mask_member_0)
            ens_prob_sum += s_m_spatial

        # Moyenne exacte de l'ensemble
        mean_pop = np.zeros((n_steps, ny, nx), dtype=np.float32)
        mean_pop[:max_ens_step] = ens_prob_sum[:max_ens_step] / float(total_members)
        if max_ens_step < n_steps:
            # Au-delà de l'horizon PE : Déterministe seul
            mean_pop[max_ens_step:] = s_0_spatial[max_ens_step:]

        final_pop = np.clip(mean_pop * 100.0, 0.0, 100.0).astype(np.float32)

    else:
        print(f"  ↪️ Moteur PoP & Wet Spells : Mode Déterministe Spatial (sans bavage horaire)", flush=True)
        final_pop = np.clip(s_0_spatial * 100.0, 0.0, 100.0).astype(np.float32)

    if return_max_precip or return_nominal_precip or return_cond_precip:
        nominal_precip, q90_precip, cond_precip = compute_ensemble_precipitation_episodes(
            total_precip,
            pop_3d=final_pop,
            pearo_hourly=pearo_hourly,
            nb_pearo=nb_pearo,
            max_ens_hour=max_ens_hour
        )
        if return_max_precip and return_cond_precip and return_nominal_precip:
            return final_pop, q90_precip, cond_precip, nominal_precip
        if return_max_precip and return_nominal_precip:
            return final_pop, q90_precip, nominal_precip
        if return_max_precip:
            return final_pop, q90_precip
        if return_nominal_precip:
            return final_pop, nominal_precip

    return final_pop


def set_wmo(step_data, thunderstorm_prob_2d=None, pop_2d=None, nominal_precip_2d=None):
    """
    Détermine le code WMO (OMM 4677) et la probabilité d'orage vectoriellement (SIMD / C) pour un pas de temps 2D.

    Entrée :
      • step_data            : Matrice 2D [y, x] contenant les variables météo du déterministe.
      • thunderstorm_prob_2d : Matrice 2D [y, x] optionnelle de probabilité d'orage spatio-temporelle (0-100%).
      • pop_2d               : Matrice 2D [y, x] optionnelle de probabilité de pluie (0-100%).
      • nominal_precip_2d    : Matrice 2D [y, x] optionnelle de précipitation nominale (médiane conditionnelle).

    Sorties :
      • wmo_grid               : Matrice 2D [y, x] d'entiers (Codes WMO 0 à 99, ou -1 si invalide)
      • thunderstorm_prob_grid : Matrice 2D [y, x] de flottants (Chance d'orage 0.0 à 100.0%)
    """
    ny, nx = step_data.shape[0], step_data.shape[1]
    has_members = (step_data.ndim >= 3)
    src = step_data[:, :, 0] if has_members else step_data

    has_snow = ('snow_precipitation' in src.dtype.names)
    has_graupel = ('graupel_precipitation' in src.dtype.names)

    if HAS_NUMBA:
        out_wmo = np.empty((ny, nx), dtype=np.int32)
        out_apparent = np.empty((ny, nx), dtype=np.float32)
        out_final_tp = np.empty((ny, nx), dtype=np.float32)
        out_final_snow = np.empty((ny, nx), dtype=np.float32)

        graupel = src['graupel_precipitation'] if has_graupel else None
        snow = src['snow_precipitation'] if has_snow else None
        tot_cloud = src['total_cloud_cover'] if 'total_cloud_cover' in src.dtype.names else None
        fog_cloud = src['fog_cloud_cover'] if 'fog_cloud_cover' in src.dtype.names else None

        set_wmo_step_numba(
            src['temperature'],
            src['relative_humidity'],
            src['wind_speed'],
            src['wind_gust_speed'],
            src['low_cloud_cover'],
            src['medium_cloud_cover'],
            src['high_cloud_cover'],
            tot_cloud,
            src['total_precipitation'],
            snow,
            graupel,
            thunderstorm_prob_2d,
            pop_2d,
            nominal_precip_2d,
            out_wmo,
            out_apparent,
            out_final_tp,
            out_final_snow,
            fog_cloud
        )
        storm_prob_grid = np.nan_to_num(thunderstorm_prob_2d, nan=0.0).astype(np.float32) if thunderstorm_prob_2d is not None else np.zeros((ny, nx), dtype=np.float32)
        return out_wmo, storm_prob_grid

    temp = src['temperature']
    valid_mask = ~np.isnan(temp)
    has_water = ('water_precipitation' in src.dtype.names)

    # Extraction du risque orageux
    if thunderstorm_prob_2d is not None:
        thunderstorm_prob_grid = np.nan_to_num(thunderstorm_prob_2d, nan=0.0).astype(np.float32)
    else:
        thunderstorm_prob_grid = np.zeros((ny, nx), dtype=np.float32)

    # 2. Extraction des variables physiques 2D
    det_total_precip = np.maximum(0.0, np.nan_to_num(src['total_precipitation'], nan=0.0))
    det_snow_precip = np.maximum(0.0, np.nan_to_num(src['snow_precipitation'], nan=0.0)) if has_snow else np.zeros_like(det_total_precip)
    det_graupel_precip = np.maximum(0.0, np.nan_to_num(src['graupel_precipitation'], nan=0.0)) if has_graupel else np.zeros_like(det_total_precip)
    det_water_precip = np.maximum(0.0, np.nan_to_num(src['water_precipitation'], nan=0.0)) if has_water else np.maximum(0.0, det_total_precip - det_snow_precip - det_graupel_precip)

    if nominal_precip_2d is not None:
        total_precip = np.maximum(0.0, np.nan_to_num(nominal_precip_2d, nan=0.0)).astype(np.float32)
        det_has_precip = det_total_precip >= 0.05
        det_denom = np.maximum(det_total_precip, 0.001)
        snow_precip = np.where(det_has_precip, total_precip * (det_snow_precip / det_denom), np.where(temp <= 0.0, total_precip, 0.0))
        graupel_precip = np.where(det_has_precip, total_precip * (det_graupel_precip / det_denom), 0.0)
        water_precip = np.where(det_has_precip, total_precip * (det_water_precip / det_denom), np.where(temp > 0.0, total_precip, 0.0))
    else:
        total_precip = det_total_precip
        snow_precip = det_snow_precip
        graupel_precip = det_graupel_precip
        water_precip = det_water_precip

    wind_speed = np.maximum(0.0, np.nan_to_num(src['wind_speed'], nan=0.0))
    gust_speed = np.maximum(0.0, np.nan_to_num(src['wind_gust_speed'], nan=0.0))
    humidity = np.nan_to_num(src['relative_humidity'], nan=0.0)

    low_cloud = np.nan_to_num(src['low_cloud_cover'], nan=0.0)
    medium_cloud = np.nan_to_num(src['medium_cloud_cover'], nan=0.0)
    high_cloud = np.nan_to_num(src['high_cloud_cover'], nan=0.0)
    total_cloud = np.nan_to_num(src['total_cloud_cover'], nan=0.0) if 'total_cloud_cover' in src.dtype.names else np.maximum(low_cloud, np.maximum(medium_cloud, high_cloud))

    # Calcul thermodynamique du point de rosée (Td) et de la dépression (T - Td) via Magnus-Tetens
    # Détection 100% physique et totalement indépendante de toute variable de visibilité
    rh_safe = np.clip(humidity, 1.0, 100.0)
    alpha = (17.625 * temp) / (243.04 + temp) + np.log(rh_safe / 100.0)
    dew_point = (243.04 * alpha) / (17.625 - alpha)
    dew_point_spread = np.maximum(0.0, temp - dew_point)

    # Initialisation de la grille WMO (-1 par défaut pour hors domaine)
    wmo_grid = np.full((ny, nx), -1, dtype=np.int32)

    # ------------------------------------------------------------------
    # RÈGLE 3 : TEMPS SEC (appliquée par défaut sur tous les points valides)
    # ------------------------------------------------------------------
    dry_base_mask = valid_mask & (total_precip < 0.05)

    # 1. Ciel clair / Dégagé (0 octa) : ciel pur ou presque sans nuages (< 20% à tous les étages)
    clear_mask = dry_base_mask & (low_cloud < 20.0) & (medium_cloud < 20.0) & (high_cloud < 30.0)
    wmo_grid[clear_mask] = 0

    # 2. Ciel voilé (Code 4) : voile de cirrus / cirrostratus prédominant
    # Nébulosité haute significative (>= 50%) avec peu de nuages bas (< 15%) et moyens (< 15%)
    voile_mask = dry_base_mask & (wmo_grid == -1) & (high_cloud >= 50.0) & (low_cloud < 15.0) & (medium_cloud < 15.0)
    wmo_grid[voile_mask] = 4
    voile_mask = dry_base_mask & (wmo_grid == -1) & (high_cloud > low_cloud) & (high_cloud > medium_cloud) & (high_cloud >= 15.0) & (low_cloud < 5.0) & (medium_cloud < 5.0)
    wmo_grid[voile_mask] = 4

    # 3. Autres régimes de temps sec : selon nuages bas/moyens et nébulosité totale
    opaque_cloud = np.maximum(low_cloud, medium_cloud)
    wmo_grid[dry_base_mask & (wmo_grid == -1) & (opaque_cloud <= 30.0)] = 1  # Principalement dégagé / Peu nuageux
    wmo_grid[dry_base_mask & (wmo_grid == -1) & (opaque_cloud <= 70.0)] = 2  # Partiellement nuageux / Éclaircies
    wmo_grid[dry_base_mask & (wmo_grid == -1)] = 3                           # Couvert / Très nuageux

    # ------------------------------------------------------------------
    # 4. BROUILLARD (WMO 45 / 48) & BRUME (WMO 10) — Méthode Ventusky (HP2 10m AGL)
    # ------------------------------------------------------------------
    has_fog_field = 'fog_cloud_cover' in src.dtype.names
    if has_fog_field:
        raw_fog_cc = src['fog_cloud_cover']
        has_fog_cc_mask = ~np.isnan(raw_fog_cc)
        fc_clean = np.clip(np.nan_to_num(raw_fog_cc, nan=0.0), 0.0, 100.0)
        ventusky_fog = dry_base_mask & has_fog_cc_mask & (fc_clean >= 50.0)
        ventusky_mist = dry_base_mask & has_fog_cc_mask & (fc_clean >= 20.0) & (fc_clean < 50.0)
        fallback_scope = dry_base_mask & (~has_fog_cc_mask)
    else:
        ventusky_fog = np.zeros((ny, nx), dtype=bool)
        ventusky_mist = np.zeros((ny, nx), dtype=bool)
        fallback_scope = dry_base_mask

    # Repli thermodynamique uniquement si HP2 (fog_cloud_cover) est absent ou NaN
    # A) Quasi-saturation de surface : HR >= 96% et dépression T - Td <= 0.6°C
    fog_near_saturation = (humidity >= 96.0) & (dew_point_spread <= 0.6)
    # B) Eau liquide condensée en basse couche (nuages bas au sol) :
    #    Dans AROME, la présence de brouillard au sol s'accompagne d'une nébulosité basse marquée
    fog_condensation = (low_cloud >= 50.0) | ((humidity >= 98.0) & (low_cloud >= 30.0))
    # C) Brouillard de rayonnement (vent 0.5–2.8 m/s et rafales <= 5.5 m/s, ou calme < 0.5 m/s sous saturation extrême)
    fog_radiation = (
        (fog_near_saturation & fog_condensation & (wind_speed >= 0.5) & (wind_speed <= 2.8) & (gust_speed <= 5.5))
        | ((humidity >= 98.0) & (dew_point_spread <= 0.4) & (low_cloud >= 75.0) & (wind_speed < 0.5) & (gust_speed <= 4.0))
    )
    # D) Brouillard d'advection côtière / stratus au sol (vent <= 4.5 m/s et rafales <= 8.0 m/s)
    fog_advection = (humidity >= 97.5) & (dew_point_spread <= 0.4) & (low_cloud >= 85.0) & (wind_speed <= 4.5) & (gust_speed <= 8.0)

    fallback_fog = fallback_scope & (fog_radiation | fog_advection)

    # E) Brume (WMO 10) : radiative (nuages bas ou ciel clair très humide) et advection (hors brouillard établi)
    mist_near_saturation = (humidity >= 90.0) & (dew_point_spread <= 1.6)
    mist_condensation = (low_cloud >= 40.0) | ((humidity >= 93.0) & (dew_point_spread <= 1.1) & (low_cloud >= 20.0))
    mist_radiation = mist_near_saturation & mist_condensation & (wind_speed <= 3.0) & (gust_speed <= 6.0)
    mist_clear = (humidity >= 95.0) & (dew_point_spread <= 0.8) & (wind_speed <= 2.5) & (gust_speed <= 5.0)
    mist_advection = (humidity >= 95.0) & (dew_point_spread <= 0.8) & (low_cloud >= 80.0) & (wind_speed <= 5.0) & (gust_speed <= 8.5)

    fallback_mist = fallback_scope & (~fallback_fog) & (mist_radiation | mist_clear | mist_advection)

    fog_mask = ventusky_fog | fallback_fog
    mist_mask = ventusky_mist | fallback_mist
    wmo_grid[mist_mask] = 10

    # Affectation : Brouillard givrant (WMO 48 si T <= 0°C) vs Brouillard standard (WMO 45 si T > 0°C)
    wmo_grid[fog_mask & (temp <= 0.0)] = 48
    wmo_grid[fog_mask & (temp > 0.0)] = 45

    # Cohérence PoP / Ciel : éviter ciel bleu pur (WMO 0) ou peu nuageux sous fort risque d'averse
    if pop_2d is not None:
        pop_arr = np.nan_to_num(pop_2d, nan=0.0)
        high_pop_clear = dry_base_mask & (~fog_mask) & (~mist_mask) & (wmo_grid == 0) & (pop_arr >= 60.0)
        wmo_grid[high_pop_clear] = 2  # Partiellement nuageux / Risque d'averse
        very_high_pop_clear = dry_base_mask & (~fog_mask) & (~mist_mask) & ((wmo_grid == 0) | (wmo_grid == 1)) & (pop_arr >= 80.0)
        wmo_grid[very_high_pop_clear] = 3  # Couvert / Menace d'averse

    # ------------------------------------------------------------------
    # RÈGLE 2 : PRÉCIPITATIONS ACTIVES (Précipitation totale >= 0.05 mm/h)
    # ------------------------------------------------------------------
    precip_mask = valid_mask & (total_precip >= 0.05)

    denom = np.maximum(total_precip, 0.001)
    ratio_snow = snow_precip / denom
    ratio_graupel = graupel_precip / denom
    ratio_water = water_precip / denom

    # Caractère convectif de la précipitation dans AROME (1.3 km explicite)
    is_convective = (
        (graupel_precip > 0.0) |                       # Présence de graupel / microphysique convective ICE3
        ((gust_speed - wind_speed) >= 6.0) |           # Downdraft / front de rafales
        (gust_speed >= 11.0) |                         # Bourrasques fortes (>= 40 km/h)
        (total_cloud < 85.0)                           # Averses isolées avec éclaircies environnantes
    )

    # CAS A : Grésil & Neige roulée (> 30% du total)
    graupel_mask = precip_mask & (ratio_graupel > 0.30)
    wmo_grid[graupel_mask] = 77

    non_graupel = precip_mask & (~graupel_mask)

    # CAS B : Chutes de neige pure (> 50% de neige)
    snow_mask = non_graupel & (ratio_snow > 0.50)
    # Averses de neige (régime convectif) vs Chutes de neige continues
    wmo_grid[snow_mask & is_convective & (total_precip < 1.0)] = 85           # Averse de neige faible
    wmo_grid[snow_mask & is_convective & (total_precip >= 1.0)] = 86          # Averse de neige modérée / forte
    wmo_grid[snow_mask & (~is_convective) & (total_precip < 1.0)] = 71        # Neige continue faible
    wmo_grid[snow_mask & (~is_convective) & (total_precip >= 1.0) & (total_precip < 3.0)] = 73  # Neige continue modérée
    wmo_grid[snow_mask & (~is_convective) & (total_precip >= 3.0)] = 75       # Neige continue forte

    non_snow = non_graupel & (~snow_mask)

    # CAS C : Pluie et neige mêlées
    mix_mask = non_snow & (ratio_snow >= 0.20) & (ratio_water >= 0.20)
    wmo_grid[mix_mask & is_convective] = 83                                   # Averses de pluie et neige mêlées
    wmo_grid[mix_mask & (~is_convective) & (total_precip < 2.0)] = 68         # Pluie et neige mêlées continue faible
    wmo_grid[mix_mask & (~is_convective) & (total_precip >= 2.0)] = 69        # Pluie et neige mêlées continue forte

    non_mix = non_snow & (~mix_mask)

    # CAS D : Pluie verglaçante
    fz_mask = non_mix & (temp <= 0.0) & (ratio_water > 0.50)
    wmo_grid[fz_mask & (total_precip < 2.5)] = 66
    wmo_grid[fz_mask & (total_precip >= 2.5)] = 67

    # CAS E & F : Pluie liquide (non verglaçante)
    liquid_mask = non_mix & (~fz_mask)

    # Bruine (très faible précipitation sans convection)
    drizzle_mask = liquid_mask & (total_precip <= 0.30) & (~is_convective)
    wmo_grid[drizzle_mask] = 51

    liquid_rain = liquid_mask & (~drizzle_mask)

    # Averses de pluie liquide (régime convectif)
    conv_rain = liquid_rain & is_convective
    wmo_grid[conv_rain & (total_precip < 2.0)] = 80                           # Averse faible (🌦️)
    wmo_grid[conv_rain & (total_precip >= 2.0) & (total_precip < 6.0)] = 81   # Averse modérée
    wmo_grid[conv_rain & (total_precip >= 6.0)] = 82                          # Forte averse / grain

    # Pluie stratiforme continue (régime non convectif, ciel couvert)
    strat_rain = liquid_rain & (~is_convective)
    wmo_grid[strat_rain & (total_precip < 2.0)] = 61                          # Pluie faible continue (🌧️)
    wmo_grid[strat_rain & (total_precip >= 2.0) & (total_precip < 6.0)] = 63  # Pluie modérée continue
    wmo_grid[strat_rain & (total_precip >= 6.0)] = 65                         # Pluie forte continue

    # ------------------------------------------------------------------
    # RÈGLE 1 : ORAGES & FOUDRE (Conditionnés à précip active & PoP crédible)
    # ------------------------------------------------------------------
    has_storm_precip = (total_precip >= 0.10) & ((pop_2d is None) | (np.nan_to_num(pop_2d, nan=0.0) >= 35.0) if pop_2d is not None else True)
    is_warm_hail = (graupel_precip >= 0.25) & (temp > 3.0) & (total_precip >= 0.20)
    storm_mask = valid_mask & has_storm_precip & ((thunderstorm_prob_grid >= 50.0) | is_warm_hail)
    wmo_grid[storm_mask] = 95
    hail_mask = storm_mask & (graupel_precip >= 0.15) & (temp > 2.0)
    wmo_grid[hail_mask] = 96
    severe_hail_mask = hail_mask & ((graupel_precip >= 0.4) | (total_precip >= 10.0) | (gust_speed >= 25.0))
    wmo_grid[severe_hail_mask] = 99

    # Points hors domaine (NaNs)
    wmo_grid[~valid_mask] = -1

    return wmo_grid, thunderstorm_prob_grid


def compute_apparent_temperature(temp_celsius, humidity_percent, wind_speed_ms):
    """
    Calcule la température ressentie (°C) selon la formule standard universelle de Steadman / BOM.
    Combine l'effet de l'humidité (lourdeur / humidex) et du vent (refroidissement éolien).
    Sécurisé contre les overflows exponentiels sur points masqués ou hors domaine.
    """
    t_safe = np.clip(temp_celsius, -80.0, 60.0)
    denom = np.maximum(237.7 + t_safe, 1.0)
    factor = np.clip((17.27 * t_safe) / denom, -50.0, 50.0)
    e = (np.clip(humidity_percent, 0.0, 100.0) / 100.0) * 6.105 * np.exp(factor)
    return temp_celsius + 0.33 * e - 0.70 * np.maximum(0.0, wind_speed_ms) - 4.00


# Structure de données finale pour l'export API / application (STRICTEMENT IMMUTABLE)
FINAL_WEATHER_POINT_DTYPE = np.dtype([
    # Coordonnées géographiques du point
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
    ('wind_speed', 'f4'),           # Vitesse scalaire du vent (m/s ou km/h)
    ('wind_direction', 'f4'),       # Direction d'où vient le vent (0-360°)

    # Rafales de vent (Gusts)
    ('wind_gust_speed', 'f4'),      # Vitesse maximale des rafales (m/s ou km/h)

    # Précipitations et nuages
    ('total_precipitation', 'f4'),        # Précipitations cumulées totales recalibrées par épisode (mm ou kg/m²)
    ('precipitation_q90', 'f4'),          # Précipitation Q90 (90e centile de l'ensemble sur le point p)
    ('precipitation_cond', 'f4'),         # Précipitation conditionnelle (médiane des membres pluvieux sur le point p)
    ('snow_precipitation', 'f4'),         # Précipitations de neige (mm ou kg/m²)
    ('low_cloud_cover', 'f4'),      # Nébulosité basse (0-100%)
    ('medium_cloud_cover', 'f4'),   # Nébulosité moyenne (0-100%)
    ('high_cloud_cover', 'f4'),     # Nébulosité haute (0-100%)
    ('total_cloud_cover', 'f4'),    # Nébulosité totale (0-100%)
])


def parse_and_save_arome(
    raw_dir: str = "data/arome/raw",
    base_output_dir: str = "data/arome",
    pearo_dir: Optional[str] = None,
    save_to_disk: bool = True
):
    """Exécute le parsing complet d'AROME Déterministe et enregistre le résultat dans data/arome/<runtime>/."""
    member_0, meta = load_arome_data(raw_dir)

    # ==============================================================================
    # CONTRÔLE DE RIGUEUR PHYSIQUE & VÉRIFICATION DES VARIABLES (Règle #3 ai_rules.md)
    # ==============================================================================
    required_core_vars = ['temperature', 'relative_humidity', 'pressure', 'wind_speed', 'total_precipitation', 'total_cloud_cover']
    missing_core = [v for v in required_core_vars if v not in member_0.dtype.names or np.all(np.isnan(member_0[v]))]
    if missing_core:
        raise RuntimeError(f"❌ Erreur critique : Variables physiques vitales manquantes dans AROME : {missing_core}\n👉 Lancez 'python src/download_scripts/download_arome.py' pour télécharger les données complètes.")

    optional_vars = {
        'graupel_precipitation': "Détection explicite du grésil/grêle (Codes WMO 77, 96, 99)",
        'fog_cloud_cover': "Détection directe du brouillard à 10m AGL (Paquet HP2 — méthode Ventusky)",
    }
    missing_optional = {k: desc for k, desc in optional_vars.items() if k not in member_0.dtype.names or np.all(np.isnan(member_0[k]))}
    if missing_optional:
        print("\n" + "=" * 88, file=sys.stderr)
        print("⚠️⚠️⚠️  AVERTISSEMENT : VARIABLES PHYSIQUES COMPLÉMENTAIRES ABSENTES  ⚠️⚠️⚠️", file=sys.stderr)
        print("-" * 88, file=sys.stderr)
        print("Les variables physiques suivantes sont absentes des données GRIB chargées :", file=sys.stderr)
        for k, desc in missing_optional.items():
            print(f"  • {k:<22} : {desc}", file=sys.stderr)
        print("=" * 88 + "\n", file=sys.stderr)

    # Détermination du nom du run <runtime>
    valid_times_list = []
    if 'valid_times' in meta and meta['valid_times']:
        for vt in meta['valid_times']:
            vt_str = str(vt).split('.')[0].replace('T', ' ')
            valid_times_list.append(vt_str)

    runtime_str = None
    if valid_times_list:
        try:
            dt_0 = datetime.fromisoformat(valid_times_list[0])
            runtime_str = dt_0.strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            runtime_str = valid_times_list[0].replace(' ', 'T')
    if not runtime_str:
        runtime_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:00:00Z")

    # Allocation de la matrice finale [lat, lon, step]
    n_steps, n_lat, n_lon = member_0.shape
    final_data = np.zeros((n_lat, n_lon, n_steps), dtype=FINAL_WEATHER_POINT_DTYPE)

    print(f"\nCalcul du moteur Spatio-Temporel d'Orage & de Précipitation AROME ({n_steps} pas)...", flush=True)
    all_storm_prob_3d = compute_spatio_temporal_thunderstorm_prob(member_0)
    all_pop_3d, all_q90_precip_3d, all_cond_precip_3d, all_nominal_precip_3d = compute_spatio_temporal_pop(
        member_0,
        pearo_dir=pearo_dir,
        runtime_str=runtime_str,
        raw_dir=raw_dir,
        return_max_precip=True,
        return_nominal_precip=True,
        return_cond_precip=True
    )

    print(f"Calcul vectorisé WMO & assemblage de la matrice finale...", flush=True)
    for step_idx in range(n_steps):
        step_data = member_0[step_idx]
        step_storm_prob = all_storm_prob_3d[step_idx]
        step_pop = all_pop_3d[step_idx]
        step_nominal_precip = all_nominal_precip_3d[step_idx]

        target = final_data[:, :, step_idx]

        if HAS_NUMBA:
            graupel_val = step_data['graupel_precipitation'] if 'graupel_precipitation' in step_data.dtype.names else None
            snow_val = step_data['snow_precipitation'] if 'snow_precipitation' in step_data.dtype.names else None
            total_c_val = step_data['total_cloud_cover'] if 'total_cloud_cover' in step_data.dtype.names else None
            fog_c_val = step_data['fog_cloud_cover'] if 'fog_cloud_cover' in step_data.dtype.names else None

            assemble_arome_step_direct_numba(
                step_data['latitude'], step_data['longitude'],
                step_data['temperature'], step_data['relative_humidity'],
                step_data['pressure'], step_data['wind_speed'],
                step_data['wind_direction'], step_data['wind_gust_speed'],
                step_data['low_cloud_cover'], step_data['medium_cloud_cover'],
                step_data['high_cloud_cover'], total_c_val,
                step_data['total_precipitation'], snow_val, graupel_val,
                step_storm_prob, step_pop, step_nominal_precip,
                all_q90_precip_3d[step_idx], all_cond_precip_3d[step_idx],
                target['valid_point'], target['latitude'], target['longitude'],
                target['wmo_int'], target['probability_of_thunderstorm'], target['probability_of_precip'],
                target['temperature'], target['apparent_temperature'], target['relative_humidity'],
                target['pressure'], target['wind_speed'], target['wind_direction'],
                target['wind_gust_speed'], target['total_precipitation'],
                target['precipitation_q90'], target['precipitation_cond'],
                target['snow_precipitation'], target['low_cloud_cover'], target['medium_cloud_cover'],
                target['high_cloud_cover'], target['total_cloud_cover'],
                fog_c_val
            )
        else:
            wmo_grid, storm_prob_grid = set_wmo(
                step_data,
                thunderstorm_prob_2d=step_storm_prob,
                pop_2d=step_pop,
                nominal_precip_2d=step_nominal_precip
            )
            apparent_t = compute_apparent_temperature(step_data['temperature'], step_data['relative_humidity'], step_data['wind_speed'])
            scaled_tp = np.where(step_nominal_precip > 2.0, round_half_up(step_nominal_precip), step_nominal_precip)
            det_tot_p = np.maximum(0.0, np.nan_to_num(step_data['total_precipitation'], nan=0.0))
            det_snow_p = np.maximum(0.0, np.nan_to_num(step_data['snow_precipitation'], nan=0.0))
            raw_snow = np.where(
                det_tot_p >= 0.05,
                step_nominal_precip * (det_snow_p / np.maximum(det_tot_p, 0.001)),
                np.where(step_data['temperature'] <= 0.0, step_nominal_precip, 0.0)
            )
            scaled_snow = np.where(raw_snow > 2.0, round_half_up(raw_snow), raw_snow)

            t_val = step_data['temperature']
            target['valid_point'] = (~np.isnan(t_val)) & (t_val > -60.0) & (t_val < 65.0)
            target['latitude'] = step_data['latitude']
            target['longitude'] = step_data['longitude']
            target['wmo_int'] = wmo_grid
            target['probability_of_thunderstorm'] = storm_prob_grid
            target['temperature'] = t_val
            target['apparent_temperature'] = apparent_t
            target['relative_humidity'] = step_data['relative_humidity']
            target['pressure'] = step_data['pressure']
            target['wind_speed'] = step_data['wind_speed']
            target['wind_direction'] = step_data['wind_direction']
            target['wind_gust_speed'] = step_data['wind_gust_speed']
            target['total_precipitation'] = scaled_tp
            q90_p = all_q90_precip_3d[step_idx]
            target['precipitation_q90'] = np.where(q90_p > 2.0, round_half_up(q90_p), q90_p)
            cond_p = all_cond_precip_3d[step_idx]
            target['precipitation_cond'] = np.where(cond_p > 2.0, round_half_up(cond_p), cond_p)
            target['probability_of_precip'] = step_pop
            target['snow_precipitation'] = scaled_snow
            target['low_cloud_cover'] = step_data['low_cloud_cover']
            target['medium_cloud_cover'] = step_data['medium_cloud_cover']
            target['high_cloud_cover'] = step_data['high_cloud_cover']
            target['total_cloud_cover'] = step_data['total_cloud_cover']

        if step_idx % 5 == 0 or step_idx == n_steps - 1:
            vt_info = f" ({meta['valid_times'][step_idx]})" if 'valid_times' in meta and step_idx < len(meta['valid_times']) and meta['valid_times'][step_idx] else ""
            print(f"  [Pas {step_idx+1:02d}/{n_steps:02d}] Échéance H+{step_idx:02d}{vt_info} : WMO ✓, Orage ✓, PoP ✓", flush=True)

    metadata_dict = {
        "model": "arome",
        "runtime": runtime_str,
        "n_steps": int(n_steps),
        "spatial_shape": [int(n_lat), int(n_lon)],
        "steps": [int(s) for s in range(n_steps)],
        "valid_times": valid_times_list,
        "pop_engine": "hybrid_ensemble_and_continuous_spatiotemporal"
    }

    if save_to_disk:
        run_dir = Path(base_output_dir) / runtime_str
        run_dir.mkdir(parents=True, exist_ok=True)
        run_npy = run_dir / "arome_final.npy"
        run_meta = run_dir / "arome_metadata.json"
        print(f"\nSauvegarde du run AROME dans {run_npy}...", flush=True)
        np.save(run_npy, final_data)
        with open(run_meta, "w", encoding="utf-8") as f:
            json.dump(metadata_dict, f, indent=2, ensure_ascii=False)
        print(f"✓ Run AROME [{runtime_str}] finalisé avec succès -> {run_npy} (Dimensions : {final_data.shape})")
        print(f"✓ Métadonnées exportées -> {run_meta}")
    else:
        print(f"✓ Run AROME [{runtime_str}] finalisé 100% en RAM processus (Dimensions : {final_data.shape}, 0 fichier temporaire écrit)")

    return final_data, metadata_dict


def parse_arome_full(grib_path: Optional[Any] = None, arome_dir: Optional[Any] = None, pearo_dir: Optional[str] = None, save_to_disk: bool = True):
    """Fonction standardisée appelée par le pipeline TheMeteo."""
    raw_dir = "data/arome/raw"
    base_out = "data/arome" if arome_dir is None else str(arome_dir)
    if arome_dir is not None:
        raw_p = Path(arome_dir) / "raw"
        if raw_p.exists():
            raw_dir = str(raw_p)
            if pearo_dir is None and (raw_p / "pearo").exists():
                pearo_dir = str(raw_p / "pearo")
    return parse_and_save_arome(raw_dir=raw_dir, base_output_dir=base_out, pearo_dir=pearo_dir, save_to_disk=save_to_disk)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Parseur AROME Déterministe + PE-AROME Ensemble")
    parser.add_argument("--raw-dir", default="data/arome/raw", help="Dossier contenant les GRIB bruts déterministes")
    parser.add_argument("--output-dir", default="data/arome", help="Dossier de sortie racine")
    parser.add_argument("--pearo-dir", default=None, help="Dossier optionnel contenant les slices d'ensemble PE-AROME")
    args = parser.parse_args()

    parse_and_save_arome(raw_dir=args.raw_dir, base_output_dir=args.output_dir, pearo_dir=args.pearo_dir)

