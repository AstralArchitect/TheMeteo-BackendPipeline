#include "themeteo_api.h"
#include "mid_term_common.h"
#include "simd_internal.h"

#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>

static inline float lerp_f32(float a, float b, float w) {
    return a + w * (b - a);
}

static inline float lerp_angle_deg(float a_deg, float b_deg, float w) {
    float diff = fmodf(b_deg - a_deg + 540.0f, 360.0f) - 180.0f;
    float out = fmodf(a_deg + w * diff + 360.0f, 360.0f);
    return (out < 0.0f) ? (out + 360.0f) : out;
}

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
static inline __m256 fin_load_f16_8(const TmMediumTermPoint* pts, size_t field_off) {
    uint16_t tmp[8];
    const uint8_t* base = (const uint8_t*)pts + field_off;
    for (int j = 0; j < 8; ++j) {
        memcpy(&tmp[j], base + (size_t)j * sizeof(TmMediumTermPoint), 2);
    }
    return _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)tmp));
}

static inline void fin_store_f16_8(TmMediumTermPoint* pts, size_t field_off, __m256 v) {
    __m128i h = _mm256_cvtps_ph(v, 0);
    uint16_t tmp[8];
    _mm_storeu_si128((__m128i*)tmp, h);
    uint8_t* base = (uint8_t*)pts + field_off;
    for (int j = 0; j < 8; ++j) {
        memcpy(base + (size_t)j * sizeof(TmMediumTermPoint), &tmp[j], 2);
    }
}
#endif

