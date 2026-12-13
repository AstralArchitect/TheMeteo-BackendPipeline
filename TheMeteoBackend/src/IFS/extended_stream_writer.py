#!/usr/bin/env python3
"""
ExtendedStreamWriter : Écriture directe en streaming dans 'global_extended_forecast.bin'.

Élimine totalement la matrice intermédiaire 'ifs_medium_term_final.npy' (3.64 Go),
supprimant 100% des écritures/lectures disques ou tmpfs associées.

Architecture :
  • Pré-allocation du conteneur mondial 'global_extended_forecast.bin' dès l'arrivée du premier pas IFS.
  • Écriture vectorisée instantanée des en-têtes (16 octets par point pour 1 038 240 points).
  • Injection directe de chaque pas Moyen Terme (44 ou 45 octets) à son offset fixe dans le fichier
    via un kernel Numba multithreadé ultra-rapide (~0.02s par pas).
  • Maintien de seulement 2 pas pivots en RAM (136 Mo) pour l'interpolation 3h (H+144..H+204).
  • Injection ultérieure de la section AIFS Long Terme (J+8 à J+14) aux offsets réservés sans conflit.
"""

import os
import sys
import struct
import time
import threading
import numpy as np

try:
    from src.utils.rounding import round_half_up, round_half_up_int
except ImportError:
    from utils.rounding import round_half_up, round_half_up_int
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional, List, Tuple, Dict, Any, Union

project_root = Path(__file__).resolve().parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

try:
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False

# Constantes de la grille mondiale 0.25°
N_LAT_IFS = 721
N_LON_IFS = 1440
TOTAL_POINTS = N_LAT_IFS * N_LON_IFS  # 1 038 240
HEADER_SIZE = 16  # 0x0D + lat_f32 (4) + 0x15 + lon_f32 (4) + 0x18 + ts_varint (5)

# Tailles des sections Protobuf (fixes et déterministes)
AIFS_DAY_SIZE = 406   # Taille exacte d'un jour AIFS (3 scénarios x 131o + en-tête jour 13o)
AIFS_TOTAL_DAYS = 7
AIFS_TOTAL_SIZE = AIFS_DAY_SIZE * AIFS_TOTAL_DAYS  # 2 842 octets


def encode_zigzag32(n: int) -> int:
    """Encode un entier signé sint32 selon la formule ZigZag Protobuf: (n << 1) ^ (n >> 31)."""
    return ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF


def encode_varint_bytes(value: int) -> bytes:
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


# ==============================================================================
# KERNELS NUMBA ACCÉLÉRÉS POUR L'INJECTION VECTORISÉE DIRECTE
# ==============================================================================

if HAS_NUMBA:
    @nb.njit(parallel=True, fastmath=True)
    def _inject_medium_step_kernel(
        mmap_buf,
        total_pts: int,
        pt_size: int,
        step_rel_offset: int,
        prefix_arr,
        prefix_len: int,
        floats_raw,
        sep_arr,
        bytes_raw
    ):
        """Injecte vectoriellement un pas Moyen Terme dans 1 038 240 points en parallèle."""
        for i in nb.prange(total_pts):
            base = i * pt_size + step_rel_offset
            for b in range(prefix_len):
                mmap_buf[base + b] = prefix_arr[b]
            off = base + prefix_len
            for b in range(18):
                mmap_buf[off + b] = floats_raw[i, b]
            off += 18
            mmap_buf[off] = sep_arr[0]
            mmap_buf[off + 1] = sep_arr[1]
            off += 2
            for b in range(18):
                mmap_buf[off + b] = bytes_raw[i, b]

    @nb.njit(parallel=True, fastmath=True)
    def _inject_headers_kernel(
        mmap_buf,
        total_pts: int,
        pt_size: int,
        lat_bytes_arr,
        lon_bytes_arr,
        ts_bytes_arr
    ):
        """Initialise l'en-tête (Tag 1 lat, Tag 2 lon, Tag 3 timestamp_00z) de chaque point."""
        for i in nb.prange(total_pts):
            base = i * pt_size
            mmap_buf[base] = 0x0D
            for b in range(4):
                mmap_buf[base + 1 + b] = lat_bytes_arr[i, b]
            mmap_buf[base + 5] = 0x15
            for b in range(4):
                mmap_buf[base + 6 + b] = lon_bytes_arr[i, b]
            mmap_buf[base + 10] = 0x18
            for b in range(5):
                mmap_buf[base + 11 + b] = ts_bytes_arr[b]

    @nb.njit(parallel=True, fastmath=True)
    def _inject_medium_daily_precip_kernel(
        med_ram_buf,
        total_pts: int,
        med_pt_size: int,
        rel_offset: int,
        daily_raw
    ):
        """Injecte les 30 octets Protobuf (Tag 6 + 7 floats32) des cumuls quotidiens médians dans chaque point."""
        for i in nb.prange(total_pts):
            base = i * med_pt_size + rel_offset
            med_ram_buf[base] = 0x32
            med_ram_buf[base + 1] = 0x1C
            for b in range(28):
                med_ram_buf[base + 2 + b] = daily_raw[i, b]

    @nb.njit(parallel=True, fastmath=True)
    def _init_medium_daily_precip_kernel(
        med_ram_buf,
        total_pts: int,
        med_pt_size: int,
        rel_offset: int
    ):
        """Initialise à 0 les 30 octets Protobuf (Tag 6 + 7 floats32 = 0.0) de chaque point."""
        for i in nb.prange(total_pts):
            base = i * med_pt_size + rel_offset
            med_ram_buf[base] = 0x32
            med_ram_buf[base + 1] = 0x1C
            for b in range(28):
                med_ram_buf[base + 2 + b] = 0

    @nb.njit(parallel=True, fastmath=True)
    def _inject_aifs_lat_day_kernel(
        mmap_buf,
        y: int,
        nx: int,
        pt_size: int,
        aifs_day_rel_offset: int,
        day_prefix_arr,
        is_entire_u8,
        probs_raw,
        valid_u8,
        floats_f16_raw,
        bytes_i8_raw,
        precip_sum_raw
    ):
        """Injecte les 406 octets du jour AIFS pour les 1440 points d'une latitude y en parallèle."""
        y_base_idx = y * nx
        for x in nb.prange(nx):
            pt_idx = y_base_idx + x
            dest = pt_idx * pt_size + aifs_day_rel_offset

            # 11 octets fixes du jour (Tag 5 + len 403 + Tag 1 day_num + Tag 2 day_ts_utc)
            for b in range(11):
                mmap_buf[dest + b] = day_prefix_arr[b]

            # Tag 3: is_entire_day (2 octets)
            mmap_buf[dest + 11] = 0x18
            mmap_buf[dest + 12] = is_entire_u8[x]

            # 3 scénarios de 131 octets chacun (393 octets)
            for sc in range(3):
                sc_off = dest + 13 + sc * 131
                # Tag 4 + len 128 (0x80, 0x01)
                mmap_buf[sc_off] = 0x22
                mmap_buf[sc_off + 1] = 0x80
                mmap_buf[sc_off + 2] = 0x01

                # Tag 1: probability (float32, 5 octets)
                mmap_buf[sc_off + 3] = 0x0D
                for b in range(4):
                    mmap_buf[sc_off + 4 + b] = probs_raw[x, sc, b]

                # Tag 2: is_valid (bool, 2 octets)
                mmap_buf[sc_off + 8] = 0x10
                mmap_buf[sc_off + 9] = valid_u8[x, sc]

                # Tag 3: packed_floats_f16 (64 octets + 2 octets tag/len = 66 octets)
                mmap_buf[sc_off + 10] = 0x1A
                mmap_buf[sc_off + 11] = 0x40
                for b in range(64):
                    mmap_buf[sc_off + 12 + b] = floats_f16_raw[x, sc, b]

                # Tag 4: packed_bytes_i8 (48 octets + 2 octets tag/len = 50 octets)
                mmap_buf[sc_off + 76] = 0x22
                mmap_buf[sc_off + 77] = 0x30
                for b in range(48):
                    mmap_buf[sc_off + 78 + b] = bytes_i8_raw[x, sc, b]

                # Tag 5: precipitation_sum (float32, 5 octets: 1 byte tag 0x2D + 4 bytes float32)
                mmap_buf[sc_off + 126] = 0x2D
                for b in range(4):
                    mmap_buf[sc_off + 127 + b] = precip_sum_raw[x, sc, b]
