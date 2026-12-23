#!/usr/bin/env python3
"""
Bridge ctypes vers les fonctions C OpenMP + F16C d'archivage historique court terme :
  - pack_short_history_c   : 81B -> 32B (COMPACT_HISTORY_DTYPE)
  - unpack_short_history_c : 32B -> 81B (SHORT_TERM_POINT_DTYPE, preserve lat/lon)
"""

import ctypes
from pathlib import Path
from typing import Optional

import numpy as np

from src.c_bridge.core import get_c_lib


def _bind_history_funcs(lib: ctypes.CDLL) -> None:
    if getattr(lib, "_tm_short_history_bound", False):
        return

    lib.tm_short_pack_history.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.tm_short_pack_history.restype = ctypes.c_int

    lib.tm_short_unpack_history.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.tm_short_unpack_history.restype = ctypes.c_int

    lib._tm_short_history_bound = True


def pack_short_history_c(
    src: np.ndarray,
    dst: np.ndarray,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> None:
    if src.dtype.itemsize != 81 or dst.dtype.itemsize != 32:
        raise TypeError(f"Tailles attendues src=81B, dst=32B (recu {src.dtype.itemsize}B, {dst.dtype.itemsize}B)")
    if src.size != dst.size:
        raise ValueError(f"Tailles differentes: src={src.size}, dst={dst.size}")
    if not src.flags["C_CONTIGUOUS"]:
        src = np.ascontiguousarray(src)
    if not dst.flags["C_CONTIGUOUS"]:
        raise ValueError("dst doit etre C_CONTIGUOUS")

    lib = get_c_lib(so_path)
    _bind_history_funcs(lib)
    rc = lib.tm_short_pack_history(
        src.ctypes.data_as(ctypes.c_void_p),
        dst.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(src.size),
        ctypes.c_int32(n_threads),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_short_pack_history erreur {rc}: {msg}")


def unpack_short_history_c(
    src: np.ndarray,
    dst: np.ndarray,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> None:
    if src.dtype.itemsize != 32 or dst.dtype.itemsize != 81:
        raise TypeError(f"Tailles attendues src=32B, dst=81B (recu {src.dtype.itemsize}B, {dst.dtype.itemsize}B)")
    if src.size != dst.size:
        raise ValueError(f"Tailles differentes: src={src.size}, dst={dst.size}")
    if not src.flags["C_CONTIGUOUS"]:
        src = np.ascontiguousarray(src)
    if not dst.flags["C_CONTIGUOUS"]:
        raise ValueError("dst doit etre C_CONTIGUOUS")

    lib = get_c_lib(so_path)
    _bind_history_funcs(lib)
    rc = lib.tm_short_unpack_history(
        src.ctypes.data_as(ctypes.c_void_p),
        dst.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(src.size),
        ctypes.c_int32(n_threads),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_short_unpack_history erreur {rc}: {msg}")
