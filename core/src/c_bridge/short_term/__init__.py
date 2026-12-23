"""Parsers C Court Terme (IFS Short, ARPEGE 0.1°, futur AROME)."""

from .arpege_short_c import (
    ARPEGE_N_LAT,
    ARPEGE_N_LON,
    ARPEGE_N_POINTS,
    process_arpege_run_c,
)
from .base import SHORT_TERM_POINT_DTYPE, BaseShortTermParser
from .history import pack_short_history_c, unpack_short_history_c
from .ifs_short_c import IfsShortCParser
from .interp import interpolate_short_term_3h_to_1h


def create_short_term_parser(model: str = "ifs", **kwargs) -> BaseShortTermParser:
    key = model.strip().lower()
    if key in ("ifs", "ifs_short"):
        return IfsShortCParser(**kwargs)
    raise ValueError(f"Modele court terme C non supporte : {model!r}")


__all__ = [
    "ARPEGE_N_LAT",
    "ARPEGE_N_LON",
    "ARPEGE_N_POINTS",
    "SHORT_TERM_POINT_DTYPE",
    "BaseShortTermParser",
    "IfsShortCParser",
    "create_short_term_parser",
    "interpolate_short_term_3h_to_1h",
    "pack_short_history_c",
    "process_arpege_run_c",
    "unpack_short_history_c",
]