else:
    def _inject_medium_step_kernel(
        mmap_buf,
        total_pts: int,
        pt_size: int,
        step_rel_offset: int,
        prefix_arr,
        prefix_len: int,
        floats_raw,
        sep_arr,
        bytes_raw
    ):
        p_bytes = bytes(prefix_arr[:prefix_len])
        s_bytes = bytes(sep_arr)
        for i in range(total_pts):
            base = i * pt_size + step_rel_offset
            mmap_buf[base : base + prefix_len] = p_bytes
            off = base + prefix_len
            mmap_buf[off : off + 18] = floats_raw[i]
            off += 18
            mmap_buf[off : off + 2] = s_bytes
            off += 2
            mmap_buf[off : off + 18] = bytes_raw[i]

    def _inject_headers_kernel(
        mmap_buf,
        total_pts: int,
        pt_size: int,
        lat_bytes_arr,
        lon_bytes_arr,
        ts_bytes_arr
    ):
        ts_b = bytes(ts_bytes_arr)
        for i in range(total_pts):
            base = i * pt_size
            mmap_buf[base] = 0x0D
            mmap_buf[base + 1 : base + 5] = lat_bytes_arr[i]
            mmap_buf[base + 5] = 0x15
            mmap_buf[base + 6 : base + 10] = lon_bytes_arr[i]
            mmap_buf[base + 10] = 0x18
            mmap_buf[base + 11 : base + 16] = ts_b

    def _inject_medium_daily_precip_kernel(
        med_ram_buf,
        total_pts: int,
        med_pt_size: int,
        rel_offset: int,
        daily_raw
    ):
        for i in range(total_pts):
            base = i * med_pt_size + rel_offset
            med_ram_buf[base] = 0x32
            med_ram_buf[base + 1] = 0x1C
            med_ram_buf[base + 2 : base + 30] = daily_raw[i]

    def _init_medium_daily_precip_kernel(
        med_ram_buf,
        total_pts: int,
        med_pt_size: int,
        rel_offset: int
    ):
        for i in range(total_pts):
            base = i * med_pt_size + rel_offset
            med_ram_buf[base] = 0x32
            med_ram_buf[base + 1] = 0x1C
            for b in range(28):
                med_ram_buf[base + 2 + b] = 0

    def _inject_aifs_lat_day_kernel(
        mmap_buf,
        y: int,
        nx: int,
        pt_size: int,
        aifs_day_rel_offset: int,
        day_prefix_arr,
        is_entire_u8,
        probs_raw,
        valid_u8,
        floats_f16_raw,
        bytes_i8_raw,
        precip_sum_raw
    ):
        y_base_idx = y * nx
        for x in range(nx):
            pt_idx = y_base_idx + x
            dest = pt_idx * pt_size + aifs_day_rel_offset
            mmap_buf[dest : dest + 11] = day_prefix_arr[:11]
            mmap_buf[dest + 11] = 0x18
            mmap_buf[dest + 12] = is_entire_u8[x]
            for sc in range(3):
                sc_off = dest + 13 + sc * 131
                mmap_buf[sc_off] = 0x22
                mmap_buf[sc_off + 1] = 0x80
                mmap_buf[sc_off + 2] = 0x01
                mmap_buf[sc_off + 3] = 0x0D
                mmap_buf[sc_off + 4 : sc_off + 8] = probs_raw[x, sc]
                mmap_buf[sc_off + 8] = 0x10
                mmap_buf[sc_off + 9] = valid_u8[x, sc]
                mmap_buf[sc_off + 10] = 0x1A
                mmap_buf[sc_off + 11] = 0x40
                mmap_buf[sc_off + 12 : sc_off + 76] = floats_f16_raw[x, sc]
                mmap_buf[sc_off + 76] = 0x22
                mmap_buf[sc_off + 77] = 0x30
                mmap_buf[sc_off + 78 : sc_off + 126] = bytes_i8_raw[x, sc]
                mmap_buf[sc_off + 126] = 0x2D
                mmap_buf[sc_off + 127 : sc_off + 131] = precip_sum_raw[x, sc]


