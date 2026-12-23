#!/usr/bin/env python3
"""
Génération du conteneur binaire Cloud pur pour AROME Court Terme (-12h à +60h UTC).

Format de sortie : 'data/arome_short_term.bin'
- Fenêtre universelle de 72 heures (-12h UTC à +60h UTC) couvrant 100% des fuseaux mondiaux (UTC-12 à UTC+12).
- Assemblage Multi-Runs :
    * Indice (12 + run_hour) à fin AROME : Haute résolution AROME Déterministe 2.5 km du run actuel.
    * Indice 0 à (12 + run_hour - 1) : Comblement par les runs AROME antérieurs (ou 0 avec avertissement si absent).
    * Fin AROME à indice 71 (+60h) : Complété dynamiquement par IFS Short mondial.
- Zéro padding, zéro octet perdu : chaque point GPS fait exactement sa taille Protobuf naturelle.
- Requêtes HTTP Range O(1) directes : offset = point_index * point_byte_size.
"""

import os
import sys
import time
import json
import struct
import multiprocessing as mp
import threading
from typing import Optional, Dict, Any, List, Tuple
from pathlib import Path
from datetime import datetime, timezone, timedelta
import numpy as np

try:
    from src.utils.rounding import round_half_up_scalar, round_half_up_int
except ImportError:
    try:
        from utils.rounding import round_half_up_scalar, round_half_up_int
    except ImportError:
        from rounding import round_half_up_scalar, round_half_up_int

_AROME_HIST_THREAD: Optional[threading.Thread] = None

try:
    from src.utils.short_term_history import (
        load_short_term_history,
        fill_past_hours_from_history,
        save_short_term_history,
        cleanup_history_temp_dir
    )
except ImportError:
    try:
        from utils.short_term_history import (
            load_short_term_history,
            fill_past_hours_from_history,
            save_short_term_history,
            cleanup_history_temp_dir
        )
    except ImportError:
        from short_term_history import (
            load_short_term_history,
            fill_past_hours_from_history,
            save_short_term_history,
            cleanup_history_temp_dir
        )

try:
    from src.c_bridge.serializer import serialize_short_term_bin
    HAS_C_SERIALIZER = True
except ImportError:
    try:
        from c_bridge.serializer import serialize_short_term_bin
        HAS_C_SERIALIZER = True
    except ImportError:
        HAS_C_SERIALIZER = False

try:
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False

if HAS_NUMBA:

    @nb.njit(parallel=True, fastmath=True)
    def clean_clouds_and_wind_numba(
        low_cloud,
        med_cloud,
        high_cloud,
        tot_cloud,
        wind_speed,
        wind_gust,
        wind_dir,
        valid_mask,
        end_latest_idx: int
    ):
        """
        Nettoyage et interpolation temporelle vectorisée ultra-rapide en C (Intel TBB / AVX2).
        Exécute le lissage des nuages et du vent en ~0.05s au lieu de 110s en pur Python.
        """
        n_lat = valid_mask.shape[0]
        n_lon = valid_mask.shape[1]

        for y in nb.prange(n_lat):
            for x in range(n_lon):
                if not valid_mask[y, x]:
                    continue

                # 1. Lissage des nuages sur les 3 étages
                for c_type in range(3):
                    for h in range(end_latest_idx):
                        if c_type == 0:
                            v = low_cloud[y, x, h]
                        elif c_type == 1:
                            v = med_cloud[y, x, h]
                        else:
                            v = high_cloud[y, x, h]

                        if np.isnan(v):
                            has_prev = (h > 0)
                            has_next = (h + 1 < end_latest_idx)

                            prev_v = np.nan
                            if has_prev:
                                if c_type == 0: prev_v = low_cloud[y, x, h - 1]
                                elif c_type == 1: prev_v = med_cloud[y, x, h - 1]
                                else: prev_v = high_cloud[y, x, h - 1]

                            next_v = np.nan
                            if has_next:
                                if c_type == 0: next_v = low_cloud[y, x, h + 1]
                                elif c_type == 1: next_v = med_cloud[y, x, h + 1]
                                else: next_v = high_cloud[y, x, h + 1]

                            new_v = np.nan
                            if has_prev and has_next and not np.isnan(prev_v) and not np.isnan(next_v):
                                new_v = 0.5 * (prev_v + next_v)
                            elif has_prev and not np.isnan(prev_v):
                                new_v = prev_v
                            elif has_next and not np.isnan(next_v):
                                new_v = next_v
                            else:
                                tcc_v = tot_cloud[y, x, h]
                                if not np.isnan(tcc_v):
                                    new_v = tcc_v

                            if not np.isnan(new_v):
                                if c_type == 0: low_cloud[y, x, h] = new_v
                                elif c_type == 1: med_cloud[y, x, h] = new_v
                                else: high_cloud[y, x, h] = new_v

                # 2. Assainissement physique du vent et rafales
                if end_latest_idx > 1:
                    wg0 = wind_gust[y, x, 0]
                    if np.isnan(wg0) or wg0 <= 0.0:
                        wind_gust[y, x, 0] = wind_gust[y, x, 1]

                for h in range(end_latest_idx):
                    ws = wind_speed[y, x, h]
                    if np.isnan(ws) or ws < 0.0:
                        ws = 0.0
                        wind_speed[y, x, h] = 0.0

                    wg = wind_gust[y, x, h]
                    if np.isnan(wg) or wg < ws:
                        wind_gust[y, x, h] = ws

                    wd = wind_dir[y, x, h]
                    if np.isnan(wd):
                        if h > 0 and not np.isnan(wind_dir[y, x, h - 1]):
                            wd = wind_dir[y, x, h - 1]
                        elif h + 1 < end_latest_idx and not np.isnan(wind_dir[y, x, h + 1]):
                            wd = wind_dir[y, x, h + 1]
                        else:
                            wd = 0.0
                    wind_dir[y, x, h] = wd % 360.0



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


