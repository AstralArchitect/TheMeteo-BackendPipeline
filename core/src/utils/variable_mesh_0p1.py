#!/usr/bin/env python3
"""
Generateur de masque maillage variable pour ECMWF IFS 0.1° (Zones habitees + Iles en 0.1° / Reste en 0.5°) :
  - Grille tuilee 1° x 1° (180 x 360 = 64 800 tuiles)
  - Tuile HR (bit=1) : 10 x 10 = 100 points natifs 0.1° (villes, zones habitees, cotes, iles, archipels)
  - Tuile LR (bit=0) :  2 x  2 =   4 points natifs 0.1° (oceans, Antarctique, deserts/glaciers inhabites)
  - Protection stricte des zones habitees et iles via 3 sources :
      1. GeoNames cities500 (~238k lieux peuples mondiaux) + halo terrestre 0.40° filtre sur LSM ECMWF
      2. Comblement des poches terrestres enclavees (massifs montagneux, vallees)
      3. Liste de garde explicite d'iles, micro-atolls et avant-postes arctiques/austraux (ISLAND_GUARD_COORDS)
"""

import argparse
import base64
import json
import math
import os
import re
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import eccodes
import numpy as np
import requests

try:
    from src.utils.rounding import round_half_up, round_half_up_int, round_half_up_scalar
except ImportError:
    try:
        from utils.rounding import round_half_up, round_half_up_int, round_half_up_scalar
    except ImportError:
        from .rounding import round_half_up, round_half_up_int, round_half_up_scalar

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PROJECT_ROOT = BACKEND_ROOT.parent
_DATA_DIR = Path(os.environ.get("THEMETEO_DATA_DIR") or (BACKEND_ROOT / "data"))
DEFAULT_CACHE_PATH = _DATA_DIR / "ifs_0p1_mesh_mask.npz"
DEFAULT_GEONAMES_CACHE = _DATA_DIR / "geonames_cities500.zip"
DEFAULT_COASTLINES_PATH = PROJECT_ROOT / "globe_web" / "static" / "coastlines.json"
DEFAULT_PLOT_PATH = PROJECT_ROOT / "poc_ifs_0p1_c" / "ifs_0p1_variable_mesh_plot.png"

MESH_SCHEMA_VERSION = 2
GEONAMES_CITIES500_URL = "https://download.geonames.org/export/dump/cities500.zip"

N_LAT_GRID = 1801
N_LON_GRID = 3600
N_TILES_Y = 180
N_TILES_X = 360
N_TILES = N_TILES_Y * N_TILES_X

# Liste de garde explicite : micro-iles, atolls et archipels isoles a proteger en 0.1°
ISLAND_GUARD_COORDS: List[Tuple[str, float, float]] = [
    # Polynesie & Pacifique Sud
    ("Tahiti", -17.65, -149.45),
    ("Bora-Bora", -16.50, -151.74),
    ("Moorea", -17.53, -149.83),
    ("Rangiroa", -15.12, -147.65),
    ("Nuku Hiva (Marquises)", -8.86, -140.13),
    ("Hiva Oa", -9.75, -139.00),
    ("Mangareva (Gambier)", -23.12, -134.97),
    ("Rurutu (Australes)", -22.45, -151.34),
    ("Rarotonga (Cook)", -21.23, -159.77),
    ("Aitutaki (Cook)", -18.85, -159.79),
    ("Niue", -19.05, -169.86),
    ("Tongatapu (Tonga)", -21.18, -175.19),
    ("Apia (Samoa)", -13.83, -171.76),
    ("Suva (Fidji)", -18.14, 178.44),
    ("Port-Vila (Vanuatu)", -17.73, 168.32),
    ("Noumea (Nouvelle-Caledonie)", -22.27, 166.45),
    ("Wallis", -13.28, -176.20),
    ("Futuna", -14.28, -178.12),
    ("Funafuti (Tuvalu)", -8.52, 179.20),
    ("Tarawa (Kiribati)", 1.45, 173.00),
    ("Kiritimati (Christmas)", 1.87, -157.40),
    ("Nauru", -0.53, 166.93),
    ("Majuro (Marshall)", 7.11, 171.36),
    ("Pohnpei (Micronesie)", 6.88, 158.23),
    ("Palau", 7.50, 134.58),
    ("Guam", 13.44, 144.79),
    ("Saipan", 15.18, 145.75),
    ("Honolulu (Hawaii)", 21.31, -157.86),
    ("Hilo (Hawaii)", 19.72, -155.09),
    ("Midway", 28.21, -177.38),
    ("Ile de Paques", -27.11, -109.35),
    ("Pitcairn", -25.07, -130.10),
    ("Galapagos", -0.74, -90.31),
    ("Clipperton", 10.30, -109.22),
    ("Juan Fernandez", -33.64, -78.84),
    ("Chatham", -43.95, -176.55),
    ("Auckland Islands", -50.70, 166.10),
    ("Macquarie", -54.62, 158.86),
    # Ocean Indien & Australes
    ("La Reunion", -21.11, 55.53),
    ("Maurice", -20.28, 57.55),
    ("Rodrigues", -19.72, 63.42),
    ("Mayotte", -12.83, 45.16),
    ("Moroni (Comores)", -11.70, 43.25),
    ("Mahe (Seychelles)", -4.67, 55.47),
    ("Male (Maldives)", 4.17, 73.51),
    ("Diego Garcia (Chagos)", -7.31, 72.41),
    ("Cocos (Keeling)", -12.16, 96.87),
    ("Christmas Island", -10.49, 105.63),
    ("Kerguelen", -49.35, 70.22),
    ("Crozet", -46.43, 51.86),
    ("Saint-Paul", -38.72, 77.53),
    ("Amsterdam", -37.83, 77.57),
    ("Heard", -53.10, 73.51),
    ("Socotra", 12.46, 53.82),
    # Atlantique & Caraibes
    ("Acores (Ponta Delgada)", 37.74, -25.67),
    ("Acores (Flores)", 39.45, -31.20),
    ("Madere", 32.65, -16.91),
    ("Tenerife (Canaries)", 28.29, -16.63),
    ("Praia (Cap-Vert)", 14.92, -23.51),
    ("Bermudes", 32.30, -64.78),
    ("Saint-Pierre-et-Miquelon", 46.78, -56.18),
    ("Guadeloupe", 16.25, -61.55),
    ("Martinique", 14.64, -61.02),
    ("Barbade", 13.19, -59.54),
    ("Sainte-Lucie", 13.91, -60.98),
    ("Antigua", 17.06, -61.80),
    ("Saint-Martin", 18.07, -63.05),
    ("Sainte-Helene", -15.96, -5.70),
    ("Ascension", -7.94, -14.36),
    ("Tristan da Cunha", -37.11, -12.28),
    ("Sao Tome", 0.34, 6.73),
    ("Fernando de Noronha", -3.85, -32.42),
    ("Malouines (Stanley)", -51.70, -57.85),
    ("Georgie du Sud", -54.28, -36.51),
    # Atlantique Nord & Arctique & Avant-postes < 500 hab
    ("Torshavn (Feroe)", 62.01, -6.77),
    ("Reykjavik (Islande)", 64.14, -21.94),
    ("Vik i Myrdal (Islande)", 63.42, -19.01),
    ("Kirkjubaejarklaustur (Islande)", 63.79, -18.06),
    ("Hofn (Islande)", 64.25, -15.21),
    ("Jan Mayen", 70.98, -8.49),
    ("Svalbard (Longyearbyen)", 78.22, 15.65),
    ("Ittoqqortoormiit (Groenland)", 70.49, -21.96),
    ("Qaanaaq (Groenland)", 77.47, -69.23),
    ("Upernavik (Groenland)", 72.79, -56.15),
    ("Tasiilaq (Groenland)", 65.61, -37.64),
    ("Resolute (Nunavut)", 74.70, -94.83),
    ("Grise Fiord (Nunavut)", 76.42, -82.89),
    ("Pond Inlet (Nunavut)", 72.70, -77.96),
    ("Dikson (Arctique)", 73.51, 80.52),
    ("Khatanga (Siberie)", 71.98, 102.47),
    ("Shetland (Lerwick)", 60.15, -1.15),
    ("Orkney (Kirkwall)", 58.98, -2.96),
    ("Stornoway (Hebrides)", 58.21, -6.39),
    ("Lord Howe Island", -31.55, 159.08),
    ("Norfolk Island", -29.04, 167.95),
    ("Madagascar (Antananarivo)", -18.88, 47.51),
    ("Paris", 48.85, 2.35),
    ("Point Nemo (Ocean pur)", -48.87, -123.39),
]


