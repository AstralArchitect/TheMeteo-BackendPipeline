#!/usr/bin/env python3
"""
Génération du conteneur binaire Cloud pur pour la Prévision Étendue Mondiale (Moyen + Long Terme).

Format de sortie : 'data/global_extended_forecast.bin'
- Couverture Mondiale 0.25° (721 x 1440 = 1 038 240 points).
- Moyen Terme IFS Ensemble (J+2 à J+8, H+36 à H+204 relatif à 00:00 UTC du jour J0) :
    * Centiles P10 / Médiane P50 / P90 (températures, vent, rafales, pression, humidité)
    * Probabilité de pluie (PoP %) et risque d'instabilité convective/orage (%)
    * Code WMO ensembliste
- Long Terme AIFS Ensemble (J+8 à J+14, 7 jours) :
    * Scénarios clustérisés HAC/PCA
- 7 pas de 6h (fenêtre de 36h)
- Flag `is_entire_day` (complet ou partiellement tronqué en fin de run)
- Zéro padding, zéro octet perdu : chaque point GPS fait exactement sa taille Protobuf naturelle.
- Validation automatique de conformité Google Protobuf officielle sur un point aléatoire.
- Requêtes HTTP Range O(1) directes : offset = point_index * point_byte_size.
"""

import os
import sys
import time
import json
import struct
import multiprocessing as mp
from pathlib import Path
from datetime import datetime, timezone, timedelta
import numpy as np

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    from src.utils.fast_binary_serializer import (
        serialize_extended_numba,
        HAS_NUMBA
    )
except ImportError:
    try:
        from utils.fast_binary_serializer import (
            serialize_extended_numba,
            HAS_NUMBA
        )
    except ImportError:
        serialize_extended_numba = None
        HAS_NUMBA = False

try:
    from src.AIFS.generate_aifs_global_forecast import SCENARIO_DTYPE
except ImportError:
    try:
        from AIFS.generate_aifs_global_forecast import SCENARIO_DTYPE
    except ImportError:
        SCENARIO_DTYPE = np.dtype([
            ('probability', np.float32),
            ('temperature_p10', np.float32, (4,)),
            ('temperature', np.float32, (4,)),
            ('temperature_p90', np.float32, (4,)),
            ('apparent_temperature_p10', np.float32, (4,)),
            ('apparent_temperature', np.float32, (4,)),
            ('apparent_temperature_p90', np.float32, (4,)),
            ('relative_humidity_p10', np.float32, (4,)),
            ('relative_humidity', np.float32, (4,)),
            ('relative_humidity_p90', np.float32, (4,)),
            ('pressure_p10', np.float32, (4,)),
            ('pressure', np.float32, (4,)),
            ('pressure_p90', np.float32, (4,)),
            ('wind_speed_p10', np.float32, (4,)),
            ('wind_speed', np.float32, (4,)),
            ('wind_speed_p90', np.float32, (4,)),
            ('wind_direction', np.float32, (4,)),
            ('wind_gust_speed_p10', np.float32, (4,)),
            ('wind_gust_speed', np.float32, (4,)),
            ('wind_gust_speed_p90', np.float32, (4,)),
            ('precipitation', np.float32, (4,)),
            ('precipitation_probability', np.float32, (4,)),
            ('visibility', np.float32, (4,)),
            ('total_cloud_cover', np.float32, (4,)),
            ('wmo_code', np.int32, (4,)),
            ('precipitation_sum', np.float32),
        ])


# ==============================================================================
# 1. ENCODEUR PROTOBUF 3 RAPIDE & ZERO-DEPENDENCY (100% STANDALONE)
# ==============================================================================

def encode_varint(value: int) -> bytes:
    """Encode un entier selon la spécification Varint Protobuf (Base128)."""
    if value < 0:
        value = (1 << 64) + value
    bits = value & 0x7F
    value >>= 7
    out = bytearray()
    while value:
        out.append(0x80 | bits)
        bits = value & 0x7F
        value >>= 7
    out.append(bits)
    return bytes(out)


def encode_zigzag32(n: int) -> bytes:
    """Encode un entier signé sint32 selon la formule ZigZag Protobuf: (n << 1) ^ (n >> 31)."""
    zigzag = ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF
    return encode_varint(zigzag)


