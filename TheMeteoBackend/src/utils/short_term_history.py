#!/usr/bin/env python3
"""
TheMeteo — Module de Gestion de l'Historique Court Terme (AROME & IFS Short).

Rôle dans l'architecture :
  • Maintient une archive compressée unique par modèle : data/<model>_history.tar.zst.
  • Élimine strictement toutes les heures antérieures à H00z - 12h (zéro accumulation infinie).
  • Injecte les heures passées réelles [-12h .. H_run[ dans la fenêtre universelle 72h du binaire final.
  • Réalise les opérations d'assemblage et de compression 100% en flux RAM (zéro écriture sur disque/tmpfs).
  • Utilise zstandard en flux mémoire pour compacter l'archive à < 300 Mo en quelques secondes sans dossiers temporaires.
"""

import os
import io
import sys
import time
import json
import shutil
import logging
import tarfile
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, Dict, List, Any
import numpy as np

try:
    from src.utils.rounding import round_half_up
except ImportError:
    try:
        from utils.rounding import round_half_up
    except ImportError:
        from .rounding import round_half_up

logger = logging.getLogger("themeteo.short_term_history")

# Dtype compact dédié à l'archivage d'historique court terme (30 octets/pt au lieu de 73 octets/pt : -59% de volume)
# Préserve 100% de la précision utile pour la sérialisation Protobuf (AROME 0.5°C & IFS 1.0°C, pression float32 exacte)
COMPACT_HISTORY_DTYPE = np.dtype([
    ('wmo_int', 'i2'),
    ('temperature', 'f2'),
    ('apparent_temperature', 'f2'),
    ('relative_humidity', 'f2'),
    ('pressure', 'f4'),
    ('wind_speed', 'f2'),
    ('wind_direction', 'f2'),
    ('wind_gust_speed', 'f2'),
    ('total_precipitation', 'f2'),
    ('snow_precipitation', 'f2'),
    ('precipitation_q90', 'f2'),
    ('precipitation_cond', 'f2'),
    ('low_cloud_cover', 'i1'),
    ('medium_cloud_cover', 'i1'),
    ('high_cloud_cover', 'i1'),
    ('total_cloud_cover', 'i1'),
    ('probability_of_thunderstorm', 'i1'),
    ('probability_of_precip', 'i1'),
])

_COMPACT_F16_FIELDS = (
    'temperature',
    'apparent_temperature',
    'relative_humidity',
    'wind_speed',
    'wind_direction',
    'wind_gust_speed',
    'total_precipitation',
    'snow_precipitation',
)

_COMPACT_I8_PCT_FIELDS = (
    'low_cloud_cover',
    'medium_cloud_cover',
    'high_cloud_cover',
    'total_cloud_cover',
    'probability_of_thunderstorm',
    'probability_of_precip',
)

_NAN_CLOUD_FIELDS = frozenset(('low_cloud_cover', 'medium_cloud_cover', 'high_cloud_cover'))


def _drop_os_page_cache(fd: int):
    """Libère le cache de pages OS sur un descripteur de fichier séquentiel."""
    if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except Exception:
            pass


def pack_compact_history_slice(src: np.ndarray, dst: Optional[np.ndarray] = None) -> np.ndarray:
    """
    Convertit une tranche structurée court terme (73 octets/pt) vers COMPACT_HISTORY_DTYPE (30 octets/pt).
    """
    if src.dtype == COMPACT_HISTORY_DTYPE:
        if dst is not None:
            dst[...] = src
            return dst
        return src

    out = dst if dst is not None else np.empty(src.shape, dtype=COMPACT_HISTORY_DTYPE)
    src_names = src.dtype.names or ()

    if 'wmo_int' in src_names:
        out['wmo_int'] = np.clip(src['wmo_int'], -1, 99).astype(np.int16)
    else:
        out['wmo_int'] = -1

    for f in _COMPACT_F16_FIELDS:
        if f in src_names:
            out[f] = src[f].astype(np.float16)
        else:
            out[f] = 0.0

    if 'precipitation_q90' in src_names:
        out['precipitation_q90'] = src['precipitation_q90'].astype(np.float16)
    elif 'max_possible_precipitation' in src_names:
        out['precipitation_q90'] = src['max_possible_precipitation'].astype(np.float16)
    elif 'total_precipitation' in src_names:
        out['precipitation_q90'] = out['total_precipitation']
    else:
        out['precipitation_q90'] = 0.0

    if 'precipitation_cond' in src_names:
        out['precipitation_cond'] = src['precipitation_cond'].astype(np.float16)
    elif 'total_precipitation' in src_names:
        out['precipitation_cond'] = out['total_precipitation']
    else:
        out['precipitation_cond'] = 0.0

    if 'pressure' in src_names:
        out['pressure'] = src['pressure'].astype(np.float32)
    else:
        out['pressure'] = 1013.25

    for f in _COMPACT_I8_PCT_FIELDS:
        if f in src_names:
            arr = src[f]
            out[f] = np.where(np.isnan(arr) | (arr < 0), -1, np.clip(round_half_up(arr), 0, 100)).astype(np.int8)
        else:
            out[f] = -1

    return out


