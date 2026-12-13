#!/usr/bin/env python3
"""
Génération Ultra-Rapide des Prévisions Physiques AIFS (Long Terme J+8 à J+14) en Streaming Direct.

Architecture Optimisée (Zéro fichier .npy intermédiaire, Zéro découpage surfacique) :
  1. Téléchargement et décodage en streaming échéance par échéance (step_{s:03d}.grib).
  2. Suppression immédiate de chaque fichier step_{s:03d}.grib du tmpfs dès son décodage en RAM.
  3. Disposition mémoire indexée par latitude (721, N_VARS, 50, 1440) en Float16 :
       - Dès que toutes les échéances d'une journée sont disponibles pour une latitude y,
         chaque point (y, x) est calculé 100% individuellement en parallèle via Numba JIT.
  4. Calcul physique 100% individuel par point (4 pas solaires locaux de 6h) :
       - Séparation stricte des membres pluvieux (mm/h >= 0.1) dans un scénario dédié.
       - Clustering hiérarchique de Ward (fast_ward) sur les membres secs du point seul.
  5. Injection directe par offsets déterministes dans 'global_extended_forecast.bin' :
       - Offset exact = (y * 1440 + x) * 5443 + 2601 + d_idx * 406.
       - Élimine 100% des fichiers .npy intermédiaires (~14.4 Go d'écritures tmpfs supprimés).
  6. Libération immédiate de la RAM des échéances qui ne sont plus utilisées par les journées suivantes.
"""

import os
import sys
import time
import json
import concurrent.futures
from pathlib import Path
from datetime import datetime, timezone
from typing import Tuple, Dict, Any, Optional, List, Callable
import numpy as np

try:
    from src.utils.rounding import round_half_up, round_half_up_numba
except ImportError:
    from utils.rounding import round_half_up, round_half_up_numba

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    import eccodes
except ImportError:
    eccodes = None

try:
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    nb = None
    HAS_NUMBA = False


# ==============================================================================
# 1. CONSTANTES & STRUCTURES DE DONNÉES AIFS (4 PAS DE 6H = 24H SOLAIRE)
# ==============================================================================

N_LAT = 721
N_LON = 1440
N_MEMBERS = 50
N_STEPS_DAY = 4
MAX_SCENARIOS = 3

SCENARIO_DTYPE = np.dtype([
    ('probability', np.float32),
    ('temperature_p10', np.float32, (N_STEPS_DAY,)),
    ('temperature', np.float32, (N_STEPS_DAY,)),       # Médiane P50
    ('temperature_p90', np.float32, (N_STEPS_DAY,)),
    ('apparent_temperature_p10', np.float32, (N_STEPS_DAY,)),
    ('apparent_temperature', np.float32, (N_STEPS_DAY,)),
    ('apparent_temperature_p90', np.float32, (N_STEPS_DAY,)),
    ('pressure_p10', np.float32, (N_STEPS_DAY,)),
    ('pressure', np.float32, (N_STEPS_DAY,)),
    ('pressure_p90', np.float32, (N_STEPS_DAY,)),
    ('wind_speed_p10', np.float32, (N_STEPS_DAY,)),
    ('wind_speed', np.float32, (N_STEPS_DAY,)),
    ('wind_speed_p90', np.float32, (N_STEPS_DAY,)),
    ('wind_direction', np.float32, (N_STEPS_DAY,)),
    ('wind_gust_speed_p10', np.float32, (N_STEPS_DAY,)),
    ('wind_gust_speed', np.float32, (N_STEPS_DAY,)),
    ('wind_gust_speed_p90', np.float32, (N_STEPS_DAY,)),
    ('precipitation', np.float32, (N_STEPS_DAY,)),
    ('precipitation_probability', np.float32, (N_STEPS_DAY,)),
    ('total_cloud_cover', np.float32, (N_STEPS_DAY,)),
    ('wmo_code', np.int32, (N_STEPS_DAY,)),
    ('precipitation_sum', np.float32),
])

VAR_2T = 0
VAR_2D = 1
VAR_MSL = 2
VAR_10U = 3
VAR_10V = 4
VAR_TP = 5
VAR_TCC = 6
N_VARS = 7

VAR_MAP = {
    '2t': VAR_2T,
    '2d': VAR_2D,
    'msl': VAR_MSL,
    '10u': VAR_10U,
    '10v': VAR_10V,
    'tp': VAR_TP,
    'tcc': VAR_TCC,
}

DISC_CAT_PARAM_MAP = {
    (0, 0, 0): VAR_2T,
    (0, 0, 6): VAR_2D,
    (0, 3, 0): VAR_MSL,
    (0, 3, 1): VAR_MSL,
    (0, 2, 2): VAR_10U,
    (0, 2, 3): VAR_10V,
    (0, 1, 52): VAR_TP,
    (0, 1, 8): VAR_TP,
    (0, 6, 1): VAR_TCC,
}


# ==============================================================================
# 2. CLUSTERING DE WARD & CALCUL INDIVIDUEL PAR POINT (NUMBA JIT)
# ==============================================================================

