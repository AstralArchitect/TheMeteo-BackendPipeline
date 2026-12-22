#!/usr/bin/env python3
"""
Module de parsing et de structuration des données météorologiques AROME.
Compatible avec l'architecture hybride :
1. Déterministe SP1/SP2/SP3 (Open Data S3 Paquets GRIB2) pour le socle physique complet.
   - Mode direct ecCodes ultra-rapide en 1 passe séquentielle sans index temporaires (.idx).
   - Mode repli robuste via cfgrib/xarray si ecCodes n'est pas installé.
2. Prévision d'Ensemble PE-AROME pour les probabilités de précipitation et d'orage.
"""

import os
import sys
import re
from pathlib import Path
from typing import Dict, Any, Optional, Tuple, Union, List
import numpy as np
import warnings

# Configuration Windows pour retrouver les bibliothèques C ecCodes si nécessaire
if sys.platform == 'win32':
    meteo_env_lib = r'C:\Users\matth\Miniconda3\envs\meteo_env\Library\bin'
    if os.path.exists(meteo_env_lib):
        os.environ['PATH'] = meteo_env_lib + ';' + os.environ.get('PATH', '')

try:
    import eccodes
    HAS_ECCODES = True
except ImportError:
    eccodes = None
    HAS_ECCODES = False

try:
    import xarray as xr
except ImportError:
    xr = None

# ==============================================================================
# 1. STRUCTURE DE DONNÉES D'UN POINT MÉTÉO (NumPy Structured Dtype)
# ==============================================================================

WEATHER_POINT_DTYPE = np.dtype([
    # Coordonnées géographiques du point
    ('latitude', 'f4'),             # Degrés Nord (-90.0 à 90.0)
    ('longitude', 'f4'),            # Degrés Est (-180.0 à 180.0)

    # Paramètres thermodynamiques
    ('temperature', 'f4'),          # Température à 2m (°C)
    ('relative_humidity', 'f4'),    # Humidité relative à 2m (%)
    ('pressure', 'f4'),             # Pression au niveau de la mer (hPa)

    # Vent moyen à 10m
    ('wind_u', 'f4'),               # Composante zonale U (Ouest -> Est, m/s)
    ('wind_v', 'f4'),               # Composante méridienne V (Sud -> Nord, m/s)
    ('wind_speed', 'f4'),           # Vitesse scalaire du vent (m/s ou km/h)
    ('wind_direction', 'f4'),       # Direction d'où vient le vent (0-360°)

    # Rafales de vent (Gusts)
    ('wind_gust_u', 'f4'),          # Rafale composante U (m/s)
    ('wind_gust_v', 'f4'),          # Rafale composante V (m/s)
    ('wind_gust_speed', 'f4'),      # Vitesse maximale des rafales (m/s ou km/h)

    # Précipitations et nuages
    ('total_precipitation', 'f4'),  # Précipitations cumulées totales (mm ou kg/m²)
    ('snow_precipitation', 'f4'),   # Précipitations de neige (mm ou kg/m²)
    ('graupel_precipitation', 'f4'),# Précipitations de grésil/graupel (mm)
    ('water_precipitation', 'f4'),  # Précipitations liquides (mm)
    ('lightning_density', 'f4'),    # Densité de foudre/éclairs
    ('low_cloud_cover', 'f4'),      # Nébulosité basse (0-100%)
    ('medium_cloud_cover', 'f4'),   # Nébulosité moyenne (0-100%)
    ('high_cloud_cover', 'f4'),     # Nébulosité haute (0-100%)
    ('total_cloud_cover', 'f4'),    # Nébulosité totale (0-100%)
    ('fog_cloud_cover', 'f4'),      # Nébulosité à 10m AGL (Paquet HP2 CLD_FRACT / cc, 0-100%, méthode Ventusky)
])

# Mapping standard entre noms GRIB / préfixes WCS et champs internes
AROME_VARIABLE_MAPPING = {
    # WCS Prefixes
    "TEMPERATURE__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "temperature",
    "RELATIVE_HUMIDITY__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "relative_humidity",
    "PRESSURE__MEAN_SEA_LEVEL": "pressure",
    "U_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "wind_u",
    "V_COMPONENT_OF_WIND__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "wind_v",
    "U_COMPONENT_OF_WIND_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "wind_gust_u",
    "V_COMPONENT_OF_WIND_GUST__SPECIFIC_HEIGHT_LEVEL_ABOVE_GROUND": "wind_gust_v",
    "TOTAL_PRECIPITATION__GROUND_OR_WATER_SURFACE": "total_precipitation",
    "TOTAL_SNOW_PRECIPITATION__GROUND_OR_WATER_SURFACE": "snow_precipitation",
    "TOTAL_GRAUPEL_PRECIPITATION__GROUND_OR_WATER_SURFACE": "graupel_precipitation",
    "GRAUPEL__GROUND_OR_WATER_SURFACE": "graupel_precipitation",
    "TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE": "water_precipitation",
    "LIGHTNING_DENSITY_CUMULATED__GROUND_OR_WATER_SURFACE": "lightning_density",
    "LIGHTNING_STRIKE_DENSITY_CUMULATED__GROUND_OR_WATER_SURFACE": "lightning_density",
    "AVERAGE_LIGHTNING_STRIKE_DENSITY_OVER_3HOURS__GROUND_OR_WATER_SURFACE": "lightning_density",
    "LOW_CLOUD_COVER__GROUND_OR_WATER_SURFACE": "low_cloud_cover",
    "MEDIUM_CLOUD_COVER__GROUND_OR_WATER_SURFACE": "medium_cloud_cover",
    "HIGH_CLOUD_COVER__GROUND_OR_WATER_SURFACE": "high_cloud_cover",
    "TOTAL_CLOUD_COVER__GROUND_OR_WATER_SURFACE": "total_cloud_cover",

    # SP1 GRIB shortNames & param identifiers (Température strictement à 2m T2M)
    "t2m": "temperature",
    "2t": "temperature",
    "r": "relative_humidity",
    "2r": "relative_humidity",
    "r2": "relative_humidity",
    "r2m": "relative_humidity",
    "rh": "relative_humidity",
    "prmsl": "pressure",
    "msl": "pressure",
    "mslp": "pressure",
    "10u": "wind_u",
    "u10": "wind_u",
    "u": "wind_u",
    "10v": "wind_v",
    "v10": "wind_v",
    "v": "wind_v",
    "10si": "wind_speed",
    "si10": "wind_speed",
    "ws": "wind_speed",
    "10wdir": "wind_direction",
    "10fg": "wind_gust_speed",
    "fg10": "wind_gust_speed",
    "max_i10fg": "wind_gust_speed",
    "max_10efg": "wind_gust_u",
    "max_10nfg": "wind_gust_v",
    "efg10": "wind_gust_u",
    "nfg10": "wind_gust_v",
    "gust": "wind_gust_speed",
    "tp": "total_precipitation",
    "sf": "snow_precipitation",
    "tsnowp": "snow_precipitation",
    "snow": "snow_precipitation",
    "grpl": "graupel_precipitation",
    "tgrp": "graupel_precipitation",
    "graupel": "graupel_precipitation",
    "tcc": "total_cloud_cover",
    "ccl": "total_cloud_cover",
    "clt": "total_cloud_cover",
    "lcc": "low_cloud_cover",
    "mcc": "medium_cloud_cover",
    "hcc": "high_cloud_cover",
}


