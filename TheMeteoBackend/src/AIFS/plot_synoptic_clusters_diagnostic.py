#!/usr/bin/env python3
"""
Script de Diagnostic et Visualisation des Cartes Régionales (8.5°) et Variables au Sol AIFS-ENS.
Permet d'inspecter visuellement :
  1. Les champs d'altitude (Z500, MSLP, T850) par cluster + carte de différence.
  2. L'évolution 36h en altitude (T850 et MSLP) et la dispersion spaghetti des membres.
  3. La comparaison directe des VARIABLES AU SOL au point GPS (T2m, Vent/Rafales, Précipitations).

Usage :
  python src/AIFS/plot_synoptic_clusters_diagnostic.py --lat 48.85 --lon 2.35 --day 10
  python src/AIFS/plot_synoptic_clusters_diagnostic.py --lat 48.85 --lon 2.35 --day 10 --output data/diagnostic_j10.png
"""

import os
import sys
import argparse
import concurrent.futures
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Tuple, Dict, Any, List, Optional
import numpy as np

try:
    from src.utils.rounding import round_half_up_int
except ImportError:
    from utils.rounding import round_half_up_int

# Matplotlib
import matplotlib.pyplot as plt
import matplotlib.cm as cm
from matplotlib.colors import Normalize
import matplotlib.ticker as ticker

# Cartopy (optionnel mais recommandé)
try:
    import cartopy.crs as ccrs
    import cartopy.feature as cfeature
    HAS_CARTOPY = True
except ImportError:
    HAS_CARTOPY = False

try:
    import eccodes
except ImportError:
    eccodes = None

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

from src.AIFS.generate_aifs_synoptic_maps import (
    get_regional_map_bounds,
    cluster_map_scenarios_36h,
    get_aifs_base_time,
    load_global_regional_cubes
)
import src.AIFS.generate_aifs_synoptic_maps as reg_mod


def parse_args():
    parser = argparse.ArgumentParser(description="Diagnostic visuel des cartes et variables sol AIFS")
    parser.add_argument("--lat", type=float, default=48.85, help="Latitude GPS cible (défaut: 48.85)")
    parser.add_argument("--lon", type=float, default=2.35, help="Longitude GPS cible (défaut: 2.35)")
    parser.add_argument("--day", type=int, default=10, help="Jour J+8 à J+14 (défaut: 10)")
    parser.add_argument("--step-idx", type=int, default=3, help="Indice du pas dans la fenêtre 36h (0..6, défaut: 3 = milieu de journée)")
    parser.add_argument("--grib", type=str, default="data/aifs_ensemble.grib", help="Chemin du fichier GRIB AIFS")
    parser.add_argument("--output", type=str, default="data/diagnostic_j10.png", help="Fichier image de sortie")
    parser.add_argument("--show", action="store_true", help="Afficher la fenêtre interactive Matplotlib")
    return parser.parse_args()