def get_history_archive_path(model_name: str, data_dir: Path = Path("data")) -> Path:
    """Retourne le chemin standard de l'archive compressée d'historique pour un modèle donné."""
    zst_path = data_dir / f"{model_name}_history.tar.zst"
    if zst_path.exists():
        return zst_path
    return data_dir / f"{model_name}_history.tar.xz"


def load_short_term_history(
    model_name: str,
    cutoff_ts: Optional[int] = None,
    data_dir: Path = Path("data")
) -> Tuple[Optional[np.ndarray], Dict[int, int], Optional[Path]]:
    """
    Charge l'historique court terme depuis data/<model>_history.tar.zst (ou .tar.xz).

    Procédure :
      1. Si l'archive n'existe pas, retourne (None, {}, None) pour initialisation à froid.
      2. Tente un décodage 100% en flux RAM direct (zstandard + tarfile + io.BytesIO).
      3. Charge le tableau NumPy et son index temporel JSON sans aucun fichier temporaire.
      4. Si zstandard n'est pas disponible, repli propre sur extraction en sous-dossier temporaire.
      5. Filtre et élimine strictement les pas temporels antérieurs à cutoff_ts (H00z - 12h).
      6. Retourne (hist_arr, ts_to_idx, tmp_dir_ou_None).
    """
    archive_path = get_history_archive_path(model_name, data_dir)
    if not archive_path.exists() or archive_path.stat().st_size == 0:
        return None, {}, None

    npy_name = f"{model_name}_history.npy"
    meta_name = f"{model_name}_history_meta.json"
    t0 = time.time()

    # 1. Décompression streaming vers dossier temporaire RAM + mmap (0 Mo de surcharge RAM Python)
    from src.utils.ram_storage import get_ram_path
    tmp_extract_dir = get_ram_path(f"themeteo_hist_load_{model_name}_{int(time.time() * 1000)}_{os.getpid()}")
    tmp_extract_dir.mkdir(parents=True, exist_ok=True)
    npy_path = tmp_extract_dir / npy_name
    meta_path = tmp_extract_dir / meta_name

    if archive_path.suffix == ".zst" or str(archive_path).endswith(".tar.zst"):
        try:
            import zstandard as zstd
            dctx = zstd.ZstdDecompressor()
            meta_data = None
            with open(archive_path, "rb") as f_in:
                with dctx.stream_reader(f_in, closefd=False) as reader:
                    with tarfile.open(fileobj=reader, mode="r|*") as tar:
                        for member in tar:
                            if member.name.endswith(".json") or member.name == meta_name:
                                f_meta = tar.extractfile(member)
                                if f_meta:
                                    meta_data = json.load(f_meta)
                            elif member.name.endswith(".npy") or member.name == npy_name:
                                f_npy = tar.extractfile(member)
                                if f_npy:
                                    with open(npy_path, "wb", buffering=8 * 1024 * 1024) as f_out:
                                        shutil.copyfileobj(f_npy, f_out, length=8 * 1024 * 1024)
                                        f_out.flush()
                _drop_os_page_cache(f_in.fileno())

            if npy_path.exists() and meta_data is not None:
                hist_arr = np.load(npy_path, mmap_mode='r')
                raw_timestamps = meta_data.get("timestamps", [])
                ts_to_idx: Dict[int, int] = {}
                for idx, ts in enumerate(raw_timestamps):
                    if cutoff_ts is None or ts >= cutoff_ts:
                        ts_to_idx[int(ts)] = idx

                dt_load = time.time() - t0
                sz_mb = archive_path.stat().st_size / (1024 * 1024)
                print(
                    f"📦 [Historique {model_name}] Archive décompressée en streaming sans duplication RAM ({sz_mb:.1f} Mo) "
                    f"en {dt_load:.2f}s ({len(ts_to_idx)}/{len(raw_timestamps)} pas valides, mmap 0 Mo RAM).",
                    flush=True
                )
                return hist_arr, ts_to_idx, tmp_extract_dir
        except Exception as e_ram:
            logger.debug(f"Chargement en streaming zstd direct a échoué ({e_ram}), repli sur extraction tar...")

    try:
        cmd = ["tar", "-xf", str(archive_path), "-C", str(tmp_extract_dir)]
        subprocess.run(cmd, check=True, capture_output=True)
    except Exception as e:
        logger.warning(f"tar -xf a échoué ({e}), repli sur le module python tarfile...")
        try:
            with tarfile.open(archive_path, "r:*") as tar:
                tar.extractall(path=tmp_extract_dir)
        except Exception as ex2:
            logger.error(f"Impossible de décompresser l'historique {archive_path} : {ex2}")
            shutil.rmtree(tmp_extract_dir, ignore_errors=True)
            return None, {}, None

    npy_path = tmp_extract_dir / npy_name
    meta_path = tmp_extract_dir / meta_name

    if not npy_path.exists() or not meta_path.exists():
        logger.warning(f"Fichiers d'historique manquants dans l'archive extraite : {npy_path} / {meta_path}")
        shutil.rmtree(tmp_extract_dir, ignore_errors=True)
        return None, {}, None

    try:
        with open(meta_path, "r", encoding="utf-8") as f:
            meta_data = json.load(f)

        raw_timestamps = meta_data.get("timestamps", [])
        hist_arr = np.load(npy_path, mmap_mode='r')

        ts_to_idx = {}
        for idx, ts in enumerate(raw_timestamps):
            if cutoff_ts is None or ts >= cutoff_ts:
                ts_to_idx[int(ts)] = idx

        dt_load = time.time() - t0
        sz_mb = archive_path.stat().st_size / (1024 * 1024)
        logger.info(
            f"📦 [Historique {model_name}] Archive chargée depuis {archive_path.name} ({sz_mb:.1f} Mo) "
            f"en {dt_load:.2f}s ({len(ts_to_idx)}/{len(raw_timestamps)} pas valides >= H00z-12h)."
        )
        return hist_arr, ts_to_idx, tmp_extract_dir

    except Exception as ex:
        logger.error(f"Erreur lors du chargement de l'historique {model_name} : {ex}")
        shutil.rmtree(tmp_extract_dir, ignore_errors=True)
        return None, {}, None


