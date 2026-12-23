#include "ifs_mid_internal.h"
#include "mid_term_common.h"
#include "themeteo_physics.h"
#include "simd_internal.h"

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

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
static inline void mid_percentile_indices(int32_t n, int32_t* i10, int32_t* i50, int32_t* i90) {
    if (n <= 1) {
        *i10 = 0; *i50 = 0; *i90 = 0;
        return;
    }
    int32_t p10 = (int32_t)(0.10f * (float)n);
    int32_t p50 = n / 2;
    int32_t p90 = (int32_t)(0.90f * (float)(n - 1));
    if (p10 < 0) p10 = 0;
    if (p10 >= n) p10 = n - 1;
    if (p90 < p50) p90 = p50;
    if (p90 >= n) p90 = n - 1;
    *i10 = p10;
    *i50 = p50;
    *i90 = p90;
}

static inline __m256 mid_load_8_f32(const float* base, const int32_t* active_idx, int32_t p) {
    if (!active_idx) {
        return _mm256_loadu_ps(base + p);
    }
    int32_t g0 = active_idx[p];
    if (active_idx[p + 7] - g0 == 7) {
        return _mm256_loadu_ps(base + g0);
    }
    __m256i idx = _mm256_loadu_si256((const __m256i*)(active_idx + p));
    return _mm256_i32gather_ps(base, idx, 4);
}

static inline void mid_store_f16_8(TmMediumTermPoint* pts, size_t field_off, __m256 v) {
    __m128i h = _mm256_cvtps_ph(v, 0);
    uint16_t tmp[8];
    _mm_storeu_si128((__m128i*)tmp, h);
    uint8_t* base = (uint8_t*)pts + field_off;
    for (int j = 0; j < 8; ++j) {
        memcpy(base + (size_t)j * sizeof(TmMediumTermPoint), &tmp[j], 2);
    }
}

static inline __m256 mid_load_f16_8(const TmMediumTermPoint* pts, size_t field_off) {
    uint16_t tmp[8];
    const uint8_t* base = (const uint8_t*)pts + field_off;
    for (int j = 0; j < 8; ++j) {
        memcpy(&tmp[j], base + (size_t)j * sizeof(TmMediumTermPoint), 2);
    }
    return _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)tmp));
}