def create_empty_weather_array(shape: Union[int, Tuple[int, ...]], init_nan: bool = True) -> np.ndarray:
    """Crée un tableau NumPy structuré vide au format WEATHER_POINT_DTYPE."""
    arr = np.empty(shape, dtype=WEATHER_POINT_DTYPE)
    if init_nan:
        for field_name in WEATHER_POINT_DTYPE.names:
            arr[field_name] = np.nan
    return arr


# ==============================================================================
# 2. PARSEUR GRIB & GESTIONNAIRE DE COORDONNÉES
# ==============================================================================

class AromeParser:
    """Gestionnaire de lecture des fichiers GRIB2 via xarray et cfgrib (Repli)."""
    def __init__(self, engine: str = 'cfgrib'):
        self.engine = engine
        try:
            import cfgrib
        except ImportError as e:
            raise ImportError(
                "Le module 'cfgrib' ou 'eccodes' est manquant dans l'environnement Python.\n"
                "Installez-les avec : conda install -c conda-forge cfgrib eccodes"
            ) from e
        if xr is None:
            raise ImportError(
                "Le module 'xarray' est requis pour charger les fichiers GRIB en mode fallback.\n"
                "Installez-le avec : pip install xarray cfgrib eccodes"
            )

    def load_grib_dataset(self, grib_path: Union[str, Path], **backend_kwargs) -> "xr.Dataset":
        grib_path = Path(grib_path)
        if not grib_path.exists():
            raise FileNotFoundError(f"Fichier GRIB introuvable : {grib_path}")
        kwargs = {'engine': self.engine}
        if backend_kwargs:
            kwargs['backend_kwargs'] = backend_kwargs
        return xr.open_dataset(grib_path, **kwargs)

    def load_all_grib_datasets(self, grib_path: Union[str, Path]) -> List["xr.Dataset"]:
        """
        Charge les datasets d'un fichier GRIB multi-variables en séparant proprement
        les hypercubes par type de niveau et shortNames pour éviter les conflits cfgrib.
        """
        grib_path = Path(grib_path)
        if not grib_path.exists():
            raise FileNotFoundError(f"Fichier GRIB introuvable : {grib_path}")

        filter_specs = [
            {"shortName": "prmsl"},
            {"shortName": "msl"},
            {"shortName": "mslp"},
            {"shortName": "tp"},
            {"shortName": "tsnowp"},
            {"shortName": "sf"},
            {"shortName": "tgrp"},
            {"shortName": "grpl"},
            {"shortName": "2t"},
            {"shortName": "t2m"},
            {"shortName": "2r"},
            {"shortName": "r2"},
            {"shortName": "10u"},
            {"shortName": "u10"},
            {"shortName": "10v"},
            {"shortName": "v10"},
            {"shortName": "10si"},
            {"shortName": "si10"},
            {"shortName": "10wdir"},
            {"shortName": "max_i10fg"},
            {"shortName": "max_10efg"},
            {"shortName": "max_10nfg"},
            {"shortName": "fg10"},
            {"shortName": "10fg"},
            {"shortName": "lcc"},
            {"shortName": "mcc"},
            {"shortName": "hcc"},
            {"shortName": "tcc"},
            {"shortName": "ccl"},
            {"shortName": "clt"},
            {"typeOfLevel": "surface", "stepType": "instant"},
            {"typeOfLevel": "meanSea"},
            {"typeOfLevel": "heightAboveGround", "level": 2},
            {"typeOfLevel": "heightAboveGround", "level": 10, "stepType": "instant"},
            {"typeOfLevel": "heightAboveGround", "level": 10, "stepType": "max"},
            {"shortName": "cc", "typeOfLevel": "heightAboveGround", "level": 10},
            {"typeOfLevel": "atmosphere"},
            {"typeOfLevel": "nominalTop"},
        ]

        datasets = []
        for f_dict in filter_specs:
            try:
                ds = xr.open_dataset(
                    grib_path,
                    engine=self.engine,
                    backend_kwargs={'filter_by_keys': f_dict, 'errors': 'ignore'}
                )
                if len(ds.data_vars) > 0:
                    datasets.append(ds)
            except Exception:
                continue

        if not datasets:
            try:
                ds = xr.open_dataset(grib_path, engine=self.engine, backend_kwargs={'errors': 'ignore'})
                if len(ds.data_vars) > 0:
                    datasets.append(ds)
            except Exception:
                pass

        return datasets


def _extract_primary_data_array(ds: "xr.Dataset") -> np.ndarray:
    data_vars = list(ds.data_vars.values())
    if not data_vars:
        raise ValueError("Aucune variable de données trouvée dans le dataset.")
    return data_vars[0].values


def find_grid_indices(meta: Dict[str, Any], target_lat: float, target_lon: float) -> Tuple[int, int]:
    """Trouve les indices (y, x) les plus proches pour une coordonnée GPS donnée."""
    latitudes = meta.get('latitudes')
    longitudes = meta.get('longitudes')
    if latitudes is None or longitudes is None:
        raise ValueError("Coordonnées lat/lon absentes des métadonnées.")

    if latitudes.ndim == 1 and longitudes.ndim == 1:
        y_idx = int(np.argmin(np.abs(latitudes - target_lat)))
        x_idx = int(np.argmin(np.abs(longitudes - target_lon)))
        return y_idx, x_idx
    elif latitudes.ndim == 2 and longitudes.ndim == 2:
        dist_sq = (latitudes - target_lat)**2 + (longitudes - target_lon)**2
        y_idx, x_idx = np.unravel_index(np.argmin(dist_sq), latitudes.shape)
        return int(y_idx), int(x_idx)
    raise ValueError(f"Forme de grille non supportée : lat={latitudes.shape}, lon={longitudes.shape}")


