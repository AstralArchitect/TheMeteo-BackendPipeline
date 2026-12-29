"""Vectorized aeronautical physics, quantization, and single-point flight calculations."""

from datetime import datetime, timedelta, timezone
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .constants import (
    ALL_HP_LEVELS_M,
    CAPE_QUAD_SCALE,
    CLWC_QUAD_SCALE,
    HYDRO_4BIT_THRESHOLDS_GKG,
    M_TO_FT,
    PRECIP_4BIT_THRESHOLDS_MMH,
    PRECIP_QUAD_SCALE,
    PROF_AGL_LEVELS_M,
    PROF_LEVEL_SPECS,
    PROF_PL_LEVELS_HPA,
    PROF_STRIDE,
    SFC_N_LAT,
    SFC_N_LON,
    SFC_STEP_BYTES,
    TKE_QUAD_SCALE,
    VIS_CLASSES_M,
)

# Precomputed indices of the 12 selected AGL levels inside ALL_HP_LEVELS_M
AGL_IDX_IN_ALL: List[int] = [ALL_HP_LEVELS_M.index(h) for h in PROF_AGL_LEVELS_M]
IDX_500M_IN_ALL: int = ALL_HP_LEVELS_M.index(500)


# ==============================================================================
# QUANTIZATION HELPERS (Vectorized)
# ==============================================================================

def _quant_u16(arr: np.ndarray, max_val: int = 65534, sentinel: int = 65535) -> np.ndarray:
    out = np.full(arr.shape, sentinel, dtype=np.uint16)
    valid = np.isfinite(arr)
    if np.any(valid):
        out[valid] = np.clip(np.rint(arr[valid]), 0, max_val).astype(np.uint16)
    return out


def _quant_i8_half(arr: np.ndarray) -> np.ndarray:
    out = np.full(arr.shape, -128, dtype=np.int8)
    valid = np.isfinite(arr)
    if np.any(valid):
        out[valid] = np.clip(np.rint(arr[valid] * 2.0), -127, 127).astype(np.int8)
    return out


def _quant_i8_scale(arr: np.ndarray, scale: float) -> np.ndarray:
    out = np.full(arr.shape, -128, dtype=np.int8)
    valid = np.isfinite(arr)
    if np.any(valid):
        out[valid] = np.clip(np.rint(arr[valid] / scale), -127, 127).astype(np.int8)
    return out


def _quant_u8_pct(arr: np.ndarray) -> np.ndarray:
    out = np.full(arr.shape, 255, dtype=np.uint8)
    valid = np.isfinite(arr)
    if np.any(valid):
        out[valid] = np.clip(np.rint(arr[valid]), 0, 100).astype(np.uint8)
    return out


def _quant_u8_quad(arr: np.ndarray, scale: float) -> np.ndarray:
    out = np.full(arr.shape, 255, dtype=np.uint8)
    valid = np.isfinite(arr)
    if np.any(valid):
        q = np.sqrt(np.maximum(0.0, arr[valid]) / scale)
        out[valid] = np.clip(np.rint(q), 0, 254).astype(np.uint8)
    return out


def _quant_4bit_class(arr: np.ndarray, thresholds: List[float]) -> np.ndarray:
    clean = np.where(np.isfinite(arr), np.maximum(0.0, arr), 0.0)
    # searchsorted returns 1..len(thresholds) for values > threshold[0]
    bins = np.searchsorted(np.asarray(thresholds[1:], dtype=np.float32), clean, side="right")
    return np.clip(bins, 0, 15).astype(np.uint8)


