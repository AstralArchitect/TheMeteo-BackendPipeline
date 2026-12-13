"""Parsers C Court Terme (IFS Short, futur AROME)."""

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
    "SHORT_TERM_POINT_DTYPE",
    "BaseShortTermParser",
    "IfsShortCParser",
    "create_short_term_parser",
    "interpolate_short_term_3h_to_1h",
    "pack_short_history_c",
    "unpack_short_history_c",
]