def _fetch_ecmwf_0p1_lsm() -> np.ndarray:
    """Telecharge uniquement le champ 'lsm' (Land-Sea Mask) 0p1 depuis ECMWF Open Data."""
    from datetime import datetime, timedelta, timezone

    mirrors = [
        "https://storage.googleapis.com/ecmwf-open-data",
        "https://data.ecmwf.int/forecasts",
        "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    ]
    sess = requests.Session()
    now = datetime.now(timezone.utc)

    for d in range(0, 3):
        dt = now - timedelta(days=d)
        ymd = dt.strftime("%Y%m%d")
        for rt in (12, 0):
            if datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc) > now:
                continue
            for base in mirrors:
                base_url = f"{base}/{ymd}/{rt:02d}z/ifs/0p1/oper/{ymd}{rt:02d}0000-0h-oper-fc-sfc"
                try:
                    idx_r = sess.get(base_url + ".index", timeout=15)
                    if idx_r.status_code != 200:
                        continue
                    for line in idx_r.text.splitlines():
                        if not line.strip():
                            continue
                        rec = json.loads(line)
                        if rec.get("param") == "lsm" and rec.get("type") == "fc":
                            off = int(rec["_offset"])
                            length = int(rec["_length"])
                            gr = sess.get(
                                base_url + ".grib2",
                                headers={"Range": f"bytes={off}-{off + length - 1}"},
                                timeout=60,
                            )
                            gr.raise_for_status()
                            with tempfile.NamedTemporaryFile(suffix=".grib2") as tf:
                                tf.write(gr.content)
                                tf.flush()
                                with open(tf.name, "rb") as f:
                                    gid = eccodes.codes_grib_new_from_file(f)
                                    vals = eccodes.codes_get_values(gid)
                                    ni = eccodes.codes_get(gid, "Ni")
                                    nj = eccodes.codes_get(gid, "Nj")
                                    eccodes.codes_release(gid)
                                    return vals.reshape((nj, ni)).astype(np.float32)
                except Exception:
                    continue
    raise RuntimeError("Impossible de recuperer le masque LSM 0p1 depuis les miroirs ECMWF.")


def _load_geonames_cities500(
    cache_path: Path = DEFAULT_GEONAMES_CACHE,
) -> List[Tuple[float, float]]:
    """Charge toutes les localites peuplees (>= 500 hab) depuis GeoNames cities500.zip."""
    if not cache_path.exists() or cache_path.stat().st_size == 0:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        print(f"📥 [Maillage 0.1°] Telechargement GeoNames cities500 -> {cache_path}...", flush=True)
        r = requests.get(GEONAMES_CITIES500_URL, timeout=60)
        r.raise_for_status()
        with tempfile.NamedTemporaryFile(dir=cache_path.parent, delete=False, suffix=".tmp") as tf:
            tf.write(r.content)
            tmp_path = Path(tf.name)
        tmp_path.replace(cache_path)

    coords: List[Tuple[float, float]] = []
    with zipfile.ZipFile(cache_path, "r") as zf:
        with zf.open("cities500.txt") as f:
            for raw_line in f:
                parts = raw_line.decode("utf-8").split("\t")
                if len(parts) < 15:
                    continue
                coords.append((float(parts[4]), float(parts[5])))

    if not coords:
        raise RuntimeError(f"Aucune localite extraite de {cache_path}")
    return coords


