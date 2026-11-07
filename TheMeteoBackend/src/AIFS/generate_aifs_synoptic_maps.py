#!/usr/bin/env python3
"""
Génération des cartes régionales et classification des scénarios AIFS-ENS (J+8 à J+14).
Prend en compte les 2 fenêtres temporelles 36h de 7 pas :
  - Mode A (Hémisphère Est, Lon >= 0) : -12h à +24h par rapport à 00:00 UTC du jour J
  - Mode B (Hémisphère Ouest, Lon < 0) : 00h à +36h par rapport à 00:00 UTC du jour J
Archivage structuré par run : data/aifs/<runtime>/
"""

import os
# Empêcher le sur-multithreading OpenBLAS/MKL à l'intérieur du ThreadPoolExecutor
os.environ["OPENBLAS_NUM_THREADS"] = "2"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["NUMEXPR_NUM_THREADS"] = "1"

import sys
import time
import json
import concurrent.futures
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Tuple, List, Optional
import numpy as np
from scipy.cluster.hierarchy import linkage, fcluster

import eccodes


# ==============================================================================
# 1. GÉOMÉTRIE RÉGIONALE (ZONE CENTRÉE SUR LE POINT)
# ==============================================================================

def get_regional_map_bounds(lat_center: float, lon_center: float) -> Tuple[float, float, float, float]:
    """
    Définit l'emprise régionale autour du point géographique central.
    Rayon resserré (~8.5° x 9°..12°) pour capturer les centres d'action et fronts locaux
    sans être pollué par des circulations lointaines (> 1000 km).
    """
    half_lat = 4.25
    cos_factor = max(0.20, float(np.cos(np.radians(lat_center))))
    half_lon = min(15.0, 4.25 / cos_factor)

    lat_min = max(-90.0, lat_center - half_lat)
    lat_max = min(90.0, lat_center + half_lat)
    lon_min = lon_center - half_lon
    lon_max = lon_center + half_lon

    return lat_min, lat_max, lon_min, lon_max


# ==============================================================================
# 2. CLUSTERING 100% AU SOL (MÉTÉO SENSIBLE : T2M, TCC, TP, MSL)
# ==============================================================================