static inline void compute_percentiles_8pts_avx2(
    const float* ens_buf,
    int32_t n_mem,
    int32_t n_pts,
    const int32_t* active_idx,
    int32_t p,
    float scale,
    float offset,
    float clamp_lo,
    float clamp_hi,
    int do_clamp,
    __m256* out_p10,
    __m256* out_p50,
    __m256* out_p90
) {
    __m256 vals[TM_MID_MAX_MEMBERS];
    const __m256 vscale = _mm256_set1_ps(scale);
    const __m256 voff = _mm256_set1_ps(offset);
    const __m256 vlo = _mm256_set1_ps(clamp_lo);
    const __m256 vhi = _mm256_set1_ps(clamp_hi);

    for (int32_t m = 0; m < n_mem; ++m) {
        __m256 v = mid_load_8_f32(ens_buf + (size_t)m * (size_t)n_pts, active_idx, p);
        v = _mm256_fmadd_ps(v, vscale, voff);
        if (do_clamp) {
            v = tm_avx2_clamp_ps(v, vlo, vhi);
        }
        vals[m] = v;
    }
    tm_avx2_sort_8wide(vals, n_mem);
    int32_t i10, i50, i90;
    mid_percentile_indices(n_mem, &i10, &i50, &i90);
    *out_p10 = vals[i10];
    *out_p50 = vals[i50];
    *out_p90 = vals[i90];
}
#endif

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

    const int32_t* active_idx = (ctx->active_indices && ctx->n_active > 0) ? ctx->active_indices : NULL;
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
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const int32_t vec_count = out_count & ~7;
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_count; p += 8) {
        for (int j = 0; j < 8; ++j) {
            int32_t gidx = active_idx ? active_idx[p + j] : (p + j);
            int32_t y = gidx / n_lon;
            int32_t x = gidx - y * n_lon;
            out_points[p + j].latitude = ctx->lat_table[y];
            out_points[p + j].longitude = ctx->lon_table[x];
            out_points[p + j].probability_of_instability = tm_mid_f32_to_f16(0.0f);
        }

        __m256 t_vals[TM_MID_MAX_MEMBERS];
        __m256 rh_vals[TM_MID_MAX_MEMBERS];
        const __m256 v_k2c = _mm256_set1_ps(273.15f);
        const __m256 v_rh70 = _mm256_set1_ps(70.0f);
        for (int32_t m = 0; m < n_thermo; ++m) {
            size_t moff = (size_t)m * (size_t)n_pts;
            __m256 tc = _mm256_sub_ps(mid_load_8_f32(buf_a + moff, active_idx, p), v_k2c);
            t_vals[m] = tc;
            if (n_2d > 0) {
                __m256 dc = _mm256_sub_ps(mid_load_8_f32(buf_b + moff, active_idx, p), v_k2c);
                rh_vals[m] = tm_avx2_calc_rh_magnus(tc, dc);
            } else {
                rh_vals[m] = v_rh70;
            }
        }
        tm_avx2_sort_8wide(t_vals, n_thermo);
        tm_avx2_sort_8wide(rh_vals, n_thermo);
        int32_t i10, i50, i90;
        mid_percentile_indices(n_thermo, &i10, &i50, &i90);

        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature_p10), t_vals[i10]);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature), t_vals[i50]);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature_p90), t_vals[i90]);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity_p10), rh_vals[i10]);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity), rh_vals[i50]);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity_p90), rh_vals[i90]);
    }
    for (int32_t p = vec_count; p < out_count; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
#endif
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
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_count; p += 8) {
        __m256 wsp10 = _mm256_setzero_ps(), wsp50 = _mm256_setzero_ps(), wsp90 = _mm256_setzero_ps(), wdir = _mm256_setzero_ps();
        if (n_wind > 0) {
            __m256 ws_vals[TM_MID_MAX_MEMBERS];
            __m256 u_vals[TM_MID_MAX_MEMBERS];
            __m256 v_vals[TM_MID_MAX_MEMBERS];
            for (int32_t m = 0; m < n_wind; ++m) {
                size_t moff = (size_t)m * (size_t)n_pts;
                __m256 u = mid_load_8_f32(buf_a + moff, active_idx, p);
                __m256 v = mid_load_8_f32(buf_b + moff, active_idx, p);
                u_vals[m] = u;
                v_vals[m] = v;
                ws_vals[m] = _mm256_sqrt_ps(_mm256_fmadd_ps(u, u, _mm256_mul_ps(v, v)));
            }
            tm_avx2_sort_8wide(ws_vals, n_wind);
            tm_avx2_sort_8wide(u_vals, n_wind);
            tm_avx2_sort_8wide(v_vals, n_wind);
            int32_t i10, i50, i90;
            mid_percentile_indices(n_wind, &i10, &i50, &i90);
            wsp10 = ws_vals[i10];
            wsp50 = ws_vals[i50];
            wsp90 = ws_vals[i90];
            __m256 unused_ws;
            tm_avx2_calc_wind(u_vals[i50], v_vals[i50], &unused_ws, &wdir);
        }
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed_p10), wsp10);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed), wsp50);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed_p90), wsp90);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_direction), wdir);

        __m256 tp10 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature_p10));
        __m256 tp50 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature));
        __m256 tp90 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature_p90));
        __m256 rhp10 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity_p10));
        __m256 rhp50 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity));
        __m256 rhp90 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, relative_humidity_p90));

        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, apparent_temperature_p10),
                        tm_avx2_calc_apparent_temp(tp10, rhp10, wsp90));
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, apparent_temperature),
                        tm_avx2_calc_apparent_temp(tp50, rhp50, wsp50));
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, apparent_temperature_p90),
                        tm_avx2_calc_apparent_temp(tp90, rhp90, wsp10));
    }
    for (int32_t p = vec_count; p < out_count; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
#endif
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
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_count; p += 8) {
        __m256 p10 = _mm256_set1_ps(1013.25f), p50 = _mm256_set1_ps(1013.25f), p90 = _mm256_set1_ps(1013.25f);
        if (n_msl > 0) {
            compute_percentiles_8pts_avx2(buf_a, n_msl, n_pts, active_idx, p, 0.01f, 0.0f, 0.0f, 0.0f, 0, &p10, &p50, &p90);
        }
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, pressure_p10), p10);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, pressure), p50);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, pressure_p90), p90);
    }
    for (int32_t p = vec_count; p < out_count; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
#endif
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
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_count; p += 8) {
        __m256 p10, p50, p90;
        if (n_fg > 0) {
            compute_percentiles_8pts_avx2(buf_a, n_fg, n_pts, active_idx, p, 1.0f, 0.0f, 0.0f, 200.0f, 1, &p10, &p50, &p90);
        } else {
            p10 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed_p10));
            p50 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed));
            p90 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_speed_p90));
        }
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_gust_speed_p10), p10);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_gust_speed), p50);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, wind_gust_speed_p90), p90);
    }
    for (int32_t p = vec_count; p < out_count; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
#endif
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
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_count; p += 8) {
        __m256 p10 = _mm256_setzero_ps(), p50 = _mm256_setzero_ps(), p90 = _mm256_setzero_ps();
        if (n_tcc > 0) {
            compute_percentiles_8pts_avx2(buf_a, n_tcc, n_pts, active_idx, p, tcc_scale, 0.0f, 0.0f, 100.0f, 1, &p10, &p50, &p90);
        }
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_cloud_cover_p10), p10);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_cloud_cover), p50);
        mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_cloud_cover_p90), p90);
    }
    for (int32_t p = vec_count; p < out_count; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < out_count; ++p) {
#endif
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
     * PASSE 4 : Precipitations (tp dans buf_a, sf dans buf_b) + PoP + WMO + Stats
     * ====================================================================== */
    int32_t n_tp = 0, n_sf = 0;
    if (idx.var_count[TM_MID_VAR_TP] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_TP, buf_a, &n_tp, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    if (idx.var_count[TM_MID_VAR_SF] > 0) {
        rc = tm_ifs_mid_decode_var(ctx, &idx, TM_MID_VAR_SF, buf_b, &n_sf, &decode_ms);
        if (rc != TM_OK) { tm_ifs_mid_free_index(&idx); return rc; }
    }
    tc0 = omp_get_wtime();
    const int has_prev_tp = ctx->has_prev_ens;
    const int has_prev_sf = ctx->has_prev_sf_ens;
    const float decum_scale = (dt_hours > 0.0f) ? (3000.0f / dt_hours) : 0.0f;
    TmMidStatsAccum g_acc;
    tm_mid_stats_init(&g_acc);

    #pragma omp parallel
    {
        TmMidStatsAccum l_acc;
        tm_mid_stats_init(&l_acc);

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
        const __m256 v_decum_scale = _mm256_set1_ps(decum_scale);
        const __m256 v_zero = _mm256_setzero_ps();
        const __m256 v_one = _mm256_set1_ps(1.0f);
        const __m256 v_eps_tp = _mm256_set1_ps(1e-4f);
        __m256 v_t_min = _mm256_set1_ps(1e9f);
        __m256 v_t_max = _mm256_set1_ps(-1e9f);
        __m256 v_pop_max = _mm256_setzero_ps();
        __m256 v_p90_max = _mm256_setzero_ps();
        const __m256 v_wet_thr = _mm256_set1_ps(0.1f);
        const __m256 v_pop_scale = _mm256_set1_ps((n_tp > 0) ? (100.0f / (float)n_tp) : 0.0f);

        #pragma omp for schedule(static)
        for (int32_t p = 0; p < vec_count; p += 8) {
            __m256 pop = v_zero, tp10 = v_zero, tp50 = v_zero, tp90 = v_zero, sf_med = v_zero;
            int is_contig = (!active_idx) || (active_idx[p + 7] - active_idx[p] == 7);
            int32_t base_g = active_idx ? active_idx[p] : p;

            if (n_tp > 0) {
                __m256 tp_vals[TM_MID_MAX_MEMBERS];
                __m256i wet_cnt = _mm256_setzero_si256();
                __m256 sum_tp = v_zero;
                __m256 sum_sf = v_zero;

                for (int32_t m = 0; m < n_tp; ++m) {
                    size_t moff = (size_t)m * (size_t)n_pts;
                    __m256 curr_tp = mid_load_8_f32(buf_a + moff, active_idx, p);
                    __m256 prev_tp = v_zero;
                    uint16_t* prev_tp_ptr = ctx->prev_tp_ens + moff;
                    if (has_prev_tp) {
                        __m128i hp;
                        if (is_contig) {
                            hp = _mm_loadu_si128((const __m128i*)(prev_tp_ptr + base_g));
                        } else {
                            uint16_t tmp_h[8];
                            for (int j = 0; j < 8; ++j) tmp_h[j] = prev_tp_ptr[active_idx[p + j]];
                            hp = _mm_loadu_si128((const __m128i*)tmp_h);
                        }
                        prev_tp = _mm256_cvtph_ps(hp);
                    }
                    __m128i hc_tp = _mm256_cvtps_ph(curr_tp, 0);
                    if (is_contig) {
                        _mm_storeu_si128((__m128i*)(prev_tp_ptr + base_g), hc_tp);
                    } else {
                        uint16_t tmp_h[8];
                        _mm_storeu_si128((__m128i*)tmp_h, hc_tp);
                        for (int j = 0; j < 8; ++j) prev_tp_ptr[active_idx[p + j]] = tmp_h[j];
                    }
                    __m256 curr_tp_q = _mm256_cvtph_ps(hc_tp);
                    __m256 tp_3h = _mm256_max_ps(v_zero, _mm256_mul_ps(_mm256_sub_ps(curr_tp_q, prev_tp), v_decum_scale));
                    wet_cnt = _mm256_sub_epi32(wet_cnt, _mm256_castps_si256(_mm256_cmp_ps(tp_3h, v_wet_thr, _CMP_GT_OQ)));
                    tp_vals[m] = tp_3h;
                    sum_tp = _mm256_add_ps(sum_tp, tp_3h);

                    if (m < n_sf) {
                        __m256 curr_sf = mid_load_8_f32(buf_b + moff, active_idx, p);
                        __m256 prev_sf = v_zero;
                        uint16_t* prev_sf_ptr = ctx->prev_sf_ens + moff;
                        if (has_prev_sf) {
                            __m128i hp;
                            if (is_contig) {
                                hp = _mm_loadu_si128((const __m128i*)(prev_sf_ptr + base_g));
                            } else {
                                uint16_t tmp_h[8];
                                for (int j = 0; j < 8; ++j) tmp_h[j] = prev_sf_ptr[active_idx[p + j]];
                                hp = _mm_loadu_si128((const __m128i*)tmp_h);
                            }
                            prev_sf = _mm256_cvtph_ps(hp);
                        }
                        __m128i hc_sf = _mm256_cvtps_ph(curr_sf, 0);
                        if (is_contig) {
                            _mm_storeu_si128((__m128i*)(prev_sf_ptr + base_g), hc_sf);
                        } else {
                            uint16_t tmp_h[8];
                            _mm_storeu_si128((__m128i*)tmp_h, hc_sf);
                            for (int j = 0; j < 8; ++j) prev_sf_ptr[active_idx[p + j]] = tmp_h[j];
                        }
                        __m256 curr_sf_q = _mm256_cvtph_ps(hc_sf);
                        __m256 sf_3h = _mm256_max_ps(v_zero, _mm256_mul_ps(_mm256_sub_ps(curr_sf_q, prev_sf), v_decum_scale));
                        sf_3h = _mm256_min_ps(sf_3h, tp_3h);
                        sum_sf = _mm256_add_ps(sum_sf, sf_3h);
                    }
                }
                /* Si n_sf > n_tp, maintenir prev_sf_ens a jour sur les membres supplementaires */
                for (int32_t m = n_tp; m < n_sf; ++m) {
                    size_t moff = (size_t)m * (size_t)n_pts;
                    __m256 curr_sf = mid_load_8_f32(buf_b + moff, active_idx, p);
                    uint16_t* prev_sf_ptr = ctx->prev_sf_ens + moff;
                    __m128i hc_sf = _mm256_cvtps_ph(curr_sf, 0);
                    if (is_contig) {
                        _mm_storeu_si128((__m128i*)(prev_sf_ptr + base_g), hc_sf);
                    } else {
                        uint16_t tmp_h[8];
                        _mm_storeu_si128((__m128i*)tmp_h, hc_sf);
                        for (int j = 0; j < 8; ++j) prev_sf_ptr[active_idx[p + j]] = tmp_h[j];
                    }
                }

                pop = _mm256_mul_ps(_mm256_cvtepi32_ps(wet_cnt), v_pop_scale);
                tm_avx2_sort_8wide(tp_vals, n_tp);
                int32_t i10, i50, i90;
                mid_percentile_indices(n_tp, &i10, &i50, &i90);
                tp10 = tm_avx2_round_precip_ps(tp_vals[i10]);
                tp50 = tm_avx2_round_precip_ps(tp_vals[i50]);
                tp90 = tm_avx2_round_precip_ps(tp_vals[i90]);

                if (n_sf > 0) {
                    __m256 has_sum_tp = _mm256_cmp_ps(sum_tp, v_eps_tp, _CMP_GT_OQ);
                    __m256 safe_sum_tp = _mm256_blendv_ps(v_one, sum_tp, has_sum_tp);
                    __m256 ratio_sf = tm_avx2_clamp_ps(_mm256_div_ps(sum_sf, safe_sum_tp), v_zero, v_one);
                    ratio_sf = _mm256_blendv_ps(v_zero, ratio_sf, has_sum_tp);
                    sf_med = tm_avx2_round_precip_ps(_mm256_mul_ps(tp50, ratio_sf));
                }
            } else if (n_sf > 0) {
                __m256 sf_vals[TM_MID_MAX_MEMBERS];
                for (int32_t m = 0; m < n_sf; ++m) {
                    size_t moff = (size_t)m * (size_t)n_pts;
                    __m256 curr_sf = mid_load_8_f32(buf_b + moff, active_idx, p);
                    __m256 prev_sf = v_zero;
                    uint16_t* prev_sf_ptr = ctx->prev_sf_ens + moff;
                    if (has_prev_sf) {
                        __m128i hp;
                        if (is_contig) {
                            hp = _mm_loadu_si128((const __m128i*)(prev_sf_ptr + base_g));
                        } else {
                            uint16_t tmp_h[8];
                            for (int j = 0; j < 8; ++j) tmp_h[j] = prev_sf_ptr[active_idx[p + j]];
                            hp = _mm_loadu_si128((const __m128i*)tmp_h);
                        }
                        prev_sf = _mm256_cvtph_ps(hp);
                    }
                    __m128i hc_sf = _mm256_cvtps_ph(curr_sf, 0);
                    if (is_contig) {
                        _mm_storeu_si128((__m128i*)(prev_sf_ptr + base_g), hc_sf);
                    } else {
                        uint16_t tmp_h[8];
                        _mm_storeu_si128((__m128i*)tmp_h, hc_sf);
                        for (int j = 0; j < 8; ++j) prev_sf_ptr[active_idx[p + j]] = tmp_h[j];
                    }
                    __m256 curr_sf_q = _mm256_cvtph_ps(hc_sf);
                    sf_vals[m] = _mm256_max_ps(v_zero, _mm256_mul_ps(_mm256_sub_ps(curr_sf_q, prev_sf), v_decum_scale));
                }
                tm_avx2_sort_8wide(sf_vals, n_sf);
                sf_med = tm_avx2_round_precip_ps(sf_vals[n_sf / 2]);
            }

            mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, probability_of_precip), pop);
            mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_precipitation_p10), tp10);
            mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_precipitation), tp50);
            mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_precipitation_p90), tp90);

            __m256 t_med = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature));
            __m256 t_p90 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, temperature_p90));
            __m256 tcc_med = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_cloud_cover));

            __m256 tp50_f16 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_precipitation));
            __m256 sf_snapped = tm_avx2_mid_snap_snow(tp50_f16, sf_med, t_med, t_p90);
            mid_store_f16_8(&out_points[p], offsetof(TmMediumTermPoint, snow_precipitation), sf_snapped);

            __m256 pop_f16 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, probability_of_precip));
            __m256 tp90_f16 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, total_precipitation_p90));
            __m256 sf_f16 = mid_load_f16_8(&out_points[p], offsetof(TmMediumTermPoint, snow_precipitation));

            __m256i wmo_v = tm_avx2_wmo_mid_ifs(pop_f16, tp50_f16, sf_f16, t_med, tcc_med);
            __attribute__((aligned(32))) int32_t a_wmo[8];
            _mm256_store_si256((__m256i*)a_wmo, wmo_v);
            for (int j = 0; j < 8; ++j) {
                int32_t wc = a_wmo[j];
                out_points[p + j].wmo_int = (int16_t)wc;
                if (wc >= 0 && wc < 64) {
                    l_acc.wmo_lo |= (1ULL << wc);
                } else if (wc >= 64 && wc < 128) {
                    l_acc.wmo_hi |= (1ULL << (wc - 64));
                }
            }

            v_t_min = _mm256_min_ps(t_med, v_t_min);
            v_t_max = _mm256_max_ps(t_med, v_t_max);
            v_pop_max = _mm256_max_ps(pop, v_pop_max);
            v_p90_max = _mm256_max_ps(tp90_f16, v_p90_max);
        }

        float h_tmin = tm_avx2_hmin_ps(v_t_min);
        float h_tmax = tm_avx2_hmax_ps(v_t_max);
        float h_popm = tm_avx2_hmax_ps(v_pop_max);
        float h_p90m = tm_avx2_hmax_ps(v_p90_max);
        if (h_tmin < l_acc.t_min) l_acc.t_min = h_tmin;
        if (h_tmax > l_acc.t_max) l_acc.t_max = h_tmax;
        if (h_popm > l_acc.pop_max) l_acc.pop_max = h_popm;
        if (h_p90m > l_acc.p90_precip_max) l_acc.p90_precip_max = h_p90m;

        #pragma omp single
        {
            for (int32_t p = vec_count; p < out_count; ++p) {
                float pop = 0.0f, tp10 = 0.0f, tp50 = 0.0f, tp90 = 0.0f, sf_med = 0.0f;
                int32_t gidx = active_idx ? active_idx[p] : p;
                if (n_tp > 0) {
                    float tp_vals[TM_MID_MAX_MEMBERS];
                    int32_t wet_count = 0;
                    float sum_tp = 0.0f;
                    float sum_sf = 0.0f;
                    for (int32_t m = 0; m < n_tp; ++m) {
                        size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                        float curr_tp = buf_a[off];
                        float prev_tp = has_prev_tp ? tm_mid_f16_to_f32(ctx->prev_tp_ens[off]) : 0.0f;
                        uint16_t hc_tp = tm_mid_f32_to_f16(curr_tp);
                        ctx->prev_tp_ens[off] = hc_tp;
                        float curr_tp_q = tm_mid_f16_to_f32(hc_tp);
                        float tp_3h = (has_prev_tp && curr_tp_q > prev_tp) ? ((curr_tp_q - prev_tp) * decum_scale)
                                    : ((!has_prev_tp && curr_tp_q > 0.0f) ? (curr_tp_q * decum_scale) : 0.0f);
                        if (tp_3h > 0.1f) {
                            wet_count++;
                        }
                        tp_vals[m] = tp_3h;
                        sum_tp += tp_3h;

                        if (m < n_sf) {
                            float curr_sf = buf_b[off];
                            float prev_sf = has_prev_sf ? tm_mid_f16_to_f32(ctx->prev_sf_ens[off]) : 0.0f;
                            uint16_t hc_sf = tm_mid_f32_to_f16(curr_sf);
                            ctx->prev_sf_ens[off] = hc_sf;
                            float curr_sf_q = tm_mid_f16_to_f32(hc_sf);
                            float sf_3h = (has_prev_sf && curr_sf_q > prev_sf) ? ((curr_sf_q - prev_sf) * decum_scale)
                                        : ((!has_prev_sf && curr_sf_q > 0.0f) ? (curr_sf_q * decum_scale) : 0.0f);
                            if (sf_3h > tp_3h) sf_3h = tp_3h;
                            sum_sf += sf_3h;
                        }
                    }
                    for (int32_t m = n_tp; m < n_sf; ++m) {
                        size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                        ctx->prev_sf_ens[off] = tm_mid_f32_to_f16(buf_b[off]);
                    }
                    pop = ((float)wet_count / (float)n_tp) * 100.0f;
                    tm_ens_percentiles_p10_p50_p90(tp_vals, n_tp, &tp10, &tp50, &tp90);
                    tp10 = tm_mid_round_precip(tp10);
                    tp50 = tm_mid_round_precip(tp50);
                    tp90 = tm_mid_round_precip(tp90);
                    if (n_sf > 0 && sum_tp > 1e-4f) {
                        float ratio_sf = tm_mid_clampf(sum_sf / sum_tp, 0.0f, 1.0f);
                        sf_med = tm_mid_round_precip(tp50 * ratio_sf);
                    }
                } else if (n_sf > 0) {
                    float sf_vals[TM_MID_MAX_MEMBERS];
                    for (int32_t m = 0; m < n_sf; ++m) {
                        size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                        float curr_sf = buf_b[off];
                        float prev_sf = has_prev_sf ? tm_mid_f16_to_f32(ctx->prev_sf_ens[off]) : 0.0f;
                        uint16_t hc_sf = tm_mid_f32_to_f16(curr_sf);
                        ctx->prev_sf_ens[off] = hc_sf;
                        float curr_sf_q = tm_mid_f16_to_f32(hc_sf);
                        sf_vals[m] = (has_prev_sf && curr_sf_q > prev_sf) ? ((curr_sf_q - prev_sf) * decum_scale)
                                   : ((!has_prev_sf && curr_sf_q > 0.0f) ? (curr_sf_q * decum_scale) : 0.0f);
                    }
                    sf_med = tm_mid_round_precip(tm_ens_median(sf_vals, n_sf));
                }
                out_points[p].probability_of_precip = tm_mid_f32_to_f16(pop);
                out_points[p].total_precipitation_p10 = tm_mid_f32_to_f16(tp10);
                out_points[p].total_precipitation = tm_mid_f32_to_f16(tp50);
                out_points[p].total_precipitation_p90 = tm_mid_f32_to_f16(tp90);

                float t_med = tm_mid_f16_to_f32(out_points[p].temperature);
                float t_p90 = tm_mid_f16_to_f32(out_points[p].temperature_p90);
                float tcc_med = tm_mid_f16_to_f32(out_points[p].total_cloud_cover);
                float tp50_f = tm_mid_f16_to_f32(out_points[p].total_precipitation);
                float sf_snapped = tm_mid_snap_snow(tp50_f, sf_med, t_med, t_p90);
                out_points[p].snow_precipitation = tm_mid_f32_to_f16(sf_snapped);

                float pop_f = tm_mid_f16_to_f32(out_points[p].probability_of_precip);
                float tp90_f = tm_mid_f16_to_f32(out_points[p].total_precipitation_p90);
                float sf_f = tm_mid_f16_to_f32(out_points[p].snow_precipitation);
                int16_t wmo = tm_wmo_mid_ifs(pop_f, tp50_f, sf_f, t_med, tcc_med, 0, 0.0f, 0.0f, 0.0f);
                out_points[p].wmo_int = wmo;

                tm_mid_stats_update(&l_acc, t_med, pop, tp90_f, wmo);
            }
        }