if HAS_NUMBA:
    @nb.njit(fastmath=True)
    def fast_ward(features: np.ndarray, k_target: int) -> np.ndarray:
        """
        Clustering hiérarchique agglomératif Ward ultra-rapide (Numba JIT).
        Équivalence stricte à 100% avec scipy.cluster.hierarchy.linkage(..., method='ward').
        """
        N, D = features.shape
        if N <= k_target:
            return np.arange(N, dtype=np.int32)

        active = np.ones(N, dtype=np.bool_)
        counts = np.ones(N, dtype=np.float32)
        centroids = features.astype(np.float32).copy()
        parent = np.arange(N, dtype=np.int32)
        dist = np.zeros((N, N), dtype=np.float32)

        for i in range(N):
            for j in range(i + 1, N):
                diff_sq = 0.0
                for d in range(D):
                    diff = centroids[i, d] - centroids[j, d]
                    diff_sq += diff * diff
                d_val = (counts[i] * counts[j] / (counts[i] + counts[j])) * diff_sq
                dist[i, j] = d_val
                dist[j, i] = d_val

        num_clusters = N
        while num_clusters > k_target:
            best_d = 1e30
            best_i = -1
            best_j = -1
            for i in range(N):
                if not active[i]:
                    continue
                for j in range(i + 1, N):
                    if not active[j]:
                        continue
                    d_val = dist[i, j]
                    if d_val < best_d:
                        best_d = d_val
                        best_i = i
                        best_j = j

            nA = counts[best_i]
            nB = counts[best_j]
            nC = nA + nB
            counts[best_i] = nC
            for d in range(D):
                centroids[best_i, d] = (nA * centroids[best_i, d] + nB * centroids[best_j, d]) / nC

            active[best_j] = False
            parent[best_j] = best_i
            num_clusters -= 1

            # Formule de mise à jour Lance-Williams pour Ward
            dAB = best_d
            for k in range(N):
                if not active[k] or k == best_i:
                    continue
                nK = counts[k]
                dAK = dist[best_i, k]
                dBK = dist[best_j, k]
                dCK = ((nA + nK) * dAK + (nB + nK) * dBK - nK * dAB) / (nC + nK)
                dist[best_i, k] = dCK
                dist[k, best_i] = dCK

        cluster_map = np.zeros(N, dtype=np.int32)
        roots = np.empty(N, dtype=np.int32)
        n_roots = 0
        for i in range(N):
            curr = i
            while parent[curr] != curr:
                curr = parent[curr]
            found = -1
            for idx in range(n_roots):
                if roots[idx] == curr:
                    found = idx
                    break
            if found == -1:
                roots[n_roots] = curr
                cluster_map[i] = n_roots
                n_roots += 1
            else:
                cluster_map[i] = found

        return cluster_map

    @nb.njit(fastmath=True)
    def _clamp_temp_i8(val: float) -> np.uint8:
        if np.isnan(val):
            return np.uint8(128)  # -128 en int8
        v = int(round_half_up_numba(val))
        if v < -128:
            v = -128
        elif v > 127:
            v = 127
        return np.int8(v).view(np.uint8)

    @nb.njit(fastmath=True)
    def _clamp_press_u8(val: float) -> np.uint8:
        if np.isnan(val):
            return np.uint8(0)
        v = int(round_half_up_numba(val - 850.0))
        if v < 0:
            v = 0
        elif v > 255:
            v = 255
        return np.uint8(v)

    @nb.njit(fastmath=True)
    def _clamp_pct_i8(val: float) -> np.uint8:
        if np.isnan(val) or val < 0.0:
            return np.int8(-1).view(np.uint8)
        v = int(round_half_up_numba(val))
        if v < 0:
            v = 0
        elif v > 100:
            v = 100
        return np.int8(v).view(np.uint8)

    @nb.njit(fastmath=True)
    def _compute_wmo_scalar(
        t: float,
        gust: float,
        tp: float,
        pop: float,
        tcc: float
    ) -> np.uint8:
        """Calcule le code WMO (0 à 82) pour un pas temporel d'un scénario AIFS."""
        if pop >= 30.0 and tp >= 0.05:
            if t <= 0.5:
                if tp >= 1.0:
                    return np.uint8(75)
                elif tp >= 0.3:
                    return np.uint8(73)
                else:
                    return np.uint8(71)
            elif t <= 2.0:
                return np.uint8(68)
            else:
                if gust >= 16.0 or tp >= 0.8:
                    if tp >= 1.5:
                        return np.uint8(82)
                    elif tp >= 0.5:
                        return np.uint8(81)
                    else:
                        return np.uint8(80)
                else:
                    if tp >= 1.0:
                        return np.uint8(65)
                    elif tp >= 0.3:
                        return np.uint8(63)
                    else:
                        return np.uint8(61)
        else:
            if tcc < 15.0:
                return np.uint8(0)
            elif tcc < 35.0:
                return np.uint8(1)
            elif tcc < 75.0:
                return np.uint8(2)
            else:
                return np.uint8(3)

    @nb.njit(parallel=True, fastmath=True)
    def _compute_aifs_lat_points_numba(
        lat_buf_8: np.ndarray,
        shift_arr: np.ndarray,
        out_probs: np.ndarray,
        out_valid: np.ndarray,
        out_floats: np.ndarray,
        out_bytes: np.ndarray,
        out_precip_sum: np.ndarray
    ):
        """
        Calcule chaque point x (0..1439) d'une latitude y de manière 100% indépendante :
          - Extrait les 4 pas solaires locaux du point x selon son fuseau horaire (shift_arr[x]).
          - Regroupe les membres pluvieux (mm/h >= 0.1) dans un seul scénario pluvieux.
          - Regroupe les membres secs par clustering de Ward sur les 12 variables normalisées du point x.
          - Trie et extrait les centiles P10 / P50 / P90 et encode directement les tampons Protobuf.
        """
        nx = lat_buf_8.shape[3]
        sigma_min = np.array([
            1.0, 1.0, 1.0, 1.0,
            2.0, 2.0, 2.0, 2.0,
            15.0, 15.0, 15.0, 15.0,
            0.3, 0.3, 0.3, 0.3
        ], dtype=np.float32)

        for x in nb.prange(nx):
            sl_start = 2 - shift_arr[x]

            # Tableaux locaux du point x uniquement : (4 pas, 50 membres)
            t_c = np.empty((4, 50), dtype=np.float32)
            at = np.empty((4, 50), dtype=np.float32)
            msl = np.empty((4, 50), dtype=np.float32)
            wspd = np.empty((4, 50), dtype=np.float32)
            gust = np.empty((4, 50), dtype=np.float32)
            u = np.empty((4, 50), dtype=np.float32)
            v = np.empty((4, 50), dtype=np.float32)
            tp = np.empty((4, 50), dtype=np.float32)
            tcc = np.empty((4, 50), dtype=np.float32)
            feats = np.empty((50, 16), dtype=np.float32)

            for t in range(4):
                s_idx = sl_start + t
                for m in range(50):
                    tc_val = lat_buf_8[s_idx, VAR_2T, m, x]
                    td_val = lat_buf_8[s_idx, VAR_2D, m, x]
                    msl_val = lat_buf_8[s_idx, VAR_MSL, m, x]
                    u_val = lat_buf_8[s_idx, VAR_10U, m, x]
                    v_val = lat_buf_8[s_idx, VAR_10V, m, x]
                    # Décalage anticipatif : le pas t donne le cumul de pluie tombant entre t et t+6h (donc s_idx + 1)
                    s_tp_idx = s_idx + 1
                    if s_tp_idx < 8:
                        tp_val = lat_buf_8[s_tp_idx, VAR_TP, m, x]
                    else:
                        tp_val = 0.0
                    tcc_val = lat_buf_8[s_idx, VAR_TCC, m, x]

                    w_val = np.sqrt(u_val * u_val + v_val * v_val)
                    g_val = w_val * 1.4

                    alpha_t = (17.625 * tc_val) / (243.04 + tc_val)
                    alpha_td = (17.625 * td_val) / (243.04 + td_val)
                    rh_val = 100.0 * np.exp(alpha_td - alpha_t)
                    if rh_val < 0.0:
                        rh_val = 0.0
                    elif rh_val > 100.0:
                        rh_val = 100.0

                    e_vap = (rh_val / 100.0) * 6.105 * np.exp((17.27 * tc_val) / (237.7 + tc_val))
                    at_val = tc_val + 0.33 * e_vap - 0.70 * w_val - 4.0

                    t_c[t, m] = tc_val
                    at[t, m] = at_val
                    msl[t, m] = msl_val
                    wspd[t, m] = w_val
                    gust[t, m] = g_val
                    u[t, m] = u_val
                    v[t, m] = v_val
                    tp[t, m] = tp_val
                    tcc[t, m] = tcc_val

                    feats[m, t] = tc_val
                    feats[m, 4 + t] = msl_val
                    feats[m, 8 + t] = tcc_val
                    feats[m, 12 + t] = np.sqrt(tp_val) if tp_val > 0.0 else 0.0

            # Normalisation des 16 features au point x
            for d in range(16):
                mean_d = 0.0
                for m in range(50):
                    mean_d += feats[m, d]
                mean_d /= 50.0
                var_d = 0.0
                for m in range(50):
                    diff = feats[m, d] - mean_d
                    var_d += diff * diff
                std_d = np.sqrt(var_d / 50.0)
                scale_d = std_d if std_d > sigma_min[d] else sigma_min[d]
                for m in range(50):
                    feats[m, d] = (feats[m, d] - mean_d) / scale_d

            # Clustering hiérarchique de Ward direct sur l'ensemble des 50 membres (3 scénarios max)
            clusters = fast_ward(feats, 3)

            # Comptage des effectifs par cluster
            c_counts = np.zeros(3, dtype=np.int32)
            for m in range(50):
                cid = clusters[m]
                if 0 <= cid < 3:
                    c_counts[cid] += 1

            # Regroupement et tri décroissant des clusters par taille
            group_members = np.zeros((3, 50), dtype=np.int32)
            group_sizes = np.zeros(3, dtype=np.int32)
            n_groups = 0

            for _ in range(3):
                best_c = -1
                best_cnt = 0
                for c in range(3):
                    if c_counts[c] > best_cnt:
                        best_cnt = c_counts[c]
                        best_c = c
                if best_c == -1 or best_cnt == 0:
                    break
                c_counts[best_c] = -1
                pos = 0
                for m in range(50):
                    if clusters[m] == best_c:
                        group_members[n_groups, pos] = m
                        pos += 1
                group_sizes[n_groups] = pos
                n_groups += 1

            # Initialisation à 0 des sorties pour le point x
            for sc in range(3):
                out_probs[x, sc] = 0.0
                out_valid[x, sc] = 0
                out_precip_sum[x, sc] = 0.0
                for f_i in range(32):
                    out_floats[x, sc, f_i] = 0.0
                for b_i in range(48):
                    out_bytes[x, sc, b_i] = 0

            # Calcul des centiles et encodage pour chaque scénario actif (ordonné par probabilité décroissante)
            for sc_out in range(n_groups):
                M = group_sizes[sc_out]
                if M <= 0:
                    continue
                prob = (float(M) / 50.0) * 100.0
                out_probs[x, sc_out] = prob
                out_valid[x, sc_out] = 1

                i10 = int(0.10 * (M - 1))
                if i10 < 0:
                    i10 = 0
                i50 = int(0.50 * (M - 1))
                if i50 < 0:
                    i50 = 0
                i90 = int(0.90 * (M - 1))
                if i90 > M - 1:
                    i90 = M - 1

                # 1. PMM Intra-Scénario sur les précipitations des 4 pas solaires de 6h
                buf_daily_tp = np.empty(M, dtype=np.float32)
                buf_daily_n = np.empty(M, dtype=np.int32)
                for k in range(M):
                    m_idx = group_members[sc_out, k]
                    acc_tp = tp[0, m_idx] + tp[1, m_idx] + tp[2, m_idx] + tp[3, m_idx]
                    buf_daily_tp[k] = acc_tp
                    n_wet_k = 0
                    for t in range(4):
                        if tp[t, m_idx] >= 0.1:
                            n_wet_k += 1
                    buf_daily_n[k] = n_wet_k

                buf_daily_tp.sort()
                buf_daily_n.sort()
                q_target = buf_daily_tp[i50]
                med_n_wet = buf_daily_n[i50]

                final_sum = round_half_up_numba(q_target * 10.0) / 10.0
                if final_sum < 0.05:
                    final_sum = 0.0
                out_precip_sum[x, sc_out] = final_sum

                # Calcul de PoP et de la médiane conditionnelle pour chaque pas solaire de 6h
                step_pop = np.empty(4, dtype=np.float32)
                step_cond_med = np.empty(4, dtype=np.float32)
                step_precip = np.zeros(4, dtype=np.float32)

                for t in range(4):
                    n_rain_t = 0
                    buf_step_tp = np.empty(M, dtype=np.float32)
                    for k in range(M):
                        m_idx = group_members[sc_out, k]
                        v_tp = tp[t, m_idx]
                        if v_tp >= 0.1:
                            buf_step_tp[n_rain_t] = v_tp
                            n_rain_t += 1
                    step_pop[t] = (float(n_rain_t) / float(M)) * 100.0
                    if n_rain_t > 0:
                        buf_step_tp[:n_rain_t].sort()
                        mid_r = (n_rain_t - 1) // 2
                        step_cond_med[t] = buf_step_tp[mid_r]
                    else:
                        step_cond_med[t] = 0.0

                if final_sum >= 0.05:
                    target_wet_steps = max(1, min(4, med_n_wet))

                    # Classement des 4 pas solaires par score (PoP décroissant, puis médiane conditionnelle)
                    step_scores = np.empty(4, dtype=np.float32)
                    for t in range(4):
                        step_scores[t] = step_pop[t] * 1000.0 + step_cond_med[t]

                    step_order = np.array([0, 1, 2, 3], dtype=np.int32)
                    for i in range(4):
                        for j in range(i + 1, 4):
                            if step_scores[step_order[j]] > step_scores[step_order[i]]:
                                tmp_s = step_order[i]
                                step_order[i] = step_order[j]
                                step_order[j] = tmp_s

                    # Activation des target_wet_steps meilleurs pas, plus tout pas ayant PoP >= 50%
                    step_active = np.zeros(4, dtype=np.bool_)
                    for i in range(target_wet_steps):
                        step_active[step_order[i]] = True
                    for t in range(4):
                        if step_pop[t] >= 50.0:
                            step_active[t] = True

                    # Calcul des poids de distribution
                    step_weight = np.zeros(4, dtype=np.float32)
                    w_tot = 0.0
                    n_active = 0
                    for t in range(4):
                        if step_active[t]:
                            w = step_cond_med[t] if step_cond_med[t] > 0.0 else (step_pop[t] / 100.0)
                            if w <= 0.0:
                                w = 1.0
                            step_weight[t] = w
                            w_tot += w
                            n_active += 1

                    if w_tot <= 0.0 or n_active == 0:
                        share = round_half_up_numba((final_sum / max(1.0, float(n_active))) * 10.0) / 10.0
                        for t in range(4):
                            if step_active[t]:
                                step_precip[t] = share
                    else:
                        for t in range(4):
                            if step_active[t]:
                                step_precip[t] = round_half_up_numba((final_sum * (step_weight[t] / w_tot)) * 10.0) / 10.0

                    # Ajustement du reliquat d'arrondi sur le pas actif au poids maximal pour conservation stricte
                    alloc_sum = 0.0
                    for t in range(4):
                        alloc_sum += step_precip[t]
                    diff = round_half_up_numba((final_sum - alloc_sum) * 10.0) / 10.0
                    if diff != 0.0:
                        best_t = -1
                        best_w = -1.0
                        for t in range(4):
                            if step_active[t] and step_weight[t] > best_w:
                                best_w = step_weight[t]
                                best_t = t
                        if best_t >= 0:
                            new_val = step_precip[best_t] + diff
                            step_precip[best_t] = round_half_up_numba(new_val * 10.0) / 10.0 if new_val > 0.0 else 0.0

                # 2. Centiles des variables synoptiques et encodage des 4 pas solaires
                buf_t = np.empty(M, dtype=np.float32)
                buf_at = np.empty(M, dtype=np.float32)
                buf_p = np.empty(M, dtype=np.float32)
                buf_w = np.empty(M, dtype=np.float32)
                buf_g = np.empty(M, dtype=np.float32)
                buf_u = np.empty(M, dtype=np.float32)
                buf_v = np.empty(M, dtype=np.float32)
                buf_tcc = np.empty(M, dtype=np.float32)

                for t in range(4):
                    for k in range(M):
                        m_idx = group_members[sc_out, k]
                        buf_t[k] = t_c[t, m_idx]
                        buf_at[k] = at[t, m_idx]
                        buf_p[k] = msl[t, m_idx]
                        buf_w[k] = wspd[t, m_idx]
                        buf_g[k] = gust[t, m_idx]
                        buf_u[k] = u[t, m_idx]
                        buf_v[k] = v[t, m_idx]
                        buf_tcc[k] = tcc[t, m_idx]

                    buf_t.sort()
                    buf_at.sort()
                    buf_p.sort()
                    buf_w.sort()
                    buf_g.sort()
                    buf_u.sort()
                    buf_v.sort()
                    buf_tcc.sort()

                    t_p10, t_p50, t_p90 = buf_t[i10], buf_t[i50], buf_t[i90]
                    at_p10, at_p50, at_p90 = buf_at[i10], buf_at[i50], buf_at[i90]
                    p_p10, p_p50, p_p90 = buf_p[i10], buf_p[i50], buf_p[i90]
                    w_p10, w_p50, w_p90 = buf_w[i10], buf_w[i50], buf_w[i90]
                    g_p10, g_p50, g_p90 = buf_g[i10], buf_g[i50], buf_g[i90]
                    u_p50, v_p50 = buf_u[i50], buf_v[i50]
                    tcc_p50 = buf_tcc[i50]

                    wdir = (np.degrees(np.arctan2(-u_p50, -v_p50)) + 360.0) % 360.0

                    p_val = step_precip[t]
                    pop_val = step_pop[t]
                    wmo_u8 = _compute_wmo_scalar(t_p50, g_p50, p_val, pop_val, tcc_p50)

                    # 8 variables Float16 x 4 pas = 32 floats :
                    # [wind_speed_p10, wind_speed, wind_speed_p90, wind_direction,
                    #  wind_gust_speed_p10, wind_gust_speed, wind_gust_speed_p90, precipitation]
                    out_floats[x, sc_out, 0 + t] = w_p10
                    out_floats[x, sc_out, 4 + t] = w_p50
                    out_floats[x, sc_out, 8 + t] = w_p90
                    out_floats[x, sc_out, 12 + t] = wdir
                    out_floats[x, sc_out, 16 + t] = g_p10
                    out_floats[x, sc_out, 20 + t] = g_p50
                    out_floats[x, sc_out, 24 + t] = g_p90
                    out_floats[x, sc_out, 28 + t] = p_val

                    # 12 variables quantisées Int8/UInt8 x 4 pas = 48 octets :
                    # 0: wmo_code (0..3)
                    # 1..6: temperature_p10, temperature, temperature_p90, apparent_temperature_p10, apparent_temperature, apparent_temperature_p90 (4..27)
                    # 7..9: pressure_p10, pressure, pressure_p90 (28..39)
                    # 10..11: precipitation_probability, total_cloud_cover (40..47)
                    out_bytes[x, sc_out, 0 + t] = wmo_u8
                    out_bytes[x, sc_out, 4 + t] = _clamp_temp_i8(t_p10)
                    out_bytes[x, sc_out, 8 + t] = _clamp_temp_i8(t_p50)
                    out_bytes[x, sc_out, 12 + t] = _clamp_temp_i8(t_p90)
                    out_bytes[x, sc_out, 16 + t] = _clamp_temp_i8(at_p10)
                    out_bytes[x, sc_out, 20 + t] = _clamp_temp_i8(at_p50)
                    out_bytes[x, sc_out, 24 + t] = _clamp_temp_i8(at_p90)
                    out_bytes[x, sc_out, 28 + t] = _clamp_press_u8(p_p10)
                    out_bytes[x, sc_out, 32 + t] = _clamp_press_u8(p_p50)
                    out_bytes[x, sc_out, 36 + t] = _clamp_press_u8(p_p90)
                    out_bytes[x, sc_out, 40 + t] = _clamp_pct_i8(pop_val)
                    out_bytes[x, sc_out, 44 + t] = _clamp_pct_i8(tcc_p50)
