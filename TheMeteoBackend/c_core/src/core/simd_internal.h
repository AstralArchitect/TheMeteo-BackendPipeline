#ifndef THEMETEO_SIMD_INTERNAL_H
#define THEMETEO_SIMD_INTERNAL_H

#include <immintrin.h>
#include <stdint.h>

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)

/* ============================================================================
 *  Table de permutation 8-wide pour compression AVX2 (defined in stats_ens.c)
 * ============================================================================ */
extern const int32_t tm_avx2_compress_lut[256][8];

static inline __m256 tm_avx2_compress_ps(__m256 v, unsigned mask) {
    __m256i idx = _mm256_loadu_si256((const __m256i*)tm_avx2_compress_lut[mask & 0xFFu]);
    return _mm256_permutevar8x32_ps(v, idx);
}

/* ============================================================================
 *  Reductions horizontales & utilitaires AVX2
 * ============================================================================ */
static inline float tm_avx2_hmax_ps(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 m1 = _mm_max_ps(lo, hi);
    __m128 m2 = _mm_max_ps(m1, _mm_movehl_ps(m1, m1));
    __m128 m3 = _mm_max_ss(m2, _mm_shuffle_ps(m2, m2, 1));
    return _mm_cvtss_f32(m3);
}

static inline float tm_avx2_hmin_ps(__m256 v) {
    __m128 lo = _mm256_castps256_ps128(v);
    __m128 hi = _mm256_extractf128_ps(v, 1);
    __m128 m1 = _mm_min_ps(lo, hi);
    __m128 m2 = _mm_min_ps(m1, _mm_movehl_ps(m1, m1));
    __m128 m3 = _mm_min_ss(m2, _mm_shuffle_ps(m2, m2, 1));
    return _mm_cvtss_f32(m3);
}

static inline __m256 tm_avx2_clamp_ps(__m256 v, __m256 lo, __m256 hi) {
    return _mm256_min_ps(hi, _mm256_max_ps(lo, v));
}

/* ============================================================================
 *  Arrondis exacts (roundf = half away from zero) & conversions F16C/uint8
 * ============================================================================ */
static inline __m256 tm_avx2_round_half_away_ps(__m256 x) {
    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    const __m256 abs_mask = _mm256_castsi256_ps(_mm256_set1_epi32(0x7FFFFFFF));
    const __m256 half_m_ulp = _mm256_set1_ps(0x1.fffffep-2f);
    const __m256 limit = _mm256_set1_ps(8388608.0f);

    __m256 sgn = _mm256_and_ps(x, sign_mask);
    __m256 abs_x = _mm256_and_ps(x, abs_mask);
    __m256 adj = _mm256_add_ps(x, _mm256_or_ps(half_m_ulp, sgn));
    __m256 trunc_v = _mm256_round_ps(adj, _MM_FROUND_TO_ZERO | _MM_FROUND_NO_EXC);
    __m256 small_m = _mm256_cmp_ps(abs_x, limit, _CMP_LT_OQ);
    return _mm256_blendv_ps(x, trunc_v, small_m);
}

static inline __m256 tm_avx2_round_precip_ps(__m256 v) {
    __m256 gt2 = _mm256_cmp_ps(v, _mm256_set1_ps(2.0f), _CMP_GT_OQ);
    return _mm256_blendv_ps(v, tm_avx2_round_half_away_ps(v), gt2);
}

