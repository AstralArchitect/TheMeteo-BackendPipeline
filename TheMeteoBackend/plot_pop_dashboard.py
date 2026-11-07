#!/usr/bin/env python3
"""
Dashboard de Probabilité de Précipitations (PoP) AROME + PE-AROME :
Combinaison du Membre 0 Déterministe (Hourly réel) et des 8 Membres Perturbés d'Ensemble.

Fonctionnalités :
  1. Chargement du Membre 0 Déterministe (AROME SP1) à pas horaire réel (H+01 à H+24).
  2. Chargement des 8 membres PE-AROME (PEARO001..PEARO008) à pas de 3h.
  3. Désagrégation horaire physique des membres d'ensemble guidée par le profil du membre 0.
  4. Calcul de PoP par voisinage spatial (Neighborhood Ensemble / Roberts-Lean, 5x5 ~ 12.5 km)
     intégrant les 9 membres (Membre 0 + Membres 1..8).
  5. Affichage double panneau :
     - À gauche : Courbe temporelle horaire de la PoP (%) + intensité du membre 0 + dispersion.
     - À droite : Carte 2D de la France montrant le champ de PoP (%) avec repère du point choisi.
  6. Export PNG haute définition et option d'export HTML interactif.
"""

import os
import sys
import glob
import argparse
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Tuple, List, Optional

import numpy as np
from scipy.ndimage import uniform_filter
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
import xarray as xr


# Coordonnées des principales villes françaises pour sélection rapide
CITIES_PRESETS = {
    "paris": {"name": "Paris", "lat": 48.8566, "lon": 2.3522},
    "toulouse": {"name": "Toulouse", "lat": 43.6047, "lon": 1.4442},
    "lyon": {"name": "Lyon", "lat": 45.7640, "lon": 4.8357},
    "marseille": {"name": "Marseille", "lat": 43.2965, "lon": 5.3698},
    "nice": {"name": "Nice", "lat": 43.7102, "lon": 7.2620},
    "bordeaux": {"name": "Bordeaux", "lat": 44.8378, "lon": -0.5792},
    "nantes": {"name": "Nantes", "lat": 47.2184, "lon": -1.5536},
    "strasbourg": {"name": "Strasbourg", "lat": 48.5734, "lon": 7.7521},
    "brest": {"name": "Brest", "lat": 48.3904, "lon": -4.4861},
    "lille": {"name": "Lille", "lat": 50.6292, "lon": 3.0573},
    "montpellier": {"name": "Montpellier", "lat": 43.6108, "lon": 3.8767},
    "perpignan": {"name": "Perpignan", "lat": 42.6887, "lon": 2.8948},
    "ajaccio": {"name": "Ajaccio", "lat": 41.9192, "lon": 8.7386},
}