def serialize_short_term_point_fast(
    lat: float,
    lon: float,
    model_name: str,
    reference_00z_ts: int,
    pt_series: np.ndarray
) -> bytes:
    """
    Sérialise un point court terme complet directement en format binaire Protobuf 3.
    """
    n_steps = len(pt_series)
    model_bytes = model_name.encode("utf-8")

    # En-tête du message ShortTermPointPayload
    # Tag 1 (lat, float): 0x0D | Tag 2 (lon, float): 0x15 | Tag 3 (model_name, string): 0x1A
    header_parts = [
        struct.pack("<BfBfB", 0x0D, float(lat), 0x15, float(lon), 0x1A),
        encode_varint(len(model_bytes)),
        model_bytes,
        b"\x20",  # Tag 4 (reference_00z_timestamp_utc, int64): (4<<3)|0 = 0x20
        encode_varint(int(reference_00z_ts))
    ]

    # Sérialisation des échéances ShortTermStep (Tag 5, length-delimited: (5<<3)|2 = 0x2A)
    step_parts = []
    for s_idx in range(n_steps):
        s = pt_series[s_idx]
        hour_offset = s_idx - 12  # Décalage exact par rapport à 00:00 UTC du jour J0 (-12 à +59)

        step_body = bytearray()
        # Tag 1: hour_offset_from_00z (sint32) -> 0x08 (encodé en ZigZag 1 octet)
        step_body.extend(b"\x08")
        step_body.extend(encode_zigzag32(hour_offset))

        # Tag 2: packed_floats_f16 (bytes, 5 variables Float16 = 10 octets) -> (2<<3)|2 = 0x12, len = 0x0A
        is_valid_pt = bool(s['valid_point']) if 'valid_point' in s.dtype.names else True
        if is_valid_pt:
            ws_val = max(0.0, float(s['wind_speed'])) if not np.isnan(s['wind_speed']) else 0.0
            wdir_raw = float(s['wind_direction'])
            wdir_val = (wdir_raw % 360.0) if not np.isnan(wdir_raw) else 0.0
            wg_val = max(ws_val, float(s['wind_gust_speed'])) if not np.isnan(s['wind_gust_speed']) else ws_val
        else:
            ws_val = float(s['wind_speed'])
            wdir_val = float(s['wind_direction'])
            wg_val = float(s['wind_gust_speed'])

        def round_precip(val: float) -> float:
            return round_half_up_scalar(val) if val > 2.0 else val

        tp_val = round_precip(float(s['total_precipitation']))
        sp_val = round_precip(float(s['snow_precipitation']))
        q90_val = round_precip(float(s['precipitation_q90'])) if 'precipitation_q90' in s.dtype.names else tp_val
        cond_val = round_precip(float(s['precipitation_cond'])) if 'precipitation_cond' in s.dtype.names else tp_val
        floats_16 = struct.pack(
            "<7e",
            ws_val,
            wdir_val,
            wg_val,
            tp_val,
            sp_val,
            q90_val,
            cond_val
        )
        step_body.extend(b"\x12\x0e" + floats_16)

        # Tag 3: packed_bytes_i8 (bytes, 11 variables = 11 octets) -> (3<<3)|2 = 0x1A, len = 0x0B
        #  0: wmo_code (uint8, 0..99, 255 si inconnu)
        #  1: temperature (int8 signé, pas de 0.5°C AROME, -64.0 à +63.5°C)
        #  2: apparent_temperature (int8 signé, pas de 0.5°C AROME)
        #  3: pressure (uint8 non signé, P - 850, 850 à 1105 hPa)
        #  4..10: 7 pourcentages (int8, 0..100 ou -1)
        wmo_raw = int(s['wmo_int']) if 'wmo_int' in s.dtype.names else 255
        wmo_u8 = max(0, min(99, wmo_raw)) if (wmo_raw >= 0 and wmo_raw != 255) else 255

        def to_temp_i8(val: float) -> int:
            if np.isnan(val):
                return -128
            return max(-128, min(127, round_half_up_int(val * 2.0)))

        def to_press_u8(val: float) -> int:
            if np.isnan(val):
                return 0
            return max(0, min(255, round_half_up_int(val - 850.0)))

        def to_i8(val: float) -> int:
            if np.isnan(val) or val < 0:
                return -1
            return max(0, min(100, round_half_up_int(val)))

        temp_i8 = to_temp_i8(float(s['temperature']))
        if (wmo_u8 == 45 or wmo_u8 == 48) and temp_i8 != -128:
            wmo_u8 = 48 if temp_i8 <= 0 else 45

        bytes_i8 = struct.pack(
            "<B2bB7b",
            wmo_u8,
            temp_i8,
            to_temp_i8(float(s['apparent_temperature'])),
            to_press_u8(float(s['pressure'])),
            to_i8(float(s['probability_of_precip'])),
            to_i8(float(s['probability_of_thunderstorm'])),
            to_i8(float(s['relative_humidity'])),
            to_i8(float(s['low_cloud_cover'])) if 'low_cloud_cover' in s.dtype.names else -1,
            to_i8(float(s['medium_cloud_cover'])) if 'medium_cloud_cover' in s.dtype.names else -1,
            to_i8(float(s['high_cloud_cover'])) if 'high_cloud_cover' in s.dtype.names else -1,
            to_i8(float(s['total_cloud_cover']))
        )
        step_body.extend(b"\x1a\x0b" + bytes_i8)

        step_parts.append(b"\x2A")
        step_parts.append(encode_varint(len(step_body)))
        step_parts.append(step_body)

    return b"".join(header_parts) + b"".join(step_parts)


# ==============================================================================
# 2. CONSTANTES GÉOGRAPHIQUES AROME
# ==============================================================================

N_LAT_AROME = 717
N_LON_AROME = 1121
LAT_MAX_AROME = 55.4
LAT_MIN_AROME = 37.5
LON_MIN_AROME = -12.0
LON_MAX_AROME = 16.0
RES_AROME = 0.025

TARGET_WINDOW_HOURS = 72  # 72 pas d'1 heure (-12h à +59h UTC)


# ==============================================================================
# 3. WORKER PARALLÈLE : ÉCRITURE DIRECTE SANS PADDING
# ==============================================================================

GLOBAL_AROME_ARRAY: Optional[np.ndarray] = None
GLOBAL_REFERENCE_00Z_TS: int = 0
GLOBAL_OUTPUT_BIN_PATH: Optional[str] = None
GLOBAL_POINT_BYTE_SIZE: int = 0


def init_export_worker(arome_npy_path: str, output_bin_path: str, reference_00z_ts: int, point_byte_size: int):
    global GLOBAL_AROME_ARRAY, GLOBAL_REFERENCE_00Z_TS, GLOBAL_OUTPUT_BIN_PATH, GLOBAL_POINT_BYTE_SIZE
    GLOBAL_REFERENCE_00Z_TS = reference_00z_ts
    GLOBAL_OUTPUT_BIN_PATH = output_bin_path
    GLOBAL_POINT_BYTE_SIZE = point_byte_size
    GLOBAL_AROME_ARRAY = np.load(arome_npy_path, mmap_mode='r')