static inline __m128i tm_avx2_f32_to_f16_exact(__m256 v) {
    __m128i h = _mm256_cvtps_ph(v, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
    __m256 nan_m = _mm256_cmp_ps(v, v, _CMP_UNORD_Q);
    __m256i nan_i = _mm256_castps_si256(nan_m);
    __m128i nan_16 = _mm_packs_epi32(
        _mm256_castsi256_si128(nan_i),
        _mm256_extracti128_si256(nan_i, 1)
    );
    return _mm_blendv_epi8(h, _mm_set1_epi16(0x7E00), nan_16);
}

static inline __m256i tm_avx2_to_temp_i8_vec(__m256 v, __m256 scale) {
    __m256 r = tm_avx2_round_half_away_ps(_mm256_mul_ps(v, scale));
    __m256 nan_m = _mm256_cmp_ps(v, v, _CMP_UNORD_Q);
    __m256 cl = _mm256_min_ps(_mm256_set1_ps(127.0f), _mm256_max_ps(_mm256_set1_ps(-128.0f), r));
    __m256i iv = _mm256_and_si256(_mm256_cvttps_epi32(cl), _mm256_set1_epi32(0xFF));
    return _mm256_blendv_epi8(iv, _mm256_set1_epi32(128), _mm256_castps_si256(nan_m));
}

static inline __m256i tm_avx2_to_press_u8_vec(__m256 v) {
    __m256 r = tm_avx2_round_half_away_ps(_mm256_sub_ps(v, _mm256_set1_ps(850.0f)));
    __m256 nan_m = _mm256_cmp_ps(v, v, _CMP_UNORD_Q);
    __m256 cl = _mm256_min_ps(_mm256_set1_ps(255.0f), _mm256_max_ps(_mm256_setzero_ps(), r));
    __m256i iv = _mm256_cvttps_epi32(cl);
    return _mm256_blendv_epi8(iv, _mm256_setzero_si256(), _mm256_castps_si256(nan_m));
}

static inline __m256i tm_avx2_to_i8_vec(__m256 v) {
    __m256 bad_m = _mm256_cmp_ps(v, _mm256_setzero_ps(), _CMP_NGE_UQ);
    __m256 r = tm_avx2_round_half_away_ps(v);
    __m256 cl = _mm256_min_ps(_mm256_set1_ps(100.0f), _mm256_max_ps(_mm256_setzero_ps(), r));
    __m256i iv = _mm256_cvttps_epi32(cl);
    return _mm256_blendv_epi8(iv, _mm256_set1_epi32(255), _mm256_castps_si256(bad_m));
}

static inline uint64_t tm_avx2_pack_8xi32_to_u64(__m256i v) {
    __m256i p16 = _mm256_packus_epi32(v, _mm256_setzero_si256());
    p16 = _mm256_permute4x64_epi64(p16, 0xD8);
    __m128i p8 = _mm_packus_epi16(_mm256_castsi256_si128(p16), _mm_setzero_si128());
    return (uint64_t)_mm_cvtsi128_si64(p8);
}

/* ============================================================================
 *  Fonctions mathematiques vectorisees 8-wide (AVX2 + FMA)
 * ============================================================================ */
static inline __m256 tm_avx2_fast_expf(__m256 x) {
    x = tm_avx2_clamp_ps(x, _mm256_set1_ps(-87.0f), _mm256_set1_ps(88.0f));
    __m256 fx = _mm256_mul_ps(x, _mm256_set1_ps(1.44269504f));
    __m256 kf = _mm256_floor_ps(_mm256_add_ps(fx, _mm256_set1_ps(0.5f)));
    __m256i k = _mm256_cvttps_epi32(kf);
    __m256 r = _mm256_fnmadd_ps(kf, _mm256_set1_ps(0.69314718f), x);

    __m256 p = _mm256_fmadd_ps(r, _mm256_set1_ps(0.04166667f), _mm256_set1_ps(0.16666667f));
    p = _mm256_fmadd_ps(r, p, _mm256_set1_ps(0.5f));
    p = _mm256_fmadd_ps(r, p, _mm256_set1_ps(1.0f));
    p = _mm256_fmadd_ps(r, p, _mm256_set1_ps(1.0f));

    __m256i bits = _mm256_slli_epi32(_mm256_add_epi32(k, _mm256_set1_epi32(127)), 23);
    return _mm256_mul_ps(p, _mm256_castsi256_ps(bits));
}

static inline __m256 tm_avx2_fast_atan2f(__m256 y, __m256 x) {
    const __m256 abs_mask = _mm256_castsi256_ps(_mm256_set1_epi32(0x7FFFFFFF));
    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    const __m256 pi_half = _mm256_set1_ps(1.5707963267948966f);
    const __m256 pi_v = _mm256_set1_ps(3.1415926535897932f);

    __m256 ax = _mm256_and_ps(x, abs_mask);
    __m256 ay = _mm256_and_ps(y, abs_mask);
    __m256 mn = _mm256_min_ps(ax, ay);
    __m256 mx = _mm256_max_ps(ax, ay);
    __m256 mx_zero = _mm256_cmp_ps(mx, _mm256_setzero_ps(), _CMP_EQ_OQ);
    __m256 mx_safe = _mm256_blendv_ps(mx, _mm256_set1_ps(1.0f), mx_zero);

    __m256 z = _mm256_div_ps(mn, mx_safe);
    __m256 z2 = _mm256_mul_ps(z, z);

    __m256 poly = _mm256_fmadd_ps(z2, _mm256_set1_ps(0.0208351f), _mm256_set1_ps(-0.0851330f));
    poly = _mm256_fmadd_ps(z2, poly, _mm256_set1_ps(0.1801410f));
    poly = _mm256_fmadd_ps(z2, poly, _mm256_set1_ps(-0.3302995f));
    poly = _mm256_fmadd_ps(z2, poly, _mm256_set1_ps(0.9998660f));
    __m256 r = _mm256_mul_ps(z, poly);

    __m256 ay_gt_ax = _mm256_cmp_ps(ay, ax, _CMP_GT_OQ);
    r = _mm256_blendv_ps(r, _mm256_sub_ps(pi_half, r), ay_gt_ax);

    __m256 x_neg = _mm256_cmp_ps(x, _mm256_setzero_ps(), _CMP_LT_OQ);
    r = _mm256_blendv_ps(r, _mm256_sub_ps(pi_v, r), x_neg);

    __m256 y_sgn = _mm256_and_ps(y, sign_mask);
    r = _mm256_xor_ps(r, y_sgn);
    return _mm256_andnot_ps(mx_zero, r);
}

static inline void tm_avx2_fast_sincosf(__m256 x, __m256* out_s, __m256* out_c) {
    const __m256 abs_mask = _mm256_castsi256_ps(_mm256_set1_epi32(0x7FFFFFFF));
    const __m256 sign_mask = _mm256_set1_ps(-0.0f);
    const __m256 two_over_pi = _mm256_set1_ps(0.6366197723675814f);
    const __m256 dp1 = _mm256_set1_ps(-1.5703125f);
    const __m256 dp2 = _mm256_set1_ps(-4.837512969970703125e-4f);
    const __m256 dp3 = _mm256_set1_ps(-7.549789948768648e-8f);

    __m256 x_abs = _mm256_and_ps(x, abs_mask);
    __m256 x_sgn = _mm256_and_ps(x, sign_mask);

    __m256 n_f = _mm256_round_ps(_mm256_mul_ps(x_abs, two_over_pi), _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
    __m256i n_i = _mm256_cvtps_epi32(n_f);

    __m256 y = _mm256_fmadd_ps(n_f, dp1, x_abs);
    y = _mm256_fmadd_ps(n_f, dp2, y);
    y = _mm256_fmadd_ps(n_f, dp3, y);

    __m256 y2 = _mm256_mul_ps(y, y);

    /* Minimax sin(y)/y on [-pi/4, pi/4] */
    __m256 s = _mm256_fmadd_ps(y2, _mm256_set1_ps(-1.9515295891e-4f), _mm256_set1_ps(8.3321608736e-3f));
    s = _mm256_fmadd_ps(y2, s, _mm256_set1_ps(-1.6666654611e-1f));
    s = _mm256_fmadd_ps(_mm256_mul_ps(s, y2), y, y);

    /* Minimax cos(y) on [-pi/4, pi/4] */
    __m256 c = _mm256_fmadd_ps(y2, _mm256_set1_ps(2.4433157118e-5f), _mm256_set1_ps(-1.3887316255e-3f));
    c = _mm256_fmadd_ps(y2, c, _mm256_set1_ps(4.1666645683e-2f));
    c = _mm256_fmadd_ps(_mm256_mul_ps(c, y2), y2, _mm256_fmadd_ps(y2, _mm256_set1_ps(-0.5f), _mm256_set1_ps(1.0f)));

    __m256i one = _mm256_set1_epi32(1);
    __m256i two = _mm256_set1_epi32(2);
    __m256 swap_mask = _mm256_castsi256_ps(_mm256_cmpeq_epi32(_mm256_and_si256(n_i, one), one));

    __m256 sin_u = _mm256_blendv_ps(s, c, swap_mask);
    __m256 cos_u = _mm256_blendv_ps(c, s, swap_mask);

    __m256i sin_neg = _mm256_slli_epi32(_mm256_and_si256(n_i, two), 30);
    __m256i cos_neg = _mm256_slli_epi32(_mm256_and_si256(_mm256_add_epi32(n_i, one), two), 30);

    *out_s = _mm256_xor_ps(_mm256_xor_ps(sin_u, _mm256_castsi256_ps(sin_neg)), x_sgn);
    *out_c = _mm256_xor_ps(cos_u, _mm256_castsi256_ps(cos_neg));
}

static inline __m256 tm_avx2_calc_rh_magnus(__m256 t_c, __m256 td_c) {
    const __m256 c243_5 = _mm256_set1_ps(243.5f);
    __m256 term_td = _mm256_div_ps(td_c, _mm256_add_ps(td_c, c243_5));
    __m256 term_t = _mm256_div_ps(t_c, _mm256_add_ps(t_c, c243_5));
    __m256 factor = _mm256_mul_ps(_mm256_set1_ps(17.67f), _mm256_sub_ps(term_td, term_t));
    __m256 rh = _mm256_mul_ps(_mm256_set1_ps(100.0f), tm_avx2_fast_expf(factor));
    return tm_avx2_clamp_ps(rh, _mm256_setzero_ps(), _mm256_set1_ps(100.0f));
}

static inline __m256 tm_avx2_calc_apparent_temp(__m256 t_c, __m256 rh_pct, __m256 ws_ms) {
    __m256 arg = _mm256_div_ps(
        _mm256_mul_ps(_mm256_set1_ps(17.27f), t_c),
        _mm256_add_ps(_mm256_set1_ps(237.7f), t_c)
    );
    __m256 e_hpa = _mm256_mul_ps(_mm256_mul_ps(rh_pct, _mm256_set1_ps(0.06105f)), tm_avx2_fast_expf(arg));
    __m256 res = _mm256_fmadd_ps(_mm256_set1_ps(0.33f), e_hpa, t_c);
    res = _mm256_fnmadd_ps(_mm256_set1_ps(0.70f), ws_ms, res);
    return _mm256_sub_ps(res, _mm256_set1_ps(4.00f));
}

static inline void tm_avx2_calc_wind(__m256 u, __m256 v, __m256* out_ws, __m256* out_wd) {
    const __m256 rad_to_deg = _mm256_set1_ps(57.29577951308232f);
    const __m256 v360 = _mm256_set1_ps(360.0f);
    *out_ws = _mm256_sqrt_ps(_mm256_fmadd_ps(u, u, _mm256_mul_ps(v, v)));
    __m256 neg_u = _mm256_sub_ps(_mm256_setzero_ps(), u);
    __m256 neg_v = _mm256_sub_ps(_mm256_setzero_ps(), v);
    __m256 wd = _mm256_mul_ps(tm_avx2_fast_atan2f(neg_u, neg_v), rad_to_deg);
    __m256 neg_m = _mm256_cmp_ps(wd, _mm256_setzero_ps(), _CMP_LT_OQ);
    *out_wd = _mm256_blendv_ps(wd, _mm256_add_ps(wd, v360), neg_m);
}

static inline __m256 tm_avx2_wrap_360_ps(__m256 x) {
    const __m256 v360 = _mm256_set1_ps(360.0f);
    const __m256 inv360 = _mm256_set1_ps(1.0f / 360.0f);
    __m256 q = _mm256_floor_ps(_mm256_mul_ps(x, inv360));
    __m256 r = _mm256_fnmadd_ps(q, v360, x);
    __m256 ge360 = _mm256_cmp_ps(r, v360, _CMP_GE_OQ);
    r = _mm256_blendv_ps(r, _mm256_sub_ps(r, v360), ge360);
    __m256 lt0 = _mm256_cmp_ps(r, _mm256_setzero_ps(), _CMP_LT_OQ);
    r = _mm256_blendv_ps(r, _mm256_add_ps(r, v360), lt0);
    return r;
}

static inline __m256 tm_avx2_lerp_angle_deg(__m256 a_deg, __m256 b_deg, __m256 w) {
    __m256 diff_raw = _mm256_add_ps(_mm256_sub_ps(b_deg, a_deg), _mm256_set1_ps(540.0f));
    __m256 diff = _mm256_sub_ps(tm_avx2_wrap_360_ps(diff_raw), _mm256_set1_ps(180.0f));
    return tm_avx2_wrap_360_ps(_mm256_fmadd_ps(w, diff, a_deg));
}

/* ============================================================================
 *  Batcher Odd-Even Merge Sort 8-wide (trie 8 colonnes simultanement)
 * ============================================================================ */
static inline void tm_avx2_sort_8wide(__m256* a, int32_t n) {
    if (n <= 1) return;
    for (int32_t p = 1; p < n; p <<= 1) {
        for (int32_t k = p; k >= 1; k >>= 1) {
            int32_t j_start = k % p;
            int32_t j_step = 2 * k;
            int32_t p2 = 2 * p;
            for (int32_t j = j_start; j < n - k; j += j_step) {
                int32_t i_lim = (k < n - j - k) ? k : (n - j - k);
                for (int32_t i = 0; i < i_lim; ++i) {
                    int32_t idx0 = i + j;
                    int32_t idx1 = idx0 + k;
                    if ((idx0 / p2) == (idx1 / p2)) {
                        __m256 va = a[idx0];
                        __m256 vb = a[idx1];
                        a[idx0] = _mm256_min_ps(va, vb);
                        a[idx1] = _mm256_max_ps(va, vb);
                    }
                }
            }
        }
    }
}

/* ============================================================================
 *  Classificateurs WMO vectorises 8-wide (AVX2)
 * ============================================================================ */
static inline __m256i tm_avx2_wmo_mid_ifs(
    __m256 pop,
    __m256 tp3h,
    __m256 sf3h,
    __m256 temp_c,
    __m256 tcc_pct
) {
    #define CMP_GE(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_GE_OQ))
    #define CMP_GT(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_GT_OQ))
    #define CMP_LE(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_LE_OQ))
    #define CMP_LT(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_LT_OQ))
    #define BLEND_I(a, b, m) _mm256_blendv_epi8((a), (b), (m))

    /* Dry code */
    __m256i dry = _mm256_set1_epi32(3);
    dry = BLEND_I(dry, _mm256_set1_epi32(2), CMP_LT(tcc_pct, 75.0f));
    dry = BLEND_I(dry, _mm256_set1_epi32(1), CMP_LT(tcc_pct, 35.0f));
    dry = BLEND_I(dry, _mm256_set1_epi32(0), CMP_LT(tcc_pct, 15.0f));

    /* Liquid rain */
    __m256i is_heavy = CMP_GE(tp3h, 2.0f);
    __m256i is_strat = _mm256_andnot_si256(is_heavy, CMP_GE(tcc_pct, 75.0f));
    __m256i strat = _mm256_set1_epi32(65);
    strat = BLEND_I(strat, _mm256_set1_epi32(63), CMP_LT(tp3h, 8.0f));
    strat = BLEND_I(strat, _mm256_set1_epi32(61), CMP_LT(tp3h, 2.5f));
    strat = BLEND_I(strat, _mm256_set1_epi32(51), CMP_LT(tp3h, 0.4f));
    __m256i conv = BLEND_I(_mm256_set1_epi32(80), _mm256_set1_epi32(81), is_heavy);
    __m256i wet = BLEND_I(conv, strat, is_strat);

    /* Mix */
    __m256i is_mix = _mm256_and_si256(
        _mm256_and_si256(CMP_GT(temp_c, 0.5f), CMP_LE(temp_c, 2.5f)),
        CMP_GT(sf3h, 0.05f)
    );
    __m256i mix_c = BLEND_I(_mm256_set1_epi32(69), _mm256_set1_epi32(68), CMP_LT(tp3h, 3.0f));
    wet = BLEND_I(wet, mix_c, is_mix);

    /* Snow */
    __m256i is_snow = _mm256_or_si256(
        _mm256_and_si256(CMP_LE(temp_c, 0.5f), CMP_GE(sf3h, 0.1f)),
        _mm256_and_si256(CMP_LE(temp_c, 1.0f), CMP_GT(sf3h, 0.0f))
    );
    __m256i is_snow_sh = _mm256_or_si256(CMP_LT(tp3h, 1.0f), CMP_LT(tcc_pct, 75.0f));
    __m256i snow_strat = _mm256_set1_epi32(75);
    snow_strat = BLEND_I(snow_strat, _mm256_set1_epi32(73), CMP_LT(tp3h, 8.0f));
    snow_strat = BLEND_I(snow_strat, _mm256_set1_epi32(71), CMP_LT(tp3h, 3.0f));
    __m256i snow_sh = BLEND_I(_mm256_set1_epi32(86), _mm256_set1_epi32(85), CMP_LT(tp3h, 3.0f));
    __m256i snow_c = BLEND_I(snow_strat, snow_sh, is_snow_sh);
    wet = BLEND_I(wet, snow_c, is_snow);

    __m256i is_precip = _mm256_or_si256(CMP_GE(pop, 45.0f), CMP_GE(tp3h, 0.1f));
    return BLEND_I(dry, wet, is_precip);

    #undef CMP_GE
    #undef CMP_GT
    #undef CMP_LE
    #undef CMP_LT
    #undef BLEND_I
}

static inline __m256 tm_avx2_mid_snap_snow(__m256 tp, __m256 sf, __m256 t_med, __m256 t_p90) {
    const __m256 v_zero = _mm256_setzero_ps();
    sf = tm_avx2_clamp_ps(sf, v_zero, _mm256_max_ps(v_zero, tp));

    __m256 cold_all = _mm256_or_ps(
        _mm256_cmp_ps(t_p90, _mm256_set1_ps(-1.0f), _CMP_LE_OQ),
        _mm256_cmp_ps(t_med, _mm256_set1_ps(-2.0f), _CMP_LE_OQ)
    );
    __m256 near_zero_snap = _mm256_and_ps(
        _mm256_cmp_ps(t_med, _mm256_set1_ps(0.5f), _CMP_LE_OQ),
        _mm256_cmp_ps(sf, _mm256_mul_ps(tp, _mm256_set1_ps(0.80f)), _CMP_GE_OQ)
    );
    __m256 tiny_resid = _mm256_and_ps(
        _mm256_cmp_ps(_mm256_sub_ps(tp, sf), _mm256_set1_ps(0.05f), _CMP_LT_OQ),
        _mm256_cmp_ps(sf, _mm256_mul_ps(tp, _mm256_set1_ps(0.50f)), _CMP_GT_OQ)
    );
    __m256 snap_to_tp = _mm256_or_ps(_mm256_or_ps(cold_all, near_zero_snap), tiny_resid);
    sf = _mm256_blendv_ps(sf, tp, snap_to_tp);

    __m256 warm_trace = _mm256_and_ps(
        _mm256_cmp_ps(sf, _mm256_set1_ps(0.05f), _CMP_LT_OQ),
        _mm256_cmp_ps(t_med, _mm256_set1_ps(2.5f), _CMP_GT_OQ)
    );
    sf = _mm256_blendv_ps(sf, v_zero, warm_trace);

    __m256 tp_le_zero = _mm256_cmp_ps(tp, v_zero, _CMP_LE_OQ);
    return _mm256_blendv_ps(sf, v_zero, tp_le_zero);
}

static inline __m256i tm_avx2_wmo_short_ifs(
    __m256 temp_c,
    __m256 rh_pct,
    __m256 ws,
    __m256 gust,
    __m256 total_precip,
    __m256 snow_precip,
    __m256 tcc,
    __m256 lcc,
    __m256 mcc,
    __m256 hcc,
    int has_cloud_layers,
    __m256 cape,
    __m256 w700,
    __m256 t850,
    __m256 t500
) {
    #define CMP_GE(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_GE_OQ))
    #define CMP_GT(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_GT_OQ))
    #define CMP_LE(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_LE_OQ))
    #define CMP_LT(a, b) _mm256_castps_si256(_mm256_cmp_ps((a), _mm256_set1_ps(b), _CMP_LT_OQ))
    #define BLEND_I(a, b, m) _mm256_blendv_epi8((a), (b), (m))

    __m256 dt_850_500 = _mm256_sub_ps(t850, t500);
    __m256i has_dyn_up = CMP_LE(w700, -0.3f);
    __m256i is_conv = _mm256_or_si256(
        _mm256_or_si256(CMP_GT(_mm256_sub_ps(gust, ws), 6.0f), CMP_GT(gust, 16.0f)),
        _mm256_or_si256(CMP_GE(cape, 300.0f), has_dyn_up)
    );

    /* Dry classification */
    __m256i dry = _mm256_set1_epi32(3);
    dry = BLEND_I(dry, _mm256_set1_epi32(2), CMP_LT(tcc, 75.0f));
    dry = BLEND_I(dry, _mm256_set1_epi32(1), CMP_LT(tcc, 35.0f));
    dry = BLEND_I(dry, _mm256_set1_epi32(0), CMP_LT(tcc, 15.0f));
    if (has_cloud_layers) {
        __m256i veil = _mm256_and_si256(
            CMP_GE(hcc, 50.0f),
            _mm256_and_si256(CMP_LT(lcc, 25.0f), CMP_LT(mcc, 30.0f))
        );
        dry = BLEND_I(dry, _mm256_set1_epi32(4), veil);
    }
    __m256i fog_m = _mm256_and_si256(CMP_GE(rh_pct, 95.0f), CMP_LE(ws, 2.5f));
    __m256i fog_c = BLEND_I(_mm256_set1_epi32(45), _mm256_set1_epi32(48), CMP_LE(temp_c, 0.0f));
    dry = BLEND_I(dry, fog_c, fog_m);

    /* Liquid rain */
    __m256i rain_st = BLEND_I(_mm256_set1_epi32(65), _mm256_set1_epi32(63), CMP_LT(total_precip, 6.0f));
    rain_st = BLEND_I(rain_st, _mm256_set1_epi32(61), CMP_LT(total_precip, 2.0f));
    __m256i rain_cv = BLEND_I(_mm256_set1_epi32(82), _mm256_set1_epi32(81), CMP_LT(total_precip, 6.0f));
    rain_cv = BLEND_I(rain_cv, _mm256_set1_epi32(80), CMP_LT(total_precip, 2.0f));
    __m256i wet = BLEND_I(rain_st, rain_cv, is_conv);
    __m256i drizzle_m = _mm256_andnot_si256(is_conv, CMP_LE(total_precip, 0.30f));
    wet = BLEND_I(wet, _mm256_set1_epi32(51), drizzle_m);

    /* Freezing rain */
    __m256i fz_c = BLEND_I(_mm256_set1_epi32(67), _mm256_set1_epi32(66), CMP_LT(total_precip, 2.5f));
    wet = BLEND_I(wet, fz_c, CMP_LE(temp_c, 0.0f));

    /* Mix */
    __m256i is_mix = _mm256_and_si256(
        _mm256_and_si256(CMP_GT(temp_c, 0.5f), CMP_LE(temp_c, 2.5f)),
        CMP_GT(snow_precip, 0.05f)
    );
    __m256i mix_st = BLEND_I(_mm256_set1_epi32(69), _mm256_set1_epi32(68), CMP_LT(total_precip, 2.0f));
    __m256i mix_c = BLEND_I(mix_st, _mm256_set1_epi32(83), is_conv);
    wet = BLEND_I(wet, mix_c, is_mix);

    /* Snow */
    __m256 denom = _mm256_max_ps(total_precip, _mm256_set1_ps(0.01f));
    __m256 snow_ratio = _mm256_div_ps(snow_precip, denom);
    __m256i is_snow = _mm256_or_si256(
        CMP_GT(snow_ratio, 0.50f),
        _mm256_and_si256(CMP_LE(temp_c, 0.5f), CMP_GT(snow_precip, 0.0f))
    );
    __m256i snow_st = BLEND_I(_mm256_set1_epi32(75), _mm256_set1_epi32(73), CMP_LT(total_precip, 3.0f));
    snow_st = BLEND_I(snow_st, _mm256_set1_epi32(71), CMP_LT(total_precip, 1.0f));
    __m256i snow_cv = BLEND_I(_mm256_set1_epi32(86), _mm256_set1_epi32(85), CMP_LT(total_precip, 1.0f));
    __m256i snow_c = BLEND_I(snow_st, snow_cv, is_conv);
    wet = BLEND_I(wet, snow_c, is_snow);

    /* Storm */
    __m256i storm_trig = _mm256_or_si256(
        CMP_GE(cape, 800.0f),
        _mm256_and_si256(CMP_GE(cape, 400.0f), has_dyn_up)
    );
    __m256i is_storm = _mm256_and_si256(
        _mm256_and_si256(storm_trig, CMP_GE(total_precip, 0.5f)),
        is_conv
    );
    __m256i is_hail = _mm256_or_si256(
        _mm256_and_si256(CMP_LE(temp_c, 3.0f), CMP_GT(snow_precip, 0.1f)),
        _mm256_and_si256(
            _mm256_and_si256(CMP_GE(cape, 1200.0f), CMP_LE(w700, -0.4f)),
            _mm256_and_si256(CMP_GE(dt_850_500, 28.0f), CMP_LE(temp_c, 6.0f))
        )
    );
    __m256i is_severe = _mm256_or_si256(
        _mm256_or_si256(CMP_GE(total_precip, 5.0f), CMP_GE(gust, 25.0f)),
        _mm256_or_si256(
            CMP_GE(cape, 1800.0f),
            _mm256_or_si256(
                _mm256_and_si256(CMP_LE(w700, -0.4f), CMP_GE(cape, 1000.0f)),
                _mm256_and_si256(
                    _mm256_and_si256(CMP_GE(dt_850_500, 28.0f), CMP_LE(w700, -0.2f)),
                    CMP_GE(total_precip, 3.0f)
                )
            )
        )
    );
    __m256i storm_c = BLEND_I(_mm256_set1_epi32(95), _mm256_set1_epi32(99), is_severe);
    storm_c = BLEND_I(storm_c, _mm256_set1_epi32(96), is_hail);
    wet = BLEND_I(wet, storm_c, is_storm);

    return BLEND_I(dry, wet, CMP_GE(total_precip, 0.05f));

    #undef CMP_GE
    #undef CMP_GT
    #undef CMP_LE
    #undef CMP_LT
    #undef BLEND_I
}

#endif /* __AVX2__ && __FMA__ && __F16C__ */

#endif /* THEMETEO_SIMD_INTERNAL_H */