def cluster_map_scenarios_36h(
    t2m_win: np.ndarray,
    tcc_win: np.ndarray,
    tp_win: np.ndarray,
    msl_win: np.ndarray,
    max_k: int = 3
) -> Tuple[int, np.ndarray, Dict[int, float]]:
    """
    Clustering 36h basé à 100% sur la météo sensible au sol :
      - T2m (40%) : Température à 2 mètres (capture l'inversion nocturne et le réchauffement diurne)
      - TCC (25%) : Nébulosité totale (différencie ciel clair et stratus/couvert)
      - TP  (20%) : Précipitations (sépare membres pluvieux et secs)
      - MSL (15%) : Pression au sol (assure la cohérence de masse d'air régionale)

    Règle stricte de bifurcation adaptative au sol :
      - K = 1 (Scénario unique à 100%) si pas de divergence sensible nette.
      - K >= 2 UNIQUEMENT si une divergence physique mesurable existe au sol :
          * Delta T2m >= 2.0°C OU
          * Delta Nébulosité >= 25% OU
          * Delta Précipitations >= 0.5 mm OU
          * Delta Pression >= 3.0 hPa
    """
    n_members = t2m_win.shape[1]
    if n_members > 50:
        t2m_win = t2m_win[:, :50, :, :]
        tcc_win = tcc_win[:, :50, :, :]
        tp_win = tp_win[:, :50, :, :]
        msl_win = msl_win[:, :50, :, :]
        n_members = 50

    T_steps = t2m_win.shape[0]

    # Décomposition spatiale par pas de 6h (50 membres x N_pts)
    t2m_steps_flat = np.array([t2m_win[t].reshape(n_members, -1) for t in range(T_steps)], dtype=np.float32)
    tcc_steps_flat = np.array([tcc_win[t].reshape(n_members, -1) for t in range(T_steps)], dtype=np.float32)
    tp_steps_flat = np.array([tp_win[t].reshape(n_members, -1) for t in range(T_steps)], dtype=np.float32)
    msl_steps_flat = np.array([msl_win[t].reshape(n_members, -1) for t in range(T_steps)], dtype=np.float32)

    # Réduction de dimension ultra-rapide par Matrice de Gram (50x50) + eigh
    def extract_pcs(steps_flat: np.ndarray) -> np.ndarray:
        pcs_list = []
        for t in range(T_steps):
            x_t = steps_flat[t]
            x_cent = x_t - np.mean(x_t, axis=0, keepdims=True)
            cov_x = np.dot(x_cent, x_cent.T)
            eigvals, eigvecs = np.linalg.eigh(cov_x)
            pcs_list.append(eigvecs[:, -3:] * np.sqrt(np.maximum(0.0, eigvals[-3:])))
        temporal_pcs = np.hstack(pcs_list)
        std_val = float(np.std(temporal_pcs))
        return temporal_pcs / (std_val if std_val > 1e-4 else 1.0)

    t2m_norm = extract_pcs(t2m_steps_flat)
    tcc_norm = extract_pcs(tcc_steps_flat)
    tp_norm = extract_pcs(tp_steps_flat)
    msl_norm = extract_pcs(msl_steps_flat)

    # Fusion pondérée 100% au sol : 40% T2m, 25% TCC nuages, 20% TP pluie, 15% MSL pression
    X_fused = np.hstack([t2m_norm * 0.40, tcc_norm * 0.25, tp_norm * 0.20, msl_norm * 0.15])

    # Variance totale (TSS)
    total_variance = float(np.sum((X_fused - np.mean(X_fused, axis=0)) ** 2))

    # Arbre hiérarchique (méthode de Ward)
    Z = linkage(X_fused, method='ward')

    # Sélection adaptative du nombre de scénarios K (1 à max_k)
    best_k = 1
    best_labels = np.zeros(n_members, dtype=int)

    for k_cand in range(max_k, 1, -1):
        labels_cand = fcluster(Z, t=k_cand, criterion='maxclust') - 1
        unique_l, counts = np.unique(labels_cand, return_counts=True)

        if len(unique_l) < 2:
            continue

        # Condition 1 : Taille minimale de 15% par scénario (>= 8 membres sur 50)
        min_pct = np.min(counts) / float(n_members)
        if min_pct < 0.15:
            continue

        # Condition 2 : Gain d'inertie inter-classes (BSS / TSS >= 25%)
        overall_mean = np.mean(X_fused, axis=0)
        bss = sum(
            np.sum(labels_cand == c) * np.sum((np.mean(X_fused[labels_cand == c], axis=0) - overall_mean) ** 2)
            for c in unique_l
        )
        inertia_ratio = float(bss / (total_variance if total_variance > 1e-6 else 1.0))
        if inertia_ratio < 0.25:
            continue

        # Condition 3 : Séparation physique significative au sol (température, nuages, pluie, pression)
        c_t2m = [np.mean(t2m_win[:, labels_cand == c], axis=1) for c in unique_l]      # (T_steps, H, W)
        c_tcc = [np.mean(tcc_win[:, labels_cand == c], axis=1) for c in unique_l]      # (T_steps, H, W)
        c_tp_cum = [np.sum(np.mean(tp_win[:, labels_cand == c], axis=1), axis=0) for c in unique_l]  # (H, W) cumul 36h
        c_msl = [np.mean(msl_win[:, labels_cand == c], axis=1) for c in unique_l]      # (T_steps, H, W)

        is_physically_distinct = True
        for i in range(len(unique_l)):
            for j in range(i + 1, len(unique_l)):
                diff_t2m = np.abs(c_t2m[i] - c_t2m[j])
                mean_dt2m = float(np.mean(diff_t2m))
                max_step_dt2m = float(np.max(np.mean(diff_t2m, axis=(1, 2))))

                diff_tcc = np.abs(c_tcc[i] - c_tcc[j])
                mean_dtcc = float(np.mean(diff_tcc))
                max_step_dtcc = float(np.max(np.mean(diff_tcc, axis=(1, 2))))

                diff_tp = np.abs(c_tp_cum[i] - c_tp_cum[j])
                mean_dtp = float(np.mean(diff_tp))
                p90_dtp = float(np.percentile(diff_tp, 90))

                diff_msl = np.abs(c_msl[i] - c_msl[j])
                mean_dmsl = float(np.mean(diff_msl))
                max_step_dmsl = float(np.max(np.mean(diff_msl, axis=(1, 2))))

                # Les scénarios doivent diverger nettement sur au moins une variable sensible au sol :
                # - T2m : écart moyen >= 1.5°C OU écart sur un pas >= 2.5°C
                # - Nuages : écart moyen >= 20% OU écart sur un pas >= 30%
                # - Pluie : écart moyen cumul 36h >= 0.5 mm OU écart local (P90) >= 1.5 mm
                # - Pression : écart moyen >= 2.5 hPa OU écart sur un pas >= 4.0 hPa
                distinct_pair = (
                    (mean_dt2m >= 1.5 or max_step_dt2m >= 2.5) or
                    (mean_dtcc >= 20.0 or max_step_dtcc >= 30.0) or
                    (mean_dtp >= 0.5 or p90_dtp >= 1.5) or
                    (mean_dmsl >= 2.5 or max_step_dmsl >= 4.0)
                )

                if not distinct_pair:
                    is_physically_distinct = False
                    break
            if not is_physically_distinct:
                break

        if not is_physically_distinct:
            continue

        best_k = len(unique_l)
        best_labels = labels_cand
        break

    # Tri des scénarios par probabilité décroissante
    unique_l, counts = np.unique(best_labels, return_counts=True)
    sorted_order = np.argsort(-counts)

    remap = {}
    probabilities = {}
    for new_id, old_idx in enumerate(sorted_order):
        old_lbl = unique_l[old_idx]
        remap[old_lbl] = new_id
        probabilities[new_id] = round(float(counts[old_idx] / n_members * 100.0), 1)

    final_labels = np.array([remap[lbl] for lbl in best_labels], dtype=int)
    return best_k, final_labels, probabilities