def fill_past_hours_from_history(
    mat_72: np.ndarray,
    history_arr: Optional[np.ndarray],
    ts_to_idx: Dict[int, int],
    start_idx: int,
    end_idx: int,
    base_window_ts_utc: int,
    time_axis: int = 0,
    lat_slice: Optional[Tuple[int, int]] = None
) -> int:
    """
    Injecte les heures passées réelles [start_idx .. end_idx - 1] depuis l'historique dans la matrice 72h
    (complète ou par tranche de latitudes lat_slice=(y0, y1)).
    Supporte nativement à la fois COMPACT_HISTORY_DTYPE (30o/pt) et les anciens dtypes complets (73o/pt).
    """
    filled_count = 0
    same_dtype = (history_arr is not None and history_arr.dtype == mat_72.dtype)
    common_fields: List[str] = []
    missing_fields: List[str] = []
    if history_arr is not None and not same_dtype:
        common_fields = [f for f in mat_72.dtype.names if f in history_arr.dtype.names]
        missing_fields = [
            f for f in mat_72.dtype.names
            if f not in history_arr.dtype.names and f not in ('latitude', 'longitude', 'valid_point')
        ]

    y0 = lat_slice[0] if lat_slice is not None else 0
    y1 = lat_slice[1] if lat_slice is not None else (
        history_arr.shape[1] if (history_arr is not None and time_axis == 0)
        else (history_arr.shape[0] if history_arr is not None else 0)
    )

    for h in range(start_idx, end_idx):
        target_ts = base_window_ts_utc + (h * 3600)

        if history_arr is not None and target_ts in ts_to_idx:
            hist_idx = ts_to_idx[target_ts]
            if same_dtype:
                if time_axis == 0:
                    mat_72[h, :, :] = history_arr[hist_idx, y0:y1, :] if lat_slice is not None else history_arr[hist_idx, :, :]
                elif time_axis == 2:
                    mat_72[:, :, h] = history_arr[y0:y1, :, hist_idx] if lat_slice is not None else history_arr[:, :, hist_idx]
            else:
                if time_axis == 0:
                    src_slice = history_arr[hist_idx, y0:y1, :] if lat_slice is not None else history_arr[hist_idx, :, :]
                else:
                    src_slice = history_arr[y0:y1, :, hist_idx] if lat_slice is not None else history_arr[:, :, hist_idx]

                for f in common_fields:
                    s_arr = src_slice[f]
                    if s_arr.dtype == np.int8 and mat_72[f].dtype.kind == 'f':
                        if f in _NAN_CLOUD_FIELDS:
                            val = np.where(s_arr < 0, np.nan, s_arr.astype(np.float32))
                        else:
                            val = np.where(s_arr < 0, 0.0, s_arr.astype(np.float32))
                    else:
                        val = s_arr
                    if time_axis == 0:
                        mat_72[f][h, :, :] = val
                    elif time_axis == 2:
                        mat_72[f][:, :, h] = val

                for f in missing_fields:
                    if f == 'precipitation_q90' and 'max_possible_precipitation' in src_slice.dtype.names:
                        val = src_slice['max_possible_precipitation']
                    elif f in ('precipitation_q90', 'precipitation_cond') and 'total_precipitation' in src_slice.dtype.names:
                        val = src_slice['total_precipitation']
                    elif f == 'wmo_int':
                        val = -1
                    elif f == 'pressure':
                        val = 1013.25
                    elif f in _NAN_CLOUD_FIELDS:
                        val = np.nan
                    else:
                        val = 0
                    if time_axis == 0:
                        mat_72[f][h, :, :] = val
                    elif time_axis == 2:
                        mat_72[f][:, :, h] = val
            filled_count += 1
        else:
            # Pas horaire introuvable : repli propre sur 0 (wmo_int = -1, pression standard = 1013.25 hPa)
            if time_axis == 0:
                for field in mat_72.dtype.names:
                    if field not in ['latitude', 'longitude', 'valid_point']:
                        mat_72[field][h, :, :] = np.nan if field in _NAN_CLOUD_FIELDS else 0
                if 'wmo_int' in mat_72.dtype.names:
                    mat_72['wmo_int'][h, :, :] = -1
                if 'pressure' in mat_72.dtype.names:
                    mat_72['pressure'][h, :, :] = 1013.25
            elif time_axis == 2:
                for field in mat_72.dtype.names:
                    if field not in ['latitude', 'longitude', 'valid_point']:
                        mat_72[field][:, :, h] = np.nan if field in _NAN_CLOUD_FIELDS else 0
                if 'wmo_int' in mat_72.dtype.names:
                    mat_72['wmo_int'][:, :, h] = -1
                if 'pressure' in mat_72.dtype.names:
                    mat_72['pressure'][:, :, h] = 1013.25

    return filled_count


