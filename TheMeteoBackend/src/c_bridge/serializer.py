#!/usr/bin/env python3
"""
Bridge Python (ctypes) vers le serialiseur Protobuf 3 universel en C (libthemeteo.so) :
  - Short Term AROME ((n_lat, n_lon, n_steps), temp_scale=2.0)
  - Short Term IFS 0.25° / 0.1° ((n_steps, n_lat, n_lon), temp_scale=1.0)
  - Short Term maillage variable ((n_steps, n_points), temp_scale=1.0)
  - Extended Medium + Long Term 0.25° (med_grid + aifs_grid optionnel)
"""

import ctypes
import os
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Union

import numpy as np

from src.c_bridge.core import get_c_lib

TM_LAYOUT_LAT_LON_STEP = 0
TM_LAYOUT_STEP_LAT_LON = 1
TM_LAYOUT_STEP_POINTS = 2


class TmSerializeResult(ctypes.Structure):
    _fields_ = [
        ("point_byte_size", ctypes.c_int32),
        ("header_len", ctypes.c_int32),
        ("n_points", ctypes.c_int32),
        ("total_bytes", ctypes.c_int64),
        ("elapsed_ms", ctypes.c_double),
    ]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "point_byte_size": int(self.point_byte_size),
            "header_len": int(self.header_len),
            "n_points": int(self.n_points),
            "total_bytes": int(self.total_bytes),
            "elapsed_ms": float(self.elapsed_ms),
        }


def _configure_serializer_lib(so_path: Optional[Path] = None) -> ctypes.CDLL:
    lib = get_c_lib(so_path)
    if getattr(lib, "_tm_serializer_configured", False):
        return lib

    lib.tm_serialize_short_term_buf.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int64,
        ctypes.c_float,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_serialize_short_term_buf.restype = ctypes.c_int

    lib.tm_serialize_short_term_bin.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int64,
        ctypes.c_float,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_serialize_short_term_bin.restype = ctypes.c_int

    lib.tm_serialize_extended_bin.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_serialize_extended_bin.restype = ctypes.c_int

    lib.tm_serialize_medium_term_buf.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_serialize_medium_term_buf.restype = ctypes.c_int

    lib.tm_med_stream_open.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.c_int64,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_med_stream_open.restype = ctypes.c_void_p

    lib.tm_med_stream_push_step.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_int32,
    ]
    lib.tm_med_stream_push_step.restype = ctypes.c_int

    lib.tm_med_stream_finish.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_med_stream_finish.restype = ctypes.c_int

    lib.tm_med_stream_abort.argtypes = [ctypes.c_void_p]
    lib.tm_med_stream_abort.restype = None

    lib.tm_downscale_bin_by_index_map.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_double,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_downscale_bin_by_index_map.restype = ctypes.c_int

    lib.tm_splice_extended_bin.argtypes = [
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_char_p,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(TmSerializeResult),
    ]
    lib.tm_splice_extended_bin.restype = ctypes.c_int

    lib._tm_serializer_configured = True
    return lib


def _resolve_short_layout_and_scale(
    grid: np.ndarray,
    model_name: str,
    temp_scale: Optional[float],
    layout: Optional[int],
    sanitize_valid_wind: Optional[bool],
):
    if grid.dtype.itemsize != 81:
        raise TypeError(f"grid.dtype doit faire 81 octets/point, recu {grid.dtype.itemsize}")
    if not grid.flags["C_CONTIGUOUS"]:
        grid = np.ascontiguousarray(grid)

    is_arome = model_name.strip().upper() == "AROME"
    if layout is None:
        if grid.ndim == 2:
            layout = TM_LAYOUT_STEP_POINTS
        elif grid.ndim == 3:
            layout = TM_LAYOUT_LAT_LON_STEP if is_arome else TM_LAYOUT_STEP_LAT_LON
        else:
            raise ValueError(f"Dimensions grid non supportees : {grid.shape}")

    if layout in (TM_LAYOUT_LAT_LON_STEP, TM_LAYOUT_STEP_LAT_LON):
        if grid.ndim != 3:
            raise ValueError(f"Layout 3D attendu pour {grid.shape}")
        dim0, dim1, dim2 = int(grid.shape[0]), int(grid.shape[1]), int(grid.shape[2])
    elif layout == TM_LAYOUT_STEP_POINTS:
        if grid.ndim != 2:
            raise ValueError(f"Layout 2D attendu pour {grid.shape}")
        dim0, dim1, dim2 = int(grid.shape[0]), int(grid.shape[1]), 0
    else:
        raise ValueError(f"Layout inconnu : {layout}")

    if temp_scale is None:
        temp_scale = 2.0 if is_arome else 1.0
    if sanitize_valid_wind is None:
        sanitize_valid_wind = is_arome
    return grid, layout, dim0, dim1, dim2, temp_scale, sanitize_valid_wind