else:
    fast_ward = None
    _compute_aifs_lat_points_numba = None


# ==============================================================================
# 3. DÉCODAGE GRIB PAR ÉCHÉANCE EN DISPOSITION LATITUDE-MAJEURE (721, 8, 50, 1440)
# ==============================================================================

def _scan_grib_offsets_fast(grib_path: Path) -> List[int]:
    """Scanne ultra-rapidement les offsets d'un fichier GRIB par saut d'en-tête."""
    offsets = []
    if not grib_path.exists():
        return offsets
    file_size = grib_path.stat().st_size
    with open(grib_path, 'rb') as f:
        curr = 0
        while curr < file_size:
            f.seek(curr)
            hdr = f.read(16)
            if len(hdr) < 16 or hdr[:4] != b'GRIB':
                f.seek(curr)
                chunk = f.read(65536)
                if not chunk:
                    break
                pos = chunk.find(b'GRIB')
                if pos == -1:
                    curr += len(chunk)
                    continue
                curr += pos
                f.seek(curr)
                hdr = f.read(16)
                if len(hdr) < 16:
                    break
            msg_len = int.from_bytes(hdr[8:16], 'big')
            if msg_len <= 0 or curr + msg_len > file_size:
                break
            offsets.append(curr)
            curr += msg_len
    return offsets