#else
        #pragma omp for schedule(static)
        for (int32_t p = 0; p < out_count; ++p) {
            float pop = 0.0f, tp10 = 0.0f, tp50 = 0.0f, tp90 = 0.0f, sf_med = 0.0f;
            int32_t gidx = active_idx ? active_idx[p] : p;
            if (n_tp > 0) {
                float tp_vals[TM_MID_MAX_MEMBERS];
                int32_t wet_count = 0;
                float sum_tp = 0.0f;
                float sum_sf = 0.0f;
                for (int32_t m = 0; m < n_tp; ++m) {
                    size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                    float curr_tp = buf_a[off];
                    float prev_tp = has_prev_tp ? tm_mid_f16_to_f32(ctx->prev_tp_ens[off]) : 0.0f;
                    uint16_t hc_tp = tm_mid_f32_to_f16(curr_tp);
                    ctx->prev_tp_ens[off] = hc_tp;
                    float curr_tp_q = tm_mid_f16_to_f32(hc_tp);
                    float tp_3h = (has_prev_tp && curr_tp_q > prev_tp) ? ((curr_tp_q - prev_tp) * decum_scale)
                                : ((!has_prev_tp && curr_tp_q > 0.0f) ? (curr_tp_q * decum_scale) : 0.0f);
                    if (tp_3h > 0.1f) {
                        wet_count++;
                    }
                    tp_vals[m] = tp_3h;
                    sum_tp += tp_3h;

                    if (m < n_sf) {
                        float curr_sf = buf_b[off];
                        float prev_sf = has_prev_sf ? tm_mid_f16_to_f32(ctx->prev_sf_ens[off]) : 0.0f;
                        uint16_t hc_sf = tm_mid_f32_to_f16(curr_sf);
                        ctx->prev_sf_ens[off] = hc_sf;
                        float curr_sf_q = tm_mid_f16_to_f32(hc_sf);
                        float sf_3h = (has_prev_sf && curr_sf_q > prev_sf) ? ((curr_sf_q - prev_sf) * decum_scale)
                                    : ((!has_prev_sf && curr_sf_q > 0.0f) ? (curr_sf_q * decum_scale) : 0.0f);
                        if (sf_3h > tp_3h) sf_3h = tp_3h;
                        sum_sf += sf_3h;
                    }
                }
                for (int32_t m = n_tp; m < n_sf; ++m) {
                    size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                    ctx->prev_sf_ens[off] = tm_mid_f32_to_f16(buf_b[off]);
                }
                pop = ((float)wet_count / (float)n_tp) * 100.0f;
                tm_ens_percentiles_p10_p50_p90(tp_vals, n_tp, &tp10, &tp50, &tp90);
                tp10 = tm_mid_round_precip(tp10);
                tp50 = tm_mid_round_precip(tp50);
                tp90 = tm_mid_round_precip(tp90);
                if (n_sf > 0 && sum_tp > 1e-4f) {
                    float ratio_sf = tm_mid_clampf(sum_sf / sum_tp, 0.0f, 1.0f);
                    sf_med = tm_mid_round_precip(tp50 * ratio_sf);
                }
            } else if (n_sf > 0) {
                float sf_vals[TM_MID_MAX_MEMBERS];
                for (int32_t m = 0; m < n_sf; ++m) {
                    size_t off = (size_t)m * (size_t)n_pts + (size_t)gidx;
                    float curr_sf = buf_b[off];
                    float prev_sf = has_prev_sf ? tm_mid_f16_to_f32(ctx->prev_sf_ens[off]) : 0.0f;
                    uint16_t hc_sf = tm_mid_f32_to_f16(curr_sf);
                    ctx->prev_sf_ens[off] = hc_sf;
                    float curr_sf_q = tm_mid_f16_to_f32(hc_sf);
                    sf_vals[m] = (has_prev_sf && curr_sf_q > prev_sf) ? ((curr_sf_q - prev_sf) * decum_scale)
                               : ((!has_prev_sf && curr_sf_q > 0.0f) ? (curr_sf_q * decum_scale) : 0.0f);
                }
                sf_med = tm_mid_round_precip(tm_ens_median(sf_vals, n_sf));
            }
            out_points[p].probability_of_precip = tm_mid_f32_to_f16(pop);
            out_points[p].total_precipitation_p10 = tm_mid_f32_to_f16(tp10);
            out_points[p].total_precipitation = tm_mid_f32_to_f16(tp50);
            out_points[p].total_precipitation_p90 = tm_mid_f32_to_f16(tp90);

            float t_med = tm_mid_f16_to_f32(out_points[p].temperature);
            float t_p90 = tm_mid_f16_to_f32(out_points[p].temperature_p90);
            float tcc_med = tm_mid_f16_to_f32(out_points[p].total_cloud_cover);
            float tp50_f = tm_mid_f16_to_f32(out_points[p].total_precipitation);
            float sf_snapped = tm_mid_snap_snow(tp50_f, sf_med, t_med, t_p90);
            out_points[p].snow_precipitation = tm_mid_f32_to_f16(sf_snapped);

            float pop_f = tm_mid_f16_to_f32(out_points[p].probability_of_precip);
            float tp90_f = tm_mid_f16_to_f32(out_points[p].total_precipitation_p90);
            float sf_f = tm_mid_f16_to_f32(out_points[p].snow_precipitation);
            int16_t wmo = tm_wmo_mid_ifs(pop_f, tp50_f, sf_f, t_med, tcc_med, 0, 0.0f, 0.0f, 0.0f);
            out_points[p].wmo_int = wmo;

            tm_mid_stats_update(&l_acc, t_med, pop, tp90_f, wmo);
        }
#endif

        #pragma omp critical
        {
            tm_mid_stats_merge(&g_acc, &l_acc);
        }
    }
    if (n_sf > 0) {
        ctx->has_prev_sf_ens = 1;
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