# ==============================================================================
# CLASSE PRINCIPALE : EXTENDED STREAM WRITER
# ==============================================================================

_BIN_INIT_LOCK = threading.Lock()


def _drop_os_page_cache(fd: int, offset: int = 0, length: int = 0):
    """Libère immédiatement le cache de pages OS (Linux/WSL) pour éviter toute éviction de la RAM Python vers le Swap."""
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        try:
            os.posix_fadvise(fd, offset, length, os.POSIX_FADV_DONTNEED)
        except Exception:
            pass


def ensure_extended_bin_file_initialized(
    output_bin_path: Union[str, Path],
    reference_00z_ts: int,
    point_byte_size: int = 5443
) -> Path:
    """
    Vérifie que 'global_extended_forecast.bin' existe à la bonne taille avec ses en-têtes initialisés.
    Si absent (ex: exécution standalone d'AIFS sans IFS Moyen Terme), l'initialise séquentiellement
    par blocs de 16 Mo sans jamais créer de mmap de 5.95 Go en RAM.
    """
    output_bin_path = Path(output_bin_path)
    total_file_size = TOTAL_POINTS * point_byte_size

    with _BIN_INIT_LOCK:
        output_bin_path.parent.mkdir(parents=True, exist_ok=True)
        already_valid = False
        if output_bin_path.exists() and output_bin_path.stat().st_size == total_file_size:
            try:
                with open(output_bin_path, "rb") as f_chk:
                    first_b = f_chk.read(1)
                    already_valid = (first_b == b"\x0d")
            except Exception:
                already_valid = False

        if already_valid:
            return output_bin_path

        gb_size = total_file_size / (1024 ** 3)
        print(f"📦 [StreamWriter] Initialisation séquentielle du conteneur '{output_bin_path.name}' ({gb_size:.2f} Go, {point_byte_size}o/pt)...", flush=True)

        lats = np.linspace(90.0, -90.0, N_LAT_IFS, dtype=np.float32)
        lons = np.linspace(-180.0, 179.75, N_LON_IFS, dtype=np.float32)
        ts_varint = encode_varint_bytes(int(reference_00z_ts))
        if len(ts_varint) < 5:
            ts_varint = ts_varint + bytes(5 - len(ts_varint))
        ts_bytes_arr = np.frombuffer(ts_varint[:5], dtype=np.uint8)
        lon_bytes_row = lons.view(np.uint8).reshape((N_LON_IFS, 4))

        batch_lats = 2
        chunk_buf = np.zeros((batch_lats * N_LON_IFS, point_byte_size), dtype=np.uint8)
        chunk_1d = chunk_buf.ravel()

        with open(output_bin_path, "wb", buffering=16 * 1024 * 1024) as f_out:
            for y0 in range(0, N_LAT_IFS, batch_lats):
                y1 = min(N_LAT_IFS, y0 + batch_lats)
                cur_lats = y1 - y0
                cur_pts = cur_lats * N_LON_IFS
                if cur_lats < batch_lats:
                    sub_buf = np.zeros((cur_pts, point_byte_size), dtype=np.uint8)
                    sub_1d = sub_buf.ravel()
                else:
                    chunk_buf.fill(0)
                    sub_buf = chunk_buf
                    sub_1d = chunk_1d

                grid_lat, _ = np.meshgrid(lats[y0:y1], lons, indexing='ij')
                lat_b = grid_lat.ravel().view(np.uint8).reshape((cur_pts, 4))
                lon_b = np.tile(lon_bytes_row, (cur_lats, 1))
                _inject_headers_kernel(sub_1d, cur_pts, point_byte_size, lat_b, lon_b, ts_bytes_arr)
                _init_medium_daily_precip_kernel(sub_1d, cur_pts, point_byte_size, 2571)
                f_out.write(memoryview(sub_buf))

            f_out.flush()
            _drop_os_page_cache(f_out.fileno())

        print("  ✓ En-têtes (lat, lon, ts) des 1 038 240 points initialisés séquentiellement (0 mmap) !", flush=True)
        return output_bin_path


def open_or_init_extended_bin_mmap(
    output_bin_path: Union[str, Path],
    reference_00z_ts: int,
    point_byte_size: int = 5443
) -> np.memmap:
    """
    Ouvre (ou pré-alloue et initialise les en-têtes si absent) le fichier binaire étendu
    en mode mémoire partagée (mmap 'r+'). Conservé pour compatibilité tests unitaires.
    """
    output_bin_path = ensure_extended_bin_file_initialized(
        output_bin_path=output_bin_path,
        reference_00z_ts=reference_00z_ts,
        point_byte_size=point_byte_size
    )
    total_file_size = TOTAL_POINTS * point_byte_size
    return np.memmap(
        str(output_bin_path),
        dtype=np.uint8,
        mode='r+',
        shape=(total_file_size,)
    )