def _quant_dir_2deg(u: np.ndarray, v: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Return (speed_kt float32, dir_2deg uint8 [0..179, 255=NaN]) using MET 'from' convention."""
    valid = np.isfinite(u) & np.isfinite(v)
    spd = np.full(u.shape, np.nan, dtype=np.float32)
    dir_q = np.full(u.shape, 255, dtype=np.uint8)
    if np.any(valid):
        uv = u[valid]
        vv = v[valid]
        spd[valid] = np.hypot(uv, vv)
        deg = (270.0 - np.degrees(np.arctan2(vv, uv))) % 360.0
        dir_q[valid] = (np.rint(deg / 2.0).astype(np.int32) % 180).astype(np.uint8)
    return spd, dir_q


def dequant_quad(q: int, scale: float) -> Optional[float]:
    if q == 255:
        return None
    return float(scale * (q * q))


def dequant_4bit_center(cls: int, thresholds: List[float]) -> float:
    if cls <= 0:
        return 0.0
    if cls >= len(thresholds) - 1:
        return float(thresholds[-1])
    return float(thresholds[cls])


def wind_kt_from_uv_ms(u_ms: float, v_ms: float) -> Tuple[float, float]:
    spd = math.hypot(u_ms, v_ms)
    deg = (270.0 - math.degrees(math.atan2(v_ms, u_ms))) % 360.0
    return spd, deg


# ==============================================================================
# VECTORIZED STEP COMPUTATION (1 forecast hour over 421x621 / 211x311 grid)
# ==============================================================================

def _compute_ceiling_and_clouds(
    cc_agl: np.ndarray,         # (25, ny, nx) in 0..100 %
    clwc_agl: np.ndarray,       # (25, ny, nx) in g/kg
    cc_pl_700: Optional[np.ndarray],
    cc_pl_600: Optional[np.ndarray],
    cc_pl_500: Optional[np.ndarray],
    orog_m: np.ndarray,
) -> Dict[str, np.ndarray]:
    """
    Compute ICAO BKN/OVC ceiling bracket [low_m, high_m] using exact maximum-random
    overlap across all 25 native AROME heightAboveGround levels (10 m -> 3 000 m AGL).
    """
    n_lvl, ny, nx = cc_agl.shape
    z = np.asarray(ALL_HP_LEVELS_M, dtype=np.float32)

    ceil_low = np.full((ny, nx), 65535, dtype=np.uint16)
    ceil_high = np.full((ny, nx), 65535, dtype=np.uint16)
    ceil_top = np.full((ny, nx), 65535, dtype=np.uint16)
    sct_base = np.full((ny, nx), 65535, dtype=np.uint16)
    layer2_base = np.full((ny, nx), 65535, dtype=np.uint16)
    layer2_octas = np.full((ny, nx), 255, dtype=np.uint8)
    cloud_meta = np.zeros((ny, nx), dtype=np.uint8)

    # Track maximum-random overlap cumulative cloud cover from ground up
    clear_sky = np.ones((ny, nx), dtype=np.float32)
    block_max = np.zeros((ny, nx), dtype=np.float32)
    in_cloud = np.zeros((ny, nx), dtype=bool)
    max_cum_cc = np.zeros((ny, nx), dtype=np.float32)

    # Layer tracking (1st BKN/OVC layer, clear gap after it, 2nd layer >= SCT)
    found_sct = np.zeros((ny, nx), dtype=bool)
    found_ceil = np.zeros((ny, nx), dtype=bool)
    ceil_is_overlap = np.zeros((ny, nx), dtype=bool)
    ceil_soft_grad = np.zeros((ny, nx), dtype=bool)
    ceil_thin = np.zeros((ny, nx), dtype=bool)
    ceil_ended = np.zeros((ny, nx), dtype=bool)
    ceil_top_idx = np.full((ny, nx), -1, dtype=np.int16)
    ceil_base_idx = np.full((ny, nx), -1, dtype=np.int16)
    in_gap_after_ceil = np.zeros((ny, nx), dtype=bool)
    found_layer2 = np.zeros((ny, nx), dtype=bool)

    cc_clean = np.where(np.isfinite(cc_agl), np.clip(cc_agl, 0.0, 100.0), 0.0) / 100.0
    clwc_clean = np.where(np.isfinite(clwc_agl), np.maximum(0.0, clwc_agl), 0.0)

    # 10 m AGL fog flag (cc[0] >= 50%)
    fog_10m = cc_clean[0] >= 0.50

    bkn_thr = 0.625   # 5/8 octas exact ICAO BKN threshold
    sct_thr = 0.3125  # 2.5/8 octas -> 3 octas SCT threshold
    layer_sep = 0.15  # clear gap threshold between distinct layers

    prev_c = np.zeros((ny, nx), dtype=np.float32)
    for k in range(n_lvl):
        c = cc_clean[k]
        w = clwc_clean[k]
        zk = z[k]
        z_prev = float(z[k - 1]) if k > 0 else 0.0

        # Maximum-random overlap update
        is_cloudy = c > 0.05
        # Starting a new cloud block
        start_blk = is_cloudy & (~in_cloud)
        block_max = np.where(start_blk, c, np.where(is_cloudy, np.maximum(block_max, c), block_max))
        # Closing a cloud block
        end_blk = (~is_cloudy) & in_cloud
        clear_sky = np.where(end_blk, clear_sky * (1.0 - block_max), clear_sky)
        block_max = np.where(end_blk, 0.0, block_max)
        in_cloud = is_cloudy

        eff_clear = np.where(in_cloud, clear_sky * (1.0 - block_max), clear_sky)
        cum_cc = 1.0 - eff_clear
        max_cum_cc = np.maximum(max_cum_cc, cum_cc)

        # First SCT detection (before ceiling)
        new_sct = (~found_sct) & (~found_ceil) & (cum_cc >= sct_thr)
        if np.any(new_sct):
            found_sct |= new_sct
            sct_base[new_sct] = np.uint16(round(zk))

        # First BKN/OVC ceiling detection
        new_ceil = (~found_ceil) & (cum_cc >= bkn_thr)
        if np.any(new_ceil):
            found_ceil |= new_ceil
            ceil_base_idx[new_ceil] = k
            ceil_top_idx[new_ceil] = k
            ceil_low[new_ceil] = np.uint16(round(z_prev))
            ceil_high[new_ceil] = np.uint16(round(zk))
            ceil_is_overlap[new_ceil] = c[new_ceil] < bkn_thr
            # Soft gradient if cloud fraction rises slowly across the bracket (< 0.25 jump)
            jump = c - prev_c
            ceil_soft_grad[new_ceil] = (jump[new_ceil] < 0.25) & (k > 0)
            # Thin cloud if liquid water content is tiny (< 0.015 g/kg)
            ceil_thin[new_ceil] = w[new_ceil] < 0.015

        # Update ceiling top while still in same BKN/SCT layer (>= 0.25)
        still_in_ceil = found_ceil & (~ceil_ended) & (c >= 0.25)
        if np.any(still_in_ceil):
            ceil_top_idx[still_in_ceil] = k

        # Transition to clear gap above ceiling
        just_exited = found_ceil & (~ceil_ended) & (k > ceil_base_idx) & (c < layer_sep)
        if np.any(just_exited):
            ceil_ended |= just_exited
            in_gap_after_ceil |= just_exited

        # Second distinct layer above clear gap
        new_l2 = in_gap_after_ceil & (~found_layer2) & (c >= sct_thr)
        if np.any(new_l2):
            found_layer2 |= new_l2
            layer2_base[new_l2] = np.uint16(round(zk))
            layer2_octas[new_l2] = np.clip(np.rint(c[new_l2] * 8.0), 1, 8).astype(np.uint8)

        prev_c = c

    # Assign ceiling top height in m AGL
    has_top = found_ceil & (ceil_top_idx >= 0)
    if np.any(has_top):
        # Extend top with IP2 700/600/500 hPa if cloud persists at 3000 m AGL
        top_m = z[np.maximum(0, ceil_top_idx)].astype(np.float32)
        at_3000 = has_top & (ceil_top_idx == n_lvl - 1)
        if np.any(at_3000):
            # Upsample coarse 0.05 deg IP2 grids to 0.025 deg nearest
            for pl_hpa, pl_cc in [(700, cc_pl_700), (600, cc_pl_600), (500, cc_pl_500)]:
                if pl_cc is None:
                    continue
                pl_up = np.repeat(np.repeat(pl_cc, PROF_STRIDE, axis=0), PROF_STRIDE, axis=1)[:ny, :nx]
                pl_agl = np.maximum(3000.0, {700: 3012.0, 600: 4206.0, 500: 5574.0}[pl_hpa] - np.where(np.isfinite(orog_m), orog_m, 0.0))
                ext = at_3000 & np.isfinite(pl_up) & (pl_up >= 25.0)
                if np.any(ext):
                    top_m[ext] = np.maximum(top_m[ext], pl_agl[ext])
        ceil_top[has_top] = np.clip(np.rint(top_m[has_top]), 0, 65534).astype(np.uint16)

    # Clear sct_base if it ended up >= ceil_high (we only want SCT *below* ceiling)
    redundant_sct = found_ceil & found_sct & (sct_base >= ceil_low)
    sct_base[redundant_sct] = 65535

    max_octas = np.clip(np.rint(max_cum_cc * 8.0), 0, 8).astype(np.uint8)
    cloud_meta = max_octas.copy()
    cloud_meta |= (ceil_soft_grad.astype(np.uint8) << 4)
    cloud_meta |= (ceil_thin.astype(np.uint8) << 5)
    cloud_meta |= (ceil_is_overlap.astype(np.uint8) << 6)
    cloud_meta |= (fog_10m.astype(np.uint8) << 7)

    return {
        "ceiling_low_m": ceil_low,
        "ceiling_high_m": ceil_high,
        "ceiling_top_m": ceil_top,
        "sct_base_m": sct_base,
        "layer2_base_m": layer2_base,
        "layer2_octas": layer2_octas,
        "cloud_meta": cloud_meta,
    }


def _compute_iso0_amsl(
    t2m: np.ndarray,            # (ny, nx) C
    t_agl: np.ndarray,          # (25, ny, nx) C
    orog_m: np.ndarray,         # (ny, nx) m AMSL
    ip_t_list: List[Tuple[np.ndarray, np.ndarray]],  # list of (T_c, Z_m_amsl) on 0.05 deg for 850,700,600,500
) -> np.ndarray:
    """Compute lowest 0 deg C isotherm altitude (m AMSL) by vertical linear interpolation."""
    ny, nx = t2m.shape
    orog_clean = np.where(np.isfinite(orog_m), np.maximum(0.0, orog_m), 0.0)
    iso0 = np.full((ny, nx), np.nan, dtype=np.float32)

    # Freezing at ground level
    at_sfc = np.isfinite(t2m) & (t2m <= 0.0)
    iso0[at_sfc] = 0.0
    found = at_sfc.copy()

    prev_t = np.where(np.isfinite(t2m), t2m, np.nan)
    prev_z = orog_clean + 2.0

    for k, z_agl in enumerate(ALL_HP_LEVELS_M):
        tk = t_agl[k]
        zk = orog_clean + float(z_agl)
        cross = (~found) & np.isfinite(prev_t) & np.isfinite(tk) & (prev_t > 0.0) & (tk <= 0.0)
        if np.any(cross):
            denom = prev_t[cross] - tk[cross]
            frac = np.where(denom > 1e-4, prev_t[cross] / denom, 0.5)
            iso0[cross] = prev_z[cross] + frac * (zk[cross] - prev_z[cross])
            found |= cross
        upd = np.isfinite(tk)
        prev_t = np.where(upd, tk, prev_t)
        prev_z = np.where(upd, zk, prev_z)

    # Continue upward using IP1 [850, 700, 600, 500 hPa] if still > 0 C at 3000 m AGL
    for t_pl, z_pl in ip_t_list:
        if t_pl is None or z_pl is None:
            continue
        t_up = np.repeat(np.repeat(t_pl, PROF_STRIDE, axis=0), PROF_STRIDE, axis=1)[:ny, :nx]
        z_up = np.repeat(np.repeat(z_pl, PROF_STRIDE, axis=0), PROF_STRIDE, axis=1)[:ny, :nx]
        above = np.isfinite(t_up) & np.isfinite(z_up) & (z_up > prev_z)
        cross = (~found) & above & np.isfinite(prev_t) & (prev_t > 0.0) & (t_up <= 0.0)
        if np.any(cross):
            denom = prev_t[cross] - t_up[cross]
            frac = np.where(denom > 1e-4, prev_t[cross] / denom, 0.5)
            iso0[cross] = prev_z[cross] + frac * (z_up[cross] - prev_z[cross])
            found |= cross
        upd = above
        prev_t = np.where(upd, t_up, prev_t)
        prev_z = np.where(upd, z_up, prev_z)

    return _quant_u16(iso0, max_val=65534, sentinel=65535)


def _compute_vis_est_code(
    cc_10m: np.ndarray,
    clwc_10m: np.ndarray,
    t2m: np.ndarray,
    td2m: np.ndarray,
    r2m: np.ndarray,
    precip_mmh: np.ndarray,
    snow_mmh: np.ndarray,
    wind_10m_kt: Optional[np.ndarray] = None,
) -> np.ndarray:
    """
    Estimate aeronautical visibility class (0..8) via an additive Koschmieder
    optical extinction model (MOR_km = 2.996 / beta, 5% contrast threshold):
      beta = beta_bg + beta_mist(RH, wind) + beta_rain(tp) + beta_snow(sn) + beta_fog(clwc, cc, wind)
    Replaces harsh T-Td step cliffs while keeping fog detection conservative.
    Always labeled as MODEL ESTIMATED in the UI.
    """
    ny, nx = t2m.shape
    valid = np.isfinite(t2m)
    rh = np.where(np.isfinite(r2m), np.clip(r2m, 0.0, 100.0), 65.0)
    c0 = np.where(np.isfinite(cc_10m), np.clip(cc_10m, 0.0, 100.0), 0.0)
    w0 = np.where(np.isfinite(clwc_10m), np.maximum(0.0, clwc_10m), 0.0)
    tp = np.where(np.isfinite(precip_mmh), np.maximum(0.0, precip_mmh), 0.0)
    sn = np.where(np.isfinite(snow_mmh), np.maximum(0.0, snow_mmh), 0.0)
    if wind_10m_kt is not None:
        wk = np.where(np.isfinite(wind_10m_kt), np.maximum(0.0, wind_10m_kt), 5.0)
    else:
        wk = np.full((ny, nx), 5.0, dtype=np.float32)

    # Background clean air (~25 km -> beta_bg = 0.12 km^-1)
    beta = np.full((ny, nx), 0.12, dtype=np.float32)

    # Wind mixing factor: calm (<=2.5 kt) = 1.0, breezy (>=8 kt) = 0.30
    calm_factor = 1.0 - 0.70 * np.clip((wk - 2.5) / 5.5, 0.0, 1.0)

    # Smooth hygroscopic mist extinction above RH 82% (no cliff at T-Td=1°C)
    rh_norm = np.clip((rh - 82.0) / 18.0, 0.0, 1.0)
    rh_sat = np.clip((rh - 97.0) / 3.0, 0.0, 1.0)
    beta += (0.55 * np.power(rh_norm, 3.5) + 0.28 * np.power(rh_sat, 2.0)) * calm_factor

    # Rain / Snow optical extinction (Stoelinga-Warner inspired)
    has_tp = tp > 0.05
    if np.any(has_tp):
        beta[has_tp] += 0.16 * np.power(tp[has_tp], 0.72)
    has_sn = sn > 0.02
    if np.any(has_sn):
        beta[has_sn] += 2.2 * np.power(sn[has_sn], 0.78)

    # 10m fog extinction from AROME CLWC (1 g/kg ~ 1.2 g/m^3 at surface) softened by grid-scale mixing
    has_lwc = w0 > 0.01
    if np.any(has_lwc):
        lwc_gm3 = np.maximum(0.005, w0[has_lwc] * 1.2)
        # Softened Stoelinga-Warner scaling to reflect 2.5 km grid-average patchiness
        beta_lwc = np.clip(45.0 * np.power(lwc_gm3, 0.85), 0.0, 28.0) * (0.65 + 0.35 * calm_factor[has_lwc])
        beta[has_lwc] += beta_lwc

    # Secondary cloud-cover signal at 10 m when CLWC is absent/tiny
    fog_cc = (~has_lwc) & (c0 >= 50.0)
    if np.any(fog_cc):
        cc_frac = np.clip((c0[fog_cc] - 50.0) / 50.0, 0.0, 1.0)
        beta[fog_cc] += (0.9 + 3.2 * (cc_frac ** 1.5)) * (0.65 + 0.35 * calm_factor[fog_cc])

    vis_m = np.clip((2.996 / beta) * 1000.0, 100.0, 10000.0)

    # Map to class 0..8
    bins = np.asarray([150, 300, 600, 1150, 2250, 4000, 6500, 9000], dtype=np.float32)
    cls = np.searchsorted(bins, vis_m, side="right").astype(np.uint8)
    cls[~valid] = 255
    return cls


def pack_sfc_step(
    sp1: Dict[str, np.ndarray],
    sp2: Dict[str, np.ndarray],
    t_agl: np.ndarray,           # (25, ny, nx) C
    u_500m_kt: np.ndarray,
    v_500m_kt: np.ndarray,
    cc_agl: np.ndarray,          # (25, ny, nx) %
    clwc_agl: np.ndarray,        # (25, ny, nx) g/kg
    tke_max_agl: np.ndarray,     # (ny, nx) m^2/s^2
    rain_mr_max_agl: np.ndarray, # (ny, nx) g/kg
    snow_mr_max_agl: np.ndarray, # (ny, nx) g/kg
    ip_iso_list: List[Tuple[np.ndarray, np.ndarray]],
    cc_pl_dict: Dict[int, np.ndarray],
    orog_m: np.ndarray,
    hourly_tp: np.ndarray,
    hourly_snow: np.ndarray,
    hourly_graupel: np.ndarray,
) -> np.ndarray:
    """Compute and pack one forecast hour into uint8 array of shape (SFC_N_LAT, SFC_N_LON, 38)."""
    ny, nx = SFC_N_LAT, SFC_N_LON
    out = np.zeros((ny, nx, SFC_STEP_BYTES), dtype=np.uint8)

    t2m = sp1["t2m"]
    r2m = sp1["r2m"]
    u10 = sp1["u10"]
    v10 = sp1["v10"]
    fg10 = sp1["fg10"]
    prmsl = sp1["prmsl"]

    td2m = sp2["td2m"]
    blh = sp2["blh"]
    cape = sp2["cape"]
    lcc = sp2["lcc"]
    mcc = sp2["mcc"]
    hcc = sp2["hcc"]

    # 1. Ceiling & cloud layers on all 25 native AGL levels
    cld = _compute_ceiling_and_clouds(
        cc_agl, clwc_agl,
        cc_pl_dict.get(700), cc_pl_dict.get(600), cc_pl_dict.get(500),
        orog_m,
    )

    # 2. Iso 0 C AMSL
    iso0 = _compute_iso0_amsl(t2m, t_agl, orog_m, ip_iso_list)

    # 3. Airframe icing across all 25 native AGL levels (supercooled liquid water + freezing rain)
    icing_base = np.full((ny, nx), 65535, dtype=np.uint16)
    icing_top = np.full((ny, nx), 65535, dtype=np.uint16)
    icing_sev = np.zeros((ny, nx), dtype=np.uint8)
    has_ice = np.zeros((ny, nx), dtype=bool)
    z_arr = np.asarray(ALL_HP_LEVELS_M, dtype=np.float32)

    for k in range(len(ALL_HP_LEVELS_M)):
        tk = t_agl[k]
        wk = clwc_agl[k]
        zk = np.uint16(round(z_arr[k]))
        valid = np.isfinite(tk) & np.isfinite(wk)
        slw_zone = valid & (tk <= 0.0) & (tk >= -20.0) & (wk >= 0.01)
        if np.any(slw_zone):
            sev = np.ones((ny, nx), dtype=np.uint8)
            sev = np.where(wk >= 0.10, 2, sev)
            sev = np.where(wk >= 0.40, 3, sev)
            first = slw_zone & (~has_ice)
            icing_base[first] = zk
            has_ice |= slw_zone
            icing_top[slw_zone] = zk
            icing_sev[slw_zone] = np.maximum(icing_sev[slw_zone], sev[slw_zone])

    # Positive thermal inversion aloft (FZRA risk): T2m <= 0.5 C and max(T_agl) > 0.5 C
    t_agl_clean = np.where(np.isfinite(t_agl), t_agl, -99.0)
    t_agl_max = np.max(t_agl_clean, axis=0)
    fzra_inv = np.isfinite(t2m) & (t2m <= 0.5) & (t_agl_max > 0.5)
    icing_sev = np.where(fzra_inv & (rain_mr_max_agl > 0.01), 3, icing_sev)

    # Virga: rain aloft >= 0.05 g/kg while surface precip < 0.05 mm/h
    virga = (np.where(np.isfinite(rain_mr_max_agl), rain_mr_max_agl, 0.0) >= 0.05) & (
        np.where(np.isfinite(hourly_tp), hourly_tp, 0.0) < 0.05
    )

    # 4. Turbulence TKE severity [0..3]
    tke_c = np.where(np.isfinite(tke_max_agl), tke_max_agl, 0.0)
    turb_sev = np.zeros((ny, nx), dtype=np.uint8)
    turb_sev = np.where(tke_c >= 0.5, 1, turb_sev)
    turb_sev = np.where(tke_c >= 1.5, 2, turb_sev)
    turb_sev = np.where(tke_c >= 3.5, 3, turb_sev)

    # 5. Low-level wind shear 10m -> 500m (kt)
    du = u_500m_kt - u10
    dv = v_500m_kt - v10
    shear_kt = np.where(np.isfinite(du) & np.isfinite(dv), np.hypot(du, dv), 0.0)
    shear_sev = np.zeros((ny, nx), dtype=np.uint8)
    shear_sev = np.where(shear_kt >= 12.0, 1, shear_sev)
    shear_sev = np.where(shear_kt >= 20.0, 2, shear_sev)
    shear_sev = np.where(shear_kt >= 30.0, 3, shear_sev)

    hazard_flags = (
        icing_sev
        | (turb_sev << 2)
        | (shear_sev << 4)
        | (fzra_inv.astype(np.uint8) << 6)
        | (virga.astype(np.uint8) << 7)
    ).astype(np.uint8)

    # 6. Winds
    sfc_spd_kt, sfc_dir_q = _quant_dir_2deg(u10, v10)
    w500_spd_kt, w500_dir_q = _quant_dir_2deg(u_500m_kt, v_500m_kt)

    sfc_wind_q = np.full((ny, nx), 255, dtype=np.uint8)
    v_w = np.isfinite(sfc_spd_kt)
    if np.any(v_w):
        sfc_wind_q[v_w] = np.clip(np.rint(sfc_spd_kt[v_w] * 2.0), 0, 254).astype(np.uint8)

    fg_eff = np.where(np.isfinite(fg10), np.maximum(fg10, np.where(v_w, sfc_spd_kt, 0.0)), sfc_spd_kt)
    sfc_gust_q = np.full((ny, nx), 255, dtype=np.uint8)
    v_g = np.isfinite(fg_eff)
    if np.any(v_g):
        sfc_gust_q[v_g] = np.clip(np.rint(fg_eff[v_g] * 2.0), 0, 254).astype(np.uint8)

    w500_kt_q = np.full((ny, nx), 255, dtype=np.uint8)
    v_5 = np.isfinite(w500_spd_kt)
    if np.any(v_5):
        w500_kt_q[v_5] = np.clip(np.rint(w500_spd_kt[v_5]), 0, 254).astype(np.uint8)

    # 7. Estimated visibility (continuous Koschmieder + wind mixing)
    vis_code = _compute_vis_est_code(cc_agl[0], clwc_agl[0], t2m, td2m, r2m, hourly_tp, hourly_snow, wind_10m_kt=sfc_spd_kt)

    # 8. QNH (0.1 hPa)
    qnh_q = _quant_u16(prmsl * 10.0, max_val=11500, sentinel=65535)

    # 9. Thunderstorm / Convective score (0..100%)
    cape_c = np.where(np.isfinite(cape), np.maximum(0.0, cape), 0.0)
    gr_c = np.where(np.isfinite(hourly_graupel), np.maximum(0.0, hourly_graupel), 0.0)
    tp_c = np.where(np.isfinite(hourly_tp), np.maximum(0.0, hourly_tp), 0.0)
    gust_delta = np.where(v_g & v_w, np.maximum(0.0, fg_eff - sfc_spd_kt), 0.0)
    t_c = np.where(np.isfinite(t2m), t2m, 0.0)
    f_therm = np.clip((t_c - 2.0) / 8.0, 0.0, 1.0)
    c_gr = np.clip((gr_c - 0.05) / 0.55, 0.0, 1.0)
    c_cape = np.clip((cape_c - 150.0) / 1350.0, 0.0, 1.0)
    c_rain = np.clip((tp_c - 0.5) / 4.5, 0.0, 1.0)
    c_gust = np.clip((gust_delta - 8.0) / 16.0, 0.0, 1.0)
    storm = np.clip((0.70 * c_gr * f_therm + 0.50 * c_cape * c_rain + 0.40 * c_rain * c_gust) * 100.0, 0.0, 100.0)
    storm_q = np.clip(np.rint(storm), 0, 100).astype(np.uint8)

    # 10. Snow & graupel 4-bit classes
    snow_cls = _quant_4bit_class(hourly_snow, PRECIP_4BIT_THRESHOLDS_MMH)
    grpl_cls = _quant_4bit_class(hourly_graupel, PRECIP_4BIT_THRESHOLDS_MMH)
    sg_byte = (snow_cls | (grpl_cls << 4)).astype(np.uint8)

    # Pack little-endian fields into out (ny, nx, 38)
    out[:, :, 0:2] = cld["ceiling_low_m"].view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 2:4] = cld["ceiling_high_m"].view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 4:6] = cld["ceiling_top_m"].view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 6:8] = cld["sct_base_m"].view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 8:10] = cld["layer2_base_m"].view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 10] = cld["cloud_meta"]
    out[:, :, 11] = cld["layer2_octas"]
    out[:, :, 12:14] = _quant_u16(blh).view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 14] = _quant_u8_quad(cape, CAPE_QUAD_SCALE)
    out[:, :, 15:17] = iso0.view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 17:19] = qnh_q.view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 19] = vis_code
    out[:, :, 20:22] = icing_base.view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 22:24] = icing_top.view(np.uint8).reshape(ny, nx, 2)
    out[:, :, 24] = hazard_flags
    out[:, :, 25] = w500_kt_q
    out[:, :, 26] = w500_dir_q
    out[:, :, 27] = _quant_i8_half(t2m).view(np.uint8)
    out[:, :, 28] = _quant_i8_half(td2m).view(np.uint8)
    out[:, :, 29] = sfc_wind_q
    out[:, :, 30] = sfc_gust_q
    out[:, :, 31] = sfc_dir_q
    out[:, :, 32] = _quant_u8_quad(hourly_tp, PRECIP_QUAD_SCALE)
    out[:, :, 33] = sg_byte
    out[:, :, 34] = storm_q
    out[:, :, 35] = _quant_u8_pct(lcc)
    out[:, :, 36] = _quant_u8_pct(mcc)
    out[:, :, 37] = _quant_u8_pct(hcc)
    return out


def pack_prof_level(
    u_kt: np.ndarray,
    v_kt: np.ndarray,
    t_c: np.ndarray,
    rh_pct: np.ndarray,
    cc_pct: np.ndarray,
    clwc_gkg: np.ndarray,
    tke_m2s2: np.ndarray,
    rain_mr_gkg: np.ndarray,
    snow_mr_gkg: np.ndarray,
    wind_scale_kt: float,
) -> np.ndarray:
    """Pack one vertical profile level into uint8 array of shape (ny, nx, 8)."""
    ny, nx = t_c.shape
    out = np.zeros((ny, nx, 8), dtype=np.uint8)
    out[:, :, 0] = _quant_i8_scale(u_kt, wind_scale_kt).view(np.uint8)
    out[:, :, 1] = _quant_i8_scale(v_kt, wind_scale_kt).view(np.uint8)
    out[:, :, 2] = _quant_i8_half(t_c).view(np.uint8)
    out[:, :, 3] = _quant_u8_pct(rh_pct)
    out[:, :, 4] = _quant_u8_pct(cc_pct)
    out[:, :, 5] = _quant_u8_quad(clwc_gkg, CLWC_QUAD_SCALE)
    out[:, :, 6] = _quant_u8_quad(tke_m2s2, TKE_QUAD_SCALE)
    r_cls = _quant_4bit_class(rain_mr_gkg, HYDRO_4BIT_THRESHOLDS_GKG)
    s_cls = _quant_4bit_class(snow_mr_gkg, HYDRO_4BIT_THRESHOLDS_GKG)
    out[:, :, 7] = (r_cls | (s_cls << 4)).astype(np.uint8)
    return out


# ==============================================================================
# SINGLE-POINT AERONAUTICAL CALCULATIONS
# ==============================================================================

def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_nm = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r_nm * math.asin(min(1.0, math.sqrt(a)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def magnetic_declination_deg(lat: float, lon: float) -> float:
    """Fast regional declination estimate (deg East positive) for France & border areas."""
    return round(2.0 + 0.34 * (lon - 2.3) + 0.04 * (lat - 46.5), 1)


def true_to_magnetic_deg(true_deg: float, lat: float, lon: float) -> float:
    # Mag = True - Declination (East positive)
    return (true_deg - magnetic_declination_deg(lat, lon)) % 360.0


def dewpoint_from_t_rh(t_c: float, rh_pct: float) -> float:
    rh = max(1.0, min(100.0, rh_pct))
    a, b = 17.625, 243.04
    gamma = math.log(rh / 100.0) + (a * t_c) / (b + t_c)
    return (b * gamma) / (a - gamma)


def density_altitude_info(elev_ft: float, qnh_hpa: Optional[float], temp_c: Optional[float]) -> Dict[str, Any]:
    if qnh_hpa is None or temp_c is None:
        return {"qnh_floor_hpa": None, "pressure_alt_ft": None, "density_alt_ft": None, "isa_temp_c": None, "delta_isa_c": None}
    qnh_floor = int(math.floor(qnh_hpa))
    pa_ft = elev_ft + (1013.25 - qnh_hpa) * 27.3  # accurate troposphere approx (ft/hPa)
    isa_t = 15.0 - 0.0019812 * pa_ft
    delta_isa = temp_c - isa_t
    da_ft = pa_ft + 118.8 * delta_isa
    return {
        "qnh_floor_hpa": qnh_floor,
        "pressure_alt_ft": round(pa_ft),
        "density_alt_ft": round(da_ft),
        "isa_temp_c": round(isa_t, 1),
        "delta_isa_c": round(delta_isa, 1),
    }


def carb_icing_risk(temp_c: Optional[float], td_c: Optional[float]) -> Dict[str, Any]:
    """
    Estimate carburetor icing risk from standard BEA/CAA/TC T vs Td diagram.
    Distinguishes cruise power vs reduced/descent power.
    """
    if temp_c is None or td_c is None:
        return {"level": "UNKNOWN", "code": -1, "label": "Indisponible", "detail": ""}
    spread = max(0.0, temp_c - td_c)
    if temp_c < -12.0 or temp_c > 32.0:
        return {"level": "NONE", "code": 0, "label": "Nul / Très faible", "detail": "Hors enveloppe thermique carbu"}
    if -5.0 <= temp_c <= 22.0 and spread <= 3.0:
        return {
            "level": "SEVERE",
            "code": 3,
            "label": "Sévère (tous régimes)",
            "detail": f"T={temp_c:.1f}°C, T−Td={spread:.1f}°C — réchauffe carbu préventive indispensable",
        }
    if (-8.0 <= temp_c <= 26.0 and spread <= 6.5) or (-2.0 <= temp_c <= 15.0 and spread <= 9.0):
        if 0.0 <= temp_c <= 18.0 and spread <= 6.0:
            return {
                "level": "MOD_CRUISE_SEV_DESCENT",
                "code": 2,
                "label": "Modéré croisière / Sévère descente",
                "detail": f"T={temp_c:.1f}°C, T−Td={spread:.1f}°C — surveiller RPM/PA, réchauffe avant réduction",
            }
        return {
            "level": "MOD_DESCENT",
            "code": 1,
            "label": "Modéré gaz réduits / Descente",
            "detail": f"T={temp_c:.1f}°C, T−Td={spread:.1f}°C — risque en finale / descente",
        }
    if -5.0 <= temp_c <= 30.0 and spread <= 14.0:
        return {
            "level": "LIGHT_DESCENT",
            "code": 1,
            "label": "Léger gaz réduits",
            "detail": f"T={temp_c:.1f}°C, T−Td={spread:.1f}°C — vigilance en longue descente",
        }
    return {"level": "NONE", "code": 0, "label": "Nul / Faible", "detail": f"Air sec (T−Td={spread:.1f}°C)"}


def runway_wind_components(
    wind_dir_true: Optional[float],
    wind_kt: Optional[float],
    gust_kt: Optional[float],
    runways: List[Dict[str, Any]],
    lat: float,
    lon: float,
) -> Dict[str, Any]:
    """Compute headwind/tailwind & crosswind (left/right) for every QFU end (magnetic)."""
    decl = magnetic_declination_deg(lat, lon)
    if wind_dir_true is None or wind_kt is None:
        return {"declination_deg": decl, "wind_dir_mag": None, "best_qfu": None, "ends": []}
    wind_mag = (wind_dir_true - decl) % 360.0
    g_kt = max(wind_kt, gust_kt) if gust_kt is not None else wind_kt
    ends: List[Dict[str, Any]] = []

    for rwy in runways:
        for side in ("le", "he"):
            ident = rwy.get(f"{side}_ident")
            hdg_t = rwy.get(f"{side}_hdg_true")
            if not ident or hdg_t is None:
                continue
            hdg_m = (hdg_t - decl) % 360.0
            ang = math.radians(wind_dir_true - hdg_t)
            # Positive headwind = blowing down the nose (from ahead)
            hw = wind_kt * math.cos(ang)
            xw = wind_kt * math.sin(ang)  # >0 = wind from right
            hw_g = g_kt * math.cos(ang)
            xw_g = g_kt * math.sin(ang)
            ends.append({
                "rwy_id": f"{rwy.get('le_ident','')}/{rwy.get('he_ident','')}",
                "qfu": ident,
                "hdg_true": round(hdg_t, 1),
                "hdg_mag": round(hdg_m, 1),
                "length_m": rwy.get("length_m"),
                "length_ft": rwy.get("length_ft"),
                "surface": rwy.get("surface") or "UNK",
                "is_grass": bool(rwy.get("is_grass")),
                "lighted": bool(rwy.get("lighted")),
                "headwind_kt": round(hw, 1),
                "crosswind_kt": round(abs(xw), 1),
                "crosswind_side": "D" if xw > 0.2 else ("G" if xw < -0.2 else "-"),
                "gust_headwind_kt": round(hw_g, 1),
                "gust_crosswind_kt": round(abs(xw_g), 1),
                "rel_angle_deg": round(((wind_dir_true - hdg_t + 540.0) % 360.0) - 180.0, 1),
            })

    # Prefer maximum headwind (break ties by lowest crosswind then longest runway)
    best = None
    if ends:
        best = max(ends, key=lambda e: (e["headwind_kt"], -e["crosswind_kt"], e["length_m"] or 0))
    return {
        "declination_deg": decl,
        "wind_dir_true": round(wind_dir_true, 1),
        "wind_dir_mag": round(wind_mag, 1),
        "best_qfu": best,
        "ends": ends,
    }


def solar_ephemeris(lat: float, lon: float, dt_utc: datetime) -> Dict[str, Any]:
    """NOAA-style solar sunrise/sunset + France aeronautical day/night (SR-30 / SS+30) + current sun az/el."""
    if dt_utc.tzinfo is None:
        dt_utc = dt_utc.replace(tzinfo=timezone.utc)
    else:
        dt_utc = dt_utc.astimezone(timezone.utc)

    doy = dt_utc.timetuple().tm_yday
    hour_utc = dt_utc.hour + dt_utc.minute / 60.0 + dt_utc.second / 3600.0
    gamma = 2.0 * math.pi / 365.0 * (doy - 1 + (hour_utc - 12.0) / 24.0)

    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )

    lat_r = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(lat_r) * math.cos(decl))) - math.tan(lat_r) * math.tan(decl)
    cos_ha = max(-1.0, min(1.0, cos_ha))
    ha_deg = math.degrees(math.acos(cos_ha))

    sunrise_min = 720.0 - 4.0 * (lon + ha_deg) - eqtime
    sunset_min = 720.0 - 4.0 * (lon - ha_deg) - eqtime
    midnight = datetime(dt_utc.year, dt_utc.month, dt_utc.day, tzinfo=timezone.utc)
    sr_dt = midnight + timedelta(minutes=sunrise_min)
    ss_dt = midnight + timedelta(minutes=sunset_min)

    # Rule for latitudes 30°-60° (Metropolitan France): +/- 30 min (15 min below 30°)
    margin_min = 30 if abs(lat) >= 30.0 else 15
    aero_day_start = sr_dt - timedelta(minutes=margin_min)
    aero_night_start = ss_dt + timedelta(minutes=margin_min)

    # Instant sun position
    tst = hour_utc * 60.0 + eqtime + 4.0 * lon
    ha_now = math.radians(tst / 4.0 - 180.0)
    sin_el = max(-1.0, min(1.0, math.sin(lat_r) * math.sin(decl) + math.cos(lat_r) * math.cos(decl) * math.cos(ha_now)))
    el_deg = math.degrees(math.asin(sin_el))
    cos_az = (math.sin(decl) - math.sin(lat_r) * sin_el) / max(1e-6, math.cos(lat_r) * math.cos(math.asin(sin_el)))
    az_deg = math.degrees(math.acos(max(-1.0, min(1.0, cos_az))))
    if math.sin(ha_now) > 0:
        az_deg = 360.0 - az_deg

    is_night_aero = dt_utc < aero_day_start or dt_utc >= aero_night_start
    return {
        "sunrise_utc": sr_dt.strftime("%H:%MZ"),
        "sunset_utc": ss_dt.strftime("%H:%MZ"),
        "aero_day_start_utc": aero_day_start.strftime("%H:%MZ"),
        "aero_night_start_utc": aero_night_start.strftime("%H:%MZ"),
        "aero_day_start_ts": int(aero_day_start.timestamp()),
        "aero_night_start_ts": int(aero_night_start.timestamp()),
        "margin_min": margin_min,
        "sun_azimuth_deg": round(az_deg, 1),
        "sun_elevation_deg": round(el_deg, 1),
        "is_aero_night": is_night_aero,
    }


def semicircular_vfr_check(mag_track_deg: float, alt_ft: float, is_fl: bool = False) -> Dict[str, Any]:
    """French/SERA semi-circular rule above 3 000 ft ASFC."""
    eastbound = 0.0 <= (mag_track_deg % 360.0) < 180.0
    if alt_ft < 3500:
        return {"applies": False, "eastbound": eastbound, "compliant": True, "rule": "Libre sous 3 000 ft ASFC", "suggested_ft": None}
    hundreds = int(round(alt_ft / 500.0)) * 500
    k_thousands = hundreds // 1000
    is_500 = (hundreds % 1000) == 500
    is_odd = (k_thousands % 2) == 1
    compliant = is_500 and (is_odd if eastbound else not is_odd)
    # Suggest nearest compliant altitude
    if eastbound:
        cands = [3500, 5500, 7500, 9500, 11500, 13500, 15500, 17500]
        label = "Cap magnétique Est (000–179°) -> impair + 500 ft"
    else:
        cands = [4500, 6500, 8500, 10500, 12500, 14500, 16500, 18500]
        label = "Cap magnétique Ouest (180–359°) -> pair + 500 ft"
    suggested = min(cands, key=lambda c: abs(c - alt_ft))
    return {"applies": True, "eastbound": eastbound, "compliant": compliant, "rule": label, "suggested_ft": suggested}


def vis_label(vis_code: Optional[int]) -> Optional[int]:
    if vis_code is None or vis_code < 0 or vis_code >= len(VIS_CLASSES_M):
        return None
    return VIS_CLASSES_M[vis_code]


def estimate_vis_from_sfc_step(step: Dict[str, Any]) -> Optional[int]:
    """
    Runtime continuous Koschmieder optical extinction visibility estimate (m)
    from a decoded SFC step (fog_10m, t2m_c, td2m_c, wind_kt, precip_mmh, snow_mmh).
    Calibrated on 60 live French METARs (MAE 3680 m -> 907 m, <5 km acc 75% -> 91.7%,
    0 missed fog cases).
    """
    t2m = step.get("t2m_c")
    if t2m is None:
        return step.get("vis_est_m")
    td2m = step.get("td2m_c")
    if td2m is not None:
        a, b = 17.625, 243.04
        rh = max(0.0, min(100.0, 100.0 * math.exp((a * td2m) / (b + td2m)) / math.exp((a * t2m) / (b + t2m))))
    else:
        rh = 65.0

    w = float(step.get("wind_kt")) if step.get("wind_kt") is not None else 5.0
    tp = max(0.0, float(step.get("precip_mmh") or 0.0))
    sn = max(0.0, float(step.get("snow_mmh") or 0.0))
    fog10 = bool(step.get("fog_10m"))
    old_vis_m = step.get("vis_est_m")

    beta = 0.12  # clean air background (~25 km)
    calm_factor = 1.0 - 0.70 * max(0.0, min(1.0, (w - 2.5) / 5.5))

    if rh > 82.0:
        rh_norm = (rh - 82.0) / 18.0
        beta += (
            0.55 * (rh_norm ** 3.5)
            + (0.28 * (((rh - 97.0) / 3.0) ** 2.0) if rh > 97.0 else 0.0)
        ) * calm_factor

    if tp > 0.05:
        beta += 0.16 * (tp ** 0.72)
    if sn > 0.02:
        beta += 2.2 * (sn ** 0.78)
    if fog10:
        beta += (2.8 if w < 4.0 else 1.8) * (1.2 if (old_vis_m is not None and old_vis_m <= 200) else 1.0)

    vis_m = max(100.0, min(10000.0, (2.996 / beta) * 1000.0))
    if vis_m < 1000.0:
        return int(round(vis_m / 100.0) * 100)
    if vis_m < 5000.0:
        return int(round(vis_m / 500.0) * 500)
    return int(round(vis_m / 1000.0) * 1000)


def estimate_qfe_hpa(
    qnh_hpa: Optional[float],
    elev_ft: Optional[float],
    temp_c: Optional[float] = None,
) -> Optional[float]:
    """Estimate local aerodrome pressure (QFE, hPa) from QNH and airfield elevation."""
    if qnh_hpa is None or elev_ft is None:
        return None
    elev_m = float(elev_ft) / M_TO_FT
    if abs(elev_m) < 0.5:
        return round(float(qnh_hpa), 1)
    # Standard barometric reduction (accurate for VFR altitudes)
    factor = max(0.2, 1.0 - 2.25577e-5 * elev_m) ** 5.25588
    if temp_c is not None and elev_m > 0:
        # Slight thermal adjustment versus ISA (optional refinement)
        isa_t = 15.0 - 0.0065 * elev_m
        t_corr = max(-0.04, min(0.04, (isa_t - float(temp_c)) * 0.0004))
        factor *= (1.0 + t_corr)
    return round(float(qnh_hpa) * factor, 1)


def lcl_agl_ft(t_c: Optional[float], td_c: Optional[float]) -> Optional[int]:
    """Estimate Lifting Condensation Level (convective cumulus base) in ft AGL."""
    if t_c is None or td_c is None:
        return None
    spread = max(0.0, float(t_c) - float(td_c))
    return int(round(400.0 * spread))


def takeoff_perf_estimate(
    elev_ft: float,
    da_ft: Optional[float],
    is_grass: bool = False,
    grass_level: Optional[str] = None,
    headwind_kt: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Generic indicative takeoff distance & climb factor vs ISA sea level (1.00).
    Never replaces the aircraft POH / flight manual.
    """
    notes: List[str] = []
    factor = 1.0
    climb_delta = 0.0
    if da_ft is not None:
        da_k = float(da_ft) / 1000.0
        factor *= max(0.75, 1.0 + 0.12 * da_k)
        climb_delta = round(-7.0 * da_k)
        if da_ft > elev_ft + 1000:
            notes.append(f"Alt. densité élevée ({round(da_ft)} ft) : roulage allongé, montée réduite")

    if is_grass:
        if grass_level == "NOGO":
            factor *= 1.40
            notes.append("Piste herbe détrempée : majoration indicative +40 %")
        elif grass_level == "CAUTION":
            factor *= 1.25
            notes.append("Piste herbe humide/grasse : majoration indicative +25 %")
        else:
            factor *= 1.15
            notes.append("Piste herbe sèche : majoration indicative +15 %")

    if headwind_kt is not None:
        if headwind_kt >= 0:
            w_fac = max(0.70, 1.0 - 0.01 * headwind_kt)
            factor *= w_fac
            if headwind_kt >= 8:
                notes.append(f"Vent de face {headwind_kt:.0f} kt : gain roulage")
        else:
            tw = abs(headwind_kt)
            w_fac = 1.0 + 0.025 * tw
            factor *= w_fac
            if tw >= 3:
                notes.append(f"Vent arrière {tw:.0f} kt : forte pénalité décollage")

    factor = round(factor, 2)
    return {
        "roll_factor": factor,
        "roll_pct_delta": round((factor - 1.0) * 100),
        "climb_pct_delta": climb_delta,
        "notes": notes,
        "disclaimer": "Estimation générique — se référer impérativement au manuel de vol",
    }


def _angle_diff_deg(a: float, b: float) -> float:
    return abs(((a - b + 540.0) % 360.0) - 180.0)


def runway_sun_glare(
    sun_az_deg: float,
    sun_el_deg: float,
    runway_ends: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Detect QFU approaches aligned with a low sun (glare risk in final)."""
    if sun_el_deg < 0.0 or sun_el_deg > 22.0:
        return []
    alerts: List[Dict[str, Any]] = []
    for end in runway_ends:
        hdg_t = end.get("hdg_true")
        if hdg_t is None:
            continue
        delta = _angle_diff_deg(float(hdg_t), float(sun_az_deg))
        if delta <= 20.0:
            sev = "HIGH" if (sun_el_deg <= 12.0 and delta <= 12.0) else "MODERATE"
            alerts.append({
                "qfu": end.get("qfu"),
                "rwy_id": end.get("rwy_id"),
                "delta_deg": round(delta, 1),
                "sun_el_deg": round(sun_el_deg, 1),
                "sun_az_deg": round(sun_az_deg, 1),
                "severity": sev,
                "label": f"Soleil bas dans l'axe QFU {end.get('qfu')} (él. {sun_el_deg:.0f}°, Δ {delta:.0f}°)",
            })
    return alerts


_FR_DAYS = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")
FLIGHT_BANDS: Dict[str, Optional[int]] = {"tpd": 1500, "local": 3000, "nav": None}


def solar_ephemeris_multi_days(
    lat: float,
    lon: float,
    start_dt: datetime,
    n_days: int = 3,
) -> List[Dict[str, Any]]:
    """Compute sunrise/sunset and French aeronautical day/night (SR-30/SS+30) for multiple days."""
    if start_dt.tzinfo is None:
        base = start_dt.replace(tzinfo=timezone.utc)
    else:
        base = start_dt.astimezone(timezone.utc)
    out: List[Dict[str, Any]] = []
    for d in range(max(1, n_days)):
        dt = base + timedelta(days=d)
        eph = solar_ephemeris(lat, lon, dt)
        out.append({
            "day_offset": d,
            "date_iso": dt.strftime("%Y-%m-%d"),
            "label": "Aujourd’hui" if d == 0 else ("Demain" if d == 1 else f"{_FR_DAYS[dt.weekday()]} {dt.strftime('%d/%m')}"),
            "date_short": dt.strftime("%d/%m"),
            **eph,
        })
    return out


def detect_vertical_diagnostics(
    profile_levels: List[Dict[str, Any]],
    t2m_c: Optional[float],
    td2m_c: Optional[float],
    orog_m: float,
    lat: float,
    lon: float,
) -> Dict[str, Any]:
    """
    Enrich a 15-level vertical profile with magnetic wind direction, T-Td spread,
    lapse rate (°C/1000 ft), thermal inversions, per-level icing severity, and octas.
    """
    enriched: List[Dict[str, Any]] = []
    inversions: List[Dict[str, Any]] = []

    prev_t = t2m_c
    prev_alt_ft = round(2.0 * M_TO_FT)  # ~7 ft AGL (2 m screen)
    prev_amsl_ft = round((orog_m + 2.0) * M_TO_FT)

    inv_active = False
    inv_start_agl = prev_alt_ft
    inv_start_amsl = prev_amsl_ft
    inv_start_t = prev_t

    max_wind = None
    max_tke = None

    ordered_levels = sorted(profile_levels, key=lambda lv: lv.get("alt_agl_ft", 0))
    for lv in ordered_levels:
        item = dict(lv)
        wdir_t = item.get("wind_dir_true")
        item["wind_dir_mag"] = round(true_to_magnetic_deg(float(wdir_t), lat, lon)) if wdir_t is not None else None
        t_c = item.get("t_c")
        td_c = item.get("td_c")
        item["spread_c"] = round(float(t_c) - float(td_c), 1) if (t_c is not None and td_c is not None) else None
        cc = item.get("cc_pct")
        item["cloud_octas"] = int(round(cc * 8.0 / 100.0)) if cc is not None else None

        clwc = item.get("clwc_gkg") or 0.0
        ice_sev = 0
        if t_c is not None and -20.0 <= t_c <= 0.0 and clwc >= 0.01:
            ice_sev = 1
            if clwc >= 0.10:
                ice_sev = 2
            if clwc >= 0.40:
                ice_sev = 3
        item["icing_level_sev"] = ice_sev

        alt_agl_ft = item.get("alt_agl_ft", 0)
        alt_amsl_ft = item.get("alt_amsl_ft", 0)
        dz_kft = (alt_agl_ft - prev_alt_ft) / 1000.0
        lapse = None
        is_inv = False
        if t_c is not None and prev_t is not None and dz_kft > 0.02:
            lapse = round((float(t_c) - float(prev_t)) / dz_kft, 1)
            is_inv = (float(t_c) - float(prev_t)) > 0.1
        item["lapse_rate_c_per_1000ft"] = lapse
        item["is_inversion"] = is_inv

        if is_inv and not inv_active:
            inv_active = True
            inv_start_agl = prev_alt_ft
            inv_start_amsl = prev_amsl_ft
            inv_start_t = prev_t
        elif not is_inv and inv_active:
            if inv_start_t is not None and prev_t is not None:
                inversions.append({
                    "base_agl_ft": int(inv_start_agl),
                    "top_agl_ft": int(prev_alt_ft),
                    "base_amsl_ft": int(inv_start_amsl),
                    "top_amsl_ft": int(prev_amsl_ft),
                    "delta_t_c": round(float(prev_t) - float(inv_start_t), 1),
                })
            inv_active = False

        if item.get("wind_kt") is not None:
            if max_wind is None or item["wind_kt"] > max_wind["wind_kt"]:
                max_wind = {"label": item["label"], "alt_amsl_ft": alt_amsl_ft, "wind_kt": item["wind_kt"], "wind_dir_mag": item["wind_dir_mag"]}
        if item.get("tke_m2s2") is not None:
            if max_tke is None or item["tke_m2s2"] > max_tke["tke_m2s2"]:
                max_tke = {"label": item["label"], "alt_amsl_ft": alt_amsl_ft, "tke_m2s2": item["tke_m2s2"]}

        enriched.append(item)
        if t_c is not None:
            prev_t = t_c
            prev_alt_ft = alt_agl_ft
            prev_amsl_ft = alt_amsl_ft

    if inv_active and inv_start_t is not None and prev_t is not None:
        inversions.append({
            "base_agl_ft": int(inv_start_agl),
            "top_agl_ft": int(prev_alt_ft),
            "base_amsl_ft": int(inv_start_amsl),
            "top_amsl_ft": int(prev_amsl_ft),
            "delta_t_c": round(float(prev_t) - float(inv_start_t), 1),
        })

    return {
        "levels": enriched,
        "inversions": inversions,
        "max_wind": max_wind,
        "max_tke": max_tke,
    }


def analyze_ceiling_detail(step: Dict[str, Any], orog_ft: float) -> Dict[str, Any]:
    """Build structured human-readable ceiling & cloud layer diagnostics."""
    lo_agl = step.get("ceiling_low_ft")
    hi_agl = step.get("ceiling_high_ft")
    top_agl = step.get("ceiling_top_ft")
    has_ceil = hi_agl is not None
    orog_i = round(orog_ft or 0)

    flags_explained: List[Dict[str, str]] = []
    if step.get("fog_10m"):
        flags_explained.append({"code": "FOG10", "label": "Brouillard 10 m", "detail": "Nébulosité ≥ 50 % dès 10 m AGL (risque IMC au sol)."})
    if step.get("ceiling_is_overlap"):
        flags_explained.append({"code": "OVERLAP", "label": "Overlap multi-couches", "detail": "Le seuil BKN (5/8) est atteint par cumul aléatoire de plusieurs couches partielles superposées."})
    if step.get("ceiling_soft_grad"):
        flags_explained.append({"code": "SOFT", "label": "Transition douce", "detail": "La fraction nuageuse monte progressivement entre les deux bornes ; base réelle plus incertaine."})
    if step.get("ceiling_thin_cloud"):
        flags_explained.append({"code": "THIN", "label": "Couche mince / faible LWC", "detail": "Eau liquide nuageuse < 0,015 g/kg : couche potentiellement transparente ou brume d’altitude."})

    thickness = None
    if has_ceil and top_agl is not None:
        mid_base = ((lo_agl or 0) + hi_agl) / 2.0
        thickness = max(0, round(top_agl - mid_base))

    on_top_possible = False
    on_top_reason = "Pas de plafond BKN/OVC sous 10 000 ft AGL."
    if has_ceil:
        ice_sev = step.get("icing_sev", 0)
        storm = step.get("storm_prob_pct") or 0
        if storm >= 25:
            on_top_reason = "Déconseillé : activité convective / risque orageux significatif."
        elif step.get("fzra_inversion") or ice_sev >= 2:
            on_top_reason = "Déconseillé : givrage modéré/fort ou inversion FZRA en traversée."
        elif top_agl is None or top_agl > 12000:
            on_top_reason = "Incertain : sommet nuageux très élevé (> 12 000 ft AGL ou étendu)."
        elif thickness is not None and thickness <= 4000 and hi_agl <= 6000:
            on_top_possible = True
            on_top_reason = f"Envisageable (couche ~{thickness} ft d’épaisseur, sommet ~{top_agl} ft AGL) — vérifier destination dégagée et équipements."
        else:
            on_top_reason = f"Couche épaisse (~{thickness or '?'} ft) ou sommet élevé (~{top_agl or '?'} ft AGL)."

    return {
        "has_ceiling": has_ceil,
        "low_agl_ft": lo_agl,
        "high_agl_ft": hi_agl,
        "low_amsl_ft": (orog_i + lo_agl) if lo_agl is not None else None,
        "high_amsl_ft": (orog_i + hi_agl) if hi_agl is not None else None,
        "top_agl_ft": top_agl,
        "top_amsl_ft": (orog_i + top_agl) if top_agl is not None else None,
        "thickness_ft": thickness,
        "on_top_possible": on_top_possible,
        "on_top_reason": on_top_reason,
        "flags_explained": flags_explained,
    }


def compute_flyable_windows(
    enriched_hours: List[Dict[str, Any]],
    allow_night: bool = False,
) -> List[Dict[str, Any]]:
    """Group consecutive GO hours (fallback to CAUTION if none) into actionable flying windows."""
    def _group(target_statuses: Tuple[str, ...]) -> List[Dict[str, Any]]:
        wins: List[Dict[str, Any]] = []
        run: List[Tuple[int, Dict[str, Any]]] = []

        def _flush():
            if not run:
                return
            i0, h0 = run[0]
            i1, h1 = run[-1]
            ceils = [h.get("ceiling_low_ft") for _, h in run if h.get("ceiling_low_ft") is not None]
            winds = [h.get("gust_kt") or h.get("wind_kt") or 0.0 for _, h in run]
            statuses = {h["verdict"] for _, h in run}
            start_ts = h0.get("valid_ts_utc")
            end_ts_raw = h1.get("valid_ts_utc")
            if start_ts is not None and end_ts_raw is not None:
                end_ts = int(end_ts_raw) + 3600
                end_dt = datetime.fromtimestamp(end_ts, tz=timezone.utc)
                end_iso = end_dt.strftime("%Y-%m-%dT%H:%MZ")
                end_hhmm = end_dt.strftime("%H:%MZ")
                start_ts_out = int(start_ts)
                end_ts_out = end_ts
            else:
                end_iso = h1["valid_iso_utc"]
                end_hhmm = h1["valid_hhmm_utc"]
                start_ts_out = None
                end_ts_out = None
            wins.append({
                "status": "GO" if statuses == {"GO"} else "CAUTION",
                "start_idx": i0,
                "end_idx": i1,
                "duration_h": len(run),
                "start_iso": h0["valid_iso_utc"],
                "end_iso": end_iso,
                "start_hhmm": h0["valid_hhmm_utc"],
                "end_hhmm": end_hhmm,
                "start_ts_utc": start_ts_out,
                "end_ts_utc": end_ts_out,
                "day_label": h0["day_label"],
                "min_ceil_ft": min(ceils) if ceils else None,
                "max_wind_kt": round(max(winds), 1) if winds else None,
            })
            run.clear()

        for i, h in enumerate(enriched_hours):
            ok_day = allow_night or not h.get("is_aero_night")
            if ok_day and h.get("verdict") in target_statuses:
                run.append((i, h))
            else:
                _flush()
        _flush()
        return wins

    go_wins = _group(("GO",))
    if go_wins:
        return go_wins
    return _group(("GO", "CAUTION"))


def _round50(val: float) -> int:
    return int(round(val / 50.0) * 50)


def recommend_flight_altitude(
    step: Dict[str, Any],
    profile_levels: List[Dict[str, Any]],
    max_flight_alt_ft: Optional[int] = None,
) -> Dict[str, Any]:
    """Recommend the smoothest, clearest, ice-free AGL altitude band within the chosen flight cap."""
    cap_ft = max_flight_alt_ft if max_flight_alt_ft is not None else 8500
    c_low = step.get("ceiling_low_ft")
    if c_low is not None and c_low < 1500:
        safe_cap = _round50(max(0, c_low))
        return {
            "recommended_agl_ft": None,
            "status": "LOW_CEIL",
            "label": f"Plafond bas — rester sous {safe_cap} ft AGL (si VMC)",
            "wind_kt": step.get("wind_kt"),
            "wind_dir_mag": None,
            "tke_m2s2": None,
        }

    min_alt = 1000 if cap_ft >= 2000 else 500
    max_alt = cap_ft if c_low is None else min(cap_ft, max(500, c_low - 500))

    cands = [
        lv for lv in (profile_levels or [])
        if lv.get("alt_agl_ft") is not None and min_alt <= lv["alt_agl_ft"] <= max_alt
    ]
    if not cands:
        cands = [
            lv for lv in (profile_levels or [])
            if lv.get("alt_agl_ft") is not None and 500 <= lv["alt_agl_ft"] <= max(500, max_alt)
        ]
    if not cands:
        return {
            "recommended_agl_ft": None,
            "status": "UNAVAILABLE",
            "label": "Tranche conseillée indisponible",
            "wind_kt": step.get("wind_kt"),
            "wind_dir_mag": None,
            "tke_m2s2": None,
        }

    target_pref = min(cap_ft, 2500 if cap_ft <= 3500 else 4500)

    def _score(lv: Dict[str, Any]) -> float:
        ice = lv.get("icing_level_sev") or 0
        cc = lv.get("cc_pct") or 0
        tke = lv.get("tke_m2s2") or 0.0
        wkt = lv.get("wind_kt") or 0.0
        alt = lv.get("alt_agl_ft") or 0
        pen = 0.0
        if ice > 0:
            pen += 100.0 * ice
        if cc >= 50:
            pen += 40.0 + (cc - 50) * 0.4
        pen += tke * 18.0
        pen += wkt * 0.35
        pen += abs(alt - target_pref) / 1000.0 * 1.5
        return pen

    best = min(cands, key=_score)
    best_ft = _round50(float(best.get("alt_agl_ft") or 0))
    tke_b = float(best.get("tke_m2s2") or 0.0)
    cc_b = int(best.get("cc_pct") or 0)
    ice_b = int(best.get("icing_level_sev") or 0)
    wkt_b = best.get("wind_kt")
    wdir_m = best.get("wind_dir_mag")

    if ice_b > 0 or cc_b >= 60 or tke_b >= 1.5:
        status = "CAUTION"
    else:
        status = "OK"

    if tke_b < 0.5:
        air_txt = "air calme"
    elif tke_b < 1.5:
        air_txt = "léger brassage"
    else:
        air_txt = "turbulence"
    if cc_b >= 50:
        air_txt += f", nuages {cc_b}%"

    wind_part = ""
    if wkt_b is not None and wdir_m is not None:
        wind_part = f" · {int(round(wdir_m)) % 360:03d}°M / {int(round(wkt_b))} kt"
    elif wkt_b is not None:
        wind_part = f" · {int(round(wkt_b))} kt"

    return {
        "recommended_agl_ft": best_ft,
        "status": status,
        "label": f"Tranche conseillée : {best_ft} ft AGL ({air_txt}{wind_part})",
        "wind_kt": wkt_b,
        "wind_dir_mag": wdir_m,
        "tke_m2s2": round(tke_b, 2),
    }


def compute_comfort_info(
    step: Dict[str, Any],
    profile_levels: List[Dict[str, Any]],
    eph: Dict[str, Any],
    max_flight_alt_ft: Optional[int] = None,
) -> Dict[str, Any]:
    """Summarize passenger comfort & daytime thermal activity in clear French."""
    alt_cap = min(3500, max_flight_alt_ft) if max_flight_alt_ft else 3500
    low_tkes = [
        float(lv["tke_m2s2"])
        for lv in (profile_levels or [])
        if lv.get("tke_m2s2") is not None and (lv.get("alt_agl_ft") or 0) <= alt_cap + 500
    ]
    tke_low = max(low_tkes) if low_tkes else 0.0
    w_kt = float(step.get("wind_kt") or 0.0)
    g_kt = float(step.get("gust_kt") or w_kt)
    gust_delta = max(0.0, g_kt - w_kt)
    blh_ft = step.get("blh_ft")
    cape = float(step.get("cape_jkg") or 0.0)
    shear_sev = int(step.get("shear_sev") or 0)
    is_day = (not bool(eph.get("is_aero_night"))) and float(eph.get("sun_elevation_deg") or 0.0) > 10.0

    blh_50 = _round50(float(blh_ft)) if blh_ft is not None else None
    above_50 = _round50(float(blh_ft) + 500.0) if blh_ft is not None else None

    if tke_low >= 1.5 or gust_delta >= 12.0 or shear_sev >= 2:
        code = 2
        level = "AGITÉ"
        if is_day and blh_50 is not None and blh_50 >= 2000:
            summary = f"Air agité sous {blh_50} ft (rafales/cisaillement) — inconfortable pour un passager novice."
        else:
            summary = f"Turbulence marquée en basse couche (TKE {tke_low:.1f}, Δraf +{gust_delta:.0f} kt)."
    elif tke_low >= 0.5 or gust_delta >= 6.0 or (is_day and blh_ft is not None and blh_ft >= 2500 and (cape >= 120 or tke_low >= 0.35)):
        code = 1
        level = "BRASSÉ"
        if is_day and blh_50 is not None and blh_50 >= 2000:
            summary = f"Brassage thermique sous {blh_50} ft — plus calme au-dessus de {above_50} ft."
        else:
            summary = f"Légères secousses en basse couche (TKE {tke_low:.1f}, Δraf +{gust_delta:.0f} kt)."
    else:
        code = 0
        level = "CALME"
        summary = "Air calme attendu pour un vol confortable."

    return {
        "code": code,
        "level": level,
        "tke_low": round(tke_low, 2),
        "gust_delta_kt": round(gust_delta, 1),
        "blh_ft": blh_ft,
        "summary": summary,
    }


def compute_fog_and_trend_insight(
    enriched_hours: List[Dict[str, Any]],
    start_idx: int = 0,
) -> Optional[Dict[str, Any]]:
    """Detect expected fog/low-stratus clearing or upcoming degradation from start_idx."""
    if not enriched_hours:
        return None
    s_i = max(0, min(len(enriched_hours) - 1, int(start_idx)))

    def _is_low_imc(h: Dict[str, Any]) -> bool:
        if h.get("fog_10m"):
            return True
        vis = h.get("vis_est_m")
        if vis is not None and vis < 5000:
            return True
        c_hi = h.get("ceiling_high_ft")
        if c_hi is not None and c_hi < 1500:
            return True
        return False

    cur = enriched_hours[s_i]
    end_scan = min(len(enriched_hours), s_i + 19)
    if _is_low_imc(cur):
        has_fog = bool(cur.get("fog_10m") or (cur.get("vis_est_m") is not None and cur["vis_est_m"] < 3000))
        for j in range(s_i + 1, end_scan):
            if not _is_low_imc(enriched_hours[j]):
                return {
                    "kind": "CLEARING",
                    "ts_utc": enriched_hours[j].get("valid_ts_utc"),
                    "hour_idx": j,
                    "has_fog": has_fog,
                }
        return {
            "kind": "PERSISTENT",
            "ts_utc": None,
            "hour_idx": None,
            "has_fog": has_fog,
        }

    for j in range(s_i + 1, end_scan):
        hj = enriched_hours[j]
        if _is_low_imc(hj):
            has_fog = bool(hj.get("fog_10m") or (hj.get("vis_est_m") is not None and hj["vis_est_m"] < 3000))
            end_idx = None
            end_ts = None
            for k in range(j + 1, min(len(enriched_hours), j + 15)):
                if not _is_low_imc(enriched_hours[k]):
                    end_idx = k
                    end_ts = enriched_hours[k].get("valid_ts_utc")
                    break
            return {
                "kind": "DEGRADING",
                "start_ts_utc": hj.get("valid_ts_utc"),
                "start_idx": j,
                "end_ts_utc": end_ts,
                "end_idx": end_idx,
                "has_fog": has_fog,
            }
    return None