def load_point_surface_data_fast(
    grib_path: Path,
    lat_target: float,
    lon_target: float,
    target_steps: List[int]
) -> Dict[str, np.ndarray]:
    """
    Extrait les variables au sol (2t, 10u, 10v, 10fg, tp) au point GPS cible
    pour les pas temporels demandés sur les 50 membres.
    """
    n_steps = len(target_steps)
    step_to_idx = {st: idx for idx, st in enumerate(target_steps)}
    target_set = set(target_steps)

    lat_idx = round_half_up_int(np.clip((90.0 - lat_target) / 0.25, 0, 720))
    lon_idx = round_half_up_int(np.clip((lon_target + 180.0) / 0.25, 0, 1439))
    pt_1d_idx = lat_idx * 1440 + lon_idx

    t2m_arr = np.zeros((n_steps, 50), dtype=np.float32)
    u10_arr = np.zeros((n_steps, 50), dtype=np.float32)
    v10_arr = np.zeros((n_steps, 50), dtype=np.float32)
    gust_arr = np.zeros((n_steps, 50), dtype=np.float32)
    raw_tp_arr = np.zeros((n_steps, 50), dtype=np.float32)

    if not grib_path.exists() or eccodes is None:
        return {'t2m': t2m_arr, 'wspd': u10_arr, 'gust': gust_arr, 'tp': raw_tp_arr}

    # 1. Scan rapide des offsets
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

    # 2. Décodage ciblé des messages nécessaires
    SURF_VARS = {'2t', '10u', '10v', '10fg', 'tp'}

    with open(grib_path, 'rb') as f:
        for off in offsets:
            f.seek(off)
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                continue
            try:
                step = int(eccodes.codes_get(gid, 'step'))
                if step not in target_set:
                    continue
                s_idx = step_to_idx[step]

                sname = str(eccodes.codes_get(gid, 'shortName'))
                if sname not in SURF_VARS:
                    continue

                num = int(eccodes.codes_get(gid, 'number')) if eccodes.codes_is_defined(gid, 'number') else 1
                m_idx = (num - 1) if (1 <= num <= 50) else 0

                vals = eccodes.codes_get_values(gid)
                pt_val = float(vals[pt_1d_idx])

                if sname == '2t':
                    t2m_arr[s_idx, m_idx] = pt_val - 273.15
                elif sname == '10u':
                    u10_arr[s_idx, m_idx] = pt_val
                elif sname == '10v':
                    v10_arr[s_idx, m_idx] = pt_val
                elif sname == '10fg':
                    gust_arr[s_idx, m_idx] = pt_val * 3.6  # m/s -> km/h
                elif sname == 'tp':
                    raw_tp_arr[s_idx, m_idx] = max(0.0, pt_val * 1000.0)  # m -> mm
            except Exception:
                pass
            finally:
                eccodes.codes_release(gid)

    # Vent moyen et rafales
    wspd_kmh = np.sqrt(u10_arr**2 + v10_arr**2) * 3.6
    gust_kmh = np.maximum(gust_arr, wspd_kmh * 1.35)

    # Désaccumulation des précipitations en mm/h (pas de 6h)
    tp_step = np.zeros_like(raw_tp_arr)
    for t in range(n_steps):
        if t == 0:
            if n_steps > 1:
                diff = raw_tp_arr[1] - raw_tp_arr[0]
                tp_step[0] = np.clip(diff / 6.0, 0.0, 100.0)
        else:
            diff = raw_tp_arr[t] - raw_tp_arr[t - 1]
            tp_step[t] = np.clip(diff / 6.0, 0.0, 100.0)

    return {
        't2m': t2m_arr,
        'wspd': wspd_kmh,
        'gust': gust_kmh,
        'tp': tp_step
    }