# ==============================================================================
# 3. DÉCOMPRESSION MULTITHREADÉE DES CUBES DE SURFACE (T2M / TCC / TP / MSL)
# ==============================================================================

GLOBAL_T2M: Optional[np.ndarray] = None
GLOBAL_TCC: Optional[np.ndarray] = None
GLOBAL_TP: Optional[np.ndarray] = None
GLOBAL_MSL: Optional[np.ndarray] = None
GLOBAL_STEPS: List[int] = []
GLOBAL_RUN_HOUR: int = 0
GLOBAL_DT_BASE: Optional[datetime] = None


def get_aifs_base_time(grib_path: Path) -> Tuple[str, int, datetime]:
    """Lit l'en-tête du premier message GRIB pour extraire date, heure et datetime de référence."""
    if not grib_path.exists() or eccodes is None:
        now = datetime.now(timezone.utc)
        return "N/A", 0, now

    with open(grib_path, 'rb') as f:
        gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
        if gid is None:
            now = datetime.now(timezone.utc)
            return "N/A", 0, now
        date_val = str(eccodes.codes_get(gid, 'dataDate'))
        time_val = str(eccodes.codes_get(gid, 'dataTime')).zfill(4)
        run_hour = int(time_val[:2])
        ref_time_str = f"{date_val[:4]}-{date_val[4:6]}-{date_val[6:8]} {time_val[:2]}:{time_val[2:]}"
        dt = datetime(int(date_val[:4]), int(date_val[4:6]), int(date_val[6:8]), run_hour, 0, 0, tzinfo=timezone.utc)
        eccodes.codes_release(gid)
        return ref_time_str, run_hour, dt