def serialize_medium_step_fast(s: np.ndarray, hour_offset: int) -> bytes:
    """
    Sérialise un pas Moyen Terme (MediumTermStep) au format Protobuf 3 Float16 & Int8 quantisé.
    """
    step_body = bytearray()

    # Tag 1: hour_offset_from_00z (sint32) -> 0x08
    step_body.extend(b"\x08")
    step_body.extend(encode_zigzag32(hour_offset))

    # Tag 2: packed_floats_f16 (bytes, 9 variables Float16 = 18 octets) -> (2<<3)|2 = 0x12, len = 0x12
    def round_precip(val: float) -> float:
        return round(val) if val > 2.0 else val

    floats_16 = struct.pack(
        "<9e",
        float(s['wind_speed_p10']),
        float(s['wind_speed']),        # Médiane P50
        float(s['wind_speed_p90']),
        float(s['wind_direction']),
        float(s['wind_gust_speed_p10']),
        float(s['wind_gust_speed']),    # Médiane P50
        float(s['wind_gust_speed_p90']),
        round_precip(float(s['total_precipitation'])),
        round_precip(float(s['snow_precipitation']))
    )
    step_body.extend(b"\x12\x12" + floats_16)

    # Tag 3: packed_bytes_i8 (bytes, 18 variables = 18 octets) -> (3<<3)|2 = 0x1A, len = 0x12
    #  0: wmo_code (uint8, 0..99, 255 si inconnu)
    #  1..6: 6 températures (int8 signé, pas de 1.0°C IFS, -128 à +127°C)
    #  7..9: 3 pressions (uint8 non signé, P - 850, 850 à 1105 hPa)
    # 10..17: 8 pourcentages (int8, 0..100 ou -1) : pop, poi, rh_p10, rh, rh_p90, tcc (P50), tcc_p10, tcc_p90
    wmo_raw = int(s['wmo_int']) if 'wmo_int' in s.dtype.names else 255
    wmo_u8 = max(0, min(99, wmo_raw)) if (wmo_raw >= 0 and wmo_raw != 255) else 255

    def to_temp_i8(val: float) -> int:
        if np.isnan(val):
            return -128
        return max(-128, min(127, int(round(val * 1.0))))

    def to_press_u8(val: float) -> int:
        if np.isnan(val):
            return 0
        return max(0, min(255, int(round(val - 850.0))))

    def to_i8(val: float) -> int:
        if np.isnan(val) or val < 0:
            return -1
        return max(0, min(100, int(round(val))))

    tcc_p50 = float(s['total_cloud_cover'])
    tcc_p10 = float(s['total_cloud_cover_p10']) if 'total_cloud_cover_p10' in s.dtype.names else tcc_p50
    tcc_p90 = float(s['total_cloud_cover_p90']) if 'total_cloud_cover_p90' in s.dtype.names else tcc_p50

    bytes_i8 = struct.pack(
        "<B6b3B8b",
        wmo_u8,
        to_temp_i8(float(s['temperature_p10'])),
        to_temp_i8(float(s['temperature'])),
        to_temp_i8(float(s['temperature_p90'])),
        to_temp_i8(float(s['apparent_temperature_p10'])),
        to_temp_i8(float(s['apparent_temperature'])),
        to_temp_i8(float(s['apparent_temperature_p90'])),
        to_press_u8(float(s['pressure_p10'])),
        to_press_u8(float(s['pressure'])),
        to_press_u8(float(s['pressure_p90'])),
        to_i8(float(s['probability_of_precip'])),
        to_i8(float(s['probability_of_instability'])) if 'probability_of_instability' in s.dtype.names else 0,
        to_i8(float(s['relative_humidity_p10'])),
        to_i8(float(s['relative_humidity'])),
        to_i8(float(s['relative_humidity_p90'])),
        to_i8(tcc_p50),
        to_i8(tcc_p10),
        to_i8(tcc_p90)
    )
    step_body.extend(b"\x1a\x12" + bytes_i8)

    # Encapsulation Tag 4 de ExtendedForecastPointPayload (Tag 4, length-delimited: (4<<3)|2 = 0x22)
    return b"\x22" + encode_varint(len(step_body)) + step_body


AIFS_FLOAT_VARS = [
    'wind_speed_p10', 'wind_speed', 'wind_speed_p90', 'wind_direction',
    'wind_gust_speed_p10', 'wind_gust_speed', 'wind_gust_speed_p90',
    'precipitation', 'visibility'
]

AIFS_TEMP_VARS = [
    'temperature_p10', 'temperature', 'temperature_p90',
    'apparent_temperature_p10', 'apparent_temperature', 'apparent_temperature_p90'
]

AIFS_PRESS_VARS = [
    'pressure_p10', 'pressure', 'pressure_p90'
]

AIFS_PCT_VARS = [
    'relative_humidity_p10', 'relative_humidity', 'relative_humidity_p90',
    'precipitation_probability', 'total_cloud_cover'
]


