#!/usr/bin/env python3
"""Bridge Python (ctypes) vers tm_short_interpolate_3h_to_1h (c_core/src/short_term/short_term_interp.c)."""

import ctypes
from pathlib import Path
from typing import Optional, Sequence

import numpy as np

from src.c_bridge.core import get_c_lib


def _configure_interp_lib(so_path: Optional[Path] = None) -> ctypes.CDLL:
    lib = get_c_lib(so_path)
    if getattr(lib, "_tm_short_interp_configured", False):
        return lib

    lib.tm_short_interpolate_3h_to_1h.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_int32,
    ]
    lib.tm_short_interpolate_3h_to_1h.restype = ctypes.c_int
    lib._tm_short_interp_configured = True
    return lib


def interpolate_short_term_3h_to_1h(
    raw_chunk: np.ndarray,
    steps: Sequence[int],
    start_hour_idx: int,
    run_hour: int,
    dst_72: np.ndarray,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> None:
    """
    Interpole en C (OpenMP) une tranche court terme (n_steps_3h, chunk_pts)
    vers dst_72[start_hour_idx:target_window_hours, chunk_pts].
    """
    if raw_chunk.ndim != 2 or dst_72.ndim != 2:
        raise ValueError(f"Tableaux 2D attendus, recu {raw_chunk.shape} et {dst_72.shape}")
    if raw_chunk.dtype.itemsize != 81 or dst_72.dtype.itemsize != 81:
        raise TypeError("raw_chunk et dst_72 doivent faire 81 octets/point (SHORT_TERM_POINT_DTYPE)")
    if raw_chunk.shape[1] != dst_72.shape[1]:
        raise ValueError(f"Nombre de points incoherent : {raw_chunk.shape[1]} != {dst_72.shape[1]}")
    if not raw_chunk.flags["C_CONTIGUOUS"]:
        raw_chunk = np.ascontiguousarray(raw_chunk)
    if not dst_72.flags["C_CONTIGUOUS"]:
        raise ValueError("dst_72 doit etre contigu en memoire (C_CONTIGUOUS)")

    lib = _configure_interp_lib(so_path)
    n_steps_3h, n_points = int(raw_chunk.shape[0]), int(raw_chunk.shape[1])
    target_window_hours = int(dst_72.shape[0])
    max_step_hours = int(steps[-1])

    rc = lib.tm_short_interpolate_3h_to_1h(
        raw_chunk.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(n_steps_3h),
        ctypes.c_int32(n_points),
        ctypes.c_int32(max_step_hours),
        ctypes.c_int32(start_hour_idx),
        ctypes.c_int32(run_hour),
        ctypes.c_int32(target_window_hours),
        dst_72.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(n_threads),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_short_interpolate_3h_to_1h erreur {rc}: {msg}")