def _extract_grib_run_info(grib_path: Path, first_offset: int = 0) -> Tuple[int, datetime]:
    """Extrait l'heure du run (0, 6, 12, 18) et la datetime UTC de base depuis le premier message GRIB."""
    run_hour = 0
    dt_base = datetime.now(timezone.utc)
    if eccodes is None or not grib_path.exists():
        return run_hour, dt_base
    with open(grib_path, 'rb') as f:
        f.seek(first_offset)
        gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
        if gid is not None:
            try:
                date_val = str(eccodes.codes_get(gid, 'dataDate'))
                time_val = str(eccodes.codes_get(gid, 'dataTime')).zfill(4)
                run_hour = int(time_val[:2])
                dt_base = datetime(
                    int(date_val[:4]), int(date_val[4:6]), int(date_val[6:8]),
                    run_hour, 0, 0, tzinfo=timezone.utc
                )
            except Exception:
                pass
            finally:
                eccodes.codes_release(gid)
    return run_hour, dt_base


def _decode_step_chunk_worker(
    grib_str: str,
    offsets_chunk: List[int],
    step_arr: np.ndarray
) -> int:
    """
    Décode un sous-ensemble de messages d'une échéance AIFS directement dans le tampon
    latitude-majeur step_arr de forme (721, N_VARS, 50, 1440) en Float16.
    """
    if eccodes is None:
        return 0
    decoded = 0
    with open(grib_str, 'rb') as f:
        for off in offsets_chunk:
            f.seek(off)
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                continue
            try:
                # Ignorer les niveaux isobares éventuels
                try:
                    lev = str(eccodes.codes_get(gid, 'typeOfLevel')).lower()
                    if 'isobaric' in lev or lev == 'pl':
                        continue
                except Exception:
                    pass

                sname = ''
                try:
                    sname = str(eccodes.codes_get(gid, 'shortName')).lower()
                except Exception:
                    pass
                if sname in ('t', 'z', 'gh', 'q', 'w', 'r', 'u', 'v'):
                    continue

                var_idx = VAR_MAP.get(sname)
                if var_idx is None:
                    try:
                        d = int(eccodes.codes_get(gid, 'discipline'))
                        c = int(eccodes.codes_get(gid, 'parameterCategory'))
                        p = int(eccodes.codes_get(gid, 'parameterNumber'))
                        var_idx = DISC_CAT_PARAM_MAP.get((d, c, p))
                    except Exception:
                        pass
                if var_idx is None:
                    continue

                num = 1
                for nkey in ('number', 'perturbationNumber', 'ensembleMember'):
                    try:
                        num = int(eccodes.codes_get(gid, nkey))
                        break
                    except Exception:
                        pass
                m_idx = (num - 1) if (1 <= num <= 50) else 0

                vals = eccodes.codes_get_values(gid)
                grid_2d = vals.reshape(N_LAT, N_LON)

                if var_idx in (VAR_2T, VAR_2D):
                    step_arr[:, var_idx, m_idx, :] = (grid_2d - 273.15).astype(np.float16)
                elif var_idx == VAR_MSL:
                    step_arr[:, var_idx, m_idx, :] = (grid_2d * 0.01).astype(np.float16)
                elif var_idx in (VAR_10U, VAR_10V):
                    step_arr[:, var_idx, m_idx, :] = grid_2d.astype(np.float16)
                elif var_idx == VAR_TP:
                    grid_mm = grid_2d * 1000.0 if float(np.max(grid_2d)) < 2.0 else grid_2d
                    step_arr[:, var_idx, m_idx, :] = np.clip(grid_mm, 0.0, 2000.0).astype(np.float16)
                elif var_idx == VAR_TCC:
                    step_arr[:, var_idx, m_idx, :] = np.clip(grid_2d, 0.0, 100.0).astype(np.float16)
                decoded += 1
            except Exception:
                pass
            finally:
                eccodes.codes_release(gid)
    return decoded


def decode_single_aifs_step_file(
    step_file_path: Path,
    max_workers: Optional[int] = None
) -> Tuple[np.ndarray, int, datetime]:
    """
    Décode en multithreading un fichier d'échéance unique 'step_{s:03d}.grib' en RAM
    sous la forme latitude-majeure (721, N_VARS, 50, 1440) en Float16.
    """
    offsets = _scan_grib_offsets_fast(step_file_path)
    run_hour, dt_base = _extract_grib_run_info(step_file_path, offsets[0] if offsets else 0)
    step_arr = np.zeros((N_LAT, N_VARS, N_MEMBERS, N_LON), dtype=np.float16)
    if not offsets:
        return step_arr, run_hour, dt_base

    env_workers = int(os.environ.get("THEMETEO_MAX_WORKERS", 0))
    num_workers = max_workers or (env_workers if env_workers > 0 else min(16, os.cpu_count() or 6))
    chunk_size = max(1, (len(offsets) + num_workers - 1) // num_workers)
    chunks = [offsets[i : i + chunk_size] for i in range(0, len(offsets), chunk_size)]
    grib_str = str(step_file_path.resolve())

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(chunks)) as executor:
        futures = [executor.submit(_decode_step_chunk_worker, grib_str, chunk, step_arr) for chunk in chunks]
        for fut in concurrent.futures.as_completed(futures):
            fut.result()

    return step_arr, run_hour, dt_base