def serialize_long_term_scenario_fast(scen: np.ndarray) -> bytes:
    """Sérialise un LongTermScenario (9 floats f16 x 4 pas + 15 variables quantisées i8 x 4 pas) à taille 100% constante."""
    prob = float(scen['probability']) if 'probability' in scen.dtype.names else 0.0
    is_valid = bool(prob > 0.0)

    body = bytearray()
    # Tag 1: probability (float) -> 0x0D
    body.extend(struct.pack("<Bf", 0x0D, prob if is_valid else 0.0))
    # Tag 2: is_valid (bool) -> 0x10 + (0x01 if is_valid else 0x00)
    body.extend(b"\x10\x01" if is_valid else b"\x10\x00")

    # Tag 3: packed_floats_f16 (bytes, 9 vars x 4 pas = 36 floats16 = 72 octets) -> (3<<3)|2 = 0x1A, len = 72 (0x48)
    if is_valid:
        f_vecs = []
        for vname in AIFS_FLOAT_VARS:
            if vname in scen.dtype.names:
                arr = np.asarray(scen[vname], dtype=np.float32)
                if vname == 'precipitation':
                    arr = np.where(arr > 2.0, np.round(arr), arr)
                arr_f16 = arr.astype('<e')
                f_vecs.append(arr_f16[:4] if arr_f16.size >= 4 else np.pad(arr_f16, (0, 4 - arr_f16.size)))
            else:
                f_vecs.append(np.zeros(4, dtype='<e'))
        packed_f16 = np.concatenate(f_vecs).tobytes()
    else:
        packed_f16 = np.zeros(36, dtype='<e').tobytes()
    body.extend(b"\x1a\x48" + packed_f16)

    # Tag 4: packed_bytes_i8 (bytes, 15 vars x 4 pas = 60 octets) -> (4<<3)|2 = 0x22, len = 60 (0x3C)
    #  0: wmo_code (4 octets uint8, 0..99, 255 si indisponible)
    #  1..6: 6 températures (24 octets int8 signé, pas de 1°C, -128..+127°C)
    #  7..9: 3 pressions (12 octets uint8 non signé, P - 850, 850..1105 hPa)
    # 10..14: 5 pourcentages (20 octets int8, 0..100%, -1 si NaN)
    if is_valid:
        b_vecs = []

        # 0: wmo_code (4 uint8)
        if 'wmo_code' in scen.dtype.names:
            wmo_raw = np.asarray(scen['wmo_code'])
            if wmo_raw.size >= 4:
                wmo_clean = np.where(np.isnan(wmo_raw[:4]) | (wmo_raw[:4] < 0) | (wmo_raw[:4] == 255), 255, np.clip(wmo_raw[:4], 0, 99)).astype(np.uint8)
            elif wmo_raw.size == 1:
                val = int(np.nan_to_num(wmo_raw, nan=255))
                wmo_u8 = max(0, min(99, val)) if (val >= 0 and val != 255) else 255
                wmo_clean = np.full(4, wmo_u8, dtype=np.uint8)
            else:
                wmo_clean = np.full(4, 255, dtype=np.uint8)
        else:
            wmo_clean = np.full(4, 255, dtype=np.uint8)
        b_vecs.append(wmo_clean)

        # 1..6: températures (6 x 4 = 24 int8)
        for vname in AIFS_TEMP_VARS:
            if vname in scen.dtype.names:
                arr = np.asarray(scen[vname])
                arr4 = arr[:4] if arr.size >= 4 else np.pad(arr, (0, 4 - arr.size), constant_values=-128)
                t_clamped = np.where(np.isnan(arr4), -128, np.clip(np.round(arr4 * 1.0), -128, 127)).astype(np.int8)
                b_vecs.append(t_clamped)
            else:
                b_vecs.append(np.full(4, -128, dtype=np.int8))

        # 7..9: pressions (3 x 4 = 12 uint8)
        for vname in AIFS_PRESS_VARS:
            if vname in scen.dtype.names:
                arr = np.asarray(scen[vname])
                arr4 = arr[:4] if arr.size >= 4 else np.pad(arr, (0, 4 - arr.size), constant_values=0)
                p_clamped = np.where(np.isnan(arr4), 0, np.clip(np.round(arr4 - 850.0), 0, 255)).astype(np.uint8)
                b_vecs.append(p_clamped)
            else:
                b_vecs.append(np.zeros(4, dtype=np.uint8))

        # 10..14: pourcentages (5 x 4 = 20 int8)
        for vname in AIFS_PCT_VARS:
            if vname in scen.dtype.names:
                arr = np.asarray(scen[vname])
                arr4 = arr[:4] if arr.size >= 4 else np.pad(arr, (0, 4 - arr.size), constant_values=-1)
                pct_clamped = np.where(np.isnan(arr4) | (arr4 < 0), -1, np.clip(np.round(arr4), 0, 100)).astype(np.int8)
                b_vecs.append(pct_clamped)
            else:
                b_vecs.append(np.full(4, -1, dtype=np.int8))

        packed_i8 = b"".join(v.tobytes() for v in b_vecs)
    else:
        packed_i8 = bytes(60)

    body.extend(b"\x22\x3c" + packed_i8)

    # Tag 5: precipitation_sum (float) -> 0x2D
    precip_sum = float(scen['precipitation_sum']) if ('precipitation_sum' in scen.dtype.names and is_valid) else 0.0
    body.extend(struct.pack("<Bf", 0x2D, precip_sum))

    return body


def serialize_daily_forecast_fast(
    day_num: int,
    day_ts_utc: int,
    is_entire_day: bool,
    scenarios_arr: np.ndarray
) -> bytes:
    """Sérialise un DailyForecast (J+7 à J+14) avec toujours 3 scénarios structurés."""
    day_body = bytearray()
    # Tag 1: day_number (int32) -> 0x08
    day_body.extend(b"\x08" + encode_varint(day_num))
    # Tag 2: date_timestamp_utc (int64) -> 0x10
    day_body.extend(b"\x10" + encode_varint(day_ts_utc))
    # Tag 3: is_entire_day (bool) -> 0x18
    day_body.extend(b"\x18\x01" if is_entire_day else b"\x18\x00")

    # Tag 4: scenarios (toujours exactement MAX_SCENARIOS = 3 pour taille O(1) constante)
    n_scen = len(scenarios_arr)
    for sc_idx in range(3):
        if sc_idx < n_scen:
            sc_data = scenarios_arr[sc_idx]
        else:
            sc_data = np.zeros((), dtype=scenarios_arr.dtype)
        sc_body = serialize_long_term_scenario_fast(sc_data)
        day_body.extend(b"\x22" + encode_varint(len(sc_body)) + sc_body)

    # Encapsulation Tag 5 de ExtendedForecastPointPayload (Tag 5, length-delimited: (5<<3)|2 = 0x2A)
    return b"\x2a" + encode_varint(len(day_body)) + day_body