def _mark_coords_on_tiles(coords: Iterable[Tuple[float, float]], pad_deg: float = 0.0) -> np.ndarray:
    """Retourne un masque booleen (180, 360) des tuiles 1°x1° touchees par les coordonnees."""
    mask = np.zeros((N_TILES_Y, N_TILES_X), dtype=bool)
    offsets = (0.0,) if pad_deg <= 0.0 else (-pad_deg, 0.0, pad_deg)
    for lat, lon in coords:
        for dlat in offsets:
            la = max(-89.99, min(89.99, lat + dlat))
            ty = min(N_TILES_Y - 1, max(0, int(np.floor(90.0 - la))))
            for dlon in offsets:
                lo = ((lon + dlon + 180.0) % 360.0) - 180.0
                tx = min(N_TILES_X - 1, max(0, int(np.floor(lo + 180.0))))
                mask[ty, tx] = True
    return mask


def _fill_enclosed_land_holes(
    mask: np.ndarray,
    land_mask: np.ndarray,
    min_neighbors: int = 3,
    iterations: int = 2,
) -> np.ndarray:
    """Comble les tuiles terrestres enclavees (ex: massifs montagneux) entourees de >= min_neighbors tuiles HR."""
    out = mask.copy()
    for _ in range(iterations):
        up = np.roll(out, 1, axis=0).astype(np.int32)
        up[0, :] = 0
        down = np.roll(out, -1, axis=0).astype(np.int32)
        down[-1, :] = 0
        left = np.roll(out, 1, axis=1).astype(np.int32)
        right = np.roll(out, -1, axis=1).astype(np.int32)
        nb = up + down + left + right
        out |= (nb >= min_neighbors) & land_mask
    return out


def build_variable_mesh_0p1(
    cache_path: Path = DEFAULT_CACHE_PATH,
    coastlines_path: Path = DEFAULT_COASTLINES_PATH,
    geonames_cache: Path = DEFAULT_GEONAMES_CACHE,
) -> Dict[str, Any]:
    """Construit le masque maillage variable 1°x1° (v2 zones habitees + iles) et le sauvegarde en cache .npz."""
    del coastlines_path  # Conserve dans la signature pour compatibilite d'appel
    lsm = _fetch_ecmwf_0p1_lsm()
    if lsm.shape != (N_LAT_GRID, N_LON_GRID):
        raise RuntimeError(f"Forme LSM inattendue : {lsm.shape} (attendu {(N_LAT_GRID, N_LON_GRID)})")

    # 1. Projection exacte du LSM ECMWF 0.1° sur les 180 x 360 tuiles de 1° x 1° (sans sur-dilatation oceanique)
    tile_lsm = (lsm[:1800, :] > 0.0).reshape(N_TILES_Y, 10, N_TILES_X, 10).any(axis=(1, 3))

    # 2. Localites peuplees GeoNames cities500 + halo terrestre 0.40° (~44 km) filtre par LSM
    cities = _load_geonames_cities500(geonames_cache)
    pop_exact = _mark_coords_on_tiles(cities, pad_deg=0.0)
    pop_halo = _mark_coords_on_tiles(cities, pad_deg=0.40) & tile_lsm

    # 3. Liste de garde explicite (micro-iles, atolls, avant-postes arctiques/austraux < 500 hab)
    guard_coords = [(la, lo) for name, la, lo in ISLAND_GUARD_COORDS if "Point Nemo" not in name]
    guard_mask = _mark_coords_on_tiles(guard_coords, pad_deg=0.15)

    # 4. Union + comblement des poches terrestres enclavees
    tile_mask_bool = _fill_enclosed_land_holes(
        pop_exact | pop_halo | guard_mask,
        tile_lsm,
        min_neighbors=3,
        iterations=2,
    )
    tile_mask = tile_mask_bool.astype(np.uint8)

    # Construction de active_indices et tile_offsets
    tile_offsets = np.zeros((N_TILES_Y, N_TILES_X), dtype=np.int32)
    active_chunks: List[np.ndarray] = []
    cur_off = 0

    dy_hr, dx_hr = np.meshgrid(np.arange(10, dtype=np.int32), np.arange(10, dtype=np.int32), indexing="ij")
    dy_hr = dy_hr.ravel()
    dx_hr = dx_hr.ravel()
    dy_lr = np.array([2, 2, 7, 7], dtype=np.int32)
    dx_lr = np.array([2, 7, 2, 7], dtype=np.int32)

    for ty in range(N_TILES_Y):
        y_base = ty * 10
        for tx in range(N_TILES_X):
            x_base = tx * 10
            tile_offsets[ty, tx] = cur_off
            if tile_mask[ty, tx]:
                idx = (y_base + dy_hr) * N_LON_GRID + (x_base + dx_hr)
                cur_off += 100
            else:
                idx = (y_base + dy_lr) * N_LON_GRID + (x_base + dx_lr)
                cur_off += 4
            active_chunks.append(idx)

    active_indices = np.concatenate(active_chunks).astype(np.int32)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(
        cache_path,
        mesh_version=np.int32(MESH_SCHEMA_VERSION),
        tile_mask=tile_mask,
        tile_offsets=tile_offsets,
        active_indices=active_indices,
    )

    return {
        "tile_mask": tile_mask,
        "tile_offsets": tile_offsets,
        "active_indices": active_indices,
    }


