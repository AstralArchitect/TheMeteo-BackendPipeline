#include "themeteo_stats.h"

static float quickselect_f32(float* arr, int n, int k) {
    int left = 0;
    int right = n - 1;
    while (left < right) {
        int mid = left + ((right - left) >> 1);
        float pivot = arr[mid];
        arr[mid] = arr[right];
        arr[right] = pivot;

        int store = left;
        for (int i = left; i < right; ++i) {
            if (arr[i] < pivot) {
                float tmp = arr[store];
                arr[store] = arr[i];
                arr[i] = tmp;
                ++store;
            }
        }
        arr[right] = arr[store];
        arr[store] = pivot;

        if (store == k) {
            return arr[k];
        }
        if (store < k) {
            left = store + 1;
        } else {
            right = store - 1;
        }
    }
    return arr[k];
}

static float min_tail_f32(const float* arr, int start, int n) {
    float m = arr[start];
    for (int i = start + 1; i < n; ++i) {
        if (arr[i] < m) {
            m = arr[i];
        }
    }
    return m;
}

float tm_percentile_sorted(const float* sorted, int n, float q) {
    if (n <= 0) {
        return 0.0f;
    }
    if (n == 1) {
        return sorted[0];
    }
    float pos = (q / 100.0f) * (float)(n - 1);
    int lo = (int)pos;
    int hi = (lo + 1 < n) ? (lo + 1) : lo;
    float frac = pos - (float)lo;
    return sorted[lo] * (1.0f - frac) + sorted[hi] * frac;
}

void tm_precip_1pt_stats(
    const float* vals,
    int n_members,
    float rain_threshold,
    float ep_pop_threshold,
    float* out_pop,
    float* out_q90,
    float* out_cond,
    float* out_nominal
) {
    if (n_members <= 0 || n_members > 64) {
        *out_pop = 0.0f;
        *out_q90 = 0.0f;
        *out_cond = 0.0f;
        *out_nominal = 0.0f;
        return;
    }

    float all_vals[64];
    float wet_vals[64];
    int wet_count = 0;

    for (int i = 0; i < n_members; ++i) {
        float v = vals[i];
        if (v < 0.0f) {
            v = 0.0f;
        }
        all_vals[i] = v;
        if (v >= rain_threshold) {
            wet_vals[wet_count++] = v;
        }
    }

    float pop = (100.0f * (float)wet_count) / (float)n_members;
    *out_pop = pop;

    if (pop < ep_pop_threshold || wet_count == 0) {
        *out_q90 = 0.0f;
        *out_cond = 0.0f;
        *out_nominal = 0.0f;
        return;
    }

    /* Q90 en O(N) via Quickselect */
    float q90;
    if (n_members == 1) {
        q90 = all_vals[0];
    } else {
        float pos = 0.90f * (float)(n_members - 1);
        int lo = (int)pos;
        float frac = pos - (float)lo;
        float v_lo = quickselect_f32(all_vals, n_members, lo);
        if (frac > 0.0f && lo + 1 < n_members) {
            float v_hi = min_tail_f32(all_vals, lo + 1, n_members);
            q90 = v_lo * (1.0f - frac) + v_hi * frac;
        } else {
            q90 = v_lo;
        }
    }

    /* Mediane conditionnelle en O(N) via Quickselect */
    float cond;
    if (wet_count == 1) {
        cond = wet_vals[0];
    } else if (wet_count & 1) {
        cond = quickselect_f32(wet_vals, wet_count, wet_count >> 1);
    } else {
        int mid = (wet_count >> 1) - 1;
        float v1 = quickselect_f32(wet_vals, wet_count, mid);
        float v2 = min_tail_f32(wet_vals, mid + 1, wet_count);
        cond = 0.5f * (v1 + v2);
    }

    *out_q90 = q90;
    *out_cond = cond;
    *out_nominal = (pop >= 50.0f) ? cond : 0.0f;
}
