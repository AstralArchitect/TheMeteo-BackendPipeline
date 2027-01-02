"""Bridge Python ctypes vers le coeur C optimise libthemeteo.so (Short Term & Mid Term separes)."""

from .core import TmAromeAltStats, TmArpegeRunStats, TmStepStats
from .mid_term import MID_TERM_POINT_DTYPE, BaseMidTermParser, create_mid_term_parser
from .serializer import (
    TM_LAYOUT_LAT_LON_STEP,
    TM_LAYOUT_STEP_LAT_LON,
    TM_LAYOUT_STEP_POINTS,
    serialize_extended_bin,
    serialize_short_term_bin,
    serialize_short_term_buf,
)
from .short_term import (
    SHORT_TERM_POINT_DTYPE,
    AromeAltCWriter,
    BaseShortTermParser,
    IfsShortCParser,
    create_short_term_parser,
    interpolate_short_term_3h_to_1h,
    process_arpege_run_c,
)

__all__ = [
    "TmAromeAltStats",
    "TmArpegeRunStats",
    "TmStepStats",
    "SHORT_TERM_POINT_DTYPE",
    "MID_TERM_POINT_DTYPE",
    "AromeAltCWriter",
    "BaseShortTermParser",
    "BaseMidTermParser",
    "IfsShortCParser",
    "create_short_term_parser",
    "interpolate_short_term_3h_to_1h",
    "process_arpege_run_c",
    "create_mid_term_parser",
    "TM_LAYOUT_LAT_LON_STEP",
    "TM_LAYOUT_STEP_LAT_LON",
    "TM_LAYOUT_STEP_POINTS",
    "serialize_short_term_bin",
    "serialize_short_term_buf",
    "serialize_extended_bin",
]