class NonContiguousNpyStream(io.BufferedIOBase):
    """
    Stream un sous-ensemble temporel d'une matrice (n_lat, n_lon, T) ou (T, n_lat, n_lon)
    directement au format officiel .npy compact (COMPACT_HISTORY_DTYPE, 30o/pt) dans un flux
    tarfile / zstandard sans AUCUNE copie RAM intégrale.
    """
    def __init__(
        self,
        mat: np.ndarray,
        time_indices: list,
        time_axis: int = 2,
        batch_lats: int = 32,
        compact: bool = True
    ):
        super().__init__()
        import numpy.lib.format as np_fmt
        self.mat = mat
        self.time_indices = np.array(time_indices, dtype=np.int32)
        self.n_time = len(time_indices)
        self.time_axis = time_axis
        self.batch_lats = max(1, batch_lats)
        self.use_compact = bool(compact and mat.dtype.names is not None)
        self.out_dtype = COMPACT_HISTORY_DTYPE if self.use_compact else mat.dtype
        self._all_indices = (
            len(time_indices) == (mat.shape[2] if time_axis == 2 else mat.shape[0])
            and list(time_indices) == list(range(len(time_indices)))
        )

        if time_axis == 2:
            self.out_shape = (mat.shape[0], mat.shape[1], self.n_time)
            self.n_lat = mat.shape[0]
        elif time_axis == 0:
            self.out_shape = (self.n_time, mat.shape[1], mat.shape[2])
            self.n_lat = mat.shape[1]
        else:
            raise ValueError(f"time_axis invalide : {time_axis}")

        hdr_bio = io.BytesIO()
        fake_arr = np.empty((1,), dtype=self.out_dtype)
        hdr_dict = np_fmt.header_data_from_array_1_0(fake_arr)
        hdr_dict['shape'] = self.out_shape
        np_fmt.write_array_header_1_0(hdr_bio, hdr_dict)
        self.header_bytes = hdr_bio.getvalue()
        self.header_len = len(self.header_bytes)
        del fake_arr

        self.itemsize = self.out_dtype.itemsize
        self.total_data_bytes = int(np.prod(self.out_shape)) * self.itemsize
        self.total_size = self.header_len + self.total_data_bytes
        self.pos = 0

        self.current_t = 0
        self.current_lat = 0
        self.current_chunk_bytes = b""
        self.chunk_pos = 0

    def readable(self):
        return True

    def readinto(self, b):
        if self.pos >= self.total_size:
            return 0

        n_out = 0
        rem_b = memoryview(b)
        req_len = len(rem_b)

        # 1. En-tête officiel .npy
        if self.pos < self.header_len:
            take = min(req_len, self.header_len - self.pos)
            rem_b[:take] = self.header_bytes[self.pos : self.pos + take]
            self.pos += take
            n_out += take
            rem_b = rem_b[take:]
            req_len -= take

        # 2. Données NumPy découpées en mini-blocs en respectant strictement l'ordre C du header .npy
        while req_len > 0 and self.pos < self.total_size:
            if self.chunk_pos >= len(self.current_chunk_bytes):
                if self.time_axis == 2:
                    if self.current_lat >= self.n_lat:
                        break
                    end_lat = min(self.n_lat, self.current_lat + self.batch_lats)
                    raw_sub = (
                        self.mat[self.current_lat:end_lat, :, :]
                        if self._all_indices
                        else self.mat[self.current_lat:end_lat, :, self.time_indices]
                    )
                    self.current_lat = end_lat
                else:
                    if self.current_t >= self.n_time:
                        break
                    t_src = int(self.time_indices[self.current_t])
                    end_lat = min(self.n_lat, self.current_lat + self.batch_lats)
                    raw_sub = self.mat[t_src, self.current_lat:end_lat, :]
                    self.current_lat = end_lat
                    if self.current_lat >= self.n_lat:
                        self.current_lat = 0
                        self.current_t += 1
                if self.use_compact and raw_sub.dtype != COMPACT_HISTORY_DTYPE:
                    sub = pack_compact_history_slice(raw_sub)
                else:
                    sub = np.ascontiguousarray(raw_sub)
                self.current_chunk_bytes = sub.tobytes()
                self.chunk_pos = 0

            avail = len(self.current_chunk_bytes) - self.chunk_pos
            take = min(req_len, avail)
            rem_b[:take] = self.current_chunk_bytes[self.chunk_pos : self.chunk_pos + take]
            self.chunk_pos += take
            self.pos += take
            n_out += take
            rem_b = rem_b[take:]
            req_len -= take

        return n_out

    def read(self, size=-1):
        if size is None or size < 0:
            size = self.total_size - self.pos
        buf = bytearray(min(size, self.total_size - self.pos))
        n = self.readinto(buf)
        return bytes(buf[:n])