def inject_aifs_lat_day_into_file(
    bin_fp,
    row_bin_buf: np.ndarray,
    y: int,
    d_idx: int,
    day_num: int,
    day_ts_utc: int,
    is_entire_u8: np.ndarray,
    probs_f32: np.ndarray,
    valid_u8: np.ndarray,
    floats_f32: np.ndarray,
    bytes_i8_u8: np.ndarray,
    precip_sum_f32: np.ndarray,
    point_byte_size: int = 5443,
    aifs_rel_offset: int = 2601
):
    """
    Injecte directement les 406 octets Protobuf des 1440 points d'une latitude y
    pour le jour d_idx (J+8..J+14) par lecture/modification/écriture séquentielle de la ligne,
    sans mmap global de 6.05 Go ni fichier .npy intermédiaire.
    """
    row_byte_len = N_LON_IFS * int(point_byte_size)
    row_file_offset = int(y) * row_byte_len

    bin_fp.seek(row_file_offset)
    n_read = bin_fp.readinto(row_bin_buf)
    if n_read != row_byte_len:
        raise IOError(f"Lecture incomplète de la latitude {y} dans le binaire étendu ({n_read}/{row_byte_len} octets).")

    inject_aifs_lat_day_into_mmap(
        mmap_buf=row_bin_buf,
        y=0,
        d_idx=d_idx,
        day_num=day_num,
        day_ts_utc=day_ts_utc,
        is_entire_u8=is_entire_u8,
        probs_f32=probs_f32,
        valid_u8=valid_u8,
        floats_f32=floats_f32,
        bytes_i8_u8=bytes_i8_u8,
        precip_sum_f32=precip_sum_f32,
        point_byte_size=point_byte_size,
        aifs_rel_offset=aifs_rel_offset
    )

    bin_fp.seek(row_file_offset)
    bin_fp.write(memoryview(row_bin_buf))


def inject_aifs_lat_day_into_mmap(
    mmap_buf: np.ndarray,
    y: int,
    d_idx: int,
    day_num: int,
    day_ts_utc: int,
    is_entire_u8: np.ndarray,
    probs_f32: np.ndarray,
    valid_u8: np.ndarray,
    floats_f32: np.ndarray,
    bytes_i8_u8: np.ndarray,
    precip_sum_f32: np.ndarray,
    point_byte_size: int = 5443,
    aifs_rel_offset: int = 2601
):
    """
    Injecte directement les 406 octets Protobuf de chaque point (y, x) d'une latitude y
    pour le jour d_idx (J+8..J+14) à son offset exact dans 'global_extended_forecast.bin'.
    Aucun fichier .npy intermédiaire n'est utilisé.
    """
    ts_varint = encode_varint_bytes(int(day_ts_utc))
    if len(ts_varint) < 5:
        ts_varint = ts_varint + bytes(5 - len(ts_varint))

    # 11 octets fixes du jour : 0x2A, 0x93, 0x03 (Tag 5 + len 403) + 0x08, day_num (Tag 1) + 0x10 + 5B varint (Tag 2)
    day_prefix = bytes([0x2A, 0x93, 0x03, 0x08, day_num & 0x7F, 0x10]) + ts_varint[:5]
    day_prefix_arr = np.frombuffer(day_prefix, dtype=np.uint8)

    probs_raw = np.ascontiguousarray(probs_f32, dtype='<f4').view(np.uint8).reshape((N_LON_IFS, 3, 4))
    floats_f16_raw = np.ascontiguousarray(floats_f32, dtype='<e').view(np.uint8).reshape((N_LON_IFS, 3, 64))
    precip_sum_raw = np.ascontiguousarray(precip_sum_f32, dtype='<f4').view(np.uint8).reshape((N_LON_IFS, 3, 4))
    aifs_day_rel_offset = aifs_rel_offset + d_idx * AIFS_DAY_SIZE

    _inject_aifs_lat_day_kernel(
        mmap_buf,
        int(y),
        N_LON_IFS,
        int(point_byte_size),
        int(aifs_day_rel_offset),
        day_prefix_arr,
        is_entire_u8,
        probs_raw,
        valid_u8,
        floats_f16_raw,
        bytes_i8_u8,
        precip_sum_raw
    )

def _process_aifs_chunk_worker(args: Tuple) -> int:
    """Worker multiprocessing pour injecter AIFS en parallèle par tranches de latitudes."""
    y_start, y_end, aifs_npy_path, bin_path, ref_ts, run_hour, pt_size, aifs_rel_offset = args
    from src.IFS.create_final_extended import serialize_daily_forecast_fast

    aifs_arr = np.load(aifs_npy_path, mmap_mode='r')
    n_days, ny, nx, _ = aifs_arr.shape

    with open(bin_path, "r+b") as f:
        for y in range(y_start, y_end):
            row_aifs = aifs_arr[:, y, :, :]
            for x in range(nx):
                pt_idx = y * nx + x
                lon = -180.0 + x * 0.25
                shift = max(-2, min(2, round_half_up_int(lon / 90.0)))
                dest_base = pt_idx * pt_size + aifs_rel_offset

                day_parts = []
                for d_idx in range(n_days):
                    day_num = 8 + d_idx
                    day_ts = ref_ts + (day_num * 86400)
                    max_step = (day_num * 24 + 18 - 6 * shift) - run_hour
                    is_entire = bool(max_step <= 360)

                    day_parts.append(serialize_daily_forecast_fast(
                        day_num=day_num,
                        day_ts_utc=day_ts,
                        is_entire_day=is_entire,
                        scenarios_arr=row_aifs[d_idx, x]
                    ))

                f.seek(dest_base)
                f.write(b"".join(day_parts))

    return (y_end - y_start) * nx


