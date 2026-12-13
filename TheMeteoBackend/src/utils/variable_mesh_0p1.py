#!/usr/bin/env python3
"""
Generateur de masque maillage variable pour ECMWF IFS 0.1° (Terres + Iles en 0.1° / Oceans en 0.5°) :
  - Grille tuilee 1° x 1° (180 x 360 = 64 800 tuiles)
  - Tuile HR (bit=1) : 10 x 10 = 100 points natifs 0.1° (terres, cotes, iles, archipels)
  - Tuile LR (bit=0) :  2 x  2 =   4 points natifs 0.1° (grand large pur, pas de 0.5°)
  - Protection stricte des iles via 3 sources :
      1. Masque LSM natif 0p1 ECMWF (dilate de +-1 maille 0.1°)
      2. Sommets cotiers de globe_web/static/coastlines.json
      3. Liste de garde explicite d'iles et micro-atolls isoles (ISLAND_GUARD_COORDS)
"""

import argparse
import base64
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import eccodes
import numpy as np
import requests

try:
    from src.utils.rounding import round_half_up_int
except ImportError:
    try:
        from utils.rounding import round_half_up_int
    except ImportError:
        from .rounding import round_half_up_int

PROJECT_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = PROJECT_ROOT / "TheMeteoBackend"
DEFAULT_CACHE_PATH = BACKEND_ROOT / "data" / "ifs_0p1_mesh_mask.npz"
DEFAULT_COASTLINES_PATH = PROJECT_ROOT / "globe_web" / "static" / "coastlines.json"
DEFAULT_PLOT_PATH = PROJECT_ROOT / "poc_ifs_0p1_c" / "ifs_0p1_variable_mesh_plot.png"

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
    # Atlantique Nord & Arctique
    ("Torshavn (Feroe)", 62.01, -6.77),
    ("Reykjavik (Islande)", 64.14, -21.94),
    ("Jan Mayen", 70.98, -8.49),
    ("Svalbard (Longyearbyen)", 78.22, 15.65),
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


def _mark_lat_lon_on_tiles(tile_mask: np.ndarray, lat: float, lon: float, pad_deg: float = 0.25) -> None:
    """Marque la tuile 1°x1° (et ses voisines si proche d'un bord) comme Haute Resolution."""
    for dlat in (-pad_deg, 0.0, pad_deg):
        la = max(-89.99, min(89.99, lat + dlat))
        ty = min(N_TILES_Y - 1, max(0, int(np.floor(90.0 - la))))
        for dlon in (-pad_deg, 0.0, pad_deg):
            lo = ((lon + dlon + 180.0) % 360.0) - 180.0
            tx = min(N_TILES_X - 1, max(0, int(np.floor(lo + 180.0))))
            tile_mask[ty, tx] = 1


def build_variable_mesh_0p1(
    cache_path: Path = DEFAULT_CACHE_PATH,
    coastlines_path: Path = DEFAULT_COASTLINES_PATH,
) -> Dict[str, Any]:
    """Construit le masque maillage variable 1°x1° et le sauvegarde en cache .npz."""
    lsm = _fetch_ecmwf_0p1_lsm()
    if lsm.shape != (N_LAT_GRID, N_LON_GRID):
        raise RuntimeError(f"Forme LSM inattendue : {lsm.shape} (attendu {(N_LAT_GRID, N_LON_GRID)})")

    # 1. Source LSM ECMWF 0.1° (tout pixel > 0.0 dilate de +-1 maille 0.1°)
    land_0p1 = (lsm > 0.0)
    dilated = land_0p1.copy()
    for dy in (-1, 0, 1):
        shifted_y = np.roll(land_0p1, dy, axis=0)
        if dy == -1:
            shifted_y[-1, :] = False
        elif dy == 1:
            shifted_y[0, :] = False
        for dx in (-1, 0, 1):
            dilated |= np.roll(shifted_y, dx, axis=1)

    # Projection sur les 180 x 360 tuiles de 1° x 1° (y=0..1799)
    tile_mask = dilated[:1800, :].reshape(N_TILES_Y, 10, N_TILES_X, 10).any(axis=(1, 3)).astype(np.uint8)

    # 2. Source coastlines.json (traits de cote mondiaux)
    if coastlines_path.exists():
        coast_data = json.loads(coastlines_path.read_text(encoding="utf-8"))
        for poly in coast_data:
            for pt in poly:
                if len(pt) >= 2:
                    _mark_lat_lon_on_tiles(tile_mask, float(pt[0]), float(pt[1]), pad_deg=0.15)

    # 3. Source liste de garde explicite des micro-iles
    for name, lat, lon in ISLAND_GUARD_COORDS:
        if "Point Nemo" in name:
            continue
        _mark_lat_lon_on_tiles(tile_mask, lat, lon, pad_deg=0.25)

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
        return {
            "tile_mask": data["tile_mask"],
            "tile_offsets": data["tile_offsets"],
            "active_indices": data["active_indices"],
        }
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


def build_metadata_mesh_descriptor(tile_mask: np.ndarray, active_indices: np.ndarray) -> Dict[str, Any]:
    """Genere le descripteur JSON + bitmask 8100 octets + formule de lecture pour Android."""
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
        "total_points": int(active_indices.size),
        "tile_mask_bitorder": "little",
        "tile_mask_bitset_b64": b64_mask,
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
    est_bin_gb = (n_pts * 2397) / (1024 ** 3)

    cmap = ListedColormap(["#0b3954", "#f4a261"])
    extent_world = [-180.0, 180.0, -90.0, 90.0]

    fig, axes = plt.subplots(2, 2, figsize=(16, 10), dpi=160)
    fig.suptitle(
        f"Maillage Variable IFS 0.1° (Terres+Iles) / 0.5° (Oceans) — "
        f"{n_pts:,} pts ({n_pts / 6_480_000 * 100:.1f}% de la grille 0.1°) | "
        f"Tuiles HR: {n_hr_tiles:,}/{N_TILES:,} | .bin 72h estime: {est_bin_gb:.2f} Go",
        fontsize=12,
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
    est_bin_gb = (n_pts * 2397) / (1024 ** 3)
    desc = build_metadata_mesh_descriptor(tile_mask, active_indices)

    print("=" * 88)
    print("MAILLAGE VARIABLE IFS 0.1° (TERRES + ILES) / 0.5° (OCEANS)")
    print("=" * 88)
    print(f"  • Tuiles 1°x1° HR (0.1°) : {n_hr:,} / {N_TILES:,} ({n_hr / N_TILES * 100:.1f}%)")
    print(f"  • Points actifs totaux   : {n_pts:,} (vs 6,483,600 -> {(1 - n_pts / 6_483_600) * 100:.1f}% d'economie)")
    print(f"  • Taille .bin 72h estimee: {est_bin_gb:.2f} Go (vs ~14.5 Go brut)")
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

    if args.plot or args.show:
        plot_variable_mesh(tile_mask, active_indices, DEFAULT_PLOT_PATH, show=args.show)
        print(f"\n  • Plot sauvegarde : {DEFAULT_PLOT_PATH}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