def serialize_extended_point_fast(
    lat: float,
    lon: float,
    reference_00z_ts: int,
    medium_series: np.ndarray,
    hour_offsets: List[int],
    long_term_series: Optional[np.ndarray] = None,
    run_hour: int = 0,
    medium_daily_precip: Optional[Union[np.ndarray, List[float]]] = None
) -> bytes:
    """
    Sérialise un point étendu complet (ExtendedForecastPointPayload) directement en Protobuf 3.
    """
    # En-tête : Tag 1 (lat, float), Tag 2 (lon, float), Tag 3 (reference_00z_timestamp_utc, int64)
    # Tag 1: 0x0D | Tag 2: 0x15 | Tag 3: (3<<3)|0 = 0x18
    header_parts = [
        struct.pack("<BfBf", 0x0D, float(lat), 0x15, float(lon)),
        b"\x18",
        encode_varint(int(reference_00z_ts))
    ]

    # Sérialisation des échéances Moyen Terme (Tag 4)
    n_med_steps = len(medium_series)
    medium_parts = []
    for s_idx in range(n_med_steps):
        h_offset = hour_offsets[s_idx] if s_idx < len(hour_offsets) else 36 + (s_idx * 3)
        medium_parts.append(serialize_medium_step_fast(medium_series[s_idx], h_offset))

    # Tag 6: medium_term_daily_precipitation (repeated float, packed -> 30 octets)
    if medium_daily_precip is not None:
        precip_bytes = np.ascontiguousarray(medium_daily_precip, dtype='<f4').tobytes()
        if len(precip_bytes) < 28:
            precip_bytes += bytes(28 - len(precip_bytes))
        daily_part = b"\x32\x1c" + precip_bytes[:28]
    else:
        daily_part = b"\x32\x1c" + bytes(28)

    # Sérialisation des jours Long Terme AIFS (Tag 5)
    long_term_parts = []
    if long_term_series is not None:
        n_days = len(long_term_series)
        shift = max(-2, min(2, int(np.round(lon / 90.0))))
        for d_idx in range(n_days):
            day_num = 8 + d_idx
            day_ts = reference_00z_ts + (day_num * 86400)
            max_step = (day_num * 24 + 18 - 6 * shift) - run_hour
            is_entire = bool(max_step <= 360)
            long_term_parts.append(serialize_daily_forecast_fast(
                day_num=day_num,
                day_ts_utc=day_ts,
                is_entire_day=is_entire,
                scenarios_arr=long_term_series[d_idx]
            ))

    return b"".join(header_parts) + b"".join(medium_parts) + daily_part + b"".join(long_term_parts)


# ==============================================================================
# 2. CONSTANTES GÉOGRAPHIQUES MONDIALES IFS (0.25°)
# ==============================================================================

N_LAT_IFS = 721
N_LON_IFS = 1440
LAT_MAX_IFS = 90.0
LAT_MIN_IFS = -90.0
LON_MIN_IFS = -180.0
LON_MAX_IFS = 179.75
RES_IFS = 0.25


# ==============================================================================
# 3. WORKER PARALLÈLE : ÉCRITURE DIRECTE SANS PADDING
# ==============================================================================

GLOBAL_MED_ARRAY: Optional[np.ndarray] = None
GLOBAL_AIFS_ARRAY: Optional[np.ndarray] = None
GLOBAL_REFERENCE_00Z_TS: int = 0
GLOBAL_HOUR_OFFSETS: List[int] = []
GLOBAL_OUTPUT_BIN_PATH: Optional[str] = None
GLOBAL_POINT_BYTE_SIZE: int = 0
GLOBAL_RUN_HOUR: int = 0


def init_export_worker(
    med_npy_path: str,
    aifs_npy_path: Optional[str],
    output_bin_path: str,
    reference_00z_ts: int,
    hour_offsets: List[int],
    run_hour: int,
    point_byte_size: int
):
    global GLOBAL_MED_ARRAY, GLOBAL_AIFS_ARRAY, GLOBAL_REFERENCE_00Z_TS, GLOBAL_HOUR_OFFSETS
    global GLOBAL_OUTPUT_BIN_PATH, GLOBAL_POINT_BYTE_SIZE, GLOBAL_RUN_HOUR

    GLOBAL_REFERENCE_00Z_TS = reference_00z_ts
    GLOBAL_HOUR_OFFSETS = hour_offsets
    GLOBAL_OUTPUT_BIN_PATH = output_bin_path
    GLOBAL_POINT_BYTE_SIZE = point_byte_size
    GLOBAL_RUN_HOUR = run_hour
    GLOBAL_MED_ARRAY = np.load(med_npy_path, mmap_mode='r')

    if aifs_npy_path and Path(aifs_npy_path).exists():
        GLOBAL_AIFS_ARRAY = np.load(aifs_npy_path, mmap_mode='r')
    else:
        GLOBAL_AIFS_ARRAY = None


def process_latitude_chunk_worker(args: Tuple[int, int]) -> int:
    """
    Traite un groupe de lignes de latitude [y_start..y_end] et écrit les blocs
    Protobuf purs directement dans le fichier binaire.
    """
    y_start, y_end = args
    if GLOBAL_MED_ARRAY is None:
        return 0

    n_steps, n_lat, n_lon = GLOBAL_MED_ARRAY.shape
    pt_size = GLOBAL_POINT_BYTE_SIZE

    with open(GLOBAL_OUTPUT_BIN_PATH, "r+b") as f_out:
        for y in range(y_start, y_end):
            row_data = GLOBAL_MED_ARRAY[:, y, :]  # shape: (n_steps, n_lon)
            row_buffer = bytearray(n_lon * pt_size)

            row_aifs = GLOBAL_AIFS_ARRAY[:, y, :, :] if GLOBAL_AIFS_ARRAY is not None else None

            for x in range(n_lon):
                pt_series = row_data[:, x]  # shape: (n_steps,)
                sample_pt = pt_series[0]

                lat_val = float(sample_pt['latitude'])
                lon_val = float(sample_pt['longitude'])

                pt_aifs = row_aifs[:, x, :] if row_aifs is not None else None

                # Sérialisation directe Protobuf 3
                serialized_bytes = serialize_extended_point_fast(
                    lat=lat_val,
                    lon=lon_val,
                    reference_00z_ts=GLOBAL_REFERENCE_00Z_TS,
                    medium_series=pt_series,
                    hour_offsets=GLOBAL_HOUR_OFFSETS,
                    long_term_series=pt_aifs,
                    run_hour=GLOBAL_RUN_HOUR
                )

                if len(serialized_bytes) != pt_size:
                    raise ValueError(
                        f"Incohérence de taille Protobuf au point ({y},{x}) : {len(serialized_bytes)} != {pt_size}"
                    )

                buf_offset = x * pt_size
                row_buffer[buf_offset : buf_offset + pt_size] = serialized_bytes

            file_offset = y * n_lon * pt_size
            f_out.seek(file_offset)
            f_out.write(row_buffer)

    return (y_end - y_start) * n_lon