def load_or_build_variable_mesh_0p1(
    cache_path: Path = DEFAULT_CACHE_PATH,
    rebuild: bool = False,
) -> Dict[str, Any]:
    if not rebuild and cache_path.exists():
        data = np.load(cache_path)
        cached_ver = int(data["mesh_version"]) if "mesh_version" in data.files else 1
        if cached_ver == MESH_SCHEMA_VERSION:
            return {
                "tile_mask": data["tile_mask"],
                "tile_offsets": data["tile_offsets"],
                "active_indices": data["active_indices"],
            }
        print(
            f"♻️ [Maillage 0.1°] Masque cache v{cached_ver} obsolete -> reconstruction v{MESH_SCHEMA_VERSION}...",
            flush=True,
        )
    return build_variable_mesh_0p1(cache_path=cache_path)


def lookup_point_index(
    lat: float,
    lon: float,
    tile_mask: np.ndarray,
    tile_offsets: np.ndarray,
) -> Tuple[int, float, float, bool]:
    """
    Formule exacte O(1) de lecture client pour un point GPS (lat, lon) :
      Retourne (point_index, grid_lat, grid_lon, is_high_res_0p1).
    """
    lat_c = max(-89.99, min(89.99, float(lat)))
    lon_w = ((float(lon) + 180.0) % 360.0) - 180.0

    gy = min(N_TILES_Y * 10 - 1, max(0, round_half_up_int((90.0 - lat_c) * 10.0)))
    gx = round_half_up_int((lon_w + 180.0) * 10.0) % (N_TILES_X * 10)
    ty_hr = gy // 10
    tx_hr = gx // 10

    if bool(tile_mask[ty_hr, tx_hr]):
        dy = gy % 10
        dx = gx % 10
        base_off = int(tile_offsets[ty_hr, tx_hr])
        local_idx = dy * 10 + dx
        grid_lat = 90.0 - gy * 0.1
        grid_lon = -180.0 + gx * 0.1
        return base_off + local_idx, grid_lat, grid_lon, True

    ty = min(N_TILES_Y - 1, max(0, int(np.floor(90.0 - lat_c))))
    tx = min(N_TILES_X - 1, max(0, int(np.floor(lon_w + 180.0))))
    base_off = int(tile_offsets[ty, tx])
    is_hr = bool(tile_mask[ty, tx])

    lat_in_tile = (90.0 - lat_c) - ty
    lon_in_tile = (lon_w + 180.0) - tx

    if is_hr:
        dy = min(9, max(0, round_half_up_int(lat_in_tile * 10.0)))
        dx = min(9, max(0, round_half_up_int(lon_in_tile * 10.0)))
        local_idx = dy * 10 + dx
        grid_lat = 90.0 - (ty * 10 + dy) * 0.1
        grid_lon = -180.0 + (tx * 10 + dx) * 0.1
    else:
        # 2x2 points dans la tuile aux offsets (2, 7) -> centres 0.25° et 0.75°
        iy = 0 if lat_in_tile < 0.5 else 1
        ix = 0 if lon_in_tile < 0.5 else 1
        local_idx = iy * 2 + ix
        dy = 2 if iy == 0 else 7
        dx = 2 if ix == 0 else 7
        grid_lat = 90.0 - (ty * 10 + dy) * 0.1
        grid_lon = -180.0 + (tx * 10 + dx) * 0.1

    return base_off + local_idx, grid_lat, grid_lon, is_hr


def build_grid_to_0p1_index_map(
    tile_mask: np.ndarray,
    tile_offsets: np.ndarray,
    lats_1d: np.ndarray,
    lons_1d: np.ndarray,
) -> np.ndarray:
    """
    Construit en NumPy vectorise la table de correspondance (len(lats_1d), len(lons_1d)) -> point_index 0.1°
    identique bit a bit a `lookup_point_index(lat, lon)` sur toute grille reguliere lat/lon.
    """
    lats_c = np.clip(np.asarray(lats_1d, dtype=np.float64), -89.99, 89.99)
    lons_w = ((np.asarray(lons_1d, dtype=np.float64) + 180.0) % 360.0) - 180.0

    gy_1d = np.clip(round_half_up((90.0 - lats_c) * 10.0).astype(np.int32), 0, N_TILES_Y * 10 - 1)
    gx_1d = (round_half_up((lons_w + 180.0) * 10.0).astype(np.int32)) % (N_TILES_X * 10)
    ty_hr_1d = gy_1d // 10
    tx_hr_1d = gx_1d // 10
    dy_hr_1d = gy_1d % 10
    dx_hr_1d = gx_1d % 10

    ty_1d = np.clip(np.floor(90.0 - lats_c).astype(np.int32), 0, N_TILES_Y - 1)
    tx_1d = np.clip(np.floor(lons_w + 180.0).astype(np.int32), 0, N_TILES_X - 1)
    lat_in_1d = (90.0 - lats_c) - ty_1d
    lon_in_1d = (lons_w + 180.0) - tx_1d

    dy_fb_1d = np.clip(round_half_up(lat_in_1d * 10.0).astype(np.int32), 0, 9)
    dx_fb_1d = np.clip(round_half_up(lon_in_1d * 10.0).astype(np.int32), 0, 9)
    iy_lr_1d = (lat_in_1d >= 0.5).astype(np.int32)
    ix_lr_1d = (lon_in_1d >= 0.5).astype(np.int32)

    is_hr_rounded = tile_mask[ty_hr_1d[:, None], tx_hr_1d[None, :]] != 0
    off_rounded = tile_offsets[ty_hr_1d[:, None], tx_hr_1d[None, :]]
    idx_rounded = off_rounded + (dy_hr_1d[:, None] * 10 + dx_hr_1d[None, :])

    is_hr_fb = tile_mask[ty_1d[:, None], tx_1d[None, :]] != 0
    off_fb = tile_offsets[ty_1d[:, None], tx_1d[None, :]]
    idx_hr_fb = off_fb + (dy_fb_1d[:, None] * 10 + dx_fb_1d[None, :])
    idx_lr_fb = off_fb + (iy_lr_1d[:, None] * 2 + ix_lr_1d[None, :])

    idx_map = np.where(is_hr_rounded, idx_rounded, np.where(is_hr_fb, idx_hr_fb, idx_lr_fb))
    return np.ascontiguousarray(idx_map, dtype=np.int32)


