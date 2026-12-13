#!/usr/bin/env python3
"""
Système de Validation Continue AIFS — Contrôle Qualité Météorologique
Vérification stricte sur 1 point de référence : Paris (48.85°N, 2.35°E)

Critères de cohérence physique :
  • Température T2m : [0.0°C .. 45.0°C] (pas de température négative à Paris en été/automne)
  • Vent moyen      : <= 100.0 km/h
  • Rafales max     : <= 130.0 km/h
  • Pression MSLP   : [970.0 hPa .. 1050.0 hPa] (pas de 0.0 hPa)
  • Précipitations  : [0.0 mm .. 150.0 mm]
  • Risque pluie PoP: [0% .. 100%]
"""

import sys
import struct
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional

try:
    import numpy as np
except ImportError:
    np = None

try:
    from src.utils.rounding import round_half_up_int
except ImportError:
    from utils.rounding import round_half_up_int


PARIS_LAT = 48.85
PARIS_LON = 2.35

# Index des variables dans daily_cube (RAM)
VAR_2T = 0
VAR_2D = 1
VAR_MSL = 2
VAR_10U = 3
VAR_10V = 4
VAR_10FG = 5
VAR_TP = 6


def check_physical_sanity_paris(
    t2m: List[float],
    msl: List[float],
    wspd: List[float],
    gust: List[float],
    tp: List[float],
    pop: List[int],
    context: str = ""
):
    """Vérifie la stricte cohérence physique des données météorologiques de Paris."""
    # 1. Température T2m
    min_t, max_t = min(t2m), max(t2m)
    if min_t < 0.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Température négative anormale à Paris ({context}) : Min T2m={min_t:.1f}°C (Série: {t2m})")
    if max_t > 45.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Température excessive à Paris ({context}) : Max T2m={max_t:.1f}°C (Série: {t2m})")

    # 2. Pression au niveau de la mer MSL
    min_p, max_p = min(msl), max(msl)
    if min_p < 970.0 or max_p > 1050.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Pression MSL aberrante à Paris ({context}) : [{min_p:.1f} .. {max_p:.1f}] hPa (Série: {msl})")

    # 3. Vent & Rafales
    max_w = max(wspd)
    max_g = max(gust)
    if max_w > 100.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Vent moyen excessif à Paris (> 100 km/h) ({context}) : {max_w:.1f} km/h (Série: {wspd})")
    if max_g > 130.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Rafales excessives à Paris (> 130 km/h) ({context}) : {max_g:.1f} km/h (Série: {gust})")

    # 4. Précipitations
    min_tp, max_tp = min(tp), max(tp)
    if min_tp < 0.0 or max_tp > 150.0:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] Précipitations anormales à Paris ({context}) : [{min_tp:.2f} .. {max_tp:.2f}] mm (Série: {tp})")

    # 5. Probabilités de pluie
    min_pop, max_pop = min(pop), max(pop)
    if min_pop < 0 or max_pop > 100:
        raise ValueError(f"❌ [ALERTE PHYSIQUE] PoP% hors limites à Paris ({context}) : [{min_pop} .. {max_pop}]% (Série: {pop})")


# ==============================================================================
# 1. VALIDATION DU CLUSTERING DES SCÉNARIOS
# ==============================================================================

def validate_scenario_clusters(npy_path: Path) -> Dict[str, Any]:
    """Contrôle dimensionnel rapide de la grille des scénarios."""
    if not npy_path.exists():
        raise FileNotFoundError(f"Grille de scénarios NPY introuvable : {npy_path}")

    arr = np.load(npy_path)
    shape = arr.shape
    if len(shape) != 3 or shape[0] != 8 or shape[1] != 1152 or shape[2] != 50:
        raise ValueError(f"Incohérence dimensionnelle des scénarios : {shape} != (8, 1152, 50)")

    min_scen, max_scen = int(np.min(arr)), int(np.max(arr))
    if min_scen < 0 or max_scen >= 5:
        raise ValueError(f"ID scénario hors-limites [0..4] détecté : [{min_scen}..{max_scen}]")

    return {"shape": shape}