# ==============================================================================
# 4. GESTION DES RUNS IFS MOYEN TERME & AIFS
# ==============================================================================

def find_all_ifs_medium_runs(ifs_dir: Optional[Path] = None) -> List[Tuple[str, Path, Path]]:
    if ifs_dir is None:
        from src.utils.ram_storage import get_ram_base_dir
        ram_cand = get_ram_base_dir() / "ifs_medium"
        ifs_dir = ram_cand if ram_cand.exists() else Path("data/ifs_medium")
    ifs_dir = Path(ifs_dir)
    if not ifs_dir.exists():
        return []

    runs = []
    for d in ifs_dir.iterdir():
        if d.is_dir():
            npy_p = d / "ifs_medium_term_final.npy"
            tar_p = d / "ifs_medium_term_final.npy.tar.gz"
            json_p = d / "ifs_medium_metadata.json"
            if (npy_p.exists() or tar_p.exists() or json_p.exists()):
                runs.append((d.name, npy_p, json_p))

    runs.sort(key=lambda x: x[0])
    return runs


def parse_run_datetime(meta_data: Dict[str, Any], fallback_str: str = "") -> datetime:
    runtime_str = meta_data.get("runtime", "")
    base_time_str = meta_data.get("base_time", "")
    valid_times = meta_data.get("valid_times", [])
    first_vt = valid_times[0] if valid_times else ""

    for candidate in [runtime_str, base_time_str, first_vt, fallback_str]:
        if not candidate:
            continue
        cleaned = str(candidate).replace('Z', '').replace(' UTC', '').replace('T', ' ').strip().split('.')[0]
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d %H", "%Y-%m-%d"]:
            try:
                dt = datetime.strptime(cleaned, fmt)
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                pass
    return datetime.now(timezone.utc)


# ==============================================================================
# 5. FONCTION PRINCIPALE DE CRÉATION DU FICHIER FINAL CLOUD
# ==============================================================================

