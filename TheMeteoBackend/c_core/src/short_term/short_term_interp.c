#include "themeteo_api.h"
#include "themeteo_physics.h"
#include "short_term_common.h"
#include "simd_internal.h"

#include <math.h>
#include <omp.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static inline float interp_pct_preserve_nan(float a, float b, float w0, float w1) {
    if (isnan(a) || isnan(b)) {
        return NAN;
    }
    return tm_short_clampf(w0 * a + w1 * b, 0.0f, 100.0f);
}

int tm_short_interpolate_3h_to_1h(
    const TmShortTermPoint* src_3h,
    int32_t n_steps_3h,
    int32_t n_points,
    int32_t max_step_hours,
    int32_t start_hour_idx,
    int32_t run_hour,
    int32_t target_window_hours,
    TmShortTermPoint* dst_72,
    int32_t n_threads
) {
    if (!src_3h || !dst_72 || n_steps_3h <= 0 || n_points <= 0 ||
        start_hour_idx < 0 || start_hour_idx >= target_window_hours) {
        return TM_ERR_INVALID_ARG;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    const float deg_to_rad = (float)M_PI / 180.0f;

    for (int32_t h_win = start_hour_idx; h_win < target_window_hours; ++h_win) {
        int32_t hour_rel_00z = h_win - 12;
        int32_t forecast_h = hour_rel_00z - run_hour;

        int32_t s0 = 0;
        int32_t s1 = 0;
        float alpha = 0.0f;

        if (forecast_h <= 0) {
            s0 = 0;
            s1 = 0;
            alpha = 0.0f;
        } else if (forecast_h >= max_step_hours) {
            s0 = n_steps_3h - 1;
            s1 = n_steps_3h - 1;
            alpha = 0.0f;
        } else {
            s0 = forecast_h / 3;
            s1 = (s0 + 1 < n_steps_3h) ? (s0 + 1) : s0;
            alpha = (float)(forecast_h - s0 * 3) / 3.0f;
        }

        const TmShortTermPoint* p0_arr = src_3h + (size_t)s0 * (size_t)n_points;
        const TmShortTermPoint* p1_arr = src_3h + (size_t)s1 * (size_t)n_points;
        TmShortTermPoint* out_arr = dst_72 + (size_t)h_win * (size_t)n_points;

        if (alpha == 0.0f || s0 == s1) {
            memcpy(out_arr, p0_arr, (size_t)n_points * sizeof(TmShortTermPoint));
            continue;
        }

        const float w0 = 1.0f - alpha;
        const float w1 = alpha;
        const int use_p0_wmo = (alpha < 0.5f);

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
        enum { INTERP_TILE = 256 };
        const __m256 vw0 = _mm256_set1_ps(w0);
        const __m256 vw1 = _mm256_set1_ps(w1);
        const __m256 vd2r = _mm256_set1_ps(deg_to_rad);
        const __m256 v0 = _mm256_setzero_ps();
        const __m256 v100 = _mm256_set1_ps(100.0f);
        const __m256i v45 = _mm256_set1_epi32(45);
        const __m256i v48 = _mm256_set1_epi32(48);

        #pragma omp parallel
        {
            __attribute__((aligned(32))) float a_pop[INTERP_TILE], b_pop[INTERP_TILE], o_pop[INTERP_TILE];
            __attribute__((aligned(32))) float a_pth[INTERP_TILE], b_pth[INTERP_TILE], o_pth[INTERP_TILE];
            __attribute__((aligned(32))) float a_t[INTERP_TILE],   b_t[INTERP_TILE],   o_t[INTERP_TILE];
            __attribute__((aligned(32))) float a_at[INTERP_TILE],  b_at[INTERP_TILE],  o_at[INTERP_TILE];
            __attribute__((aligned(32))) float a_rh[INTERP_TILE],  b_rh[INTERP_TILE],  o_rh[INTERP_TILE];
            __attribute__((aligned(32))) float a_p[INTERP_TILE],   b_p[INTERP_TILE],   o_p[INTERP_TILE];
            __attribute__((aligned(32))) float a_ws[INTERP_TILE],  b_ws[INTERP_TILE],  o_ws[INTERP_TILE];
            __attribute__((aligned(32))) float a_wd[INTERP_TILE],  b_wd[INTERP_TILE],  o_wd[INTERP_TILE];
            __attribute__((aligned(32))) float a_wg[INTERP_TILE],  b_wg[INTERP_TILE],  o_wg[INTERP_TILE];
            __attribute__((aligned(32))) float a_tp[INTERP_TILE],  b_tp[INTERP_TILE],  o_tp[INTERP_TILE];
            __attribute__((aligned(32))) float a_q90[INTERP_TILE], b_q90[INTERP_TILE], o_q90[INTERP_TILE];
            __attribute__((aligned(32))) float a_cnd[INTERP_TILE], b_cnd[INTERP_TILE], o_cnd[INTERP_TILE];
            __attribute__((aligned(32))) float a_sf[INTERP_TILE],  b_sf[INTERP_TILE],  o_sf[INTERP_TILE];
            __attribute__((aligned(32))) float a_lcc[INTERP_TILE], b_lcc[INTERP_TILE], o_lcc[INTERP_TILE];
            __attribute__((aligned(32))) float a_mcc[INTERP_TILE], b_mcc[INTERP_TILE], o_mcc[INTERP_TILE];
            __attribute__((aligned(32))) float a_hcc[INTERP_TILE], b_hcc[INTERP_TILE], o_hcc[INTERP_TILE];
            __attribute__((aligned(32))) float a_tcc[INTERP_TILE], b_tcc[INTERP_TILE], o_tcc[INTERP_TILE];
            __attribute__((aligned(32))) int32_t wmo_buf[INTERP_TILE];

            #pragma omp for schedule(static)
            for (int32_t t0 = 0; t0 < n_points; t0 += INTERP_TILE) {
                int32_t tlen = n_points - t0;
                if (tlen > INTERP_TILE) tlen = INTERP_TILE;

                for (int32_t k = 0; k < tlen; ++k) {
                    const TmShortTermPoint* a = &p0_arr[t0 + k];
                    const TmShortTermPoint* b = &p1_arr[t0 + k];
                    a_pop[k] = a->probability_of_precip;       b_pop[k] = b->probability_of_precip;
                    a_pth[k] = a->probability_of_thunderstorm; b_pth[k] = b->probability_of_thunderstorm;
                    a_t[k]   = a->temperature;                 b_t[k]   = b->temperature;
                    a_at[k]  = a->apparent_temperature;        b_at[k]  = b->apparent_temperature;
                    a_rh[k]  = a->relative_humidity;           b_rh[k]  = b->relative_humidity;
                    a_p[k]   = a->pressure;                    b_p[k]   = b->pressure;
                    a_ws[k]  = a->wind_speed;                  b_ws[k]  = b->wind_speed;
                    a_wd[k]  = a->wind_direction;              b_wd[k]  = b->wind_direction;
                    a_wg[k]  = a->wind_gust_speed;             b_wg[k]  = b->wind_gust_speed;
                    a_tp[k]  = a->total_precipitation;         b_tp[k]  = b->total_precipitation;
                    a_q90[k] = a->precipitation_q90;           b_q90[k] = b->precipitation_q90;
                    a_cnd[k] = a->precipitation_cond;          b_cnd[k] = b->precipitation_cond;
                    a_sf[k]  = a->snow_precipitation;          b_sf[k]  = b->snow_precipitation;
                    a_lcc[k] = a->low_cloud_cover;             b_lcc[k] = b->low_cloud_cover;
                    a_mcc[k] = a->medium_cloud_cover;          b_mcc[k] = b->medium_cloud_cover;
                    a_hcc[k] = a->high_cloud_cover;            b_hcc[k] = b->high_cloud_cover;
                    a_tcc[k] = a->total_cloud_cover;           b_tcc[k] = b->total_cloud_cover;
                    wmo_buf[k] = use_p0_wmo ? a->wmo_int : b->wmo_int;
                }

                int32_t k = 0;
                for (; k + 8 <= tlen; k += 8) {
                    #define LERP_STORE(arr_o, arr_a, arr_b) do { \
                        __m256 va = _mm256_load_ps((arr_a) + k); \
                        __m256 vb = _mm256_load_ps((arr_b) + k); \
                        _mm256_store_ps((arr_o) + k, _mm256_fmadd_ps(vw1, vb, _mm256_mul_ps(vw0, va))); \
                    } while (0)

                    #define LERP_PCT_STORE(arr_o, arr_a, arr_b) do { \
                        __m256 va = _mm256_load_ps((arr_a) + k); \
                        __m256 vb = _mm256_load_ps((arr_b) + k); \
                        __m256 x = _mm256_fmadd_ps(vw1, vb, _mm256_mul_ps(vw0, va)); \
                        x = _mm256_max_ps(v0, _mm256_min_ps(v100, x)); \
                        _mm256_store_ps((arr_o) + k, x); \
                    } while (0)

                    __m256 ta = _mm256_load_ps(a_t + k);
                    __m256 tb = _mm256_load_ps(b_t + k);
                    __m256 tc = _mm256_fmadd_ps(vw1, tb, _mm256_mul_ps(vw0, ta));
                    _mm256_store_ps(o_t + k, tc);

                    LERP_STORE(o_pop, a_pop, b_pop);
                    LERP_STORE(o_pth, a_pth, b_pth);
                    LERP_STORE(o_at,  a_at,  b_at);
                    LERP_PCT_STORE(o_rh, a_rh, b_rh);
                    LERP_STORE(o_p,   a_p,   b_p);
                    LERP_STORE(o_wg,  a_wg,  b_wg);
                    LERP_STORE(o_tp,  a_tp,  b_tp);
                    LERP_STORE(o_q90, a_q90, b_q90);
                    LERP_STORE(o_cnd, a_cnd, b_cnd);
                    LERP_STORE(o_sf,  a_sf,  b_sf);
                    LERP_PCT_STORE(o_lcc, a_lcc, b_lcc);
                    LERP_PCT_STORE(o_mcc, a_mcc, b_mcc);
                    LERP_PCT_STORE(o_hcc, a_hcc, b_hcc);
                    LERP_PCT_STORE(o_tcc, a_tcc, b_tcc);

                    #undef LERP_STORE
                    #undef LERP_PCT_STORE

                    /* Wind vector interpolation */
                    __m256 ws0 = _mm256_max_ps(v0, _mm256_load_ps(a_ws + k));
                    __m256 ws1 = _mm256_max_ps(v0, _mm256_load_ps(b_ws + k));
                    __m256 r0 = _mm256_mul_ps(_mm256_load_ps(a_wd + k), vd2r);
                    __m256 r1 = _mm256_mul_ps(_mm256_load_ps(b_wd + k), vd2r);
                    __m256 s0v, c0v, s1v, c1v;
                    tm_avx2_fast_sincosf(r0, &s0v, &c0v);
                    tm_avx2_fast_sincosf(r1, &s1v, &c1v);

                    __m256 u0 = _mm256_mul_ps(ws0, s0v);
                    __m256 u1 = _mm256_mul_ps(ws1, s1v);
                    __m256 v0v = _mm256_mul_ps(ws0, c0v);
                    __m256 v1v = _mm256_mul_ps(ws1, c1v);
                    __m256 u = _mm256_sub_ps(_mm256_setzero_ps(), _mm256_fmadd_ps(vw1, u1, _mm256_mul_ps(vw0, u0)));
                    __m256 v = _mm256_sub_ps(_mm256_setzero_ps(), _mm256_fmadd_ps(vw1, v1v, _mm256_mul_ps(vw0, v0v)));
                    __m256 ows, owd;
                    tm_avx2_calc_wind(u, v, &ows, &owd);
                    _mm256_store_ps(o_ws + k, ows);
                    _mm256_store_ps(o_wd + k, owd);

                    /* Fog WMO 45/48 */
                    __m256i wmo = _mm256_load_si256((const __m256i*)(wmo_buf + k));
                    __m256i is_fog = _mm256_or_si256(_mm256_cmpeq_epi32(wmo, v45), _mm256_cmpeq_epi32(wmo, v48));
                    __m256i le0 = _mm256_castps_si256(_mm256_cmp_ps(tc, v0, _CMP_LE_OQ));
                    __m256i fog_c = _mm256_blendv_epi8(v45, v48, le0);
                    wmo = _mm256_blendv_epi8(wmo, fog_c, is_fog);
                    _mm256_store_si256((__m256i*)(wmo_buf + k), wmo);
                }

                for (; k < tlen; ++k) {
                    float temp_c = w0 * a_t[k] + w1 * b_t[k];
                    int32_t wmo = wmo_buf[k];
                    if (wmo == 45 || wmo == 48) {
                        wmo = (temp_c <= 0.0f) ? 48 : 45;
                    }
                    wmo_buf[k] = wmo;
                    o_t[k] = temp_c;
                    o_pop[k] = w0 * a_pop[k] + w1 * b_pop[k];
                    o_pth[k] = w0 * a_pth[k] + w1 * b_pth[k];
                    o_at[k]  = w0 * a_at[k]  + w1 * b_at[k];
                    o_rh[k]  = interp_pct_preserve_nan(a_rh[k], b_rh[k], w0, w1);
                    o_p[k]   = w0 * a_p[k]   + w1 * b_p[k];
                    o_wg[k]  = w0 * a_wg[k]  + w1 * b_wg[k];
                    o_tp[k]  = w0 * a_tp[k]  + w1 * b_tp[k];
                    o_q90[k] = w0 * a_q90[k] + w1 * b_q90[k];
                    o_cnd[k] = w0 * a_cnd[k] + w1 * b_cnd[k];
                    o_sf[k]  = w0 * a_sf[k]  + w1 * b_sf[k];
                    o_lcc[k] = interp_pct_preserve_nan(a_lcc[k], b_lcc[k], w0, w1);
                    o_mcc[k] = interp_pct_preserve_nan(a_mcc[k], b_mcc[k], w0, w1);
                    o_hcc[k] = interp_pct_preserve_nan(a_hcc[k], b_hcc[k], w0, w1);
                    o_tcc[k] = interp_pct_preserve_nan(a_tcc[k], b_tcc[k], w0, w1);

                    float ws0 = (a_ws[k] > 0.0f) ? a_ws[k] : 0.0f;
                    float ws1 = (b_ws[k] > 0.0f) ? b_ws[k] : 0.0f;
                    float r0 = a_wd[k] * deg_to_rad;
                    float r1 = b_wd[k] * deg_to_rad;
                    float u = w0 * (-ws0 * sinf(r0)) + w1 * (-ws1 * sinf(r1));
                    float v = w0 * (-ws0 * cosf(r0)) + w1 * (-ws1 * cosf(r1));
                    tm_calc_wind(u, v, &o_ws[k], &o_wd[k]);
                }

                for (int32_t k2 = 0; k2 < tlen; ++k2) {
                    const TmShortTermPoint* a = &p0_arr[t0 + k2];
                    TmShortTermPoint* o = &out_arr[t0 + k2];
                    o->latitude = a->latitude;
                    o->longitude = a->longitude;
                    o->valid_point = 1;
                    o->wmo_int = wmo_buf[k2];
                    o->probability_of_precip = o_pop[k2];
                    o->probability_of_thunderstorm = o_pth[k2];
                    o->temperature = o_t[k2];
                    o->apparent_temperature = o_at[k2];
                    o->relative_humidity = o_rh[k2];
                    o->pressure = o_p[k2];
                    o->wind_speed = o_ws[k2];
                    o->wind_direction = o_wd[k2];
                    o->wind_gust_speed = o_wg[k2];
                    o->total_precipitation = o_tp[k2];
                    o->precipitation_q90 = o_q90[k2];
                    o->precipitation_cond = o_cnd[k2];
                    o->snow_precipitation = o_sf[k2];
                    o->low_cloud_cover = o_lcc[k2];
                    o->medium_cloud_cover = o_mcc[k2];
                    o->high_cloud_cover = o_hcc[k2];
                    o->total_cloud_cover = o_tcc[k2];
                }
            }
        }
#else
        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_points; ++p) {
            const TmShortTermPoint* a = &p0_arr[p];
            const TmShortTermPoint* b = &p1_arr[p];
            TmShortTermPoint* o = &out_arr[p];

            float temp_c = w0 * a->temperature + w1 * b->temperature;
            int32_t wmo = use_p0_wmo ? a->wmo_int : b->wmo_int;
            if (wmo == 45 || wmo == 48) {
                wmo = (temp_c <= 0.0f) ? 48 : 45;
            }

            float ws0 = (a->wind_speed > 0.0f) ? a->wind_speed : 0.0f;
            float ws1 = (b->wind_speed > 0.0f) ? b->wind_speed : 0.0f;
            float r0 = a->wind_direction * deg_to_rad;
            float r1 = b->wind_direction * deg_to_rad;
            float u = w0 * (-ws0 * sinf(r0)) + w1 * (-ws1 * sinf(r1));
            float v = w0 * (-ws0 * cosf(r0)) + w1 * (-ws1 * cosf(r1));
            float ws = 0.0f;
            float wd = 0.0f;
            tm_calc_wind(u, v, &ws, &wd);

            o->latitude = a->latitude;
            o->longitude = a->longitude;
            o->valid_point = 1;
            o->wmo_int = wmo;
            o->probability_of_precip = w0 * a->probability_of_precip + w1 * b->probability_of_precip;
            o->probability_of_thunderstorm = w0 * a->probability_of_thunderstorm + w1 * b->probability_of_thunderstorm;
            o->temperature = temp_c;
            o->apparent_temperature = w0 * a->apparent_temperature + w1 * b->apparent_temperature;
            o->relative_humidity = interp_pct_preserve_nan(a->relative_humidity, b->relative_humidity, w0, w1);
            o->pressure = w0 * a->pressure + w1 * b->pressure;
            o->wind_speed = ws;
            o->wind_direction = wd;
            o->wind_gust_speed = w0 * a->wind_gust_speed + w1 * b->wind_gust_speed;
            o->total_precipitation = w0 * a->total_precipitation + w1 * b->total_precipitation;
            o->precipitation_q90 = w0 * a->precipitation_q90 + w1 * b->precipitation_q90;
            o->precipitation_cond = w0 * a->precipitation_cond + w1 * b->precipitation_cond;
            o->snow_precipitation = w0 * a->snow_precipitation + w1 * b->snow_precipitation;
            o->low_cloud_cover = interp_pct_preserve_nan(a->low_cloud_cover, b->low_cloud_cover, w0, w1);
            o->medium_cloud_cover = interp_pct_preserve_nan(a->medium_cloud_cover, b->medium_cloud_cover, w0, w1);
            o->high_cloud_cover = interp_pct_preserve_nan(a->high_cloud_cover, b->high_cloud_cover, w0, w1);
            o->total_cloud_cover = interp_pct_preserve_nan(a->total_cloud_cover, b->total_cloud_cover, w0, w1);
        }
#endif
    }

    return TM_OK;
}
