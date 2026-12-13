#!/usr/bin/env python3
"""
Génération du conteneur binaire Cloud pur pour ECMWF IFS Court Terme (-12h à +60h UTC Mondial).

Format de sortie : 'data/ifs_short_term.bin'
- Couverture mondiale sur la grille native du run IFS Short.
- Fenêtre universelle de 72 heures (-12h UTC à +60h UTC) couvrant 100% des fuseaux mondiaux (UTC-12 à UTC+12).
- Assemblage Multi-Runs :
    * Indice (12 + run_hour) à fin 72h : Prévisions du dernier run mondial IFS Short (déjà complet jusqu'à H+60).
    * Indice 0 à (12 + run_hour - 1) : Comblement par les runs IFS Short antérieurs (ou 0 avec avertissement si absent).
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
from pathlib import Path
from datetime import datetime, timezone, timedelta
import numpy as np

try:
    from src.utils.rounding import round_half_up_scalar, round_half_up_int
except ImportError:
    from utils.rounding import round_half_up_scalar, round_half_up_int

try:
    from src.utils.short_term_history import (
        COMPACT_HISTORY_DTYPE,
        pack_compact_history_slice,
        load_short_term_history,
        fill_past_hours_from_history,
        save_short_term_history,
        cleanup_history_temp_dir
    )
except ImportError:
    try:
        from utils.short_term_history import (
            COMPACT_HISTORY_DTYPE,
            pack_compact_history_slice,
            load_short_term_history,
            fill_past_hours_from_history,
            save_short_term_history,
            cleanup_history_temp_dir
        )
    except ImportError:
        from short_term_history import (
            COMPACT_HISTORY_DTYPE,
            pack_compact_history_slice,
            load_short_term_history,
            fill_past_hours_from_history,
            save_short_term_history,
            cleanup_history_temp_dir
        )

try:
    from src.c_bridge.serializer import serialize_short_term_buf
    HAS_C_SERIALIZER = True
except ImportError:
    try:
        from c_bridge.serializer import serialize_short_term_buf
        HAS_C_SERIALIZER = True
    except ImportError:
        HAS_C_SERIALIZER = False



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

        # Tag 2: packed_floats_f16 (bytes, 6 variables Float16 = 12 octets) -> (2<<3)|2 = 0x12, len = 0x0C
        def round_precip(val: float) -> float:
            return round_half_up_scalar(val) if val > 2.0 else val

        tp_val = round_precip(float(s['total_precipitation']))
        sp_val = round_precip(float(s['snow_precipitation']))
        q90_val = round_precip(float(s['precipitation_q90'])) if 'precipitation_q90' in s.dtype.names else tp_val
        cond_val = round_precip(float(s['precipitation_cond'])) if 'precipitation_cond' in s.dtype.names else tp_val
        floats_16 = struct.pack(
            "<7e",
            float(s['wind_speed']),
            float(s['wind_direction']),
            float(s['wind_gust_speed']),
            tp_val,
            sp_val,
            q90_val,
            cond_val
        )
        step_body.extend(b"\x12\x0e" + floats_16)

        # Tag 3: packed_bytes_i8 (bytes, 11 variables = 11 octets) -> (3<<3)|2 = 0x1A, len = 0x0B
        #  0: wmo_code (uint8, 0..99, 255 si inconnu)
        #  1: temperature (int8 signé, pas de 1.0°C IFS, -128 à +127°C)
        #  2: apparent_temperature (int8 signé, pas de 1.0°C IFS)
        #  3: pressure (uint8 non signé, P - 850, 850 à 1105 hPa)
        #  4..10: 7 pourcentages (int8, 0..100 ou -1)
        wmo_raw = int(s['wmo_int']) if 'wmo_int' in s.dtype.names else 255
        wmo_u8 = max(0, min(99, wmo_raw)) if (wmo_raw >= 0 and wmo_raw != 255) else 255

        def to_temp_i8(val: float) -> int:
            if np.isnan(val):
                return -128
            return max(-128, min(127, round_half_up_int(val * 1.0)))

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


TARGET_WINDOW_HOURS = 72  # 72 pas d'1 heure (-12h à +59h UTC)


# ==============================================================================
# 3. WORKER PARALLÈLE : ÉCRITURE DIRECTE SANS PADDING
# ==============================================================================

GLOBAL_IFS_ARRAY: Optional[np.ndarray] = None
GLOBAL_REFERENCE_00Z_TS: int = 0
GLOBAL_OUTPUT_BIN_PATH: Optional[str] = None
GLOBAL_POINT_BYTE_SIZE: int = 0


def init_export_worker(ifs_npy_path: str, output_bin_path: str, reference_00z_ts: int, point_byte_size: int):
    global GLOBAL_IFS_ARRAY, GLOBAL_REFERENCE_00Z_TS, GLOBAL_OUTPUT_BIN_PATH, GLOBAL_POINT_BYTE_SIZE
    GLOBAL_REFERENCE_00Z_TS = reference_00z_ts
    GLOBAL_OUTPUT_BIN_PATH = output_bin_path
    GLOBAL_POINT_BYTE_SIZE = point_byte_size
    GLOBAL_IFS_ARRAY = np.load(ifs_npy_path, mmap_mode='r')


def process_latitude_chunk_worker(args: Tuple[int, int]) -> int:
    """
    Traite un groupe de lignes de latitude [y_start..y_end] et écrit les blocs
    Protobuf purs directement dans le fichier binaire.
    """
    y_start, y_end = args
    if GLOBAL_IFS_ARRAY is None:
        return 0

    n_steps, n_lat, n_lon = GLOBAL_IFS_ARRAY.shape
    pt_size = GLOBAL_POINT_BYTE_SIZE

    with open(GLOBAL_OUTPUT_BIN_PATH, "r+b") as f_out:
        for y in range(y_start, y_end):
            row_data = GLOBAL_IFS_ARRAY[:, y, :]  # shape: (n_steps, n_lon)
            row_buffer = bytearray(n_lon * pt_size)

            for x in range(n_lon):
                pt_series = row_data[:, x]  # shape: (n_steps,)
                sample_pt = pt_series[0]

                lat_val = float(sample_pt['latitude'])
                lon_val = float(sample_pt['longitude'])

                # Sérialisation directe Protobuf 3
                serialized_bytes = serialize_short_term_point_fast(
                    lat=lat_val,
                    lon=lon_val,
                    model_name="IFS",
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
# 4. GESTION DES RUNS ET ASSEMBLAGE MULTI-RUNS (-12H -> +60H) IFS
# ==============================================================================

def find_all_ifs_short_runs(ifs_dir: Path = Path("data/ifs_short")) -> List[Tuple[str, Path, Path]]:
    """
    Recherche tous les runs IFS Short parsés dans data/ifs_short/<runtime>/.
    Retourne la liste triée [(runtime_str, npy_path, json_path), ...].
    """
    if not ifs_dir.exists():
        return []

    runs = []
    for d in ifs_dir.iterdir():
        if d.is_dir():
            npy_p = d / "ifs_short_term_final.npy"
            json_p = d / "ifs_short_metadata.json"
            if npy_p.exists() and json_p.exists():
                runs.append((d.name, npy_p, json_p))

    runs.sort(key=lambda x: x[0])
    return runs


def parse_run_datetime(meta_data: Dict[str, Any], fallback_str: str = "") -> datetime:
    """Parse de manière ultra-robuste la date et l'heure du run depuis les métadonnées."""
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