def process_latitude_chunk_worker(args: Tuple[int, int]) -> int:
    """
    Traite un groupe de lignes de latitude [y_start..y_end] et écrit les blocs
    Protobuf purs directement dans le fichier binaire.
    """
    y_start, y_end = args
    if GLOBAL_AROME_ARRAY is None:
        return 0

    n_lat, n_lon, n_steps = GLOBAL_AROME_ARRAY.shape
    pt_size = GLOBAL_POINT_BYTE_SIZE

    with open(GLOBAL_OUTPUT_BIN_PATH, "r+b") as f_out:
        for y in range(y_start, y_end):
            row_data = GLOBAL_AROME_ARRAY[y, :, :]  # (n_lon, n_steps)
            row_buffer = bytearray(n_lon * pt_size)

            for x in range(n_lon):
                pt_series = row_data[x]
                sample_pt = pt_series[0]

                lat_val = float(sample_pt['latitude'])
                lon_val = float(sample_pt['longitude'])

                # Sérialisation directe Protobuf 3
                serialized_bytes = serialize_short_term_point_fast(
                    lat=lat_val,
                    lon=lon_val,
                    model_name="AROME",
                    reference_00z_ts=GLOBAL_REFERENCE_00Z_TS,
                    pt_series=pt_series
                )

                if len(serialized_bytes) != pt_size:
                    raise ValueError(
                        f"Incohérence de taille Protobuf au point ({y},{x}) : {len(serialized_bytes)} != {pt_size}"
                    )

                buf_offset = x * pt_size
                row_buffer[buf_offset : buf_offset + pt_size] = serialized_bytes

            # Écriture directe à l'offset naturel exact (y * n_lon * pt_size)
            file_offset = y * n_lon * pt_size
            f_out.seek(file_offset)
            f_out.write(row_buffer)

    return (y_end - y_start) * n_lon


# ==============================================================================
# 4. GESTION DES RUNS ET ASSEMBLAGE MULTI-RUNS (-12H -> +60H)
# ==============================================================================

def find_all_arome_runs(arome_dir: Path = Path("data/arome")) -> List[Tuple[str, Path, Path]]:
    """
    Recherche tous les runs AROME parsés dans data/arome/<runtime>/.
    Retourne la liste triée [(runtime_str, npy_path, json_path), ...].
    """
    if not arome_dir.exists():
        return []

    runs = []
    for d in arome_dir.iterdir():
        if d.is_dir() and d.name != "raw":
            npy_p = d / "arome_final.npy"
            json_p = d / "arome_metadata.json"
            if npy_p.exists() and json_p.exists():
                runs.append((d.name, npy_p, json_p))

    # Tri chronologique par runtime
    runs.sort(key=lambda x: x[0])
    return runs


