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

try:
    from src.IFS.parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MID_TERM_POINT_DTYPE
except ImportError:
    from IFS.parse_ifs_medium_term import FINAL_WEATHER_POINT_DTYPE as MID_TERM_POINT_DTYPE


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