def build_0p25_to_0p1_index_map(
    tile_mask: np.ndarray,
    tile_offsets: np.ndarray,
    n_lat: int = 721,
    n_lon: int = 1440,
) -> np.ndarray:
    """
    Construit en NumPy vectorise la table de correspondance (n_lat * n_lon,) -> point_index 0.1°
    identique bit a bit a `lookup_point_index(90 - 0.25*y, -180 + 0.25*x)`.
    """
    lats_1d = np.clip(90.0 - np.arange(n_lat, dtype=np.float64) * 0.25, -89.99, 89.99)
    lons_1d = ((np.arange(n_lon, dtype=np.float64) * 0.25) % 360.0) - 180.0
    return np.ascontiguousarray(
        build_grid_to_0p1_index_map(tile_mask, tile_offsets, lats_1d, lons_1d).ravel(),
        dtype=np.int32,
    )


DEFAULT_LOOKUP_PROGRAM = "; ".join([
    "lat_c = clamp(lat, -89.99, 89.99)",
    "lon_w = mod(lon + 180, 360) - 180",
    "gy = clamp(round((90 - lat_c) * 10), 0, 1799)",
    "gx = mod(round((lon_w + 180) * 10), 3600)",
    "tid_hr = (gy // 10) * 360 + (gx // 10)",
    "ty = clamp(floor(90 - lat_c), 0, 179)",
    "tx = clamp(floor(lon_w + 180), 0, 359)",
    "tid = ty * 360 + tx",
    "lat_t = (90 - lat_c) - ty",
    "lon_t = (lon_w + 180) - tx",
    "idx_hr_fb = tile_offset(tid) + clamp(round(lat_t * 10), 0, 9) * 10 + clamp(round(lon_t * 10), 0, 9)",
    "idx_lr = tile_offset(tid) + (lat_t < 0.5 ? 0 : 1) * 2 + (lon_t < 0.5 ? 0 : 1)",
    "is_hr = tile_tier(tid_hr) > 0 ? 1 : (tile_tier(tid) > 0 ? 1 : 0)",
    "idx = tile_tier(tid_hr) > 0 ? (tile_offset(tid_hr) + (gy % 10) * 10 + (gx % 10)) : (tile_tier(tid) > 0 ? idx_hr_fb : idx_lr)",
])