def load_deterministic_hourly_run0(sp1_dir: Path) -> Tuple[np.ndarray, np.ndarray, np.ndarray, datetime]:
    """
    Charge les 4 tranches SP1 (00H06H, 07H12H, 13H18H, 19H24H) du Membre 0 Déterministe.
    Retourne :
      - hourly_rate : matrice [24, n_lat, n_lon] des précipitations horaires réelles (mm/h)
      - lats, lons : grilles de coordonnées
      - base_run_dt : date/heure du run (ex: 2026-10-02 09:00:00)
    """
    sp1_files = sorted(list(sp1_dir.glob("arome__0025__SP1__*__*.grib2")))
    if not sp1_files:
        raise FileNotFoundError(f"Aucun fichier SP1 trouvé dans {sp1_dir}")

    datasets = []
    for f in sp1_files:
        ds = xr.open_dataset(f, engine="cfgrib", filter_by_keys={"shortName": "tp"})
        datasets.append(ds.tp)

    tp_concat = xr.concat(datasets, dim="step")
    lats = tp_concat.latitude.values
    lons = tp_concat.longitude.values
    base_run_dt = tp_concat.time.values

    if isinstance(base_run_dt, np.ndarray):
        base_run_dt = base_run_dt.item()
    try:
        base_dt = datetime.fromtimestamp(int(base_run_dt.astype('int64') // 10**9), timezone.utc).replace(tzinfo=None)
    except Exception:
        base_dt = datetime(2026, 10, 2, 9, 0, 0)

    # Calcul des tranches horaires (différentiation cumulée)
    tp_raw = np.nan_to_num(tp_concat.values[:24], nan=0.0)
    hourly_rate = np.zeros_like(tp_raw, dtype=np.float32)
    hourly_rate[0] = tp_raw[0]
    hourly_rate[1:] = np.maximum(0.0, tp_raw[1:] - tp_raw[:-1])

    return hourly_rate, lats, lons, base_dt


def load_pearo_ensemble_members(pearo_dir: Path, target_shape: Tuple[int, int]) -> np.ndarray:
    """
    Charge les 8 membres PEARO (PEARO001..PEARO008) pour les 8 échéances (H03..H24).
    Retourne :
      - pearo_3h : matrice [8_members, 8_steps, n_lat, n_lon] en mm/3h
    """
    n_members = 8
    n_steps = 8
    pearo_3h = np.zeros((n_members, n_steps, target_shape[0], target_shape[1]), dtype=np.float32)

    step_names = [f"H{h:02d}h" for h in [3, 6, 9, 12, 15, 18, 21, 24]]

    for m_idx in range(1, n_members + 1):
        m_str = f"PEARO{m_idx:03d}"
        m_dir = pearo_dir / m_str
        for s_idx, s_name in enumerate(step_names):
            matches = list(m_dir.glob(f"arome_precip_member{m_idx:02d}_{s_name}_*.grib2"))
            if matches:
                ds = xr.open_dataset(matches[0], engine="cfgrib")
                var_name = "tirf" if "tirf" in ds.data_vars else list(ds.data_vars.keys())[0]
                vals = np.nan_to_num(ds[var_name].values, nan=0.0)
                pearo_3h[m_idx - 1, s_idx] = vals.astype(np.float32)

    return pearo_3h


def disaggregate_pearo_to_hourly(
    pearo_3h: np.ndarray,          # [8_members, 8_steps_3h, lat, lon]
    det_hourly_rate: np.ndarray    # [24_hours, lat, lon]
) -> np.ndarray:
    """
    Désagrège les 8 membres PEARO de pas 3h vers un pas horaire (1h)
    en utilisant le profil temporel du membre 0 déterministe comme guide physique.
    Si le membre 0 est à 0 mm mais qu'un membre d'ensemble a de la pluie,
    la pluie est répartie uniformément (1/3 par heure).
    Retourne :
      - pearo_hourly : [8_members, 24_hours, lat, lon]
    """
    n_members = pearo_3h.shape[0]
    n_lat, n_lon = det_hourly_rate.shape[1], det_hourly_rate.shape[2]
    pearo_hourly = np.zeros((n_members, 24, n_lat, n_lon), dtype=np.float32)

    # 8 blocs de 3 heures
    for block_idx in range(8):
        h_start = block_idx * 3
        h_end = h_start + 3
        
        # Somme du déterministe sur ce bloc de 3h
        det_block_sum = np.sum(det_hourly_rate[h_start:h_end], axis=0) # [lat, lon]
        has_det_signal = det_block_sum > 0.01

        for sub_h in range(3):
            hour_idx = h_start + sub_h
            det_h_rate = det_hourly_rate[hour_idx]
            
            # Poids guidé par le déterministe
            det_weight = np.where(has_det_signal, det_h_rate / np.maximum(det_block_sum, 1e-4), 1.0 / 3.0)

            for m in range(n_members):
                member_3h_val = pearo_3h[m, block_idx]
                pearo_hourly[m, hour_idx] = member_3h_val * det_weight

    return pearo_hourly


def compute_spatial_pop_grids(
    det_hourly: np.ndarray,        # [24, lat, lon] (Membre 0)
    pearo_hourly: np.ndarray,      # [8, 24, lat, lon] (Membres 1..8)
    threshold_mm: float = 0.1,
    neighborhood_size: int = 5
) -> np.ndarray:
    """
    Calcule la matrice PoP horaire 3D [24, lat, lon] pour les 24 heures
    combinant les 9 membres (Run 0 + Membres 1..8) avec ancrage local direct et risque de voisinage.
    """
    from scipy.ndimage import maximum_filter
    n_hours, ny, nx = det_hourly.shape
    nb_pearo = pearo_hourly.shape[0]
    pop_grids = np.zeros((n_hours, ny, nx), dtype=np.float32)

    def _member_score(precip_2d: np.ndarray) -> np.ndarray:
        p_clean = np.maximum(0.0, np.nan_to_num(precip_2d, nan=0.0))
        hit = (p_clean >= threshold_mm).astype(np.float32)
        s_local = np.where(
            p_clean >= threshold_mm,
            0.65 + 0.32 * (1.0 - np.exp(-np.maximum(0.0, p_clean - threshold_mm) / 0.40)),
            0.0
        ).astype(np.float32)
        f_neigh = uniform_filter(hit, size=neighborhood_size, mode="reflect")
        max_tp = maximum_filter(p_clean, size=neighborhood_size, mode="reflect")
        vicinity = np.clip(f_neigh * 2.5, 0.0, 1.0) * (0.40 + 0.55 * (1.0 - np.exp(-max_tp / 0.60)))
        return np.maximum(s_local, vicinity)

    w_0 = 0.35
    w_ens = 0.65 / float(nb_pearo) if nb_pearo > 0 else 0.0

    raw_pop = np.zeros((n_hours, ny, nx), dtype=np.float32)
    for h in range(n_hours):
        s_0 = _member_score(det_hourly[h])
        if nb_pearo > 0:
            ens_sum = w_0 * s_0
            for m in range(nb_pearo):
                ens_sum += w_ens * _member_score(pearo_hourly[m, h])
            s_local_0 = np.where(
                det_hourly[h] >= threshold_mm,
                0.65 + 0.32 * (1.0 - np.exp(-np.maximum(0.0, det_hourly[h] - threshold_mm) / 0.40)),
                0.0
            )
            raw_pop[h] = np.clip(np.maximum(0.70 * s_local_0, ens_sum), 0.0, 1.0) * 100.0
        else:
            raw_pop[h] = np.clip(s_0, 0.0, 1.0) * 100.0

    # Lissage temporel conservateur (+/- 1h)
    for h in range(n_hours):
        h_prev = max(0, h - 1)
        h_next = min(n_hours - 1, h + 1)
        smooth = 0.20 * raw_pop[h_prev] + 0.60 * raw_pop[h] + 0.20 * raw_pop[h_next]
        pop_grids[h] = np.maximum(0.85 * raw_pop[h], smooth)

    return pop_grids


def generate_pop_dashboard(
    sp1_dir: Path,
    pearo_dir: Path,
    target_lat: float,
    target_lon: float,
    location_name: str = "Point Choisi",
    display_hour: Optional[int] = None,
    output_png: Path = Path("pop_dashboard.png"),
    threshold_mm: float = 0.1,
    neighborhood: int = 5
) -> Dict[str, Any]:
    """
    Génère la figure du tableau de bord PoP :
    - Panneau gauche : Courbe PoP horaire pour le point choisi.
    - Panneau droit : Carte 2D de la France à l'échéance sélectionnée.
    """
    print("Chargement du Membre 0 Déterministe SP1 (hourly réel)...", flush=True)
    det_hourly, lats, lons, base_dt = load_deterministic_hourly_run0(sp1_dir)

    print("Chargement des 8 Membres PE-AROME (pas de 3h)...", flush=True)
    pearo_3h = load_pearo_ensemble_members(pearo_dir, target_shape=(len(lats), len(lons)))

    print("Désagrégation horaire des 8 membres guidée par le profil du Membre 0...", flush=True)
    pearo_hourly = disaggregate_pearo_to_hourly(pearo_3h, det_hourly)

    print(f"Calcul des grilles PoP spatiales 2D (voisinage {neighborhood}x{neighborhood} mailles ~12.5km)...", flush=True)
    pop_grids = compute_spatial_pop_grids(det_hourly, pearo_hourly, threshold_mm=threshold_mm, neighborhood_size=neighborhood)

    # Trouver l'index de grille le plus proche du point cible
    y_idx = int(np.argmin(np.abs(lats - target_lat)))
    x_idx = int(np.argmin(np.abs(lons - target_lon)))
    actual_lat = float(lats[y_idx])
    actual_lon = float(lons[x_idx])

    # Extraire les séries temporelles pour ce point
    pop_timeseries = pop_grids[:, y_idx, x_idx]
    det_timeseries = det_hourly[:, y_idx, x_idx]

    # Séries de tous les membres au point [9, 24]
    all_members_series = np.zeros((9, 24), dtype=np.float32)
    all_members_series[0] = det_timeseries
    all_members_series[1:] = pearo_hourly[:, :, y_idx, x_idx]

    ens_mean = np.mean(all_members_series, axis=0)
    ens_p25 = np.percentile(all_members_series, 25, axis=0)
    ens_p75 = np.percentile(all_members_series, 75, axis=0)
    ens_max = np.max(all_members_series, axis=0)

    # Heure de la carte : heure du pic de PoP si non spécifiée
    if display_hour is None or not (1 <= display_hour <= 24):
        display_hour = int(np.argmax(pop_timeseries)) + 1
    display_step_idx = display_hour - 1

    valid_dts = [base_dt + timedelta(hours=h) for h in range(1, 25)]
    hours_labels = [f"H+{h:02d}" for h in range(1, 25)]

    # ==============================================================================
    # CRÉATION DU GRAPHIQUE DOUBLE PANNEAU
    # ==============================================================================
    fig = plt.figure(figsize=(18, 8), dpi=140, facecolor="#0f172a")
    gs = fig.add_gridspec(1, 2, width_ratios=[1.2, 1.0], wspace=0.22)

    # Style sombre moderne
    plt.rcParams['text.color'] = '#f8fafc'
    plt.rcParams['axes.labelcolor'] = '#cbd5e1'
    plt.rcParams['xtick.color'] = '#94a3b8'
    plt.rcParams['ytick.color'] = '#94a3b8'

    # ------------------------------------------------------------------------------
    # PANNEAU GAUCHE : COURBE DE POP HORAIRE (POINT CHOISI)
    # ------------------------------------------------------------------------------
    ax1 = fig.add_subplot(gs[0, 0])
    ax1.set_facecolor("#1e293b")

    # Axe de gauche : Probabilité de précipitation (%)
    x_axis = np.arange(1, 25)
    
    # Remplissage dégradé PoP
    ax1.fill_between(x_axis, 0, pop_timeseries, color="#38bdf8", alpha=0.35, label="Probabilité de Pluie (PoP)")
    line_pop, = ax1.plot(x_axis, pop_timeseries, color="#0284c7", linewidth=2.8, marker="o", markersize=4.5)

    # Ligne verticale indiquant l'heure sélectionnée sur la carte
    ax1.axvline(display_hour, color="#f43f5e", linestyle="--", linewidth=2.0, alpha=0.9, label=f"Échéance Carte (H+{display_hour:02d}h)")

    ax1.set_xlim(0.5, 24.5)
    ax1.set_ylim(0, 105)
    ax1.set_xticks(x_axis[::2])
    ax1.set_xticklabels([f"H+{h:02d}\n{valid_dts[h-1].strftime('%Hh')}" for h in x_axis[::2]], fontsize=9)
    ax1.set_ylabel("Probabilité de Précipitation (%)", color="#38bdf8", fontsize=11, fontweight="bold")
    ax1.grid(True, linestyle=":", color="#334155", alpha=0.7)

    # Axe de droite (TwinX) : Intensités des membres (mm/h)
    ax2 = ax1.twinx()
    ax2.set_facecolor("none")
    max_precip_y = max(float(ens_max.max()), float(det_timeseries.max()), 1.0) * 1.35
    ax2.set_ylim(0, max_precip_y)

    # Enveloppe d'ensemble min-max / p25-p75
    ax2.fill_between(x_axis, ens_p25, ens_p75, color="#10b981", alpha=0.20, label="Dispersion Ensemble (p25-p75)")
    line_det, = ax2.plot(x_axis, det_timeseries, color="#fbbf24", linewidth=2.2, linestyle="-", marker="s", markersize=4, label="Membre 0 Déterministe (SP1, mm/h)")

    ax2.set_ylabel("Intensité de Précipitation (mm/h)", color="#fbbf24", fontsize=11, fontweight="bold")

    # Titre et légende combinée
    peak_pop = float(np.max(pop_timeseries))
    cumul_det = float(np.sum(det_timeseries))
    ax1.set_title(
        f"Prevision Probabiliste Horaire : {location_name} ({actual_lat:.2f}N, {actual_lon:.2f}E)\n"
        f"Run Initial : {base_dt.strftime('%d/%m/%Y %H:00 UTC')} | Pic PoP : {peak_pop:.0f}% | Cumul Deterministe : {cumul_det:.1f} mm",
        fontsize=12, pad=12, fontweight="bold", color="#f8fafc"
    )

    lines_left, labels_left = ax1.get_legend_handles_labels()
    lines_right, labels_right = ax2.get_legend_handles_labels()
    ax1.legend(lines_left + lines_right, labels_left + labels_right, loc="upper left", framealpha=0.75, facecolor="#0f172a", edgecolor="#334155", fontsize=9)

    # ------------------------------------------------------------------------------
    # PANNEAU DROIT : CARTE SPATIALE 2D DE POP (FRANCE METROPOLITAINE)
    # ------------------------------------------------------------------------------
    ax_map = fig.add_subplot(gs[0, 1])
    ax_map.set_facecolor("#1e293b")

    # Masque / Découpage France métropolitaine
    lat_mask = (lats >= 41.0) & (lats <= 51.5)
    lon_mask = (lons >= -5.5) & (lons <= 9.5)
    
    sub_lats = lats[lat_mask]
    sub_lons = lons[lon_mask]
    pop_slice = pop_grids[display_step_idx][np.ix_(lat_mask, lon_mask)]

    # Colormap PoP de Météo-France / OMM
    cmap = plt.cm.Blues
    norm = mcolors.Normalize(vmin=0, vmax=100)

    # Affichage du champ raster
    mesh = ax_map.pcolormesh(
        sub_lons, sub_lats, pop_slice,
        cmap=cmap, norm=norm, shading="auto"
    )

    # Lignes de contours de probabilités (30%, 60%, 80%)
    try:
        cs = ax_map.contour(sub_lons, sub_lats, pop_slice, levels=[30, 60, 80], colors=["#38bdf8", "#0284c7", "#1e3a8a"], linewidths=1.2, alpha=0.85)
        ax_map.clabel(cs, inline=True, fontsize=8, fmt="%d%%")
    except Exception:
        pass

    # Marqueur distinctif de la commune sélectionnée
    ax_map.plot(actual_lon, actual_lat, marker="*", markersize=14, color="#f43f5e", markeredgecolor="#ffffff", markeredgewidth=1.2, zorder=5)
    ax_map.text(actual_lon + 0.25, actual_lat + 0.15, f"{location_name}\n({pop_timeseries[display_step_idx]:.0f}%)", color="#ffffff", fontweight="bold", fontsize=10, bbox=dict(boxstyle="round,pad=0.2", facecolor="#f43f5e", alpha=0.85, edgecolor="none"), zorder=6)

    # Cadre géographique France
    ax_map.set_xlim(-5.5, 9.5)
    ax_map.set_ylim(41.2, 51.3)
    ax_map.set_aspect("equal")
    ax_map.set_xlabel("Longitude (E)", fontsize=10)
    ax_map.set_ylabel("Latitude (N)", fontsize=10)

    target_valid_dt = valid_dts[display_step_idx]
    ax_map.set_title(
        f"Carte PoP France - Echeance H+{display_hour:02d}h\n"
        f"Valide le {target_valid_dt.strftime('%d/%m/%Y a %H:00 UTC')} (Seuil >= {threshold_mm} mm/h)",
        fontsize=12, pad=12, fontweight="bold", color="#f8fafc"
    )

    # Barre de couleur (Colorbar)
    cbar = fig.colorbar(mesh, ax=ax_map, orientation="vertical", fraction=0.046, pad=0.04)
    cbar.set_label("Probabilité de Précipitations (%)", color="#cbd5e1", fontsize=10, fontweight="bold")
    cbar.ax.tick_params(labelsize=9, colors="#cbd5e1")

    # Enregistrement
    output_png.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(output_png, bbox_inches="tight", facecolor=fig.get_facecolor())
    plt.close(fig)
    print(f"✓ Tableau de bord sauvegardé avec succès dans : {output_png.resolve()}")

    return {
        "location": location_name,
        "lat": actual_lat,
        "lon": actual_lon,
        "display_hour": display_hour,
        "peak_pop": peak_pop,
        "det_cumul": cumul_det,
        "pop_timeseries": pop_timeseries.tolist(),
        "det_timeseries": det_timeseries.tolist(),
        "valid_dates": [d.strftime("%Y-%m-%d %H:%M") for d in valid_dts],
        "output_image": str(output_png.resolve())
    }


def main():
    parser = argparse.ArgumentParser(
        description="Génère un tableau de bord PoP double panneau : Courbe horaire locale + Carte 2D spatiale France."
    )
    parser.add_argument("--city", type=str, default="paris", help=f"Ville prédéfinie ({', '.join(CITIES_PRESETS.keys())})")
    parser.add_argument("--lat", type=float, default=None, help="Latitude personnalisée")
    parser.add_argument("--lon", type=float, default=None, help="Longitude personnalisée")
    parser.add_argument("--name", type=str, default=None, help="Nom personnalisé de l'emplacement")
    parser.add_argument("--hour", type=int, default=None, help="Échéance horaire (1 à 24) affichée sur la carte (par défaut: heure du pic de PoP)")
    parser.add_argument("--threshold", type=float, default=0.1, help="Seuil de précipitation en mm/h (défaut: 0.1 mm/h)")
    parser.add_argument("--neighborhood", type=int, default=5, help="Taille de la boîte de voisinage spatial (défaut: 5x5 ~12.5 km)")
    parser.add_argument("--sp1-dir", type=str, default="data/arome/raw/DETERMINISTIC_09Z", help="Dossier des fichiers SP1 déterministes (Membre 0)")
    parser.add_argument("--pearo-dir", type=str, default="data/test_arome_pearo_precip", help="Dossier des membres d'ensemble PEARO")
    parser.add_argument("--output", type=str, default="data/pop_dashboard.png", help="Chemin du fichier image PNG généré")

    args = parser.parse_args()

    # Résolution des coordonnées
    city_key = args.city.strip().lower()
    if args.lat is not None and args.lon is not None:
        target_lat = args.lat
        target_lon = args.lon
        location_name = args.name or f"Point ({target_lat:.2f}N, {target_lon:.2f}E)"
    elif city_key in CITIES_PRESETS:
        info = CITIES_PRESETS[city_key]
        target_lat = info["lat"]
        target_lon = info["lon"]
        location_name = info["name"]
    else:
        print(f"⚠️ Ville '{args.city}' inconnue. Utilisation de Paris par défaut.")
        info = CITIES_PRESETS["paris"]
        target_lat = info["lat"]  
        target_lon = info["lon"]
        location_name = info["name"]

    generate_pop_dashboard(
        sp1_dir=Path(args.sp1_dir),
        pearo_dir=Path(args.pearo_dir),
        target_lat=target_lat,
        target_lon=target_lon,
        location_name=location_name,
        display_hour=args.hour,
        output_png=Path(args.output),
        threshold_mm=args.threshold,
        neighborhood=args.neighborhood
    )


if __name__ == "__main__":
    main()
