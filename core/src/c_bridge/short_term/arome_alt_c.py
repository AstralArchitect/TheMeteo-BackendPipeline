#!/usr/bin/env python3
"""Bridge ctypes vers l'ecrivain mmap C AROME_ALT (tm_arome_alt_*)."""

import ctypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from src.c_bridge.core import TmAromeAltStats, get_c_lib

# Single source of truth mirroring core/c_core/src/short_term/arome_alt/arome_alt_internal.h
AROME_ALT_N_HOURS = 52
AROME_ALT_FIRST_STEP_HOUR = 0
AROME_ALT_HEADER_BYTES = 16
AROME_ALT_METEO_LEVEL_BYTES = 5
AROME_ALT_AERO_LEVEL_BYTES = 3

AROME_ALT_LAT_MAX = 55.4
AROME_ALT_LAT_MIN = 37.5
AROME_ALT_LON_MIN = -12.0
AROME_ALT_LON_MAX = 16.0

LOW_N_LAT = 717
LOW_N_LON = 1121
LOW_RES = 0.025
LOW_N_POINTS = LOW_N_LAT * LOW_N_LON  # 803,757

HIGH_STRIDE = 4
HIGH_N_LAT = (LOW_N_LAT - 1) // HIGH_STRIDE + 1  # 180
HIGH_N_LON = (LOW_N_LON - 1) // HIGH_STRIDE + 1  # 281
HIGH_RES = 0.1
HIGH_N_POINTS = HIGH_N_LAT * HIGH_N_LON  # 50,580

LOW_AGL_LEVELS_M: List[int] = [35, 75, 150, 250, 375, 500, 750, 1000, 1250, 1500, 2000, 3000]
HIGH_PL_LEVELS_HPA: List[int] = [850, 700, 600, 500, 400, 350, 300, 250, 200]

LOW_LEVEL_SPECS: List[Dict[str, Any]] = [
    {"type": "AGL", "value": m, "label": f"{m} m AGL", "wind_scale_kt": 1.0}
    for m in LOW_AGL_LEVELS_M
]
HIGH_LEVEL_SPECS: List[Dict[str, Any]] = [
    {
        "type": "PL",
        "value": hpa,
        "label": f"{hpa} hPa",
        "wind_scale_kt": 1.0 if hpa == 850 else 2.0,
    }
    for hpa in HIGH_PL_LEVELS_HPA
]

LOW_METEO_CUBE_BYTES = AROME_ALT_N_HOURS * len(LOW_AGL_LEVELS_M) * AROME_ALT_METEO_LEVEL_BYTES  # 3120
LOW_AERO_CUBE_BYTES = AROME_ALT_N_HOURS * len(LOW_AGL_LEVELS_M) * AROME_ALT_AERO_LEVEL_BYTES    # 1872
LOW_METEO_BYTE_SIZE = 2 + AROME_ALT_HEADER_BYTES + 3 + LOW_METEO_CUBE_BYTES                     # 3141
LOW_AERO_BYTE_SIZE = 3 + LOW_AERO_CUBE_BYTES                                                    # 1875
LOW_POINT_BYTE_SIZE = LOW_METEO_BYTE_SIZE + LOW_AERO_BYTE_SIZE                                  # 5016
LOW_SECTION_OFFSET = 0
LOW_SECTION_BYTES = LOW_N_POINTS * LOW_POINT_BYTE_SIZE                                          # 4,031,645,112

HIGH_METEO_CUBE_BYTES = AROME_ALT_N_HOURS * len(HIGH_PL_LEVELS_HPA) * AROME_ALT_METEO_LEVEL_BYTES  # 2340
HIGH_AERO_CUBE_BYTES = AROME_ALT_N_HOURS * len(HIGH_PL_LEVELS_HPA) * AROME_ALT_AERO_LEVEL_BYTES    # 1404
HIGH_METEO_BYTE_SIZE = 2 + AROME_ALT_HEADER_BYTES + 3 + HIGH_METEO_CUBE_BYTES                      # 2361
HIGH_AERO_BYTE_SIZE = 3 + HIGH_AERO_CUBE_BYTES                                                     # 1407
HIGH_POINT_BYTE_SIZE = HIGH_METEO_BYTE_SIZE + HIGH_AERO_BYTE_SIZE                                  # 3768
HIGH_SECTION_OFFSET = LOW_SECTION_BYTES
HIGH_SECTION_BYTES = HIGH_N_POINTS * HIGH_POINT_BYTE_SIZE                                          # 190,585,440

AROME_ALT_TOTAL_BYTES = LOW_SECTION_BYTES + HIGH_SECTION_BYTES                                     # 4,222,230,552