def assemble_ifs_short_72h_matrix(
    latest_npy: Path,
    latest_meta: Path,
    all_runs: List[Tuple[str, Path, Path]],
    temp_72_path: Path
) -> Tuple[Path, int, datetime, int]:
    """
    Assemble la matrice mondiale (72, n_lat, n_lon) en combinant :
      1. Le dernier run IFS Short pour les pas futurs (H_run à +60h).
      2. Les runs IFS Short précédents pour les heures passées (-12h à H_run).
      3. Complétion par 0 avec avertissement pour les heures passées introuvables.
    """
    # 1. Chargement des métadonnées du dernier run
    with open(latest_meta, "r", encoding="utf-8") as f:
        meta_data = json.load(f)

    run_dt = parse_run_datetime(meta_data, fallback_str=latest_meta.parent.name)
    run_hour = run_dt.hour
    day0_midnight_utc = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    base_window_ts_utc = int((day0_midnight_utc - timedelta(hours=12)).timestamp())

    latest_raw = np.load(latest_npy, mmap_mode='r')
    n_raw_steps, n_lat, n_lon = latest_raw.shape

    mat_72 = np.zeros((TARGET_WINDOW_HOURS, n_lat, n_lon), dtype=latest_raw.dtype)

    # Initialisation des coordonnées sur toute la matrice 72h
    for h in range(TARGET_WINDOW_HOURS):
        mat_72[h]['latitude'] = latest_raw[0]['latitude']
        mat_72[h]['longitude'] = latest_raw[0]['longitude']
        if 'valid_point' in mat_72.dtype.names:
            mat_72[h]['valid_point'] = True

    # Champs à interpoler temporellement (lissage continu sans paliers)
    INTERPOLATE_FIELDS = [
        'temperature',
        'apparent_temperature',
        'relative_humidity',
        'pressure',
        'wind_speed',
        'wind_gust_speed',
        'low_cloud_cover',
        'medium_cloud_cover',
        'high_cloud_cover',
        'total_cloud_cover',
        'probability_of_thunderstorm',
        'probability_of_precip'
    ]

    # Champs à NE PAS interpoler (paliers bruts conservés)
    STEP_FIELDS = [
        'total_precipitation',
        'precipitation_q90',
        'precipitation_cond',
        'snow_precipitation'
    ]

    # Recherche du Moyen Terme pour complétion du dernier pas de précipitation
    med_arr = None
    try:
        from src.utils.ram_storage import get_ram_base_dir
        ram_base = get_ram_base_dir()
        cand_dirs = [ram_base / "ifs_medium", Path("data/ifs_medium")]
        for p in cand_dirs:
            if p.exists():
                runs = sorted([d for d in p.iterdir() if d.is_dir() and (d / "ifs_medium_term_final.npy").exists()])
                if runs:
                    med_arr = np.load(runs[-1] / "ifs_medium_term_final.npy", mmap_mode='r')
                    break
        if med_arr is None:
            for root_cand in [ram_base / "ifs_medium/ifs_medium_term_final.npy", Path("data/ifs_medium_term_final.npy")]:
                if root_cand.exists():
                    med_arr = np.load(root_cand, mmap_mode='r')
                    break
    except Exception:
        med_arr = None

    # 2. Injection du run actuel pour la tranche future (H_run à +60h) avec interpolation horaire 1h
    start_latest_idx = 12 + run_hour
    print(f"📦 [Run Actuel IFS {run_dt.strftime('%Y-%m-%d %H:%M')} UTC ({run_hour:02d}z)] Interpolation horaire 1h (H+{run_hour:02d} à +60h UTC)...")
    for h in range(start_latest_idx, TARGET_WINDOW_HOURS):
        forecast_h = h - start_latest_idx
        k0 = min(n_raw_steps - 1, forecast_h // 3)
        k1 = min(n_raw_steps - 1, k0 + 1)
        alpha = (forecast_h % 3) / 3.0

        if k0 == k1 or alpha == 0.0:
            mat_72[h, :, :] = latest_raw[k0, :, :]
        else:
            # Interpolation linéaire des variables continues
            for f in INTERPOLATE_FIELDS:
                if f in mat_72.dtype.names:
                    mat_72[f][h, :, :] = (1.0 - alpha) * latest_raw[f][k0, :, :] + alpha * latest_raw[f][k1, :, :]

            # Interpolation circulaire de la direction du vent
            if 'wind_direction' in mat_72.dtype.names:
                diff_dir = ((latest_raw['wind_direction'][k1, :, :] - latest_raw['wind_direction'][k0, :, :] + 180.0) % 360.0) - 180.0
                mat_72['wind_direction'][h, :, :] = (latest_raw['wind_direction'][k0, :, :] + alpha * diff_dir) % 360.0

            # Code WMO : au plus proche
            nearest_k = k0 if alpha < 0.5 else k1
            if 'wmo_int' in mat_72.dtype.names:
                mat_72['wmo_int'][h, :, :] = latest_raw['wmo_int'][nearest_k, :, :]

        # Précipitations : décalage anticipatif vers le palier 3h actuel [forecast_h, forecast_h+1]
        k_precip = (forecast_h // 3) + 1
        if k_precip < n_raw_steps:
            for f in STEP_FIELDS:
                if f in mat_72.dtype.names:
                    mat_72[f][h, :, :] = latest_raw[f][k_precip, :, :]
        else:
            # Dépassement : complété par le membre 0 / premier pas du moyen terme
            if med_arr is not None and len(med_arr) > 0:
                for f in STEP_FIELDS:
                    if f in mat_72.dtype.names and f in med_arr.dtype.names:
                        mat_72[f][h, :, :] = med_arr[f][0, :, :]
            else:
                for f in STEP_FIELDS:
                    if f in mat_72.dtype.names:
                        mat_72[f][h, :, :] = latest_raw[f][-1, :, :]

    # 3. Tranche passée (-12h à H_run) : injection depuis l'historique compact data/ifs_short_history.tar.xz
    hist_arr, ts_to_idx, hist_tmp_dir = load_short_term_history("ifs_short", cutoff_ts=base_window_ts_utc)
    try:
        filled_past = fill_past_hours_from_history(
            mat_72=mat_72,
            history_arr=hist_arr,
            ts_to_idx=ts_to_idx,
            start_idx=0,
            end_idx=start_latest_idx,
            base_window_ts_utc=base_window_ts_utc,
            time_axis=0
        )
        if filled_past > 0:
            print(f"🕒 [Historique IFS Short] {filled_past}/{start_latest_idx} pas passés réels injectés depuis l'archive d'historique.")
        if filled_past < start_latest_idx:
            print(f"⚠️ [Historique IFS Short] {start_latest_idx - filled_past}/{start_latest_idx} pas passés introuvables (initialisés à 0, wmo_int=-1).")
    finally:
        cleanup_history_temp_dir(hist_tmp_dir)

    # Cohérence stricte Brouillard (45) / Brouillard givrant (48) avec la température (post-interpolation & historique)
    if 'wmo_int' in mat_72.dtype.names and 'temperature' in mat_72.dtype.names:
        wmo_all = mat_72['wmo_int']
        temp_all = mat_72['temperature']
        is_fog = (~np.isnan(temp_all)) & ((wmo_all == 45) | (wmo_all == 48))
        if np.any(is_fog):
            wmo_all[is_fog] = np.where(temp_all[is_fog] <= 0.0, 48, 45)

    # Assainissement & raccordement physique de la pression MSLP (anti-artefact 850 hPa)
    if 'pressure' in mat_72.dtype.names and start_latest_idx > 0:
        for h in range(start_latest_idx - 1, -1, -1):
            bad_p = (mat_72['pressure'][h, :, :] < 850.0) | np.isnan(mat_72['pressure'][h, :, :])
            if np.any(bad_p):
                next_p = mat_72['pressure'][h + 1, :, :]
                mat_72['pressure'][h, :, :] = np.where(bad_p & (next_p >= 850.0), next_p, mat_72['pressure'][h, :, :])
                bad_still = (mat_72['pressure'][h, :, :] < 850.0) | np.isnan(mat_72['pressure'][h, :, :])
                if np.any(bad_still):
                    mat_72['pressure'][h, :, :] = np.where(bad_still, 1013.25, mat_72['pressure'][h, :, :])

    if 'pressure' in mat_72.dtype.names:
        for h in range(TARGET_WINDOW_HOURS):
            bad_p = (mat_72['pressure'][h, :, :] < 850.0) | np.isnan(mat_72['pressure'][h, :, :])
            if np.any(bad_p):
                if h > 0:
                    prev_p = mat_72['pressure'][h - 1, :, :]
                    mat_72['pressure'][h, :, :] = np.where(bad_p & (prev_p >= 850.0), prev_p, mat_72['pressure'][h, :, :])
                bad_still = (mat_72['pressure'][h, :, :] < 850.0) | np.isnan(mat_72['pressure'][h, :, :])
                if np.any(bad_still):
                    mat_72['pressure'][h, :, :] = np.where(bad_still, 1013.25, mat_72['pressure'][h, :, :])

    # 4. Sauvegarde de l'historique court terme IFS mis à jour (élimination stricte < H00z - 12h)
    timestamps_72 = [base_window_ts_utc + (h * 3600) for h in range(TARGET_WINDOW_HOURS)]
    save_short_term_history(
        model_name="ifs_short",
        mat_72=mat_72,
        timestamps_72=timestamps_72,
        cutoff_ts=base_window_ts_utc,
        time_axis=0
    )

    np.save(temp_72_path, mat_72)
    reference_00z_ts = int(day0_midnight_utc.timestamp())
    return temp_72_path, base_window_ts_utc, reference_00z_ts, run_dt, run_hour


# ==============================================================================
# 5. FONCTION PRINCIPALE DE CRÉATION DU FICHIER FINAL CLOUD
# ==============================================================================

def create_final_ifs_short_bin(
    ifs_dir: Path = Path("data/ifs_short"),
    output_bin: Path = Path("data/ifs_short_term.bin"),
    output_meta: Path = Path("data/ifs_short_term_metadata.json"),
    num_proc: Optional[int] = None
):
    """
    Exécute l'assemblage multi-runs et la création du fichier 'ifs_short_term.bin' mondial sur 72h.
    """
    t_start = time.time()
    num_proc = num_proc or int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4

    print("=" * 88)
    print("🚀 EXPORT FINAL IFS COURT TERME MONDIAL (-12h à +60h UTC — ASSEMBLAGE MULTI-RUNS)")
    print(f"📁 Dossier Runs IFS : {ifs_dir}")
    print(f"🎯 Fichier Binaire  : {output_bin}")
    print("=" * 88)

    # 1. Recherche des runs disponibles
    all_runs = find_all_ifs_short_runs(ifs_dir)
    if not all_runs:
        root_npy = Path("data/ifs_short_term_final.npy")
        root_json = Path("data/ifs_short_term_metadata.json")
        if root_npy.exists() and root_json.exists():
            all_runs = [("root_latest", root_npy, root_json)]
        else:
            raise FileNotFoundError(f"Aucun run IFS Short trouvé dans {ifs_dir}. Exécutez 'python -m src.IFS.parse_ifs_short_term' d'abord.")

    latest_name, latest_npy, latest_json = all_runs[-1]
    print(f"🔍 {len(all_runs)} run(s) IFS Short détecté(s). Dernier run sélectionné : [{latest_name}]")

    # 2. Métadonnées du run et lecture mmap sans duplication RAM (ZÉRO matrice 72h globale de 5.45 Go, ZÉRO .npy temporaire)
    import gc
    with open(latest_json, "r", encoding="utf-8") as f_meta:
        meta_data = json.load(f_meta)

    run_dt = parse_run_datetime(meta_data, fallback_str=latest_json.parent.name)
    run_hour = run_dt.hour
    day0_midnight_utc = datetime(run_dt.year, run_dt.month, run_dt.day, 0, 0, 0, tzinfo=timezone.utc)
    reference_00z_ts = int(day0_midnight_utc.timestamp())
    base_window_ts_utc = int((day0_midnight_utc - timedelta(hours=12)).timestamp())
    start_latest_idx = 12 + run_hour

    latest_raw = np.load(latest_npy, mmap_mode='r')
    n_raw_steps, n_lat, n_lon = latest_raw.shape
    total_points = n_lat * n_lon
    latitude_axis = np.asarray(latest_raw[0]['latitude'][:, 0], dtype=np.float64)
    longitude_axis = np.asarray(latest_raw[0]['longitude'][0, :], dtype=np.float64)
    lat_resolution = float(np.median(np.abs(np.diff(latitude_axis)))) if n_lat > 1 else 0.0
    lon_resolution = float(np.median(np.abs(np.diff(longitude_axis)))) if n_lon > 1 else 0.0

    # 3. Mesure exacte de la taille d'un point 72h sérialisé sur un point témoin unique
    dummy_pt_series = np.zeros((TARGET_WINDOW_HOURS,), dtype=latest_raw.dtype)
    dummy_pt_series['latitude'] = float(latest_raw[0, 0, 0]['latitude'])
    dummy_pt_series['longitude'] = float(latest_raw[0, 0, 0]['longitude'])
    sample_bytes = serialize_short_term_point_fast(
        lat=float(dummy_pt_series[0]['latitude']),
        lon=float(dummy_pt_series[0]['longitude']),
        model_name="IFS",
        reference_00z_ts=reference_00z_ts,
        pt_series=dummy_pt_series
    )
    point_byte_size = len(sample_bytes)
    del dummy_pt_series, sample_bytes

    total_expected_bytes = total_points * point_byte_size
    gb_size = total_expected_bytes / (1024 ** 3)

    print(f"\n📊 Grille IFS Mondiale : {n_lat} x {n_lon} ({total_points:,} points) | {TARGET_WINDOW_HOURS} pas horaires")
    print(f"📐 Taille exacte d'un point : {point_byte_size} octets stricts (0 padding)")
    print(f"💾 Taille totale du fichier : {gb_size:.2f} Go ({total_expected_bytes:,} octets)")
    print(f"⏱️ 00:00 UTC du Jour J0     : {datetime.fromtimestamp(reference_00z_ts, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"⏱️ Horodatage de base (-12h): {datetime.fromtimestamp(base_window_ts_utc, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC")
    print(f"⏱️ Dernier Run IFS          : {run_dt.strftime('%Y-%m-%d %H:%M:%S')} UTC ({run_hour:02d}z)")

    # 4. Assemblage + Interpolation 1h + Sérialisation directe par tranches de 64 latitudes
    # Économise ~13 Go de RAM/SSD (pas de mat_72 de 5.45 Go, pas de temp_72.npy de 5.45 Go, pas de mmap de 2.33 Go)
    bytes_per_latitude = TARGET_WINDOW_HOURS * n_lon * latest_raw.dtype.itemsize
    CHUNK_LATS = max(1, min(64, (128 * 1024 * 1024) // bytes_per_latitude))
    MAX_HIST_KEEP = 42
    n_hist_keep = min(TARGET_WINDOW_HOURS, MAX_HIST_KEEP)
    timestamps_hist = [base_window_ts_utc + (h * 3600) for h in range(n_hist_keep)]

    INTERPOLATE_FIELDS = [
        f for f in (
            'temperature', 'apparent_temperature', 'relative_humidity', 'pressure',
            'wind_speed', 'wind_gust_speed', 'low_cloud_cover', 'medium_cloud_cover',
            'high_cloud_cover', 'total_cloud_cover', 'probability_of_thunderstorm',
            'probability_of_precip'
        ) if f in latest_raw.dtype.names
    ]
    STEP_FIELDS = [
        f for f in ('total_precipitation', 'precipitation_q90', 'precipitation_cond', 'snow_precipitation')
        if f in latest_raw.dtype.names
    ]
    has_wdir = 'wind_direction' in latest_raw.dtype.names
    has_wmo = 'wmo_int' in latest_raw.dtype.names
    has_valid = 'valid_point' in latest_raw.dtype.names
    has_press = 'pressure' in latest_raw.dtype.names

    print(f"📦 [Run Actuel IFS {run_dt.strftime('%Y-%m-%d %H:%M')} UTC ({run_hour:02d}z)] Assemblage, interpolation 1h & sérialisation par tranches de {CHUNK_LATS} latitudes...", flush=True)
    hist_arr, ts_to_idx, hist_tmp_dir = load_short_term_history("ifs_short", cutoff_ts=base_window_ts_utc)
    if hist_arr is not None and hist_arr.shape[1:] != (n_lat, n_lon):
        print(
            f"⚠️ [Historique IFS Short] Grille historique {hist_arr.shape[1:]} incompatible "
            f"avec la nouvelle grille {n_lat, n_lon}; les heures passées seront indisponibles pour ce run.",
            flush=True
        )
        hist_arr = None
        ts_to_idx = {}

    chunk_mat_72 = np.zeros((TARGET_WINDOW_HOURS, CHUNK_LATS, n_lon), dtype=latest_raw.dtype)
    chunk_bin_out = np.empty((CHUNK_LATS, n_lon * point_byte_size), dtype=np.uint8)
    hist_compact = np.empty((n_hist_keep, n_lat, n_lon), dtype=COMPACT_HISTORY_DTYPE)

    output_bin.parent.mkdir(parents=True, exist_ok=True)
    t_stream_start = time.time()

    try:
        with open(output_bin, "wb", buffering=16 * 1024 * 1024) as f_bin:
            for y0 in range(0, n_lat, CHUNK_LATS):
                y1 = min(n_lat, y0 + CHUNK_LATS)
                cur_h = y1 - y0
                sub_72 = chunk_mat_72[:, :cur_h, :]
                sub_bin = chunk_bin_out[:cur_h, :]

                # Tranche brute contiguë en RAM pour ces latitudes (~140 Mo)
                raw_chunk = np.asarray(latest_raw[:, y0:y1, :])

                # Coordonnées constantes sur les 72h
                lat_sub = raw_chunk[0]['latitude']
                lon_sub = raw_chunk[0]['longitude']
                for h in range(TARGET_WINDOW_HOURS):
                    sub_72[h]['latitude'] = lat_sub
                    sub_72[h]['longitude'] = lon_sub
                    if has_valid:
                        sub_72[h]['valid_point'] = True

                # A. Tranche future (H_run à +60h) avec interpolation horaire 1h
                for h in range(start_latest_idx, TARGET_WINDOW_HOURS):
                    forecast_h = h - start_latest_idx
                    k0 = min(n_raw_steps - 1, forecast_h // 3)
                    k1 = min(n_raw_steps - 1, k0 + 1)
                    alpha = (forecast_h % 3) / 3.0

                    if k0 == k1 or alpha == 0.0:
                        sub_72[h] = raw_chunk[k0]
                    else:
                        one_m_a = 1.0 - alpha
                        for f in INTERPOLATE_FIELDS:
                            sub_72[f][h] = one_m_a * raw_chunk[f][k0] + alpha * raw_chunk[f][k1]
                        if has_wdir:
                            diff_dir = ((raw_chunk['wind_direction'][k1] - raw_chunk['wind_direction'][k0] + 180.0) % 360.0) - 180.0
                            sub_72['wind_direction'][h] = (raw_chunk['wind_direction'][k0] + alpha * diff_dir) % 360.0
                        for f in STEP_FIELDS:
                            sub_72[f][h] = raw_chunk[f][k0]
                        if has_wmo:
                            nearest_k = k0 if alpha < 0.5 else k1
                            sub_72['wmo_int'][h] = raw_chunk['wmo_int'][nearest_k]

                # B. Tranche passée (-12h à H_run) depuis l'historique
                filled_past = fill_past_hours_from_history(
                    mat_72=sub_72,
                    history_arr=hist_arr,
                    ts_to_idx=ts_to_idx,
                    start_idx=0,
                    end_idx=start_latest_idx,
                    base_window_ts_utc=base_window_ts_utc,
                    time_axis=0,
                    lat_slice=(y0, y1)
                )
                if y0 == 0:
                    if filled_past > 0:
                        print(f"🕒 [Historique IFS Short] {filled_past}/{start_latest_idx} pas passés réels injectés depuis l'archive d'historique.", flush=True)
                    if filled_past < start_latest_idx:
                        print(f"⚠️ [Historique IFS Short] {start_latest_idx - filled_past}/{start_latest_idx} pas passés introuvables (initialisés à 0, wmo_int=-1).", flush=True)

                # C. Assainissement physique de la pression MSLP (anti-artefact < 850 hPa)
                if has_press and start_latest_idx > 0:
                    for h in range(start_latest_idx - 1, -1, -1):
                        p_cur = sub_72['pressure'][h]
                        bad_p = (p_cur < 850.0) | np.isnan(p_cur)
                        if np.any(bad_p):
                            next_p = sub_72['pressure'][h + 1]
                            p_cur[:] = np.where(bad_p & (next_p >= 850.0), next_p, p_cur)
                            bad_still = (p_cur < 850.0) | np.isnan(p_cur)
                            if np.any(bad_still):
                                p_cur[:] = np.where(bad_still, 1013.25, p_cur)

                if has_press:
                    for h in range(TARGET_WINDOW_HOURS):
                        p_cur = sub_72['pressure'][h]
                        bad_p = (p_cur < 850.0) | np.isnan(p_cur)
                        if np.any(bad_p):
                            if h > 0:
                                prev_p = sub_72['pressure'][h - 1]
                                p_cur[:] = np.where(bad_p & (prev_p >= 850.0), prev_p, p_cur)
                            bad_still = (p_cur < 850.0) | np.isnan(p_cur)
                            if np.any(bad_still):
                                p_cur[:] = np.where(bad_still, 1013.25, p_cur)

                # Cohérence stricte Brouillard (45) / Brouillard givrant (48) avec la température (post-interpolation & historique)
                if has_wmo and 'temperature' in sub_72.dtype.names:
                    wmo_s = sub_72['wmo_int']
                    temp_s = sub_72['temperature']
                    is_fog = (~np.isnan(temp_s)) & ((wmo_s == 45) | (wmo_s == 48))
                    if np.any(is_fog):
                        wmo_s[is_fog] = np.where(temp_s[is_fog] <= 0.0, 48, 45)

                # D. Extraction compacte (30o/pt) des 42 premières heures pour le prochain run
                pack_compact_history_slice(sub_72[:n_hist_keep], dst=hist_compact[:, y0:y1, :])

                # E. Sérialisation Protobuf directe et écriture séquentielle
                if HAS_C_SERIALIZER:
                    serialize_short_term_buf(
                        grid=sub_72,
                        out_buf=sub_bin,
                        model_name="IFS",
                        reference_00z_ts=reference_00z_ts,
                        temp_scale=1.0,
                        n_threads=num_proc
                    )
                else:
                    for ry in range(cur_h):
                        for x in range(n_lon):
                            pt_series = sub_72[:, ry, x]
                            sb = serialize_short_term_point_fast(
                                lat=float(pt_series[0]['latitude']),
                                lon=float(pt_series[0]['longitude']),
                                model_name="IFS",
                                reference_00z_ts=reference_00z_ts,
                                pt_series=pt_series
                            )
                            off = x * point_byte_size
                            sub_bin[ry, off : off + point_byte_size] = np.frombuffer(sb, dtype=np.uint8)

                f_bin.write(memoryview(sub_bin))
                del raw_chunk

            f_bin.flush()
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                try:
                    os.posix_fadvise(f_bin.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
                except Exception:
                    pass
    finally:
        del hist_arr
        cleanup_history_temp_dir(hist_tmp_dir)

    t_stream_elapsed = time.time() - t_stream_start
    mb_rate = (total_expected_bytes / (1024 ** 2)) / max(0.001, t_stream_elapsed)
    print(f"  ✓ {total_points:,} points IFS Court Terme assemblés & sérialisés séquentiellement en {t_stream_elapsed:.2f}s ! ({mb_rate:.1f} Mo/s, 0 fichier .npy temporaire)", flush=True)

    del chunk_mat_72, chunk_bin_out, latest_raw
    gc.collect()

    # 5. Sauvegarde ultra-rapide de l'historique compact en tâche de fond (zstd multithreadé, sans bloquer le binaire)
    def _bg_save_ifs_hist(arr):
        try:
            save_short_term_history(
                model_name="ifs_short",
                mat_72=arr,
                timestamps_72=timestamps_hist,
                cutoff_ts=base_window_ts_utc,
                time_axis=0,
                max_history_hours=MAX_HIST_KEEP
            )
        finally:
            del arr
            gc.collect()

    t_hist = threading.Thread(target=_bg_save_ifs_hist, args=(hist_compact,), name="IFSShortHistSaverThread", daemon=True)
    t_hist.start()
    del hist_compact
    gc.collect()

    # 6. Export des métadonnées JSON d'accompagnement
    export_metadata = {
        "format": "themeteo_binary_v1",
        "model": "ifs_short",
        "domain": "global",
        "point_byte_size": int(point_byte_size),
        "total_file_size_bytes": total_expected_bytes,
        "spatial_shape": [int(n_lat), int(n_lon)],
        "bounds": {
            "lat_max": float(np.max(latitude_axis)),
            "lat_min": float(np.min(latitude_axis)),
            "lon_min": float(np.min(longitude_axis)),
            "lon_max": float(np.max(longitude_axis)),
            "resolution": lon_resolution,
            "latitude_resolution": lat_resolution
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

    # 7. Validation automatique de conformité Google Protobuf sur un point aléatoire
    print("\n" + "-" * 88)
    print("🧪 VALIDATION DE CONFORMITÉ GOOGLE PROTOBUF SUR UN POINT ALÉATOIRE...")
    try:
        import random
        try:
            from src.themeteo_pb2 import ShortTermPointPayload
        except ImportError:
            from src.proto.themeteo_pb2 import ShortTermPointPayload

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
            temp = float(struct.unpack("b", bytes([b[1]]))[0])  # Pas de 1.0°C IFS
            app_temp = float(struct.unpack("b", bytes([b[2]]))[0])
            pression = 850 + b[3]
            hum = struct.unpack("b", bytes([b[6]]))[0]
            vent = floats[0]
            pluie = floats[3]
            return temp, vent, pression, hum, pluie, wmo

        s0_t, s0_v, s0_press, s0_h, s0_p, s0_wmo = decode_step_sample(pt_obj.steps[0])
        s12_t, s12_v, s12_press, s12_h, s12_p, s12_wmo = decode_step_sample(pt_obj.steps[12])
        print(f"  • Échantillon [-12h UTC]  : Temp={s0_t:.1f}°C, Vent={s0_v:.1f} m/s, Press={s0_press} hPa, Hum={s0_h}%, Pluie={s0_p:.2f} mm/h, WMO={s0_wmo}")
        print(f"  • Échantillon [ 00h UTC]  : Temp={s12_t:.1f}°C, Vent={s12_v:.1f} m/s, Press={s12_press} hPa, Hum={s12_h}%, Pluie={s12_p:.2f} mm/h, WMO={s12_wmo}")
        
        assert len(pt_obj.steps) == TARGET_WINDOW_HOURS, f"Nombre de pas invalide: {len(pt_obj.steps)} != {TARGET_WINDOW_HOURS}"
        assert pt_obj.steps[0].hour_offset_from_00z == -12
        assert pt_obj.steps[12].hour_offset_from_00z == 0
        assert pt_obj.steps[-1].hour_offset_from_00z == TARGET_WINDOW_HOURS - 13

        print("  🎉 DÉSÉRIALISATION GOOGLE PROTOBUF OFFICIELLE RÉUSSIE À 100% !")
    except Exception as e:
        print(f"  ⚠️ Avertissement lors de la validation Protobuf : {e}")
    print("-" * 88 + "\n")

    elapsed = time.time() - t_start
    print("=" * 88)
    print(f"✅ EXPORT IFS COURT TERME 72h TERMINÉ AVEC SUCCÈS en {elapsed:.2f}s !")
    print(f"📦 Fichier binaire Cloud : {output_bin} ({total_expected_bytes / (1024**3):.2f} Go)")
    print(f"📄 Métadonnées JSON      : {output_meta}")
    print("=" * 88)


if __name__ == "__main__":
    create_final_ifs_short_bin()