def _decode_cube_chunk_worker(
    grib_path_str: str,
    offsets_chunk: List[int],
    step_to_idx: Dict[int, int]
):
    global GLOBAL_T2M, GLOBAL_TCC, GLOBAL_TP, GLOBAL_MSL
    if eccodes is None or GLOBAL_T2M is None or GLOBAL_TCC is None or GLOBAL_TP is None or GLOBAL_MSL is None:
        return

    n_lat, n_lon = 721, 1440

    with open(grib_path_str, 'rb') as f:
        for off in offsets_chunk:
            f.seek(off)
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                continue

            try:
                step = int(eccodes.codes_get(gid, 'step'))
                if step not in step_to_idx:
                    continue
                s_idx = step_to_idx[step]

                sname = str(eccodes.codes_get(gid, 'shortName')).lower()
                num = int(eccodes.codes_get(gid, 'number')) if eccodes.codes_is_defined(gid, 'number') else 1
                m_idx = (num - 1) if (1 <= num <= 50) else 0

                lev = ''
                try:
                    lev = str(eccodes.codes_get(gid, 'typeOfLevel')).lower()
                except Exception:
                    pass

                if 'isobaric' in lev or lev == 'pl':
                    continue

                if sname in ['t', 'z', 'gh', 'q', 'w', 'r', 'u', 'v']:
                    continue

                disc = None
                cat = None
                param = None
                try:
                    disc = int(eccodes.codes_get(gid, 'discipline'))
                    cat = int(eccodes.codes_get(gid, 'parameterCategory'))
                    param = int(eccodes.codes_get(gid, 'parameterNumber'))
                except Exception:
                    pass

                if sname in ['2t', 't2m'] or (disc == 0 and cat == 0 and param == 0 and ('height' in lev or 'surface' in lev)):
                    vals = eccodes.codes_get_values(gid)
                    GLOBAL_T2M[s_idx, m_idx] = (vals.reshape(n_lat, n_lon) - 273.15).astype(np.float16)
                elif sname in ['tcc', 'total_cloud_cover'] or (disc == 0 and cat == 6 and param == 1):
                    vals = eccodes.codes_get_values(gid)
                    GLOBAL_TCC[s_idx, m_idx] = np.clip(vals.reshape(n_lat, n_lon), 0.0, 100.0).astype(np.float16)
                elif sname in ['tp', 'total_precipitation'] or (disc == 0 and cat == 1 and param in [52, 8]):
                    vals = eccodes.codes_get_values(gid)
                    grid_mm = vals * 1000.0 if float(np.max(vals)) < 2.0 else vals
                    GLOBAL_TP[s_idx, m_idx] = np.clip(grid_mm.reshape(n_lat, n_lon), 0.0, 2000.0).astype(np.float16)
                elif sname in ['msl', 'prmsl', 'mean_sea_level_pressure'] or (disc == 0 and cat == 3 and param in [0, 1]):
                    vals = eccodes.codes_get_values(gid)
                    GLOBAL_MSL[s_idx, m_idx] = (vals.reshape(n_lat, n_lon) / 100.0).astype(np.float16)
            except Exception:
                pass
            finally:
                eccodes.codes_release(gid)