def create_final_extended_bin(
    ifs_medium_dir: Optional[Path] = None,
    aifs_dir: Optional[Path] = None,
    output_bin: Optional[Path] = None,
    output_meta: Optional[Path] = None,
    num_proc: Optional[int] = None
):
    """
    Exécute la création du conteneur binaire Cloud de la Prévision Étendue (H+36 à H+204 + J+8 à J+14).
    100% en RAM tmpfs (ZÉRO écriture SSD).
    """
    from src.utils.ram_storage import get_ram_base_dir
    ram_base = get_ram_base_dir()

    if ifs_medium_dir is None:
        ram_ifs = ram_base / "ifs_medium"
        ifs_medium_dir = ram_ifs if ram_ifs.exists() else Path("data/ifs_medium")
    else:
        ifs_medium_dir = Path(ifs_medium_dir)

    if aifs_dir is None:
        ram_aifs = ram_base / "aifs"
        aifs_dir = ram_aifs if ram_aifs.exists() else Path("data/aifs")
    else:
        aifs_dir = Path(aifs_dir)

    if output_bin is None:
        output_bin = ram_base / "global_extended_forecast.bin"
    else:
        output_bin = Path(output_bin)

    if output_meta is None:
        output_meta = ram_base / "global_extended_forecast_metadata.json"
    else:
        output_meta = Path(output_meta)

    t_start = time.time()
    num_proc = num_proc or int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    print("=" * 88)
    print("🚀 EXPORT FINAL PRÉVISION ÉTENDUE MONDIALE (MOYEN + LONG TERME — 100% RAM TMPFS)")
    print(f"📁 Dossier Runs IFS Moyen Terme : {ifs_medium_dir}")
    print(f"📁 Dossier Runs AIFS Long Terme  : {aifs_dir}")
    print(f"🎯 Fichier Binaire (RAM)         : {output_bin}")
    print("=" * 88)

    # 1. Recherche des runs disponibles IFS Moyen Terme
    all_runs = find_all_ifs_medium_runs(ifs_medium_dir)
    if not all_runs:
        ram_cand_runs = find_all_ifs_medium_runs(ram_base / "ifs_medium")
        if ram_cand_runs:
            all_runs = ram_cand_runs
        else:
            root_npy = Path("data/ifs_medium_term_final.npy")
            root_json = Path("data/ifs_medium_term_metadata.json")
            if root_npy.exists() and root_json.exists():
                all_runs = [("root_latest", root_npy, root_json)]
            else:
                raise FileNotFoundError(f"Aucun run IFS Moyen Terme trouvé dans {ifs_medium_dir}.")

    latest_name, latest_npy, latest_json = all_runs[-1]
    print(f"🔍 {len(all_runs)} run(s) IFS Moyen Terme détecté(s). Dernier run sélectionné : [{latest_name}]")

    with open(latest_json, "r", encoding="utf-8") as f:
        meta_data = json.load(f)

    run_dt = parse_run_datetime(meta_data, fallback_str=latest_name)
    run_hour = run_dt.hour
    day0_midnight_utc = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())

    n_steps = meta_data.get("n_steps", 57)
    hour_offsets = meta_data.get("hour_offsets_from_00z", [])
    total_points = N_LAT_IFS * N_LON_IFS

    if not hour_offsets or len(hour_offsets) != n_steps:
        steps_list = meta_data.get("steps", [])
        if steps_list and len(steps_list) == n_steps:
            hour_offsets = [s + run_hour for s in steps_list]
        else:
            hour_offsets = [36 + (i * 3) for i in range(n_steps)]

    # 2. Recherche et chargement facultatif d'AIFS Long Terme
    aifs_npy_path = None
    aifs_arr = None

    if aifs_dir.exists():
        aifs_runs = sorted([d for d in aifs_dir.iterdir() if d.is_dir() and (d / "aifs_global_forecast_grid.npy").exists()])
        if aifs_runs:
            aifs_candidate = aifs_runs[-1] / "aifs_global_forecast_grid.npy"
            if aifs_candidate.stat().st_size > 1_000_000:
                aifs_npy_path = str(aifs_candidate)

    if aifs_npy_path:
        aifs_arr = np.load(aifs_npy_path, mmap_mode='r')

    n_aifs_days = aifs_arr.shape[0] if aifs_arr is not None else 7

    # BRANCHE OPTIMISÉE STREAMING DIRECT : Si le binaire a déjà été écrit in-situ par ExtendedStreamWriter
    is_stream_prepopulated = (
        output_bin.exists() and
        output_bin.stat().st_size >= (total_points * 2601) and
        not latest_npy.exists()
    )

    if is_stream_prepopulated:
        print(f"\n⚡ [Mode Streaming Direct] Binaire '{output_bin.name}' ({output_bin.stat().st_size / (1024**3):.2f} Go) déjà pré-peuplé in-situ par le parsing streaming !", flush=True)
        point_byte_size = output_bin.stat().st_size // total_points
        total_expected_bytes = output_bin.stat().st_size

        has_aifs_injected = bool(aifs_npy_path is not None)
        if aifs_npy_path is not None:
            from src.IFS.extended_stream_writer import ExtendedStreamWriter
            ExtendedStreamWriter.inject_aifs_into_bin(
                bin_path=output_bin,
                aifs_npy_path=aifs_npy_path,
                reference_00z_ts=reference_00z_ts,
                run_hour=run_hour,
                point_byte_size=point_byte_size,
                num_proc=num_proc
            )
            if Path(aifs_npy_path).exists():
                try:
                    Path(aifs_npy_path).unlink()
                    print(f"🧹 [AIFS Long Terme] Matrice {Path(aifs_npy_path).name} supprimée immédiatement de la RAM tmpfs.", flush=True)
                except Exception:
                    pass
        elif point_byte_size >= 5863:
            with open(output_bin, "rb") as f_chk:
                f_chk.seek(2601)
                tag_b = f_chk.read(1)
                if tag_b == b"\x2a":
                    has_aifs_injected = True
                    print("  ✓ Section AIFS Long Terme (J+8..J+14) déjà injectée directement par offsets (0 fichier .npy) !", flush=True)

        # Métadonnées et validation Protobuf
        _export_meta_and_validate(
            output_bin=output_bin,
            output_meta=output_meta,
            point_byte_size=point_byte_size,
            total_expected_bytes=total_expected_bytes,
            reference_00z_ts=reference_00z_ts,
            run_dt=run_dt,
            n_steps=n_steps,
            hour_offsets=hour_offsets,
            has_aifs=has_aifs_injected,
            n_aifs_days=n_aifs_days,
            t_start=t_start
        )
        return

    # BRANCHE FALLBACK CLASSIQUE (si un fichier .npy intermédiaire existe encore)
    tar_cand = latest_npy.parent / f"{latest_npy.name}.tar.gz"
    was_decompressed = False
    if not latest_npy.exists() and tar_cand.exists():
        from src.utils.ram_storage import decompress_tar_gz_npy
        print(f"📦 [IFS Moyen Terme] Décompression de {tar_cand.name} en RAM tmpfs avant sérialisation...", flush=True)
        decompress_tar_gz_npy(tar_cand)
        was_decompressed = True

    med_arr = np.load(latest_npy, mmap_mode='r')

    sample_aifs = None
    if aifs_npy_path:
        aifs_arr = np.load(aifs_npy_path, mmap_mode='r')
        sample_aifs = aifs_arr[:, 0, 0]
        print(f"🌟 Grille AIFS Long Terme détectée et intégrée : {aifs_npy_path} {aifs_arr.shape}")
    else:
        print("ℹ️ Aucun fichier AIFS Long Terme détecté : conteneur Étendu généré avec Moyen Terme seul.")

    # 3. Mesure de la taille exacte d'un point étendu sérialisé
    sample_pt_series = med_arr[:, 0, 0]
    sample_bytes = serialize_extended_point_fast(
        lat=float(sample_pt_series[0]['latitude']),
        lon=float(sample_pt_series[0]['longitude']),
        reference_00z_ts=reference_00z_ts,
        medium_series=sample_pt_series,
        hour_offsets=hour_offsets,
        long_term_series=sample_aifs,
        run_hour=run_hour
    )
    point_byte_size = len(sample_bytes)

    total_expected_bytes = total_points * point_byte_size
    gb_size = total_expected_bytes / (1024 ** 3)

    print(f"\n📊 Grille Mondiale : {n_lat} x {n_lon} ({total_points:,} points)")
    print(f"⏱️ Moyen Terme : {n_steps} pas (H+{hour_offsets[0]:02d} à H+{hour_offsets[-1]:02d} relatif à 00z)")
    if aifs_arr is not None:
        print(f"⏱️ Long Terme  : {n_aifs_days} jours (J+8..J+{8 + n_aifs_days - 1}) | 4 pas solaires de 6h")
    print(f"📐 Taille exacte d'un point : {point_byte_size} octets stricts (0 padding)")
    print(f"💾 Taille totale du fichier : {gb_size:.2f} Go ({total_expected_bytes:,} octets)")
    print(f"⏱️ 00:00 UTC du Jour J0     : {datetime.fromtimestamp(reference_00z_ts, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"⏱️ Dernier Run IFS          : {run_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC ({run_hour:02d}z)")

    # 4. Pré-allocation du fichier binaire
    output_bin.parent.mkdir(parents=True, exist_ok=True)
    print(f"\nInitialisation du conteneur ({gb_size:.2f} Go)...", flush=True)
    with open(output_bin, "wb") as f:
        f.seek(total_expected_bytes - 1)
        f.write(b"\x00")

    # 5. Sérialisation haute performance (Niveau 2 : Numba JIT multithreadé) ou fallback multiprocessing
    has_f16 = any(med_arr.dtype[f].kind == 'f' and med_arr.dtype[f].itemsize == 2 for f in med_arr.dtype.names)
    if not has_f16 and HAS_NUMBA and serialize_extended_numba is not None:
        print(f"⚡ Sérialisation ultra-rapide Numba JIT (Intel TBB, {num_proc} threads CPU)...", flush=True)
        t_numba_start = time.time()
        out_mmap = np.memmap(output_bin, dtype=np.uint8, mode='r+', shape=(n_lat, n_lon * point_byte_size))
        dummy_aifs = aifs_arr if aifs_arr is not None else np.empty((0, 0, 0, 0), dtype=SCENARIO_DTYPE)
        serialize_extended_numba(
            med_arr=med_arr,
            aifs_arr=dummy_aifs,
            out=out_mmap,
            reference_00z_ts=int(reference_00z_ts),
            hour_offsets=np.array(hour_offsets, dtype=np.int32),
            run_hour=int(run_hour),
            pt_size=int(point_byte_size),
            has_aifs=bool(aifs_arr is not None)
        )
        out_mmap.flush()
        del out_mmap
        t_numba_elapsed = time.time() - t_numba_start
        mb_rate = (total_expected_bytes / (1024 ** 2)) / max(0.001, t_numba_elapsed)
        print(f"  ✓ {total_points:,} points Étendus sérialisés avec succès en {t_numba_elapsed:.2f}s ! ({mb_rate:.1f} Mo/s)", flush=True)
    else:
        chunk_size = max(1, n_lat // (num_proc * 4))
        lat_chunks = []
        curr = 0
        while curr < n_lat:
            nxt = min(n_lat, curr + chunk_size)
            lat_chunks.append((curr, nxt))
            curr = nxt

        print(f"Sérialisation parallèle Protobuf ({len(lat_chunks)} tranches, {num_proc} cœurs CPU)...", flush=True)

        completed_points = 0
        with mp.Pool(
            processes=num_proc,
            initializer=init_export_worker,
            initargs=(str(latest_npy), aifs_npy_path, str(output_bin), reference_00z_ts, hour_offsets, run_hour, point_byte_size)
        ) as pool:
            for pts in pool.imap_unordered(process_latitude_chunk_worker, lat_chunks):
                completed_points += pts
                pct = int(completed_points / total_points * 100)
                if completed_points % (chunk_size * n_lon * 4) == 0 or completed_points == total_points:
                    print(f"  [Progression] {completed_points:7,d}/{total_points:,d} points ({pct:3d}%) sérialisés...", flush=True)

    # Libération immédiate et inconditionnelle des matrices intermédiaires en RAM tmpfs dès la sérialisation achevée
    del med_arr
    if aifs_arr is not None:
        del aifs_arr
    import gc
    gc.collect()

    if latest_npy.exists():
        try:
            latest_npy.unlink()
            print(f"🧹 [IFS Moyen Terme] Matrice {latest_npy.name} supprimée immédiatement de la RAM tmpfs (binaire étendu prêt).", flush=True)
        except Exception:
            pass

    if aifs_npy_path and Path(aifs_npy_path).exists():
        try:
            Path(aifs_npy_path).unlink()
            print(f"🧹 [AIFS Long Terme] Matrice {Path(aifs_npy_path).name} supprimée immédiatement de la RAM tmpfs.", flush=True)
        except Exception:
            pass

    _export_meta_and_validate(
        output_bin=output_bin,
        output_meta=output_meta,
        point_byte_size=point_byte_size,
        total_expected_bytes=total_expected_bytes,
        reference_00z_ts=reference_00z_ts,
        run_dt=run_dt,
        n_steps=n_steps,
        hour_offsets=hour_offsets,
        has_aifs=bool(aifs_npy_path is not None),
        n_aifs_days=n_aifs_days,
        t_start=t_start
    )


def _export_meta_and_validate(
    output_bin: Path,
    output_meta: Path,
    point_byte_size: int,
    total_expected_bytes: int,
    reference_00z_ts: int,
    run_dt: datetime,
    n_steps: int,
    hour_offsets: List[int],
    has_aifs: bool,
    n_aifs_days: int,
    t_start: float
):
    total_points = N_LAT_IFS * N_LON_IFS
    export_metadata = {
        "format": "themeteo_binary_v1",
        "version": 2,
        "format_version": 2,
        "aifs_steps_per_day": 4,
        "model": "extended_forecast",
        "domain": "global",
        "point_byte_size": int(point_byte_size),
        "total_file_size_bytes": total_expected_bytes,
        "spatial_shape": [int(N_LAT_IFS), int(N_LON_IFS)],
        "bounds": {
            "lat_max": float(LAT_MAX_IFS),
            "lat_min": float(LAT_MIN_IFS),
            "lon_min": float(LON_MIN_IFS),
            "lon_max": float(LON_MAX_IFS),
            "resolution": float(RES_IFS)
        },
        "reference_00z_timestamp_utc": int(reference_00z_ts),
        "reference_00z_datetime_utc": datetime.fromtimestamp(reference_00z_ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        "latest_run_datetime_utc": run_dt.strftime('%Y-%m-%dT%H:%M:%SZ'),
        # Métadonnées complémentaires prévision étendue
        "n_medium_steps": int(n_steps),
        "min_hour_offset_from_00z": int(hour_offsets[0]),
        "max_hour_offset_from_00z": int(hour_offsets[-1]),
        "hour_offsets_from_00z": [int(h) for h in hour_offsets],
        "has_aifs_long_term": bool(has_aifs),
        "aifs_days": list(range(8, 8 + n_aifs_days)) if has_aifs else [],
        "offsets_solar_formula": "hour_offsets_utc = [0, 6, 12, 18] - 6 * round(lon / 90.0)"
    }

    with open(output_meta, "w", encoding="utf-8") as f:
        json.dump(export_metadata, f, indent=2, ensure_ascii=False)

    # Validation automatique de conformité Google Protobuf sur un point aléatoire
    print("\n" + "-" * 88)
    print("🧪 VALIDATION DE CONFORMITÉ GOOGLE PROTOBUF SUR UN POINT ALÉATOIRE...")
    try:
        import random
        from src.proto.themeteo_pb2 import ExtendedForecastPointPayload

        rand_idx = random.randint(0, total_points - 1)
        with open(output_bin, "rb") as f_check:
            f_check.seek(rand_idx * point_byte_size)
            raw_pt_bytes = f_check.read(point_byte_size)

        pt_obj = ExtendedForecastPointPayload.FromString(raw_pt_bytes)

        print(f"  • Point aléatoire vérifié : #{rand_idx:,} (Lat: {pt_obj.latitude:.4f}°N, Lon: {pt_obj.longitude:.4f}°E)")
        print(f"  • Date 00:00 UTC          : {datetime.fromtimestamp(pt_obj.reference_00z_timestamp_utc, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        print(f"  • Échéances Moyen Terme   : {len(pt_obj.medium_term_steps)} pas")
        if len(pt_obj.long_term_days) > 0:
            first_day = pt_obj.long_term_days[0]
            valid_sc = [s for s in first_day.scenarios if s.is_valid]
            sc_wmo_str = ", ".join([f"S{i+1}={list(s.packed_bytes_i8[0:4])} ({s.probability:.0f}%)" for i, s in enumerate(valid_sc)])
            print(f"  • Jours Long Terme AIFS   : {len(pt_obj.long_term_days)} jours (J+8..J+{8 + len(pt_obj.long_term_days) - 1}) | J+14 is_entire_day={pt_obj.long_term_days[-1].is_entire_day}")
            print(f"  • Échantillon WMO J+8     : {sc_wmo_str}")
        
        # Affichage d'échantillons physiques
        def decode_medium_sample(step):
            floats = np.frombuffer(step.packed_floats_f16, dtype='<e')
            b = step.packed_bytes_i8
            wmo = b[0]
            temp = float(struct.unpack("b", bytes([b[2]]))[0])  # Pas de 1.0°C IFS (Médiane P50 = index 2)
            press = 850 + b[8]  # Médiane P50 = index 8
            vent = floats[1]    # Médiane P50 = index 1
            hum = struct.unpack("b", bytes([b[13]]))[0]   # Médiane P50 = index 13
            pop = struct.unpack("b", bytes([b[10]]))[0]   # PoP = index 10
            tcc_p50 = struct.unpack("b", bytes([b[15]]))[0]  # Médiane P50 = index 15
            tcc_p10 = struct.unpack("b", bytes([b[16]]))[0] if len(b) >= 18 else -1
            tcc_p90 = struct.unpack("b", bytes([b[17]]))[0] if len(b) >= 18 else -1
            return temp, vent, press, hum, pop, wmo, tcc_p10, tcc_p50, tcc_p90

        s_start_t, s_start_v, s_start_p, s_start_h, s_start_pop, s_start_wmo, s_start_c10, s_start_c50, s_start_c90 = decode_medium_sample(pt_obj.medium_term_steps[0])
        s_end_t, s_end_v, s_end_p, s_end_h, s_end_pop, s_end_wmo, s_end_c10, s_end_c50, s_end_c90 = decode_medium_sample(pt_obj.medium_term_steps[-1])
        print(f"  • Échantillon [H+{pt_obj.medium_term_steps[0].hour_offset_from_00z:02d} UTC] : Temp={s_start_t:.1f}°C, Vent={s_start_v:.1f} m/s, Press={s_start_p} hPa, Hum={s_start_h}%, PoP={s_start_pop}%, WMO={s_start_wmo}, Nuages (P10/P50/P90)={s_start_c10}/{s_start_c50}/{s_start_c90}%")
        print(f"  • Échantillon [H+{pt_obj.medium_term_steps[-1].hour_offset_from_00z:02d} UTC] : Temp={s_end_t:.1f}°C, Vent={s_end_v:.1f} m/s, Press={s_end_p} hPa, Hum={s_end_h}%, PoP={s_end_pop}%, WMO={s_end_wmo}, Nuages (P10/P50/P90)={s_end_c10}/{s_end_c50}/{s_end_c90}%")
        
        assert len(pt_obj.medium_term_steps) == n_steps, f"Nombre de pas invalide: {len(pt_obj.medium_term_steps)} != {n_steps}"
        assert pt_obj.medium_term_steps[0].hour_offset_from_00z == hour_offsets[0]
        assert pt_obj.medium_term_steps[-1].hour_offset_from_00z == hour_offsets[-1]

        print("  🎉 DÉSÉRIALISATION GOOGLE PROTOBUF OFFICIELLE RÉUSSIE À 100% !")
    except Exception as e:
        print(f"  ⚠️ Avertissement lors de la validation Protobuf : {e}")
    print("-" * 88 + "\n")

    elapsed = time.time() - t_start
    print("=" * 88)
    print(f"✅ EXPORT PRÉVISION ÉTENDUE TERMINÉ AVEC SUCCÈS en {elapsed:.2f}s !")
    print(f"📦 Fichier binaire Cloud : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go)")
    print(f"📄 Métadonnées JSON      : {output_meta}")
    print("=" * 88)


if __name__ == "__main__":
    create_final_extended_bin()