def serialize_short_term_buf(
    grid: np.ndarray,
    out_buf: np.ndarray,
    model_name: str,
    reference_00z_ts: int,
    temp_scale: Optional[float] = None,
    layout: Optional[int] = None,
    sanitize_valid_wind: Optional[bool] = None,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Serialise une grille ou tranche Court Terme directement dans un tampon NumPy uint8 pre-alloue."""
    if not out_buf.flags["C_CONTIGUOUS"]:
        raise ValueError("out_buf doit etre contigu en memoire (C_CONTIGUOUS)")
    grid, layout, dim0, dim1, dim2, temp_scale, sanitize_valid_wind = _resolve_short_layout_and_scale(
        grid, model_name, temp_scale, layout, sanitize_valid_wind
    )
    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_serialize_short_term_buf(
        grid.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(layout),
        ctypes.c_int32(dim0),
        ctypes.c_int32(dim1),
        ctypes.c_int32(dim2),
        model_name.encode("utf-8"),
        ctypes.c_int64(reference_00z_ts),
        ctypes.c_float(temp_scale),
        ctypes.c_int32(1 if sanitize_valid_wind else 0),
        out_buf.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_size_t(out_buf.nbytes),
        ctypes.c_int32(n_threads),
        ctypes.byref(res),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_serialize_short_term_buf erreur {rc}: {msg}")
    return res.to_dict()


def serialize_short_term_bin(
    grid: np.ndarray,
    out_bin_path: Union[str, Path],
    model_name: str,
    reference_00z_ts: int,
    temp_scale: Optional[float] = None,
    layout: Optional[int] = None,
    sanitize_valid_wind: Optional[bool] = None,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Serialise universellement un tableau Court Terme (AROME, IFS 0.25°, IFS 0.1° ou maillage variable)
    vers un fichier .bin Protobuf 3 via C + mmap + OpenMP + F16C.
    """
    grid, layout, dim0, dim1, dim2, temp_scale, sanitize_valid_wind = _resolve_short_layout_and_scale(
        grid, model_name, temp_scale, layout, sanitize_valid_wind
    )

    out_path = Path(out_bin_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_serialize_short_term_bin(
        grid.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(layout),
        ctypes.c_int32(dim0),
        ctypes.c_int32(dim1),
        ctypes.c_int32(dim2),
        model_name.encode("utf-8"),
        ctypes.c_int64(reference_00z_ts),
        ctypes.c_float(temp_scale),
        ctypes.c_int32(1 if sanitize_valid_wind else 0),
        str(out_path).encode("utf-8"),
        ctypes.c_int32(n_threads),
        ctypes.byref(res),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_serialize_short_term_bin erreur {rc}: {msg}")
    return res.to_dict()


def serialize_extended_bin(
    med_grid: np.ndarray,
    aifs_grid: Optional[np.ndarray],
    out_bin_path: Union[str, Path],
    reference_00z_ts: int,
    hour_offsets: Sequence[int],
    run_hour: int,
    lat_max: float = 90.0,
    lon_min: float = -180.0,
    grid_step_deg: float = 0.25,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Serialise universellement le conteneur Etendu (IFS Moyen Terme + AIFS Long Terme optionnel)
    vers un fichier .bin Protobuf 3 via C + mmap + OpenMP + F16C.
    """
    if med_grid.ndim != 3 or med_grid.dtype.itemsize != 66:
        raise TypeError(
            f"med_grid doit etre (n_steps, n_lat, n_lon) avec itemsize=66, recu {med_grid.shape} ({med_grid.dtype.itemsize}B)"
        )
    if not med_grid.flags["C_CONTIGUOUS"]:
        med_grid = np.ascontiguousarray(med_grid)

    n_steps, n_lat, n_lon = int(med_grid.shape[0]), int(med_grid.shape[1]), int(med_grid.shape[2])
    offsets_arr = np.ascontiguousarray(hour_offsets, dtype=np.int32)
    if offsets_arr.size != n_steps:
        raise ValueError(f"hour_offsets ({offsets_arr.size}) != n_steps ({n_steps})")

    aifs_ptr = None
    n_long_days = 0
    if aifs_grid is not None:
        if aifs_grid.ndim != 4 or aifs_grid.shape[1:] != (n_lat, n_lon, 3) or aifs_grid.dtype.itemsize != 328:
            raise TypeError(
                f"aifs_grid doit etre (n_days, {n_lat}, {n_lon}, 3) avec itemsize=328, "
                f"recu {aifs_grid.shape} ({aifs_grid.dtype.itemsize}B)"
            )
        if not aifs_grid.flags["C_CONTIGUOUS"]:
            aifs_grid = np.ascontiguousarray(aifs_grid)
        aifs_ptr = aifs_grid.ctypes.data_as(ctypes.c_void_p)
        n_long_days = int(aifs_grid.shape[0])

    out_path = Path(out_bin_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_serialize_extended_bin(
        med_grid.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(n_steps),
        ctypes.c_int32(n_lat),
        ctypes.c_int32(n_lon),
        aifs_ptr,
        ctypes.c_int32(n_long_days),
        ctypes.c_int64(reference_00z_ts),
        offsets_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        ctypes.c_int32(run_hour),
        ctypes.c_double(lat_max),
        ctypes.c_double(lon_min),
        ctypes.c_double(grid_step_deg),
        str(out_path).encode("utf-8"),
        ctypes.c_int32(n_threads),
        ctypes.byref(res),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_serialize_extended_bin erreur {rc}: {msg}")
    return res.to_dict()


def serialize_medium_term_buf(
    med_grid: np.ndarray,
    out_buf: np.ndarray,
    reference_00z_ts: int,
    hour_offsets: Sequence[int],
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Serialise une tranche Moyen Terme (n_steps, n_points) 66B/pt directement dans out_buf."""
    if med_grid.ndim != 2 or med_grid.dtype.itemsize != 66:
        raise TypeError(
            f"med_grid doit etre 2D (n_steps, n_points) avec itemsize=66, recu {med_grid.shape} ({med_grid.dtype.itemsize}B)"
        )
    if not med_grid.flags["C_CONTIGUOUS"]:
        med_grid = np.ascontiguousarray(med_grid)
    if not out_buf.flags["C_CONTIGUOUS"]:
        raise ValueError("out_buf doit etre C_CONTIGUOUS")

    n_steps, n_points = int(med_grid.shape[0]), int(med_grid.shape[1])
    offsets_arr = np.ascontiguousarray(hour_offsets, dtype=np.int32)
    if offsets_arr.size != n_steps:
        raise ValueError(f"len(hour_offsets) ({offsets_arr.size}) != n_steps ({n_steps})")

    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_serialize_medium_term_buf(
        med_grid.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_int32(n_steps),
        ctypes.c_int32(n_points),
        ctypes.c_int64(reference_00z_ts),
        offsets_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        out_buf.ctypes.data_as(ctypes.c_void_p),
        ctypes.c_size_t(out_buf.nbytes),
        ctypes.c_int32(n_threads),
        ctypes.byref(res),
    )
    if rc != 0:
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_serialize_medium_term_buf erreur {rc}: {msg}")
    return res.to_dict()


class MediumBinStream:
    """
    Flux d'ecriture directe au fil de l'eau dans un .bin Moyen Terme (mmap + C OpenMP + F16C).
    Elimine completement le fichier intermediaire data_mid_raw.npy.
    """

    def __init__(
        self,
        out_bin_path: Union[str, Path],
        n_points: int,
        reference_00z_ts: int,
        target_steps: Sequence[int],
        hour_offsets: Sequence[int],
        n_threads: int = 0,
        so_path: Optional[Path] = None,
    ) -> None:
        self.out_path = Path(out_bin_path)
        self.tmp_path = Path(f"{self.out_path}.tmp")
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        if self.tmp_path.exists():
            self.tmp_path.unlink()

        tgt_arr = np.ascontiguousarray(target_steps, dtype=np.int32)
        off_arr = np.ascontiguousarray(hour_offsets, dtype=np.int32)
        if tgt_arr.size == 0 or tgt_arr.size != off_arr.size:
            raise ValueError(
                f"target_steps ({tgt_arr.size}) et hour_offsets ({off_arr.size}) invalides"
            )

        self._lib = _configure_serializer_lib(so_path)
        self._n_points = int(n_points)
        self._finished = False

        layout_res = TmSerializeResult()
        handle = self._lib.tm_med_stream_open(
            str(self.tmp_path).encode("utf-8"),
            ctypes.c_int32(self._n_points),
            ctypes.c_int64(reference_00z_ts),
            tgt_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            off_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
            ctypes.c_int32(int(tgt_arr.size)),
            ctypes.c_int32(n_threads),
            ctypes.byref(layout_res),
        )
        if not handle:
            raise RuntimeError(f"tm_med_stream_open echec pour {self.tmp_path}")

        self._handle: Optional[ctypes.c_void_p] = ctypes.c_void_p(handle)
        self.layout = layout_res.to_dict()

    def push_step(self, step_hours: int, pts: np.ndarray) -> None:
        if self._handle is None or self._finished:
            raise RuntimeError("MediumBinStream deja ferme")
        if pts.ndim != 1 or pts.shape[0] != self._n_points or pts.dtype.itemsize != 66:
            raise TypeError(
                f"pts doit etre 1D ({self._n_points},) 66B/pt, recu {pts.shape} ({pts.dtype.itemsize}B)"
            )
        if not pts.flags["C_CONTIGUOUS"]:
            pts = np.ascontiguousarray(pts)

        rc = self._lib.tm_med_stream_push_step(
            self._handle,
            ctypes.c_int32(int(step_hours)),
            pts.ctypes.data_as(ctypes.c_void_p),
            ctypes.c_int32(self._n_points),
        )
        if rc != 0:
            msg = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_med_stream_push_step(H+{step_hours}) erreur {rc}: {msg}")

    def finish(self) -> Dict[str, Any]:
        if self._handle is None or self._finished:
            raise RuntimeError("MediumBinStream deja ferme")
        res = TmSerializeResult()
        rc = self._lib.tm_med_stream_finish(self._handle, ctypes.byref(res))
        self._handle = None
        if rc != 0:
            if self.tmp_path.exists():
                self.tmp_path.unlink()
            msg = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_med_stream_finish erreur {rc}: {msg}")
        os.replace(self.tmp_path, self.out_path)
        self._finished = True
        return res.to_dict()

    def abort(self) -> None:
        if self._handle is not None:
            self._lib.tm_med_stream_abort(self._handle)
            self._handle = None
        if self.tmp_path.exists():
            try:
                self.tmp_path.unlink()
            except Exception:
                pass
        self._finished = True

    def __enter__(self) -> "MediumBinStream":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if not self._finished:
            self.abort()


def downscale_bin_by_index_map(
    src_bin_path: Union[str, Path],
    dst_bin_path: Union[str, Path],
    src_n_points: int,
    point_byte_size: int,
    dst_to_src_idx: np.ndarray,
    n_lat: int = 721,
    n_lon: int = 1440,
    lat_max: float = 90.0,
    lon_min: float = -180.0,
    grid_step_deg: float = 0.25,
    overwrite_lat_lon: bool = True,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Downscale un .bin Protobuf 0.1° -> grille reguliere 0.25° en C OpenMP."""
    idx_arr = np.ascontiguousarray(dst_to_src_idx, dtype=np.int32)
    if idx_arr.size != int(n_lat) * int(n_lon):
        raise ValueError(f"dst_to_src_idx size {idx_arr.size} != {n_lat * n_lon}")

    dst_path = Path(dst_bin_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = Path(f"{dst_path}.tmp")

    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_downscale_bin_by_index_map(
        str(src_bin_path).encode("utf-8"),
        str(tmp_dst).encode("utf-8"),
        ctypes.c_int32(int(src_n_points)),
        ctypes.c_int32(int(point_byte_size)),
        idx_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)),
        ctypes.c_int32(int(n_lat)),
        ctypes.c_int32(int(n_lon)),
        ctypes.c_double(float(lat_max)),
        ctypes.c_double(float(lon_min)),
        ctypes.c_double(float(grid_step_deg)),
        ctypes.c_int32(1 if overwrite_lat_lon else 0),
        ctypes.c_int32(int(n_threads)),
        ctypes.byref(res),
    )
    if rc != 0:
        if tmp_dst.exists():
            tmp_dst.unlink()
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_downscale_bin_by_index_map erreur {rc}: {msg}")
    os.replace(tmp_dst, dst_path)
    return res.to_dict()


def splice_extended_bin(
    med_0p25_bin_path: Union[str, Path],
    med_point_byte_size: int,
    aifs_bin_path: Union[str, Path],
    aifs_point_byte_size: int,
    out_bin_path: Union[str, Path],
    n_points: int = 721 * 1440,
    aifs_header_skip: int = 16,
    consume_inputs: bool = True,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Assemble IFS Moyen 0.25° + AIFS Long Terme vers global_extended_forecast.bin (punch-hole Linux)."""
    out_path = Path(out_bin_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = Path(f"{out_path}.tmp")

    lib = _configure_serializer_lib(so_path)
    res = TmSerializeResult()
    rc = lib.tm_splice_extended_bin(
        str(med_0p25_bin_path).encode("utf-8"),
        ctypes.c_int32(int(med_point_byte_size)),
        str(aifs_bin_path).encode("utf-8"),
        ctypes.c_int32(int(aifs_point_byte_size)),
        ctypes.c_int32(int(aifs_header_skip)),
        str(tmp_out).encode("utf-8"),
        ctypes.c_int32(int(n_points)),
        ctypes.c_int32(1 if consume_inputs else 0),
        ctypes.c_int32(int(n_threads)),
        ctypes.byref(res),
    )
    if rc != 0:
        if tmp_out.exists():
            tmp_out.unlink()
        msg = lib.tm_strerror(rc).decode("utf-8", errors="replace")
        raise RuntimeError(f"tm_splice_extended_bin erreur {rc}: {msg}")
    os.replace(tmp_out, out_path)
    return res.to_dict()