# ==============================================================================
# 3. DÉCODAGE DIRECT ECCODES EN PASSE UNIQUE (HAUTE PERFORMANCE, 0 FICHIER .IDX)
# ==============================================================================

def _match_eccodes_field(gid, grib_file_name: str) -> Optional[str]:
    """
    Identifie précisément le champ physique à partir d'un message ecCodes (gid)
    en inspectant les clés standards WMO sans conflit.
    """
    import eccodes
    short_name = ""
    try:
        short_name = str(eccodes.codes_get(gid, "shortName")).lower()
    except Exception:
        pass

    # 0. Extraction préalable des clés de niveau et d'identifiant (évite toute collision avec HP2)
    param_cat = None
    try:
        param_cat = int(eccodes.codes_get(gid, "parameterCategory"))
    except Exception:
        pass

    param_num = None
    try:
        param_num = int(eccodes.codes_get(gid, "parameterNumber"))
    except Exception:
        pass

    type_of_level = ""
    try:
        type_of_level = str(eccodes.codes_get(gid, "typeOfLevel")).lower()
    except Exception:
        pass

    level = None
    try:
        level = int(eccodes.codes_get(gid, "level"))
    except Exception:
        pass

    is_fog_cc = (
        (short_name == "cc" or (param_cat == 6 and param_num == 32))
        and type_of_level in ("heightaboveground", "heightabovegroundlayer")
        and level == 10
    )
    if "__hp2__" in grib_file_name.lower():
        return "fog_cloud_cover" if is_fog_cc else None
    if is_fog_cc:
        return "fog_cloud_cover"

    # 1. Correspondance exacte par shortName standard
    if short_name:
        for prefix, f_name in AROME_VARIABLE_MAPPING.items():
            if prefix.lower() == short_name:
                if f_name == "temperature":
                    if type_of_level in ("surface", "ground", "depthbelowlandlayer") and short_name not in ("2t", "t2m"):
                        continue
                return f_name

    # 2. Détection par attributs GRIB détaillés
    step_type = ""
    try:
        step_type = str(eccodes.codes_get(gid, "stepType")).lower()
    except Exception:
        pass

    long_name = ""
    try:
        long_name = str(eccodes.codes_get(gid, "name")).lower()
    except Exception:
        pass

    # A) Température à 2 mètres (T2M) — Strictement instantanée, exclut 2d, 2sh, min_2t, max_2t
    is_2m_temp = (
        (short_name in ("t2m", "2t") or (short_name == "t" and type_of_level in ("heightaboveground", "heightabovegroundlayer") and level == 2)) or
        (param_cat == 0 and param_num == 0 and step_type in ("instant", "") and type_of_level in ("heightaboveground", "heightabovegroundlayer") and level == 2) or
        (long_name in ("2 metre temperature", "2m temperature") and step_type in ("instant", ""))
    ) and (
        short_name not in ("min_2t", "max_2t", "mn2t", "mx2t", "2d", "2sh", "2r", "r2m", "d2m") and
        "minimum" not in long_name and "maximum" not in long_name and "dew" not in long_name and "specific" not in long_name and
        type_of_level not in ("surface", "ground", "depthbelowlandlayer")
    )
    if is_2m_temp:
        return "temperature"

    # B) Pression au Niveau de la Mer (MSL / PRMSL)
    is_msl_pressure = (
        (param_cat == 3 and param_num == 1) or
        type_of_level in ("meansea", "meansealevel") or
        short_name in ("prmsl", "msl", "mslp") or
        "mean sea" in long_name
    )
    if is_msl_pressure:
        return "pressure"

    # C) Nébulosité Totale (TCC)
    is_tcc = (
        short_name in ("tcc", "ccl", "clt") or
        (short_name == "unknown" and "sp1" in grib_file_name.lower() and type_of_level == "surface" and step_type == "instant") or
        (param_cat == 6 and param_num == 1)
    )
    if is_tcc:
        return "total_cloud_cover"

    if short_name in ("lcc", "low_cloud_cover") or (param_cat == 6 and param_num == 3):
        return "low_cloud_cover"
    if short_name in ("mcc", "medium_cloud_cover") or (param_cat == 6 and param_num == 4):
        return "medium_cloud_cover"
    if short_name in ("hcc", "high_cloud_cover") or (param_cat == 6 and param_num == 5):
        return "high_cloud_cover"

    if short_name in ("tp", "total_precipitation") or (param_cat == 1 and param_num == 52):
        return "total_precipitation"
    if short_name in ("sf", "tsnowp", "snow") or (param_cat == 1 and param_num == 66):
        return "snow_precipitation"
    if short_name in ("grpl", "tgrp", "graupel") or (param_cat == 1 and param_num == 75):
        return "graupel_precipitation"

    if short_name in ("10fg", "fg10", "max_i10fg", "gust") or (param_cat == 2 and param_num == 22):
        return "wind_gust_speed"
    if short_name in ("max_10efg", "efg10") or (param_cat == 2 and param_num == 23):
        return "wind_gust_u"
    if short_name in ("max_10nfg", "nfg10") or (param_cat == 2 and param_num == 24):
        return "wind_gust_v"

    if short_name in ("10si", "si10", "ws"):
        return "wind_speed"
    if short_name in ("10wdir",):
        return "wind_direction"
    if short_name in ("10u", "u10", "u"):
        return "wind_u"
    if short_name in ("10v", "v10", "v"):
        return "wind_v"
    if short_name in ("r", "2r", "r2", "r2m", "rh"):
        return "relative_humidity"

    return None


