#include "themeteo_api.h"
#include "simd_internal.h"

#include <math.h>
#include <omp.h>
#include <string.h>

#if defined(__F16C__)
#include <immintrin.h>
#endif

static inline uint16_t hist_f32_to_f16(float f) {
#if defined(__F16C__)
    return (uint16_t)_cvtss_sh(f, 0);
#else
    union { float f; uint32_t u; } v = { f };
    uint32_t x = v.u;
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = (int32_t)((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return (uint16_t)sign;
        mant = (mant | 0x00800000u) >> (1 - exp);
        return (uint16_t)(sign | ((mant + 0x00001000u) >> 13));
    }
    if (exp >= 31) {
        return (uint16_t)(sign | 0x7C00u);
    }
    return (uint16_t)(sign | ((uint32_t)exp << 10) | ((mant + 0x00001000u) >> 13));
#endif
}

static inline float hist_f16_to_f32(uint16_t h) {
#if defined(__F16C__)
    return _cvtsh_ss(h);
#else
    uint32_t sign = ((uint32_t)h & 0x8000u) << 16;
    uint32_t exp = (h >> 10) & 0x1Fu;
    uint32_t mant = h & 0x03FFu;
    uint32_t u;
    if (exp == 0) {
        if (mant == 0) {
            u = sign;
        } else {
            exp = 1;
            while ((mant & 0x0400u) == 0) {
                mant <<= 1;
                exp--;
            }
            mant &= 0x03FFu;
            u = sign | ((exp + 127 - 15) << 23) | (mant << 13);
        }
    } else if (exp == 31) {
        u = sign | 0x7F800000u | (mant << 13);
    } else {
        u = sign | ((exp + 127 - 15) << 23) | (mant << 13);
    }
    union { uint32_t u; float f; } out = { u };
    return out.f;
#endif
}

static inline int8_t pack_pct_i8(float v, int nan_is_minus1) {
    if (isnan(v)) {
        return nan_is_minus1 ? (int8_t)-1 : (int8_t)0;
    }
    int r = (int)lrintf(v);
    if (r < 0) r = 0;
    else if (r > 100) r = 100;
    return (int8_t)r;
}

int tm_short_pack_history(
    const TmShortTermPoint* src,
    TmCompactHistoryPoint* dst,
    int32_t n_points,
    int32_t n_threads
) {
    if (!src || !dst || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }
    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const __m256i perm_ws_to_cond = _mm256_setr_epi32(0, 1, 2, 3, 6, 4, 5, 7);
    const __m256i v0_i = _mm256_setzero_si256();
    const __m256i v100_i = _mm256_set1_epi32(100);
    const __m256i nan_repl = _mm256_setr_epi32(-1, -1, -1, 0, 0, 0, 0, 0);

    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const uint8_t* sp = (const uint8_t*)&src[p];
        uint8_t* dp = (uint8_t*)&dst[p];

        int32_t wmo = src[p].wmo_int;
        if (wmo < -1) wmo = -1;
        else if (wmo > 99) wmo = 99;
        int16_t wmo16 = (int16_t)wmo;
        memcpy(dp + 0, &wmo16, 2);

        /* Pack temperature, apparent_temperature, relative_humidity (offset 21..32) + pressure (offset 33) */
        __m128 v_t_p = _mm_loadu_ps((const float*)(sp + 21));
        __m128i h_t = _mm_cvtps_ph(v_t_p, 0);
        uint64_t h_t_u64 = (uint64_t)_mm_cvtsi128_si64(h_t);
        memcpy(dp + 2, &h_t_u64, 6);
        memcpy(dp + 8, sp + 33, 4);

        /* Pack ws, wd, gust, tp, q90, cond, snow (offset 37..64, loading 8 floats 37..68) */
        __m256 v_w = _mm256_loadu_ps((const float*)(sp + 37));
        v_w = _mm256_permutevar8x32_ps(v_w, perm_ws_to_cond);
        __m128i h_w = _mm256_cvtps_ph(v_w, 0);
        uint64_t h_w_lo = (uint64_t)_mm_cvtsi128_si64(h_w);
        uint64_t h_w_hi = (uint64_t)_mm_extract_epi64(h_w, 1);
        memcpy(dp + 12, &h_w_lo, 8);
        memcpy(dp + 20, &h_w_hi, 6);

        /* Pack lcc, mcc, hcc, tcc (offset 65..80) + p_th (17), pop (13) */
        __m128 lo_cld = _mm_loadu_ps((const float*)(sp + 65));
        float p_th = src[p].probability_of_thunderstorm;
        float pop = src[p].probability_of_precip;
        __m128 hi_prb = _mm_set_ps(0.0f, 0.0f, pop, p_th);
        __m256 v_pct = _mm256_set_m128(hi_prb, lo_cld);

        __m256 nan_m = _mm256_cmp_ps(v_pct, v_pct, _CMP_UNORD_Q);
        __m256i iv = _mm256_cvtps_epi32(v_pct);
        iv = _mm256_max_epi32(v0_i, _mm256_min_epi32(v100_i, iv));
        iv = _mm256_blendv_epi8(iv, nan_repl, _mm256_castps_si256(nan_m));

        __m128i iv_lo = _mm256_castsi256_si128(iv);
        __m128i iv_hi = _mm256_extracti128_si256(iv, 1);
        __m128i p16 = _mm_packs_epi32(iv_lo, iv_hi);
        __m128i p8 = _mm_packs_epi16(p16, p16);
        uint64_t packed_u64 = (uint64_t)_mm_cvtsi128_si64(p8);
        memcpy(dp + 26, &packed_u64, 6);
    }
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const TmShortTermPoint* s = &src[p];
        TmCompactHistoryPoint* d = &dst[p];

        int32_t wmo = s->wmo_int;
        if (wmo < -1) wmo = -1;
        else if (wmo > 99) wmo = 99;
        d->wmo_int = (int16_t)wmo;

        d->temperature = hist_f32_to_f16(s->temperature);
        d->apparent_temperature = hist_f32_to_f16(s->apparent_temperature);
        d->relative_humidity = hist_f32_to_f16(s->relative_humidity);
        d->pressure = s->pressure;
        d->wind_speed = hist_f32_to_f16(s->wind_speed);
        d->wind_direction = hist_f32_to_f16(s->wind_direction);
        d->wind_gust_speed = hist_f32_to_f16(s->wind_gust_speed);
        d->total_precipitation = hist_f32_to_f16(s->total_precipitation);
        d->snow_precipitation = hist_f32_to_f16(s->snow_precipitation);
        d->precipitation_q90 = hist_f32_to_f16(s->precipitation_q90);
        d->precipitation_cond = hist_f32_to_f16(s->precipitation_cond);

        d->low_cloud_cover = pack_pct_i8(s->low_cloud_cover, 1);
        d->medium_cloud_cover = pack_pct_i8(s->medium_cloud_cover, 1);
        d->high_cloud_cover = pack_pct_i8(s->high_cloud_cover, 1);
        d->total_cloud_cover = pack_pct_i8(s->total_cloud_cover, 0);
        d->probability_of_thunderstorm = pack_pct_i8(s->probability_of_thunderstorm, 0);
        d->probability_of_precip = pack_pct_i8(s->probability_of_precip, 0);
    }
