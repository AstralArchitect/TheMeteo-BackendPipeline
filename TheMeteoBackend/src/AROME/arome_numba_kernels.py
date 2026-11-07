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
    import numba as nb
    HAS_NUMBA = True
except ImportError:
    nb = None
    HAS_NUMBA = False


if HAS_NUMBA:
    @nb.njit(parallel=True, fastmath=True)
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
        out_final_snow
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

                out_final_tp[y, x] = np.round(total_p) if total_p > 2.0 else total_p
                scaled_snow = total_p * (det_sp / max(det_tp, 0.001)) if det_tp >= 0.05 else (total_p if t <= 0.0 else 0.0)
                out_final_snow[y, x] = np.round(scaled_snow) if scaled_snow > 2.0 else scaled_snow

                storm_p = storm_prob_2d[y, x] if storm_prob_2d is not None else 0.0
                if np.isnan(storm_p):
                    storm_p = 0.0

                # ------------------------------------------------------------------
                # RÈGLE 1 : ORAGES & FOUDRE (Priorité absolue)
                # ------------------------------------------------------------------
                if (storm_p >= 50.0) or (graupel_p >= 0.2):
                    if graupel_p >= 0.1:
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
                rh_safe = min(max(h, 1.0), 100.0)
                alpha = (17.625 * t) / (243.04 + t) + np.log(rh_safe / 100.0)
                dew_point = (243.04 * alpha) / (17.625 - alpha)
                dew_point_spread = max(0.0, t - dew_point)

                # Brouillard
                fog_near_sat = (h >= 95.0) and (dew_point_spread <= 0.9)
                fog_cond = (lc >= 60.0) or ((h >= 95.0) and (lc >= 40.0))
                fog_rad = fog_near_sat and fog_cond and (w >= 0.8) and (w <= 2.8) and (g <= 6.5)
                fog_adv = (h >= 97.0) and (dew_point_spread <= 0.5) and (lc >= 85.0) and (w <= 5.0) and (g <= 8.5)

                if fog_rad or fog_adv:
                    out_wmo[y, x] = 48 if t <= 0.0 else 45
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
                    is_drizzle = (p > 0.02) and drizzle_mask[y, x] if has_drizzle else False
                    hit = 1.0 if (p >= 0.1 or is_drizzle) else 0.0

                    sum_3 = 0.0
                    sum_5 = 0.0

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
                            d_val = (p_val > 0.02) and drizzle_mask[yy, xx] if has_drizzle else False
                            v = 1.0 if (p_val >= 0.1 or d_val) else 0.0

                            sum_5 += v
                            if -1 <= dy <= 1 and -1 <= dx <= 1:
                                sum_3 += v

                    count_1 = max(0.0, sum_3 - hit)
                    count_2 = max(0.0, sum_5 - sum_3)

                    score_p = hit * 0.60
                    score_1 = min(count_1, 2.0) * 0.15
                    score_2 = min(count_2, 2.0) * 0.05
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
                        is_drizzle = (p > 0.02) and drizzle_mask[t, y, x] if has_drizzle else False
                        hit = 1.0 if (p >= 0.1 or is_drizzle) else 0.0

                        sum_3 = 0.0
                        sum_5 = 0.0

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
                                d_val = (p_val > 0.02) and drizzle_mask[t, yy, xx] if has_drizzle else False
                                v = 1.0 if (p_val >= 0.1 or d_val) else 0.0

                                sum_5 += v
                                if -1 <= dy <= 1 and -1 <= dx <= 1:
                                    sum_3 += v

                        count_1 = max(0.0, sum_3 - hit)
                        count_2 = max(0.0, sum_5 - sum_3)

                        score_p = hit * 0.60
                        score_1 = min(count_1, 2.0) * 0.15
                        score_2 = min(count_2, 2.0) * 0.05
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
    def compute_thunderstorm_prob_numba(
        graupel_3d,
        total_precip_3d,
        wind_speed_3d,
        gust_speed_3d,
        out_storm_prob
    ):
        """
        Calcule la probabilité d'orage spatio-temporelle en un pipeline fusionné 3D :
        Score convectif unitaire -> Convolution 5x5 -> Max 5x5 -> Lissage temporel +/- 1h -> Core boost.
        """
        n_steps, ny, nx = total_precip_3d.shape
        local_score = np.empty((n_steps, ny, nx), dtype=np.float32)
        has_graupel = graupel_3d is not None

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

                    c_graupel = min(g / 0.3, 1.0)
                    c_rain = min(max(0.0, tp - 0.5) / 4.5, 1.0)
                    c_gust = min(max(0.0, (gust - ws) - 5.0) / 8.0, 1.0)
                    c_g_has = 1.0 if c_graupel > 0.0 else 0.0

                    score = 1.0 * c_graupel + 0.6 * (c_rain * c_gust) + 0.3 * c_rain * c_g_has
                    local_score[t, y, x] = min(max(score, 0.0), 1.0)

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

        # 3. Intégration temporelle et core boost
        for t in range(n_steps):
            t_prev = max(0, t - 1)
            t_next = min(n_steps - 1, t + 1)
            for y in nb.prange(ny):
                for x in range(nx):
                    temp_p = 0.20 * spatial_prob[t_prev, y, x] + 0.60 * spatial_prob[t, y, x] + 0.20 * spatial_prob[t_next, y, x]
                    loc = local_score[t, y, x]
                    if loc >= 0.5:
                        final_p = max(temp_p, 0.70)
                    else:
                        final_p = temp_p
                    out_storm_prob[t, y, x] = min(max(final_p * 100.0, 0.0), 100.0)


    @nb.njit(parallel=True, fastmath=True)
    def assemble_arome_step_direct_numba(
        lat, lon, temp, rh, p_msl, ws, wdir, gust,
        low_cloud, medium_cloud, high_cloud, total_cloud,
        det_total_precip, det_snow_precip, det_graupel_precip,
        step_storm_prob, step_pop, step_nominal_precip, step_max_precip,
        out_valid, out_lat, out_lon, out_wmo, out_storm_p, out_pop,
        out_temp, out_apparent_t, out_rh, out_pressure,
        out_ws, out_wdir, out_gust,
        out_total_precip, out_max_precip, out_snow_precip,
        out_low_cloud, out_med_cloud, out_high_cloud, out_tot_cloud
    ):
        """
        Assemble et remplit l'intégralité d'un pas horaire AROME dans les vues mémoires
        du tableau structuré FINAL_WEATHER_POINT_DTYPE en une seule passe multithreadée.
        """
        ny, nx = temp.shape
        has_storm = step_storm_prob is not None
        has_pop = step_pop is not None
        has_nom = step_nominal_precip is not None
        has_max_p = step_max_precip is not None
        has_graup = det_graupel_precip is not None
        has_snow = det_snow_precip is not None
        has_tot_c = total_cloud is not None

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
                    out_max_precip[y, x] = 0.0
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

                scaled_tp = np.round(total_p) if total_p > 2.0 else total_p
                raw_scaled_snow = total_p * (det_sp / max(det_tp, 0.001)) if det_tp >= 0.05 else (total_p if t <= 0.0 else 0.0)
                scaled_snow = np.round(raw_scaled_snow) if raw_scaled_snow > 2.0 else raw_scaled_snow

                raw_max_p = step_max_precip[y, x] if has_max_p else det_tp
                if np.isnan(raw_max_p) or raw_max_p < 0.0:
                    raw_max_p = 0.0
                final_max_p = np.round(raw_max_p) if raw_max_p > 2.0 else raw_max_p

                storm_p = step_storm_prob[y, x] if has_storm else 0.0
                if np.isnan(storm_p):
                    storm_p = 0.0

                pop_val = step_pop[y, x] if has_pop else 0.0
                if np.isnan(pop_val):
                    pop_val = 0.0

                # ------------------------------------------------------------------
                # WMO RÈGLE 1 : ORAGES & FOUDRE
                # ------------------------------------------------------------------
                wmo_code = -1
                if (storm_p >= 50.0) or (graupel_p >= 0.2):
                    if graupel_p >= 0.1:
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
                        rh_safe = min(max(h, 1.0), 100.0)
                        alpha = (17.625 * t) / (243.04 + t) + np.log(rh_safe / 100.0)
                        dew_point = (243.04 * alpha) / (17.625 - alpha)
                        dew_point_spread = max(0.0, t - dew_point)

                        fog_near_sat = (h >= 95.0) and (dew_point_spread <= 0.9)
                        fog_cond = (lc >= 60.0) or ((h >= 95.0) and (lc >= 40.0))
                        fog_rad = fog_near_sat and fog_cond and (w >= 0.8) and (w <= 2.8) and (g <= 6.5)
                        fog_adv = (h >= 97.0) and (dew_point_spread <= 0.5) and (lc >= 85.0) and (w <= 5.0) and (g <= 8.5)

                        if fog_rad or fog_adv:
                            wmo_code = 48 if t <= 0.0 else 45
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
                out_max_precip[y, x] = final_max_p
                out_snow_precip[y, x] = scaled_snow
                out_low_cloud[y, x] = low_cloud[y, x]
                out_med_cloud[y, x] = medium_cloud[y, x]
                out_high_cloud[y, x] = high_cloud[y, x]
                out_tot_cloud[y, x] = total_cloud[y, x] if has_tot_c else max(low_cloud[y, x], max(medium_cloud[y, x], high_cloud[y, x]))
