#!/usr/bin/env python3
"""
Contrat abstrait dedie aux parsers Court Terme (IFS Short, futur AROME) :
  - Sortie stricte au format FINAL_WEATHER_POINT_DTYPE (81 octets/point)
  - Helper parse_step_files() utilisant mmap zero-copie sur /dev/shm
"""

from abc import ABC, abstractmethod
import mmap
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

import numpy as np

from src.c_bridge.core import BufferLike, NativeContext

# Contrat binaire Court Terme (81 octets/point, identique à AROME et IFS Short)
SHORT_TERM_POINT_DTYPE = np.dtype([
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
    ('wind_speed', 'f4'),           # Vitesse scalaire du vent (m/s)
    ('wind_direction', 'f4'),       # Direction d'où vient le vent (0-360°)

    # Rafales de vent
    ('wind_gust_speed', 'f4'),      # Vitesse maximale des rafales (m/s)

    # Précipitations et nuages
    ('total_precipitation', 'f4'),        # Précipitations cumulées totales (mm)
    ('precipitation_q90', 'f4'),          # Précipitation Q90 (mm)
    ('precipitation_cond', 'f4'),         # Précipitation conditionnelle (mm)
    ('snow_precipitation', 'f4'),         # Précipitations de neige (mm)
    ('low_cloud_cover', 'f4'),      # Nébulosité basse (NaN pour IFS)
    ('medium_cloud_cover', 'f4'),   # Nébulosité moyenne (NaN pour IFS)
    ('high_cloud_cover', 'f4'),     # Nébulosité haute (NaN pour IFS)
    ('total_cloud_cover', 'f4'),    # Nébulosité totale (0-100%)
])


class BaseShortTermParser(NativeContext, ABC):
    """Classe de base pour tous les parsers Court Terme C."""

    def __init__(
        self,
        max_points: int,
        max_ens_members: int,
        n_threads: int = 0,
        so_path: Optional[Path] = None,
    ) -> None:
        if SHORT_TERM_POINT_DTYPE.itemsize != 81:
            raise RuntimeError(
                f"Incoherence contrat binaire Court Terme : {SHORT_TERM_POINT_DTYPE.itemsize} octets (81 attendus)"
            )
        super().__init__(
            max_points=max_points,
            max_ens_members=max_ens_members,
            n_threads=n_threads,
            so_path=so_path,
        )

    def _prepare_output(self, out: Optional[np.ndarray]) -> np.ndarray:
        expected_pts = self.expected_points
        if out is None:
            return np.empty(expected_pts, dtype=SHORT_TERM_POINT_DTYPE)
        if out.dtype != SHORT_TERM_POINT_DTYPE:
            raise TypeError(f"out.dtype doit etre SHORT_TERM_POINT_DTYPE, recu {out.dtype}")
        if not out.flags["C_CONTIGUOUS"]:
            raise ValueError("out doit etre contigu en memoire (C_CONTIGUOUS)")
        if out.size < expected_pts:
            raise ValueError(f"out trop petit ({out.size} < {expected_pts})")
        return out

    @abstractmethod
    def parse_step(
        self,
        step_hours: int,
        dt_hours: float,
        inputs: Mapping[str, Optional[BufferLike]],
        out: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Parse une echeance court terme depuis des tampons en RAM."""

    def parse_step_files(
        self,
        step_hours: int,
        dt_hours: float,
        file_paths: Mapping[str, Optional[Union[str, Path]]],
        out: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        """Ouvre les fichiers GRIB2 via mmap (zero copie) et delegue a parse_step()."""
        opened_files = []
        mmaps = []
        inputs: Dict[str, Optional[BufferLike]] = {}
        try:
            for key, path_val in file_paths.items():
                if path_val is None:
                    inputs[key] = None
                    continue
                f = open(path_val, "rb")
                opened_files.append(f)
                mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
                mmaps.append(mm)
                inputs[key] = mm
            return self.parse_step(step_hours=step_hours, dt_hours=dt_hours, inputs=inputs, out=out)
        finally:
            for mm in reversed(mmaps):
                mm.close()
            for f in reversed(opened_files):
                f.close()