class _FormulaParser:
    """Evaluateur de reference du DSL `lookup_program` (identique a MeshFormulaEvaluator.kt)."""

    _TOKEN_RE = re.compile(
        r"\s*(?:(\d+(?:\.\d+)?)|([A-Za-z_][A-Za-z0-9_]*)|(//|==|!=|<=|>=|&&|\|\||[+\-*/%()?:,<>!]))"
    )

    def __init__(self, expr: str, env: Dict[str, float], funcs: Dict[str, Any]) -> None:
        self.tokens: List[Tuple[str, str]] = []
        pos = 0
        while pos < len(expr):
            if expr[pos].isspace():
                pos += 1
                continue
            m = self._TOKEN_RE.match(expr, pos)
            if not m:
                raise ValueError(f"Jeton invalide dans lookup_program a pos {pos}: {expr[pos:]!r}")
            pos = m.end()
            if m.group(1) is not None:
                self.tokens.append(("NUM", m.group(1)))
            elif m.group(2) is not None:
                self.tokens.append(("ID", m.group(2)))
            else:
                self.tokens.append(("OP", m.group(3)))
        self.pos = 0
        self.env = env
        self.funcs = funcs

    def _peek(self) -> Optional[Tuple[str, str]]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else None

    def _consume(self, expected: Optional[str] = None) -> Tuple[str, str]:
        tok = self._peek()
        if tok is None or (expected is not None and tok[1] != expected):
            raise ValueError(f"Attendu {expected!r}, recu {tok!r}")
        self.pos += 1
        return tok

    def parse(self) -> float:
        val = self._parse_ternary()
        if self._peek() is not None:
            raise ValueError(f"Jeton inattendu en fin d'expression: {self._peek()!r}")
        return val

    def _skip_ternary(self) -> None:
        depth = 0
        while self.pos < len(self.tokens):
            t, v = self.tokens[self.pos]
            if v == "(":
                depth += 1
            elif v == ")":
                if depth == 0:
                    break
                depth -= 1
            elif depth == 0 and v == ":":
                break
            self.pos += 1

    def _parse_ternary(self) -> float:
        cond = self._parse_or()
        if self._peek() == ("OP", "?"):
            self._consume("?")
            if cond != 0.0:
                then_val = self._parse_ternary()
                self._consume(":")
                # Sauter la branche else sans l'evaluer (court-circuit)
                depth = 0
                while self.pos < len(self.tokens):
                    _, v = self.tokens[self.pos]
                    if v == "(":
                        depth += 1
                    elif v == ")":
                        if depth == 0:
                            break
                        depth -= 1
                    elif depth == 0 and v in (":", ","):
                        break
                    self.pos += 1
                return then_val
            else:
                # Sauter la branche then jusqu'au ':' de meme niveau
                depth = 0
                q_depth = 0
                while self.pos < len(self.tokens):
                    _, v = self.tokens[self.pos]
                    if v == "(":
                        depth += 1
                    elif v == ")":
                        depth -= 1
                    elif depth == 0:
                        if v == "?":
                            q_depth += 1
                        elif v == ":":
                            if q_depth == 0:
                                break
                            q_depth -= 1
                    self.pos += 1
                self._consume(":")
                return self._parse_ternary()
        return cond

    def _parse_or(self) -> float:
        val = self._parse_and()
        while self._peek() == ("OP", "||"):
            self._consume("||")
            rhs = self._parse_and()
            val = 1.0 if (val != 0.0 or rhs != 0.0) else 0.0
        return val

    def _parse_and(self) -> float:
        val = self._parse_eq()
        while self._peek() == ("OP", "&&"):
            self._consume("&&")
            rhs = self._parse_eq()
            val = 1.0 if (val != 0.0 and rhs != 0.0) else 0.0
        return val

    def _parse_eq(self) -> float:
        val = self._parse_rel()
        while self._peek() in (("OP", "=="), ("OP", "!=")):
            _, op = self._consume()
            rhs = self._parse_rel()
            val = 1.0 if ((val == rhs) if op == "==" else (val != rhs)) else 0.0
        return val

    def _parse_rel(self) -> float:
        val = self._parse_add()
        while self._peek() in (("OP", "<"), ("OP", "<="), ("OP", ">"), ("OP", ">=")):
            _, op = self._consume()
            rhs = self._parse_add()
            if op == "<":
                val = 1.0 if val < rhs else 0.0
            elif op == "<=":
                val = 1.0 if val <= rhs else 0.0
            elif op == ">":
                val = 1.0 if val > rhs else 0.0
            else:
                val = 1.0 if val >= rhs else 0.0
        return val

    def _parse_add(self) -> float:
        val = self._parse_mul()
        while self._peek() in (("OP", "+"), ("OP", "-")):
            _, op = self._consume()
            rhs = self._parse_mul()
            val = val + rhs if op == "+" else val - rhs
        return val

    def _parse_mul(self) -> float:
        val = self._parse_unary()
        while self._peek() in (("OP", "*"), ("OP", "/"), ("OP", "//"), ("OP", "%")):
            _, op = self._consume()
            rhs = self._parse_unary()
            if op == "*":
                val *= rhs
            elif op == "/":
                val /= rhs
            elif op == "//":
                val = math.floor(val / rhs)
            else:
                val %= rhs
        return val

    def _parse_unary(self) -> float:
        tok = self._peek()
        if tok in (("OP", "-"), ("OP", "+"), ("OP", "!")):
            _, op = self._consume()
            v = self._parse_unary()
            if op == "-":
                return -v
            if op == "!":
                return 1.0 if v == 0.0 else 0.0
            return v
        return self._parse_primary()

    def _parse_primary(self) -> float:
        tok = self._peek()
        if tok is None:
            raise ValueError("Fin d'expression inattendue")
        kind, val = tok
        if kind == "NUM":
            self._consume()
            return float(val)
        if kind == "OP" and val == "(":
            self._consume("(")
            res = self._parse_ternary()
            self._consume(")")
            return res
        if kind == "ID":
            self._consume()
            if self._peek() == ("OP", "("):
                self._consume("(")
                args: List[float] = []
                if self._peek() != ("OP", ")"):
                    args.append(self._parse_ternary())
                    while self._peek() == ("OP", ","):
                        self._consume(",")
                        args.append(self._parse_ternary())
                self._consume(")")
                if val not in self.funcs:
                    raise ValueError(f"Fonction inconnue: {val}")
                return float(self.funcs[val](*args))
            if val not in self.env:
                raise ValueError(f"Variable inconnue: {val}")
            return float(self.env[val])
        raise ValueError(f"Jeton inattendu: {tok!r}")


def eval_lookup_program(
    program: str,
    lat: float,
    lon: float,
    tile_mask: np.ndarray,
    tile_offsets: np.ndarray,
) -> Tuple[int, bool]:
    """Evalue un `lookup_program` sur un point (lat, lon) avec le meme DSL que le client Android."""
    flat_mask = tile_mask.ravel()
    flat_offs = tile_offsets.ravel()
    n_tiles = int(flat_mask.size)

    def _tile_tier(tid: float) -> float:
        i = int(tid)
        if 0 <= i < n_tiles:
            return float(int(flat_mask[i]))
        return 0.0

    def _tile_offset(tid: float) -> float:
        i = int(tid)
        if 0 <= i < n_tiles:
            return float(int(flat_offs[i]))
        return 0.0

    env: Dict[str, float] = {
        "lat": float(lat),
        "lon": float(lon),
        "n_tiles_lat": float(tile_mask.shape[0]),
        "n_tiles_lon": float(tile_mask.shape[1]),
        "tile_deg": 1.0,
        "hr_step_deg": 0.1,
        "lr_step_deg": 0.5,
        "origin_lat": 90.0,
        "origin_lon": -180.0,
    }
    funcs: Dict[str, Any] = {
        "floor": math.floor,
        "ceil": math.ceil,
        "round": round_half_up_scalar,
        "round_even": round,
        "clamp": lambda x, lo, hi: min(hi, max(lo, x)),
        "min": min,
        "max": max,
        "abs": abs,
        "sqrt": math.sqrt,
        "sin": math.sin,
        "cos": math.cos,
        "rad": math.radians,
        "mod": lambda a, b: (lambda r: r + b if r < 0.0 else r)(a % b),
        "tile_tier": _tile_tier,
        "is_hr": lambda tid: 1.0 if _tile_tier(tid) > 0.0 else 0.0,
        "tile_offset": _tile_offset,
    }

    last_val = 0.0
    for raw_stmt in program.split(";"):
        stmt = raw_stmt.strip()
        if not stmt:
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)\s*(.+)$", stmt)
        if m:
            var_name, rhs = m.group(1), m.group(2)
            last_val = _FormulaParser(rhs, env, funcs).parse()
            env[var_name] = last_val
        else:
            last_val = _FormulaParser(stmt, env, funcs).parse()

    idx = int(env.get("idx", last_val))
    is_hr = bool(env.get("is_hr", 0.0) != 0.0)
    return idx, is_hr