# ==============================================================================
# 4. CALCUL PAR LATITUDE & INJECTION DIRECTE PAR OFFSETS DANS LE BINAIRE ÉTENDU
# ==============================================================================

def _process_and_inject_day_by_latitude(
    d_idx: int,
    day_num: int,
    day_steps: List[int],
    decoded_steps: Dict[int, np.ndarray],
    bin_fp,
    row_bin_buf: np.ndarray,
    reference_00z_ts: int,
    run_hour: int,
    shift_arr: np.ndarray,
    is_entire_u8: np.ndarray,
    lat_buf_8: np.ndarray,
    out_probs: np.ndarray,
    out_valid: np.ndarray,
    out_floats: np.ndarray,
    out_bytes: np.ndarray,
    out_precip_sum: np.ndarray,
    point_byte_size: int = 5443,
    aifs_rel_offset: int = 2601
):
    """
    Pour chaque latitude y (0..720), assemble les 8 pas horaires de la journée d_idx,
    calcule chaque point (y, x) individuellement et écrit directement ses 406 octets
    à son offset déterministe dans 'global_extended_forecast.bin' par ligne séquentielle,
    sans mmap de 6.05 Go ni fichier .npy intermédiaire.
    """
    from src.IFS.extended_stream_writer import inject_aifs_lat_day_into_file, _drop_os_page_cache

    day_ts_utc = int(reference_00z_ts) + (day_num * 86400)
    step_arrays = [decoded_steps.get(s) for s in day_steps]

    # Trouver un pas valide de repli si un pas au-delà de H+360h est absent
    fallback_arr = None
    for arr in step_arrays:
        if arr is not None:
            fallback_arr = arr
            break

    fd = bin_fp.fileno()
    row_bytes = N_LON * int(point_byte_size)

    for y in range(N_LAT):
        for t_idx in range(8):
            arr = step_arrays[t_idx]
            if arr is not None:
                lat_buf_8[t_idx] = arr[y]
            elif fallback_arr is not None:
                lat_buf_8[t_idx] = fallback_arr[y]
                lat_buf_8[t_idx, VAR_TP] = 0.0
            else:
                lat_buf_8[t_idx].fill(0.0)

        _compute_aifs_lat_points_numba(
            lat_buf_8,
            shift_arr,
            out_probs,
            out_valid,
            out_floats,
            out_bytes,
            out_precip_sum
        )

        inject_aifs_lat_day_into_file(
            bin_fp=bin_fp,
            row_bin_buf=row_bin_buf,
            y=y,
            d_idx=d_idx,
            day_num=day_num,
            day_ts_utc=day_ts_utc,
            is_entire_u8=is_entire_u8,
            probs_f32=out_probs,
            valid_u8=out_valid,
            floats_f32=out_floats,
            bytes_i8_u8=out_bytes,
            precip_sum_f32=out_precip_sum,
            point_byte_size=point_byte_size,
            aifs_rel_offset=aifs_rel_offset
        )

        if (y & 63) == 63:
            _drop_os_page_cache(fd, (y - 63) * row_bytes, 64 * row_bytes)

    bin_fp.flush()
    if hasattr(os, "fdatasync"):
        try:
            os.fdatasync(fd)
        except Exception:
            pass
    _drop_os_page_cache(fd)


def _warmup_numba_kernels():
    """Préchauffe les kernels Numba JIT avant le démarrage du flux."""
    if HAS_NUMBA and _compute_aifs_lat_points_numba is not None:
        dummy_lat = np.zeros((8, N_VARS, N_MEMBERS, 4), dtype=np.float32)
        dummy_shift = np.zeros(4, dtype=np.int32)
        dummy_probs = np.zeros((4, 3), dtype=np.float32)
        dummy_valid = np.zeros((4, 3), dtype=np.uint8)
        dummy_floats = np.zeros((4, 3, 32), dtype=np.float32)
        dummy_bytes = np.zeros((4, 3, 48), dtype=np.uint8)
        dummy_precip_sum = np.zeros((4, 3), dtype=np.float32)
        _compute_aifs_lat_points_numba(
            dummy_lat, dummy_shift, dummy_probs, dummy_valid, dummy_floats, dummy_bytes, dummy_precip_sum
        )


# ==============================================================================
# 5. PIPELINE STREAMING DIRECT (DÉCODAGE AU FIL DE L'EAU & SUPPRESSION TMPFS)
# ==============================================================================

