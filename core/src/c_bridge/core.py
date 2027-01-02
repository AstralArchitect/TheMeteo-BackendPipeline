#!/usr/bin/env python3
"""
Socle commun ctypes vers libthemeteo.so :
  - Chargement singleton de la librairie C
  - Cycle de vie de TmContext (NativeContext)
  - Conversion zero-copie vers pointeur uint8*
"""

import ctypes
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

import numpy as np

BufferLike = Union[bytes, bytearray, memoryview, np.ndarray]

_LIB_CACHE: Dict[Path, ctypes.CDLL] = {}


class TmStepStats(ctypes.Structure):
    _fields_ = [
        ("scan_ms", ctypes.c_double),
        ("decode_ms", ctypes.c_double),
        ("compute_ms", ctypes.c_double),
        ("total_ms", ctypes.c_double),
        ("n_lat", ctypes.c_int32),
        ("n_lon", ctypes.c_int32),
        ("n_points", ctypes.c_int32),
        ("n_active_points", ctypes.c_int32),
        ("n_ens_members_found", ctypes.c_int32),
        ("has_cloud_layers", ctypes.c_int32),
        ("t_min", ctypes.c_float),
        ("t_max", ctypes.c_float),
        ("pop_max", ctypes.c_float),
        ("q90_max", ctypes.c_float),
        ("n_wmo_unique", ctypes.c_int32),
        ("missing_param", ctypes.c_char * 64),
    ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scan_ms": float(self.scan_ms),
            "decode_ms": float(self.decode_ms),
            "compute_ms": float(self.compute_ms),
            "total_ms": float(self.total_ms),
            "n_lat": int(self.n_lat),
            "n_lon": int(self.n_lon),
            "n_points": int(self.n_points),
            "n_active_points": int(self.n_active_points),
            "n_ens_members_found": int(self.n_ens_members_found),
            "has_cloud_layers": bool(self.has_cloud_layers),
            "t_min": float(self.t_min),
            "t_max": float(self.t_max),
            "pop_max": float(self.pop_max),
            "q90_max": float(self.q90_max),
            "n_wmo_unique": int(self.n_wmo_unique),
            "missing_param": self.missing_param.decode("utf-8", errors="replace"),
        }


class TmArpegeRunStats(ctypes.Structure):
    _fields_ = [
        ("decode_ms", ctypes.c_double),
        ("physics_ms", ctypes.c_double),
        ("pop_storm_ms", ctypes.c_double),
        ("assemble_serialize_ms", ctypes.c_double),
        ("total_ms", ctypes.c_double),
        ("n_files_decoded", ctypes.c_int32),
        ("n_messages_decoded", ctypes.c_int32),
        ("n_steps_future", ctypes.c_int32),
        ("past_hours_filled", ctypes.c_int32),
        ("point_byte_size", ctypes.c_int32),
        ("total_bin_bytes", ctypes.c_int64),
        ("t_min", ctypes.c_float),
        ("t_max", ctypes.c_float),
        ("pop_max", ctypes.c_float),
        ("tp_max", ctypes.c_float),
        ("storm_max", ctypes.c_float),
    ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decode_ms": float(self.decode_ms),
            "physics_ms": float(self.physics_ms),
            "pop_storm_ms": float(self.pop_storm_ms),
            "assemble_serialize_ms": float(self.assemble_serialize_ms),
            "total_ms": float(self.total_ms),
            "n_files_decoded": int(self.n_files_decoded),
            "n_messages_decoded": int(self.n_messages_decoded),
            "n_steps_future": int(self.n_steps_future),
            "past_hours_filled": int(self.past_hours_filled),
            "point_byte_size": int(self.point_byte_size),
            "total_bin_bytes": int(self.total_bin_bytes),
            "t_min": float(self.t_min),
            "t_max": float(self.t_max),
            "pop_max": float(self.pop_max),
            "tp_max": float(self.tp_max),
            "storm_max": float(self.storm_max),
        }


class TmAromeAltStats(ctypes.Structure):
    _fields_ = [
        ("init_ms", ctypes.c_double),
        ("decode_ms", ctypes.c_double),
        ("scatter_ms", ctypes.c_double),
        ("total_ms", ctypes.c_double),
        ("n_messages_ingested", ctypes.c_int32),
        ("n_messages_skipped", ctypes.c_int32),
        ("has_orog", ctypes.c_int32),
        ("low_offset_bytes", ctypes.c_int64),
        ("low_meteo_bytes", ctypes.c_int32),
        ("low_aero_bytes", ctypes.c_int32),
        ("low_point_bytes", ctypes.c_int32),
        ("high_offset_bytes", ctypes.c_int64),
        ("high_meteo_bytes", ctypes.c_int32),
        ("high_aero_bytes", ctypes.c_int32),
        ("high_point_bytes", ctypes.c_int32),
        ("total_bin_bytes", ctypes.c_int64),
        ("t_min", ctypes.c_float),
        ("t_max", ctypes.c_float),
    ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "init_ms": float(self.init_ms),
            "decode_ms": float(self.decode_ms),
            "scatter_ms": float(self.scatter_ms),
            "total_ms": float(self.total_ms),
            "n_messages_ingested": int(self.n_messages_ingested),
            "n_messages_skipped": int(self.n_messages_skipped),
            "has_orog": bool(self.has_orog),
            "low_offset_bytes": int(self.low_offset_bytes),
            "low_meteo_bytes": int(self.low_meteo_bytes),
            "low_aero_bytes": int(self.low_aero_bytes),
            "low_point_bytes": int(self.low_point_bytes),
            "high_offset_bytes": int(self.high_offset_bytes),
            "high_meteo_bytes": int(self.high_meteo_bytes),
            "high_aero_bytes": int(self.high_aero_bytes),
            "high_point_bytes": int(self.high_point_bytes),
            "total_bin_bytes": int(self.total_bin_bytes),
            "t_min": float(self.t_min),
            "t_max": float(self.t_max),
        }