def plot_diagnostic(
    lat_target: float,
    lon_target: float,
    day_num: int,
    step_idx_in_win: int,
    grib_path: Path,
    output_png: Path,
    show_plot: bool = False
):
    print("=" * 88)
    print(f"🔍 DIAGNOSTIC CLUSTERING MÉSO-SYNOPTIQUE & SURFACE AIFS | Jour J+{day_num}")
    print(f"📍 Point Cible : {lat_target:.2f}°N, {lon_target:.2f}°E")
    print(f"📦 GRIB Source : {grib_path}")
    print("=" * 88)

    if not grib_path.exists():
        raise FileNotFoundError(f"Fichier GRIB introuvable : {grib_path}")

    # 1. Chargement des cubes globaux si pas encore chargés
    if getattr(reg_mod, 'GLOBAL_T2M', None) is None or getattr(reg_mod, 'GLOBAL_MSL', None) is None:
        print("Chargement des cubes spatio-temporels de surface T2M, TCC, TP, MSLP...")
        load_global_regional_cubes(grib_path)

    ref_str, run_hour, dt_base = get_aifs_base_time(grib_path)
    day0_midnight_utc = datetime(dt_base.year, dt_base.month, dt_base.day, 0, 0, 0, tzinfo=timezone.utc)

    # 2. Détermination de la boîte régionale (~8.5° x 9°..12°)
    lat_min, lat_max, lon_min, lon_max = get_regional_map_bounds(lat_target, lon_target)
    print(f"🌐 Emprise Régionale : Lat [{lat_min:.2f}°, {lat_max:.2f}°] | Lon [{lon_min:.2f}°, {lon_max:.2f}°]")

    n_lat, n_lon = 721, 1440
    lats_full = np.linspace(90.0, -90.0, n_lat, dtype=np.float32)
    lons_full = np.linspace(-180.0, 179.75, n_lon, dtype=np.float32)

    lat_mask = (lats_full >= lat_min) & (lats_full <= lat_max)
    lon_mask = (lons_full >= lon_min) & (lons_full <= lon_max)
    lat_indices = np.where(lat_mask)[0]
    lon_indices = np.where(lon_mask)[0]

    lat_min_i = min(lat_indices[0], lat_indices[-1])
    lat_max_i = max(lat_indices[0], lat_indices[-1]) + 1
    lon_min_i = min(lon_indices[0], lon_indices[-1])
    lon_max_i = max(lon_indices[0], lon_indices[-1]) + 1

    sub_lats = lats_full[lat_min_i:lat_max_i:2]
    sub_lons = lons_full[lon_min_i:lon_max_i:2]

    # Extraction des sous-cubes (pas x membres x H x W)
    t2m_sub = reg_mod.GLOBAL_T2M[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2].astype(np.float32)
    tcc_sub = reg_mod.GLOBAL_TCC[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2].astype(np.float32)
    tp_sub = reg_mod.GLOBAL_TP[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2].astype(np.float32)
    msl_sub = reg_mod.GLOBAL_MSL[:, :, lat_min_i:lat_max_i:2, lon_min_i:lon_max_i:2].astype(np.float32)

    # 3. Sélection de la fenêtre 36h (7 pas de 6h)
    d_idx = day_num - 7
    day_midnight_00z = day_num * 24
    lon_center = (lon_min + lon_max) / 2.0
    is_mode_a = (lon_center >= 0.0)

    if is_mode_a:
        rel_offsets = [-18, -12, -6, 0, 6, 12, 18]
    else:
        rel_offsets = [-6, 0, 6, 12, 18, 24, 30]

    step_to_idx = {st: idx for idx, st in enumerate(reg_mod.GLOBAL_STEPS)}

    valid_offsets = []
    valid_win_indices = []
    for ro in rel_offsets:
        s = (day_midnight_00z + ro) - run_hour
        if s in step_to_idx:
            valid_offsets.append(ro)
            valid_win_indices.append(step_to_idx[s])

    if len(valid_win_indices) < 4:
        valid_win_indices = [idx for idx in range(min(len(reg_mod.GLOBAL_STEPS), 7))]
        valid_offsets = rel_offsets[:len(valid_win_indices)]

    win_indices = valid_win_indices
    target_steps_valid = [(day_midnight_00z + ro) - run_hour for ro in valid_offsets]

    t2m_win = t2m_sub[win_indices]
    tcc_win = tcc_sub[win_indices]
    tp_win = tp_sub[win_indices]
    msl_win = msl_sub[win_indices]

    # 4. Exécution du clustering 100% au sol
    best_k, labels, probabilities = cluster_map_scenarios_36h(t2m_win, tcc_win, tp_win, msl_win, max_k=3)

    print("\n--- RÉSULTATS DU CLUSTERING 100% SOL ---")
    print(f"📊 Nombre de Scénarios Détectés : K = {best_k}")
    for sc_id in range(best_k):
        m_list = np.where(labels == sc_id)[0]
        prob = probabilities.get(sc_id, 0.0)
        print(f"   • Scénario #{sc_id + 1} : {prob:.1f}% ({len(m_list)} membres : {list(m_list[:10])}{'...' if len(m_list) > 10 else ''})")

    # 5. Extraction rapide des variables de surface au point GPS
    print(f"\nExtraction des variables sol (T2m, Vent, Rafales, Pluie) au point GPS...")
    surf_data = load_point_surface_data_fast(grib_path, lat_target, lon_target, target_steps_valid)

    # 6. Calcul des centroïdes spatiaux pour le pas de temps sélectionné
    step_safe = min(step_idx_in_win, t2m_win.shape[0] - 1)
    chosen_step_val = target_steps_valid[step_safe] if step_safe < len(target_steps_valid) else 0
    valid_dt = day0_midnight_utc + timedelta(hours=day_midnight_00z + valid_offsets[step_safe])

    centroids_t = [np.mean(t2m_win[step_safe, labels == c], axis=0) for c in range(best_k)]
    centroids_m = [np.mean(msl_win[step_safe, labels == c], axis=0) for c in range(best_k)]
    centroids_z = [np.mean(tcc_win[step_safe, labels == c], axis=0) for c in range(best_k)]

    has_diff = (best_k >= 2)
    n_cols = max(3, best_k + (1 if has_diff else 0))

    # 7. Tracé Cartographique & Graphiques Multi-Niveaux Matplotlib
    fig = plt.figure(figsize=(6.2 * n_cols, 15.5), dpi=120)
    gs = fig.add_gridspec(3, n_cols, height_ratios=[1.6, 0.9, 1.1], hspace=0.32, wspace=0.25)

    lon_grid, lat_grid = np.meshgrid(sub_lons, sub_lats)
    target_lat_i = np.argmin(np.abs(sub_lats - lat_target))
    target_lon_i = np.argmin(np.abs(sub_lons - lon_target))

    # Échelle de température 2m commune
    t_all = t2m_win[step_safe]
    t_min_val = float(np.percentile(t_all, 2))
    t_max_val = float(np.percentile(t_all, 98))
    if t_max_val - t_min_val < 4.0:
        t_mid = (t_min_val + t_max_val) / 2.0
        t_min_val, t_max_val = t_mid - 2.5, t_mid + 2.5
    t_levels = np.linspace(t_min_val, t_max_val, 21)

    # --- LIGNE 1 : CARTES DE SURFACE ---
    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        n_m = np.sum(labels == c)

        if HAS_CARTOPY:
            ax_map = fig.add_subplot(gs[0, c], projection=ccrs.PlateCarree())
            ax_map.add_feature(cfeature.COASTLINE.with_scale('50m'), linewidth=1.1, edgecolor='black')
            ax_map.add_feature(cfeature.BORDERS.with_scale('50m'), linewidth=0.8, linestyle=':', edgecolor='#333333')
        else:
            ax_map = fig.add_subplot(gs[0, c])

        ax_map.set_extent([lon_min, lon_max, lat_min, lat_max])

        # Shading T2m
        cf = ax_map.contourf(lon_grid, lat_grid, centroids_t[c], levels=t_levels, cmap='coolwarm', extend='both', alpha=0.85)

        # Isohypses Nébulosité TCC (%)
        z_min_val, z_max_val = np.min(centroids_z[c]), np.max(centroids_z[c])
        z_levels = np.linspace(10, 90, 5)
        cz = ax_map.contour(lon_grid, lat_grid, centroids_z[c], levels=z_levels, colors='gray', linewidths=1.2, linestyles=':')
        ax_map.clabel(cz, inline=True, fmt='%d%%', fontsize=7.5, colors='gray')

        # Isobares MSLP
        m_min_val, m_max_val = np.min(centroids_m[c]), np.max(centroids_m[c])
        m_levels = np.arange(int(m_min_val // 2) * 2, int(m_max_val // 2 + 2) * 2, 2)
        cm_line = ax_map.contour(lon_grid, lat_grid, centroids_m[c], levels=m_levels, colors='black', linewidths=1.3)
        ax_map.clabel(cm_line, inline=True, fmt='%d', fontsize=8.0, colors='black')

        ax_map.plot(lon_target, lat_target, marker='*', markersize=14, color='yellow', markeredgecolor='black', markeredgewidth=1.5)

        pt_tcc = float(centroids_z[c][target_lat_i, target_lon_i])
        pt_m = float(centroids_m[c][target_lat_i, target_lon_i])
        pt_t = float(centroids_t[c][target_lat_i, target_lon_i])

        ax_map.set_title(
            f"SCÉNARIO #{c + 1} ({prob:.0f}% — {n_m} membres)\n"
            f"Au point : T2m={pt_t:.1f}°C | MSLP={pt_m:.1f} hPa | Nuages={pt_tcc:.0f}%",
            fontsize=10.0, fontweight='bold', pad=8
        )

    # Carte Différence
    if has_diff:
        diff_col = best_k
        if HAS_CARTOPY:
            ax_diff = fig.add_subplot(gs[0, diff_col], projection=ccrs.PlateCarree())
            ax_diff.add_feature(cfeature.COASTLINE.with_scale('50m'), linewidth=1.1, edgecolor='black')
            ax_diff.add_feature(cfeature.BORDERS.with_scale('50m'), linewidth=0.8, linestyle=':', edgecolor='#333333')
        else:
            ax_diff = fig.add_subplot(gs[0, diff_col])

        ax_diff.set_extent([lon_min, lon_max, lat_min, lat_max])

        dt_map = centroids_t[0] - centroids_t[1]
        dm_map = centroids_m[0] - centroids_m[1]
        dz_map = centroids_z[0] - centroids_z[1]

        max_dt_abs = max(1.5, float(np.max(np.abs(dt_map))))
        dt_diff_levels = np.linspace(-max_dt_abs, max_dt_abs, 21)

        cf_d = ax_diff.contourf(lon_grid, lat_grid, dt_map, levels=dt_diff_levels, cmap='bwr', extend='both', alpha=0.85)
        cz_d = ax_diff.contour(lon_grid, lat_grid, dz_map, colors='black', linewidths=1.3)
        ax_diff.clabel(cz_d, inline=True, fmt='%+.1f', fontsize=8.0, colors='black')
        ax_diff.plot(lon_target, lat_target, marker='*', markersize=14, color='yellow', markeredgecolor='black', markeredgewidth=1.5)

        pt_dt = float(dt_map[target_lat_i, target_lon_i])
        pt_dm = float(dm_map[target_lat_i, target_lon_i])
        pt_dz = float(dz_map[target_lat_i, target_lon_i])

        ax_diff.set_title(
            f"DIFFÉRENCE (Scénario 1 - Scénario 2)\n"
            f"Au point : ΔT2m={pt_dt:+.1f}°C | ΔMSLP={pt_dm:+.1f} hPa | ΔNuages={pt_dz:+.0f}%",
            fontsize=10.0, fontweight='bold', color='#c0392b', pad=8
        )

    # --- LIGNE 2 : ALTITUDE EVOLUTION (T850 & MSLP) ---
    time_hours = [ro for ro in valid_offsets]
    time_labels = [(day0_midnight_utc + timedelta(hours=day_midnight_00z + ro)).strftime("%Hh") for ro in valid_offsets]
    colors = ['#27ae60', '#2980b9', '#8e44ad']

    # T2m Evolution
    ax_t_evol = fig.add_subplot(gs[1, 0:n_cols//2])
    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        c_members = np.where(labels == c)[0]
        for m_idx in c_members:
            m_t_series = [t2m_win[t, m_idx, target_lat_i, target_lon_i] for t in range(len(win_indices))]
            ax_t_evol.plot(time_hours, m_t_series, color=colors[c], alpha=0.18, linewidth=1.0)

        c_med_series = [np.median(t2m_win[t, c_members, target_lat_i, target_lon_i]) for t in range(len(win_indices))]
        ax_t_evol.plot(time_hours, c_med_series, color=colors[c], linewidth=2.6, marker='o', label=f"Scénario #{c + 1} ({prob:.0f}%)")

    ax_t_evol.set_xticks(time_hours)
    ax_t_evol.set_xticklabels(time_labels, fontsize=8.5)
    ax_t_evol.set_ylabel("T2m Sol (°C)", fontsize=9.0, fontweight='bold')
    ax_t_evol.set_title("Évolution Temporelle T2m au Sol (36h)", fontsize=9.5, fontweight='bold')
    ax_t_evol.legend(loc='best', fontsize=8.0)
    ax_t_evol.grid(True, linestyle=':', alpha=0.6)

    # MSLP Evolution
    ax_m_evol = fig.add_subplot(gs[1, n_cols//2:n_cols])
    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        c_members = np.where(labels == c)[0]
        for m_idx in c_members:
            m_p_series = [msl_win[t, m_idx, target_lat_i, target_lon_i] for t in range(len(win_indices))]
            ax_m_evol.plot(time_hours, m_p_series, color=colors[c], alpha=0.18, linewidth=1.0)

        c_med_series = [np.median(msl_win[t, c_members, target_lat_i, target_lon_i]) for t in range(len(win_indices))]
        ax_m_evol.plot(time_hours, c_med_series, color=colors[c], linewidth=2.6, marker='s', label=f"Scénario #{c + 1} ({prob:.0f}%)")

    ax_m_evol.set_xticks(time_hours)
    ax_m_evol.set_xticklabels(time_labels, fontsize=8.5)
    ax_m_evol.set_ylabel("Pression MSLP (hPa)", fontsize=9.0, fontweight='bold')
    ax_m_evol.set_title("Évolution Temporelle Pression MSLP (36h)", fontsize=9.5, fontweight='bold')
    ax_m_evol.legend(loc='best', fontsize=8.0)
    ax_m_evol.grid(True, linestyle=':', alpha=0.6)

    # --- LIGNE 3 : COMPARAISON DES VARIABLES AU SOL (T2m, Vent/Rafales, Pluie) ---
    col_w = n_cols // 3

    # 1. Température à 2m (T2m)
    ax_t2m = fig.add_subplot(gs[2, 0:col_w])
    summary_text = []

    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        c_members = np.where(labels == c)[0]
        t2m_sub = surf_data['t2m'][:, c_members]  # (7, M)

        # Spaghetti
        for m_i in range(len(c_members)):
            ax_t2m.plot(time_hours, t2m_sub[:, m_i], color=colors[c], alpha=0.18, linewidth=1.0)

        t2m_p10 = np.percentile(t2m_sub, 10, axis=1)
        t2m_med = np.median(t2m_sub, axis=1)
        t2m_p90 = np.percentile(t2m_sub, 90, axis=1)

        # Shading P10-P90
        ax_t2m.fill_between(time_hours, t2m_p10, t2m_p90, color=colors[c], alpha=0.15)
        ax_t2m.plot(time_hours, t2m_med, color=colors[c], linewidth=2.8, marker='o', label=f"Scénario #{c + 1} ({prob:.0f}%)")

        tx_med = np.max(t2m_med)
        tn_med = np.min(t2m_med)
        summary_text.append(f"Scén #{c+1}: Tx={tx_med:.1f}°C, Tn={tn_med:.1f}°C")

    ax_t2m.set_xticks(time_hours)
    ax_t2m.set_xticklabels(time_labels, fontsize=8.5)
    ax_t2m.set_ylabel("Température à 2m (°C)", fontsize=9.0, fontweight='bold')
    ax_t2m.set_title(f"🌡️ Température Sol T2m au Point GPS\n" + " | ".join(summary_text), fontsize=9.5, fontweight='bold')
    ax_t2m.legend(loc='best', fontsize=8.0)
    ax_t2m.grid(True, linestyle=':', alpha=0.6)

    # 2. Vent et Rafales à 10m
    ax_wind = fig.add_subplot(gs[2, col_w:2*col_w])
    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        c_members = np.where(labels == c)[0]
        wspd_sub = surf_data['wspd'][:, c_members]
        gust_sub = surf_data['gust'][:, c_members]

        w_med = np.median(wspd_sub, axis=1)
        g_p90 = np.percentile(gust_sub, 90, axis=1)

        ax_wind.plot(time_hours, w_med, color=colors[c], linewidth=2.2, linestyle='-', marker='o', label=f"Vent #{c+1} ({prob:.0f}%)")
        ax_wind.plot(time_hours, g_p90, color=colors[c], linewidth=1.8, linestyle='--', marker='^', label=f"Rafales P90 #{c+1}")

    ax_wind.set_xticks(time_hours)
    ax_wind.set_xticklabels(time_labels, fontsize=8.5)
    ax_wind.set_ylabel("Vitesse du Vent (km/h)", fontsize=9.0, fontweight='bold')
    ax_wind.set_title("💨 Vent Moyen & Rafales Max à 10m", fontsize=9.5, fontweight='bold')
    ax_wind.legend(loc='best', fontsize=7.5)
    ax_wind.grid(True, linestyle=':', alpha=0.6)

    # 3. Précipitations au Sol
    ax_tp = fig.add_subplot(gs[2, 2*col_w:n_cols])
    bar_width = 1.6
    offsets_bars = np.linspace(-1.8, 1.8, best_k)

    for c in range(best_k):
        prob = probabilities.get(c, 0.0)
        c_members = np.where(labels == c)[0]
        tp_sub = surf_data['tp'][:, c_members]

        tp_med = np.median(tp_sub, axis=1)
        tp_prob = np.mean(tp_sub > 0.1, axis=1) * 100.0

        bar_positions = np.array(time_hours) + offsets_bars[c]
        ax_tp.bar(bar_positions, tp_med, width=bar_width, color=colors[c], alpha=0.75, label=f"Pluie #{c+1} ({prob:.0f}%)")

        for bp, tm, pp in zip(bar_positions, tp_med, tp_prob):
            if tm > 0.2 or pp >= 25.0:
                ax_tp.text(bp, tm + 0.1, f"{pp:.0f}%", ha='center', va='bottom', fontsize=7.5, color=colors[c], fontweight='bold')

    ax_tp.set_xticks(time_hours)
    ax_tp.set_xticklabels(time_labels, fontsize=8.5)
    ax_tp.set_ylabel("Précipitations (mm/h)", fontsize=9.0, fontweight='bold')
    ax_tp.set_title("🌧️ Précipitations Médianes & Risque (PoP %)", fontsize=9.5, fontweight='bold')
    ax_tp.legend(loc='best', fontsize=8.0)
    ax_tp.grid(True, linestyle=':', alpha=0.6)

    fig.suptitle(
        f"DIAGNOSTIC SYNOPTIQUE & TEMPS SENSIBLE AU SOL — Point ({lat_target:.2f}°N, {lon_target:.2f}°E) | Jour J+{day_num} ({valid_dt.strftime('%d/%m/%Y')})\n"
        f"Rangée 1 : Cartes Méso-Synoptiques (T2m, MSLP, Nuages) | Rangée 2 : Évolution Sol 36h (T2m & MSLP) | Rangée 3 : Météo Sensible au Point (T2m, Vent/Rafales, Pluie)",
        fontsize=12.0, fontweight='bold', y=0.99
    )

    output_png.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(output_png, bbox_inches='tight', dpi=130)
    print(f"\n✅ Diagnostic complet (Altitude + Sol) enregistré : {output_png}")

    if show_plot:
        plt.show()

    plt.close(fig)


if __name__ == '__main__':
    args = parse_args()
    plot_diagnostic(
        lat_target=args.lat,
        lon_target=args.lon,
        day_num=args.day,
        step_idx_in_win=args.step_idx,
        grib_path=Path(args.grib),
        output_png=Path(args.output),
        show_plot=args.show
    )
