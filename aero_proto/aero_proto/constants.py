"""Single source of truth for AROME aviation grid, vertical levels, and binary layout."""

from pathlib import Path
from typing import List, Tuple

PROTO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROTO_ROOT / "data"
STATIC_DIR = PROTO_ROOT / "static"
C_LIB_PATH = PROTO_ROOT / "c_decoder" / "libaero_grib.so"

# Full AROME 0.025 deg grid geometry (verified live on OVH S3)
AROME_FULL_NI = 1121
AROME_FULL_NJ = 717
AROME_FULL_LAT_FIRST = 55.4
AROME_FULL_LON_FIRST = -12.0  # GRIB reports 348.0 deg
AROME_FULL_DELTA = 0.025

# Target crop: Metropolitan France + Corsica + border approaches
# 51.5N -> 41.0N (y=156..576 inclusive = 421 rows)
# -5.5E -> +10.0E (x=260..880 inclusive = 621 cols)
CROP_Y0 = 156
CROP_Y1 = 576
CROP_X0 = 260
CROP_X1 = 880

SFC_DELTA = 0.025
SFC_N_LAT = CROP_Y1 - CROP_Y0 + 1  # 421
SFC_N_LON = CROP_X1 - CROP_X0 + 1  # 621
SFC_LAT_MAX = round(AROME_FULL_LAT_FIRST - CROP_Y0 * AROME_FULL_DELTA, 4)  # 51.5
SFC_LAT_MIN = round(AROME_FULL_LAT_FIRST - CROP_Y1 * AROME_FULL_DELTA, 4)  # 41.0
SFC_LON_MIN = round(AROME_FULL_LON_FIRST + CROP_X0 * AROME_FULL_DELTA, 4)  # -5.5
SFC_LON_MAX = round(AROME_FULL_LON_FIRST + CROP_X1 * AROME_FULL_DELTA, 4)  # 10.0

PROF_STRIDE = 2
PROF_DELTA = AROME_FULL_DELTA * PROF_STRIDE  # 0.05
PROF_N_LAT = (CROP_Y1 - CROP_Y0) // PROF_STRIDE + 1  # 211
PROF_N_LON = (CROP_X1 - CROP_X0) // PROF_STRIDE + 1  # 311
PROF_LAT_MAX = SFC_LAT_MAX
PROF_LAT_MIN = SFC_LAT_MIN
PROF_LON_MIN = SFC_LON_MIN
PROF_LON_MAX = SFC_LON_MAX

# All 25 native heightAboveGround levels (m AGL) in AROME HP1 / HP2
ALL_HP_LEVELS_M: List[int] = [
    10, 20, 35, 50, 75, 100, 150, 200, 250, 375,
    500, 625, 750, 875, 1000, 1125, 1250, 1375, 1500,
    1750, 2000, 2250, 2500, 2750, 3000,
]

# 12 selected AGL levels retained in arome_aviation_prof.bin
PROF_AGL_LEVELS_M: List[int] = [
    35, 75, 150, 250, 375, 500, 750, 1000, 1250, 1500, 2000, 3000,
]

# Pressure levels (hPa) in IP1 / IP2 / IP4 retained for FL100..FL180
# Note: 850 hPa is also fetched for iso 0 C interpolation if needed
ISO0_IP_LEVELS_HPA: List[int] = [850, 700, 600, 500]
PROF_PL_LEVELS_HPA: List[int] = [700, 600, 500]

PROF_LEVEL_SPECS: List[dict] = (
    [
        {"type": "AGL", "value": m, "label": f"{m} m AGL", "wind_scale_kt": 1.0}
        for m in PROF_AGL_LEVELS_M
    ]
    + [
        {
            "type": "PL",
            "value": hpa,
            "label": f"{hpa} hPa",
            "wind_scale_kt": 2.0,
        }
        for hpa in PROF_PL_LEVELS_HPA
    ]
)
PROF_N_LEVELS = len(PROF_LEVEL_SPECS)  # 15

# Fixed binary payload sizes
HEADER_BYTES = 16
RUNWAY_PRECIP_BYTES = 6
SFC_STEP_BYTES = 38
PROF_LEVEL_BYTES = 8

# Encoding scales & log thresholds
CAPE_QUAD_SCALE = 0.1
PRECIP_QUAD_SCALE = 0.02
CLWC_QUAD_SCALE = 0.0001
TKE_QUAD_SCALE = 0.0005

# Visibility estimated classes (m)
VIS_CLASSES_M: List[int] = [100, 200, 400, 800, 1500, 3000, 5000, 8000, 10000]

# Snow / Graupel hourly mm/h thresholds for 4-bit class (0..15)
PRECIP_4BIT_THRESHOLDS_MMH: List[float] = [
    0.0, 0.05, 0.1, 0.25, 0.5, 0.8, 1.2, 2.0,
    3.0, 4.5, 6.5, 10.0, 15.0, 22.0, 35.0, 50.0,
]

# rain_mr / snow_mr (g/kg) thresholds for 4-bit class (0..15)
HYDRO_4BIT_THRESHOLDS_GKG: List[float] = [
    0.0, 0.005, 0.015, 0.03, 0.06, 0.1, 0.2, 0.35,
    0.55, 0.85, 1.2, 1.8, 2.5, 3.5, 5.0, 7.0,
]

# AROME S3 blocks covering 0..51h
AROME_S3_BASE = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
DATA_GOUV_AROME_URL = "https://www.data.gouv.fr/api/1/datasets/paquets-arome-resolution-0-025deg/"
AROME_BLOCKS: List[Tuple[str, int, int]] = [
    ("00H06H", 0, 6),
    ("07H12H", 7, 12),
    ("13H18H", 13, 18),
    ("19H24H", 19, 24),
    ("25H30H", 25, 30),
    ("31H36H", 31, 36),
    ("37H42H", 37, 42),
    ("43H48H", 43, 48),
    ("49H51H", 49, 51),
]

MS_TO_KT = 1.9438444924406048
KMH_TO_KT = 1.0 / 1.852
M_TO_FT = 3.280839895013123
G0 = 9.80665
SCHEMA_VERSION = 1

# File names
SFC_BIN_NAME = "arome_aviation_sfc.bin"
SFC_META_NAME = "arome_aviation_sfc_metadata.json"
PROF_BIN_NAME = "arome_aviation_prof.bin"
PROF_META_NAME = "arome_aviation_prof_metadata.json"
AIRPORTS_CACHE_NAME = "airports_fr.json"

# Standard ISA atmosphere pressure levels (approx m AMSL for fallback labels)
PL_STD_ALT_M = {850: 1457, 700: 3012, 600: 4206, 500: 5574}