int tm_mid_finalize_3h_grid(
    const TmMediumTermPoint* src,
    const int32_t* src_steps,
    int32_t n_src_steps,
    int32_t n_points,
    const int32_t* target_steps,
    int32_t n_target_steps,
    TmMediumTermPoint* dst,
    int32_t n_threads
) {
    if (!src || !src_steps || !target_steps || !dst ||
        n_src_steps <= 0 || n_points <= 0 || n_target_steps <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    int32_t* idx_lo = (int32_t*)malloc((size_t)n_target_steps * sizeof(int32_t));
    int32_t* idx_hi = (int32_t*)malloc((size_t)n_target_steps * sizeof(int32_t));
    float* weight = (float*)malloc((size_t)n_target_steps * sizeof(float));
    if (!idx_lo || !idx_hi || !weight) {
        free(idx_lo);
        free(idx_hi);
        free(weight);
        return TM_ERR_ALLOC;
    }

    for (int32_t t = 0; t < n_target_steps; ++t) {
        int32_t ts = target_steps[t];
        if (ts <= src_steps[0]) {
            idx_lo[t] = 0;
            idx_hi[t] = 0;
            weight[t] = 0.0f;
            continue;
        }
        if (ts >= src_steps[n_src_steps - 1]) {
            idx_lo[t] = n_src_steps - 1;
            idx_hi[t] = n_src_steps - 1;
            weight[t] = 0.0f;
            continue;
        }
        int32_t lo = 0;
        while (lo + 1 < n_src_steps && src_steps[lo + 1] < ts) {
            lo++;
        }
        if (src_steps[lo + 1] == ts) {
            idx_lo[t] = lo + 1;
            idx_hi[t] = lo + 1;
            weight[t] = 0.0f;
        } else {
            idx_lo[t] = lo;
            idx_hi[t] = lo + 1;
            int32_t span = src_steps[lo + 1] - src_steps[lo];
            weight[t] = (span > 0) ? ((float)(ts - src_steps[lo]) / (float)span) : 0.0f;
        }
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const uint16_t zero_f16 = tm_mid_f32_to_f16(0.0f);
    const int32_t vec_points = n_points & ~7;

    /* 1. Interpolation temporelle vers grille uniforme 3h (sequentielle par step) */
    for (int32_t t = 0; t < n_target_steps; ++t) {
        const TmMediumTermPoint* a_arr = src + (size_t)idx_lo[t] * (size_t)n_points;
        TmMediumTermPoint* out_arr = dst + (size_t)t * (size_t)n_points;

        if (idx_lo[t] == idx_hi[t]) {
            memcpy(out_arr, a_arr, (size_t)n_points * sizeof(TmMediumTermPoint));
            continue;
        }

        const TmMediumTermPoint* b_arr = src + (size_t)idx_hi[t] * (size_t)n_points;
        const float w = weight[t];
        const __m256 vw = _mm256_set1_ps(w);

        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_points; ++p) {
            const uint8_t* ap = (const uint8_t*)&a_arr[p];
            const uint8_t* bp = (const uint8_t*)&b_arr[p];
            uint8_t* op = (uint8_t*)&out_arr[p];

            memcpy(op, ap, 10); /* latitude (4), longitude (4), wmo_int (2) */

            /* Interpolate all 28 uint16_t fields (bytes 10..65) via 4 x 256-bit F16C+FMA */
            #define LERP_8F16(byte_off) do { \
                __m256 va = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(ap + (byte_off)))); \
                __m256 vb = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(bp + (byte_off)))); \
                __m256 vo = _mm256_fmadd_ps(vw, _mm256_sub_ps(vb, va), va); \
                _mm_storeu_si128((__m128i*)(op + (byte_off)), _mm256_cvtps_ph(vo, 0)); \
            } while (0)

            LERP_8F16(10);
            LERP_8F16(26);
            LERP_8F16(42);
            LERP_8F16(50);

            #undef LERP_8F16

            out_arr[p].probability_of_instability = zero_f16;
            float wdir = lerp_angle_deg(
                tm_mid_f16_to_f32(a_arr[p].wind_direction),
                tm_mid_f16_to_f32(b_arr[p].wind_direction),
                w
            );
            out_arr[p].wind_direction = tm_mid_f32_to_f16(wdir);
        }
    }

    /* 2. Decalage anticipatif de 3h sur les precipitations */
    for (int32_t t = 0; t < n_target_steps - 1; ++t) {
        TmMediumTermPoint* cur_arr = dst + (size_t)t * (size_t)n_points;
        const TmMediumTermPoint* nxt_arr = dst + (size_t)(t + 1) * (size_t)n_points;
        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_points; ++p) {
            cur_arr[p].total_precipitation_p10 = nxt_arr[p].total_precipitation_p10;
            cur_arr[p].total_precipitation = nxt_arr[p].total_precipitation;
            cur_arr[p].total_precipitation_p90 = nxt_arr[p].total_precipitation_p90;
            cur_arr[p].snow_precipitation = nxt_arr[p].snow_precipitation;
            cur_arr[p].probability_of_precip = nxt_arr[p].probability_of_precip;
        }
    }
    {
        TmMediumTermPoint* last_arr = dst + (size_t)(n_target_steps - 1) * (size_t)n_points;
        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_points; ++p) {
            last_arr[p].total_precipitation_p10 = zero_f16;
            last_arr[p].total_precipitation = zero_f16;
            last_arr[p].total_precipitation_p90 = zero_f16;
            last_arr[p].snow_precipitation = zero_f16;
            last_arr[p].probability_of_precip = zero_f16;
        }
    }

    /* 3. Reevaluation WMO avec les precipitations decalees (8 points AVX2) */
    for (int32_t t = 0; t < n_target_steps; ++t) {
        TmMediumTermPoint* cur_arr = dst + (size_t)t * (size_t)n_points;
        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < vec_points; p += 8) {
            __m256 pop = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, probability_of_precip));
            __m256 tp = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, total_precipitation));
            __m256 sf = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, snow_precipitation));
            __m256 temp = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, temperature));
            __m256 temp_p90 = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, temperature_p90));
            __m256 tcc = fin_load_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, total_cloud_cover));
            sf = tm_avx2_mid_snap_snow(tp, sf, temp, temp_p90);
            fin_store_f16_8(&cur_arr[p], offsetof(TmMediumTermPoint, snow_precipitation), sf);
            __m256i wmo = tm_avx2_wmo_mid_ifs(pop, tp, sf, temp, tcc);
            __attribute__((aligned(32))) int32_t a_wmo[8];
            _mm256_store_si256((__m256i*)a_wmo, wmo);
            for (int j = 0; j < 8; ++j) {
                cur_arr[p + j].wmo_int = (int16_t)a_wmo[j];
            }
        }
        for (int32_t p = vec_points; p < n_points; ++p) {
            TmMediumTermPoint* cur = &cur_arr[p];
            float tp = tm_mid_f16_to_f32(cur->total_precipitation);
            float temp = tm_mid_f16_to_f32(cur->temperature);
            float temp_p90 = tm_mid_f16_to_f32(cur->temperature_p90);
            float sf = tm_mid_snap_snow(tp, tm_mid_f16_to_f32(cur->snow_precipitation), temp, temp_p90);
            cur->snow_precipitation = tm_mid_f32_to_f16(sf);
            cur->wmo_int = tm_wmo_mid_ifs(
                tm_mid_f16_to_f32(cur->probability_of_precip),
                tp,
                sf,
                temp,
                tm_mid_f16_to_f32(cur->total_cloud_cover),
                0, 0.0f, 0.0f, 0.0f
            );
        }
    }
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        /* 1. Interpolation temporelle vers grille uniforme 3h */
        for (int32_t t = 0; t < n_target_steps; ++t) {
            const TmMediumTermPoint* a = &src[(size_t)idx_lo[t] * (size_t)n_points + (size_t)p];
            TmMediumTermPoint* out = &dst[(size_t)t * (size_t)n_points + (size_t)p];

            if (idx_lo[t] == idx_hi[t]) {
                *out = *a;
                continue;
            }

            const TmMediumTermPoint* b = &src[(size_t)idx_hi[t] * (size_t)n_points + (size_t)p];
            float w = weight[t];

            out->latitude = a->latitude;
            out->longitude = a->longitude;
            out->probability_of_instability = tm_mid_f32_to_f16(0.0f);

            #define LERP_F16(field) do { \
                float va = tm_mid_f16_to_f32(a->field); \
                float vb = tm_mid_f16_to_f32(b->field); \
                out->field = tm_mid_f32_to_f16(lerp_f32(va, vb, w)); \
            } while (0)

            LERP_F16(probability_of_precip);
            LERP_F16(temperature_p10);
            LERP_F16(temperature);
            LERP_F16(temperature_p90);
            LERP_F16(apparent_temperature_p10);
            LERP_F16(apparent_temperature);
            LERP_F16(apparent_temperature_p90);
            LERP_F16(relative_humidity_p10);
            LERP_F16(relative_humidity);
            LERP_F16(relative_humidity_p90);
            LERP_F16(pressure_p10);
            LERP_F16(pressure);
            LERP_F16(pressure_p90);
            LERP_F16(wind_speed_p10);
            LERP_F16(wind_speed);
            LERP_F16(wind_speed_p90);
            LERP_F16(wind_gust_speed_p10);
            LERP_F16(wind_gust_speed);
            LERP_F16(wind_gust_speed_p90);
            LERP_F16(total_precipitation_p10);
            LERP_F16(total_precipitation);
            LERP_F16(total_precipitation_p90);
            LERP_F16(snow_precipitation);
            LERP_F16(total_cloud_cover_p10);
            LERP_F16(total_cloud_cover);
            LERP_F16(total_cloud_cover_p90);

            #undef LERP_F16

            float wdir = lerp_angle_deg(
                tm_mid_f16_to_f32(a->wind_direction),
                tm_mid_f16_to_f32(b->wind_direction),
                w
            );
            out->wind_direction = tm_mid_f32_to_f16(wdir);
            out->wmo_int = a->wmo_int;
        }

        /* 2. Decalage anticipatif de 3h sur les precipitations */
        for (int32_t t = 0; t < n_target_steps - 1; ++t) {
            TmMediumTermPoint* cur = &dst[(size_t)t * (size_t)n_points + (size_t)p];
            const TmMediumTermPoint* nxt = &dst[(size_t)(t + 1) * (size_t)n_points + (size_t)p];
            cur->total_precipitation_p10 = nxt->total_precipitation_p10;
            cur->total_precipitation = nxt->total_precipitation;
            cur->total_precipitation_p90 = nxt->total_precipitation_p90;
            cur->snow_precipitation = nxt->snow_precipitation;
            cur->probability_of_precip = nxt->probability_of_precip;
        }
        TmMediumTermPoint* last = &dst[(size_t)(n_target_steps - 1) * (size_t)n_points + (size_t)p];
        uint16_t zero_f16 = tm_mid_f32_to_f16(0.0f);
        last->total_precipitation_p10 = zero_f16;
        last->total_precipitation = zero_f16;
        last->total_precipitation_p90 = zero_f16;
        last->snow_precipitation = zero_f16;
        last->probability_of_precip = zero_f16;

        /* 3. Reevaluation WMO avec les precipitations decalees */
        for (int32_t t = 0; t < n_target_steps; ++t) {
            TmMediumTermPoint* cur = &dst[(size_t)t * (size_t)n_points + (size_t)p];
            float tp = tm_mid_f16_to_f32(cur->total_precipitation);
            float temp = tm_mid_f16_to_f32(cur->temperature);
            float temp_p90 = tm_mid_f16_to_f32(cur->temperature_p90);
            float sf = tm_mid_snap_snow(tp, tm_mid_f16_to_f32(cur->snow_precipitation), temp, temp_p90);
            cur->snow_precipitation = tm_mid_f32_to_f16(sf);
            cur->wmo_int = tm_wmo_mid_ifs(
                tm_mid_f16_to_f32(cur->probability_of_precip),
                tp,
                sf,
                temp,
                tm_mid_f16_to_f32(cur->total_cloud_cover),
                0,
                0.0f,
                0.0f,
                0.0f
            );
        }
    }
#endif

    free(idx_lo);
    free(idx_hi);
    free(weight);
    return TM_OK;
}
