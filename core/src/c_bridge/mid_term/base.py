#!/usr/bin/env python3
"""
Contrat abstrait dedie aux parsers Moyen Terme (IFS Ensemble P10/P50/P90, J+2 a J+8) :
  - Sortie stricte au format FINAL_WEATHER_POINT_DTYPE de parse_ifs_medium_term
  - Totalement independant du contrat Court Terme
"""

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from src.c_bridge.core import BufferLike, NativeContext

# Contrat binaire Moyen Terme (66 octets/point, Float16 compact, H+48 à H+168)
MID_TERM_POINT_DTYPE = np.dtype([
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
    ('total_cloud_cover_p90', 'f2'),
])


class BaseMidTermParser(NativeContext, ABC):
    """Classe de base pour les parsers Moyen Terme C (centiles P10/P50/P90)."""

    def __init__(
        self,
        max_points: int,
        max_ens_members: int = 50,
        n_threads: int = 0,
        so_path: Optional[Path] = None,
    ) -> None:
        super().__init__(
            max_points=max_points,
            max_ens_members=max_ens_members,
            n_threads=n_threads,
            so_path=so_path,
        )

    @abstractmethod
    def parse_step(
        self,
        step_hours: int,
        dt_hours: float,
        inputs: Mapping[str, Optional[BufferLike]],
        out: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Parse une echeance moyen terme (centiles P10/P50/P90) depuis des tampons en RAM."""