def build_metadata_mesh_descriptor(tile_mask: np.ndarray, active_indices: np.ndarray) -> Dict[str, Any]:
    """Genere le descripteur JSON + bitmask 8100 octets + programme executable de lecture pour Android."""
    flat_bits = tile_mask.ravel()
    packed = np.packbits(flat_bits, bitorder="little")
    b64_mask = base64.b64encode(packed.tobytes()).decode("ascii")

    return {
        "mesh_type": "variable_tile_1deg_0p1_0p5",
        "tile_deg": 1.0,
        "n_tiles_lat": N_TILES_Y,
        "n_tiles_lon": N_TILES_X,
        "hr_step_deg": 0.1,
        "hr_points_per_tile": 100,
        "lr_step_deg": 0.5,
        "lr_offsets_in_tile": [2, 7],
        "lr_points_per_tile": 4,
        "bits_per_tile": 1,
        "tier_points_per_tile": [4, 100],
        "origin_lat": 90.0,
        "origin_lon": -180.0,
        "wrap_lon": True,
        "total_points": int(active_indices.size),
        "tile_mask_bitorder": "little",
        "tile_mask_bitset_b64": b64_mask,
        "lookup_program": DEFAULT_LOOKUP_PROGRAM,
        "lookup_formula": (
            "gy = clamp(round((90 - lat_c) * 10), 0, 1799); "
            "gx = round((lon_w + 180) * 10) mod 3600; "
            "ty_hr = gy // 10; tx_hr = gx // 10; tid_hr = ty_hr * 360 + tx_hr; "
            "if is_hr(tid_hr): idx = base(tid_hr) + (gy % 10) * 10 + (gx % 10); "
            "else: ty = clamp(floor(90 - lat_c), 0, 179); tx = clamp(floor(lon_w + 180), 0, 359); "
            "tid = ty * 360 + tx; iy = (90 - lat_c - ty) < 0.5 ? 0 : 1; ix = (lon_w + 180 - tx) < 0.5 ? 0 : 1; "
            "idx = base(tid) + iy * 2 + ix; byte_offset = idx * point_byte_size;"
        ),
    }


