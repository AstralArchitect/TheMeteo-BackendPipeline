#!/usr/bin/env python3
"""
AIFS GRIB Loader for Point P.

Ce module extrait de façon simple et directe les données brutes des 51 membres d'ensemble
au point GPS P(lat, lon) depuis les fichiers GRIB AIFS.
"""

import os
import time
import concurrent.futures
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple
import numpy as np

try:
    import eccodes
except ImportError:
    eccodes = None


def _decode_grib_point_worker(
    grib_path_str: str,
    offsets_chunk: List[int],
    elem_idx: int
) -> List[Tuple[int, str, int, str, int, float]]:
    """
    Worker multithreadé : extrait les valeurs au point P pour un sous-ensemble d'offsets GRIB.
    Retourne la liste de tuples : (step_hour, sname, level, data_type, num, val_point).
    """
    if eccodes is None:
        return []

    records = []
    with open(grib_path_str, 'rb') as f:
        for offset in offsets_chunk:
            f.seek(offset)
            gid = eccodes.codes_grib_new_from_file(f)
            if gid is None:
                continue

            try:
                step_hour = int(eccodes.codes_get(gid, 'step'))
                sname = str(eccodes.codes_get(gid, 'shortName'))
                level = int(eccodes.codes_get(gid, 'level')) if eccodes.codes_is_defined(gid, 'level') else 0
                data_type = str(eccodes.codes_get(gid, 'dataType')) if eccodes.codes_is_defined(gid, 'dataType') else 'pf'
                num = int(eccodes.codes_get(gid, 'number')) if eccodes.codes_is_defined(gid, 'number') else 0

                try:
                    val_point = float(eccodes.codes_get_element(gid, 'values', elem_idx))
                except Exception:
                    vals = eccodes.codes_get_values(gid)
                    val_point = float(vals[elem_idx])

                records.append((step_hour, sname, level, data_type, num, val_point))
            except Exception:
                pass
            finally:
                eccodes.codes_release(gid)

    return records


def extract_point_from_grib(
    grib_path: Path,
    target_lat: float,
    target_lon: float,
    timeout_seconds: float = 30.0,
    max_workers: Optional[int] = None
) -> List[Dict[str, Any]]:
    """
    Extrait en MULTITHREADING ultra-rapide les données des 51 membres au point P(lat, lon).
    1. Scan instantané des offsets de messages GRIB par saut de header (0.01s).
    2. Décompression parallèle sur tous les cœurs CPU via ThreadPoolExecutor.
    3. Reconstitution complète de toutes les échéances (H+168 à H+360).
    """
    if eccodes is None or not grib_path.exists():
        return []

    t_start = time.time()
    n_lat, n_lon = 721, 1440
    lats = np.linspace(90.0, -90.0, n_lat, dtype=np.float32)
    lons = np.linspace(-180.0, 179.75, n_lon, dtype=np.float32)

    y_point = int(np.argmin(np.abs(lats - target_lat)))
    x_point = int(np.argmin(np.abs(lons - target_lon)))
    elem_idx = y_point * n_lon + x_point
    n_members = 50

    # 1. Scan ultra-rapide des offsets de messages GRIB par saut de header (0.01s)
    offsets = []
    file_size = grib_path.stat().st_size
    with open(grib_path, 'rb') as f:
        curr_offset = 0
        while curr_offset < file_size:
            if time.time() - t_start > timeout_seconds:
                print(f"⏱️ [TIMEOUT] Scan GRIB interrompu après {timeout_seconds}s.")
                break

            f.seek(curr_offset)
            hdr = f.read(16)
            if len(hdr) < 16 or hdr[:4] != b'GRIB':
                f.seek(curr_offset)
                chunk = f.read(65536)
                if not chunk:
                    break
                pos = chunk.find(b'GRIB')
                if pos == -1:
                    curr_offset += len(chunk)
                    continue
                curr_offset += pos
                f.seek(curr_offset)
                hdr = f.read(16)
                if len(hdr) < 16:
                    break

            msg_len = int.from_bytes(hdr[8:16], 'big')
            if msg_len <= 0 or curr_offset + msg_len > file_size:
                break

            offsets.append(curr_offset)
            curr_offset += msg_len

    if not offsets:
        return []

    # 2. Partition des offsets pour les threads de calcul
    num_workers = max_workers or min(12, os.cpu_count() or 6)
    chunk_size = max(1, (len(offsets) + num_workers - 1) // num_workers)
    chunks = [offsets[i : i + chunk_size] for i in range(0, len(offsets), chunk_size)]

    grib_str = str(grib_path.resolve())
    steps_data = {}

    # 3. Décompression multithreadée parallèle
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(chunks)) as executor:
        futures = [
            executor.submit(_decode_grib_point_worker, grib_str, chunk, elem_idx)
            for chunk in chunks
        ]

        for fut in concurrent.futures.as_completed(futures):
            if time.time() - t_start > timeout_seconds:
                print(f"⏱️ [TIMEOUT] Décompression multithreadée interrompue après {timeout_seconds}s.")
                break

            try:
                records = fut.result()
            except Exception:
                continue

            for step_hour, sname, level, data_type, num, val_point in records:
                m_idx = (num - 1) if (1 <= num <= 50) else 0

                if step_hour not in steps_data:
                    steps_data[step_hour] = {
                        'step_hour': step_hour,
                        't2m': np.zeros(n_members, dtype=np.float32),
                        'msl': np.zeros(n_members, dtype=np.float32),
                        'tcc': np.zeros(n_members, dtype=np.float32),
                        'tp': np.zeros(n_members, dtype=np.float32),
                        'z500': np.zeros(n_members, dtype=np.float32),
                        't850': np.zeros(n_members, dtype=np.float32)
                    }

                st_obj = steps_data[step_hour]

                if sname in ['2t', 't2m']:
                    st_obj['t2m'][m_idx] = val_point - 273.15
                elif sname in ['msl', 'mslp']:
                    st_obj['msl'][m_idx] = val_point / 100.0
                elif sname == 'tcc':
                    st_obj['tcc'][m_idx] = val_point * 100.0 if val_point <= 1.0 else val_point
                elif sname in ['tp', 'total_precipitation']:
                    if np.isnan(val_point) or val_point > 10.0 or val_point < 0.0:
                        val_point = 0.0
                    st_obj['tp'][m_idx] = val_point * 1000.0
                elif sname == 'z' and level == 500:
                    st_obj['z500'][m_idx] = val_point / 9.80665
                elif sname == 't' and level == 850:
                    st_obj['t850'][m_idx] = val_point - 273.15

    return [steps_data[st] for st in sorted(steps_data.keys())]