def _finalize_deterministic_grid(
    grid: np.ndarray,
    loaded_steps: set,
    valid_times_dict: Dict[int, str],
    max_steps: int,
    lat_coord: np.ndarray,
    lon_coord: np.ndarray
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Applique les calculs dérivés physiques, sécurités météorologiques et désaccumulation sur la grille."""
    actual_steps = (max(loaded_steps) + 1) if loaded_steps else max_steps
    if actual_steps < max_steps:
        grid = grid[:actual_steps]

    # Calcul dérivé du vent
    u = grid['wind_u']
    v = grid['wind_v']
    valid_wind = (~np.isnan(u)) & (~np.isnan(v))
    computed_ws = np.sqrt(u**2 + v**2)
    grid['wind_speed'] = np.where(valid_wind, computed_ws, grid['wind_speed'])
    wind_dir = (270.0 - np.rad2deg(np.arctan2(v, u))) % 360.0
    grid['wind_direction'] = np.where(valid_wind, wind_dir, grid['wind_direction'])

    nan_wdir = np.isnan(grid['wind_direction'])
    if np.any(nan_wdir):
        grid['wind_direction'] = np.where(nan_wdir, 0.0, grid['wind_direction'])

    grid['wind_speed'] = np.maximum(0.0, np.nan_to_num(grid['wind_speed'], nan=0.0))

    # Rafales
    if 'wind_gust_u' in grid.dtype.names and 'wind_gust_v' in grid.dtype.names:
        gu = grid['wind_gust_u']
        gv = grid['wind_gust_v']
        valid_gust = (~np.isnan(gu)) & (~np.isnan(gv))
        if np.all(np.isnan(grid['wind_gust_speed'])) and np.any(valid_gust):
            grid['wind_gust_speed'] = np.where(valid_gust, np.sqrt(gu**2 + gv**2), grid['wind_speed'])

    if grid.shape[0] > 1:
        nan_wg_0 = np.isnan(grid['wind_gust_speed'][0])
        if np.any(nan_wg_0):
            next_wg = grid['wind_gust_speed'][1]
            fill_wg = nan_wg_0 & (~np.isnan(next_wg))
            grid['wind_gust_speed'][0] = np.where(fill_wg, next_wg, grid['wind_gust_speed'][0])

    nan_wg = np.isnan(grid['wind_gust_speed'])
    if np.any(nan_wg):
        grid['wind_gust_speed'] = np.where(nan_wg, grid['wind_speed'], grid['wind_gust_speed'])

    grid['wind_gust_speed'] = np.maximum(grid['wind_speed'], np.maximum(0.0, grid['wind_gust_speed']))

    # Backfill du pas H+0 pour les variables thermodynamiques vitales (sécurité anti-NaN)
    for thermo_field in ['temperature', 'relative_humidity', 'pressure', 'wind_speed']:
        if thermo_field in grid.dtype.names and grid.shape[0] > 1:
            nan_mask_0 = np.isnan(grid[thermo_field][0])
            if np.any(nan_mask_0):
                next_slice = grid[thermo_field][1]
                fill_mask = nan_mask_0 & (~np.isnan(next_slice))
                if np.any(fill_mask):
                    grid[thermo_field][0] = np.where(fill_mask, next_slice, grid[thermo_field][0])

    if 'temperature' in grid.dtype.names and grid.shape[0] > 1:
        for s in range(1, grid.shape[0]):
            nan_s = np.isnan(grid['temperature'][s])
            if np.any(nan_s):
                prev_s = grid['temperature'][s - 1]
                fill_s = nan_s & (~np.isnan(prev_s))
                if np.any(fill_s):
                    grid['temperature'][s] = np.where(fill_s, prev_s, grid['temperature'][s])

    if 'pressure' in grid.dtype.names and grid.shape[0] > 1:
        for s in range(grid.shape[0]):
            bad_p = (grid['pressure'][s] < 850.0) | np.isnan(grid['pressure'][s])
            if np.any(bad_p):
                if s > 0:
                    prev_p = grid['pressure'][s - 1]
                    fill = bad_p & (prev_p >= 850.0)
                    if np.any(fill):
                        grid['pressure'][s] = np.where(fill, prev_p, grid['pressure'][s])
                elif s + 1 < grid.shape[0]:
                    next_p = grid['pressure'][s + 1]
                    fill = bad_p & (next_p >= 850.0)
                    if np.any(fill):
                        grid['pressure'][s] = np.where(fill, next_p, grid['pressure'][s])

    # Reconstitution de total_cloud_cover depuis les 3 étages
    if np.all(np.isnan(grid['total_cloud_cover'])) and not np.all(np.isnan(grid['low_cloud_cover'])):
        lcc = np.nan_to_num(grid['low_cloud_cover'], nan=0.0) / 100.0
        mcc = np.nan_to_num(grid['medium_cloud_cover'], nan=0.0) / 100.0
        hcc = np.nan_to_num(grid['high_cloud_cover'], nan=0.0) / 100.0
        grid['total_cloud_cover'] = np.clip((1.0 - (1.0 - lcc) * (1.0 - mcc) * (1.0 - hcc)) * 100.0, 0.0, 100.0)

    # Backfill du pas H+0 pour les nuages (et brouillard 10m HP2, sans jamais substituer total_cloud_cover si HP2 absent)
    for c_field in ['total_cloud_cover', 'low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover', 'fog_cloud_cover']:
        if c_field in grid.dtype.names and grid.shape[0] > 1:
            nan_mask_0 = np.isnan(grid[c_field][0])
            if np.any(nan_mask_0):
                next_slice = grid[c_field][1]
                fill_mask = nan_mask_0 & (~np.isnan(next_slice))
                grid[c_field][0] = np.where(fill_mask, next_slice, grid[c_field][0])

    for c_field in ['low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover']:
        if c_field in grid.dtype.names and 'total_cloud_cover' in grid.dtype.names:
            if np.all(np.isnan(grid[c_field])) and not np.all(np.isnan(grid['total_cloud_cover'])):
                grid[c_field] = np.copy(grid['total_cloud_cover'])
            elif np.any(np.isnan(grid[c_field][0])) and not np.all(np.isnan(grid['total_cloud_cover'][0])):
                grid[c_field][0] = np.where(np.isnan(grid[c_field][0]), grid['total_cloud_cover'][0], grid[c_field][0])

    if np.all(np.isnan(grid['total_precipitation'])):
        if not np.all(np.isnan(grid['water_precipitation'])):
            grid['total_precipitation'] = np.copy(grid['water_precipitation'])
        else:
            grid['total_precipitation'] = np.zeros_like(grid['total_precipitation'])

    # Désaccumulation des précipitations en intensités horaires (mm/h)
    # Décalage anticipatif : l'heure h donne le cumul tombant entre h et h+1 (00h = cumul 00h-01h)
    for precip_field in ['total_precipitation', 'snow_precipitation', 'graupel_precipitation', 'water_precipitation']:
        if precip_field in grid.dtype.names and grid.shape[0] > 1:
            cum_vals = np.nan_to_num(grid[precip_field], nan=0.0)
            hourly_vals = np.zeros_like(cum_vals)
            for h in range(grid.shape[0] - 1):
                diff = cum_vals[h + 1] - cum_vals[h]
                hourly_vals[h] = np.where(diff >= 0.0, diff, 0.0)
            # Le dernier pas h = grid.shape[0] - 1 sera complété par IFS dans create_final_arome
            hourly_vals[-1] = 0.0
            grid[precip_field] = hourly_vals

    if 'graupel_precipitation' in grid.dtype.names and grid.shape[0] > 0:
        if np.all(np.isnan(grid['graupel_precipitation'][0])):
            grid['graupel_precipitation'][0] = 0.0

    n_lat, n_lon = grid.shape[1], grid.shape[2]
    meta = {
        'spatial_shape': (n_lat, n_lon),
        'n_steps': actual_steps,
        'latitudes': lat_coord,
        'longitudes': lon_coord,
        'valid_times': [valid_times_dict.get(s, "") for s in range(actual_steps)],
        'has_sp1': True
    }
    return grid, meta


def _load_deterministic_sp1_eccodes(
    sp1_files: List[Path],
    max_steps: int = 49
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Charge les fichiers GRIB2 en 1 seule passe linéaire par fichier via l'API C native ecCodes.
    Zéro fichier .idx temporaire, zéro scan redondant, débit maximal du bus mémoire.
    """
    import eccodes
    print(f"⚡ Décodage haute vitesse ecCodes direct (1 passe linéaire, 0 index tmp, {len(sp1_files)} fichiers)...", flush=True)

    reference_file = sp1_files[0]
    valid_times_dict: Dict[int, str] = {}

    with open(reference_file, "rb") as f_ref:
        gid_ref = eccodes.codes_grib_new_from_file(f_ref)
        if gid_ref is None:
            raise ValueError(f"Impossible de lire le premier message GRIB depuis {reference_file}")
        try:
            ni = int(eccodes.codes_get(gid_ref, "Ni"))
            nj = int(eccodes.codes_get(gid_ref, "Nj"))
            try:
                lats_raw = eccodes.codes_get_array(gid_ref, "latitudes").reshape((nj, ni)).astype(np.float32)
                lons_raw = eccodes.codes_get_array(gid_ref, "longitudes").reshape((nj, ni)).astype(np.float32)
                if np.nanmax(lons_raw) > 180.0:
                    lons_raw = np.where(lons_raw > 180.0, lons_raw - 360.0, lons_raw)
                lat_2d, lon_2d = lats_raw, lons_raw
            except Exception:
                lat_max = float(eccodes.codes_get(gid_ref, "latitudeOfFirstGridPointInDegrees"))
                lat_min = float(eccodes.codes_get(gid_ref, "latitudeOfLastGridPointInDegrees"))
                lon_first = float(eccodes.codes_get(gid_ref, "longitudeOfFirstGridPointInDegrees"))
                lon_last = float(eccodes.codes_get(gid_ref, "longitudeOfLastGridPointInDegrees"))
                if lon_first > 180.0:
                    lon_first -= 360.0
                if lon_last > 180.0:
                    lon_last -= 360.0
                lats_1d = np.linspace(lat_max, lat_min, nj, dtype=np.float32)
                lons_1d = np.linspace(lon_first, lon_last, ni, dtype=np.float32)
                lon_2d, lat_2d = np.meshgrid(lons_1d, lats_1d)
        finally:
            eccodes.codes_release(gid_ref)

    n_lat, n_lon = nj, ni
    grid = create_empty_weather_array((max_steps, n_lat, n_lon), init_nan=True)
    for s in range(max_steps):
        grid[s]['latitude'] = lat_2d
        grid[s]['longitude'] = lon_2d

    loaded_steps = set()
    total_messages = 0

    for idx, grib_file in enumerate(sp1_files, 1):
        block_label = grib_file.name.split("__")[3] if "__" in grib_file.name else grib_file.name
        file_vars_extracted = set()
        file_steps = set()
        msg_count = 0

        with open(grib_file, "rb") as f_grib:
            while True:
                gid = eccodes.codes_grib_new_from_file(f_grib)
                if gid is None:
                    break
                msg_count += 1
                try:
                    step = int(eccodes.codes_get(gid, "step"))
                    if step >= max_steps:
                        continue

                    try:
                        vdate = str(eccodes.codes_get(gid, "validityDate"))
                        vtime = str(eccodes.codes_get(gid, "validityTime")).zfill(4)
                        valid_times_dict[step] = f"{vdate[:4]}-{vdate[4:6]}-{vdate[6:8]} {vtime[:2]}:{vtime[2:]}"
                    except Exception:
                        pass

                    matched_field = _match_eccodes_field(gid, grib_file.name)
                    if matched_field is None:
                        continue

                    if matched_field == "fog_cloud_cover" and step == 0:
                        try:
                            if int(eccodes.codes_get(gid, "bitsPerValue")) == 0:
                                continue
                        except Exception:
                            pass

                    try:
                        missing_val = float(eccodes.codes_get(gid, "missingValue"))
                    except Exception:
                        missing_val = 9999.0

                    raw_vals = eccodes.codes_get_values(gid)
                    arr_2d = raw_vals.reshape((n_lat, n_lon)).astype(np.float32)
                    arr_2d[np.isclose(arr_2d, missing_val, rtol=1e-4, atol=1e-2)] = np.nan
                    arr_2d[arr_2d <= -9000.0] = np.nan

                    # Conversions physiques
                    if matched_field == "temperature" and np.nanmean(arr_2d) > 100.0:
                        arr_2d = arr_2d - 273.15
                    elif matched_field == "pressure" and np.nanmean(arr_2d) > 2000.0:
                        arr_2d = arr_2d / 100.0
                    elif matched_field == "fog_cloud_cover":
                        try:
                            units_str = str(eccodes.codes_get(gid, "units")).strip()
                        except Exception:
                            units_str = ""
                        if not np.all(np.isnan(arr_2d)) and (units_str != "%" or np.nanmax(arr_2d) <= 1.05):
                            arr_2d = np.clip(arr_2d * 100.0, 0.0, 100.0)
                    elif "cloud_cover" in matched_field and np.nanmax(arr_2d) <= 1.0:
                        arr_2d = arr_2d * 100.0

                    grid[matched_field][step] = arr_2d
                    file_vars_extracted.add(matched_field)
                    file_steps.add(step)
                    loaded_steps.add(step)
                finally:
                    eccodes.codes_release(gid)

        total_messages += msg_count
        step_range_str = f"H+{min(file_steps):02d}..H+{max(file_steps):02d}" if file_steps else "aucun pas"
        print(f"  [{idx:02d}/{len(sp1_files):02d}] ecCodes : {block_label} ({msg_count} msgs) -> {len(file_vars_extracted)} variables sur {step_range_str}", flush=True)

    lat_coord = lat_2d[:, 0] if lat_2d.ndim == 2 else lat_2d
    lon_coord = lon_2d[0, :] if lon_2d.ndim == 2 else lon_2d

    return _finalize_deterministic_grid(
        grid=grid,
        loaded_steps=loaded_steps,
        valid_times_dict=valid_times_dict,
        max_steps=max_steps,
        lat_coord=lat_coord,
        lon_coord=lon_coord
    )


def _load_deterministic_sp1_cfgrib(
    sp1_files: List[Path],
    parser: AromeParser,
    max_steps: int = 49
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Mode de repli classique utilisant cfgrib / xarray si ecCodes n'est pas disponible."""
    reference_file = sp1_files[0]
    lat_coord, lon_coord = None, None
    valid_times_dict = {}

    ref_datasets = parser.load_all_grib_datasets(reference_file)
    for ds_ref in ref_datasets:
        for k in ['latitude', 'lat', 'latitudes']:
            if k in ds_ref.coords:
                lat_coord = ds_ref[k].values
                break
        for k in ['longitude', 'lon', 'longitudes']:
            if k in ds_ref.coords:
                lon_coord = ds_ref[k].values
                break
        if lat_coord is not None and lon_coord is not None:
            break

    if lat_coord is None or lon_coord is None:
        raise ValueError(f"Impossible d'extraire les coordonnées spatiales depuis {reference_file}")

    if lat_coord.ndim == 1 and lon_coord.ndim == 1:
        n_lat, n_lon = len(lat_coord), len(lon_coord)
        lon_2d, lat_2d = np.meshgrid(lon_coord, lat_coord)
    else:
        n_lat, n_lon = lat_coord.shape
        lat_2d, lon_2d = lat_coord, lon_coord

    grid = create_empty_weather_array((max_steps, n_lat, n_lon), init_nan=True)
    for s in range(max_steps):
        grid[s]['latitude'] = lat_2d
        grid[s]['longitude'] = lon_2d

    loaded_steps = set()
    for idx, grib_file in enumerate(sp1_files, 1):
        block_label = grib_file.name.split("__")[3] if "__" in grib_file.name else grib_file.name
        print(f"  [{idx:02d}/{len(sp1_files):02d}] Décodage cfgrib repli : {block_label}...", flush=True)
        file_vars_extracted = set()
        file_steps = set()
        try:
            datasets = parser.load_all_grib_datasets(grib_file)
            for ds in datasets:
                step_indices = []
                if 'step' in ds.coords:
                    step_vals = np.atleast_1d(ds['step'].values)
                    for val in step_vals:
                        if hasattr(val, 'dtype') and 'timedelta' in str(val.dtype):
                            h = int(val / np.timedelta64(1, 'h'))
                        else:
                            h = int(val)
                        step_indices.append(h)
                elif 'valid_time' in ds.coords:
                    vt_vals = np.atleast_1d(ds['valid_time'].values)
                    step_indices = list(range(len(vt_vals)))

                for h in step_indices:
                    if h < max_steps:
                        loaded_steps.add(h)
                        file_steps.add(h)

                if 'valid_time' in ds.coords:
                    vt_vals = np.atleast_1d(ds['valid_time'].values)
                    for h_step, vt in zip(step_indices, vt_vals):
                        if h_step < max_steps:
                            valid_times_dict[h_step] = str(vt)

                for var_name, da in ds.data_vars.items():
                    var_str = str(var_name).lower()
                    grib_cat = da.attrs.get('GRIB_parameterCategory')
                    grib_param = da.attrs.get('GRIB_parameterNumber')
                    grib_level_type = str(da.attrs.get('GRIB_typeOfLevel', '')).lower()
                    grib_step_type = str(da.attrs.get('GRIB_stepType', '')).lower()
                    grib_short = str(da.attrs.get('GRIB_shortName', '')).lower()
                    grib_long = str(da.attrs.get('GRIB_name', '')).lower()
                    grib_level = da.attrs.get('GRIB_level')
                    coord_level = da.coords['heightAboveGround'].values if 'heightAboveGround' in da.coords else None
                    is_level_10 = (grib_level == 10) or (
                        coord_level is not None and np.ndim(coord_level) == 0 and float(coord_level) == 10.0
                    )
                    is_fog_cc = (
                        (var_str == "cc" or grib_short == "cc" or (grib_cat == 6 and grib_param == 32))
                        and grib_level_type in ("heightaboveground", "heightabovegroundlayer")
                        and is_level_10
                    )

                    if "__hp2__" in grib_file.name.lower():
                        matched_field = "fog_cloud_cover" if is_fog_cc else None
                        if matched_field is None:
                            continue
                    else:
                        matched_field = "fog_cloud_cover" if is_fog_cc else None

                    if matched_field is None:
                        for prefix, f_name in AROME_VARIABLE_MAPPING.items():
                            if prefix.lower() == var_str:
                                matched_field = f_name
                                break

                    if matched_field is None:
                        for prefix, f_name in AROME_VARIABLE_MAPPING.items():
                            if len(prefix) >= 4 and len(var_str) >= 4 and (prefix.lower() in var_str or var_str in prefix.lower()):
                                matched_field = f_name
                                break

                    if matched_field is None:
                        is_msl_pressure = (
                            (grib_cat == 3 and grib_param == 1) or
                            grib_level_type in ("meansea", "meansealevel") or
                            "prmsl" in grib_short or "msl" in grib_short or "mslp" in grib_short or "mean sea" in grib_long or
                            var_str == "prmsl"
                        ) and (grib_level_type not in ("surface", "ground", "heightaboveground") or "mean sea" in grib_long or "prmsl" in grib_short)

                        is_tcc = (
                            var_str in ("tcc", "ccl", "clt") or
                            (var_str == "unknown" and "sp1" in grib_file.name.lower() and grib_level_type == "surface" and grib_step_type == "instant") or
                            (grib_cat == 6 and grib_param == 1)
                        )

                        is_2m_temp = (
                            (var_str in ("t2m", "2t") or grib_short in ("t2m", "2t") or (grib_short == "t" and grib_level_type in ("heightaboveground", "heightabovegroundlayer") and (da.attrs.get('GRIB_level') == 2 or '2' in str(da.attrs.get('level', ''))))) or
                            (grib_cat == 0 and grib_param == 0 and grib_step_type in ("instant", "") and grib_level_type in ("heightaboveground", "heightabovegroundlayer")) or
                            (grib_long in ("2 metre temperature", "2m temperature") and grib_step_type in ("instant", ""))
                        ) and (
                            var_str not in ("min_2t", "max_2t", "mn2t", "mx2t", "2d", "2sh", "2r", "r2m", "d2m") and
                            grib_short not in ("min_2t", "max_2t", "mn2t", "mx2t", "2d", "2sh", "2r", "r2m", "d2m") and
                            "minimum" not in grib_long and "maximum" not in grib_long and "dew" not in grib_long and "specific" not in grib_long and
                            grib_level_type not in ("surface", "ground", "depthbelowlandlayer")
                        )

                        if is_2m_temp:
                            matched_field = "temperature"
                        elif is_msl_pressure:
                            matched_field = "pressure"
                        elif is_tcc:
                            matched_field = "total_cloud_cover"
                        elif var_str in ("lcc", "low_cloud_cover") or (grib_cat == 6 and grib_param == 3):
                            matched_field = "low_cloud_cover"
                        elif var_str in ("mcc", "medium_cloud_cover") or (grib_cat == 6 and grib_param == 4):
                            matched_field = "medium_cloud_cover"
                        elif var_str in ("hcc", "high_cloud_cover") or (grib_cat == 6 and grib_param == 5):
                            matched_field = "high_cloud_cover"
                        elif grib_cat == 1 and grib_param == 52:
                            matched_field = "total_precipitation"
                        elif grib_cat == 1 and grib_param == 66:
                            matched_field = "snow_precipitation"
                        elif grib_cat == 1 and grib_param == 75:
                            matched_field = "graupel_precipitation"
                        elif grib_cat == 2 and grib_param == 22:
                            matched_field = "wind_gust_speed"
                        elif grib_cat == 2 and grib_param == 23:
                            matched_field = "wind_gust_u"
                        elif grib_cat == 2 and grib_param == 24:
                            matched_field = "wind_gust_v"

                    if matched_field is None:
                        continue

                    if matched_field == "temperature":
                        grib_name = str(da.attrs.get('GRIB_name', '')).lower()
                        if (grib_level_type in ("surface", "ground", "depthbelowlandlayer") or "surface temperature" in grib_name or "skin" in grib_name) and grib_short not in ("2t", "t2m"):
                            continue

                    file_vars_extracted.add(matched_field)
                    raw_data = np.squeeze(da.values)

                    if matched_field == "temperature" and np.nanmean(raw_data) > 100:
                        raw_data = raw_data - 273.15
                    elif matched_field == "pressure" and np.nanmean(raw_data) > 2000:
                        raw_data = raw_data / 100.0
                    elif matched_field == "fog_cloud_cover":
                        units_str = str(da.attrs.get('units', da.attrs.get('GRIB_units', ''))).strip()
                        if not np.all(np.isnan(raw_data)) and (units_str != "%" or np.nanmax(raw_data) <= 1.05):
                            raw_data = np.clip(raw_data * 100.0, 0.0, 100.0)
                    elif "cloud_cover" in matched_field and np.nanmax(raw_data) <= 1.0:
                        raw_data = raw_data * 100.0

                    if raw_data.ndim == 3:
                        has_step1_valid = (
                            1 in step_indices
                            and step_indices.index(1) < raw_data.shape[0]
                            and not np.all(np.isnan(raw_data[step_indices.index(1)]))
                        )
                        for idx_in_file, h_step in enumerate(step_indices):
                            if h_step < max_steps and idx_in_file < raw_data.shape[0]:
                                slice_2d = raw_data[idx_in_file]
                                if matched_field == "fog_cloud_cover" and h_step == 0 and has_step1_valid:
                                    finite_vals = slice_2d[~np.isnan(slice_2d)]
                                    if finite_vals.size > 0 and np.all(finite_vals == 0.0):
                                        continue
                                grid[matched_field][h_step] = slice_2d
                    elif raw_data.ndim == 2 and len(step_indices) == 1:
                        h_step = step_indices[0]
                        if h_step < max_steps:
                            grid[matched_field][h_step] = raw_data

            print(f"       -> {len(file_vars_extracted)} variables extraites sur les pas H+{min(file_steps):02d}..H+{max(file_steps):02d}", flush=True)

        except Exception as e:
            print(f"⚠️ Erreur lecture fichier SP1 {grib_file.name} : {e}", file=sys.stderr)

    return _finalize_deterministic_grid(
        grid=grid,
        loaded_steps=loaded_steps,
        valid_times_dict=valid_times_dict,
        max_steps=max_steps,
        lat_coord=lat_coord,
        lon_coord=lon_coord
    )


# ==============================================================================
# 4. CHARGEMENT DÉTERMINISTE HAUTE RÉSOLUTION (POINT D'ENTRÉE)
# ==============================================================================

def load_deterministic_sp1(
    det_dir: Union[str, Path],
    parser: Optional[AromeParser] = None,
    max_steps: int = 49
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Charge les fichiers paquets SP1, SP2, SP3 et HP2 [cc 10m] (Thermodynamique, Pression, Précipitations, Nuages et Brouillard 10m)
    dans une matrice NumPy structurée 3D (n_steps, n_lat, n_lon).
    Utilise ecCodes en priorité (1 passe linéaire, 0 index tmp), ou repli sur cfgrib.
    """
    det_dir = Path(det_dir)

    sp_files = sorted(
        list(set(
            list(det_dir.glob("*SP1*.grib2"))
            + list(det_dir.glob("*SP2*.grib2"))
            + list(det_dir.glob("*SP3*.grib2"))
            + list(det_dir.glob("*HP2*.grib2"))
            + list(det_dir.glob("*.grib2"))
        )),
        key=lambda p: (
            0 if "__SP1__" in p.name else (1 if "__SP2__" in p.name else (2 if "__SP3__" in p.name else 3)),
            p.name,
        ),
    )
    if not sp_files:
        raise FileNotFoundError(f"Aucun fichier GRIB SP1/SP2/SP3/HP2 trouvé dans {det_dir}")

    run_timestamps = set()
    for f in sp_files:
        parts = f.stem.split("__")
        if len(parts) >= 5:
            run_timestamps.add(parts[4])

    if run_timestamps:
        latest_run_in_dir = sorted(list(run_timestamps))[-1]
        sp1_files = [f for f in sp_files if latest_run_in_dir in f.name]
        print(f"Chargement Déterministe (SP1 + SP2 + SP3 + HP2 [cc 10m], Run : {latest_run_in_dir}, {len(sp1_files)} fichiers)...", flush=True)
    else:
        sp1_files = sp_files
        print(f"Chargement Déterministe ({len(sp1_files)} fichiers)...", flush=True)

    # 1. Priorité absolue : Décodage haute vitesse ecCodes en 1 passe
    if HAS_ECCODES:
        try:
            return _load_deterministic_sp1_eccodes(sp1_files=sp1_files, max_steps=max_steps)
        except Exception as e_ec:
            print(f"⚠️ Décodage ecCodes direct en échec ({e_ec}), repli sur cfgrib...", file=sys.stderr)

    # 2. Repli : Décodage via cfgrib
    if parser is None:
        parser = AromeParser()
    return _load_deterministic_sp1_cfgrib(sp1_files=sp1_files, parser=parser, max_steps=max_steps)


# ==============================================================================
# 5. CHARGEMENT D'UN MEMBRE WCS CLASSIQUE (FALLBACK)
# ==============================================================================

def load_member_data(
    member_dir: Union[str, Path],
    parser: Optional[AromeParser] = None,
    compute_derived: bool = True,
    base_grid: Optional[np.ndarray] = None
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """Charge les fichiers .grib2 individuels d'un membre WCS."""
    member_dir = Path(member_dir)
    if not member_dir.exists():
        raise FileNotFoundError(f"Dossier du membre introuvable : {member_dir}")
    if parser is None:
        parser = AromeParser()

    grib_files = list(member_dir.glob("*.grib2")) + list(member_dir.glob("*.grib"))
    if not grib_files and base_grid is None:
        raise FileNotFoundError(f"Aucun fichier GRIB trouvé dans {member_dir}")

    if base_grid is not None:
        grid = np.copy(base_grid)
        meta = {}
    elif grib_files:
        temp_files = [f for f in grib_files if "TEMPERATURE" in f.name]
        reference_grib = temp_files[0] if temp_files else grib_files[0]
        with parser.load_grib_dataset(reference_grib) as ds:
            lat = ds.get('latitude', ds.get('lat')).values
            lon = ds.get('longitude', ds.get('lon')).values
            steps = ds.get('step').values if 'step' in ds.coords else [0]
            n_steps = len(steps) if np.ndim(steps) > 0 else 1
            n_lat, n_lon = (len(lat), len(lon)) if lat.ndim == 1 else lat.shape
            grid = create_empty_weather_array((n_steps, n_lat, n_lon), init_nan=True)
            meta = {'spatial_shape': (n_lat, n_lon), 'n_steps': n_steps, 'latitudes': lat, 'longitudes': lon}
    else:
        raise ValueError("Impossible d'allouer la grille.")

    for grib_file in grib_files:
        matched_field = None
        for prefix, field_name in AROME_VARIABLE_MAPPING.items():
            if prefix in grib_file.name:
                matched_field = field_name
                break
        if matched_field is None:
            continue
        try:
            with parser.load_grib_dataset(grib_file) as ds:
                raw_data = np.squeeze(_extract_primary_data_array(ds))
                if matched_field == "temperature" and np.nanmean(raw_data) > 100:
                    raw_data = raw_data - 273.15
                elif matched_field == "pressure" and np.nanmean(raw_data) > 2000:
                    raw_data = raw_data / 100.0
                elif "cloud_cover" in matched_field and np.nanmax(raw_data) <= 1.0:
                    raw_data = raw_data * 100.0

                start_step = 0
                if 'step' in ds.coords:
                    step_vals = np.atleast_1d(ds['step'].values)
                    if len(step_vals) > 0:
                        s0 = step_vals[0]
                        start_step = int(s0 / np.timedelta64(1, 'h')) if hasattr(s0, 'dtype') and 'timedelta' in str(s0.dtype) else int(s0)

                if raw_data.ndim == 3:
                    n_raw = raw_data.shape[0]
                    end_step = min(grid.shape[0], start_step + n_raw)
                    grid[matched_field][start_step:end_step] = raw_data[:(end_step - start_step)]
                elif raw_data.ndim == 2:
                    grid[matched_field][start_step] = raw_data
        except Exception as e:
            print(f"⚠️ Erreur lecture {grib_file.name} : {e}", file=sys.stderr)

    if compute_derived:
        u = grid['wind_u']
        v = grid['wind_v']
        valid_wind = (~np.isnan(u)) & (~np.isnan(v))
        grid['wind_speed'] = np.where(valid_wind, np.sqrt(u**2 + v**2), np.nan)
        wind_dir = (270.0 - np.rad2deg(np.arctan2(v, u))) % 360.0
        grid['wind_direction'] = np.where(valid_wind, wind_dir, np.nan)
        gu = grid['wind_gust_u']
        gv = grid['wind_gust_v']
        valid_gust = (~np.isnan(gu)) & (~np.isnan(gv))
        grid['wind_gust_speed'] = np.where(valid_gust, np.sqrt(gu**2 + gv**2), grid['wind_speed'])

    return grid, meta


# ==============================================================================
# 6. CHARGEMENT UNIFIÉ AROME (DÉTERMINISTE)
# ==============================================================================

def load_arome_data(
    arome_dir: Union[str, Path] = "data/arome/raw"
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Point d'entrée principal pour charger les données AROME :
    Charge la matrice 3D structurée [n_steps, n_lat, n_lon] au format WEATHER_POINT_DTYPE
    depuis les paquets Open Data S3 Déterministes (SP1, SP2, SP3).
    Architecture 100% Déterministe.
    """
    arome_path = Path(arome_dir)
    if not arome_path.exists():
        for fallback in [Path("data/arome/raw"), Path("data/arome")]:
            if fallback.exists():
                arome_path = fallback
                break
        else:
            raise FileNotFoundError(f"Répertoire AROME introuvable : {arome_dir}")

    parser = AromeParser() if not HAS_ECCODES else None

    det_dir = arome_path / "DETERMINISTIC"
    if not det_dir.exists() or not (list(det_dir.glob("*.grib2")) or list(det_dir.glob("*.grib"))):
        for candidate in [arome_path / "raw" / "DETERMINISTIC", arome_path / "raw", arome_path]:
            if candidate.exists() and (list(candidate.glob("*.grib2")) or list(candidate.glob("*.grib"))):
                det_dir = candidate
                break
        else:
            raise FileNotFoundError(f"Aucun paquet GRIB2 Déterministe (SP1/SP2/SP3) trouvé dans {arome_path}")

    print(f"Chargement Haute Résolution Déterministe AROME (SP1/SP2/SP3) depuis {det_dir}...")
    member_0, meta = load_deterministic_sp1(det_dir, parser=parser, max_steps=61)
    meta['has_sp1_deterministic'] = True

    return member_0, meta