def plot_variable_mesh(
    tile_mask: np.ndarray,
    active_indices: np.ndarray,
    out_png: Path,
    show: bool = False,
) -> None:
    import matplotlib
    if not show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import ListedColormap

    n_hr_tiles = int(tile_mask.sum())
    n_lr_tiles = int(N_TILES - n_hr_tiles)
    n_pts = int(active_indices.size)
    est_short_gb = (n_pts * 2397) / (1024 ** 3)
    est_med_gb = (n_pts * 2601) / (1024 ** 3)

    cmap = ListedColormap(["#0b3954", "#f4a261"])
    extent_world = [-180.0, 180.0, -90.0, 90.0]

    fig, axes = plt.subplots(2, 2, figsize=(16, 10), dpi=160)
    fig.suptitle(
        f"Maillage Variable IFS 0.1° v{MESH_SCHEMA_VERSION} (Zones habitees+Iles) / 0.5° (Oceans+Deserts+Poles) — "
        f"{n_pts:,} pts ({n_pts / 6_480_000 * 100:.1f}% de 0.1°) | "
        f"HR: {n_hr_tiles:,}/{N_TILES:,} | Short: {est_short_gb:.2f} Go | Med: {est_med_gb:.2f} Go",
        fontsize=11.5,
        fontweight="bold",
    )

    def _draw_panel(ax, lon_min, lon_max, lat_min, lat_max, title):
        ax.imshow(
            tile_mask[::-1, :],
            origin="lower",
            extent=extent_world,
            cmap=cmap,
            interpolation="nearest",
            aspect="auto",
        )
        ax.set_xlim(lon_min, lon_max)
        ax.set_ylim(lat_min, lat_max)
        ax.set_title(title)
        ax.set_xlabel("Longitude (°E)")
        ax.set_ylabel("Latitude (°N)")
        ax.grid(True, alpha=0.25, color="white", linewidth=0.4)

        # Marquer les points de garde dans la fenetre
        for name, la, lo in ISLAND_GUARD_COORDS:
            if lon_min <= lo <= lon_max and lat_min <= la <= lat_max:
                color = "#00f5d4" if "Point Nemo" not in name else "#ff006e"
                ax.plot(lo, la, "o", markersize=3.5, color=color, markeredgecolor="black", markeredgewidth=0.4)

    _draw_panel(axes[0, 0], -180, 180, -90, 90, f"Monde entier — Orange=0.1° ({n_hr_tiles:,}), Bleu=0.5° ({n_lr_tiles:,})")
    _draw_panel(axes[0, 1], -180, -105, -35, 10, "Zoom Pacifique Sud / Polynesie (Micro-iles & Atolls)")
    _draw_panel(axes[1, 0], -85, -45, 5, 38, "Zoom Antilles / Bermudes / Atlantique Ouest")
    _draw_panel(axes[1, 1], -35, 25, 25, 68, "Zoom Europe / Acores / Madere / Canaries / Feroe")

    plt.tight_layout(rect=[0, 0, 1, 0.95])
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=160)
    if show:
        plt.show()
    plt.close(fig)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generateur et visualiseur du maillage variable IFS 0.1°.")
    parser.add_argument("--rebuild", action="store_true", help="Forcer la reconstruction depuis ECMWF LSM 0p1")
    parser.add_argument("--plot", action="store_true", help="Sauvegarder le plot de verification PNG")
    parser.add_argument("--show", action="store_true", help="Afficher le plot (implique --plot)")
    args = parser.parse_args()

    mesh = load_or_build_variable_mesh_0p1(rebuild=args.rebuild)
    tile_mask = mesh["tile_mask"]
    tile_offsets = mesh["tile_offsets"]
    active_indices = mesh["active_indices"]

    n_hr = int(tile_mask.sum())
    n_pts = int(active_indices.size)
    est_short_gb = (n_pts * 2397) / (1024 ** 3)
    est_med_gb = (n_pts * 2601) / (1024 ** 3)
    est_mid_raw_gb = (n_pts * 49 * 66) / (1024 ** 3)
    desc = build_metadata_mesh_descriptor(tile_mask, active_indices)

    print("=" * 88)
    print(f"MAILLAGE VARIABLE IFS 0.1° v{MESH_SCHEMA_VERSION} (ZONES HABITEES + ILES) / 0.5° (RESTE)")
    print("=" * 88)
    print(f"  • Tuiles 1°x1° HR (0.1°) : {n_hr:,} / {N_TILES:,} ({n_hr / N_TILES * 100:.1f}%)")
    print(f"  • Points actifs totaux   : {n_pts:,} (vs 6,483,600 -> {(1 - n_pts / 6_483_600) * 100:.1f}% d'economie)")
    print(f"  • Taille Short .bin (72h): {est_short_gb:.2f} Go (vs ~14.5 Go brut)")
    print(f"  • Taille Med .bin (192h) : {est_med_gb:.2f} Go | data_mid_raw.npy: {est_mid_raw_gb:.2f} Go")
    print(f"  • Bitmask metadata.json  : {len(desc['tile_mask_bitset_b64'])} chars base64 (8,100 octets bruts)")

    # Verification stricte des iles et du Point Nemo
    print("\nVerification lookup O(1) sur les iles cles :")
    for name, la, lo in ISLAND_GUARD_COORDS:
        idx, gla, glo, is_hr = lookup_point_index(la, lo, tile_mask, tile_offsets)
        if "Point Nemo" in name:
            assert not is_hr, "Point Nemo devrait etre en Basse Resolution 0.5°"
        else:
            assert is_hr, f"Ile manquee en 0.1° : {name} ({la}, {lo})"
        if name in ("Tahiti", "Bora-Bora", "La Reunion", "Acores (Flores)", "Paris", "Point Nemo (Ocean pur)"):
            print(f"  • {name:26s} -> idx={idx:7d} | grille=({gla:6.1f}, {glo:6.1f}) | {'0.1° HR' if is_hr else '0.5° LR'}")
    print("  ✓ Toutes les iles de garde sont 100% couvertes en 0.1° HR !")

    # Verification stricte des zones habitees reculees (HR) et zones inhabitees (LR)
    inhabited_checks = [
        ("Chamonix", 45.92, 6.87),
        ("Ushuaia", -54.80, -68.30),
        ("Tromso", 69.65, 18.96),
        ("Reykjavik", 64.14, -21.94),
        ("Nuuk", 64.18, -51.72),
        ("Tamanrasset", 22.78, 5.52),
        ("Alice Springs", -23.70, 133.88),
        ("Lhasa", 29.65, 91.10),
        ("Yakutsk", 62.03, 129.73),
        ("Manaus", -3.12, -60.02),
        ("Queenstown", -45.03, 168.66),
        ("Banff", 51.18, -115.57),
    ]
    for name, la, lo in inhabited_checks:
        _, _, _, is_hr = lookup_point_index(la, lo, tile_mask, tile_offsets)
        assert is_hr, f"Zone habitee manquee en 0.1° : {name} ({la}, {lo})"

    uninhabited_checks = [
        ("Antarctique (McMurdo)", -77.85, 166.67),
        ("Centre Groenland (glace)", 72.50, -40.00),
        ("Centre Sahara Tanezrouft", 24.50, -3.50),
    ]
    for name, la, lo in uninhabited_checks:
        _, _, _, is_hr = lookup_point_index(la, lo, tile_mask, tile_offsets)
        assert not is_hr, f"Zone inhabitee attendue en 0.5° LR : {name} ({la}, {lo})"
    print("  ✓ Verifications zones habitees (12/12 HR) et zones inhabitees (3/3 LR) OK !")

    # Verification parite stricte entre lookup_point_index et eval_lookup_program (DSL)
    parity_coords = (
        [(la, lo) for _, la, lo in ISLAND_GUARD_COORDS]
        + [(la, lo) for _, la, lo in inhabited_checks]
        + [(la, lo) for _, la, lo in uninhabited_checks]
        + [
            (49.014, 1.944),
            (49.014, -179.96),
            (0.0, 180.0),
            (0.0, -180.0),
            (89.99, 0.0),
            (-89.99, 179.99),
        ]
    )
    for la, lo in parity_coords:
        ref_idx, _, _, ref_hr = lookup_point_index(la, lo, tile_mask, tile_offsets)
        dsl_idx, dsl_hr = eval_lookup_program(desc["lookup_program"], la, lo, tile_mask, tile_offsets)
        assert dsl_idx == ref_idx and dsl_hr == ref_hr, (
            f"Divergence DSL sur ({la}, {lo}): ref=({ref_idx}, {ref_hr}) != dsl=({dsl_idx}, {dsl_hr})"
        )
    print(f"  ✓ Parite DSL lookup_program 100% identique ({len(parity_coords)}/{len(parity_coords)} points) !")

    if args.plot or args.show:
        plot_variable_mesh(tile_mask, active_indices, DEFAULT_PLOT_PATH, show=args.show)
        print(f"\n  • Plot sauvegarde : {DEFAULT_PLOT_PATH}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