def load_global_regional_cubes(grib_path: Path, max_workers: Optional[int] = None):
    global GLOBAL_T2M, GLOBAL_TCC, GLOBAL_TP, GLOBAL_MSL, GLOBAL_STEPS, GLOBAL_RUN_HOUR, GLOBAL_DT_BASE

    if not grib_path.exists() or eccodes is None:
        raise FileNotFoundError(f"Fichier GRIB AIFS introuvable : {grib_path}")

    ref_str, run_hour, dt_base = get_aifs_base_time(grib_path)
    GLOBAL_RUN_HOUR = run_hour
    GLOBAL_DT_BASE = dt_base

    n_lat, n_lon = 721, 1440
    n_members = 50

    # 1. Scan des offsets
    offsets = []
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

    min_aifs_step = max(0, 174 - run_hour)
    max_aifs_step = 360
    expected_steps = list(range(min_aifs_step, max_aifs_step + 1, 6))

    # Scan des steps présents dans le GRIB
    found_steps = set()
    with open(grib_path, 'rb') as f:
        for off in offsets:
            f.seek(off)
            gid = eccodes.codes_grib_new_from_file(f, headers_only=True)
            if gid is not None:
                try:
                    found_steps.add(int(eccodes.codes_get(gid, 'step')))
                except Exception:
                    pass
                finally:
                    eccodes.codes_release(gid)

    missing_steps = [s for s in expected_steps if s not in found_steps]
    if missing_steps:
        print("\n" + "!" * 88)
        print(f"⚠️ [AVERTISSEMENT AIFS GRIB] {len(missing_steps)}/{len(expected_steps)} échéances attendues sont absentes du GRIB !")
        print(f"   • Échéances attendues ({len(expected_steps)} pas) : de H+{min_aifs_step:03d}h à H+{max_aifs_step:03d}h")
        if found_steps:
            print(f"   • Échéances présentes ({len(found_steps)} pas) : de H+{min(found_steps):03d}h à H+{max(found_steps):03d}h")
        else:
            print("   • Échéances présentes : AUCUNE !")
        print(f"   • Liste des pas manquants : {missing_steps}")
        if min_aifs_step not in found_steps:
            print(f"   ⚠️ Le téléchargement a commencé trop tard (attendu dès H+{min_aifs_step:03d}h pour couvrir le début de J+8).")
        if max_aifs_step not in found_steps:
            print(f"   ⚠️ Le téléchargement s'est arrêté trop tôt (attendu jusqu'à H+{max_aifs_step:03d}h pour couvrir J+14).")
        print("   ⚠️ Les pas manquants seront initialisés/complétés par 0.")
        print("!" * 88 + "\n")
    else:
        print(f"✓ Toutes les échéances AIFS requises ({len(expected_steps)} pas [H+{min_aifs_step:03d}h..H+{max_aifs_step:03d}h]) sont présentes à 100%.")

    GLOBAL_STEPS = expected_steps
    n_steps = len(GLOBAL_STEPS)
    step_to_idx = {st: idx for idx, st in enumerate(GLOBAL_STEPS)}

    GLOBAL_T2M = np.zeros((n_steps, n_members, n_lat, n_lon), dtype=np.float16)
    GLOBAL_TCC = np.zeros((n_steps, n_members, n_lat, n_lon), dtype=np.float16)
    GLOBAL_TP = np.zeros((n_steps, n_members, n_lat, n_lon), dtype=np.float16)
    GLOBAL_MSL = np.zeros((n_steps, n_members, n_lat, n_lon), dtype=np.float16)

    env_workers = int(os.environ.get("THEMETEO_MAX_WORKERS", 0))
    num_workers = max_workers or (env_workers if env_workers > 0 else min(20, os.cpu_count() or 6))
    chunk_size = max(1, (len(offsets) + num_workers - 1) // num_workers)
    chunks = [offsets[i : i + chunk_size] for i in range(0, len(offsets), chunk_size)]
    grib_str = str(grib_path.resolve())

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(chunks)) as executor:
        futures = [
            executor.submit(_decode_cube_chunk_worker, grib_str, chunk, step_to_idx)
            for chunk in chunks
        ]
        concurrent.futures.wait(futures)

    # Désaccumulation temporelle de TP si cumulatif
    raw_tp = GLOBAL_TP.copy()
    if n_steps >= 3:
        mask_rain = (raw_tp[2] > 0.05) & (raw_tp[1] > 0.05)
        if np.sum(mask_rain) > 50:
            is_cumulative = bool(np.mean(raw_tp[2][mask_rain] >= raw_tp[1][mask_rain]) > 0.70)
            if is_cumulative:
                for s in range(n_steps - 1, 0, -1):
                    GLOBAL_TP[s] = np.maximum(0.0, raw_tp[s] - raw_tp[s - 1])


