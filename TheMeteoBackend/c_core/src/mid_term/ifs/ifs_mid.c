#include "ifs_mid_internal.h"
#include "mid_term_common.h"
#include "themeteo_physics.h"

#include <math.h>
#include <omp.h>
#include <stdio.h>
#include <string.h>

static int ensure_mid_lazy_buffers(TmContext* ctx) {
    size_t pts_f32_bytes = (size_t)ctx->max_ens_members * (size_t)ctx->max_points * sizeof(float);
    size_t pts_f16_bytes = (size_t)ctx->max_ens_members * (size_t)ctx->max_points * sizeof(uint16_t);

    if (!ctx->ens_buf_b && ctx->max_ens_members > 0) {
        ctx->ens_buf_b = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_f32_bytes);
        if (!ctx->ens_buf_b) {
            return TM_ERR_ALLOC;
        }
    }
    if (!ctx->prev_sf_ens && ctx->max_ens_members > 0) {
        ctx->prev_sf_ens = (uint16_t*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_f16_bytes);
        if (!ctx->prev_sf_ens) {
            return TM_ERR_ALLOC;
        }
        memset(ctx->prev_sf_ens, 0, pts_f16_bytes);
    }
    return TM_OK;
}

static inline void compute_percentiles_for_grid_point(
    const float* ens_buf,
    int32_t n_mem,
    int32_t n_pts,
    int32_t gidx,
    float scale,
    float offset,
    float clamp_lo,
    float clamp_hi,
    int do_clamp,
    float* out_p10,
    float* out_p50,
    float* out_p90
) {
    float vals[TM_MID_MAX_MEMBERS];
    for (int32_t m = 0; m < n_mem; ++m) {
        float v = ens_buf[(size_t)m * (size_t)n_pts + (size_t)gidx] * scale + offset;
        if (do_clamp) {
            v = tm_mid_clampf(v, clamp_lo, clamp_hi);
        }
        vals[m] = v;
    }
    tm_ens_percentiles_p10_p50_p90(vals, n_mem, out_p10, out_p50, out_p90);
}

