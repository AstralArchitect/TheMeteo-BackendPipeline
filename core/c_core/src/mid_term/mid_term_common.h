#ifndef THEMETEO_MID_TERM_COMMON_H
#define THEMETEO_MID_TERM_COMMON_H

#include <math.h>
#include <stdint.h>
#include "themeteo_types.h"

#if defined(__F16C__)
#include <immintrin.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    float t_min;
    float t_max;
    float pop_max;
    float p90_precip_max;
    uint64_t wmo_lo;
    uint64_t wmo_hi;
} TmMidStatsAccum;

static inline float tm_mid_clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline float tm_mid_round_precip(float v) {
    return (v > 2.0f) ? roundf(v) : v;
}

static inline float tm_mid_snap_snow(float tp, float sf, float t_med, float t_p90) {
    if (tp <= 0.0f) {
        return 0.0f;
    }
    if (sf < 0.0f) {
        sf = 0.0f;
    } else if (sf > tp) {
        sf = tp;
    }
    if (t_p90 <= -1.0f || t_med <= -2.0f) {
        return tp;
    }
    if (t_med <= 0.5f && sf >= 0.80f * tp) {
        return tp;
    }
    if ((tp - sf) < 0.05f && sf > 0.50f * tp) {
        return tp;
    }
    if (sf < 0.05f && t_med > 2.5f) {
        return 0.0f;
    }
    return sf;
}

static inline uint16_t tm_mid_f32_to_f16(float f) {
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

static inline float tm_mid_f16_to_f32(uint16_t h) {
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

static inline void tm_mid_stats_init(TmMidStatsAccum* acc) {
    acc->t_min = 1e9f;
    acc->t_max = -1e9f;
    acc->pop_max = 0.0f;
    acc->p90_precip_max = 0.0f;
    acc->wmo_lo = 0;
    acc->wmo_hi = 0;
}

static inline void tm_mid_stats_update(
    TmMidStatsAccum* acc,
    float t_c,
    float pop,
    float p90_precip,
    int32_t wmo_code
) {
    if (t_c < acc->t_min) acc->t_min = t_c;
    if (t_c > acc->t_max) acc->t_max = t_c;
    if (pop > acc->pop_max) acc->pop_max = pop;
    if (p90_precip > acc->p90_precip_max) acc->p90_precip_max = p90_precip;
    if (wmo_code >= 0 && wmo_code < 64) {
        acc->wmo_lo |= (1ULL << wmo_code);
    } else if (wmo_code >= 64 && wmo_code < 128) {
        acc->wmo_hi |= (1ULL << (wmo_code - 64));
    }
}

static inline void tm_mid_stats_merge(TmMidStatsAccum* dst, const TmMidStatsAccum* src) {
    if (src->t_min < dst->t_min) dst->t_min = src->t_min;
    if (src->t_max > dst->t_max) dst->t_max = src->t_max;
    if (src->pop_max > dst->pop_max) dst->pop_max = src->pop_max;
    if (src->p90_precip_max > dst->p90_precip_max) dst->p90_precip_max = src->p90_precip_max;
    dst->wmo_lo |= src->wmo_lo;
    dst->wmo_hi |= src->wmo_hi;
}

static inline int32_t tm_mid_stats_wmo_count(const TmMidStatsAccum* acc) {
    return __builtin_popcountll(acc->wmo_lo) + __builtin_popcountll(acc->wmo_hi);
}

void tm_ens_percentiles_p10_p50_p90(
    float* vals,
    int32_t n,
    float* out_p10,
    float* out_p50,
    float* out_p90
);

float tm_ens_median(float* vals, int32_t n);

int16_t tm_wmo_mid_ifs(
    float pop,
    float total_precip_3h,
    float snow_3h,
    float temp_c,
    float cloud_cover_pct,
    int has_cloud_layers,
    float hcc,
    float lcc,
    float mcc
);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_MID_TERM_COMMON_H */