def process_map_from_cubes_worker(args: Tuple[int, float, float, float, float]) -> Tuple[int, np.ndarray]:
    """
    Traite une région basée 100% au sol.
    Sélectionne la fenêtre 36h (7 pas de 6h) selon la longitude :
      - Mode A (lon_center >= 0) : -18h à +18h par rapport à 00:00 UTC du jour J
      - Mode B (lon_center < 0) : -6h à +30h par rapport à 00:00 UTC du jour J
    """
    map_idx, lat_min, lat_max, lon_min, lon_max = args
    map_matrix = np.zeros((7, 50), dtype=np.int8)

    if GLOBAL_T2M is None or GLOBAL_TCC is None or GLOBAL_TP is None or GLOBAL_MSL is None or len(GLOBAL_STEPS) == 0:
        return map_idx, map_matrix

    n_lat, n_lon = 721, 1440
    lats = np.linspace(90.0, -90.0, n_lat, dtype=np.float32)
    lons = np.linspace(-180.0, 179.75, n_lon, dtype=np.float32)

    lat_mask = (lats >= lat_min) & (lats <= lat_max)
    lon_mask = (lons >= lon_min) & (lons <= lon_max)
    lat_indices = np.where(lat_mask)[0]
    lon_indices = np.where(lon_mask)[0]

    lat_min_i = min(lat_indices[0], lat_indices[-1])
    lat_max_i = max(lat_indices[0], lat_indices[-1]) + 1
    lon_min_i = min(lon_indices[0], lon_indices[-1])
    lon_max_i = max(lon_indices[0], lon_indices[-1]) + 1

    t2m_map = GLOBAL_T2M[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2]
    tcc_map = GLOBAL_TCC[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2]
    tp_map = GLOBAL_TP[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2]
    msl_map = GLOBAL_MSL[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2]

    step_to_idx = {st: idx for idx, st in enumerate(GLOBAL_STEPS)}
    lon_center = (lon_min + lon_max) / 2.0
    is_mode_a = (lon_center >= 0.0)

    for d_idx in range(7):
        day_num = 8 + d_idx
        # Minuit UTC du jour J en heures depuis 00:00 UTC de J0
        day_midnight_00z = day_num * 24

        if is_mode_a:
            # Mode A (Est, centré sur 00:00 UTC) : -18h à +18h UTC (7 pas)
            rel_offsets = [-18, -12, -6, 0, 6, 12, 18]
        else:
            # Mode B (Ouest, centré sur 12:00 UTC) : -6h à +30h UTC (7 pas)
            rel_offsets = [-6, 0, 6, 12, 18, 24, 30]

        target_steps = [(day_midnight_00z + ro) - GLOBAL_RUN_HOUR for ro in rel_offsets]
        win_indices = [step_to_idx[s] for s in target_steps if s in step_to_idx]

        if len(win_indices) < 4:
            # Repli sur les pas disponibles si fin de grille
            win_indices = [idx for idx in range(min(len(GLOBAL_STEPS), 7))]

        t2m_win = t2m_map[win_indices]
        tcc_win = tcc_map[win_indices]
        tp_win = tp_map[win_indices]
        msl_win = msl_map[win_indices]

        K, labels, _ = cluster_map_scenarios_36h(t2m_win, tcc_win, tp_win, msl_win)
        map_matrix[d_idx, :] = labels[:50]

    return map_idx, map_matrix


# ==============================================================================
# 4. GÉNÉRATION GLOBALE DES 1152 MAPS AVEC ARCHIVAGE RUN
# ==============================================================================

