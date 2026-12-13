"""Parsers C Moyen Terme (IFS Ensemble P10/P50/P90)."""

from .base import MID_TERM_POINT_DTYPE, BaseMidTermParser
from .ifs_mid_c import IfsMidTermCParser, finalize_mid_term_3h_grid


def create_mid_term_parser(model: str = "ifs", **kwargs) -> BaseMidTermParser:
    key = model.strip().lower()
    if key in ("ifs", "ifs_0p25", "ifs_0p1", "ifs_mid"):
        return IfsMidTermCParser(**kwargs)
    raise NotImplementedError(
        f"Le parser C Moyen Terme pour {model!r} n'est pas encore implemente dans c_core/src/mid_term/."
    )


__all__ = [
    "MID_TERM_POINT_DTYPE",
    "BaseMidTermParser",
    "IfsMidTermCParser",
    "create_mid_term_parser",
    "finalize_mid_term_3h_grid",
]
