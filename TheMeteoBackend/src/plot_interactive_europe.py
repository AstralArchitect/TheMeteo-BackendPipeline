#!/usr/bin/env python3
"""
Visualisateur Interactif TheMeteo Europe — Carte Dynamique H+00..H+48 & Timeline Multi-Modèles.
Contrôles :
  • Clic souris sur la carte : Sélectionne un point GPS et trace les graphiques Court/Moyen/Long terme.
  • Slider temporel (bas) : Déplace l'échéance de la carte de H+00 à H+48.
  • Boutons [◀ -1h], [Play/Pause ⏯], [+1h ▶] : Anime ou avance pas à pas.
  • Raccourcis Clavier :
      - Flèche Droite / Gauche : +1h / -1h
      - Page Down / Page Up   : +6h / -6h
      - Espace                : Lecture / Pause de l'animation
"""

import sys
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Tuple, Dict, Any
import numpy as np

try:
    from src.utils.rounding import round_half_up_int
except ImportError:
    from utils.rounding import round_half_up_int
import matplotlib.pyplot as plt
from matplotlib.gridspec import GridSpec
from matplotlib.widgets import Slider, Button

# Tentative d'importation de Cartopy pour un tracé cartographique professionnel
import cartopy.crs as ccrs
import cartopy.feature as cfeature

project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    from src.build_variable_mesh_forecast import (
        FORECAST_POINT_DTYPE,
        LAT_MIN_EU, LAT_MAX_EU, LON_MIN_EU, LON_MAX_EU,
        N_LAT_EU, N_LON_EU,
        N_HOURLY_STEPS, N_MEDIUM_STEPS, N_LONG_DAYS, MAX_SCENARIOS
    )
except ImportError:
    try:
        from build_variable_mesh_forecast import (
            FORECAST_POINT_DTYPE,
            LAT_MIN_EU, LAT_MAX_EU, LON_MIN_EU, LON_MAX_EU,
            N_LAT_EU, N_LON_EU,
            N_HOURLY_STEPS, N_MEDIUM_STEPS, N_LONG_DAYS, MAX_SCENARIOS
        )
    except ImportError:
        N_LAT_EU, N_LON_EU = 153, 281
        LAT_MIN_EU, LAT_MAX_EU = 34.0, 72.0
        LON_MIN_EU, LON_MAX_EU = -25.0, 45.0
        N_HOURLY_STEPS, N_MEDIUM_STEPS, N_LONG_DAYS, MAX_SCENARIOS = 49, 37, 8, 5


VARIABLES_CONFIG = {
    'temperature': {
        'label': 'Température à 2m',
        'unit': '°C',
        'cmap': 'coolwarm',
        'vmin': -10.0,
        'vmax': 35.0,
        'field': 'temperature',
        'scale': 1.0,
        'key': '1',
        'btn_label': '[1] Temp.',
    },
    'apparent_temperature': {
        'label': 'Température ressentie',
        'unit': '°C',
        'cmap': 'coolwarm',
        'vmin': -10.0,
        'vmax': 35.0,
        'field': 'apparent_temperature',
        'scale': 1.0,
        'key': '2',
        'btn_label': '[2] Ressentie',
    },
    'total_precipitation': {
        'label': 'Précipitations horaires',
        'unit': 'mm/h',
        'cmap': 'YlGnBu',
        'vmin': 0.0,
        'vmax': 12.0,
        'field': 'total_precipitation',
        'scale': 1.0,
        'key': '3',
        'btn_label': '[3] Pluie',
    },
    'wind_speed': {
        'label': 'Vitesse du vent (10m)',
        'unit': 'km/h',
        'cmap': 'viridis',
        'vmin': 0.0,
        'vmax': 100.0,
        'field': 'wind_speed',
        'scale': 3.6,  # m/s -> km/h
        'key': '4',
        'btn_label': '[4] Vent',
    },
    'wind_gust_speed': {
        'label': 'Rafales maximales (10m)',
        'unit': 'km/h',
        'cmap': 'plasma',
        'vmin': 0.0,
        'vmax': 130.0,
        'field': 'wind_gust_speed',
        'scale': 3.6,  # m/s -> km/h
        'key': '5',
        'btn_label': '[5] Rafales',
    },
    'pressure': {
        'label': 'Pression au niveau de la mer (MSL)',
        'unit': 'hPa',
        'cmap': 'Spectral_r',
        'vmin': 980.0,
        'vmax': 1035.0,
        'field': 'pressure',
        'scale': 1.0,
        'key': '6',
        'btn_label': '[6] Pression',
    },
    'total_cloud_cover': {
        'label': 'Nébulosité totale',
        'unit': '%',
        'cmap': 'bone_r',
        'vmin': 0.0,
        'vmax': 100.0,
        'field': 'total_cloud_cover',
        'scale': 1.0,
        'key': '7',
        'btn_label': '[7] Nuages',
    },
    'relative_humidity': {
        'label': 'Humidité relative',
        'unit': '%',
        'cmap': 'Blues',
        'vmin': 20.0,
        'vmax': 100.0,
        'field': 'relative_humidity',
        'scale': 1.0,
        'key': '8',
        'btn_label': '[8] Humidité',
    },
    'probability_of_thunderstorm': {
        'label': "Probabilité d'orage (Ensemble)",
        'unit': '%',
        'cmap': 'YlOrRd',
        'vmin': 0.0,
        'vmax': 100.0,
        'field': 'probability_of_thunderstorm',
        'scale': 1.0,
        'key': '9',
        'btn_label': '[9] Orages',
    },
    'probability_of_precip': {
        'label': 'Probabilité de pluie (Ensemble)',
        'unit': '%',
        'cmap': 'YlGnBu',
        'vmin': 0.0,
        'vmax': 100.0,
        'field': 'probability_of_precip',
        'scale': 1.0,
        'key': '0',
        'btn_label': '[0] Risque Pluie',
    },
}