# ==============================================================================
# 2. VALIDATION GRILLE MONDIALE NPY VS CUBE SOL (POINT UNIQUE : PARIS)
# ==============================================================================

def validate_forecast_grid_vs_cube(
    forecast_map: np.ndarray,
    day_idx: int,
    daily_cube: np.ndarray,
    day_scenarios: np.ndarray,
    day_num: int,
    step_indices_a: List[int],
    step_indices_b: List[int],
    grib_audit: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Validation ciblée sur 1 SEUL point : Paris (48.85°N, 2.35°E)
    - Affiche tous les scénarios physiques pour Paris avec leurs probabilités
    - Effectue les vérifications physiques (non-négativité, vent réaliste, MSL réaliste)
    - Compare la fidélité mathématique exacte avec le cube des membres
    """
    y_i = round_half_up_int((90.0 - PARIS_LAT) / 0.25)
    x_i = round_half_up_int((PARIS_LON - (-180.0)) / 0.25)

    ty = min(23, y_i // 30)
    tx = min(47, x_i // 30)
    map_idx = ty * 48 + tx
    member_labels = day_scenarios[map_idx, :]
    step_indices = step_indices_a if tx >= 24 else step_indices_b

    unique_scens, counts = np.unique(member_labels, return_counts=True)
    sorted_order = np.argsort(-counts)

    print(f"\n  📍 [VALIDATION J+{day_num}] Scénarios Physiques à Paris (48.85°N, 2.35°E) :")

    n_scens = forecast_map.shape[3]
    for sc_i in range(n_scens):
        scen_k = forecast_map[day_idx, y_i, x_i, sc_i]
        prob_k = float(scen_k["probability"])
        if prob_k <= 0.0:
            continue

        t2m_k = [round(float(v), 1) for v in scen_k["temperature"]]
        msl_k = [round(float(v), 1) for v in scen_k["pressure"]]
        w_k = [round(float(v) * 3.6, 1) for v in scen_k["wind_speed"]]
        gust_k = [round(float(v) * 3.6, 1) for v in scen_k["wind_gust_speed"]]
        tp_k = [round(float(v), 2) for v in scen_k["precipitation"]]
        pop_k = [int(v) for v in scen_k["precipitation_probability"]]

        # 1. Contrôle physique strict
        check_physical_sanity_paris(t2m_k, msl_k, w_k, gust_k, tp_k, pop_k, context=f"J+{day_num} Scénario #{sc_i+1}")

        if sc_i < len(unique_scens):
            sc_id = unique_scens[sorted_order[sc_i]]
            sc_members = np.where(member_labels == sc_id)[0]
            M = len(sc_members)
        else:
            sc_members = np.arange(50)
            M = len(sc_members)

        print(f"     • Scénario #{sc_i + 1} ({prob_k:.0f}%, {M}/50 membres) :")
        print(f"       - T2m : {t2m_k} °C | MSLP : {msl_k} hPa")
        print(f"       - Vent: {w_k} km/h (Rafales: {gust_k} km/h)")
        print(f"       - Pluie: {tp_k} mm (PoP%: {pop_k}%)")

        # 2. Vérification de fidélité mathématique sur le scénario majoritaire (#1)
        if sc_i == 0:
            t2m_members = daily_cube[step_indices, VAR_2T, :, y_i, x_i][:, sc_members]
            tp_members = daily_cube[step_indices, VAR_TP, :, y_i, x_i][:, sc_members]

            i50 = max(0, int(0.50 * (M - 1)))
            s_t2m = np.sort(t2m_members, axis=1)
            med_cube_t2m = [round(float(s_t2m[t, i50]), 1) for t in range(7)]
            med_cube_tp = [round(float(np.median(tp_members[t])), 2) for t in range(7)]
            pop_cube = [round_half_up_int(float(np.mean(tp_members[t] > 0.5)) * 100.0) for t in range(7)]

            delta_t = max(abs(a - b) for a, b in zip(med_cube_t2m, t2m_k))
            delta_tp = max(abs(a - b) for a, b in zip(med_cube_tp, tp_k))
            delta_pop = max(abs(a - b) for a, b in zip(pop_cube, pop_k))

            if delta_t > 0.1 or delta_tp > 0.05 or delta_pop > 1:
                raise ValueError(
                    f"Écart anormal Cube vs Grille à Paris (Jour J+{day_num}) : Delta T={delta_t}°C, Delta TP={delta_tp}mm, Delta PoP={delta_pop}%"
                )

    print(f"     ✓ Paris J+{day_num} validé : Cohérence physique & fidélité mathématique 100% conformes.")
    return {"day_num": day_num, "status": "OK"}


# ==============================================================================
# 3. VALIDATION DU FICHIER BINAIRE FINAL (POINT UNIQUE : PARIS)
# ==============================================================================

def validate_binary_vs_grid(
    bin_path: Path,
    grid_npy_path: Path,
    grib_audit: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    """
    Décode les octets réels du binaire Cloud pour Paris (48.85°N, 2.35°E)
    et valide la cohérence physique ainsi que la conformité Float16 / Int8.
    """
    print("\n" + "=" * 88)
    print(f"🔍 VALIDATION SÉRIALISATION BINAIRE (PARIS) : {bin_path}")
    print("=" * 88)

    if not bin_path.exists():
        raise FileNotFoundError(f"Binaire introuvable : {bin_path}")
    if not grid_npy_path.exists():
        raise FileNotFoundError(f"Grille NPY introuvable : {grid_npy_path}")

    file_size_gb = bin_path.stat().st_size / 1e9
    n_lat, n_lon = 721, 1440
    pt_size = bin_path.stat().st_size // (n_lat * n_lon)
    print(f"📦 Binaire Cloud : {file_size_gb:.2f} Go | Taille par point GPS : {pt_size} octets")

    grid_arr = np.load(grid_npy_path, mmap_mode="r")

    y_idx = round_half_up_int((90.0 - PARIS_LAT) / 0.25)
    x_idx = round_half_up_int((PARIS_LON - (-180.0)) / 0.25)
    offset = (y_idx * n_lon + x_idx) * pt_size

    with open(bin_path, "rb") as f:
        f.seek(offset)
        raw_point_bytes = f.read(pt_size)

    # Décodeur Protobuf compact
    class PReader:
        def __init__(self, b):
            self.b, self.pos = b, 0
        def read_v(self):
            res, shift = 0, 0
            while self.pos < len(self.b):
                b = self.b[self.pos]; self.pos += 1
                res |= (b & 0x7F) << shift
                if not (b & 0x80): break
                shift += 7
            return res
        def read_b(self, l):
            res = self.b[self.pos:self.pos+l]; self.pos += l
            return res

    pr = PReader(raw_point_bytes)
    bin_days = []
    while pr.pos < len(raw_point_bytes):
        tag = pr.read_v()
        if tag == 0: break
        fnum = tag >> 3
        if fnum in [1, 2]: pr.pos += 4
        elif fnum == 3: pr.read_v()
        elif fnum == 4: pr.read_b(pr.read_v())
        elif fnum == 5:
            dbytes = pr.read_b(pr.read_v())
            dpr = PReader(dbytes)
            d_num, sc_list = 0, []
            while dpr.pos < len(dbytes):
                dtag = dpr.read_v()
                if dtag == 0: break
                dfnum = dtag >> 3
                if dfnum == 1: d_num = dpr.read_v()
                elif dfnum in [2, 3]: dpr.read_v()
                elif dfnum == 4:
                    sbytes = dpr.read_b(dpr.read_v())
                    spr = PReader(sbytes)
                    prob, f16, i8, wmo = 0.0, [], [], []
                    while spr.pos < len(sbytes):
                        stag = spr.read_v()
                        if stag == 0: break
                        sfnum = stag >> 3
                        wire_type = stag & 0x07
                        if sfnum == 1:
                            prob = struct.unpack("<f", spr.read_b(4))[0]
                        elif sfnum == 2:
                            spr.read_v()
                        elif sfnum == 3:
                            fb = spr.read_b(spr.read_v())
                            f16 = struct.unpack(f"<{len(fb)//2}e", fb)
                        elif sfnum == 4:
                            pb = spr.read_b(spr.read_v())
                            i8 = struct.unpack(f"<{len(pb)}b", pb)
                        elif sfnum == 5:
                            wb = spr.read_b(spr.read_v())
                            wmo = list(wb)
                        else:
                            if wire_type == 0: spr.read_v()
                            elif wire_type == 2: spr.read_b(spr.read_v())
                            elif wire_type == 5: spr.read_b(4)
                            elif wire_type == 1: spr.read_b(8)
                    sc_list.append((prob, f16, i8, wmo))
            bin_days.append((d_num, sc_list))

    if bin_days:
        day7_num, day7_scs = bin_days[0]
        print(f"\n  📍 Paris (48.85°N, 2.35°E) | Jour J+{day7_num} — {len(day7_scs)} scénario(s) décodé(s) du binaire :")
        for sc_i, (prob_bin, f16_bin, i8_bin, wmo_bin) in enumerate(day7_scs):
            if prob_bin <= 0.0:
                continue

            t2m_bin = [round(float(v), 1) for v in f16_bin[7:14]]
            msl_bin = [round(float(v), 1) for v in f16_bin[8*7:9*7]] if len(f16_bin) >= 63 else []
            w_bin = [round(float(v) * 3.6, 1) for v in f16_bin[10*7:11*7]] if len(f16_bin) >= 77 else []
            gust_bin = [round(float(v) * 3.6, 1) for v in f16_bin[14*7:15*7]] if len(f16_bin) >= 105 else []
            tp_bin = [round(float(v), 2) for v in f16_bin[16*7:17*7]] if len(f16_bin) >= 119 else []
            pop_bin = list(i8_bin[3*7:4*7]) if len(i8_bin) >= 28 else []

            # Contrôle physique strict sur les données binaires
            check_physical_sanity_paris(t2m_bin, msl_bin, w_bin, gust_bin, tp_bin, pop_bin, context=f"Binaire J+{day7_num} Scénario #{sc_i+1}")

            sc_npy = grid_arr[0, y_idx, x_idx, sc_i] if sc_i < grid_arr.shape[3] else None
            t2m_npy = [round(float(v), 1) for v in sc_npy["temperature"]] if sc_npy is not None else []
            tp_npy = [round(float(v), 2) for v in sc_npy["precipitation"]] if sc_npy is not None else []

            print(f"     • Scénario #{sc_i + 1} ({prob_bin:.0f}%) : T2m={t2m_bin} °C | MSLP={msl_bin} hPa | Vent={w_bin} km/h | Pluie={tp_bin} mm | PoP={pop_bin}% | WMO={wmo_bin}")

            # Contrôle de fidélité Float16 sur chaque scénario
            if t2m_npy:
                diff_t = max(abs(a - b) for a, b in zip(t2m_npy, t2m_bin))
                diff_tp = max(abs(a - b) for a, b in zip(tp_npy, tp_bin))
                if diff_t > 0.05 or diff_tp > 0.02:
                    raise ValueError(
                        f"Incohérence binaire détectée à Paris (Scénario #{sc_i+1}) : Delta T={diff_t}°C, Delta TP={diff_tp}mm"
                    )

    print("\n✓ Validation Binaire réussie : Paris 100% conforme et physiquement valide.")
    return {"status": "SUCCESS"}