int tm_ifs_mid_parse_step(
    TmContext* ctx,
    int32_t step_hours,
    float dt_hours,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmMediumTermPoint* out_points,
    int32_t out_capacity,
    TmStepStats* out_stats
) {
    (void)step_hours;
    if (!ctx || !enfo_buf || enfo_len == 0 || !out_points || out_capacity <= 0) {
        return TM_ERR_INVALID_ARG;
    }
    if (ctx->max_ens_members <= 0 || !ctx->tp_ens) {
        return TM_ERR_INVALID_ARG;
    }

    TmStepStats stats;
    memset(&stats, 0, sizeof(stats));

    double t_start = omp_get_wtime();

    int rc = ensure_mid_lazy_buffers(ctx);
    if (rc != TM_OK) {
        return rc;
    }

    TmIfsMidIndex idx;
    rc = tm_ifs_mid_build_index(ctx, enfo_buf, enfo_len, &idx, &stats);
    if (rc != TM_OK) {
        return rc;
    }

    const int32_t n_pts = ctx->n_points;
    const int32_t n_lon = ctx->n_lon;
    const int32_t out_count = (ctx->active_indices && ctx->n_active > 0) ? ctx->n_active : n_pts;
    if (out_capacity < out_count) {
        tm_ifs_mid_free_index(&idx);
        return TM_ERR_GRID_MISMATCH;
    }

    if (idx.var_count[TM_MID_VAR_2T] == 0) {
        snprintf(stats.missing_param, sizeof(stats.missing_param), "2t");
        if (out_stats) *out_stats = stats;
        tm_ifs_mid_free_index(&idx);
        return TM_ERR_MISSING_PARAM;
    }

    const int32_t* active_idx = ctx->active_indices;
    float* buf_a = ctx->tp_ens;
    float* buf_b = ctx->ens_buf_b;
    double decode_ms = 0.0;
    double compute_ms = 0.0;

    /* ======================================================================
     * PASSE 1 : 2t + 2d -> T2m (P10/P50/P90) & RH (P10/P50/P90)
     * ====================================================================== */
    int32_t n_2t = 0, n_2d = 0;
    rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_2T, buf_a, &n_2t, &decode_ms);
    if (rc == TM_OK && idx.var_count[TM_MID_VAR_2D] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_2D, buf_b, &n_2d, &decode_ms);
    }
    if (rc != TM_OK) {
        tm_ifs_mid_free_index(&idx);
        return rc;
    }

    double tc0 = omp_get_wtime();
    int32_t n_thermo = (n_2d > 0 && n_2d < n_2t) ? n_2d : n_2t;
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        int32_t gidx = active_idx ? active_idx[p] : p;
        int32_t y = gidx / n_lon;
        int32_t x = gidx - y * n_lon;

        out_points[p].latitude = ctx->lat_table[y];
        out_points[p].longitude = ctx->lon_table[x];
        out_points[p].probability_of_instability = tm_mid_f32_to_f16(0.0f);

        float t_vals[TM_MID_MAX_MEMBERS];
        float rh_vals[TM_MID_MAX_MEMBERS];
        for (int32_t m = 0; m < n_thermo; ++m) {
            size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
            float tc = buf_a[off] - 273.15f;
            t_vals[m] = tc;
            if (n_2d > 0) {
                float dc = buf_b[off] - 273.15f;
                rh_vals[m] = tm_calc_rh_magnus(tc, dc);
            } else {
                rh_vals[m] = 70.0f;
            }
        }
        float tp10, tp50, tp90, rhp10, rhp50, rhp90;
        tm_ens_percentiles_p10_p50_p90(t_vals, n_thermo, &tp10, &tp50, &tp90);
        tm_ens_percentiles_p10_p50_p90(rh_vals, n_thermo, &rhp10, &rhp50, &rhp90);

        out_points[p].temperature_p10 = tm_mid_f32_to_f16(tp10);
        out_points[p].temperature = tm_mid_f32_to_f16(tp50);
        out_points[p].temperature_p90 = tm_mid_f32_to_f16(tp90);
        out_points[p].relative_humidity_p10 = tm_mid_f32_to_f16(rhp10);
        out_points[p].relative_humidity = tm_mid_f32_to_f16(rhp50);
        out_points[p].relative_humidity_p90 = tm_mid_f32_to_f16(rhp90);
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    /* ======================================================================
     * PASSE 2 : 10u + 10v -> WindSpeed (P10/P50/P90), WindDir, ApparentTemp
     * ====================================================================== */
    int32_t n_u = 0, n_v = 0;
    if (idx.var_count[TM_MID_VAR_10U] > 0 && idx.var_count[TM_MID_VAR_10V] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_10U, buf_a, &n_u, &decode_ms);
        if (rc == TM_OK) {
            rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_10V, buf_b, &n_v, &decode_ms);
        }
        if (rc != TM_OK) {
            tm_ifs_mid_free_index(&idx);
            return rc;
        }
    }

    tc0 = omp_get_wtime();
    int32_t n_wind = (n_u < n_v) ? n_u : n_v;
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        int32_t gidx = active_idx ? active_idx[p] : p;
        float wsp10 = 0.0f, wsp50 = 0.0f, wsp90 = 0.0f, wdir = 0.0f;
        if (n_wind > 0) {
            float ws_vals[TM_MID_MAX_MEMBERS];
            float u_vals[TM_MID_MAX_MEMBERS];
            float v_vals[TM_MID_MAX_MEMBERS];
            for (int32_t m = 0; m < n_wind; ++m) {
                size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                float u = buf_a[off];
                float v = buf_b[off];
                u_vals[m] = u;
                v_vals[m] = v;
                ws_vals[m] = sqrtf(u * u + v * v);
            }
            tm_ens_percentiles_p10_p50_p90(ws_vals, n_wind, &wsp10, &wsp50, &wsp90);
            float u_med = tm_ens_median(u_vals, n_wind);
            float v_med = tm_ens_median(v_vals, n_wind);
            float unused_ws;
            tm_calc_wind(u_med, v_med, &unused_ws, &wdir);
        }
        out_points[p].wind_speed_p10 = tm_mid_f32_to_f16(wsp10);
        out_points[p].wind_speed = tm_mid_f32_to_f16(wsp50);
        out_points[p].wind_speed_p90 = tm_mid_f32_to_f16(wsp90);
        out_points[p].wind_direction = tm_mid_f32_to_f16(wdir);

        float tp10 = tm_mid_f16_to_f32(out_points[p].temperature_p10);
        float tp50 = tm_mid_f16_to_f32(out_points[p].temperature);
        float tp90 = tm_mid_f16_to_f32(out_points[p].temperature_p90);
        float rhp10 = tm_mid_f16_to_f32(out_points[p].relative_humidity_p10);
        float rhp50 = tm_mid_f16_to_f32(out_points[p].relative_humidity);
        float rhp90 = tm_mid_f16_to_f32(out_points[p].relative_humidity_p90);

        out_points[p].apparent_temperature_p10 = tm_mid_f32_to_f16(tm_calc_apparent_temp(tp10, rhp10, wsp90));
        out_points[p].apparent_temperature = tm_mid_f32_to_f16(tm_calc_apparent_temp(tp50, rhp50, wsp50));
        out_points[p].apparent_temperature_p90 = tm_mid_f32_to_f16(tm_calc_apparent_temp(tp90, rhp90, wsp10));
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    /* ======================================================================
     * PASSE 3 : Scalaires independants (msl, 10fg, tcc) 1 par 1 dans buf_a
     * ====================================================================== */
    /* 3A. MSL (Pa -> hPa) */
    int32_t n_msl = 0;
    if (idx.var_count[TM_MID_VAR_MSL] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_MSL, buf_a, &n_msl, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        float p10 = 1013.25f, p50 = 1013.25f, p90 = 1013.25f;
        if (n_msl > 0) {
            int32_t gidx = active_idx ? active_idx[p] : p;
            compute_percentiles_for_grid_point(buf_a, n_msl, n_pts, gidx, 0.01f, 0.0f, 0.0f, 0.0f, 0, &p10, &p50, &p90);
        }
        out_points[p].pressure_p10 = tm_mid_f32_to_f16(p10);
        out_points[p].pressure = tm_mid_f32_to_f16(p50);
        out_points[p].pressure_p90 = tm_mid_f32_to_f16(p90);
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    /* 3B. Rafales 10fg (m/s) */
    int32_t n_fg = 0;
    if (idx.var_count[TM_MID_VAR_10FG] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_10FG, buf_a, &n_fg, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        float p10 = 0.0f, p50 = 0.0f, p90 = 0.0f;
        if (n_fg > 0) {
            int32_t gidx = active_idx ? active_idx[p] : p;
            compute_percentiles_for_grid_point(buf_a, n_fg, n_pts, gidx, 1.0f, 0.0f, 0.0f, 200.0f, 1, &p10, &p50, &p90);
        } else {
            p10 = tm_mid_f16_to_f32(out_points[p].wind_speed_p10);
            p50 = tm_mid_f16_to_f32(out_points[p].wind_speed);
            p90 = tm_mid_f16_to_f32(out_points[p].wind_speed_p90);
        }
        out_points[p].wind_gust_speed_p10 = tm_mid_f32_to_f16(p10);
        out_points[p].wind_gust_speed = tm_mid_f32_to_f16(p50);
        out_points[p].wind_gust_speed_p90 = tm_mid_f32_to_f16(p90);
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    /* 3C. Nebulosite totale tcc (0..1 ou 0..100 -> 0..100%) */
    int32_t n_tcc = 0;
    if (idx.var_count[TM_MID_VAR_TCC] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_TCC, buf_a, &n_tcc, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    float tcc_scale = 1.0f;
    if (n_tcc > 0) {
        float vmax = 0.0f;
        int32_t step_probe = (n_pts > 4096) ? (n_pts / 2048) : 1;
        for (int32_t i = 0; i < n_pts; i += step_probe) {
            if (buf_a[i] > vmax) vmax = buf_a[i];
        }
        if (vmax <= 1.5f) {
            tcc_scale = 100.0f;
        }
    }
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        float p10 = 0.0f, p50 = 0.0f, p90 = 0.0f;
        if (n_tcc > 0) {
            int32_t gidx = active_idx ? active_idx[p] : p;
            compute_percentiles_for_grid_point(buf_a, n_tcc, n_pts, gidx, tcc_scale, 0.0f, 0.0f, 100.0f, 1, &p10, &p50, &p90);
        }
        out_points[p].total_cloud_cover_p10 = tm_mid_f32_to_f16(p10);
        out_points[p].total_cloud_cover = tm_mid_f32_to_f16(p50);
        out_points[p].total_cloud_cover_p90 = tm_mid_f32_to_f16(p90);
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    /* ======================================================================
     * PASSE 4 : Precipitations (tp, sf) + PoP + WMO + Stats
     * ====================================================================== */
    int32_t n_sf = 0;
    if (idx.var_count[TM_MID_VAR_SF] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_SF, buf_a, &n_sf, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    const int has_prev_sf = ctx->has_prev_sf_ens;
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
        float sf_med = 0.0f;
        if (n_sf > 0) {
            int32_t gidx = active_idx ? active_idx[p] : p;
            float sf_vals[TM_MID_MAX_MEMBERS];
            for (int32_t m = 0; m < n_sf; ++m) {
                size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                float curr_m = buf_a[off];
                float prev_m = has_prev_sf ? tm_mid_f16_to_f32(ctx->prev_sf_ens[off]) : 0.0f;
                ctx->prev_sf_ens[off] = tm_mid_f32_to_f16(curr_m);
                float mm_h = tm_decumulate_mm_per_h(curr_m, prev_m, has_prev_sf, dt_hours);
                sf_vals[m] = mm_h * 3.0f;
            }
            sf_med = tm_mid_round_precip(tm_ens_median(sf_vals, n_sf));
        }
        out_points[p].snow_precipitation = tm_mid_f32_to_f16(sf_med);
    }
    if (n_sf > 0) {
        ctx->has_prev_sf_ens = 1;
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    int32_t n_tp = 0;
    if (idx.var_count[TM_MID_VAR_TP] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_TP, buf_a, &n_tp, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    const int has_prev_tp = ctx->has_prev_ens;
    TmMidStatsAccum g_acc;
    tm_mid_stats_init(&g_acc);

    #pragma omp parallel
    {
        TmMidStatsAccum l_acc;
        tm_mid_stats_init(&l_acc);

        #pragma omp for schedule(static)
        for (int32_t p = 0; p < out_count; ++p) {
            float pop = 0.0f, tp10 = 0.0f, tp50 = 0.0f, tp90 = 0.0f;
            if (n_tp > 0) {
                int32_t gidx = active_idx ? active_idx[p] : p;
                float tp_vals[TM_MID_MAX_MEMBERS];
                int32_t wet_count = 0;
                for (int32_t m = 0; m < n_tp; ++m) {
                    size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                    float curr_m = buf_a[off];
                    float prev_m = has_prev_tp ? tm_mid_f16_to_f32(ctx->prev_tp_ens[off]) : 0.0f;
                    ctx->prev_tp_ens[off] = tm_mid_f32_to_f16(curr_m);
                    float mm_h = tm_decumulate_mm_per_h(curr_m, prev_m, has_prev_tp, dt_hours);
                    float mm_3h = mm_h * 3.0f;
                    if (mm_3h > 0.1f) {
                        wet_count++;
                    }
                    tp_vals[m] = mm_3h;
                }
                pop = ((float)wet_count / (float)n_tp) * 100.0f;
                tm_ens_percentiles_p10_p50_p90(tp_vals, n_tp, &tp10, &tp50, &tp90);
                tp10 = tm_mid_round_precip(tp10);
                tp50 = tm_mid_round_precip(tp50);
                tp90 = tm_mid_round_precip(tp90);
            }
            out_points[p].probability_of_precip = tm_mid_f32_to_f16(pop);
            out_points[p].total_precipitation_p10 = tm_mid_f32_to_f16(tp10);
            out_points[p].total_precipitation = tm_mid_f32_to_f16(tp50);
            out_points[p].total_precipitation_p90 = tm_mid_f32_to_f16(tp90);

            float t_med = tm_mid_f16_to_f32(out_points[p].temperature);
            float tcc_med = tm_mid_f16_to_f32(out_points[p].total_cloud_cover);
            float sf_med = tm_mid_f16_to_f32(out_points[p].snow_precipitation);
            if (sf_med > tp50) {
                sf_med = tp50;
                out_points[p].snow_precipitation = tm_mid_f32_to_f16(sf_med);
            }
            int16_t wmo = tm_wmo_mid_ifs(pop, tp50, sf_med, t_med, tcc_med, 0, 0.0f, 0.0f, 0.0f);
            out_points[p].wmo_int = wmo;

            tm_mid_stats_update(&l_acc, t_med, pop, tp90, wmo);
        }

        #pragma omp critical
        {
            tm_mid_stats_merge(&g_acc, &l_acc);
        }
    }
    if (n_tp > 0) {
        ctx->has_prev_ens = 1;
    }
    compute_ms += (omp_get_wtime() - tc0) * 1000.0;

    double t_end = omp_get_wtime();

    stats.decode_ms = decode_ms;
    stats.compute_ms = compute_ms;
    stats.total_ms = (t_end - t_start) * 1000.0;
    stats.n_lat = ctx->n_lat;
    stats.n_lon = ctx->n_lon;
    stats.n_points = n_pts;
    stats.n_active_points = out_count;
    stats.n_ens_members_found = idx.max_members_seen;
    stats.has_cloud_layers = 0;
    stats.t_min = g_acc.t_min;
    stats.t_max = g_acc.t_max;
    stats.pop_max = g_acc.pop_max;
    stats.q90_max = g_acc.p90_precip_max;
    stats.n_wmo_unique = tm_mid_stats_wmo_count(&g_acc);

    if (out_stats) {
        *out_stats = stats;
    }

    tm_ifs_mid_free_index(&idx);
    return TM_OK;
}

