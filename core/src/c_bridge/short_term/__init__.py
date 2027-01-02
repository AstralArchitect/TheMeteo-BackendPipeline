"""Parsers C Court Terme (IFS Short, ARPEGE 0.1°, futur AROME)."""

from .arome_alt_c import (
    AROME_ALT_FIRST_STEP_HOUR,
    AROME_ALT_N_HOURS,
    AROME_ALT_SCALES,
    AROME_ALT_TOTAL_BYTES,
    HIGH_AERO_BYTE_SIZE,
    HIGH_LEVEL_SPECS,
    HIGH_METEO_BYTE_SIZE,
    HIGH_N_LAT,
    HIGH_N_LON,
    HIGH_PL_LEVELS_HPA,
    HIGH_POINT_BYTE_SIZE,
    HIGH_SECTION_OFFSET,
    LOW_AERO_BYTE_SIZE,
    LOW_AGL_LEVELS_M,
    LOW_LEVEL_SPECS,
    LOW_METEO_BYTE_SIZE,
    LOW_N_LAT,
    LOW_N_LON,
    LOW_POINT_BYTE_SIZE,
    LOW_SECTION_OFFSET,
    PKG_NAME_TO_ID,
    AromeAltCWriter,
)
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
    "AROME_ALT_FIRST_STEP_HOUR",
    "AROME_ALT_N_HOURS",
    "AROME_ALT_SCALES",
    "AROME_ALT_TOTAL_BYTES",
    "ARPEGE_N_LAT",
    "ARPEGE_N_LON",
    "ARPEGE_N_POINTS",
    "HIGH_AERO_BYTE_SIZE",
    "HIGH_LEVEL_SPECS",
    "HIGH_METEO_BYTE_SIZE",
    "HIGH_N_LAT",
    "HIGH_N_LON",
    "HIGH_PL_LEVELS_HPA",
    "HIGH_POINT_BYTE_SIZE",
    "HIGH_SECTION_OFFSET",
    "LOW_AERO_BYTE_SIZE",
    "LOW_AGL_LEVELS_M",
    "LOW_LEVEL_SPECS",
    "LOW_METEO_BYTE_SIZE",
    "LOW_N_LAT",
    "LOW_N_LON",
    "LOW_POINT_BYTE_SIZE",
    "LOW_SECTION_OFFSET",
    "PKG_NAME_TO_ID",
    "SHORT_TERM_POINT_DTYPE",
    "AromeAltCWriter",
    "BaseShortTermParser",
    "IfsShortCParser",
    "create_short_term_parser",
    "interpolate_short_term_3h_to_1h",
    "pack_short_history_c",
    "process_arpege_run_c",
    "unpack_short_history_c",
]