#endif

    return TM_OK;
}

int tm_short_unpack_history(
    const TmCompactHistoryPoint* src,
    TmShortTermPoint* dst,
    int32_t n_points,
    int32_t n_threads
) {
    if (!src || !dst || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }
    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const __m256i perm_unp = _mm256_setr_epi32(0, 1, 2, 3, 5, 6, 4, 7);
    const __m256 v_nan = _mm256_set1_ps(NAN);
    const __m256i nan_mask_3 = _mm256_setr_epi32(-1, -1, -1, 0, 0, 0, 0, 0);

    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const uint8_t* sp = (const uint8_t*)&src[p];
        uint8_t* dp = (uint8_t*)&dst[p];

        dst[p].valid_point = 1;
        dst[p].wmo_int = (int32_t)src[p].wmo_int;

        /* Unpack temperature, apparent_temperature, relative_humidity (offset 2..7) */
        uint64_t h_t_u64 = 0;
        memcpy(&h_t_u64, sp + 2, 6);
        __m128 v_t = _mm_cvtph_ps(_mm_cvtsi64_si128((long long)h_t_u64));
        _mm_storel_pi((__m64*)(dp + 21), v_t);
        float rh_v = _mm_cvtss_f32(_mm_movehl_ps(v_t, v_t));
        memcpy(dp + 29, &rh_v, 4);
        memcpy(dp + 33, sp + 8, 4);

        /* Unpack ws..cond (offset 12..25, 7 uint16_t -> 16B load safe within 32B struct) */
        __m128i h_w = _mm_loadu_si128((const __m128i*)(sp + 12));
        __m256 v_w = _mm256_permutevar8x32_ps(_mm256_cvtph_ps(h_w), perm_unp);
        _mm_storeu_ps((float*)(dp + 37), _mm256_castps256_ps128(v_w));
        __m128 v_w_hi = _mm256_extractf128_ps(v_w, 1);
        _mm_storel_pi((__m64*)(dp + 53), v_w_hi);
        float snow_v = _mm_cvtss_f32(_mm_movehl_ps(v_w_hi, v_w_hi));
        memcpy(dp + 61, &snow_v, 4);

        /* Unpack lcc, mcc, hcc, tcc, p_th, pop (offset 26..31) */
        uint64_t b64 = 0;
        memcpy(&b64, sp + 26, 6);
        __m128i b_raw = _mm_cvtsi64_si128((long long)b64);
        __m256i i_pct = _mm256_cvtepi8_epi32(b_raw);
        __m256 f_pct = _mm256_cvtepi32_ps(i_pct);
        __m256 neg_m = _mm256_castsi256_ps(_mm256_and_si256(_mm256_cmpgt_epi32(_mm256_setzero_si256(), i_pct), nan_mask_3));
        f_pct = _mm256_blendv_ps(f_pct, v_nan, neg_m);

        _mm_storeu_ps((float*)(dp + 65), _mm256_castps256_ps128(f_pct));
        __m128 f_hi = _mm256_extractf128_ps(f_pct, 1);
        dst[p].probability_of_thunderstorm = _mm_cvtss_f32(f_hi);
        dst[p].probability_of_precip = _mm_cvtss_f32(_mm_shuffle_ps(f_hi, f_hi, 1));
    }
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const TmCompactHistoryPoint* s = &src[p];
        TmShortTermPoint* d = &dst[p];

        /* Preserve d->latitude et d->longitude deja initialises sur la tranche */
        d->valid_point = 1;
        d->wmo_int = (int32_t)s->wmo_int;
        d->probability_of_precip = (float)s->probability_of_precip;
        d->probability_of_thunderstorm = (float)s->probability_of_thunderstorm;
        d->temperature = hist_f16_to_f32(s->temperature);
        d->apparent_temperature = hist_f16_to_f32(s->apparent_temperature);
        d->relative_humidity = hist_f16_to_f32(s->relative_humidity);
        d->pressure = s->pressure;
        d->wind_speed = hist_f16_to_f32(s->wind_speed);
        d->wind_direction = hist_f16_to_f32(s->wind_direction);
        d->wind_gust_speed = hist_f16_to_f32(s->wind_gust_speed);
        d->total_precipitation = hist_f16_to_f32(s->total_precipitation);
        d->precipitation_q90 = hist_f16_to_f32(s->precipitation_q90);
        d->precipitation_cond = hist_f16_to_f32(s->precipitation_cond);
        d->snow_precipitation = hist_f16_to_f32(s->snow_precipitation);

        d->low_cloud_cover = (s->low_cloud_cover < 0) ? NAN : (float)s->low_cloud_cover;
        d->medium_cloud_cover = (s->medium_cloud_cover < 0) ? NAN : (float)s->medium_cloud_cover;
        d->high_cloud_cover = (s->high_cloud_cover < 0) ? NAN : (float)s->high_cloud_cover;
        d->total_cloud_cover = (float)s->total_cloud_cover;
    }
#endif

    return TM_OK;
}
