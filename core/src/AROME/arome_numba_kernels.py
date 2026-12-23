#!/usr/bin/env python3
"""
Kernels Numba JIT multithreadés pour le parsing et l'assemblage AROME.
Ce module fournit des accélérations C/SIMD/OpenMP pour :
1. Détermination du code WMO (OMM 4677) & Température ressentie Steadman point par point (zéro masque temporaire).
2. Calcul du score spatial par stencil glissant 5x5 (remplace les convolutions et paddings lourds).
3. Tolérance temporelle (+/- 1h) multithreadée.
4. Médiane conditionnelle nominale sur la pile CPU (tri d'insertion ultra-rapide).
5. Précipitation maximale possible (voisinage 5x5 + fenêtre temporelle multi-membres).
6. Moteur Spatio-Temporel d'Orage 3D fusionné.
"""

import numpy as np

try:
    from src.utils.rounding import round_half_up_numba
except ImportError:
    from utils.rounding import round_half_up_numba

try:
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    nb = None
    HAS_NUMBA = False


if HAS_NUMBA:
    @nb.njit(parallel=True, fastmath={'nsz', 'arcp', 'contract', 'afn', 'reassoc'})
    def set_wmo_step_numba(
        temp,
        rh,
        ws,
        gust,
        low_cloud,
        medium_cloud,
        high_cloud,
        total_cloud,
        det_total_precip,
        det_snow_precip,
        det_graupel_precip,
        storm_prob_2d,
        pop_2d,
        nominal_precip_2d,
        out_wmo,
        out_apparent_t,
        out_final_tp,
        out_final_snow,
        fog_cloud=None
    ):
        """
        Détermine le code WMO, la température ressentie Steadman, et la précipitation finale
        en UNE passe parallèle par pixel avec évaluation court-circuitée (zéro allocation en RAM).
        """
        ny, nx = temp.shape
        for y in nb.prange(ny):
            for x in range(nx):
                t = temp[y, x]
                if np.isnan(t) or t <= -60.0 or t >= 65.0:
                    out_wmo[y, x] = -1
                    out_apparent_t[y, x] = np.nan
                    out_final_tp[y, x] = 0.0
                    out_final_snow[y, x] = 0.0
                    continue

                # 1. Nettoyage des grandeurs physiques
                h = rh[y, x]
                if np.isnan(h) or h < 0.0:
                    h = 0.0
                elif h > 100.0:
                    h = 100.0

                w = ws[y, x]
                if np.isnan(w) or w < 0.0:
                    w = 0.0

                g = gust[y, x]
                if np.isnan(g) or g < 0.0:
                    g = 0.0

                # Température ressentie Steadman / BOM
                t_safe = min(max(t, -80.0), 60.0)
                denom = max(237.7 + t_safe, 1.0)
                factor = min(max((17.27 * t_safe) / denom, -50.0), 50.0)
                e = (h / 100.0) * 6.105 * np.exp(factor)
                out_apparent_t[y, x] = t + 0.33 * e - 0.70 * w - 4.00

                # 2. Précipitations
                det_tp = det_total_precip[y, x]
                if np.isnan(det_tp) or det_tp < 0.0:
                    det_tp = 0.0

                det_sp = det_snow_precip[y, x]
                if np.isnan(det_sp) or det_sp < 0.0:
                    det_sp = 0.0

                det_gp = det_graupel_precip[y, x]
                if np.isnan(det_gp) or det_gp < 0.0:
                    det_gp = 0.0

                det_wp = max(0.0, det_tp - det_sp - det_gp)

                nom_tp = nominal_precip_2d[y, x] if nominal_precip_2d is not None else det_tp
                if np.isnan(nom_tp) or nom_tp < 0.0:
                    nom_tp = 0.0

                total_p = nom_tp
                if nominal_precip_2d is not None:
                    det_has_p = (det_tp >= 0.05)
                    det_denom = max(det_tp, 0.001)
                    if det_has_p:
                        snow_p = total_p * (det_sp / det_denom)
                        graupel_p = total_p * (det_gp / det_denom)
                        water_p = total_p * (det_wp / det_denom)
                    else:
                        snow_p = total_p if t <= 0.0 else 0.0
                        graupel_p = 0.0
                        water_p = total_p if t > 0.0 else 0.0
                else:
                    snow_p = det_sp
                    graupel_p = det_gp
                    water_p = det_wp

                out_final_tp[y, x] = round_half_up_numba(total_p) if total_p > 2.0 else total_p
                scaled_snow = total_p * (det_sp / max(det_tp, 0.001)) if det_tp >= 0.05 else (total_p if t <= 0.0 else 0.0)
                out_final_snow[y, x] = round_half_up_numba(scaled_snow) if scaled_snow > 2.0 else scaled_snow

                storm_p = storm_prob_2d[y, x] if storm_prob_2d is not None else 0.0
                if np.isnan(storm_p):
                    storm_p = 0.0

                has_pop = pop_2d is not None
                pop_val = pop_2d[y, x] if has_pop else 0.0
                if np.isnan(pop_val):
                    pop_val = 0.0

                # ------------------------------------------------------------------
                # RÈGLE 1 : ORAGES & FOUDRE (Conditionnés à précip active & PoP crédible)
                # ------------------------------------------------------------------
                has_storm_precip = (total_p >= 0.10) and ((not has_pop) or (pop_val >= 35.0))
                is_warm_hail = (graupel_p >= 0.25) and (t > 3.0) and (total_p >= 0.20)
                if has_storm_precip and ((storm_p >= 50.0) or is_warm_hail):
                    if (graupel_p >= 0.15) and (t > 2.0):
                        if (graupel_p >= 0.4) or (total_p >= 10.0) or (g >= 25.0):
                            out_wmo[y, x] = 99
                        else:
                            out_wmo[y, x] = 96
                    else:
                        out_wmo[y, x] = 95
                    continue

                # Nuages
                lc = low_cloud[y, x] if not np.isnan(low_cloud[y, x]) else 0.0
                mc = medium_cloud[y, x] if not np.isnan(medium_cloud[y, x]) else 0.0
                hc = high_cloud[y, x] if not np.isnan(high_cloud[y, x]) else 0.0
                tc = total_cloud[y, x] if not np.isnan(total_cloud[y, x]) else max(lc, max(mc, hc))

                # ------------------------------------------------------------------
                # RÈGLE 2 : PRÉCIPITATIONS ACTIVES (Précipitation totale >= 0.05 mm/h)
                # ------------------------------------------------------------------
                if total_p >= 0.05:
                    denom_p = max(total_p, 0.001)
                    ratio_snow = snow_p / denom_p
                    ratio_graupel = graupel_p / denom_p
                    ratio_water = water_p / denom_p

                    is_convective = (
                        (graupel_p > 0.0) or
                        ((g - w) >= 6.0) or
                        (g >= 11.0) or
                        (tc < 85.0)
                    )

                    # CAS A : Grésil & Neige roulée (> 30% du total)
                    if ratio_graupel > 0.30:
                        out_wmo[y, x] = 77
                        continue

                    # CAS B : Chutes de neige pure (> 50% de neige)
                    if ratio_snow > 0.50:
                        if is_convective:
                            out_wmo[y, x] = 85 if total_p < 1.0 else 86
                        else:
                            if total_p < 1.0:
                                out_wmo[y, x] = 71
                            elif total_p < 3.0:
                                out_wmo[y, x] = 73
                            else:
                                out_wmo[y, x] = 75
                        continue

                    # CAS C : Pluie et neige mêlées
                    if (ratio_snow >= 0.20) and (ratio_water >= 0.20):
                        if is_convective:
                            out_wmo[y, x] = 83
                        else:
                            out_wmo[y, x] = 68 if total_p < 2.0 else 69
                        continue

                    # CAS D : Pluie verglaçante
                    if (t <= 0.0) and (ratio_water > 0.50):
                        out_wmo[y, x] = 66 if total_p < 2.5 else 67
                        continue

                    # CAS E & F : Pluie liquide (non verglaçante)
                    if (total_p <= 0.30) and (not is_convective):
                        out_wmo[y, x] = 51  # Bruine
                        continue

                    if is_convective:
                        if total_p < 2.0:
                            out_wmo[y, x] = 80
                        elif total_p < 6.0:
                            out_wmo[y, x] = 81
                        else:
                            out_wmo[y, x] = 82
                    else:
                        if total_p < 2.0:
                            out_wmo[y, x] = 61
                        elif total_p < 6.0:
                            out_wmo[y, x] = 63
                        else:
                            out_wmo[y, x] = 65
                    continue

                # ------------------------------------------------------------------
                # RÈGLE 3 : TEMPS SEC (total_p < 0.05 mm/h)
                # ------------------------------------------------------------------
                if (fog_cloud is not None) and (not np.isnan(fog_cloud[y, x])):
                    # Méthode Ventusky : fraction nuageuse AROME HP2 à 10 m AGL
                    fc = min(max(fog_cloud[y, x], 0.0), 100.0)
                    if fc >= 50.0:
                        out_wmo[y, x] = 48 if t <= 0.0 else 45
                        continue
                    elif fc >= 20.0:
                        out_wmo[y, x] = 10
                        continue
                else:
                    # Repli thermodynamique si HP2 (fog_cloud_cover) est absent ou NaN
                    rh_safe = min(max(h, 1.0), 100.0)
                    alpha = (17.625 * t) / (243.04 + t) + np.log(rh_safe / 100.0)
                    dew_point = (243.04 * alpha) / (17.625 - alpha)
                    dew_point_spread = max(0.0, t - dew_point)

                    # Brouillard (WMO 45 / 48)
                    fog_near_sat = (h >= 96.0) and (dew_point_spread <= 0.6)
                    fog_cond = (lc >= 50.0) or ((h >= 98.0) and (lc >= 30.0))
                    fog_rad = (
                        (fog_near_sat and fog_cond and (w >= 0.5) and (w <= 2.8) and (g <= 5.5))
                        or ((h >= 98.0) and (dew_point_spread <= 0.4) and (lc >= 75.0) and (w < 0.5) and (g <= 4.0))
                    )
                    fog_adv = (h >= 97.5) and (dew_point_spread <= 0.4) and (lc >= 85.0) and (w <= 4.5) and (g <= 8.0)

                    if fog_rad or fog_adv:
                        out_wmo[y, x] = 48 if t <= 0.0 else 45
                        continue

                    # Brume (WMO 10) : radiative (sous nuages bas ou ciel clair très humide) et advection
                    mist_near_sat = (h >= 90.0) and (dew_point_spread <= 1.6)
                    mist_cond = (lc >= 40.0) or ((h >= 93.0) and (dew_point_spread <= 1.1) and (lc >= 20.0))
                    mist_rad = mist_near_sat and mist_cond and (w <= 3.0) and (g <= 6.0)
                    mist_clear = (h >= 95.0) and (dew_point_spread <= 0.8) and (w <= 2.5) and (g <= 5.0)
                    mist_adv = (h >= 95.0) and (dew_point_spread <= 0.8) and (lc >= 80.0) and (w <= 5.0) and (g <= 8.5)

                    if mist_rad or mist_clear or mist_adv:
                        out_wmo[y, x] = 10
                        continue

                # Ciel sec standard
                wmo_code = -1
                if (lc < 20.0) and (mc < 20.0) and (hc < 30.0):
                    wmo_code = 0  # Ciel clair
                elif (hc >= 50.0) and (lc < 15.0) and (mc < 15.0):
                    wmo_code = 4  # Voilé
                elif (hc > lc) and (hc > mc) and (hc >= 15.0) and (lc < 5.0) and (mc < 5.0):
                    wmo_code = 4  # Voilé
                else:
                    opaque = max(lc, mc)
                    if opaque <= 30.0:
                        wmo_code = 1
                    elif opaque <= 70.0:
                        wmo_code = 2
                    else:
                        wmo_code = 3

                # Cohérence PoP / Ciel
                if pop_2d is not None:
                    pop_val = pop_2d[y, x]
                    if np.isnan(pop_val):
                        pop_val = 0.0
                    if wmo_code == 0 and pop_val >= 60.0:
                        wmo_code = 2
                    elif (wmo_code == 0 or wmo_code == 1) and pop_val >= 80.0:
                        wmo_code = 3

                out_wmo[y, x] = wmo_code


    @nb.njit(inline='always')
    def _precip_hit_weight_numba(p, is_drizzle_env):
        if p >= 0.10:
            return 1.0
        if is_drizzle_env and p >= 0.04:
            return 0.25 + 0.50 * ((p - 0.04) / 0.06)
        if p >= 0.05:
            return 0.45 * ((p - 0.05) / 0.05)
        return 0.0


    @nb.njit(parallel=True, fastmath=True)
    def compute_single_member_spatial_score_numba(precip, drizzle_mask, out_score):
        """
        Calcule le score spatial d'un membre (2D ou 3D) via stencil 5x5 sans padding ni allocation mémoire.
        Reproduit rigoureusement les conditions de réflexion de frontières SciPy.
        """
        if precip.ndim == 2:
            ny, nx = precip.shape
            has_drizzle = drizzle_mask is not None
            for y in nb.prange(ny):
                for x in range(nx):
                    p = precip[y, x]
                    if np.isnan(p) or p < 0.0:
                        p = 0.0
                    env_d = drizzle_mask[y, x] if has_drizzle else False
                    hit = _precip_hit_weight_numba(p, env_d)

                    sum_3 = 0.0
                    sum_5 = 0.0
                    max_v1 = 0.0
                    max_v2 = 0.0

                    for dy in range(-2, 3):
                        yy = y + dy
                        if yy < 0:
                            yy = -1 - yy
                        elif yy >= ny:
                            yy = 2 * ny - 1 - yy

                        for dx in range(-2, 3):
                            xx = x + dx
                            if xx < 0:
                                xx = -1 - xx
                            elif xx >= nx:
                                xx = 2 * nx - 1 - xx

                            p_val = precip[yy, xx]
                            if np.isnan(p_val) or p_val < 0.0:
                                p_val = 0.0
                            d_env = drizzle_mask[yy, xx] if has_drizzle else False
                            v = _precip_hit_weight_numba(p_val, d_env)

                            sum_5 += v
                            if -1 <= dy <= 1 and -1 <= dx <= 1:
                                sum_3 += v
                                if (dy != 0 or dx != 0) and v > max_v1:
                                    max_v1 = v
                            else:
                                if v > max_v2:
                                    max_v2 = v

                    count_1 = max(0.0, sum_3 - hit)
                    count_2 = max(0.0, sum_5 - sum_3)

                    score_p = hit * 0.80
                    raw_1 = 0.15 if count_1 >= 2.0 else (0.05 * count_1 if count_1 >= 0.25 else 0.0)
                    score_1 = min(raw_1, 0.15 * max_v1)
                    raw_2 = 0.05 * min(count_2, 1.0) if count_2 >= 0.25 else 0.0
                    score_2 = min(raw_2, 0.05 * max_v2)
                    out_score[y, x] = min(score_p + score_1 + score_2, 1.0)

        elif precip.ndim == 3:
            n_steps, ny, nx = precip.shape
            has_drizzle = drizzle_mask is not None
            for t in range(n_steps):
                for y in nb.prange(ny):
                    for x in range(nx):
                        p = precip[t, y, x]
                        if np.isnan(p) or p < 0.0:
                            p = 0.0
                        env_d = drizzle_mask[t, y, x] if has_drizzle else False
                        hit = _precip_hit_weight_numba(p, env_d)

                        sum_3 = 0.0
                        sum_5 = 0.0
                        max_v1 = 0.0
                        max_v2 = 0.0

                        for dy in range(-2, 3):
                            yy = y + dy
                            if yy < 0:
                                yy = -1 - yy
                            elif yy >= ny:
                                yy = 2 * ny - 1 - yy

                            for dx in range(-2, 3):
                                xx = x + dx
                                if xx < 0:
                                    xx = -1 - xx
                                elif xx >= nx:
                                    xx = 2 * nx - 1 - xx

                                p_val = precip[t, yy, xx]
                                if np.isnan(p_val) or p_val < 0.0:
                                    p_val = 0.0
                                d_env = drizzle_mask[t, yy, xx] if has_drizzle else False
                                v = _precip_hit_weight_numba(p_val, d_env)

                                sum_5 += v
                                if -1 <= dy <= 1 and -1 <= dx <= 1:
                                    sum_3 += v
                                    if (dy != 0 or dx != 0) and v > max_v1:
                                        max_v1 = v
                                else:
                                    if v > max_v2:
                                        max_v2 = v

                        count_1 = max(0.0, sum_3 - hit)
                        count_2 = max(0.0, sum_5 - sum_3)

                        score_p = hit * 0.80
                        raw_1 = 0.15 if count_1 >= 2.0 else (0.05 * count_1 if count_1 >= 0.25 else 0.0)
                        score_1 = min(raw_1, 0.15 * max_v1)
                        raw_2 = 0.05 * min(count_2, 1.0) if count_2 >= 0.25 else 0.0
                        score_2 = min(raw_2, 0.05 * max_v2)
                        out_score[t, y, x] = min(score_p + score_1 + score_2, 1.0)


    @nb.njit(parallel=True, fastmath=True)
    def apply_temporal_tolerance_numba(s_spatial, w, out_st):
        """Applique la tolérance horaire (+/- 1h) en parallèle sur tous les cœurs CPU."""
        n_steps, ny, nx = s_spatial.shape
        for t in range(n_steps):
            t_prev = max(0, t - 1)
            t_next = min(n_steps - 1, t + 1)
            for y in nb.prange(ny):
                for x in range(nx):
                    v0 = s_spatial[t, y, x]
                    v_prev = w * s_spatial[t_prev, y, x] if t > 0 else 0.0
                    v_next = w * s_spatial[t_next, y, x] if t < n_steps - 1 else 0.0
                    out_st[t, y, x] = max(v0, max(v_prev, v_next))


    @nb.njit(parallel=True, fastmath=True)
    def compute_nominal_precip_numba(
        det_precip_3d,
        pearo_hourly_4d,
        pop_3d,
        max_ens_step,
        out_nominal,
        pop_threshold=50.0,
        rain_threshold=0.02
    ):
        """
        Calcule la médiane conditionnelle des membres pluvieux (> 0.02 mm/h)
        sur la pile registre de chaque thread CPU (gain x45+ vs np.nanmedian).
        Ne s'active que lorsque la pluie est le scénario majoritaire (PoP >= 50%).
        """
        n_steps, ny, nx = det_precip_3d.shape
        nb_pearo = pearo_hourly_4d.shape[0] if pearo_hourly_4d is not None else 0

        for t in range(n_steps):
            for y in nb.prange(ny):
                vals = np.empty(16, dtype=np.float32)
                for x in range(nx):
                    pop_val = pop_3d[t, y, x]
                    if pop_val < pop_threshold:
                        out_nominal[t, y, x] = 0.0
                        continue

                    if t >= max_ens_step or nb_pearo == 0:
                        d = det_precip_3d[t, y, x]
                        out_nominal[t, y, x] = d if d > rain_threshold else 0.0
                        continue

                    # Récolte des membres pluvieux
                    count = 0
                    d0 = det_precip_3d[t, y, x]
                    if d0 > rain_threshold:
                        vals[count] = d0
                        count += 1

                    for m in range(nb_pearo):
                        pm = pearo_hourly_4d[m, t, y, x]
                        if pm > rain_threshold:
                            vals[count] = pm
                            count += 1

                    if count == 0:
                        out_nominal[t, y, x] = 0.0
                    elif count == 1:
                        out_nominal[t, y, x] = vals[0]
                    else:
                        # Insertion sort local sur registre
                        for i in range(1, count):
                            key = vals[i]
                            j = i - 1
                            while j >= 0 and vals[j] > key:
                                vals[j + 1] = vals[j]
                                j -= 1
                            vals[j + 1] = key

                        mid = count // 2
                        if count % 2 == 1:
                            out_nominal[t, y, x] = vals[mid]
                        else:
                            out_nominal[t, y, x] = 0.5 * (vals[mid - 1] + vals[mid])


    @nb.njit(parallel=True, fastmath=True)
    def compute_max_possible_precip_numba(
        det_precip_3d,
        pearo_hourly_4d,
        max_ens_step,
        out_max_precip,
        pop_3d=None,
        rain_threshold=0.02,
        pop_fallback_threshold=25.0
    ):
        """
        Calcule la précipitation maximale possible (mèche translucide) :
          1. Si au moins un membre pleut sur le point exact p (multi_max > rain_threshold) :
             retourne uniquement le maximum des membres sur le point exact p.
          2. En secours uniquement (si tous les membres sont à 0 mm sur le point p mais que PoP >= 25%) :
             va chercher le maximum dans le voisinage 5x5 et +/- 1h ayant déclenché la PoP.
        """
        n_steps, ny, nx = det_precip_3d.shape
        nb_pearo = pearo_hourly_4d.shape[0] if pearo_hourly_4d is not None else 0
        has_pop = pop_3d is not None

        # 1. Multi-member max strictement sur le point exact p (t, y, x)
        multi_max = np.empty((n_steps, ny, nx), dtype=np.float32)
        for t in range(n_steps):
            for y in nb.prange(ny):
                for x in range(nx):
                    m_val = det_precip_3d[t, y, x]
                    if np.isnan(m_val) or m_val < 0.0:
                        m_val = 0.0
                    if t < max_ens_step and nb_pearo > 0:
                        for m in range(nb_pearo):
                            p = pearo_hourly_4d[m, t, y, x]
                            if not np.isnan(p) and p > m_val:
                                m_val = p
                    multi_max[t, y, x] = m_val

        # 2. Affectation : Max du point p si > rain_threshold, sinon secours 5x5 & +/-1h si PoP >= 25%
        for t in range(n_steps):
            t_prev = max(0, t - 1)
            t_next = min(n_steps - 1, t + 1)
            for y in nb.prange(ny):
                for x in range(nx):
                    p_max = multi_max[t, y, x]
                    if p_max > rain_threshold:
                        out_max_precip[t, y, x] = p_max
                        continue

                    if has_pop and pop_3d[t, y, x] < pop_fallback_threshold:
                        out_max_precip[t, y, x] = 0.0
                        continue

                    # Secours voisinage 5x5 et +/- 1h uniquement quand le point p est sec mais PoP >= 25%
                    max_v = 0.0
                    for dy in range(-2, 3):
                        yy = y + dy
                        if yy < 0:
                            yy = -1 - yy
                        elif yy >= ny:
                            yy = 2 * ny - 1 - yy
                        for dx in range(-2, 3):
                            xx = x + dx
                            if xx < 0:
                                xx = -1 - xx
                            elif xx >= nx:
                                xx = 2 * nx - 1 - xx
                            v0 = multi_max[t, yy, xx]
                            v_prev = multi_max[t_prev, yy, xx]
                            v_next = multi_max[t_next, yy, xx]
                            v_st = max(v0, max(v_prev, v_next))
                            if v_st > max_v:
                                max_v = v_st
                    out_max_precip[t, y, x] = max_v


    @nb.njit(parallel=True, fastmath=True)
    def compute_ensemble_precip_episodes_numba(
        det_precip_3d,
        pearo_hourly_4d,
        pop_3d,
        max_ens_step,
        out_nominal,
        out_q90,
        out_cond,
        rain_threshold=0.02,
        ep_pop_threshold=15.0
    ):
        """
        Post-traitement ensembliste PE-AROME par segmentation d'épisodes pluvieux (Wet Spells) :
          1. Pour chaque heure t < max_ens_step (si PoP >= ep_pop_threshold) :
             - out_cond[t, y, x] : Médiane conditionnelle brute des membres pluvieux (>= rain_threshold) sur le point p.
             - out_q90[t, y, x]  : 90e centile (Q90) de l'ensemble sur le point p.
          2. Segmentation temporelle en épisodes pluvieux continus (Wet Spells) :
             - Ouverture dès que PoP >= 15%.
             - Fermeture après 2 heures consécutives avec PoP < 15% (un creux isolé de 1h est ponté).
          3. Allocation de volume par épisode (PMM Temporel) :
             - Q_cible = Médiane des cumuls d'épisode des M membres.
             - N_pluie = round(Médiane du nombre d'heures pluvieuses >= 0.02 mm des M membres).
             - Sélection des N_pluie meilleures heures (triées par PoP décroissante puis I_cond décroissante)
               + toute heure où PoP >= 50%.
             - Normalisation conservatrice de volume sur les heures actives afin que sum(out_nominal) == Q_cible.
        """
        n_steps, ny, nx = det_precip_3d.shape
        nb_pearo = pearo_hourly_4d.shape[0] if pearo_hourly_4d is not None else 0
        total_members = 1 + nb_pearo
        ens_limit = min(n_steps, max_ens_step) if nb_pearo > 0 else 0

        for y in nb.prange(ny):
            all_vals = np.empty(total_members, dtype=np.float32)
            wet_vals = np.empty(total_members, dtype=np.float32)
            q_members = np.empty(total_members, dtype=np.float32)
            n_members = np.empty(total_members, dtype=np.float32)
            ep_hours = np.empty(n_steps, dtype=np.int32)
            ep_active = np.empty(n_steps, dtype=np.uint8)

            for x in range(nx):
                # 1. Passe horaire : calcul de I_cond et Q90 sur le point exact p
                for t in range(n_steps):
                    out_nominal[t, y, x] = 0.0
                    out_q90[t, y, x] = 0.0
                    out_cond[t, y, x] = 0.0

                    pop_val = pop_3d[t, y, x]
                    if np.isnan(pop_val):
                        pop_val = 0.0

                    if t >= ens_limit:
                        d = det_precip_3d[t, y, x]
                        if np.isnan(d) or d < 0.0:
                            d = 0.0
                        if d >= rain_threshold:
                            if pop_val >= 50.0:
                                out_nominal[t, y, x] = d
                            if pop_val >= ep_pop_threshold:
                                out_q90[t, y, x] = d
                                out_cond[t, y, x] = d
                        continue

                    if pop_val < ep_pop_threshold:
                        continue

                    # Collecte des M membres sur le point exact p = (y, x)
                    d0 = det_precip_3d[t, y, x]
                    if np.isnan(d0) or d0 < 0.0:
                        d0 = 0.0
                    all_vals[0] = d0
                    wet_count = 0
                    if d0 >= rain_threshold:
                        wet_vals[wet_count] = d0
                        wet_count += 1

                    for m in range(nb_pearo):
                        pm = pearo_hourly_4d[m, t, y, x]
                        if np.isnan(pm) or pm < 0.0:
                            pm = 0.0
                        all_vals[1 + m] = pm
                        if pm >= rain_threshold:
                            wet_vals[wet_count] = pm
                            wet_count += 1

                    # Médiane conditionnelle brute (I_cond)
                    if wet_count == 0:
                        i_cond = 0.0
                    elif wet_count == 1:
                        i_cond = wet_vals[0]
                    else:
                        for i in range(1, wet_count):
                            key = wet_vals[i]
                            j = i - 1
                            while j >= 0 and wet_vals[j] > key:
                                wet_vals[j + 1] = wet_vals[j]
                                j -= 1
                            wet_vals[j + 1] = key
                        mid_w = wet_count // 2
                        if wet_count % 2 == 1:
                            i_cond = wet_vals[mid_w]
                        else:
                            i_cond = 0.5 * (wet_vals[mid_w - 1] + wet_vals[mid_w])

                    out_cond[t, y, x] = i_cond

                    # Centile Q90 sur les M membres
                    for i in range(1, total_members):
                        key = all_vals[i]
                        j = i - 1
                        while j >= 0 and all_vals[j] > key:
                            all_vals[j + 1] = all_vals[j]
                            j -= 1
                        all_vals[j + 1] = key

                    pos = 0.90 * (total_members - 1)
                    idx_lo = int(np.floor(pos))
                    idx_hi = idx_lo + 1 if (idx_lo + 1) < total_members else (total_members - 1)
                    frac = pos - idx_lo
                    q90 = all_vals[idx_lo] + frac * (all_vals[idx_hi] - all_vals[idx_lo])
                    out_q90[t, y, x] = q90 if q90 >= rain_threshold else 0.0

                # 2. Segmentation en épisodes pluvieux (Wet Spells) sur [0 .. ens_limit - 1]
                in_episode = False
                h_start = 0
                h_last_wet = 0

                for t in range(ens_limit):
                    pop_t = pop_3d[t, y, x]
                    if np.isnan(pop_t):
                        pop_t = 0.0
                    is_wet_pop = (pop_t >= ep_pop_threshold)

                    if not in_episode:
                        if is_wet_pop:
                            in_episode = True
                            h_start = t
                            h_last_wet = t
                    else:
                        if is_wet_pop:
                            h_last_wet = t

                    # Vérifier si l'épisode ouvert doit se fermer à l'issue de l'heure t
                    if in_episode and (not is_wet_pop or t == ens_limit - 1):
                        close_episode = False
                        if t == ens_limit - 1:
                            close_episode = True
                        else:
                            pop_next = pop_3d[t + 1, y, x]
                            if np.isnan(pop_next):
                                pop_next = 0.0
                            # 2 heures consécutives avec PoP < 15% ferment l'épisode
                            if (not is_wet_pop) and (pop_next < ep_pop_threshold):
                                close_episode = True

                        if close_episode:
                            h_end = h_last_wet
                            ep_len = h_end - h_start + 1

                            # Cumul Q_m et durée N_m par membre sur l'épisode [h_start .. h_end]
                            max_ep_pop = 0.0
                            for h in range(h_start, h_end + 1):
                                ph = pop_3d[h, y, x]
                                if not np.isnan(ph) and ph > max_ep_pop:
                                    max_ep_pop = ph

                            for m in range(total_members):
                                q_m = 0.0
                                n_m = 0.0
                                for h in range(h_start, h_end + 1):
                                    val = det_precip_3d[h, y, x] if m == 0 else pearo_hourly_4d[m - 1, h, y, x]
                                    if np.isnan(val) or val < 0.0:
                                        val = 0.0
                                    q_m += val
                                    if val >= 0.05:
                                        n_m += 1.0
                                q_members[m] = q_m
                                n_members[m] = n_m

                            # Tri de q_members et n_members pour extraire Q_cible et N_pluie
                            for i in range(1, total_members):
                                key_q = q_members[i]
                                j = i - 1
                                while j >= 0 and q_members[j] > key_q:
                                    q_members[j + 1] = q_members[j]
                                    j -= 1
                                q_members[j + 1] = key_q

                                key_n = n_members[i]
                                j = i - 1
                                while j >= 0 and n_members[j] > key_n:
                                    n_members[j + 1] = n_members[j]
                                    j -= 1
                                n_members[j + 1] = key_n

                            mid_m = total_members // 2
                            if total_members % 2 == 1:
                                q_cible = q_members[mid_m]
                                n_med = n_members[mid_m]
                            else:
                                q_cible = 0.5 * (q_members[mid_m - 1] + q_members[mid_m])
                                n_med = 0.5 * (n_members[mid_m - 1] + n_members[mid_m])

                            n_pluie = int(round_half_up_numba(n_med))
                            can_allocate = (
                                (q_cible >= 0.05 and ((max_ep_pop >= 45.0) or (q_cible >= 0.15)))
                                or (q_cible >= rain_threshold and max_ep_pop >= 65.0)
                            )

                            if can_allocate:
                                if n_pluie < 1:
                                    n_pluie = 1
                                max_active_hours = max(1, int(np.floor(q_cible / 0.08)))

                                for i in range(ep_len):
                                    ep_hours[i] = h_start + i
                                    ep_active[i] = 0

                                # Tri décroissant par PoP(h), puis par I_cond(h) en cas d'égalité
                                for i in range(1, ep_len):
                                    h_key = ep_hours[i]
                                    pop_key = pop_3d[h_key, y, x]
                                    cond_key = out_cond[h_key, y, x]
                                    j = i - 1
                                    while j >= 0:
                                        h_j = ep_hours[j]
                                        pop_j = pop_3d[h_j, y, x]
                                        cond_j = out_cond[h_j, y, x]
                                        if (pop_j < pop_key) or (pop_j == pop_key and cond_j < cond_key):
                                            ep_hours[j + 1] = h_j
                                            j -= 1
                                        else:
                                            break
                                    ep_hours[j + 1] = h_key

                                sum_weights = 0.0
                                active_count = 0
                                for i in range(ep_len):
                                    if active_count >= max_active_hours:
                                        break
                                    h_i = ep_hours[i]
                                    if (i < n_pluie) or (pop_3d[h_i, y, x] >= 50.0 and out_cond[h_i, y, x] >= 0.05):
                                        ep_active[i] = 1
                                        active_count += 1
                                        w_h = out_cond[h_i, y, x]
                                        if w_h < rain_threshold:
                                            w_h = rain_threshold
                                        sum_weights += w_h

                                if sum_weights > 0.0:
                                    scale = q_cible / sum_weights
                                    for i in range(ep_len):
                                        if ep_active[i] == 1:
                                            h_i = ep_hours[i]
                                            w_h = out_cond[h_i, y, x]
                                            if w_h < rain_threshold:
                                                w_h = rain_threshold
                                            out_nominal[h_i, y, x] = w_h * scale

                            in_episode = False


    @nb.njit(parallel=True, fastmath=True)
    def compute_thunderstorm_prob_numba(
        graupel_3d,
        total_precip_3d,
        wind_speed_3d,
        gust_speed_3d,
        out_storm_prob,
        temp_3d=None,
        lightning_3d=None
    ):
        """
        Calcule la probabilité d'orage spatio-temporelle en un pipeline fusionné 3D :
        Score convectif unitaire (filtré thermiquement et par intensité) -> Convolution 5x5 -> Max 5x5
        -> Lissage temporel +/- 1h anti-bavage sur heures sèches -> Core boost.
        """
        n_steps, ny, nx = total_precip_3d.shape
        local_score = np.empty((n_steps, ny, nx), dtype=np.float32)
        has_graupel = graupel_3d is not None
        has_temp = temp_3d is not None
        has_lightning = lightning_3d is not None

        # 1. Score convectif local unitaire
        for t in range(n_steps):
            for y in nb.prange(ny):
                for x in range(nx):
                    g = graupel_3d[t, y, x] if has_graupel else 0.0
                    if np.isnan(g) or g < 0.0:
                        g = 0.0
                    tp = total_precip_3d[t, y, x]
                    if np.isnan(tp) or tp < 0.0:
                        tp = 0.0
                    ws = wind_speed_3d[t, y, x]
                    if np.isnan(ws) or ws < 0.0:
                        ws = 0.0
                    gust = gust_speed_3d[t, y, x]
                    if np.isnan(gust) or gust < 0.0:
                        gust = 0.0

                    # Filtre thermodynamique hivernal (bloque la neige roulée / grésil orographique <= 2°C)
                    if has_temp:
                        tc = temp_3d[t, y, x]
                        if np.isnan(tc) or tc <= 2.0:
                            f_therm = 0.0
                        elif tc < 10.0:
                            f_therm = (tc - 2.0) / 8.0
                        else:
                            f_therm = 1.0
                    else:
                        f_therm = 1.0

                    # Garde-fou d'intensité minimale sur le score local
                    if tp < 0.10:
                        f_precip = 0.0
                    elif tp < 0.30:
                        f_precip = (tp - 0.10) / 0.20
                    else:
                        f_precip = 1.0

                    c_graupel = min(max(0.0, g - 0.05) / 0.55, 1.0)
                    c_rain = min(max(0.0, tp - 0.5) / 4.5, 1.0)
                    c_gust = min(max(0.0, (gust - ws) - 5.0) / 8.0, 1.0)
                    c_g_has = 1.0 if c_graupel > 0.0 else 0.0

                    conv_score = (0.75 * c_graupel + 0.60 * (c_rain * c_gust) + 0.35 * c_rain * c_g_has) * f_therm * f_precip

                    if has_lightning:
                        lgt = lightning_3d[t, y, x]
                        if not np.isnan(lgt) and lgt > 0.0:
                            lgt_score = min(lgt / 0.05, 1.0)
                            if lgt_score > conv_score:
                                conv_score = lgt_score

                    local_score[t, y, x] = min(max(conv_score, 0.0), 1.0)

        # 2. Convolution spatiale 5x5 + maximum local
        w_sum = 1.64
        w_mat = np.array([
            [0.02, 0.04, 0.06, 0.04, 0.02],
            [0.04, 0.08, 0.12, 0.08, 0.04],
            [0.06, 0.12, 0.20, 0.12, 0.06],
            [0.04, 0.08, 0.12, 0.08, 0.04],
            [0.02, 0.04, 0.06, 0.04, 0.02]
        ], dtype=np.float32)

        spatial_prob = np.empty((n_steps, ny, nx), dtype=np.float32)

        for t in range(n_steps):
            for y in nb.prange(ny):
                for x in range(nx):
                    conv = 0.0
                    max_val = 0.0
                    for dy in range(-2, 3):
                        yy = y + dy
                        for dx in range(-2, 3):
                            xx = x + dx
                            val = 0.0
                            if 0 <= yy < ny and 0 <= xx < nx:
                                val = local_score[t, yy, xx]
                            w = w_mat[dy + 2, dx + 2] / w_sum
                            conv += w * val
                            if val > max_val:
                                max_val = val

                    sp = 0.60 * (conv * 3.0) + 0.40 * max_val
                    spatial_prob[t, y, x] = min(max(sp, 0.0), 1.0)

        # 3. Intégration temporelle (anti-bavage sur heures sèches) et core boost
        for t in range(n_steps):
            t_prev = max(0, t - 1)
            t_next = min(n_steps - 1, t + 1)
            for y in nb.prange(ny):
                for x in range(nx):
                    sp_curr = spatial_prob[t, y, x]
                    sp_prev = spatial_prob[t_prev, y, x]
                    sp_next = spatial_prob[t_next, y, x]
                    temp_p = 0.20 * sp_prev + 0.60 * sp_curr + 0.20 * sp_next

                    tp = total_precip_3d[t, y, x]
                    if np.isnan(tp) or tp < 0.0:
                        tp = 0.0
                    loc = local_score[t, y, x]
                    if tp < 0.10 and loc < 0.25:
                        neigh_max = max(sp_prev, sp_next)
                        cap = max(sp_curr, 0.35 * neigh_max)
                        if temp_p > cap:
                            temp_p = cap

                    if loc >= 0.5:
                        final_p = max(temp_p, 0.70)
                    else:
                        final_p = temp_p
                    out_storm_prob[t, y, x] = min(max(final_p * 100.0, 0.0), 100.0)


    @nb.njit(parallel=True, fastmath={'nsz', 'arcp', 'contract', 'afn', 'reassoc'})
    def assemble_arome_step_direct_numba(
        lat, lon, temp, rh, p_msl, ws, wdir, gust,
        low_cloud, medium_cloud, high_cloud, total_cloud,
        det_total_precip, det_snow_precip, det_graupel_precip,
        step_storm_prob, step_pop, step_nominal_precip, step_q90_precip, step_cond_precip,
        out_valid, out_lat, out_lon, out_wmo, out_storm_p, out_pop,
        out_temp, out_apparent_t, out_rh, out_pressure,
        out_ws, out_wdir, out_gust,
        out_total_precip, out_q90_precip, out_cond_precip, out_snow_precip,
        out_low_cloud, out_med_cloud, out_high_cloud, out_tot_cloud,
        fog_cloud=None
    ):
        """
        Assemble et remplit l'intégralité d'un pas horaire AROME dans les vues mémoires
        du tableau structuré FINAL_WEATHER_POINT_DTYPE en une seule passe multithreadée.
        """
        ny, nx = temp.shape
        has_storm = step_storm_prob is not None
        has_pop = step_pop is not None
        has_nom = step_nominal_precip is not None
        has_q90_p = step_q90_precip is not None
        has_cond_p = step_cond_precip is not None
        has_graup = det_graupel_precip is not None
        has_snow = det_snow_precip is not None
        has_tot_c = total_cloud is not None
        has_fog_c = fog_cloud is not None

        for y in nb.prange(ny):
            for x in range(nx):
                t = temp[y, x]
                is_valid = (not np.isnan(t)) and (t > -60.0) and (t < 65.0)
                out_valid[y, x] = is_valid
                out_lat[y, x] = lat[y, x]
                out_lon[y, x] = lon[y, x]

                if not is_valid:
                    out_wmo[y, x] = -1
                    out_storm_p[y, x] = 0.0
                    out_pop[y, x] = 0.0
                    out_temp[y, x] = t
                    out_apparent_t[y, x] = np.nan
                    out_rh[y, x] = rh[y, x]
                    out_pressure[y, x] = p_msl[y, x]
                    out_ws[y, x] = ws[y, x]
                    out_wdir[y, x] = wdir[y, x]
                    out_gust[y, x] = gust[y, x]
                    out_total_precip[y, x] = 0.0
                    out_q90_precip[y, x] = 0.0
                    out_cond_precip[y, x] = 0.0
                    out_snow_precip[y, x] = 0.0
                    out_low_cloud[y, x] = low_cloud[y, x]
                    out_med_cloud[y, x] = medium_cloud[y, x]
                    out_high_cloud[y, x] = high_cloud[y, x]
                    out_tot_cloud[y, x] = total_cloud[y, x] if has_tot_c else 0.0
                    continue

                h = rh[y, x]
                if np.isnan(h) or h < 0.0:
                    h = 0.0
                elif h > 100.0:
                    h = 100.0

                w = ws[y, x]
                if np.isnan(w) or w < 0.0:
                    w = 0.0

                g = gust[y, x]
                if np.isnan(g) or g < 0.0:
                    g = 0.0

                # Température ressentie Steadman / BOM
                t_safe = min(max(t, -80.0), 60.0)
                denom = max(237.7 + t_safe, 1.0)
                factor = min(max((17.27 * t_safe) / denom, -50.0), 50.0)
                e = (h / 100.0) * 6.105 * np.exp(factor)
                app_t = t + 0.33 * e - 0.70 * w - 4.00

                # Précipitations
                det_tp = det_total_precip[y, x]
                if np.isnan(det_tp) or det_tp < 0.0:
                    det_tp = 0.0

                det_sp = det_snow_precip[y, x] if has_snow else 0.0
                if np.isnan(det_sp) or det_sp < 0.0:
                    det_sp = 0.0

                det_gp = det_graupel_precip[y, x] if has_graup else 0.0
                if np.isnan(det_gp) or det_gp < 0.0:
                    det_gp = 0.0

                det_wp = max(0.0, det_tp - det_sp - det_gp)

                nom_tp = step_nominal_precip[y, x] if has_nom else det_tp
                if np.isnan(nom_tp) or nom_tp < 0.0:
                    nom_tp = 0.0

                total_p = nom_tp
                if has_nom:
                    det_has_p = (det_tp >= 0.05)
                    det_denom = max(det_tp, 0.001)
                    if det_has_p:
                        snow_p = total_p * (det_sp / det_denom)
                        graupel_p = total_p * (det_gp / det_denom)
                        water_p = total_p * (det_wp / det_denom)
                    else:
                        snow_p = total_p if t <= 0.0 else 0.0
                        graupel_p = 0.0
                        water_p = total_p if t > 0.0 else 0.0
                else:
                    snow_p = det_sp
                    graupel_p = det_gp
                    water_p = det_wp

                scaled_tp = round_half_up_numba(total_p) if total_p > 2.0 else total_p
                raw_scaled_snow = total_p * (det_sp / max(det_tp, 0.001)) if det_tp >= 0.05 else (total_p if t <= 0.0 else 0.0)
                scaled_snow = round_half_up_numba(raw_scaled_snow) if raw_scaled_snow > 2.0 else raw_scaled_snow

                raw_q90_p = step_q90_precip[y, x] if has_q90_p else det_tp
                if np.isnan(raw_q90_p) or raw_q90_p < 0.0:
                    raw_q90_p = 0.0
                final_q90_p = round_half_up_numba(raw_q90_p) if raw_q90_p > 2.0 else raw_q90_p

                raw_cond_p = step_cond_precip[y, x] if has_cond_p else det_tp
                if np.isnan(raw_cond_p) or raw_cond_p < 0.0:
                    raw_cond_p = 0.0
                final_cond_p = round_half_up_numba(raw_cond_p) if raw_cond_p > 2.0 else raw_cond_p

                storm_p = step_storm_prob[y, x] if has_storm else 0.0
                if np.isnan(storm_p):
                    storm_p = 0.0

                pop_val = step_pop[y, x] if has_pop else 0.0
                if np.isnan(pop_val):
                    pop_val = 0.0

                # ------------------------------------------------------------------
                # WMO RÈGLE 1 : ORAGES & FOUDRE (Conditionnés à précip active & PoP crédible)
                # ------------------------------------------------------------------
                wmo_code = -1
                has_storm_precip = (total_p >= 0.10) and ((not has_pop) or (pop_val >= 35.0))
                is_warm_hail = (graupel_p >= 0.25) and (t > 3.0) and (total_p >= 0.20)
                if has_storm_precip and ((storm_p >= 50.0) or is_warm_hail):
                    if (graupel_p >= 0.15) and (t > 2.0):
                        if (graupel_p >= 0.4) or (total_p >= 10.0) or (g >= 25.0):
                            wmo_code = 99
                        else:
                            wmo_code = 96
                    else:
                        wmo_code = 95
                else:
                    lc = low_cloud[y, x] if not np.isnan(low_cloud[y, x]) else 0.0
                    mc = medium_cloud[y, x] if not np.isnan(medium_cloud[y, x]) else 0.0
                    hc = high_cloud[y, x] if not np.isnan(high_cloud[y, x]) else 0.0
                    tc = total_cloud[y, x] if (has_tot_c and not np.isnan(total_cloud[y, x])) else max(lc, max(mc, hc))

                    # ------------------------------------------------------------------
                    # WMO RÈGLE 2 : PRÉCIPITATIONS ACTIVES
                    # ------------------------------------------------------------------
                    if total_p >= 0.05:
                        denom_p = max(total_p, 0.001)
                        ratio_snow = snow_p / denom_p
                        ratio_graupel = graupel_p / denom_p
                        ratio_water = water_p / denom_p

                        is_convective = (
                            (graupel_p > 0.0) or
                            ((g - w) >= 6.0) or
                            (g >= 11.0) or
                            (tc < 85.0)
                        )

                        if ratio_graupel > 0.30:
                            wmo_code = 77
                        elif ratio_snow > 0.50:
                            if is_convective:
                                wmo_code = 85 if total_p < 1.0 else 86
                            else:
                                if total_p < 1.0:
                                    wmo_code = 71
                                elif total_p < 3.0:
                                    wmo_code = 73
                                else:
                                    wmo_code = 75
                        elif (ratio_snow >= 0.20) and (ratio_water >= 0.20):
                            if is_convective:
                                wmo_code = 83
                            else:
                                wmo_code = 68 if total_p < 2.0 else 69
                        elif (t <= 0.0) and (ratio_water > 0.50):
                            wmo_code = 66 if total_p < 2.5 else 67
                        elif (total_p <= 0.30) and (not is_convective):
                            wmo_code = 51
                        elif is_convective:
                            if total_p < 2.0:
                                wmo_code = 80
                            elif total_p < 6.0:
                                wmo_code = 81
                            else:
                                wmo_code = 82
                        else:
                            if total_p < 2.0:
                                wmo_code = 61
                            elif total_p < 6.0:
                                wmo_code = 63
                            else:
                                wmo_code = 65
                    else:
                        # ------------------------------------------------------------------
                        # WMO RÈGLE 3 : TEMPS SEC
                        # ------------------------------------------------------------------
                        is_fog = False
                        is_mist = False
                        if has_fog_c and (not np.isnan(fog_cloud[y, x])):
                            # Méthode Ventusky : fraction nuageuse AROME HP2 à 10 m AGL
                            fc = min(max(fog_cloud[y, x], 0.0), 100.0)
                            if fc >= 50.0:
                                is_fog = True
                            elif fc >= 20.0:
                                is_mist = True
                        else:
                            # Repli thermodynamique si HP2 (fog_cloud_cover) est absent ou NaN
                            rh_safe = min(max(h, 1.0), 100.0)
                            alpha = (17.625 * t) / (243.04 + t) + np.log(rh_safe / 100.0)
                            dew_point = (243.04 * alpha) / (17.625 - alpha)
                            dew_point_spread = max(0.0, t - dew_point)

                            fog_near_sat = (h >= 96.0) and (dew_point_spread <= 0.6)
                            fog_cond = (lc >= 50.0) or ((h >= 98.0) and (lc >= 30.0))
                            fog_rad = (
                                (fog_near_sat and fog_cond and (w >= 0.5) and (w <= 2.8) and (g <= 5.5))
                                or ((h >= 98.0) and (dew_point_spread <= 0.4) and (lc >= 75.0) and (w < 0.5) and (g <= 4.0))
                            )
                            fog_adv = (h >= 97.5) and (dew_point_spread <= 0.4) and (lc >= 85.0) and (w <= 4.5) and (g <= 8.0)

                            if fog_rad or fog_adv:
                                is_fog = True
                            else:
                                mist_near_sat = (h >= 90.0) and (dew_point_spread <= 1.6)
                                mist_cond = (lc >= 40.0) or ((h >= 93.0) and (dew_point_spread <= 1.1) and (lc >= 20.0))
                                mist_rad = mist_near_sat and mist_cond and (w <= 3.0) and (g <= 6.0)
                                mist_clear = (h >= 95.0) and (dew_point_spread <= 0.8) and (w <= 2.5) and (g <= 5.0)
                                mist_adv = (h >= 95.0) and (dew_point_spread <= 0.8) and (lc >= 80.0) and (w <= 5.0) and (g <= 8.5)
                                if mist_rad or mist_clear or mist_adv:
                                    is_mist = True

                        if is_fog:
                            wmo_code = 48 if t <= 0.0 else 45
                        elif is_mist:
                            wmo_code = 10
                        else:
                            if (lc < 20.0) and (mc < 20.0) and (hc < 30.0):
                                wmo_code = 0
                            elif (hc >= 50.0) and (lc < 15.0) and (mc < 15.0):
                                wmo_code = 4
                            elif (hc > lc) and (hc > mc) and (hc >= 15.0) and (lc < 5.0) and (mc < 5.0):
                                wmo_code = 4
                            else:
                                opaque = max(lc, mc)
                                if opaque <= 30.0:
                                    wmo_code = 1
                                elif opaque <= 70.0:
                                    wmo_code = 2
                                else:
                                    wmo_code = 3

                            if has_pop:
                                if wmo_code == 0 and pop_val >= 60.0:
                                    wmo_code = 2
                                elif (wmo_code == 0 or wmo_code == 1) and pop_val >= 80.0:
                                    wmo_code = 3

                # Affectation finale du pixel dans les buffers cibles
                out_wmo[y, x] = wmo_code
                out_storm_p[y, x] = storm_p
                out_pop[y, x] = pop_val
                out_temp[y, x] = t
                out_apparent_t[y, x] = app_t
                out_rh[y, x] = rh[y, x]
                out_pressure[y, x] = p_msl[y, x]
                out_ws[y, x] = ws[y, x]
                out_wdir[y, x] = wdir[y, x]
                out_gust[y, x] = gust[y, x]
                out_total_precip[y, x] = scaled_tp
                out_q90_precip[y, x] = final_q90_p
                out_cond_precip[y, x] = final_cond_p
                out_snow_precip[y, x] = scaled_snow
                out_low_cloud[y, x] = low_cloud[y, x]
                out_med_cloud[y, x] = medium_cloud[y, x]
                out_high_cloud[y, x] = high_cloud[y, x]
                out_tot_cloud[y, x] = total_cloud[y, x] if has_tot_c else max(low_cloud[y, x], max(medium_cloud[y, x], high_cloud[y, x]))