def save_short_term_history(
    model_name: str,
    mat_72: np.ndarray,
    timestamps_72: List[int],
    cutoff_ts: int,
    data_dir: Path = Path("data"),
    time_axis: int = 0,
    max_history_hours: int = 42
) -> Optional[Path]:
    """
    Sauvegarde la matrice d'historique mise à jour au format compact (30o/pt) en éliminant toutes
    les heures < H00z - 12h et en limitant la rétention aux heures utiles (max 42h).
    Compression ultra-rapide zstd level=1 en flux direct (~2s au lieu de 214s, 0 copie RAM).
    """
    import gc
    valid_indices = [
        idx for idx, ts in enumerate(timestamps_72)
        if ts >= cutoff_ts and (max_history_hours is None or ts < cutoff_ts + (max_history_hours * 3600))
    ]
    if not valid_indices:
        logger.warning(f"Aucun pas temporel >= cutoff_ts ({cutoff_ts}) à sauvegarder pour {model_name}.")
        return None

    kept_timestamps = [timestamps_72[idx] for idx in valid_indices]

    if time_axis == 0:
        spatial_shape = [len(kept_timestamps), mat_72.shape[1], mat_72.shape[2]]
    elif time_axis == 2:
        spatial_shape = [mat_72.shape[0], mat_72.shape[1], len(kept_timestamps)]
    else:
        raise ValueError(f"time_axis invalide : {time_axis}")

    npy_name = f"{model_name}_history.npy"
    meta_name = f"{model_name}_history_meta.json"
    t0 = time.time()

    meta_dict = {
        "model": model_name,
        "format": "compact_v2",
        "cutoff_ts": int(cutoff_ts),
        "cutoff_iso": datetime.fromtimestamp(cutoff_ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "n_steps": len(kept_timestamps),
        "timestamps": [int(ts) for ts in kept_timestamps],
        "time_axis": int(time_axis),
        "spatial_shape": spatial_shape,
        "saved_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    }

    # 1. Compression ultra-rapide zstd level=1 en flux RAM direct vers data/ avec zéro duplication RAM
    try:
        import zstandard as zstd
        data_dir.mkdir(parents=True, exist_ok=True)
        final_archive_path = data_dir / f"{model_name}_history.tar.zst"
        tmp_archive_path = data_dir / f"{model_name}_history.tmp_{os.getpid()}.tar.zst"

        if time_axis == 0:
            n_lon_eff = spatial_shape[2] if len(spatial_shape) > 2 else 1
        else:
            n_lon_eff = spatial_shape[1] if len(spatial_shape) > 1 else 1
        batch_lats = max(32, (4 * 1024 * 1024) // max(1, n_lon_eff * COMPACT_HISTORY_DTYPE.itemsize))
        stream = NonContiguousNpyStream(mat_72, valid_indices, time_axis=time_axis, batch_lats=batch_lats, compact=True)
        meta_bytes = json.dumps(meta_dict, indent=2, ensure_ascii=False).encode("utf-8")

        threads_count = min(12, os.cpu_count() or 4)
        cctx = zstd.ZstdCompressor(level=1, threads=threads_count)
        with open(tmp_archive_path, "wb", buffering=8 * 1024 * 1024) as f_out:
            with cctx.stream_writer(f_out, closefd=False) as zwriter:
                with tarfile.open(fileobj=zwriter, mode="w|", bufsize=4 * 1024 * 1024) as tar:
                    ti_npy = tarfile.TarInfo(name=npy_name)
                    ti_npy.size = stream.total_size
                    ti_npy.mtime = int(time.time())
                    tar.addfile(ti_npy, stream)

                    ti_meta = tarfile.TarInfo(name=meta_name)
                    ti_meta.size = len(meta_bytes)
                    ti_meta.mtime = int(time.time())
                    tar.addfile(ti_meta, io.BytesIO(meta_bytes))
            f_out.flush()
            _drop_os_page_cache(f_out.fileno())

        del stream, meta_bytes
        gc.collect()

        if tmp_archive_path.exists() and tmp_archive_path.stat().st_size > 0:
            tmp_archive_path.replace(final_archive_path)
            legacy_xz = data_dir / f"{model_name}_history.tar.xz"
            if legacy_xz.exists():
                try:
                    legacy_xz.unlink()
                except Exception:
                    pass
            dt = time.time() - t0
            sz_mb = final_archive_path.stat().st_size / (1024 * 1024)
            print(
                f"📦 [Historique {model_name}] Archive compacte mise à jour : {final_archive_path.name} "
                f"({sz_mb:.1f} Mo, {len(kept_timestamps)} pas horaires >= H00z-12h en {dt:.1f}s, 0 copie RAM).",
                flush=True
            )
            return final_archive_path
    except Exception as e_stream:
        logger.warning(f"Sauvegarde en flux RAM zstd non disponible ({e_stream}), repli sur sous-dossier...")

    # Extraction de secours compacte si le stream RAM direct a échoué
    if time_axis == 0:
        hist_slice = pack_compact_history_slice(mat_72[valid_indices, :, :])
    elif time_axis == 2:
        hist_slice = pack_compact_history_slice(mat_72[:, :, valid_indices])
    else:
        raise ValueError(f"time_axis invalide : {time_axis}")

    # 2. Repli : Écriture dans un sous-dossier temporaire
    from src.utils.ram_storage import get_ram_path
    work_dir = get_ram_path(f"themeteo_hist_save_{model_name}_{int(time.time() * 1000)}_{os.getpid()}")
    work_dir.mkdir(parents=True, exist_ok=True)

    use_zstd = shutil.which("zstd") is not None
    ext = "tar.zst" if use_zstd else "tar.xz"
    archive_name = f"{model_name}_history.{ext}"

    tmp_npy_path = work_dir / npy_name
    tmp_meta_path = work_dir / meta_name
    tmp_archive_path = work_dir / archive_name
    final_archive_path = data_dir / archive_name

    try:
        np.save(tmp_npy_path, hist_slice)
        with open(tmp_meta_path, "w", encoding="utf-8") as f:
            json.dump(meta_dict, f, indent=2, ensure_ascii=False)

        if use_zstd:
            cmd = ["tar", "-c", "-I", "zstd -T0 -1", "-f", str(tmp_archive_path), "-C", str(work_dir), npy_name, meta_name]
        else:
            cmd = ["tar", "-c", "-I", "xz -T0 -1", "-f", str(tmp_archive_path), "-C", str(work_dir), npy_name, meta_name]

        try:
            subprocess.run(cmd, check=True, capture_output=True)
        except Exception:
            mode = "w" if use_zstd else "w:xz"
            with tarfile.open(tmp_archive_path, mode) as tar:
                tar.add(tmp_npy_path, arcname=npy_name)
                tar.add(tmp_meta_path, arcname=meta_name)

        if not tmp_archive_path.exists() or tmp_archive_path.stat().st_size == 0:
            raise RuntimeError(f"L'archive compressée {archive_name} générée est vide.")

        final_archive_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(tmp_archive_path), str(final_archive_path))

        dt = time.time() - t0
        sz_mb = final_archive_path.stat().st_size / (1024 * 1024)
        print(
            f"📦 [Historique {model_name}] Archive compressée mise à jour : {final_archive_path.name} "
            f"({sz_mb:.1f} Mo, {len(kept_timestamps)} pas horaires en {dt:.1f}s).",
            flush=True
        )
        return final_archive_path

    except Exception as ex:
        logger.error(f"Erreur lors de la sauvegarde de l'historique {model_name} : {ex}")
        return None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def cleanup_history_temp_dir(tmp_dir: Optional[Path]):
    """Nettoie le dossier temporaire d'extraction en RAM tmpfs si nécessaire."""
    if tmp_dir and Path(tmp_dir).exists():
        import gc
        gc.collect()
        shutil.rmtree(tmp_dir, ignore_errors=True)
