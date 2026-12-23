#!/usr/bin/env python3
"""Parser Court Terme IFS 0.1° adosse a libthemeteo.so (tm_ifs_short_parse_step)."""

import ctypes
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from src.c_bridge.core import BufferLike, TmStepStats, as_uint8_ptr
from src.c_bridge.short_term.base import BaseShortTermParser


class IfsShortCParser(BaseShortTermParser):
    """Implementation IFS Short 0.1° du contrat BaseShortTermParser."""

    def __init__(
        self,
        max_points: int = 1801 * 3600,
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
        self._fn = self._lib.tm_ifs_short_parse_step
        self._fn.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.c_float,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_uint8),
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.c_int32,
            ctypes.POINTER(TmStepStats),
        ]
        self._fn.restype = ctypes.c_int

    def parse_step(
        self,
        step_hours: int,
        dt_hours: float,
        inputs: Mapping[str, Optional[BufferLike]],
        out: Optional[np.ndarray] = None,
    ) -> Tuple[np.ndarray, Dict[str, Any]]:
        if not self._ctx:
            raise RuntimeError("IfsShortCParser est ferme")

        out_arr = self._prepare_output(out)
        oper_ptr, oper_len = as_uint8_ptr(inputs.get("oper"))
        enfo_ptr, enfo_len = as_uint8_ptr(inputs.get("enfo"))
        if oper_ptr is None or oper_len == 0:
            raise ValueError("inputs['oper'] est requis et non vide pour IFS Short")

        stats = TmStepStats()
        rc = self._fn(
            self._ctx,
            ctypes.c_int32(step_hours),
            ctypes.c_float(dt_hours),
            oper_ptr,
            ctypes.c_size_t(oper_len),
            enfo_ptr,
            ctypes.c_size_t(enfo_len),
            out_arr.ctypes.data_as(ctypes.c_void_p),
            ctypes.c_int32(out_arr.size),
            ctypes.byref(stats),
        )
        stats_dict = stats.to_dict()
        if rc != 0:
            detail = stats_dict.get("missing_param", "")
            raise RuntimeError(
                f"Echec parsing IFS Short C (step={step_hours}h, code={rc}): {self.format_error(rc, detail)}"
            )

        n_out = stats_dict["n_active_points"]
        return out_arr[:n_out], stats_dict