# Package IDs matching TmAromeAltPkgId in themeteo_api.h
PKG_ID_SP2 = 0
PKG_ID_HP1 = 1
PKG_ID_HP2 = 2
PKG_ID_IP1 = 3
PKG_ID_IP2 = 4
PKG_ID_IP4 = 5

PKG_NAME_TO_ID: Dict[str, int] = {
    "SP2": PKG_ID_SP2,
    "HP1": PKG_ID_HP1,
    "HP2": PKG_ID_HP2,
    "IP1": PKG_ID_IP1,
    "IP2": PKG_ID_IP2,
    "IP4": PKG_ID_IP4,
}

# Quantization contract shared with metadata JSON
AROME_ALT_SCALES: Dict[str, Any] = {
    "t_offset_c": -80.0,
    "t_step_c": 0.5,
    "t_nan_u8": 255,
    "clwc_quad": 0.0001,
    "tke_quad": 0.0005,
    "hydro_4bit_thresholds_gkg": [
        0.0, 0.005, 0.015, 0.03, 0.06, 0.1, 0.2, 0.35,
        0.55, 0.85, 1.2, 1.8, 2.5, 3.5, 5.0, 7.0,
    ],
}


class AromeAltCWriter:
    """Gestionnaire RAII thread-safe vers TmAromeAltWriter (libthemeteo.so)."""

    def __init__(
        self,
        out_bin_path: Union[str, Path],
        run_ts_utc: int,
        run_hour: int,
        n_threads: int = 0,
        so_path: Optional[Path] = None,
    ) -> None:
        self._lib = get_c_lib(so_path)
        self._path = Path(out_bin_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._handle = self._lib.tm_arome_alt_open(
            str(self._path).encode("utf-8"),
            ctypes.c_uint32(int(run_ts_utc)),
            ctypes.c_int32(int(run_hour)),
            ctypes.c_int32(int(n_threads)),
        )
        if not self._handle:
            raise RuntimeError(f"tm_arome_alt_open a echoue pour {self._path}")
        self.last_stats: Optional[Dict[str, Any]] = None

    def __enter__(self) -> "AromeAltCWriter":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    def ingest_grib_msg(self, pkg_id: int, msg_bytes: bytes) -> None:
        if not self._handle:
            raise RuntimeError("AromeAltCWriter deja ferme")
        rc = self._lib.tm_arome_alt_ingest_grib_msg(
            self._handle,
            ctypes.c_int32(int(pkg_id)),
            msg_bytes,
            ctypes.c_size_t(len(msg_bytes)),
        )
        if rc != 0:
            err = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_arome_alt_ingest_grib_msg(pkg={pkg_id}) erreur {rc}: {err}")

    def ingest_grib_file(self, pkg_id: int, grib_path: Union[str, Path], unlink_after: bool = False) -> None:
        if not self._handle:
            raise RuntimeError("AromeAltCWriter deja ferme")
        rc = self._lib.tm_arome_alt_ingest_grib_file(
            self._handle,
            ctypes.c_int32(int(pkg_id)),
            str(Path(grib_path)).encode("utf-8"),
            ctypes.c_int32(1 if unlink_after else 0),
        )
        if rc != 0:
            err = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_arome_alt_ingest_grib_file(pkg={pkg_id}) erreur {rc}: {err}")

    def begin_low_block(self, slot_start: int, slot_count: int) -> None:
        if not self._handle:
            raise RuntimeError("AromeAltCWriter deja ferme")
        rc = self._lib.tm_arome_alt_begin_low_block(
            self._handle,
            ctypes.c_int32(int(slot_start)),
            ctypes.c_int32(int(slot_count)),
        )
        if rc != 0:
            err = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_arome_alt_begin_low_block({slot_start}, {slot_count}) erreur {rc}: {err}")

    def flush_low_block(self) -> None:
        if not self._handle:
            raise RuntimeError("AromeAltCWriter deja ferme")
        rc = self._lib.tm_arome_alt_flush_low_block(self._handle)
        if rc != 0:
            err = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_arome_alt_flush_low_block erreur {rc}: {err}")

    def close(self) -> Dict[str, Any]:
        if not self._handle:
            return self.last_stats or {}
        stats = TmAromeAltStats()
        rc = self._lib.tm_arome_alt_close(self._handle, ctypes.byref(stats))
        self._handle = None
        self.last_stats = stats.to_dict()
        if rc != 0:
            err = self._lib.tm_strerror(rc).decode("utf-8", errors="replace")
            raise RuntimeError(f"tm_arome_alt_close erreur {rc}: {err}")
        return self.last_stats