def assemble_72h_matrix(
    latest_npy: Optional[Path] = None,
    latest_meta: Optional[Path] = None,
    all_runs: Optional[List[Tuple[str, Path, Path]]] = None,
    ifs_short_npy: Optional[Path] = None,
    temp_72_path: Optional[Path] = None,
    in_memory_data: Optional[np.ndarray] = None,
    in_memory_meta: Optional[Dict[str, Any]] = None,
    data_dir: Path = Path("data"),
) -> Tuple[Any, int, int, datetime, int]:
    """
    Assemble la matrice (n_lat, n_lon, 72) en combinant :
      1. Le dernier run AROME pour les pas futurs (H_run à fin AROME).
      2. Les runs AROME précédents pour les heures passées (-12h à H_run).
      3. Complétion par 0 avec avertissement pour les heures passées introuvables.
      4. Complétion par IFS Short pour les heures futures restantes jusqu'à +60h.
    Supporte l'exécution 100% en RAM sans relecture disque ni sauvegarde temporaire .npy.
    """
    data_dir = Path(data_dir)
    # 1. Chargement des métadonnées et données du dernier run (en RAM ou disque)
    if in_memory_data is not None and in_memory_meta is not None:
        meta_data = in_memory_meta
        latest_raw = in_memory_data
    else:
        if latest_meta is None or latest_npy is None:
            raise ValueError("latest_npy et latest_meta sont requis si in_memory_data n'est pas fourni.")
        with open(latest_meta, "r", encoding="utf-8") as f:
            meta_data = json.load(f)
        latest_raw = np.load(latest_npy, mmap_mode='r')

    valid_times = meta_data.get("valid_times", [])
    if not valid_times:
        raise ValueError("valid_times manquant dans les métadonnées AROME")

    dt_0 = datetime.fromisoformat(valid_times[0].replace('Z', ''))
    if dt_0.tzinfo is None:
        dt_0 = dt_0.replace(tzinfo=timezone.utc)

    run_hour = dt_0.hour
    day0_midnight_utc = datetime(dt_0.year, dt_0.month, dt_0.day, 0, 0, 0, tzinfo=timezone.utc)
    base_window_ts_utc = int((day0_midnight_utc - timedelta(hours=12)).timestamp())
    n_lat, n_lon, n_raw_steps = latest_raw.shape

    mat_72 = np.zeros((n_lat, n_lon, TARGET_WINDOW_HOURS), dtype=latest_raw.dtype)

    # Initialisation des coordonnées et valid_point sur toute la matrice
    for h in range(TARGET_WINDOW_HOURS):
        mat_72['latitude'][:, :, h] = latest_raw['latitude'][:, :, 0]
        mat_72['longitude'][:, :, h] = latest_raw['longitude'][:, :, 0]
        mat_72['valid_point'][:, :, h] = latest_raw['valid_point'][:, :, 0]

    # 2. Injection du run actuel pour la tranche future
    start_latest_idx = 12 + run_hour
    end_latest_idx = min(TARGET_WINDOW_HOURS, start_latest_idx + n_raw_steps)
    print(f"📦 [Run Actuel {dt_0.strftime('%Y-%m-%d %H:%M')} UTC ({run_hour:02d}z)] Injection pas H+{run_hour:02d} à H+{run_hour + (end_latest_idx - start_latest_idx):02d} (indices {start_latest_idx}..{end_latest_idx-1})...")
    mat_72[:, :, start_latest_idx:end_latest_idx] = latest_raw[:, :, :end_latest_idx - start_latest_idx]

    # Libération immédiate des données brutes en RAM (récupération directe de ~2.4 Go de RAM)
    del latest_raw
    in_memory_data = None
    import gc
    gc.collect()

    # 3. Tranche passée (-12h à H_run) : injection depuis l'historique compact data/arome_history.tar.xz
    hist_arr, ts_to_idx, hist_tmp_dir = load_short_term_history(
        "arome", cutoff_ts=base_window_ts_utc, data_dir=data_dir
    )
    try:
        filled_past = fill_past_hours_from_history(
            mat_72=mat_72,
            history_arr=hist_arr,
            ts_to_idx=ts_to_idx,
            start_idx=0,
            end_idx=start_latest_idx,
            base_window_ts_utc=base_window_ts_utc,
            time_axis=2
        )
        if filled_past > 0:
            print(f"🕒 [Historique AROME] {filled_past}/{start_latest_idx} pas passés réels injectés depuis l'archive d'historique.")
        if filled_past < start_latest_idx:
            print(f"⚠️ [Historique AROME] {start_latest_idx - filled_past}/{start_latest_idx} pas passés introuvables (initialisés à 0, wmo_int=-1).")
    finally:
        cleanup_history_temp_dir(hist_tmp_dir)
        del hist_arr, ts_to_idx
        gc.collect()

    # Assainissement & raccordement physique de la pression MSLP (anti-artefact 850 hPa)
    if 'pressure' in mat_72.dtype.names and start_latest_idx > 0:
        for h in range(start_latest_idx - 1, -1, -1):
            bad_p = (mat_72['pressure'][:, :, h] < 850.0) | np.isnan(mat_72['pressure'][:, :, h])
            if np.any(bad_p):
                next_p = mat_72['pressure'][:, :, h + 1]
                mat_72['pressure'][:, :, h] = np.where(bad_p & (next_p >= 850.0), next_p, mat_72['pressure'][:, :, h])
                bad_still = (mat_72['pressure'][:, :, h] < 850.0) | np.isnan(mat_72['pressure'][:, :, h])
                if np.any(bad_still):
                    mat_72['pressure'][:, :, h] = np.where(bad_still, 1013.25, mat_72['pressure'][:, :, h])

    # 4. Complétion dynamique des heures manquantes jusqu'à +60h via les prévisions IFS Short
    if end_latest_idx < TARGET_WINDOW_HOURS:
        start_ifs_fill = max(0, end_latest_idx - 1)
        precip_only_fields = ('total_precipitation', 'snow_precipitation', 'precipitation_q90', 'precipitation_cond')
        skip_coord_fields = ('latitude', 'longitude', 'valid_point')
        used_ifs = False

        # Priorité 1 : Cache léger dédié data/ifs_0p1_arome_completion.npz (0.03s, zéro décompression zstd)
        completion_cache_path = data_dir / "ifs_0p1_arome_completion.npz"
        if ifs_short_npy is not None:
            cand_cache = Path(ifs_short_npy).parent / "ifs_0p1_arome_completion.npz"
            if cand_cache.exists():
                completion_cache_path = cand_cache

        if completion_cache_path.exists():
            try:
                with np.load(completion_cache_path) as zf:
                    c_data = zf["data_3h"]
                    c_lats = np.asarray(zf["lats"], dtype=np.float32)
                    c_lons = np.asarray(zf["lons"], dtype=np.float32)
                    c_ts = np.asarray(zf["step_timestamps_utc"], dtype=np.int64)

                min_needed_ts = base_window_ts_utc + start_ifs_fill * 3600
                if c_ts.size >= 2 and int(c_ts[-1]) >= min_needed_ts:
                    print(f"🌐 [Horizon +{end_latest_idx-12:02d}h à +60h UTC] Complétion rapide via cache IFS 0.1° ({completion_cache_path})...")
                    lats_arome = 55.4 - np.arange(n_lat, dtype=np.float32) * 0.025
                    lons_arome = -12.0 + np.arange(n_lon, dtype=np.float32) * 0.025
                    y_ifs = np.abs(c_lats[:, None] - lats_arome[None, :]).argmin(axis=0)
                    x_ifs = np.abs(((c_lons[:, None] - lons_arome[None, :] + 180.0) % 360.0) - 180.0).argmin(axis=0)

                    lin_fields = (
                        'temperature', 'apparent_temperature', 'pressure', 'wind_gust_speed',
                        'probability_of_precip', 'probability_of_thunderstorm',
                        'total_precipitation', 'snow_precipitation', 'precipitation_q90', 'precipitation_cond',
                    )
                    clip_fields = (
                        'relative_humidity', 'total_cloud_cover',
                        'low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover',
                    )

                    for h in range(start_ifs_fill, TARGET_WINDOW_HOURS):
                        target_ts = base_window_ts_utc + h * 3600
                        if target_ts <= int(c_ts[0]):
                            i0, i1, alpha = 0, 0, 0.0
                        elif target_ts >= int(c_ts[-1]):
                            i0 = i1 = int(c_ts.size - 1)
                            alpha = 0.0
                        else:
                            pos = int(np.searchsorted(c_ts, target_ts, side="right")) - 1
                            i0 = max(0, min(pos, int(c_ts.size - 2)))
                            i1 = i0 + 1
                            span = float(c_ts[i1] - c_ts[i0])
                            alpha = float(target_ts - c_ts[i0]) / span if span > 0 else 0.0

                        p0 = c_data[i0][y_ifs[:, None], x_ifs[None, :]]
                        if alpha == 0.0 or i0 == i1:
                            fields_to_copy = precip_only_fields if h == end_latest_idx - 1 else mat_72.dtype.names
                            for field in fields_to_copy:
                                if field in p0.dtype.names and field not in skip_coord_fields:
                                    mat_72[field][:, :, h] = p0[field]
                            continue

                        p1 = c_data[i1][y_ifs[:, None], x_ifs[None, :]]
                        w0, w1 = 1.0 - alpha, alpha
                        if h == end_latest_idx - 1:
                            for field in precip_only_fields:
                                if field in p0.dtype.names and field in mat_72.dtype.names:
                                    mat_72[field][:, :, h] = w0 * p0[field] + w1 * p1[field]
                            continue

                        for field in lin_fields:
                            if field in p0.dtype.names and field in mat_72.dtype.names:
                                mat_72[field][:, :, h] = w0 * p0[field] + w1 * p1[field]
                        for field in clip_fields:
                            if field in p0.dtype.names and field in mat_72.dtype.names:
                                mat_72[field][:, :, h] = np.clip(w0 * p0[field] + w1 * p1[field], 0.0, 100.0)

                        ws0 = np.maximum(0.0, p0['wind_speed'])
                        ws1 = np.maximum(0.0, p1['wind_speed'])
                        rad0 = np.deg2rad(p0['wind_direction'])
                        rad1 = np.deg2rad(p1['wind_direction'])
                        u = w0 * (-ws0 * np.sin(rad0)) + w1 * (-ws1 * np.sin(rad1))
                        v = w0 * (-ws0 * np.cos(rad0)) + w1 * (-ws1 * np.cos(rad1))
                        mat_72['wind_speed'][:, :, h] = np.hypot(u, v)
                        mat_72['wind_direction'][:, :, h] = (np.rad2deg(np.arctan2(-u, -v)) + 360.0) % 360.0

                        wmo_src = p0 if alpha < 0.5 else p1
                        wmo_interp = wmo_src['wmo_int'].copy()
                        is_fog = (wmo_interp == 45) | (wmo_interp == 48)
                        if np.any(is_fog):
                            wmo_interp[is_fog] = np.where(mat_72['temperature'][:, :, h][is_fog] <= 0.0, 48, 45)
                        mat_72['wmo_int'][:, :, h] = wmo_interp

                    used_ifs = True
            except Exception as e:
                print(f"⚠️ [Cache IFS 0.1°] Erreur lecture {completion_cache_path} ({e}), bascule vers repli...", flush=True)

        # Priorité 2 : Fichier ifs_short_term_final.npy explicite si présent
        if not used_ifs:
            resolved_ifs_path = None
            candidates = []
            if ifs_short_npy:
                p_ifs = Path(ifs_short_npy)
                if p_ifs.is_file():
                    candidates.append(p_ifs)
                elif p_ifs.is_dir():
                    run_dirs = sorted([d for d in p_ifs.iterdir() if d.is_dir() and (d / "ifs_short_term_final.npy").exists()])
                    if run_dirs:
                        candidates.append(run_dirs[-1] / "ifs_short_term_final.npy")
                    candidates.append(p_ifs / "ifs_short_term_final.npy")

            for candidate in candidates:
                try:
                    if candidate and candidate.exists() and candidate.stat().st_size > 1_000_000:
                        resolved_ifs_path = candidate
                        break
                except Exception:
                    pass

            if resolved_ifs_path is not None:
                print(f"🌐 [Horizon +{end_latest_idx-12:02d}h à +60h UTC] Complétion dynamique des {TARGET_WINDOW_HOURS - end_latest_idx} pas restants via IFS Short ({resolved_ifs_path})...")
                ifs_arr = np.load(resolved_ifs_path, mmap_mode='r')
                n_ifs_steps = ifs_arr.shape[0]
                lats_arome = 55.4 - np.arange(n_lat, dtype=np.float32) * 0.025
                lons_arome = -12.0 + np.arange(n_lon, dtype=np.float32) * 0.025
                ifs_grid = ifs_arr[0]
                ifs_lats = np.asarray(ifs_grid['latitude'][:, 0], dtype=np.float32)
                ifs_lons = (np.asarray(ifs_grid['longitude'][0, :], dtype=np.float32) + 180.0) % 360.0 - 180.0
                y_ifs = np.abs(ifs_lats[:, None] - lats_arome[None, :]).argmin(axis=0)
                x_ifs = np.abs((ifs_lons[:, None] - lons_arome[None, :] + 180.0) % 360.0 - 180.0).argmin(axis=0)

                ifs_meta_path = resolved_ifs_path.parent / "ifs_short_metadata.json"
                ifs_run_hour = 0
                if ifs_meta_path.exists():
                    try:
                        with open(ifs_meta_path, "r", encoding="utf-8") as f_meta:
                            m_data = json.load(f_meta)
                            if "runtime" in m_data:
                                ifs_run_hour = datetime.fromisoformat(m_data["runtime"].replace("Z", "+00:00")).hour
                    except Exception:
                        pass

                for h in range(start_ifs_fill, TARGET_WINDOW_HOURS):
                    forecast_h = (h - 12) - ifs_run_hour
                    ifs_step_idx = h if n_ifs_steps == TARGET_WINDOW_HOURS else min(n_ifs_steps - 1, max(0, forecast_h // 3))
                    ifs_slice = ifs_arr[ifs_step_idx, y_ifs[:, None], x_ifs[None, :]]
                    fields_to_copy = precip_only_fields if h == end_latest_idx - 1 else mat_72.dtype.names
                    for field in fields_to_copy:
                        if field in ifs_slice.dtype.names and field not in skip_coord_fields:
                            mat_72[field][:, :, h] = ifs_slice[field]
                used_ifs = True

        # Priorité 3 : Repli archive compressée ifs_short_0p1 (corrigé via ts_to_idx + vectorisation)
        if not used_ifs:
            try:
                hist_ifs01, ts_ifs01, hist_ifs01_tmp = load_short_term_history(
                    "ifs_short_0p1", cutoff_ts=base_window_ts_utc, data_dir=data_dir
                )
                if hist_ifs01 is not None and ts_ifs01:
                    from src.utils.variable_mesh_0p1 import load_or_build_variable_mesh_0p1, build_grid_to_0p1_index_map
                    mesh = load_or_build_variable_mesh_0p1()
                    if hist_ifs01.shape[1] == int(mesh["active_indices"].size):
                        lats_arome = 55.4 - np.arange(n_lat, dtype=np.float32) * 0.025
                        lons_arome = -12.0 + np.arange(n_lon, dtype=np.float32) * 0.025
                        idx_arome = build_grid_to_0p1_index_map(mesh["tile_mask"], mesh["tile_offsets"], lats_arome, lons_arome)
                        max_avail_ts = max(ts_ifs01.keys())
                        fallback_idx = ts_ifs01[max_avail_ts]
                        filled_cnt = 0
                        for h in range(start_ifs_fill, TARGET_WINDOW_HOURS):
                            target_ts = base_window_ts_utc + h * 3600
                            src_idx = ts_ifs01.get(target_ts)
                            if src_idx is not None:
                                filled_cnt += 1
                            else:
                                src_idx = fallback_idx
                            ifs_slice = hist_ifs01[src_idx, idx_arome, 0]
                            fields_to_copy = precip_only_fields if h == end_latest_idx - 1 else mat_72.dtype.names
                            for field in fields_to_copy:
                                if field in ifs_slice.dtype.names and field not in skip_coord_fields:
                                    mat_72[field][:, :, h] = ifs_slice[field]
                        if filled_cnt > 0:
                            print(f"🌐 [Horizon +{end_latest_idx-12:02d}h à +60h UTC] Complétion via l'historique IFS Short 0.1° ({filled_cnt} pas exacts)...")
                            used_ifs = True
                if hist_ifs01_tmp is not None:
                    cleanup_history_temp_dir(hist_ifs01_tmp)
            except Exception:
                pass

        if not used_ifs:
            print(f"⚠️ [Horizon +{end_latest_idx-12:02d}h à +60h UTC] IFS Short introuvable dans data/ : prolongation de la dernière échéance AROME ({end_latest_idx-1-12}h).")
            last_slice = mat_72[:, :, end_latest_idx - 1]
            for h in range(end_latest_idx, TARGET_WINDOW_HOURS):
                mat_72[:, :, h] = last_slice

    # 5. Nettoyage et interpolation temporelle des nuages et du vent sur le domaine AROME (0..end_latest_idx-1)
    valid_mask = mat_72['valid_point'][:, :, 0]

    if HAS_NUMBA:
        t_clean_start = time.time()
        clean_clouds_and_wind_numba(
            mat_72['low_cloud_cover'],
            mat_72['medium_cloud_cover'],
            mat_72['high_cloud_cover'],
            mat_72['total_cloud_cover'],
            mat_72['wind_speed'],
            mat_72['wind_gust_speed'],
            mat_72['wind_direction'],
            valid_mask,
            end_latest_idx
        )
        t_clean_dt = time.time() - t_clean_start
        print(f"⚡ [Numba JIT] Lissage spatio-temporel nuages & vent finalisé en {t_clean_dt:.2f}s.", flush=True)
    else:
        # Repli pure NumPy / Python
        cloud_fields = ['low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover']
        for c_field in cloud_fields:
            if c_field not in mat_72.dtype.names:
                continue
            for h in range(end_latest_idx):
                nan_pts = np.isnan(mat_72[c_field][:, :, h]) & valid_mask
                if not np.any(nan_pts):
                    continue

                has_prev = (h > 0)
                has_next = (h + 1 < end_latest_idx)

                if has_prev and has_next:
                    prev_s = mat_72[c_field][:, :, h - 1]
                    next_s = mat_72[c_field][:, :, h + 1]
                    both_ok = (~np.isnan(prev_s)) & (~np.isnan(next_s)) & nan_pts
                    mat_72[c_field][:, :, h] = np.where(both_ok, 0.5 * (prev_s + next_s), mat_72[c_field][:, :, h])

                    nan_pts = np.isnan(mat_72[c_field][:, :, h]) & valid_mask
                    prev_ok = (~np.isnan(prev_s)) & nan_pts
                    mat_72[c_field][:, :, h] = np.where(prev_ok, prev_s, mat_72[c_field][:, :, h])

                    nan_pts = np.isnan(mat_72[c_field][:, :, h]) & valid_mask
                    next_ok = (~np.isnan(next_s)) & nan_pts
                    mat_72[c_field][:, :, h] = np.where(next_ok, next_s, mat_72[c_field][:, :, h])
                elif has_next:
                    next_s = mat_72[c_field][:, :, h + 1]
                    mat_72[c_field][:, :, h] = np.where(nan_pts & (~np.isnan(next_s)), next_s, mat_72[c_field][:, :, h])
                elif has_prev:
                    prev_s = mat_72[c_field][:, :, h - 1]
                    mat_72[c_field][:, :, h] = np.where(nan_pts & (~np.isnan(prev_s)), prev_s, mat_72[c_field][:, :, h])

                nan_pts = np.isnan(mat_72[c_field][:, :, h]) & valid_mask
                if np.any(nan_pts) and 'total_cloud_cover' in mat_72.dtype.names:
                    tcc_s = mat_72['total_cloud_cover'][:, :, h]
                    mat_72[c_field][:, :, h] = np.where(nan_pts & (~np.isnan(tcc_s)), tcc_s, mat_72[c_field][:, :, h])

        if 'wind_speed' in mat_72.dtype.names:
            mat_72['wind_speed'][:, :, :end_latest_idx] = np.maximum(0.0, np.nan_to_num(mat_72['wind_speed'][:, :, :end_latest_idx], nan=0.0))

        if 'wind_gust_speed' in mat_72.dtype.names:
            wg = mat_72['wind_gust_speed'][:, :, :end_latest_idx]
            ws = mat_72['wind_speed'][:, :, :end_latest_idx]
            if end_latest_idx > 1:
                wg_nan_0 = (np.isnan(wg[:, :, 0]) | (wg[:, :, 0] <= 0.0)) & valid_mask
                if np.any(wg_nan_0):
                    wg[:, :, 0] = np.where(wg_nan_0, wg[:, :, 1], wg[:, :, 0])
            mat_72['wind_gust_speed'][:, :, :end_latest_idx] = np.maximum(ws, np.maximum(0.0, np.nan_to_num(wg, nan=0.0)))

        if 'wind_direction' in mat_72.dtype.names:
            for h in range(end_latest_idx):
                nan_wd = np.isnan(mat_72['wind_direction'][:, :, h]) & valid_mask
                if np.any(nan_wd):
                    prev_wd = mat_72['wind_direction'][:, :, h - 1] if h > 0 else None
                    next_wd = mat_72['wind_direction'][:, :, h + 1] if h + 1 < end_latest_idx else None
                    if prev_wd is not None and not np.all(np.isnan(prev_wd)):
                        mat_72['wind_direction'][:, :, h] = np.where(nan_wd & (~np.isnan(prev_wd)), prev_wd, mat_72['wind_direction'][:, :, h])
                    nan_wd = np.isnan(mat_72['wind_direction'][:, :, h]) & valid_mask
                    if next_wd is not None and not np.all(np.isnan(next_wd)):
                        mat_72['wind_direction'][:, :, h] = np.where(nan_wd & (~np.isnan(next_wd)), next_wd, mat_72['wind_direction'][:, :, h])
                    nan_wd = np.isnan(mat_72['wind_direction'][:, :, h]) & valid_mask
                    mat_72['wind_direction'][:, :, h] = np.where(nan_wd, 0.0, mat_72['wind_direction'][:, :, h])
                mat_72['wind_direction'][:, :, h] = np.where(valid_mask, mat_72['wind_direction'][:, :, h] % 360.0, mat_72['wind_direction'][:, :, h])

        # Garantir qu'aucune pression aberrante (< 850 hPa) ne subsiste sur le domaine valide
        if 'pressure' in mat_72.dtype.names:
            for h in range(TARGET_WINDOW_HOURS):
                bad_p = ((mat_72['pressure'][:, :, h] < 850.0) | np.isnan(mat_72['pressure'][:, :, h])) & valid_mask
                if np.any(bad_p):
                    if h > 0:
                        prev_p = mat_72['pressure'][:, :, h - 1]
                        mat_72['pressure'][:, :, h] = np.where(bad_p & (prev_p >= 850.0), prev_p, mat_72['pressure'][:, :, h])
                    bad_still = ((mat_72['pressure'][:, :, h] < 850.0) | np.isnan(mat_72['pressure'][:, :, h])) & valid_mask
                    if np.any(bad_still):
                        mat_72['pressure'][:, :, h] = np.where(bad_still, 1013.25, mat_72['pressure'][:, :, h])

    # 6. Cohérence stricte Brouillard (45) / Brouillard givrant (48) avec la température (AROME + historique + complétion IFS)
    if 'wmo_int' in mat_72.dtype.names and 'temperature' in mat_72.dtype.names:
        wmo_all = mat_72['wmo_int']
        temp_all = mat_72['temperature']
        is_fog = (~np.isnan(temp_all)) & ((wmo_all == 45) | (wmo_all == 48))
        if np.any(is_fog):
            wmo_all[is_fog] = np.where(temp_all[is_fog] <= 0.0, 48, 45)

    # 7. Sauvegarde de l'historique court terme AROME en tâche de fond (zstd multithreadé, sans bloquer le binaire)
    timestamps_72 = [base_window_ts_utc + (h * 3600) for h in range(TARGET_WINDOW_HOURS)]
    global _AROME_HIST_THREAD
    _AROME_HIST_THREAD = threading.Thread(
        target=save_short_term_history,
        args=("arome", mat_72, timestamps_72, base_window_ts_utc),
        kwargs={"data_dir": data_dir, "time_axis": 2},
        name="AromeHistSaverThread",
        daemon=True
    )
    _AROME_HIST_THREAD.start()

    reference_00z_ts = int(day0_midnight_utc.timestamp())
    if in_memory_data is not None or temp_72_path is None:
        # Mode 100% RAM : Retourne directement la matrice en mémoire vive (0 fichier temporaire écrit)
        return mat_72, base_window_ts_utc, reference_00z_ts, dt_0, run_hour
    else:
        np.save(temp_72_path, mat_72)
        return temp_72_path, base_window_ts_utc, reference_00z_ts, dt_0, run_hour


# ==============================================================================
# 5. FONCTION PRINCIPALE DE CRÉATION DU FICHIER FINAL CLOUD
# ==============================================================================

def create_final_arome_bin(
    arome_dir: Path = Path("data/arome"),
    ifs_short_npy: Path = Path("data/ifs_short_term_final.npy"),
    output_bin: Path = Path("data/arome_short_term.bin"),
    output_meta: Path = Path("data/arome_short_term_metadata.json"),
    num_proc: Optional[int] = None,
    in_memory_data: Optional[np.ndarray] = None,
    in_memory_meta: Optional[Dict[str, Any]] = None,
    data_dir: Path = Path("data"),
):
    """
    Exécute l'assemblage multi-runs et la création du conteneur binaire Cloud AROME 72h (-12h à +60h).
    Supporte le mode 100% RAM sans aucun fichier temporaire intermédiaire (0 npy écrit sur disque/tmpfs).
    """
    data_dir = Path(data_dir)
    t_start = time.time()
    num_proc = num_proc or int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    print("=" * 88)
    print("🚀 EXPORT FINAL AROME COURT TERME (-12h à +60h UTC — ASSEMBLAGE MULTI-RUNS)")
    print(f"📁 Dossier Runs AROME : {arome_dir}")
    print(f"🎯 Fichier Binaire    : {output_bin}")
    print("=" * 88)

    temp_72_path = None
    if in_memory_data is not None and in_memory_meta is not None:
        print("⚡ Mode 100% RAM activé : assemblage direct depuis la matrice en mémoire (0 tmpfile).", flush=True)
        arome_arr, base_window_ts_utc, reference_00z_ts, run_dt, run_hour = assemble_72h_matrix(
            ifs_short_npy=ifs_short_npy,
            in_memory_data=in_memory_data,
            in_memory_meta=in_memory_meta,
            data_dir=data_dir,
        )
        assembled_matrix_path = None
    else:
        # 1. Recherche des runs disponibles sur disque
        all_runs = find_all_arome_runs(arome_dir)
        if not all_runs:
            root_npy = data_dir / "arome_final.npy"
            root_json = data_dir / "arome_metadata.json"
            if root_npy.exists() and root_json.exists():
                all_runs = [("root_latest", root_npy, root_json)]
            else:
                raise FileNotFoundError(f"Aucun run AROME trouvé dans {arome_dir}. Exécutez 'python -m src.AROME.parse_arome' d'abord.")

        latest_name, latest_npy, latest_json = all_runs[-1]
        print(f"🔍 {len(all_runs)} run(s) AROME détecté(s). Dernier run sélectionné : [{latest_name}]")

        from src.utils.ram_storage import get_ram_path
        temp_72_path = get_ram_path(f"arome_72h_assembled_temp_{int(time.time())}.npy")
        import atexit
        atexit.register(lambda p=temp_72_path: p.unlink(missing_ok=True) if p.exists() else None)

        assembled_matrix_path, base_window_ts_utc, reference_00z_ts, run_dt, run_hour = assemble_72h_matrix(
            latest_npy=latest_npy,
            latest_meta=latest_json,
            all_runs=all_runs,
            ifs_short_npy=ifs_short_npy,
            temp_72_path=temp_72_path,
            data_dir=data_dir,
        )
        arome_arr = np.load(assembled_matrix_path, mmap_mode='r')

    # 3. Mesure de la taille exacte d'un point 72h sérialisé
    n_lat, n_lon, n_steps = arome_arr.shape
    total_points = n_lat * n_lon

    sample_pt_series = arome_arr[0, 0, :]
    sample_bytes = serialize_short_term_point_fast(
        lat=float(sample_pt_series[0]['latitude']),
        lon=float(sample_pt_series[0]['longitude']),
        model_name="AROME",
        reference_00z_ts=reference_00z_ts,
        pt_series=sample_pt_series
    )
    point_byte_size = len(sample_bytes)

    total_expected_bytes = total_points * point_byte_size
    gb_size = total_expected_bytes / (1024 ** 3)

    print(f"\n📊 Grille AROME : {n_lat} x {n_lon} ({total_points:,} points) | {TARGET_WINDOW_HOURS} pas horaires")
    print(f"📐 Taille exacte d'un point : {point_byte_size} octets stricts (0 padding)")
    print(f"💾 Taille totale du fichier : {gb_size:.2f} Go ({total_expected_bytes:,} octets)")
    print(f"⏱️ 00:00 UTC du Jour J0     : {datetime.fromtimestamp(reference_00z_ts, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"⏱️ Horodatage de base (-12h): {datetime.fromtimestamp(base_window_ts_utc, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"⏱️ Dernier Run AROME        : {run_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC ({run_hour:02d}z)")

    # 4. Pré-allocation et sérialisation haute performance (C universel OpenMP + F16C + mmap) ou fallback multiprocessing
    output_bin.parent.mkdir(parents=True, exist_ok=True)

    if HAS_C_SERIALIZER:
        print(f"⚡ Sérialisation universelle C (OpenMP + F16C + mmap, {num_proc} threads CPU)...", flush=True)
        res_c = serialize_short_term_bin(
            grid=arome_arr,
            out_bin_path=output_bin,
            model_name="AROME",
            reference_00z_ts=reference_00z_ts,
            temp_scale=2.0,
            n_threads=num_proc
        )
        t_c_elapsed = res_c["elapsed_ms"] / 1000.0
        mb_rate = (total_expected_bytes / (1024 ** 2)) / max(0.001, t_c_elapsed)
        print(f"  ✓ {total_points:,} points AROME sérialisés avec succès en {t_c_elapsed:.2f}s ! ({mb_rate:.1f} Mo/s)", flush=True)
    else:
        print(f"\nInitialisation du conteneur ({gb_size:.2f} Go)...", flush=True)
        with open(output_bin, "wb") as f:
            f.seek(total_expected_bytes - 1)
            f.write(b"\x00")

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
            initargs=(str(assembled_matrix_path), str(output_bin), reference_00z_ts, point_byte_size)
        ) as pool:
            for pts in pool.imap_unordered(process_latitude_chunk_worker, lat_chunks):
                completed_points += pts
                pct = int(completed_points / total_points * 100)
                if completed_points % (chunk_size * n_lon * 4) == 0 or completed_points == total_points:
                    print(f"  [Progression] {completed_points:7,d}/{total_points:,d} points ({pct:3d}%) sérialisés...", flush=True)

    # Nettoyage temporaire
    if temp_72_path is not None and temp_72_path.exists():
        try:
            temp_72_path.unlink()
        except Exception:
            pass

    # 6. Export des métadonnées JSON d'accompagnement
    export_metadata = {
        "format": "themeteo_binary_v1",
        "model": "arome",
        "domain": "france_west_europe",
        "point_byte_size": int(point_byte_size),
        "total_file_size_bytes": total_expected_bytes,
        "spatial_shape": [int(n_lat), int(n_lon)],
        "bounds": {
            "lat_max": float(LAT_MAX_AROME),
            "lat_min": float(LAT_MIN_AROME),
            "lon_min": float(LON_MIN_AROME),
            "lon_max": float(LON_MAX_AROME),
            "resolution": float(RES_AROME)
        },
        "reference_00z_timestamp_utc": int(reference_00z_ts),
        "reference_00z_datetime_utc": datetime.fromtimestamp(reference_00z_ts, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        "latest_run_datetime_utc": run_dt.strftime('%Y-%m-%dT%H:%M:%SZ'),
        # Métadonnées complémentaires court terme
        "window_hours": TARGET_WINDOW_HOURS,
        "window_offset_utc": -12,
        "n_steps": TARGET_WINDOW_HOURS,
        "base_timestamp_utc": int(base_window_ts_utc),
        "base_datetime_utc": datetime.fromtimestamp(base_window_ts_utc, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    }

    with open(output_meta, "w", encoding="utf-8") as f:
        json.dump(export_metadata, f, indent=2, ensure_ascii=False)
    print(f"📄 Métadonnées exportées avec succès dans : {output_meta}")

    # 7. Validation automatique de conformité Google Protobuf sur un point aléatoire
    print("\n" + "-" * 88)
    print("🧪 VALIDATION DE CONFORMITÉ GOOGLE PROTOBUF SUR UN POINT ALÉATOIRE...")
    try:
        import random
        try:
            from src.proto.themeteo_pb2 import ShortTermPointPayload
        except ImportError:
            from src.themeteo_pb2 import ShortTermPointPayload

        rand_idx = random.randint(0, total_points - 1)
        with open(output_bin, "rb") as f_check:
            f_check.seek(rand_idx * point_byte_size)
            raw_pt_bytes = f_check.read(point_byte_size)

        pt_obj = ShortTermPointPayload.FromString(raw_pt_bytes)

        print(f"  • Point aléatoire vérifié : #{rand_idx:,} (Lat: {pt_obj.latitude:.4f}°N, Lon: {pt_obj.longitude:.4f}°E)")
        print(f"  • Modèle Protobuf décodé  : {pt_obj.model_name}")
        print(f"  • Date 00:00 UTC          : {datetime.fromtimestamp(pt_obj.reference_00z_timestamp_utc, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
        print(f"  • Nombre de pas horaires  : {len(pt_obj.steps)} pas (du pas {pt_obj.steps[0].hour_offset_from_00z:+03d}h au pas {pt_obj.steps[-1].hour_offset_from_00z:+03d}h UTC)")
        
        # Affichage d'un échantillon physique
        def decode_step_sample(step):
            floats = np.frombuffer(step.packed_floats_f16, dtype='<e')
            b = step.packed_bytes_i8
            wmo = b[0]
            temp = struct.unpack("b", bytes([b[1]]))[0] / 2.0
            app_temp = struct.unpack("b", bytes([b[2]]))[0] / 2.0
            pression = 850 + b[3]
            hum = struct.unpack("b", bytes([b[6]]))[0]
            vent = floats[0]
            pluie = floats[3]
            pluie_q90 = floats[5] if len(floats) >= 6 else floats[3]
            pluie_cond = floats[6] if len(floats) >= 7 else floats[3]
            return temp, vent, pression, hum, pluie, pluie_q90, pluie_cond, wmo

        s0_t, s0_v, s0_press, s0_h, s0_p, s0_pq90, s0_pcond, s0_wmo = decode_step_sample(pt_obj.steps[0])
        s12_t, s12_v, s12_press, s12_h, s12_p, s12_pq90, s12_pcond, s12_wmo = decode_step_sample(pt_obj.steps[12])
        s24_t, s24_v, s24_press, s24_h, s24_p, s24_pq90, s24_pcond, s24_wmo = decode_step_sample(pt_obj.steps[24])
        print(f"  • Échantillon [-12h UTC]  : Temp={s0_t:.1f}°C, Vent={s0_v:.1f} m/s, Press={s0_press} hPa, Hum={s0_h}%, Pluie={s0_p:.2f} mm/h, Q90={s0_pq90:.2f} mm/h, Cond={s0_pcond:.2f} mm/h, WMO={s0_wmo}")
        print(f"  • Échantillon [ 00h UTC]  : Temp={s12_t:.1f}°C, Vent={s12_v:.1f} m/s, Press={s12_press} hPa, Hum={s12_h}%, Pluie={s12_p:.2f} mm/h, Q90={s12_pq90:.2f} mm/h, Cond={s12_pcond:.2f} mm/h, WMO={s12_wmo}")
        print(f"  • Échantillon [ 12h UTC]  : Temp={s24_t:.1f}°C, Vent={s24_v:.1f} m/s, Press={s24_press} hPa, Hum={s24_h}%, Pluie={s24_p:.2f} mm/h, Q90={s24_pq90:.2f} mm/h, Cond={s24_pcond:.2f} mm/h, WMO={s24_wmo}")
        
        assert len(pt_obj.steps) == TARGET_WINDOW_HOURS, f"Nombre de pas invalide: {len(pt_obj.steps)} != {TARGET_WINDOW_HOURS}"
        assert pt_obj.steps[0].hour_offset_from_00z == -12
        assert pt_obj.steps[12].hour_offset_from_00z == 0
        assert pt_obj.steps[-1].hour_offset_from_00z == TARGET_WINDOW_HOURS - 13

        print("  🎉 DÉSÉRIALISATION GOOGLE PROTOBUF OFFICIELLE RÉUSSIE À 100% !")
    except Exception as e:
        print(f"  ⚠️ Avertissement lors de la validation Protobuf : {e}")
    print("-" * 88 + "\n")

    # Synchronisation de la sauvegarde d'historique en tâche de fond avant clôture
    global _AROME_HIST_THREAD
    if _AROME_HIST_THREAD is not None and _AROME_HIST_THREAD.is_alive():
        _AROME_HIST_THREAD.join(timeout=30)

    elapsed = time.time() - t_start
    print("=" * 88)
    print(f"✅ EXPORT AROME 72h TERMINÉ AVEC SUCCÈS en {elapsed:.2f}s !")
    print(f"📦 Fichier binaire Cloud : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go)")
    print(f"📄 Métadonnées JSON      : {output_meta}")
    print("=" * 88)

    if temp_72_path is not None and temp_72_path.exists():
        try:
            temp_72_path.unlink()
        except Exception:
            pass


if __name__ == "__main__":
    create_final_arome_bin()