def generate_all_global_regional_maps(
    grib_path: Path = Path("data/aifs_ensemble.grib"),
    output_dir: Path = Path("data/aifs")
):
    t_start = time.time()
    num_proc = int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    print(f"AIFS-ENS Cartes Régionales | Chargement GRIB ({num_proc} threads)...")
    load_global_regional_cubes(grib_path, max_workers=num_proc)

    ref_str, run_hour, dt_base = get_aifs_base_time(grib_path)
    runtime_str = dt_base.strftime("%Y-%m-%dT%H:00:00Z")
    day0_midnight_utc = datetime(dt_base.year, dt_base.month, dt_base.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    print(f"⏱️ Run AIFS détecté : {dt_base.strftime('%Y-%m-%d %H:%M:%S')} UTC ({run_hour:02d}z)")
    print(f"⏱️ 00:00 UTC du Jour J0 : {day0_midnight_utc.strftime('%Y-%m-%d %H:%M:%S')} UTC")

    scenarios_tensor = np.zeros((7, 1152, 50), dtype=np.int8)

    map_tasks = []
    for i_lat in range(24):
        lat_center = 90.0 - (i_lat * 7.5 + 3.75)
        for i_lon in range(48):
            lon_center = -180.0 + i_lon * 7.5 + 3.75
            map_idx = i_lat * 48 + i_lon
            lat_min, lat_max, lon_min, lon_max = get_regional_map_bounds(lat_center, lon_center)
            map_tasks.append((map_idx, lat_min, lat_max, lon_min, lon_max))

    t_class0 = time.time()
    total_maps = len(map_tasks)
    completed_maps = 0
    print(f"Classification des cartes ({total_maps} maps, {num_proc} workers)...", flush=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=num_proc) as executor:
        for map_idx, map_matrix in executor.map(process_map_from_cubes_worker, map_tasks, chunksize=32):
            scenarios_tensor[:, map_idx, :] = map_matrix
            completed_maps += 1
            if completed_maps % 192 == 0 or completed_maps == total_maps:
                pct = int(completed_maps / total_maps * 100)
                print(f"  [Progression] {completed_maps:4d}/{total_maps} maps ({pct:3d}%) traitées...", flush=True)

    t_class_dur = time.time() - t_class0

    # 1. Sauvegarde dans le dossier du run
    run_dir = output_dir / runtime_str
    run_dir.mkdir(parents=True, exist_ok=True)
    run_npy = run_dir / "aifs_regional_scenarios_grid.npy"
    run_meta = run_dir / "aifs_regional_metadata.json"

    np.save(run_npy, scenarios_tensor)

    metadata = {
        "model": "aifs_regional",
        "runtime": runtime_str,
        "base_time": dt_base.strftime("%Y-%m-%d %H:%M:%S"),
        "reference_00z_timestamp_utc": reference_00z_ts,
        "reference_00z_datetime_utc": day0_midnight_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "days": list(range(8, 15)),
        "n_maps": 1152,
        "n_members": 50,
        "mode_a_offsets": [-18, -12, -6, 0, 6, 12, 18],
        "mode_b_offsets": [-6, 0, 6, 12, 18, 24, 30]
    }

    with open(run_meta, "w", encoding="utf-8") as f:
        json.dump(metadata, f, indent=2, ensure_ascii=False)

    global GLOBAL_T2M, GLOBAL_TCC, GLOBAL_TP, GLOBAL_MSL
    GLOBAL_T2M = None
    GLOBAL_TCC = None
    GLOBAL_TP = None
    GLOBAL_MSL = None

    elapsed = time.time() - t_start
    print(f"✓ Grille régionale [{runtime_str}] générée en {elapsed:.2f}s (Classification: {t_class_dur:.2f}s) -> {run_npy} {scenarios_tensor.shape}")


if __name__ == '__main__':
    generate_all_global_regional_maps(Path("data/aifs_ensemble.grib"))
