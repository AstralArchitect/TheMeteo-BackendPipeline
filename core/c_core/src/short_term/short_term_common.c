#include "short_term_common.h"
#include "simd_internal.h"

#include <omp.h>

float tm_short_detect_cloud_scale(const float* buf, int32_t n_pts) {
    float max_val = 0.0f;

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    #pragma omp parallel
    {
        int nthreads = omp_get_num_threads();
        int tid = omp_get_thread_num();
        int32_t chunk = n_pts / nthreads;
        int32_t rem = n_pts % nthreads;
        int32_t start = tid * chunk + (tid < rem ? tid : rem);
        int32_t end = start + chunk + (tid < rem ? 1 : 0);

        __m256 vmax0 = _mm256_setzero_ps();
        __m256 vmax1 = _mm256_setzero_ps();
        __m256 vmax2 = _mm256_setzero_ps();
        __m256 vmax3 = _mm256_setzero_ps();

        int32_t p = start;
        for (; p + 32 <= end; p += 32) {
            /* buf[p] as 1st operand, acc as 2nd so NaN in buf preserves acc */
            vmax0 = _mm256_max_ps(_mm256_loadu_ps(buf + p), vmax0);
            vmax1 = _mm256_max_ps(_mm256_loadu_ps(buf + p + 8), vmax1);
            vmax2 = _mm256_max_ps(_mm256_loadu_ps(buf + p + 16), vmax2);
            vmax3 = _mm256_max_ps(_mm256_loadu_ps(buf + p + 24), vmax3);
        }
        vmax0 = _mm256_max_ps(vmax1, vmax0);
        vmax2 = _mm256_max_ps(vmax3, vmax2);
        vmax0 = _mm256_max_ps(vmax2, vmax0);

        for (; p + 8 <= end; p += 8) {
            vmax0 = _mm256_max_ps(_mm256_loadu_ps(buf + p), vmax0);
        }

        float local_max = tm_avx2_hmax_ps(vmax0);
        for (; p < end; ++p) {
            if (buf[p] > local_max) {
                local_max = buf[p];
            }
        }

        #pragma omp critical
        {
            if (local_max > max_val) {
                max_val = local_max;
            }
        }
    }
#else
    #pragma omp parallel for reduction(max:max_val) schedule(static)
    for (int32_t p = 0; p < n_pts; ++p) {
        if (buf[p] > max_val) {
            max_val = buf[p];
        }
    }
#endif
    return (max_val <= 1.05f) ? 100.0f : 1.0f;
}

void tm_short_stats_finalize(const TmShortStatsAccum* acc, TmStepStats* out_stats) {
    out_stats->t_min = acc->t_min;
    out_stats->t_max = acc->t_max;
    out_stats->pop_max = acc->pop_max;
    out_stats->q90_max = acc->q90_max;
    out_stats->n_wmo_unique = __builtin_popcountll(acc->wmo_lo) + __builtin_popcountll(acc->wmo_hi);
}
