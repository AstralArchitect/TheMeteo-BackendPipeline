#!/usr/bin/env python3
"""Bridge ctypes vers le moteur 100% C ARPEGE Europe 0.1° (tm_arpege_short_process_run)."""

import ctypes
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Union

import numpy as np

from src.c_bridge.core import NativeContext, TmArpegeRunStats, get_c_lib

ARPEGE_N_LAT = 521
ARPEGE_N_LON = 741
ARPEGE_N_POINTS = ARPEGE_N_LAT * ARPEGE_N_LON  # 386,061


def process_arpege_run_c(
    grib_paths: Sequence[Union[str, Path]],
    run_hour: int,
    reference_00z_ts: int,
    out_bin_path: Union[str, Path],
    unlink_grib_after_read: bool = False,
    past_hist_steps: Optional[np.ndarray] = None,
    past_slot_to_hist_idx: Optional[Sequence[int]] = None,
    out_hist_compact: Optional[np.ndarray] = None,
    n_hist_keep: int = 0,
    n_threads: int = 0,
    so_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Execute integralement le run ARPEGE Europe 0.1° en C (decodage GRIB2 CCSDS/libaec,
    desaccumulation, physique, PoP 3x3 style AROME, orages 3x3x(+-1h), WMO,
    assemblage 72h avec historique compact, et serialisation Protobuf 3 directe).
    """
    paths_b = [str(Path(p)).encode("utf-8") for p in grib_paths]
    if not paths_b:
        raise ValueError("grib_paths est vide")

    c_paths = (ctypes.c_char_p * len(paths_b))(*paths_b)
    out_path = Path(out_bin_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    hist_in_ptr = None
    if past_hist_steps is not None:
        if past_hist_steps.dtype.itemsize != 32:
            raise TypeError(
                f"past_hist_steps doit avoir itemsize=32 (TmCompactHistoryPoint), recu {past_hist_steps.dtype.itemsize}"
            )
        if not past_hist_steps.flags["C_CONTIGUOUS"]:
            past_hist_steps = np.ascontiguousarray(past_hist_steps)
        hist_in_ptr = past_hist_steps.ctypes.data_as(ctypes.c_void_p)

    slot_map_arr = None
    slot_map_ptr = None
    if past_slot_to_hist_idx is not None:
        slot_map_arr = np.ascontiguousarray(past_slot_to_hist_idx, dtype=np.int32)
        expected_past = 12 + int(run_hour)
        if slot_map_arr.size != expected_past:
            raise ValueError(
                f"past_slot_to_hist_idx size ({slot_map_arr.size}) != 12 + run_hour ({expected_past})"
            )
        slot_map_ptr = slot_map_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int32))

    hist_out_ptr = None
    if out_hist_compact is not None and n_hist_keep > 0:
        if out_hist_compact.dtype.itemsize != 32:
            raise TypeError(
                f"out_hist_compact doit avoir itemsize=32 (TmCompactHistoryPoint), recu {out_hist_compact.dtype.itemsize}"
            )
        if not out_hist_compact.flags["C_CONTIGUOUS"]:
            raise ValueError("out_hist_compact doit etre C_CONTIGUOUS")
        expected_elems = int(n_hist_keep) * ARPEGE_N_POINTS
        if out_hist_compact.size < expected_elems:
            raise ValueError(
                f"out_hist_compact trop petit ({out_hist_compact.size} < {expected_elems})"
            )
        hist_out_ptr = out_hist_compact.ctypes.data_as(ctypes.c_void_p)

    lib = get_c_lib(so_path)
    stats = TmArpegeRunStats()

    # Contexte leger (max_points=1, max_ens_members=0 -> ~68 octets) pour fixer n_threads
    with NativeContext(max_points=1, max_ens_members=0, n_threads=n_threads, so_path=so_path) as ctx:
        rc = lib.tm_arpege_short_process_run(
            ctx._ctx,
            c_paths,
            ctypes.c_int32(len(paths_b)),
            ctypes.c_int32(int(run_hour)),
            ctypes.c_int64(int(reference_00z_ts)),
            ctypes.c_int32(1 if unlink_grib_after_read else 0),
            hist_in_ptr,
            slot_map_ptr,
            str(out_path).encode("utf-8"),
            hist_out_ptr,
            ctypes.c_int32(int(n_hist_keep)),
            ctypes.byref(stats),
        )
        if rc != 0:
            raise RuntimeError(
                f"tm_arpege_short_process_run erreur {rc}: {ctx.format_error(rc)}"
            )

    return stats.to_dict()