class InteractiveEuropeForecastViewer:
    """Interface interactive Matplotlib avec carte d'Europe multi-variables et timeline de prévision."""

    def __init__(self, data_path: str = "data/themeteo_europe_forecast.npy"):
        self.data_path = Path(data_path)
        if not self.data_path.exists():
            raise FileNotFoundError(
                f"Fichier de prévision Europe introuvable : {self.data_path}\n"
                f"Veuillez exécuter d'abord : python -m src.build_variable_mesh_forecast"
            )

        print(f"Chargement de la matrice Europe ({self.data_path})...")
        self.data = np.load(self.data_path, mmap_mode='r')

        self.metadata = {}
        meta_p = self.data_path.parent / "themeteo_europe_forecast_metadata.json"
        if meta_p.exists():
            try:
                with open(meta_p, 'r', encoding='utf-8') as f:
                    self.metadata = json.load(f)
            except Exception:
                pass

        self.lats = np.linspace(LAT_MAX_EU, LAT_MIN_EU, N_LAT_EU)
        self.lons = np.linspace(LON_MIN_EU, LON_MAX_EU, N_LON_EU)
        self.lon_grid, self.lat_grid = np.meshgrid(self.lons, self.lats)

        self.is_arome_mask = self.data['is_arome_domain']
        self.curr_step = 0
        self.max_steps = self.data['short_term'].shape[2] if self.data['short_term'].ndim == 3 else N_HOURLY_STEPS
        self.arome_offset = self.metadata.get('time_offset_hours', 0)

        # Variable active par défaut : Température
        self.current_var = 'temperature'

        # Chargement de la couche native haute résolution AROME (717 x 1121)
        self.arome_data = None
        self.arome_lats = None
        self.arome_lons = None
        self.arome_pcm = None
        self.pressure_contours = None

        arome_path = self.data_path.parent / "arome_final.npy"
        if arome_path.exists():
            try:
                self.arome_data = np.load(arome_path, mmap_mode='r')
                if self.arome_data.ndim == 3 and self.arome_data.shape[0] > self.arome_data.shape[2]:
                    self.arome_data = np.transpose(self.arome_data, (2, 0, 1))
                sample_a = self.arome_data[0]
                self.arome_lats = sample_a['latitude']
                self.arome_lons = sample_a['longitude']
                print(f"✅ Couche native AROME Haute Résolution détectée ({self.arome_lats.shape[0]}x{self.arome_lons.shape[-1]} points) | Offset: +{self.arome_offset}h")
            except Exception as e:
                print(f"ℹ️ AROME Haute Résolution non chargé : {e}")

        # Date de référence du run de base
        self.base_datetime = None
        ifs_run_str = self.metadata.get('ifs_run_datetime', '')
        if ifs_run_str:
            try:
                clean_str = ifs_run_str.replace('Z', '+00:00')
                self.base_datetime = datetime.fromisoformat(clean_str)
            except Exception:
                pass
        if self.base_datetime is None:
            self.base_datetime = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

        # Point initial : Paris
        self.curr_y = int(np.argmin(np.abs(self.lats - 48.8566)))
        self.curr_x = int(np.argmin(np.abs(self.lons - 2.3522)))

        self.is_playing = False
        self.timer = None
        self.time_indicator = None
        self.var_buttons = {}
        self.cbar = None

        self._setup_ui()

    def get_valid_time(self, step_hours: int) -> datetime:
        """Retourne la date/heure UTC valide pour un pas donné."""
        return self.base_datetime + timedelta(hours=int(step_hours))

    def format_valid_time(self, step_hours: int, compact: bool = False) -> str:
        """Formate la date/heure UTC de manière lisible (ex: Lun 24/08 14h UTC)."""
        dt = self.get_valid_time(step_hours)
        days_fr = ['Lun', 'Mar', 'Mer', 'Jeu', 'Ven', 'Sam', 'Dim']
        day_name = days_fr[dt.weekday()]
        if compact:
            return f"{day_name} {dt.strftime('%d/%m %Hh')}"
        return f"{day_name} {dt.strftime('%d/%m/%Y %H:00 UTC')}"

    def _setup_ui(self):
        """Initialise la fenêtre interactive et la disposition des graphiques."""
        plt.style.use('seaborn-v0_8-darkgrid' if 'seaborn-v0_8-darkgrid' in plt.style.available else 'default')
        self.fig = plt.figure(figsize=(19, 10.5))
        self.fig.canvas.manager.set_window_title("TheMeteo — Explorateur Multi-Variables Europe & Haute Résolution")

        # Disposition : Colonne gauche (Carte + Sélecteur + Contrôles) | Colonne droite (3 Panneaux Météogrammes)
        self.gs = GridSpec(3, 2, figure=self.fig, width_ratios=[1.2, 1.1], height_ratios=[1.0, 1.0, 1.0], bottom=0.10, top=0.91, left=0.04, right=0.97, hspace=0.35, wspace=0.22)

        # 1. Axe Carte Europe
        self.ax_map = self.fig.add_subplot(self.gs[:, 0], projection=ccrs.PlateCarree())

        # 2. Axes de la Timeline de Prévision
        self.ax_short_t = self.fig.add_subplot(self.gs[0, 1])
        self.ax_short_p = self.ax_short_t.twinx()

        self.ax_med = self.fig.add_subplot(self.gs[1, 1])
        self.ax_long = self.fig.add_subplot(self.gs[2, 1])

        # 3. Barre de Sélecteur de Variables (au-dessus de la carte)
        var_keys = list(VARIABLES_CONFIG.keys())
        btn_w = 0.045
        btn_h = 0.028
        start_x = 0.04
        start_y = 0.955
        spacing_x = 0.047

        for idx, v_key in enumerate(var_keys):
            cfg = VARIABLES_CONFIG[v_key]
            ax_v_btn = self.fig.add_axes([start_x + idx * spacing_x, start_y, btn_w, btn_h])
            btn = Button(ax_v_btn, cfg['btn_label'], color='#ecf0f1', hovercolor='#bdc3c7')
            btn.label.set_fontsize(7.5)
            btn.label.set_fontweight('bold')
            btn.on_clicked(lambda event, k=v_key: self.set_variable(k))
            self.var_buttons[v_key] = (ax_v_btn, btn)

        self._highlight_active_var_button()

        # 4. Contrôles Interactifs temporels sous la carte
        ax_slider = self.fig.add_axes([0.06, 0.04, 0.36, 0.022])
        self.slider = Slider(
            ax=ax_slider,
            label='Échéance ',
            valmin=0,
            valmax=self.max_steps - 1,
            valinit=0,
            valstep=1,
            color='#3498db'
        )
        self.slider.label.set_fontsize(9)
        self.slider.on_changed(self._on_slider_changed)

        ax_btn_prev = self.fig.add_axes([0.06, 0.008, 0.05, 0.024])
        self.btn_prev = Button(ax_btn_prev, '< -1h')
        self.btn_prev.on_clicked(lambda event: self._step_time(-1))

        ax_btn_play = self.fig.add_axes([0.12, 0.008, 0.06, 0.024])
        self.btn_play = Button(ax_btn_play, '> Play')
        self.btn_play.on_clicked(self._toggle_play)

        ax_btn_next = self.fig.add_axes([0.19, 0.008, 0.05, 0.024])
        self.btn_next = Button(ax_btn_next, '+1h >')
        self.btn_next.on_clicked(lambda event: self._step_time(1))

        ax_btn_p6 = self.fig.add_axes([0.25, 0.008, 0.05, 0.024])
        self.btn_p6 = Button(ax_btn_p6, '+6h >>')
        self.btn_p6.on_clicked(lambda event: self._step_time(6))

        # Tracé initial
        self._plot_map()
        self._update_forecast_plots()

        # Connexion des événements souris & clavier
        self.fig.canvas.mpl_connect('button_press_event', self._on_click)
        self.fig.canvas.mpl_connect('key_press_event', self._on_key)

        # Timer pour l'animation
        self.timer = self.fig.canvas.new_timer(interval=250)
        self.timer.add_callback(self._on_timer_tick)

    def _highlight_active_var_button(self):
        """Met en évidence le bouton de la variable active."""
        for k, (ax_b, btn) in self.var_buttons.items():
            if k == self.current_var:
                ax_b.set_facecolor('#3498db')
                btn.color = '#3498db'
                btn.label.set_color('white')
            else:
                ax_b.set_facecolor('#ecf0f1')
                btn.color = '#ecf0f1'
                btn.label.set_color('#2c3e50')
        self.fig.canvas.draw_idle()

    def set_variable(self, var_name: str):
        """Change la variable affichée sur la carte et actualise l'affichage."""
        if var_name not in VARIABLES_CONFIG or var_name == self.current_var:
            return
        self.current_var = var_name
        self._highlight_active_var_button()

        # Recréation propre de la carte et de la colorbar
        self._plot_map()
        self._update_forecast_plots()
        self.fig.canvas.draw_idle()

    def _get_current_field_data(self) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """Extrait le champ Europe IFS et AROME mis à l'échelle pour la variable active."""
        cfg = VARIABLES_CONFIG[self.current_var]
        field_name = cfg['field']
        scale = cfg['scale']

        # 1. Champ Europe IFS
        st_data = self.data['short_term'][:, :, self.curr_step]
        if field_name in st_data.dtype.names:
            ifs_field = st_data[field_name].astype(float) * scale
        else:
            ifs_field = np.zeros((N_LAT_EU, N_LON_EU), dtype=float)

        # 2. Couche AROME Haute Résolution
        arome_field = None
        if self.arome_data is not None and self.arome_lats is not None:
            s_a = self.curr_step - self.arome_offset
            if 0 <= s_a < self.arome_data.shape[0]:
                a_st = self.arome_data[s_a]
                if field_name in a_st.dtype.names:
                    raw_a = a_st[field_name].astype(float)
                    arome_field = np.ma.masked_invalid(raw_a * scale)

        return ifs_field, arome_field

    def _plot_map(self):
        """Trace la carte pour la variable et l'échéance actives."""
        self.ax_map.clear()
        cfg = VARIABLES_CONFIG[self.current_var]
        vmin, vmax = cfg['vmin'], cfg['vmax']
        cmap = cfg['cmap']

        ifs_field, arome_field = self._get_current_field_data()

        # 1. Fond de carte Europe IFS (0.25°)
        self.pcm = self.ax_map.pcolormesh(
            self.lons, self.lats, ifs_field,
            cmap=cmap, vmin=vmin, vmax=vmax,
            shading='auto', zorder=1
        )

        # 2. Couche Haute Résolution AROME (0.025°)
        self.arome_pcm = None
        if arome_field is not None and self.arome_lats is not None and self.arome_lons is not None:
            self.arome_pcm = self.ax_map.pcolormesh(
                self.arome_lons, self.arome_lats, arome_field,
                cmap=cmap, vmin=vmin, vmax=vmax,
                shading='auto', zorder=3
            )

        # 3. Isobares si la pression est sélectionnée
        self.pressure_contours = None
        if self.current_var == 'pressure':
            try:
                p_levels = np.arange(980, 1040, 4)
                self.pressure_contours = self.ax_map.contour(
                    self.lons, self.lats, ifs_field,
                    levels=p_levels, colors=['#2c3e50'], linewidths=[0.9], linestyles=['-'], zorder=4
                )
                self.ax_map.clabel(self.pressure_contours, inline=True, fontsize=7.5, fmt='%d')
            except Exception:
                pass

        # Surbrillance des contours du domaine AROME
        self.ax_map.contour(
            self.lons, self.lats, self.is_arome_mask.astype(float),
            levels=[0.5], colors=['#e74c3c'], linewidths=[1.6], linestyles=['--'], zorder=5
        )

        self.ax_map.add_feature(cfeature.COASTLINE.with_scale('50m'), edgecolor='#2c3e50', linewidth=1.0, zorder=6)
        self.ax_map.add_feature(cfeature.BORDERS.with_scale('50m'), edgecolor='#7f8c8d', linewidth=0.6, linestyle=':', zorder=6)
        self.ax_map.set_extent([LON_MIN_EU, LON_MAX_EU, LAT_MIN_EU, LAT_MAX_EU], crs=ccrs.PlateCarree())

        # Marqueur interactif du point cliqué
        clat = float(self.lats[self.curr_y])
        clon = float(self.lons[self.curr_x])
        self.marker, = self.ax_map.plot(
            clon, clat, marker='o', markersize=9,
            markerfacecolor='#f1c40f', markeredgecolor='black', markeredgewidth=1.8,
            zorder=10
        )

        self._update_map_title()

        # Colorbar
        if self.cbar is not None:
            try:
                self.cbar.remove()
            except Exception:
                pass
        self.cbar = self.fig.colorbar(self.pcm, ax=self.ax_map, orientation='horizontal', pad=0.04, fraction=0.030)
        self.cbar.set_label(f"{cfg['label']} ({cfg['unit']})", fontsize=9, fontweight='bold')

    def _update_map_title(self):
        """Met à jour le titre de la carte avec l'échéance exacte et l'état de la résolution."""
        valid_str = self.format_valid_time(self.curr_step)
        is_arome_active = (self.curr_step >= self.arome_offset) and (self.arome_data is not None)
        
        if is_arome_active:
            s_a = self.curr_step - self.arome_offset
            mode_str = f"AROME (H+{s_a:02d} ~2.5km)"
        else:
            mode_str = "IFS Base (0.25° ~25km)"

        run_info = ""
        if self.metadata:
            ifs_run = self.metadata.get('ifs_run_datetime', '')
            if ifs_run:
                run_info = f" | Run IFS: {ifs_run[11:16]}Z"
            arome_run = self.metadata.get('arome_run_datetime', '')
            if arome_run:
                run_info += f" | Run AROME: {arome_run[11:16]}Z"

        cfg = VARIABLES_CONFIG[self.current_var]
        self.ax_map.set_title(
            f"Europe [{cfg['label']}] — Échéance H+{self.curr_step:02d} : {valid_str}\n"
            f"Modèle : {mode_str}{run_info} | [Touches 1..0 : Variable | Clic : GPS | Flèches < > : Temps]",
            fontsize=10.5, fontweight='bold'
        )

    def _update_map_field_fast(self):
        """Mise à jour ultra-rapide du champ cartographique sans reconstruire les axes."""
        cfg = VARIABLES_CONFIG[self.current_var]
        ifs_field, arome_field = self._get_current_field_data()

        # 1. Fond Europe IFS
        self.pcm.set_array(ifs_field.ravel())

        # 2. Couche AROME
        if arome_field is not None and self.arome_lats is not None:
            if self.arome_pcm is None:
                self.arome_pcm = self.ax_map.pcolormesh(
                    self.arome_lons, self.arome_lats, arome_field,
                    cmap=cfg['cmap'], vmin=cfg['vmin'], vmax=cfg['vmax'],
                    shading='auto', zorder=3
                )
            else:
                self.arome_pcm.set_array(arome_field.ravel())
                self.arome_pcm.set_visible(True)
        else:
            if self.arome_pcm is not None:
                self.arome_pcm.set_visible(False)

        # 3. Isobares
        if self.current_var == 'pressure':
            if self.pressure_contours is not None:
                for coll in self.pressure_contours.collections:
                    try:
                        coll.remove()
                    except Exception:
                        pass
            try:
                p_levels = np.arange(980, 1040, 4)
                self.pressure_contours = self.ax_map.contour(
                    self.lons, self.lats, ifs_field,
                    levels=p_levels, colors=['#2c3e50'], linewidths=[0.9], linestyles=['-'], zorder=4
                )
            except Exception:
                pass

        self._update_map_title()

        # Met à jour la ligne repère temporelle sur le graphique court terme
        if self.time_indicator is not None:
            self.time_indicator.set_xdata([self.curr_step, self.curr_step])
            valid_active = self.format_valid_time(self.curr_step, compact=True)
            self.time_indicator.set_label(f'Carte : H+{self.curr_step:02d} ({valid_active})')
            self.ax_short_t.legend(loc='upper left', fontsize=7.5)

        self.fig.canvas.draw_idle()

    def _update_forecast_plots(self):
        """Met à jour les graphiques Court, Moyen et Long terme pour le point (curr_y, curr_x)."""
        pt_data = self.data[self.curr_y, self.curr_x]
        lat_val = float(self.lats[self.curr_y])
        lon_val = float(self.lons[self.curr_x])
        is_arome = bool(pt_data['is_arome_domain'])
        model_name = "AROME (Haute Résolution 2.5km)" if is_arome else "IFS (Global 0.25°)"

        # ======================================================================
        # 1. COURT TERME (H+00 à H+48 - 49 Pas Horaires)
        # ======================================================================
        self.ax_short_t.clear()
        self.ax_short_p.clear()

        st = pt_data['short_term']
        hours = np.arange(self.max_steps)

        # Ligne repère de l'heure affichée sur la carte avec heure réelle UTC
        valid_active = self.format_valid_time(self.curr_step, compact=True)
        self.time_indicator = self.ax_short_t.axvline(
            x=self.curr_step, color='#2c3e50', linestyle=':', linewidth=2.0, alpha=0.85,
            label=f'Carte : H+{self.curr_step:02d} ({valid_active})'
        )

        # Température réelle et ressentie (toujours affichées en référence)
        self.ax_short_t.plot(hours, st['temperature'], color='#d63031', linewidth=2.2, label='T réelle (°C)')
        self.ax_short_t.plot(hours, st['apparent_temperature'], color='#e17055', linewidth=1.5, linestyle='--', label='T ressentie (°C)')
        self.ax_short_t.set_ylabel("Température (°C)", color='#d63031', fontsize=9.5, fontweight='bold')
        self.ax_short_t.set_xlim(0, self.max_steps - 1)

        # Graduations X avec heure UTC réelle
        tick_steps = np.arange(0, self.max_steps, 6)
        tick_labels = [f"H+{h:02d}\n{self.format_valid_time(h, compact=True)}" for h in tick_steps]
        self.ax_short_t.set_xticks(tick_steps)
        self.ax_short_t.set_xticklabels(tick_labels, fontsize=8)

        # Tracé adaptatif sur l'axe droit selon la variable active
        active_var = self.current_var
        if active_var in ('total_precipitation', 'probability_of_precip'):
            self.ax_short_p.bar(hours, st['total_precipitation'], width=0.8, color='#0984e3', alpha=0.4, label='Pluie (mm/h)')
            self.ax_short_p.set_ylabel("Pluie (mm/h)", color='#0984e3', fontsize=9.5, fontweight='bold')
        elif active_var in ('wind_speed', 'wind_gust_speed'):
            w_kmh = st['wind_speed'] * 3.6
            g_kmh = st['wind_gust_speed'] * 3.6
            self.ax_short_p.plot(hours, w_kmh, color='#27ae60', linewidth=1.8, label='Vent (km/h)')
            self.ax_short_p.plot(hours, g_kmh, color='#e67e22', linewidth=1.5, linestyle=':', label='Rafales (km/h)')
            self.ax_short_p.set_ylabel("Vent / Rafales (km/h)", color='#27ae60', fontsize=9.5, fontweight='bold')
        elif active_var == 'pressure':
            self.ax_short_p.plot(hours, st['pressure'], color='#8e44ad', linewidth=2.0, marker='.', label='Pression MSL (hPa)')
            self.ax_short_p.set_ylabel("Pression MSL (hPa)", color='#8e44ad', fontsize=9.5, fontweight='bold')
        elif active_var in ('total_cloud_cover', 'relative_humidity'):
            self.ax_short_p.plot(hours, st['total_cloud_cover'], color='#7f8c8d', linewidth=1.8, label='Nuages (%)')
            self.ax_short_p.plot(hours, st['relative_humidity'], color='#2980b9', linewidth=1.5, linestyle='--', label='Humidité (%)')
            self.ax_short_p.set_ylabel("Nuages / Humidité (%)", color='#2980b9', fontsize=9.5, fontweight='bold')
        elif active_var == 'probability_of_thunderstorm':
            self.ax_short_p.bar(hours, st['probability_of_thunderstorm'], width=0.8, color='#e74c3c', alpha=0.45, label='Risque Orage (%)')
            self.ax_short_p.set_ylabel("Risque Orage (%)", color='#e74c3c', fontsize=9.5, fontweight='bold')
        else:
            self.ax_short_p.bar(hours, st['total_precipitation'], width=0.8, color='#0984e3', alpha=0.35, label='Pluie (mm/h)')
            self.ax_short_p.set_ylabel("Pluie (mm/h)", color='#0984e3', fontsize=9.5, fontweight='bold')

        self.ax_short_p.grid(False)

        self.ax_short_t.set_title(
            f"Point : {lat_val:.2f}°N, {lon_val:.2f}°E | Court Terme (0h à 48h) — Source : {model_name}",
            fontsize=10.5, fontweight='bold'
        )
        lines1, labels1 = self.ax_short_t.get_legend_handles_labels()
        lines2, labels2 = self.ax_short_p.get_legend_handles_labels()
        self.ax_short_t.legend(lines1 + lines2, labels1 + labels2, loc='upper left', fontsize=7.5)

        # ======================================================================
        # 2. MOYEN TERME (Début J+3 à Début J+7 - Centiles P10/P50/P90)
        # ======================================================================
        self.ax_med.clear()
        mt = pt_data['medium_term']
        n_mt = len(mt)

        ifs_run_hour = self.base_datetime.hour if self.base_datetime else 0
        min_med_step = 48 - ifs_run_hour
        max_med_step = 168 - ifs_run_hour

        med_steps_3h = [s for s in range(min_med_step, min(144, max_med_step) + 1, 3)]
        if max_med_step > 144:
            med_steps_3h += [s for s in range(150, max_med_step + 1, 6)]

        actual_len = min(len(med_steps_3h), n_mt)
        steps_med = np.array(med_steps_3h[:actual_len])

        t_p10 = mt['temperature_p10'][:actual_len]
        t_p50 = mt['temperature'][:actual_len]
        t_p90 = mt['temperature_p90'][:actual_len]

        self.ax_med.fill_between(steps_med, t_p10, t_p90, color='#e74c3c', alpha=0.25, label='Incertitude P10..P90')
        self.ax_med.plot(steps_med, t_p50, color='#c0392b', linewidth=2.0, marker='.', label='Médiane P50 (°C)')

        self.ax_med.set_ylabel("T (°C) [P10/50/90]", fontsize=9.5, fontweight='bold')
        self.ax_med.set_xlim(min_med_step, max_med_step)

        # Graduations X Moyen Terme avec date réelle UTC toutes les 24h (chaque minuit 00h)
        med_ticks = np.arange(min_med_step, max_med_step + 1, 24)
        med_labels = [f"H+{h}\n{self.format_valid_time(h, compact=True)}" for h in med_ticks]
        self.ax_med.set_xticks(med_ticks)
        self.ax_med.set_xticklabels(med_labels, fontsize=8)

        self.ax_med.set_title("Moyen Terme (J+3 à J+6) — Centiles IFS Ensemble (50 membres, calé à 00:00 UTC)", fontsize=10.5, fontweight='bold')
        self.ax_med.legend(loc='upper left', fontsize=7.5)

        # ======================================================================
        # 3. LONG TERME (J+8 à J+14 - Scénarios Synoptiques AIFS)
        # ======================================================================
        self.ax_long.clear()
        lt = pt_data['long_term']
        n_days_actual = lt.shape[0]
        days = np.arange(8, 8 + n_days_actual)

        scen_colors = ['#27ae60', '#2980b9', '#f39c12', '#8e44ad', '#d35400']
        plotted_count = 0

        for sc_idx in range(MAX_SCENARIOS):
            sc_probs = lt[:, sc_idx]['probability']
            if np.all(sc_probs <= 0.0):
                continue

            t_field = lt[:, sc_idx]['temperature']
            sc_t_daily = np.mean(t_field, axis=1) if t_field.ndim == 2 else t_field
            sc_t_plot = sc_t_daily.copy().astype(float)
            sc_t_plot[sc_probs <= 0.0] = np.nan

            valid_p = sc_probs[sc_probs > 0]
            if len(valid_p) == 0:
                continue
            mean_prob = float(np.mean(valid_p))

            self.ax_long.plot(
                days, sc_t_plot,
                marker='o', linewidth=2.0, color=scen_colors[sc_idx % len(scen_colors)],
                label=f"Scénario #{sc_idx + 1} ({mean_prob:.0f}%)"
            )
            plotted_count += 1

        self.ax_long.set_xlabel("Horizon Temporel", fontsize=9.5)
        self.ax_long.set_ylabel("T Journalière (°C)", fontsize=9.5, fontweight='bold')
        self.ax_long.set_xlim(8, 8 + n_days_actual - 1)

        # Graduations X Long Terme avec date réelle
        long_labels = []
        days_fr = ['Lun', 'Mar', 'Mer', 'Jeu', 'Ven', 'Sam', 'Dim']
        for d in days:
            dt_day = self.get_valid_time(d * 24)
            day_name = days_fr[dt_day.weekday()]
            long_labels.append(f"J+{d}\n{day_name} {dt_day.strftime('%d/%m')}")
        self.ax_long.set_xticks(days)
        self.ax_long.set_xticklabels(long_labels, fontsize=8)

        self.ax_long.set_title(f"Long Terme (J+8 à J+{8 + n_days_actual - 1}) — Scénarios AIFS-ENS ({plotted_count} scénarios)", fontsize=10.5, fontweight='bold')
        if plotted_count > 0:
            self.ax_long.legend(loc='upper left', fontsize=7.5)

        self.fig.canvas.draw_idle()

    def _set_time_step(self, step: int):
        """Définit le pas de temps actuel et synchronise la carte et le slider."""
        new_step = int(np.clip(step, 0, self.max_steps - 1))
        if new_step != self.curr_step:
            self.curr_step = new_step
            self.slider.set_val(self.curr_step)
            self._update_map_field_fast()

    def _step_time(self, delta: int):
        """Avance ou recule dans le temps d'un nombre donné d'heures."""
        next_step = (self.curr_step + delta) % self.max_steps
        self._set_time_step(next_step)

    def _on_slider_changed(self, val):
        """Gestionnaire de changement de valeur du slider."""
        new_step = round_half_up_int(val)
        if new_step != self.curr_step:
            self.curr_step = new_step
            self._update_map_field_fast()

    def _toggle_play(self, event=None):
        """Bascule entre lecture automatique et pause."""
        self.is_playing = not self.is_playing
        if self.is_playing:
            self.btn_play.label.set_text('|| Pause')
            self.timer.start()
        else:
            self.btn_play.label.set_text('> Play')
            self.timer.stop()
        self.fig.canvas.draw_idle()

    def _on_timer_tick(self):
        """Callback exécuté à chaque intervalle du timer pour avancer l'animation."""
        next_step = (self.curr_step + 1) % self.max_steps
        self._set_time_step(next_step)

    def _on_click(self, event):
        """Gestionnaire d'événement au clic souris sur la carte."""
        if event.inaxes != self.ax_map or event.xdata is None or event.ydata is None:
            return

        click_lon, click_lat = float(event.xdata), float(event.ydata)

        y_idx = int(np.clip(np.argmin(np.abs(self.lats - click_lat)), 0, N_LAT_EU - 1))
        x_idx = int(np.clip(np.argmin(np.abs(self.lons - click_lon)), 0, N_LON_EU - 1))

        self.curr_y = y_idx
        self.curr_x = x_idx

        self.marker.set_data([self.lons[x_idx]], [self.lats[y_idx]])
        self._update_forecast_plots()

    def _on_key(self, event):
        """Gestionnaire des touches clavier pour une navigation rapide."""
        key = str(event.key).lower()

        # Raccourcis directs de variables (1..0 ou lettres)
        key_to_var = {
            '1': 'temperature', 't': 'temperature',
            '2': 'apparent_temperature', 'r': 'apparent_temperature',
            '3': 'total_precipitation', 'p': 'total_precipitation',
            '4': 'wind_speed', 'w': 'wind_speed',
            '5': 'wind_gust_speed', 'g': 'wind_gust_speed',
            '6': 'pressure', 'm': 'pressure',
            '7': 'total_cloud_cover', 'c': 'total_cloud_cover',
            '8': 'relative_humidity', 'h': 'relative_humidity',
            '9': 'probability_of_thunderstorm', 'o': 'probability_of_thunderstorm',
            '0': 'probability_of_precip', 'k': 'probability_of_precip',
        }

        if key in key_to_var:
            self.set_variable(key_to_var[key])
        elif key == 'right':
            self._step_time(1)
        elif key == 'left':
            self._step_time(-1)
        elif key in ('pagedown', 'shift+right'):
            self._step_time(6)
        elif key in ('pageup', 'shift+left'):
            self._step_time(-6)
        elif key == ' ':
            self._toggle_play()


def main():
    viewer = InteractiveEuropeForecastViewer()
    print("\n[OK] Visualisateur interactif TheMeteo prêt !")
    print("   • Boutons du haut / Touches [1..0] : Basculer entre les variables météo")
    print("   • Clic sur la carte : Sélectionner un point GPS")
    print("   • Slider / Boutons [< / >] / Flèches [<- / ->] : Naviguer dans le temps (H+00 à H+48)")
    print("   • Touche Espace : Lecture / Pause automatique")
    plt.show()


if __name__ == "__main__":
    main()
