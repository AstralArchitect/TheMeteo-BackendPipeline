#include "short_term_common.h"

#include <omp.h>

float tm_short_detect_cloud_scale(const float* buf, int32_t n_pts) {
    float max_val = 0.0f;
    #pragma omp parallel for reduction(max:max_val) schedule(static)
    for (int32_t p = 0; p < n_pts; ++p) {
        if (buf[p] > max_val) {
            max_val = buf[p];
        }
    }
    return (max_val <= 1.05f) ? 100.0f : 1.0f;
}

void tm_short_stats_finalize(const TmShortStatsAccum* acc, TmStepStats* out_stats) {
    out_stats->t_min = acc->t_min;
    out_stats->t_max = acc->t_max;
    out_stats->pop_max = acc->pop_max;
    out_stats->q90_max = acc->q90_max;
    out_stats->n_wmo_unique = __builtin_popcountll(acc->wmo_lo) + __builtin_popcountll(acc->wmo_hi);
}
