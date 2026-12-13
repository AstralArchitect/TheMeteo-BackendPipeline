#include "mid_term_common.h"
#include "simd_internal.h"

#include <stddef.h>
#include <string.h>

static inline void swap_f32(float* a, float* b) {
    float t = *a;
    *a = *b;
    *b = t;
}

static float quickselect_f32(float* arr, int32_t left, int32_t right, int32_t k) {
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    float scratch_lt[136];
    float scratch_ge[136];
    while (right - left >= 8 && (right - left + 1) <= 128) {
        int32_t mid = left + ((right - left) >> 1);
        float pivot = arr[mid];
        arr[mid] = arr[right];
        arr[right] = pivot;

        __m256 vpivot = _mm256_set1_ps(pivot);
        int32_t n_lt = 0;
        int32_t n_ge = 0;
        int32_t i = left;
        for (; i + 8 <= right; i += 8) {
            __m256 v = _mm256_loadu_ps(arr + i);
            unsigned mask = (unsigned)_mm256_movemask_ps(_mm256_cmp_ps(v, vpivot, _CMP_LT_OQ));
            int32_t c_lt = __builtin_popcount(mask);
            _mm256_storeu_ps(scratch_lt + n_lt, tm_avx2_compress_ps(v, mask));
            _mm256_storeu_ps(scratch_ge + n_ge, tm_avx2_compress_ps(v, (~mask) & 0xFFu));
            n_lt += c_lt;
            n_ge += 8 - c_lt;
        }
        for (; i < right; ++i) {
            float v = arr[i];
            if (v < pivot) {
                scratch_lt[n_lt++] = v;
            } else {
                scratch_ge[n_ge++] = v;
            }
        }
        if (n_lt > 0) {
            memcpy(arr + left, scratch_lt, (size_t)n_lt * sizeof(float));
        }
        int32_t store = left + n_lt;
        arr[store] = pivot;
        if (n_ge > 0) {
            memcpy(arr + store + 1, scratch_ge, (size_t)n_ge * sizeof(float));
        }

        if (store == k) {
            return arr[k];
        }
        if (store < k) {
            left = store + 1;
        } else {
            right = store - 1;
        }
    }
#endif
    while (left < right) {
        int32_t mid = left + ((right - left) >> 1);
        if (arr[mid] < arr[left]) swap_f32(&arr[mid], &arr[left]);
        if (arr[right] < arr[left]) swap_f32(&arr[right], &arr[left]);
        if (arr[right] < arr[mid]) swap_f32(&arr[right], &arr[mid]);

        float pivot = arr[mid];
        int32_t i = left;
        int32_t j = right;
        while (i <= j) {
            while (arr[i] < pivot) i++;
            while (arr[j] > pivot) j--;
            if (i <= j) {
                swap_f32(&arr[i], &arr[j]);
                i++;
                j--;
            }
        }
        if (k <= j) {
            right = j;
        } else if (k >= i) {
            left = i;
        } else {
            return arr[k];
        }
    }
    return arr[k];
}

void tm_ens_percentiles_p10_p50_p90(
    float* vals,
    int32_t n,
    float* out_p10,
    float* out_p50,
    float* out_p90
) {
    if (!vals || n <= 0) {
        if (out_p10) *out_p10 = 0.0f;
        if (out_p50) *out_p50 = 0.0f;
        if (out_p90) *out_p90 = 0.0f;
        return;
    }
    if (n == 1) {
        float v = vals[0];
        if (out_p10) *out_p10 = v;
        if (out_p50) *out_p50 = v;
        if (out_p90) *out_p90 = v;
        return;
    }

    int32_t idx_p10 = (int32_t)(0.10f * (float)n);
    int32_t idx_p50 = n / 2;
    int32_t idx_p90 = (int32_t)(0.90f * (float)(n - 1));
    if (idx_p10 < 0) idx_p10 = 0;
    if (idx_p10 >= n) idx_p10 = n - 1;
    if (idx_p90 < idx_p50) idx_p90 = idx_p50;
    if (idx_p90 >= n) idx_p90 = n - 1;

    float p50 = quickselect_f32(vals, 0, n - 1, idx_p50);
    float p10 = (idx_p10 < idx_p50) ? quickselect_f32(vals, 0, idx_p50 - 1, idx_p10) : p50;
    float p90 = (idx_p90 > idx_p50) ? quickselect_f32(vals, idx_p50 + 1, n - 1, idx_p90) : p50;

    if (out_p10) *out_p10 = p10;
    if (out_p50) *out_p50 = p50;
    if (out_p90) *out_p90 = p90;
}

float tm_ens_median(float* vals, int32_t n) {
    if (!vals || n <= 0) {
        return 0.0f;
    }
    if (n == 1) {
        return vals[0];
    }
    return quickselect_f32(vals, 0, n - 1, n / 2);
}