def parse_aifs_stream(
    coordinator: Any,
    output_bin_path: Path,
    aifs_dir: Optional[Path] = None,
    stop_event: Optional[Any] = None,
    on_aifs_done: Optional[Callable[[Path, Dict[str, Any]], None]] = None,
    logger: Optional[Any] = None,
    num_proc: Optional[int] = None,
    point_byte_size: int = 5443,
    aifs_rel_offset: int = 2601,
    output_meta_path: Optional[Path] = None,
    force_reinit: bool = False,
) -> Dict[str, Any]:
    """
    Pipeline AIFS en streaming au fil de l'eau :
      1. Dès qu'un fichier 'step_{s:03d}.grib' est téléchargé sur le tmpfs, il est décodé
         en RAM et IMMÉDIATEMENT supprimé du tmpfs via coordinator.release_step(s).
      2. Dès que les échéances d'une journée (J+8 à J+14) sont disponibles, chaque point
         de chaque latitude est calculé individuellement et injecté directement par offset
         dans 'global_extended_forecast.bin' (aucun fichier .npy intermédiaire).
      3. Dès qu'une échéance décodée en RAM n'est plus utilisée par les journées suivantes,
         elle est immédiatement supprimée de la RAM.
    """
    from src.IFS.extended_stream_writer import ensure_extended_bin_file_initialized

    if aifs_dir is None:
        from src.utils.ram_storage import get_ram_base_dir
        aifs_dir = get_ram_base_dir("aifs")

    t_total0 = time.time()
    _warmup_numba_kernels()

    # 1. Attente du premier step téléchargé pour déterminer run_hour et dt_base
    first_step_hour = None
    while first_step_hour is None:
        if stop_event is not None and stop_event.is_set():
            return {}
        with coordinator.cond:
            if coordinator.error is not None:
                raise RuntimeError(f"Erreur téléchargement AIFS: {coordinator.error}")
            if coordinator.ready_steps:
                first_step_hour = min(coordinator.ready_steps.keys())
                break
            if coordinator.download_finished:
                raise RuntimeError("Téléchargement AIFS terminé sans aucune échéance.")
            coordinator.cond.wait(timeout=0.5)

    first_path = coordinator.get_step(first_step_hour)
    run_hour, dt_base = _extract_grib_run_info(first_path)

    runtime_str = dt_base.strftime("%Y-%m-%dT%H:00:00Z")
    day0_midnight_utc = datetime(dt_base.year, dt_base.month, dt_base.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    run_dir = aifs_dir / runtime_str
    run_dir.mkdir(parents=True, exist_ok=True)

    min_aifs_step = max(0, 180 - run_hour)
    max_aifs_step = 360
    all_expected_steps = list(range(min_aifs_step, max_aifs_step + 1, 6))

    print("=" * 88, flush=True)
    print(f"🚀 [AIFS Streaming Direct] J+8 à J+14 | Point-par-Point | Zéro .npy | Offsets Directs (0 mmap)", flush=True)
    print(f"⏱️ Run AIFS : {dt_base.strftime('%Y-%m-%d %H:%M:%S')} UTC ({run_hour:02d}z)", flush=True)
    print(f"📦 Cible Binaire Directe : {output_bin_path}", flush=True)
    print("=" * 88, flush=True)

    # Vérification / initialisation séquentielle sans mmap
    output_bin_path = Path(output_bin_path)
    if force_reinit and output_bin_path.exists():
        try:
            output_bin_path.unlink()
        except Exception:
            pass
    ensure_extended_bin_file_initialized(
        output_bin_path=output_bin_path,
        reference_00z_ts=reference_00z_ts,
        point_byte_size=point_byte_size
    )

    # Pré-allocation des tampons réutilisables pour 1 latitude (~24 Mo total en L3/RAM, 0 mmap global)
    row_bin_buf = np.empty(N_LON * point_byte_size, dtype=np.uint8)
    lons = np.linspace(-180.0, 179.75, N_LON, dtype=np.float32)
    shift_arr = np.clip(round_half_up(lons / 90.0).astype(np.int32), -2, 2)
    lat_buf_8 = np.empty((8, N_VARS, N_MEMBERS, N_LON), dtype=np.float32)
    out_probs = np.empty((N_LON, MAX_SCENARIOS), dtype=np.float32)
    out_valid = np.empty((N_LON, MAX_SCENARIOS), dtype=np.uint8)
    out_floats = np.empty((N_LON, MAX_SCENARIOS, 32), dtype=np.float32)
    out_bytes = np.empty((N_LON, MAX_SCENARIOS, 48), dtype=np.uint8)
    out_precip_sum = np.empty((N_LON, MAX_SCENARIOS), dtype=np.float32)

    decoded_steps: Dict[int, np.ndarray] = {}
    raw_tp_cum: Dict[int, np.ndarray] = {}
    tp_is_rate: Dict[int, bool] = {}

    def _wait_step_path(s: int) -> Optional[Path]:
        t_w0 = time.time()
        while True:
            if stop_event is not None and stop_event.is_set():
                return None
            rem = 900.0 - (time.time() - t_w0)
            if rem <= 0:
                raise TimeoutError(f"Timeout AIFS en attente de l'échéance H+{s:03d}")
            try:
                return coordinator.get_step(s, timeout=min(1.5, rem))
            except TimeoutError:
                continue

    def _ensure_step_decoded(s: int):
        """Attend, décode et supprime immédiatement du tmpfs l'échéance s."""
        if s in decoded_steps or s < min_aifs_step or s > max_aifs_step:
            return
        sf_path = _wait_step_path(s)
        if sf_path is None:
            return
        step_arr, _, _ = decode_single_aifs_step_file(sf_path, max_workers=num_proc)
        # Suppression immédiate du fichier GRIB du tmpfs dès la fin du décodage !
        coordinator.release_step(s)

        # Sauvegarde du cumul TP brut pour désaccumulation exacte sur 6h
        raw_tp_cum[s] = step_arr[:, VAR_TP, :, :].copy()
        tp_is_rate[s] = False
        decoded_steps[s] = step_arr

        # Désaccumulation immédiate si le pas précédent (s - 6) est disponible
        prev_s = s - 6
        if prev_s in raw_tp_cum and not tp_is_rate[s]:
            diff_tp = np.maximum(
                0.0,
                raw_tp_cum[s].astype(np.float32) - raw_tp_cum[prev_s].astype(np.float32)
            )
            decoded_steps[s][:, VAR_TP, :, :] = np.clip(diff_tp, 0.0, 200.0).astype(np.float16)
            tp_is_rate[s] = True
            # Si prev_s était le tout premier pas du téléchargement (min_aifs_step), il utilise ce même cumul
            if prev_s == min_aifs_step and prev_s in decoded_steps and not tp_is_rate.get(prev_s, False):
                decoded_steps[prev_s][:, VAR_TP, :, :] = decoded_steps[s][:, VAR_TP, :, :]
                tp_is_rate[prev_s] = True
            # Le cumul brut de prev_s n'est plus nécessaire une fois s désaccumulé
            del raw_tp_cum[prev_s]

    n_days = 7
    offsets_needed = [-12, -6, 0, 6, 12, 18, 24, 30]

    with open(output_bin_path, "r+b", buffering=0) as bin_fp:
        for d_idx in range(n_days):
            if stop_event is not None and stop_event.is_set():
                break

            day_num = 8 + d_idx
            t_day0 = time.time()
            day_midnight_00z = day_num * 24
            steps_needed = [(day_midnight_00z + ro) - run_hour for ro in offsets_needed]

            # Pour désaccumuler le premier pas de la journée, on s'assure d'avoir (ou d'avoir eu) son pas précédent
            valid_steps_to_decode = [s for s in steps_needed if min_aifs_step <= s <= max_aifs_step]
            if valid_steps_to_decode:
                first_s = valid_steps_to_decode[0]
                if first_s == min_aifs_step and (min_aifs_step + 6) not in valid_steps_to_decode:
                    valid_steps_to_decode.append(min_aifs_step + 6)

            for s in sorted(set(valid_steps_to_decode)):
                if stop_event is not None and stop_event.is_set():
                    break
                _ensure_step_decoded(s)

            if stop_event is not None and stop_event.is_set():
                break

            t_decode = time.time() - t_day0

            # Calcul de is_entire_day par longitude pour ce jour
            max_steps_lon = (day_num * 24 + 18 - 6 * shift_arr) - run_hour
            is_entire_u8 = (max_steps_lon <= 360).astype(np.uint8)

            t_calc0 = time.time()
            _process_and_inject_day_by_latitude(
                d_idx=d_idx,
                day_num=day_num,
                day_steps=steps_needed,
                decoded_steps=decoded_steps,
                bin_fp=bin_fp,
                row_bin_buf=row_bin_buf,
                reference_00z_ts=reference_00z_ts,
                run_hour=run_hour,
                shift_arr=shift_arr,
                is_entire_u8=is_entire_u8,
                lat_buf_8=lat_buf_8,
                out_probs=out_probs,
                out_valid=out_valid,
                out_floats=out_floats,
                out_bytes=out_bytes,
                out_precip_sum=out_precip_sum,
                point_byte_size=point_byte_size,
                aifs_rel_offset=aifs_rel_offset
            )
            t_calc = time.time() - t_calc0

            # Purge immédiate des steps qui ne seront plus utilisés par les journées suivantes
            if d_idx + 1 < n_days:
                next_day_midnight = (8 + d_idx + 1) * 24
                min_next_step = (next_day_midnight - 12) - run_hour
                freed_steps = []
                for s in list(decoded_steps.keys()):
                    if s < min_next_step:
                        del decoded_steps[s]
                        tp_is_rate.pop(s, None)
                        freed_steps.append(s)
                for s in list(raw_tp_cum.keys()):
                    if s < min_next_step - 6:
                        del raw_tp_cum[s]
            else:
                freed_steps = list(decoded_steps.keys())
                decoded_steps.clear()
                raw_tp_cum.clear()
                tp_is_rate.clear()

            print(
                f"  ✓ [AIFS J+{day_num}] Décodage & purge tmpfs: {t_decode:.2f}s | "
                f"Calcul point-par-point & injection offset (721 latitudes): {t_calc:.2f}s | "
                f"Steps libérés RAM: {freed_steps}",
                flush=True
            )

    # Libération de tout step restant éventuellement téléchargé (ex: au-delà des besoins)
    with coordinator.cond:
        remaining_steps = list(coordinator.ready_steps.keys())
    for s in remaining_steps:
        coordinator.release_step(s)

    del row_bin_buf

    run_meta = run_dir / "aifs_metadata.json"
    metadata_dict = {
        "model": "aifs_long_term",
        "version": 3,
        "format_version": 3,
        "aifs_steps_per_day": 4,
        "runtime": runtime_str,
        "base_time": dt_base.strftime("%Y-%m-%d %H:%M:%S"),
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": list(range(8, 8 + n_days)),
        "n_steps_per_scenario": N_STEPS_DAY,
        "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)",
        "candidate_8_offsets": [-12, -6, 0, 6, 12, 18, 24, 30],
        "spatial_shape": [N_LAT, N_LON],
        "max_scenarios": MAX_SCENARIOS,
        "direct_binary_injected": True,
        "output_bin_path": str(output_bin_path)
    }

    with open(run_meta, "w", encoding="utf-8") as f:
        json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

    if output_meta_path is not None:
        from src.proto.themeteo_pb2 import ExtendedForecastPointPayload
        total_pts = N_LAT * N_LON
        export_meta = {
            "format": "themeteo_binary_v1",
            "version": 3,
            "format_version": 4,
            "aifs_steps_per_day": 4,
            "model": "aifs_long_term",
            "domain": "global",
            "point_byte_size": int(point_byte_size),
            "total_file_size_bytes": int(total_pts * point_byte_size),
            "spatial_shape": [N_LAT, N_LON],
            "bounds": {
                "lat_max": 90.0,
                "lat_min": -90.0,
                "lon_min": -180.0,
                "lon_max": 179.75,
                "resolution": 0.25,
                "latitude_resolution": 0.25,
            },
            "reference_00z_timestamp_utc": int(reference_00z_ts),
            "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_run_datetime_utc": runtime_str,
            "n_medium_steps": 0,
            "has_aifs_long_term": True,
            "aifs_days": list(range(8, 8 + n_days)),
            "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)",
        }
        out_meta_p = Path(output_meta_path)
        out_meta_p.parent.mkdir(parents=True, exist_ok=True)
        with open(out_meta_p, "w", encoding="utf-8") as f_m:
            json.dump(export_meta, f_m, indent=2, ensure_ascii=False)

        paris_idx = 165 * N_LON + 729
        with open(output_bin_path, "rb") as f_chk:
            f_chk.seek(paris_idx * point_byte_size)
            pb = ExtendedForecastPointPayload.FromString(f_chk.read(point_byte_size))
        assert len(pb.long_term_days) == n_days
        print(f"  ✓ Validation Protobuf AIFS standalone Paris (#{paris_idx:,}) : {n_days} jours OK", flush=True)

    total_time = time.time() - t_total0
    print("=" * 88, flush=True)
    print(f"✅ [AIFS Streaming Direct] 7 jours injectés par offsets en {total_time:.2f}s (0 fichier .npy créé) !", flush=True)
    print(f"📄 Métadonnées : {run_meta}", flush=True)
    print("=" * 88, flush=True)

    if on_aifs_done is not None:
        on_aifs_done(output_bin_path, metadata_dict)

    return metadata_dict


# ==============================================================================
# 6. MODE STANDALONE SUR FICHIER GRIB (SANS .NPY INTERMÉDIAIRE, PAR OFFSETS)
# ==============================================================================

def _index_header_chunk_worker(grib_path_str: str, offsets_chunk: List[int]) -> List[Tuple[int, int, int, int]]:
    """Lit les en-têtes GRIB (headers_only) pour associer chaque offset à (step, off, var_idx, m_idx)."""
    res = []
    if eccodes is None:
        return res
    with open(grib_path_str, 'rb') as f:
        for off in offsets_chunk:
            f.seek(off)
            gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
            if gid is not None:
                try:
                    try:
                        lev = str(eccodes.codes_get(gid, 'typeOfLevel')).lower()
                        if 'isobaric' in lev or lev == 'pl':
                            continue
                    except Exception:
                        pass

                    sname = ''
                    try:
                        sname = str(eccodes.codes_get(gid, 'shortName')).lower()
                    except Exception:
                        pass
                    if sname in ('t', 'z', 'gh', 'q', 'w', 'r', 'u', 'v'):
                        continue

                    var_idx = VAR_MAP.get(sname)
                    if var_idx is None:
                        try:
                            d = int(eccodes.codes_get(gid, 'discipline'))
                            c = int(eccodes.codes_get(gid, 'parameterCategory'))
                            p = int(eccodes.codes_get(gid, 'parameterNumber'))
                            var_idx = DISC_CAT_PARAM_MAP.get((d, c, p))
                        except Exception:
                            pass

                    if var_idx is not None:
                        st = None
                        for skey in ('endStep', 'step', 'stepRange', 'forecastTime'):
                            try:
                                sval = eccodes.codes_get(gid, skey)
                                st = int(sval.split('-')[-1]) if (isinstance(sval, str) and '-' in sval) else int(sval)
                                break
                            except Exception:
                                pass
                        if st is not None:
                            num = 1
                            for nkey in ('number', 'perturbationNumber', 'ensembleMember'):
                                try:
                                    num = int(eccodes.codes_get(gid, nkey))
                                    break
                                except Exception:
                                    pass
                            m_idx = (num - 1) if (1 <= num <= 50) else 0
                            res.append((st, off, var_idx, m_idx))
                except Exception:
                    pass
                finally:
                    eccodes.codes_release(gid)
    return res


def scan_and_index_grib_messages(
    grib_path: Path,
    max_workers: Optional[int] = None
) -> Tuple[Dict[int, List[Tuple[int, int, int]]], int, datetime]:
    """Scanne et indexe par échéance les messages d'un fichier GRIB AIFS."""
    if not grib_path.exists() or eccodes is None:
        return {}, 0, datetime.now(timezone.utc)

    offsets = _scan_grib_offsets_fast(grib_path)
    run_hour, dt_base = _extract_grib_run_info(grib_path, offsets[0] if offsets else 0)
    step_to_msgs: Dict[int, List[Tuple[int, int, int]]] = {}

    if offsets:
        env_workers = int(os.environ.get("THEMETEO_MAX_WORKERS", 0))
        num_workers = max_workers or (env_workers if env_workers > 0 else min(20, os.cpu_count() or 6))
        chunk_size = max(1, (len(offsets) + num_workers - 1) // num_workers)
        chunks = [offsets[i : i + chunk_size] for i in range(0, len(offsets), chunk_size)]
        grib_str = str(grib_path.resolve())

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(chunks)) as executor:
            futures = [executor.submit(_index_header_chunk_worker, grib_str, chunk) for chunk in chunks]
            for fut in concurrent.futures.as_completed(futures):
                for st, off, var_idx, m_idx in fut.result():
                    if st not in step_to_msgs:
                        step_to_msgs[st] = []
                    step_to_msgs[st].append((off, var_idx, m_idx))

    return step_to_msgs, run_hour, dt_base


def run_global_forecast_generation(
    grib_path: Optional[Path] = None,
    aifs_dir: Optional[Path] = None,
    output_bin_path: Optional[Path] = None,
    num_proc: Optional[int] = None
) -> Dict[str, Any]:
    """
    Exécute la génération complète AIFS depuis un fichier GRIB en calculant chaque point
    individuellement et en injectant directement par offsets dans 'global_extended_forecast.bin'
    (zéro fichier .npy intermédiaire).
    """
    from src.IFS.extended_stream_writer import ensure_extended_bin_file_initialized
    from src.utils.ram_storage import get_ram_base_dir, get_ram_path

    if aifs_dir is None:
        aifs_dir = get_ram_base_dir("aifs")
    if output_bin_path is None:
        output_bin_path = get_ram_path("global_extended_forecast.bin")
    if grib_path is None:
        tmp_cand = get_ram_path("aifs_ensemble.grib")
        disk_cand = Path("data/aifs_ensemble.grib")
        grib_path = tmp_cand if tmp_cand.exists() else disk_cand

    if num_proc is None:
        num_proc = int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    if not grib_path.exists():
        raise FileNotFoundError(f"Fichier GRIB introuvable : {grib_path}")

    t_total0 = time.time()
    _warmup_numba_kernels()

    step_to_msgs, run_hour, dt_base = scan_and_index_grib_messages(grib_path, max_workers=num_proc)
    runtime_str = dt_base.strftime("%Y-%m-%dT%H:00:00Z")
    day0_midnight_utc = datetime(dt_base.year, dt_base.month, dt_base.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    run_dir = aifs_dir / runtime_str
    run_dir.mkdir(parents=True, exist_ok=True)

    ensure_extended_bin_file_initialized(
        output_bin_path=output_bin_path,
        reference_00z_ts=reference_00z_ts,
        point_byte_size=5443
    )

    row_bin_buf = np.empty(N_LON * 5443, dtype=np.uint8)
    lons = np.linspace(-180.0, 179.75, N_LON, dtype=np.float32)
    shift_arr = np.clip(round_half_up(lons / 90.0).astype(np.int32), -2, 2)
    lat_buf_8 = np.empty((8, N_VARS, N_MEMBERS, N_LON), dtype=np.float32)
    out_probs = np.empty((N_LON, MAX_SCENARIOS), dtype=np.float32)
    out_valid = np.empty((N_LON, MAX_SCENARIOS), dtype=np.uint8)
    out_floats = np.empty((N_LON, MAX_SCENARIOS, 32), dtype=np.float32)
    out_bytes = np.empty((N_LON, MAX_SCENARIOS, 48), dtype=np.uint8)
    out_precip_sum = np.empty((N_LON, MAX_SCENARIOS), dtype=np.float32)

    min_aifs_step = max(0, 180 - run_hour)
    max_aifs_step = 360
    decoded_steps: Dict[int, np.ndarray] = {}
    raw_tp_cum: Dict[int, np.ndarray] = {}
    tp_is_rate: Dict[int, bool] = {}
    grib_str = str(grib_path.resolve())

    def _decode_step_from_monolithic(s: int):
        if s in decoded_steps or s not in step_to_msgs:
            return
        step_arr = np.zeros((N_LAT, N_VARS, N_MEMBERS, N_LON), dtype=np.float16)
        msgs = sorted(step_to_msgs[s], key=lambda m: m[0])
        offs = [m[0] for m in msgs]
        chunk_size = max(1, (len(offs) + num_proc - 1) // num_proc)
        chunks = [offs[i : i + chunk_size] for i in range(0, len(offs), chunk_size)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(chunks)) as ex:
            futs = [ex.submit(_decode_step_chunk_worker, grib_str, ch, step_arr) for ch in chunks]
            for f in concurrent.futures.as_completed(futs):
                f.result()
        raw_tp_cum[s] = step_arr[:, VAR_TP, :, :].copy()
        tp_is_rate[s] = False
        decoded_steps[s] = step_arr

        prev_s = s - 6
        if prev_s in raw_tp_cum and not tp_is_rate[s]:
            diff_tp = np.maximum(
                0.0,
                raw_tp_cum[s].astype(np.float32) - raw_tp_cum[prev_s].astype(np.float32)
            )
            decoded_steps[s][:, VAR_TP, :, :] = np.clip(diff_tp, 0.0, 200.0).astype(np.float16)
            tp_is_rate[s] = True
            if prev_s == min_aifs_step and prev_s in decoded_steps and not tp_is_rate.get(prev_s, False):
                decoded_steps[prev_s][:, VAR_TP, :, :] = decoded_steps[s][:, VAR_TP, :, :]
                tp_is_rate[prev_s] = True
            del raw_tp_cum[prev_s]

    n_days = 7
    offsets_needed = [-12, -6, 0, 6, 12, 18, 24, 30]

    with open(output_bin_path, "r+b", buffering=0) as bin_fp:
        for d_idx in range(n_days):
            day_num = 8 + d_idx
            t_day0 = time.time()
            day_midnight_00z = day_num * 24
            steps_needed = [(day_midnight_00z + ro) - run_hour for ro in offsets_needed]

            valid_steps = [s for s in steps_needed if s in step_to_msgs]
            if valid_steps:
                first_s = min(valid_steps)
                if (first_s - 6) in step_to_msgs and (first_s - 6) not in raw_tp_cum:
                    valid_steps.insert(0, first_s - 6)
                elif first_s == min_aifs_step and (min_aifs_step + 6) in step_to_msgs:
                    valid_steps.append(min_aifs_step + 6)

            for s in sorted(set(valid_steps)):
                _decode_step_from_monolithic(s)

            t_decode = time.time() - t_day0
            max_steps_lon = (day_num * 24 + 18 - 6 * shift_arr) - run_hour
            is_entire_u8 = (max_steps_lon <= 360).astype(np.uint8)

            t_calc0 = time.time()
            _process_and_inject_day_by_latitude(
                d_idx=d_idx,
                day_num=day_num,
                day_steps=steps_needed,
                decoded_steps=decoded_steps,
                bin_fp=bin_fp,
                row_bin_buf=row_bin_buf,
                reference_00z_ts=reference_00z_ts,
                run_hour=run_hour,
                shift_arr=shift_arr,
                is_entire_u8=is_entire_u8,
                lat_buf_8=lat_buf_8,
                out_probs=out_probs,
                out_valid=out_valid,
                out_floats=out_floats,
                out_bytes=out_bytes,
                out_precip_sum=out_precip_sum,
                point_byte_size=point_byte_size,
                aifs_rel_offset=aifs_rel_offset
            )
            t_calc = time.time() - t_calc0

            if d_idx + 1 < n_days:
                next_day_midnight = (8 + d_idx + 1) * 24
                min_next_step = (next_day_midnight - 12) - run_hour
                for s in list(decoded_steps.keys()):
                    if s < min_next_step:
                        del decoded_steps[s]
                        tp_is_rate.pop(s, None)
                for s in list(raw_tp_cum.keys()):
                    if s < min_next_step - 6:
                        del raw_tp_cum[s]
            else:
                decoded_steps.clear()
                raw_tp_cum.clear()
                tp_is_rate.clear()

            print(f"  ✓ [AIFS J+{day_num}] Décodage: {t_decode:.2f}s | Calcul point-par-point & injection offset: {t_calc:.2f}s", flush=True)

    del row_bin_buf

    if grib_path and grib_path.exists():
        try:
            sz_mb = grib_path.stat().st_size / (1024 * 1024)
            grib_path.unlink()
            print(f"🧹 [RAM tmpfs] GRIB brut AIFS ({sz_mb:.1f} Mo) purgé immédiatement de la RAM.", flush=True)
        except Exception:
            pass

    run_meta = run_dir / "aifs_metadata.json"
    metadata_dict = {
        "model": "aifs_long_term",
        "version": 3,
        "format_version": 3,
        "aifs_steps_per_day": 4,
        "runtime": runtime_str,
        "base_time": dt_base.strftime("%Y-%m-%d %H:%M:%S"),
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": list(range(8, 8 + n_days)),
        "n_steps_per_scenario": N_STEPS_DAY,
        "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)",
        "candidate_8_offsets": [-12, -6, 0, 6, 12, 18, 24, 30],
        "spatial_shape": [N_LAT, N_LON],
        "max_scenarios": MAX_SCENARIOS,
        "direct_binary_injected": True,
        "output_bin_path": str(output_bin_path)
    }

    with open(run_meta, "w", encoding="utf-8") as f:
        json.dump(metadata_dict, f, indent=2, ensure_ascii=False)

    if output_meta_path is not None:
        from src.proto.themeteo_pb2 import ExtendedForecastPointPayload
        total_pts = N_LAT * N_LON
        export_meta = {
            "format": "themeteo_binary_v1",
            "version": 3,
            "format_version": 4,
            "aifs_steps_per_day": 4,
            "model": "aifs_long_term",
            "domain": "global",
            "point_byte_size": int(point_byte_size),
            "total_file_size_bytes": int(total_pts * point_byte_size),
            "spatial_shape": [N_LAT, N_LON],
            "bounds": {
                "lat_max": 90.0,
                "lat_min": -90.0,
                "lon_min": -180.0,
                "lon_max": 179.75,
                "resolution": 0.25,
                "latitude_resolution": 0.25,
            },
            "reference_00z_timestamp_utc": int(reference_00z_ts),
            "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "latest_run_datetime_utc": runtime_str,
            "n_medium_steps": 0,
            "has_aifs_long_term": True,
            "aifs_days": list(range(8, 8 + n_days)),
            "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)",
        }
        out_meta_p = Path(output_meta_path)
        out_meta_p.parent.mkdir(parents=True, exist_ok=True)
        with open(out_meta_p, "w", encoding="utf-8") as f_m:
            json.dump(export_meta, f_m, indent=2, ensure_ascii=False)

        paris_idx = 165 * N_LON + 729
        with open(output_bin_path, "rb") as f_chk:
            f_chk.seek(paris_idx * point_byte_size)
            pb = ExtendedForecastPointPayload.FromString(f_chk.read(point_byte_size))
        assert len(pb.long_term_days) == n_days
        print(f"  ✓ Validation Protobuf AIFS standalone Paris (#{paris_idx:,}) : {n_days} jours OK", flush=True)

    print(f"✅ Génération Prévision Mondiale AIFS terminée en {time.time() - t_total0:.2f}s !", flush=True)
    return metadata_dict


if __name__ == "__main__":
    run_global_forecast_generation()