class ExtendedStreamWriter:
    """
    Gestionnaire d'écriture directe en streaming dans 'global_extended_forecast.bin'.
    Permet d'injecter chaque pas moyen terme dès son décodage sans jamais allouer
    de matrice intermédiaire sur le filesystem.
    """

    def __init__(
        self,
        output_bin_path: Union[str, Path],
        reference_00z_ts: int,
        run_hour: int,
        target_medium_steps: List[int],
        has_aifs: bool = True
    ):
        self.output_bin_path = Path(output_bin_path)
        self.reference_00z_ts = int(reference_00z_ts)
        self.run_hour = int(run_hour)
        self.target_medium_steps = list(target_medium_steps)
        self.n_steps = len(self.target_medium_steps)
        self.has_aifs = bool(has_aifs)

        # 1. Calcul des offsets et tailles de chaque pas Moyen Terme
        self.hour_offsets = [s + self.run_hour for s in self.target_medium_steps]
        self.step_lengths: List[int] = []
        self.step_rel_offsets: List[int] = []
        self.step_prefixes: List[bytes] = []

        curr_rel = HEADER_SIZE
        sep = bytes([0x1A, 0x12])
        self.sep_arr = np.array([0x1A, 0x12], dtype=np.uint8)

        for h_off in self.hour_offsets:
            zz = encode_zigzag32(h_off)
            if zz < 128:
                # 44 octets: Tag 4 (2o), Tag 1 sint32 (2o), Tag 2 floats (2o), floats (18o), Tag 3 (2o), bytes (18o)
                prefix = bytes([0x22, 0x2A, 0x08, zz & 0x7F, 0x12, 0x12])
                step_len = 44
            else:
                # 45 octets: Tag 4 (2o), Tag 1 sint32 (3o), Tag 2 floats (2o), floats (18o), Tag 3 (2o), bytes (18o)
                prefix = bytes([0x22, 0x2B, 0x08, (zz & 0x7F) | 0x80, (zz >> 7) & 0x7F, 0x12, 0x12])
                step_len = 45

            self.step_prefixes.append(prefix)
            self.step_lengths.append(step_len)
            self.step_rel_offsets.append(curr_rel)
            curr_rel += step_len

        self.medium_steps_size = curr_rel  # Header + 57 pas = 2 571 octets
        self.medium_daily_precip_size = 30  # Tag 6: 0x32, len 0x1C (28 octets = 7 x float32)
        self.medium_total_size = self.medium_steps_size + self.medium_daily_precip_size  # 2 601 octets
        self.aifs_rel_offset = self.medium_total_size

        if self.has_aifs:
            self.point_byte_size = self.medium_total_size + AIFS_TOTAL_SIZE  # 2 601 + 2 842 = 5 443 octets
        else:
            self.point_byte_size = self.medium_total_size  # 2 601 octets

        self.total_file_size = TOTAL_POINTS * self.point_byte_size

        # 2. Tampon compact 100% RAM anonyme uniquement pour la section Moyen Terme (2 601 o/pt = 2.52 Go)
        # ZÉRO écriture SSD et ZÉRO mmap de 5.95 Go pendant les 57 pas -> élimine l'amplification d'écriture 41x !
        ram_gb = (TOTAL_POINTS * self.medium_total_size) / (1024 ** 3)
        print(f"📦 [StreamWriter] Allocation tampon RAM Moyen Terme ({ram_gb:.2f} Go, {self.medium_total_size}o/pt, 0 écriture disque pendant le décodage)...", flush=True)
        self.med_ram_buf: Optional[np.ndarray] = np.empty(TOTAL_POINTS * self.medium_total_size, dtype=np.uint8)
        self.mmap_buf = None
        self.pending_step: Optional[Tuple[int, int, np.ndarray]] = None
        self.daily_precip_7days: Optional[np.ndarray] = np.zeros((7, TOTAL_POINTS), dtype=np.float32)
        self.daily_precip_injected = False
        self._write_headers()

    def _write_headers(self):
        """Génère et injecte l'en-tête de tous les points mondiaux en RAM en une seule passe parallèle."""
        if self.med_ram_buf is None:
            return
        lats = np.linspace(90.0, -90.0, N_LAT_IFS, dtype=np.float32)
        lons = np.linspace(-180.0, 179.75, N_LON_IFS, dtype=np.float32)
        grid_lat, grid_lon = np.meshgrid(lats, lons, indexing='ij')

        lat_flat = grid_lat.ravel()
        lon_flat = grid_lon.ravel()

        lat_bytes = lat_flat.view(np.uint8).reshape((TOTAL_POINTS, 4))
        lon_bytes = lon_flat.view(np.uint8).reshape((TOTAL_POINTS, 4))

        ts_varint = encode_varint_bytes(self.reference_00z_ts)
        if len(ts_varint) < 5:
            ts_varint = ts_varint + bytes(5 - len(ts_varint))
        ts_bytes_arr = np.frombuffer(ts_varint[:5], dtype=np.uint8)

        _inject_headers_kernel(
            self.med_ram_buf,
            TOTAL_POINTS,
            self.medium_total_size,
            lat_bytes,
            lon_bytes,
            ts_bytes_arr
        )
        _init_medium_daily_precip_kernel(
            self.med_ram_buf,
            TOTAL_POINTS,
            self.medium_total_size,
            self.medium_steps_size
        )
        print("  ✓ En-têtes (lat, lon, ts) des 1 038 240 points initialisés en RAM (< 0.02s, 0 I/O disque) !", flush=True)

    def write_medium_step(self, step_idx: int, hour_offset: int, step_arr: np.ndarray):
        """
        Décalage anticipatif 3h : chaque pas s reçoit les précipitations tombant entre s et s+3h.
        On retient le pas en cours et on écrit le pas précédent avec la pluie du pas actuel.
        """
        if self.pending_step is not None:
            prev_idx, prev_h_off, prev_arr = self.pending_step
            # Transfert de la pluie du pas actuel vers le pas précédent
            for f in ['total_precipitation', 'snow_precipitation', 'precipitation_q90', 'precipitation_cond', 'probability_of_precip']:
                if f in prev_arr.dtype.names and f in step_arr.dtype.names:
                    prev_arr[f] = step_arr[f]
            # Recalcul du code WMO moyen terme pour le pas précédent
            try:
                from src.IFS.parse_ifs_medium_term import set_ifs_wmo
                step_dict = {k: prev_arr[k] for k in prev_arr.dtype.names}
                wmo_g, _ = set_ifs_wmo(step_dict)
                prev_arr['wmo_int'] = wmo_g
            except Exception:
                pass
            self._write_medium_step_internal(prev_idx, prev_h_off, prev_arr)

        self.pending_step = (step_idx, hour_offset, step_arr.copy())

    def _write_medium_step_internal(self, step_idx: int, hour_offset: int, step_arr: np.ndarray):
        """
        Encode vectoriellement un pas Moyen Terme et l'injecte directement aux offsets
        déterministes dans le tampon RAM Moyen Terme (0 écriture SSD).
        """
        if self.med_ram_buf is None:
            raise RuntimeError("Tampon RAM Moyen Terme déjà fermé.")
        ny, nx = step_arr.shape
        total_pts = ny * nx
        assert total_pts == TOTAL_POINTS, f"Shape incohérente: {step_arr.shape}"

        # 1. Préparation vectorisée NumPy des 9 floats Float16 (18 octets)
        # Règle d'arrondi: si précipitation > 2.0mm -> arrondie à l'unité
        tp = step_arr['total_precipitation']
        tp_round = np.where(tp > 2.0, round_half_up(tp), tp)

        sp = step_arr['snow_precipitation']
        sp_round = np.where(sp > 2.0, round_half_up(sp), sp)

        floats_arr = np.empty((ny, nx, 9), dtype='<e')
        floats_arr[..., 0] = step_arr['wind_speed_p10']
        floats_arr[..., 1] = step_arr['wind_speed']
        floats_arr[..., 2] = step_arr['wind_speed_p90']
        floats_arr[..., 3] = step_arr['wind_direction']
        floats_arr[..., 4] = step_arr['wind_gust_speed_p10']
        floats_arr[..., 5] = step_arr['wind_gust_speed']
        floats_arr[..., 6] = step_arr['wind_gust_speed_p90']
        floats_arr[..., 7] = tp_round
        floats_arr[..., 8] = sp_round

        floats_raw = floats_arr.view(np.uint8).reshape((total_pts, 18))

        # 2. Préparation vectorisée des 18 octets quantisés i8/u8
        bytes_arr = np.empty((ny, nx, 18), dtype=np.uint8)

        # 0: wmo_code
        wmo = step_arr['wmo_int']
        bytes_arr[..., 0] = np.where((wmo >= 0) & (wmo != 255), np.clip(wmo, 0, 99), 255).astype(np.uint8)

        # 1..6: températures (int8, pas de 1.0°C)
        for i, vname in enumerate([
            'temperature_p10', 'temperature', 'temperature_p90',
            'apparent_temperature_p10', 'apparent_temperature', 'apparent_temperature_p90'
        ]):
            t_val = step_arr[vname]
            t_clamped = np.where(np.isnan(t_val), -128, np.clip(round_half_up(t_val * 1.0), -128, 127)).astype(np.int8)
            bytes_arr[..., 1 + i] = t_clamped.view(np.uint8)

        # 7..9: pressions (uint8 non signé, P - 850)
        for i, vname in enumerate(['pressure_p10', 'pressure', 'pressure_p90']):
            p_val = step_arr[vname]
            p_clamped = np.where(np.isnan(p_val), 0, np.clip(round_half_up(p_val - 850.0), 0, 255)).astype(np.uint8)
            bytes_arr[..., 7 + i] = p_clamped

        # 10..17: pourcentages (int8, 0..100 ou -1)
        tcc = step_arr['total_cloud_cover']
        pct_vars = [
            step_arr['probability_of_precip'],
            step_arr['probability_of_instability'] if 'probability_of_instability' in step_arr.dtype.names else np.zeros((ny, nx)),
            step_arr['relative_humidity_p10'],
            step_arr['relative_humidity'],
            step_arr['relative_humidity_p90'],
            tcc,
            step_arr['total_cloud_cover_p10'] if 'total_cloud_cover_p10' in step_arr.dtype.names else tcc,
            step_arr['total_cloud_cover_p90'] if 'total_cloud_cover_p90' in step_arr.dtype.names else tcc,
        ]
        for i, arr in enumerate(pct_vars):
            pct_clamped = np.where(np.isnan(arr) | (arr < 0), -1, np.clip(round_half_up(arr), 0, 100)).astype(np.int8)
            bytes_arr[..., 10 + i] = pct_clamped.view(np.uint8)

        bytes_raw = bytes_arr.reshape((total_pts, 18))

        # 3. Injection directe ultra-rapide Numba dans le tampon RAM compact (stride = 2 571 o)
        prefix = self.step_prefixes[step_idx]
        prefix_arr = np.frombuffer(prefix, dtype=np.uint8)
        step_rel_offset = self.step_rel_offsets[step_idx]

        _inject_medium_step_kernel(
            self.med_ram_buf,
            total_pts,
            self.medium_total_size,
            step_rel_offset,
            prefix_arr,
            len(prefix),
            floats_raw,
            self.sep_arr,
            bytes_raw
        )

        # Accumulation automatique des précipitations journalières (J+2 à J+8) pour le Tag 6 deprecated
        if hasattr(self, 'daily_precip_7days') and self.daily_precip_7days is not None:
            day_num = hour_offset // 24
            if 2 <= day_num <= 8:
                d_idx = day_num - 2
                self.daily_precip_7days[d_idx] += floats_arr[..., 7].ravel()

    def write_medium_daily_precipitations(self, daily_precip_7days: np.ndarray):
        """
        Encode et injecte les 7 valeurs journalières de précipitations Moyen Terme (J+2 à J+8)
        (Tag 6: repeated float, 30 octets au format Protobuf packed) directement dans le tampon RAM.
        daily_precip_7days: array de forme (7, 721, 1440) ou (7, TOTAL_POINTS) en float32.
        """
        if self.med_ram_buf is None:
            raise RuntimeError("Tampon RAM Moyen Terme déjà fermé.")
        
        if daily_precip_7days.ndim == 3:
            daily_2d = daily_precip_7days.reshape((7, TOTAL_POINTS)).T
        else:
            daily_2d = daily_precip_7days.T if daily_precip_7days.shape[0] == 7 else daily_precip_7days

        assert daily_2d.shape == (TOTAL_POINTS, 7), f"Shape invalide pour daily_precip: {daily_2d.shape}"

        daily_raw = np.ascontiguousarray(daily_2d, dtype='<f4').view(np.uint8).reshape((TOTAL_POINTS, 28))

        _inject_medium_daily_precip_kernel(
            self.med_ram_buf,
            TOTAL_POINTS,
            self.medium_total_size,
            self.medium_steps_size,
            daily_raw
        )
        self.daily_precip_injected = True
        print("  ✓ 7 jours de précipitations journalières Moyen Terme injectés en RAM !", flush=True)

    def inject_aifs_scenarios(self, aifs_arr: np.ndarray):
        """
        Injecte les 7 jours de scénarios AIFS (J+8 à J+14) aux offsets réservés de chaque point.
        """
        from src.IFS.create_final_extended import serialize_daily_forecast_fast

        if self.med_ram_buf is not None:
            self.flush_and_close()

        print("🌟 [StreamWriter] Injection séquentielle des scénarios AIFS Long Terme dans le binaire...", flush=True)
        n_days, ny, nx, n_scen = aifs_arr.shape
        assert ny == N_LAT_IFS and nx == N_LON_IFS, f"Dimensions AIFS invalides: {aifs_arr.shape}"

        t0_aifs = time.time()
        row_byte_len = nx * self.point_byte_size
        row_buf = bytearray(row_byte_len)

        with open(self.output_bin_path, "r+b", buffering=8 * 1024 * 1024) as f_bin:
            for y in range(ny):
                row_off = y * row_byte_len
                f_bin.seek(row_off)
                f_bin.readinto(row_buf)
                for x in range(nx):
                    lon = -180.0 + x * 0.25
                    shift = max(-2, min(2, round_half_up_int(lon / 90.0)))
                    pt_aifs_base = x * self.point_byte_size + self.aifs_rel_offset
                    day_offset = 0
                    for d_idx in range(n_days):
                        day_num = 8 + d_idx
                        day_ts = self.reference_00z_ts + (day_num * 86400)
                        max_step = (day_num * 24 + 18 - 6 * shift) - self.run_hour
                        is_entire = bool(max_step <= 360)

                        day_bytes = serialize_daily_forecast_fast(
                            day_num=day_num,
                            day_ts_utc=day_ts,
                            is_entire_day=is_entire,
                            scenarios_arr=aifs_arr[d_idx, y, x]
                        )
                        assert len(day_bytes) == AIFS_DAY_SIZE, f"Taille de jour AIFS invalide: {len(day_bytes)} != {AIFS_DAY_SIZE}"
                        dest = pt_aifs_base + day_offset
                        row_buf[dest : dest + AIFS_DAY_SIZE] = day_bytes
                        day_offset += AIFS_DAY_SIZE
                f_bin.seek(row_off)
                f_bin.write(row_buf)
            f_bin.flush()
            _drop_os_page_cache(f_bin.fileno())

        print(f"  ✓ 7 jours AIFS Long Terme injectés avec succès en {time.time() - t0_aifs:.2f}s !", flush=True)

    @staticmethod
    def inject_aifs_into_bin(
        bin_path: Union[str, Path],
        aifs_npy_path: Union[str, Path],
        reference_00z_ts: int,
        run_hour: int,
        point_byte_size: int = 5443,
        aifs_rel_offset: int = 2601,
        num_proc: Optional[int] = None
    ):
        """
        Injecte les 7 jours de scénarios AIFS (J+8 à J+14) directement dans un fichier binaire
        déjà pré-peuplé par IFS Moyen Terme via multiprocessing accéléré.
        """
        import multiprocessing as mp

        bin_path = Path(bin_path)
        aifs_npy_path = Path(aifs_npy_path)
        if not bin_path.exists():
            raise FileNotFoundError(f"Fichier binaire introuvable pour injection AIFS: {bin_path}")
        if not aifs_npy_path.exists():
            raise FileNotFoundError(f"Matrice AIFS introuvable: {aifs_npy_path}")

        total_pts = N_LAT_IFS * N_LON_IFS
        expected_size = total_pts * point_byte_size
        actual_size = bin_path.stat().st_size
        if actual_size < expected_size:
            raise ValueError(f"Taille de fichier binaire insuffisante pour AIFS: {actual_size} < {expected_size}")

        num_proc = num_proc or int(os.environ.get("THEMETEO_MAX_WORKERS", 0)) or os.cpu_count() or 4
        chunk_size = max(1, N_LAT_IFS // (num_proc * 2))
        lat_chunks = []
        curr = 0
        while curr < N_LAT_IFS:
            nxt = min(N_LAT_IFS, curr + chunk_size)
            lat_chunks.append((
                curr, nxt, str(aifs_npy_path), str(bin_path),
                int(reference_00z_ts), int(run_hour), int(point_byte_size), int(aifs_rel_offset)
            ))
            curr = nxt

        print(f"🌟 [AIFS Injection] Injection parallèle Protobuf ({len(lat_chunks)} tranches, {num_proc} cœurs CPU) dans '{bin_path.name}'...", flush=True)
        t0 = time.time()

        completed_pts = 0
        with mp.Pool(processes=num_proc) as pool:
            for pts in pool.imap_unordered(_process_aifs_chunk_worker, lat_chunks):
                completed_pts += pts

        print(f"  ✓ 7 jours AIFS Long Terme ({completed_pts:,} points) injectés avec succès en {time.time() - t0:.2f}s dans '{bin_path.name}' !", flush=True)

    def flush_and_close(self, discard_only: bool = False):
        """
        Écrit le tampon RAM Moyen Terme dans 'global_extended_forecast.bin' en UNE SEULE passe
        séquentielle (blocs de 16 Mo), purge le cache de pages OS (POSIX_FADV_DONTNEED) et libère
        immédiatement les 2.49 Go de RAM avant le démarrage d'AIFS.
        """
        import gc
        if hasattr(self, 'med_ram_buf') and self.med_ram_buf is not None:
            # Écriture du dernier pas restant (artificiellement mis à 0)
            if self.pending_step is not None:
                last_idx, last_h_off, last_arr = self.pending_step
                for f in ['total_precipitation', 'snow_precipitation', 'max_possible_precipitation']:
                    if f in last_arr.dtype.names:
                        last_arr[f] = 0.0
                if 'probability_of_precip' in last_arr.dtype.names:
                    last_arr['probability_of_precip'] = 0
                try:
                    from src.IFS.parse_ifs_medium_term import set_ifs_wmo
                    step_dict = {k: last_arr[k] for k in last_arr.dtype.names}
                    wmo_g, _ = set_ifs_wmo(step_dict)
                    last_arr['wmo_int'] = wmo_g
                except Exception:
                    pass
                self._write_medium_step_internal(last_idx, last_h_off, last_arr)
                self.pending_step = None

            # Injection automatique des cumuls journaliers exacts (Tag 6 deprecated) si non encore injectés
            if not self.daily_precip_injected and hasattr(self, 'daily_precip_7days') and self.daily_precip_7days is not None:
                rounded_daily = round_half_up(self.daily_precip_7days * 10.0) / 10.0
                self.write_medium_daily_precipitations(rounded_daily)
                del self.daily_precip_7days
                self.daily_precip_7days = None

            if not discard_only:
                t0 = time.time()
                self.output_bin_path.parent.mkdir(parents=True, exist_ok=True)
                gb_size = self.total_file_size / (1024 ** 3)
                print(f"💾 [StreamWriter] Écriture séquentielle unique de '{self.output_bin_path.name}' ({gb_size:.2f} Go, 0 amplification SSD)...", flush=True)

                med_2d = self.med_ram_buf.reshape((TOTAL_POINTS, self.medium_total_size))
                batch_pts = 2880  # 2 latitudes = 16.5 Mo contigus

                with _BIN_INIT_LOCK:
                    with open(self.output_bin_path, "wb", buffering=16 * 1024 * 1024) as f_out:
                        if self.point_byte_size == self.medium_total_size:
                            for start in range(0, TOTAL_POINTS, batch_pts):
                                end = min(TOTAL_POINTS, start + batch_pts)
                                f_out.write(memoryview(med_2d[start:end]))
                        else:
                            out_chunk = np.zeros((batch_pts, self.point_byte_size), dtype=np.uint8)
                            med_sz = self.medium_total_size
                            for start in range(0, TOTAL_POINTS, batch_pts):
                                end = min(TOTAL_POINTS, start + batch_pts)
                                n = end - start
                                if n == batch_pts:
                                    out_chunk[:, :med_sz] = med_2d[start:end]
                                    out_chunk[:, med_sz:] = 0
                                    f_out.write(memoryview(out_chunk))
                                else:
                                    tail = np.zeros((n, self.point_byte_size), dtype=np.uint8)
                                    tail[:, :med_sz] = med_2d[start:end]
                                    f_out.write(memoryview(tail))
                            del out_chunk

                        f_out.flush()
                        _drop_os_page_cache(f_out.fileno())

                dt = time.time() - t0
                del med_2d
                print(f"  ✓ Conteneur '{self.output_bin_path.name}' écrit séquentiellement en {dt:.2f}s (cache OS purgé, 2.49 Go RAM libérés).", flush=True)

            del self.med_ram_buf
            self.med_ram_buf = None
            gc.collect()

        if hasattr(self, 'mmap_buf') and self.mmap_buf is not None:
            self.mmap_buf.flush()
            del self.mmap_buf
            self.mmap_buf = None
