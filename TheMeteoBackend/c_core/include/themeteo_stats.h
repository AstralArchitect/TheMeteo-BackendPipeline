#ifndef THEMETEO_STATS_H
#define THEMETEO_STATS_H

#ifdef __cplusplus
extern "C" {
#endif

float tm_percentile_sorted(const float* sorted, int n, float q);

void tm_precip_1pt_stats(
    const float* vals,
    int n_members,
    float rain_threshold,
    float ep_pop_threshold,
    float* out_pop,
    float* out_q90,
    float* out_cond,
    float* out_nominal
);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_STATS_H */
