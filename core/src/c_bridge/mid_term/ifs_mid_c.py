#!/usr/bin/env python3
"""
Pont Python -> C pour le Moyen Terme IFS Ensemble (P10/P50/P90) :
  - IfsMidTermCParser : appelle tm_ifs_mid_parse_step
  - finalize_mid_term_3h_grid : appelle tm_mid_finalize_3h_grid
"""

import ctypes
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from src.c_bridge.core import BufferLike, TmStepStats, as_uint8_ptr, get_c_lib
from src.c_bridge.mid_term.base import MID_TERM_POINT_DTYPE, BaseMidTermParser


def _bind_ifs_mid_functions(lib: ctypes.CDLL) -> None:
    if getattr(lib, "_tm_ifs_mid_bound", False):
        return

    lib.tm_ifs_mid_parse_step.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_float,
        ctypes.POINTER(ctypes.c_uint8),
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.POINTER(TmStepStats),
    ]
    lib.tm_ifs_mid_parse_step.restype = ctypes.c_int

    lib.tm_mid_finalize_3h_grid.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_int32,
    ]
    lib.tm_mid_finalize_3h_grid.restype = ctypes.c_int

    lib._tm_ifs_mid_bound = True


class IfsMidTermCParser(BaseMidTermParser):
    """Parser C persistant pour IFS Moyen Terme Ensemble (0.25° ou 0.1°)."""

    def __init__(
        self,
        max_points: int = 721 * 1440,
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
        _bind_ifs_mid_functions(self._lib)

    def parse_step(
        self,
        step_hours: int,
        dt_hours: float,
        inputs: Mapping[str, Optional[BufferLike]],
        out: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        if not self._ctx:
            raise RuntimeError("Contexte C ferme")

        enfo_buf = inputs.get("enfo")
        if enfo_buf is None:
            raise ValueError("IfsMidTermCParser.parse_step requiert inputs['enfo']")

        expected = self.expected_points
        if out is None:
            out_arr = np.empty((expected,), dtype=MID_TERM_POINT_DTYPE)
        else:
            if out.dtype != MID_TERM_POINT_DTYPE:
                raise ValueError(f"dtype attendu {MID_TERM_POINT_DTYPE}, recu {out.dtype}")
            if not out.flags["C_CONTIGUOUS"]:
                raise ValueError("Le tableau 'out' doit etre contigu en memoire (C_CONTIGUOUS)")
            if out.size < expected:
                raise ValueError(f"Capacite 'out' insuffisante: {out.size} < {expected}")
            out_arr = out

        enfo_ptr, enfo_len = as_uint8_ptr(enfo_buf)
        if enfo_ptr is None or enfo_len == 0:
            raise ValueError("Tampon GRIB 'enfo' vide")

        stats = TmStepStats()
        rc = self._lib.tm_ifs_mid_parse_step(
            self._ctx,
            ctypes.c_int32(int(step_hours)),
            ctypes.c_float(float(dt_hours)),
            enfo_ptr,
            ctypes.c_size_t(enfo_len),
            ctypes.c_void_p(out_arr.ctypes.data),
            ctypes.c_int32(out_arr.size),
            ctypes.byref(stats),
        )
        if rc != 0:
            d = stats.to_dict()
            detail = d.get("missing_param", "")
            raise RuntimeError(
                f"tm_ifs_mid_parse_step (step={step_hours}h) erreur {rc}: {self.format_error(rc, detail)}"
            )

        stats_dict = stats.to_dict()
        n_active = stats_dict["n_active_points"]
        return out_arr[:n_active], stats_dict


def finalize_mid_term_3h_grid(
    src: np.ndarray,
    src_steps: Sequence[int],
    target_steps: Sequence[int],
    dst: Optional[np.ndarray] = None,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> np.ndarray:
    """
    Finalise une grille moyen terme en C (OpenMP) :
      - Interpolation temporelle lineaire/circulaire (3h/6h -> grille 3h uniforme)
      - Decalage anticipatif de 3h sur les precipitations
      - Reevaluation WMO
    """
    if src.ndim != 2 or src.dtype != MID_TERM_POINT_DTYPE:
        raise ValueError(f"src doit etre 2D de dtype {MID_TERM_POINT_DTYPE}")
    if not src.flags["C_CONTIGUOUS"]:
        src = np.ascontiguousarray(src)

    n_src_steps, n_points = src.shape
    src_steps_arr = np.ascontiguousarray(src_steps, dtype=np.int32)
    tgt_steps_arr = np.ascontiguousarray(target_steps, dtype=np.int32)
    n_tgt_steps = int(tgt_steps_arr.size)

    if src_steps_arr.size != n_src_steps:
        raise ValueError(f"len(src_steps) ({src_steps_arr.size}) != src.shape[0] ({n_src_steps})")

    if dst is None:
        dst_arr = np.empty((n_tgt_steps, n_points), dtype=MID_TERM_POINT_DTYPE)
    else:
        if dst.shape != (n_tgt_steps, n_points) or dst.dtype != MID_TERM_POINT_DTYPE:
            raise ValueError(f"dst doit avoir shape={(n_tgt_steps, n_points)} et dtype={MID_TERM_POINT_DTYPE}")
        if not dst.flags["C_CONTIGUOUS"]:
            raise ValueError("dst doit etre C_CONTIGUOUS")
        dst_arr = dst

    lib = get_c_lib(so_path)
    _bind_ifs_mid_functions(lib)

    rc = lib.tm_mid_finalize_3h_grid(
        ctypes.c_void_p(src.ctypes.data),
        src_steps_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        ctypes.c_int32(n_src_steps),
        ctypes.c_int32(n_points),
        tgt_steps_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        ctypes.c_int32(n_tgt_steps),
        ctypes.c_void_p(dst_arr.ctypes.data),
        ctypes.c_int32(int(n_threads)),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_mid_finalize_3h_grid erreur {rc}: {msg}")

    return dst_arr

