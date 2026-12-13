#include "themeteo_api.h"

#include <math.h>
#include <omp.h>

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

    return TM_OK;
}
