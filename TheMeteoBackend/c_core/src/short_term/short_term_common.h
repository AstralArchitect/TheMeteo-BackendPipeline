#ifndef THEMETEO_SHORT_TERM_COMMON_H
#define THEMETEO_SHORT_TERM_COMMON_H

#include <math.h>
#include <stdint.h>
#include "themeteo_types.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    float t_min;
    float t_max;
    float pop_max;
    float q90_max;
    uint64_t wmo_lo;
    uint64_t wmo_hi;
} TmShortStatsAccum;

static inline float tm_short_clampf(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline float tm_short_round_precip(float v) {
    return (v > 2.0f) ? roundf(v) : v;
}

static inline void tm_short_stats_init(TmShortStatsAccum* acc) {
    acc->t_min = 1e9f;
    acc->t_max = -1e9f;
    acc->pop_max = 0.0f;
    acc->q90_max = 0.0f;
    acc->wmo_lo = 0;
    acc->wmo_hi = 0;
}

static inline void tm_short_stats_update(
    TmShortStatsAccum* acc,
    float t_c,
    float pop,
    float q90_rounded,
    int32_t wmo_code
) {
    if (t_c < acc->t_min) acc->t_min = t_c;
    if (t_c > acc->t_max) acc->t_max = t_c;
    if (pop > acc->pop_max) acc->pop_max = pop;
    if (q90_rounded > acc->q90_max) acc->q90_max = q90_rounded;
    if (wmo_code >= 0 && wmo_code < 64) {
        acc->wmo_lo |= (1ULL << wmo_code);
    } else if (wmo_code >= 64 && wmo_code < 128) {
        acc->wmo_hi |= (1ULL << (wmo_code - 64));
    }
}

static inline void tm_short_stats_merge(TmShortStatsAccum* dst, const TmShortStatsAccum* src) {
    if (src->t_min < dst->t_min) dst->t_min = src->t_min;
    if (src->t_max > dst->t_max) dst->t_max = src->t_max;
    if (src->pop_max > dst->pop_max) dst->pop_max = src->pop_max;
    if (src->q90_max > dst->q90_max) dst->q90_max = src->q90_max;
    dst->wmo_lo |= src->wmo_lo;
    dst->wmo_hi |= src->wmo_hi;
}

static inline void tm_short_fill_point(
    TmShortTermPoint* pt,
    float lat,
    float lon,
    uint8_t valid_point,
    int32_t wmo_code,
    float pop,
    float thunderstorm_prob,
    float t_c,
    float app_t,
    float rh,
    float press_hpa,
    float ws,
    float wd,
    float gust,
    float nominal_precip,
    float q90_precip,
    float cond_precip,
    float snow_precip,
    float lcc_pct,
    float mcc_pct,
    float hcc_pct,
    float tcc_pct
) {
    pt->latitude = lat;
    pt->longitude = lon;
    pt->valid_point = valid_point;
    pt->wmo_int = wmo_code;
    pt->probability_of_precip = pop;
    pt->probability_of_thunderstorm = thunderstorm_prob;
    pt->temperature = t_c;
    pt->apparent_temperature = app_t;
    pt->relative_humidity = rh;
    pt->pressure = press_hpa;
    pt->wind_speed = ws;
    pt->wind_direction = wd;
    pt->wind_gust_speed = gust;
    pt->total_precipitation = tm_short_round_precip(nominal_precip);
    pt->precipitation_q90 = tm_short_round_precip(q90_precip);
    pt->precipitation_cond = tm_short_round_precip(cond_precip);
    pt->snow_precipitation = tm_short_round_precip(snow_precip);
    pt->low_cloud_cover = lcc_pct;
    pt->medium_cloud_cover = mcc_pct;
    pt->high_cloud_cover = hcc_pct;
    pt->total_cloud_cover = tcc_pct;
}

float tm_short_detect_cloud_scale(const float* buf, int32_t n_pts);
void tm_short_stats_finalize(const TmShortStatsAccum* acc, TmStepStats* out_stats);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_SHORT_TERM_COMMON_H */