def get_c_lib(so_path: Optional[Path] = None) -> ctypes.CDLL:
    if so_path is None:
        so_path = Path(__file__).resolve().parents[2] / "c_core" / "libthemeteo.so"
    resolved = so_path.resolve()
    cached = _LIB_CACHE.get(resolved)
    if cached is not None:
        return cached
    if not resolved.exists():
        raise FileNotFoundError(
            f"Bibliotheque C introuvable : {resolved}. Compilez-la avec 'make -C core/c_core'."
        )

    lib = ctypes.CDLL(str(resolved))

    lib.tm_ctx_create.argtypes = [ctypes.c_int32, ctypes.c_int32, ctypes.c_int32]
    lib.tm_ctx_create.restype = ctypes.c_void_p

    lib.tm_ctx_destroy.argtypes = [ctypes.c_void_p]
    lib.tm_ctx_destroy.restype = None

    lib.tm_ctx_reset_run.argtypes = [ctypes.c_void_p]
    lib.tm_ctx_reset_run.restype = None

    lib.tm_ctx_set_active_mask.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
    ]
    lib.tm_ctx_set_active_mask.restype = ctypes.c_int

    lib.tm_arpege_short_process_run.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_char_p),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.POINTER(TmArpegeRunStats),
    ]
    lib.tm_arpege_short_process_run.restype = ctypes.c_int

    lib.tm_arome_alt_open.argtypes = [
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.tm_arome_alt_open.restype = ctypes.c_void_p

    lib.tm_arome_alt_ingest_grib_msg.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_size_t,
    ]
    lib.tm_arome_alt_ingest_grib_msg.restype = ctypes.c_int

    lib.tm_arome_alt_ingest_grib_file.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int32,
    ]
    lib.tm_arome_alt_ingest_grib_file.restype = ctypes.c_int

    lib.tm_arome_alt_begin_low_block.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    lib.tm_arome_alt_begin_low_block.restype = ctypes.c_int

    lib.tm_arome_alt_flush_low_block.argtypes = [
        ctypes.c_void_p,
    ]
    lib.tm_arome_alt_flush_low_block.restype = ctypes.c_int

    lib.tm_arome_alt_close.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(TmAromeAltStats),
    ]
    lib.tm_arome_alt_close.restype = ctypes.c_int

    lib.tm_strerror.argtypes = [ctypes.c_int]
    lib.tm_strerror.restype = ctypes.c_char_p

    _LIB_CACHE[resolved] = lib
    return lib


def as_uint8_ptr(buf: Optional[BufferLike]) -> Tuple[Any, int]:
    if buf is None:
        return None, 0
    arr = np.frombuffer(buf, dtype=np.uint8)
    if arr.size == 0:
        return None, 0
    if not arr.flags["C_CONTIGUOUS"]:
        arr = np.ascontiguousarray(arr)
    return arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)), int(arr.size)


class NativeContext:
    """Gestionnaire RAII du contexte C persistant (TmContext)."""

    def __init__(
        self,
        max_points: int = 1801 * 3600,
        max_ens_members: int = 50,
        n_threads: int = 0,
        so_path: Optional[Path] = None,
    ) -> None:
        self._lib = get_c_lib(so_path)
        self._max_points = int(max_points)
        self._max_ens_members = int(max_ens_members)
        self._n_active = 0
        self._ctx = self._lib.tm_ctx_create(
            ctypes.c_int32(max_points),
            ctypes.c_int32(max_ens_members),
            ctypes.c_int32(n_threads),
        )
        if not self._ctx:
            raise MemoryError("tm_ctx_create a echoue (allocation memoire insuffisante)")

    def __enter__(self) -> "NativeContext":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def __del__(self) -> None:
        self.close()

    def close(self) -> None:
        ctx = getattr(self, "_ctx", None)
        if ctx:
            self._lib.tm_ctx_destroy(ctx)
            self._ctx = None

    def reset_run(self) -> None:
        if not self._ctx:
            raise RuntimeError("Contexte C ferme")
        self._lib.tm_ctx_reset_run(self._ctx)

    def set_active_mask(self, active_indices: Optional[np.ndarray]) -> None:
        if not self._ctx:
            raise RuntimeError("Contexte C ferme")
        if active_indices is None or active_indices.size == 0:
            rc = self._lib.tm_ctx_set_active_mask(self._ctx, None, 0)
            self._n_active = 0
        else:
            idx = np.ascontiguousarray(active_indices, dtype=np.int32)
            ptr = idx.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))
            rc = self._lib.tm_ctx_set_active_mask(self._ctx, ptr, ctypes.c_int32(idx.size))
            self._n_active = int(idx.size)
        if rc != 0:
            msg = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_ctx_set_active_mask erreur {rc}: {msg}")

    @property
    def expected_points(self) -> int:
        return self._n_active if self._n_active > 0 else self._max_points

    def format_error(self, rc: int, detail: str = "") -> str:
        err_msg = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
        return f"{err_msg} ({detail})" if detail else err_msg
