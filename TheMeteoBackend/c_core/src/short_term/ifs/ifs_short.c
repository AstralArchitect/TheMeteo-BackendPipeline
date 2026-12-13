#include "ifs_short_internal.h"
#include "short_term_common.h"
#include "themeteo_physics.h"
#include "themeteo_stats.h"
#include "themeteo_wmo.h"
#include "simd_internal.h"

#include <immintrin.h>
#include <math.h>
#include <omp.h>
#include <stdio.h>
#include <string.h>

static int validate_required_params(
    const TmContext* ctx,
    int32_t step_hours,
    int has_enfo,
    const TmIfsShortFlags* f,
    TmStepStats* stats
) {
    const char* missing = NULL;
    if (!f->has_2t) missing = "2t";
    else if (!f->has_2d) missing = "2d";
    else if (!f->has_10u) missing = "10u";
    else if (!f->has_10v) missing = "10v";
    else if (!f->has_msl) missing = "msl";
    else if (!f->has_tcc) missing = "tcc";
    else if (!f->has_mucape) missing = "mucape";
    else if (!f->has_t850) missing = "t@850";
    else if (!f->has_t500) missing = "t@500";
    else if (!f->has_w700) missing = "w@700";
    else if (step_hours > 0) {
        if (!f->has_tp_det) missing = "tp";
        else if (!f->has_sf_det) missing = "sf";
        else if (!f->has_gust) missing = "10fg";
        else if (has_enfo && f->ens_members_found < ctx->max_ens_members) {
            snprintf(stats->missing_param, sizeof(stats->missing_param),
                     "enfo.tp (%d/%d membres)", f->ens_members_found, ctx->max_ens_members);
            return TM_ERR_MISSING_PARAM;
        }
    }

    if (missing) {
        snprintf(stats->missing_param, sizeof(stats->missing_param), "%s", missing);
        return TM_ERR_MISSING_PARAM;
    }
    return TM_OK;
}

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
static inline __m256 load_8_f32_masked(const float* src, const int32_t* active_idx, int32_t out_i) {
    if (!active_idx) {
        return _mm256_loadu_ps(src + out_i);
    }
    int32_t g0 = active_idx[out_i];
    if (active_idx[out_i + 7] - g0 == 7) {
        return _mm256_loadu_ps(src + g0);
    }
    __m256i idx = _mm256_loadu_si256((const __m256i*)(active_idx + out_i));
    return _mm256_i32gather_ps(src, idx, 4);
}

static inline __m256 decumulate_8_ps(__m256 curr_v, __m256 prev_v, int has_prev, float dt_hours) {
    if (dt_hours <= 0.0f) {
        return _mm256_setzero_ps();
    }
    __m256 p = has_prev ? prev_v : _mm256_setzero_ps();
    __m256 inv_dt_1000 = _mm256_set1_ps(1000.0f / dt_hours);
    __m256 delta = _mm256_mul_ps(_mm256_sub_ps(curr_v, p), inv_dt_1000);
    return _mm256_max_ps(_mm256_setzero_ps(), delta);
}
#endif

int tm_ifs_short_parse_step(
    TmContext* ctx,
    int32_t step_hours,
    float dt_hours,
    const uint8_t* oper_buf,
    size_t oper_len,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmShortTermPoint* out_points,
    int32_t out_capacity,
    TmStepStats* out_stats
) {
    if (!ctx || !oper_buf || oper_len == 0 || !out_points || out_capacity <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    TmStepStats local_stats;
    memset(&local_stats, 0, sizeof(local_stats));
    double t_total_start = omp_get_wtime();

    TmIfsShortFlags flags;
    int rc = tm_ifs_short_decode_grib(
        ctx, step_hours, oper_buf, oper_len, enfo_buf, enfo_len, &flags, &local_stats
    );
    if (rc != TM_OK) {
        if (out_stats) {
            *out_stats = local_stats;
        }
        return rc;
    }

    const int has_enfo = (step_hours > 0 && enfo_buf != NULL && enfo_len > 0);
    rc = validate_required_params(ctx, step_hours, has_enfo, &flags, &local_stats);
    if (rc != TM_OK) {
        if (out_stats) {
            *out_stats = local_stats;
        }
        return rc;
    }

    const int32_t n_pts = ctx->n_points;
    const int32_t n_lon = ctx->n_lon;
    const int32_t n_active = (ctx->active_indices && ctx->n_active > 0) ? ctx->n_active : n_pts;
    if (out_capacity < n_active) {
        if (out_stats) {
            *out_stats = local_stats;
        }
        return TM_ERR_GRID_MISMATCH;
    }

    double t_comp_start = omp_get_wtime();

    const float tcc_scale = tm_short_detect_cloud_scale(ctx->tcc, n_pts);
    const int has_cloud_layers = (flags.has_lcc && flags.has_mcc && flags.has_hcc);
    const float cloud_layers_scale = has_cloud_layers ? tm_short_detect_cloud_scale(ctx->hcc, n_pts) : 1.0f;

    const int has_prev_step = ctx->has_prev_step;
    const int has_prev_ens = ctx->has_prev_ens;
    const int n_ens = has_enfo ? ctx->max_ens_members : 0;
    const int total_ens_members = 1 + n_ens;
    const int32_t* active_idx = (ctx->active_indices && ctx->n_active > 0) ? ctx->active_indices : NULL;
    const float nan_f = NAN;

    TmShortStatsAccum global_acc;
    tm_short_stats_init(&global_acc);

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    enum { SUBTILE = 256 };
    const __m256 v_k2c = _mm256_set1_ps(273.15f);
    const __m256 v_001 = _mm256_set1_ps(0.01f);
    const __m256 v_0 = _mm256_setzero_ps();
    const __m256 v_100 = _mm256_set1_ps(100.0f);
    const __m256 v_tcc_scale = _mm256_set1_ps(tcc_scale);
    const __m256 v_cld_scale = _mm256_set1_ps(cloud_layers_scale);
    const __m256 v_nan = _mm256_set1_ps(nan_f);
    const __m256 v_rain_thresh = _mm256_set1_ps(0.02f);
    const __m256 v_pop_15 = _mm256_set1_ps(15.0f);
    const __m256 v_pop_scale = _mm256_set1_ps(100.0f / (float)total_ens_members);

    #pragma omp parallel
    {
        __attribute__((aligned(32))) float tile_tp[64][SUBTILE];
        TmShortStatsAccum local_acc;
        tm_short_stats_init(&local_acc);
        __m256 v_t_min = _mm256_set1_ps(1e9f);
        __m256 v_t_max = _mm256_set1_ps(-1e9f);
        __m256 v_pop_max = _mm256_setzero_ps();
        __m256 v_q90_max = _mm256_setzero_ps();

        #pragma omp for schedule(dynamic, 1)
        for (int32_t tile_start = 0; tile_start < n_active; tile_start += SUBTILE) {
            int32_t tile_end = tile_start + SUBTILE;
            if (tile_end > n_active) {
                tile_end = n_active;
            }
            int32_t tile_len = tile_end - tile_start;
            int32_t vec_len = tile_len & ~7;

            /* 1. Decumulation vectorisee */
            if (step_hours > 0) {
                int32_t k = 0;
                for (; k < vec_len; k += 8) {
                    int32_t out_i = tile_start + k;
                    __m256 curr_det = load_8_f32_masked(ctx->tp_det, active_idx, out_i);
                    __m256 prev_det = has_prev_step ? load_8_f32_masked(ctx->prev_tp_det, active_idx, out_i) : v_0;
                    __m256 rate_det = decumulate_8_ps(curr_det, prev_det, has_prev_step, dt_hours);
                    _mm256_store_ps(&tile_tp[0][k], rate_det);
                    if (!active_idx) {
                        _mm256_storeu_ps(ctx->prev_tp_det + out_i, curr_det);
                    } else if (active_idx[out_i + 7] - active_idx[out_i] == 7) {
                        _mm256_storeu_ps(ctx->prev_tp_det + active_idx[out_i], curr_det);
                    } else {
                        float tmp_c[8];
                        _mm256_storeu_ps(tmp_c, curr_det);
                        for (int j = 0; j < 8; ++j) ctx->prev_tp_det[active_idx[out_i + j]] = tmp_c[j];
                    }
                }
                for (; k < tile_len; ++k) {
                    int32_t g = active_idx ? active_idx[tile_start + k] : (tile_start + k);
                    float curr_det = ctx->tp_det[g];
                    tile_tp[0][k] = tm_decumulate_mm_per_h(curr_det, ctx->prev_tp_det[g], has_prev_step, dt_hours);
                    ctx->prev_tp_det[g] = curr_det;
                }

                if (has_enfo) {
                    for (int m = 0; m < n_ens; ++m) {
                        const float* ens_src = ctx->tp_ens + (size_t)m * (size_t)n_pts;
                        uint16_t* ens_prev = ctx->prev_tp_ens + (size_t)m * (size_t)n_pts;
                        int32_t km = 0;
                        for (; km < vec_len; km += 8) {
                            int32_t out_i = tile_start + km;
                            __m256 curr_m = load_8_f32_masked(ens_src, active_idx, out_i);
                            __m256 prev_m = v_0;
                            int is_contig = (!active_idx) || (active_idx[out_i + 7] - active_idx[out_i] == 7);
                            int32_t base_g = active_idx ? active_idx[out_i] : out_i;
                            if (has_prev_ens) {
                                __m128i h_prev;
                                if (is_contig) {
                                    h_prev = _mm_loadu_si128((const __m128i*)(ens_prev + base_g));
                                } else {
                                    uint16_t tmp_h[8];
                                    for (int j = 0; j < 8; ++j) tmp_h[j] = ens_prev[active_idx[out_i + j]];
                                    h_prev = _mm_loadu_si128((const __m128i*)tmp_h);
                                }
                                prev_m = _mm256_cvtph_ps(h_prev);
                            }
                            __m256 rate_m = decumulate_8_ps(curr_m, prev_m, has_prev_ens, dt_hours);
                            _mm256_store_ps(&tile_tp[1 + m][km], rate_m);

                            __m128i h_curr = _mm256_cvtps_ph(curr_m, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
                            if (is_contig) {
                                _mm_storeu_si128((__m128i*)(ens_prev + base_g), h_curr);
                            } else {
                                uint16_t tmp_h[8];
                                _mm_storeu_si128((__m128i*)tmp_h, h_curr);
                                for (int j = 0; j < 8; ++j) ens_prev[active_idx[out_i + j]] = tmp_h[j];
                            }
                        }
                        for (; km < tile_len; ++km) {
                            int32_t g = active_idx ? active_idx[tile_start + km] : (tile_start + km);
                            float curr_m = ens_src[g];
                            float prev_m = has_prev_ens ? _cvtsh_ss(ens_prev[g]) : 0.0f;
                            tile_tp[1 + m][km] = tm_decumulate_mm_per_h(curr_m, prev_m, has_prev_ens, dt_hours);
                            ens_prev[g] = _cvtss_sh(curr_m, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
                        }
                    }
                }
            }

            /* 2. Physique + Stats Ensemble + WMO en AVX256 par blocs de 8 */
            int32_t k = 0;
            for (; k < vec_len; k += 8) {
                int32_t out_i = tile_start + k;

                __m256 t_c = _mm256_sub_ps(load_8_f32_masked(ctx->t2m, active_idx, out_i), v_k2c);
                __m256 td_c = _mm256_sub_ps(load_8_f32_masked(ctx->d2m, active_idx, out_i), v_k2c);
                __m256 rh = tm_avx2_calc_rh_magnus(t_c, td_c);

                __m256 u = load_8_f32_masked(ctx->u10, active_idx, out_i);
                __m256 v = load_8_f32_masked(ctx->v10, active_idx, out_i);
                __m256 ws, wd;
                tm_avx2_calc_wind(u, v, &ws, &wd);
                __m256 app_t = tm_avx2_calc_apparent_temp(t_c, rh, ws);
                __m256 press_hpa = _mm256_mul_ps(load_8_f32_masked(ctx->msl, active_idx, out_i), v_001);

                __m256 gust = (step_hours > 0) ? load_8_f32_masked(ctx->gust, active_idx, out_i) : ws;
                gust = _mm256_max_ps(ws, gust);

                __m256 tcc_pct = tm_avx2_clamp_ps(_mm256_mul_ps(load_8_f32_masked(ctx->tcc, active_idx, out_i), v_tcc_scale), v_0, v_100);
                __m256 lcc_pct = has_cloud_layers ? tm_avx2_clamp_ps(_mm256_mul_ps(load_8_f32_masked(ctx->lcc, active_idx, out_i), v_cld_scale), v_0, v_100) : v_nan;
                __m256 mcc_pct = has_cloud_layers ? tm_avx2_clamp_ps(_mm256_mul_ps(load_8_f32_masked(ctx->mcc, active_idx, out_i), v_cld_scale), v_0, v_100) : v_nan;
                __m256 hcc_pct = has_cloud_layers ? tm_avx2_clamp_ps(_mm256_mul_ps(load_8_f32_masked(ctx->hcc, active_idx, out_i), v_cld_scale), v_0, v_100) : v_nan;

                __m256 cape = _mm256_max_ps(v_0, load_8_f32_masked(ctx->mucape, active_idx, out_i));
                __m256 t850_c = _mm256_sub_ps(load_8_f32_masked(ctx->t850, active_idx, out_i), v_k2c);
                __m256 t500_c = _mm256_sub_ps(load_8_f32_masked(ctx->t500, active_idx, out_i), v_k2c);
                __m256 w700 = load_8_f32_masked(ctx->w700, active_idx, out_i);

                __m256 pop_v = v_0, q90_v = v_0, cond_v = v_0, nom_v = v_0, snow_v = v_0;

                if (step_hours > 0) {
                    __m256 curr_sf = load_8_f32_masked(ctx->sf_det, active_idx, out_i);
                    __m256 prev_sf = has_prev_step ? load_8_f32_masked(ctx->prev_sf_det, active_idx, out_i) : v_0;
                    snow_v = decumulate_8_ps(curr_sf, prev_sf, has_prev_step, dt_hours);
                    if (!active_idx) {
                        _mm256_storeu_ps(ctx->prev_sf_det + out_i, curr_sf);
                    } else if (active_idx[out_i + 7] - active_idx[out_i] == 7) {
                        _mm256_storeu_ps(ctx->prev_sf_det + active_idx[out_i], curr_sf);
                    } else {
                        float tmp_sf[8];
                        _mm256_storeu_ps(tmp_sf, curr_sf);
                        for (int j = 0; j < 8; ++j) ctx->prev_sf_det[active_idx[out_i + j]] = tmp_sf[j];
                    }

                    if (has_enfo) {
                        __m256i wet_cnt = _mm256_setzero_si256();
                        for (int m = 0; m < total_ens_members; ++m) {
                            __m256 tv = _mm256_load_ps(&tile_tp[m][k]);
                            wet_cnt = _mm256_sub_epi32(wet_cnt, _mm256_castps_si256(_mm256_cmp_ps(tv, v_rain_thresh, _CMP_GE_OQ)));
                        }
                        pop_v = _mm256_mul_ps(_mm256_cvtepi32_ps(wet_cnt), v_pop_scale);
                        unsigned wet_mask = (unsigned)_mm256_movemask_ps(_mm256_cmp_ps(pop_v, v_pop_15, _CMP_GE_OQ));
                        if (wet_mask != 0) {
                            __attribute__((aligned(32))) float a_pop[8] = {0}, a_q90[8] = {0}, a_cnd[8] = {0}, a_nom[8] = {0};
                            _mm256_store_ps(a_pop, pop_v);
                            while (wet_mask) {
                                int lane = __builtin_ctz(wet_mask);
                                wet_mask &= wet_mask - 1;
                                float pt_vals[64];
                                for (int m = 0; m < total_ens_members; ++m) {
                                    pt_vals[m] = tile_tp[m][k + lane];
                                }
                                tm_precip_1pt_stats(
                                    pt_vals, total_ens_members, 0.02f, 15.0f,
                                    &a_pop[lane], &a_q90[lane], &a_cnd[lane], &a_nom[lane]
                                );
                            }
                            pop_v = _mm256_load_ps(a_pop);
                            q90_v = _mm256_load_ps(a_q90);
                            cond_v = _mm256_load_ps(a_cnd);
                            nom_v = _mm256_load_ps(a_nom);
                        }
                    } else {
                        __m256 det_r = _mm256_load_ps(&tile_tp[0][k]);
                        pop_v = _mm256_blendv_ps(v_0, v_100, _mm256_cmp_ps(det_r, v_rain_thresh, _CMP_GE_OQ));
                        q90_v = det_r;
                        cond_v = det_r;
                        nom_v = det_r;
                    }
                }

                __m256 wmo_precip = nom_v;
                __m256i wmo_v = tm_avx2_wmo_short_ifs(
                    t_c, rh, ws, gust, wmo_precip, snow_v,
                    tcc_pct,
                    has_cloud_layers ? lcc_pct : v_0,
                    has_cloud_layers ? mcc_pct : v_0,
                    has_cloud_layers ? hcc_pct : v_0,
                    has_cloud_layers, cape, w700, t850_c, t500_c
                );

                __m256 r_nom = tm_avx2_round_precip_ps(wmo_precip);
                __m256 r_q90 = tm_avx2_round_precip_ps(q90_v);
                __m256 r_cnd = tm_avx2_round_precip_ps(cond_v);
                __m256 r_snw = tm_avx2_round_precip_ps(snow_v);

                v_t_min = _mm256_min_ps(t_c, v_t_min);
                v_t_max = _mm256_max_ps(t_c, v_t_max);
                v_pop_max = _mm256_max_ps(pop_v, v_pop_max);
                v_q90_max = _mm256_max_ps(r_q90, v_q90_max);

                __attribute__((aligned(32))) int32_t a_wmo[8];
                __attribute__((aligned(32))) float a_pop[8], a_tc[8], a_at[8], a_rh[8], a_pr[8], a_ws[8], a_wd[8], a_wg[8];
                __attribute__((aligned(32))) float a_nom[8], a_q90[8], a_cnd[8], a_snw[8], a_lcc[8], a_mcc[8], a_hcc[8], a_tcc[8];

                _mm256_store_si256((__m256i*)a_wmo, wmo_v);
                _mm256_store_ps(a_pop, pop_v);
                _mm256_store_ps(a_tc, t_c);
                _mm256_store_ps(a_at, app_t);
                _mm256_store_ps(a_rh, rh);
                _mm256_store_ps(a_pr, press_hpa);
                _mm256_store_ps(a_ws, ws);
                _mm256_store_ps(a_wd, wd);
                _mm256_store_ps(a_wg, gust);
                _mm256_store_ps(a_nom, r_nom);
                _mm256_store_ps(a_q90, r_q90);
                _mm256_store_ps(a_cnd, r_cnd);
                _mm256_store_ps(a_snw, r_snw);
                _mm256_store_ps(a_lcc, lcc_pct);
                _mm256_store_ps(a_mcc, mcc_pct);
                _mm256_store_ps(a_hcc, hcc_pct);
                _mm256_store_ps(a_tcc, tcc_pct);

                for (int j = 0; j < 8; ++j) {
                    int32_t oi = out_i + j;
                    int32_t g = active_idx ? active_idx[oi] : oi;
                    int32_t y = g / n_lon;
                    int32_t x = g - y * n_lon;
                    int32_t wc = a_wmo[j];

                    TmShortTermPoint* pt = &out_points[oi];
                    pt->latitude = ctx->lat_table[y];
                    pt->longitude = ctx->lon_table[x];
                    pt->valid_point = 1;
                    pt->wmo_int = wc;
                    pt->probability_of_precip = a_pop[j];
                    pt->probability_of_thunderstorm = 0.0f;
                    pt->temperature = a_tc[j];
                    pt->apparent_temperature = a_at[j];
                    pt->relative_humidity = a_rh[j];
                    pt->pressure = a_pr[j];
                    pt->wind_speed = a_ws[j];
                    pt->wind_direction = a_wd[j];
                    pt->wind_gust_speed = a_wg[j];
                    pt->total_precipitation = a_nom[j];
                    pt->precipitation_q90 = a_q90[j];
                    pt->precipitation_cond = a_cnd[j];
                    pt->snow_precipitation = a_snw[j];
                    pt->low_cloud_cover = a_lcc[j];
                    pt->medium_cloud_cover = a_mcc[j];
                    pt->high_cloud_cover = a_hcc[j];
                    pt->total_cloud_cover = a_tcc[j];

                    if (wc >= 0 && wc < 64) {
                        local_acc.wmo_lo |= (1ULL << wc);
                    } else if (wc >= 64 && wc < 128) {
                        local_acc.wmo_hi |= (1ULL << (wc - 64));
                    }
                }
            }

            /* Tail < 8 */
            for (; k < tile_len; ++k) {
                int32_t out_i = tile_start + k;
                int32_t g = active_idx ? active_idx[out_i] : out_i;
                int32_t y = g / n_lon;
                int32_t x = g - y * n_lon;

                float t_c = ctx->t2m[g] - 273.15f;
                float td_c = ctx->d2m[g] - 273.15f;
                float rh = tm_calc_rh_magnus(t_c, td_c);

                float ws = 0.0f, wd = 0.0f;
                tm_calc_wind(ctx->u10[g], ctx->v10[g], &ws, &wd);
                float app_t = tm_calc_apparent_temp(t_c, rh, ws);
                float press_hpa = ctx->msl[g] * 0.01f;
                float gust = (step_hours > 0) ? ctx->gust[g] : ws;
                if (gust < ws) {
                    gust = ws;
                }

                float tcc_pct = tm_short_clampf(ctx->tcc[g] * tcc_scale, 0.0f, 100.0f);
                float lcc_pct = has_cloud_layers ? tm_short_clampf(ctx->lcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;
                float mcc_pct = has_cloud_layers ? tm_short_clampf(ctx->mcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;
                float hcc_pct = has_cloud_layers ? tm_short_clampf(ctx->hcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;

                float cape = ctx->mucape[g];
                if (cape < 0.0f) {
                    cape = 0.0f;
                }
                float t850_c = ctx->t850[g] - 273.15f;
                float t500_c = ctx->t500[g] - 273.15f;
                float w700 = ctx->w700[g];

                float pop = 0.0f;
                float q90 = 0.0f;
                float cond = 0.0f;
                float nominal = 0.0f;
                float snow_rate = 0.0f;

                if (step_hours > 0) {
                    float curr_sf = ctx->sf_det[g];
                    snow_rate = tm_decumulate_mm_per_h(curr_sf, ctx->prev_sf_det[g], has_prev_step, dt_hours);
                    ctx->prev_sf_det[g] = curr_sf;

                    if (has_enfo) {
                        float pt_vals[64];
                        for (int m = 0; m < total_ens_members; ++m) {
                            pt_vals[m] = tile_tp[m][k];
                        }
                        tm_precip_1pt_stats(
                            pt_vals, total_ens_members, 0.02f, 15.0f,
                            &pop, &q90, &cond, &nominal
                        );
                    } else {
                        float det_r = tile_tp[0][k];
                        pop = (det_r >= 0.02f) ? 100.0f : 0.0f;
                        q90 = det_r;
                        cond = det_r;
                        nominal = det_r;
                    }
                }

                float wmo_precip = has_enfo ? nominal : ((step_hours > 0) ? tile_tp[0][k] : 0.0f);
                TmWmoShortInput wmo_in = {
                    .temp_c = t_c,
                    .rh_pct = rh,
                    .wind_speed = ws,
                    .gust_speed = gust,
                    .total_precip = wmo_precip,
                    .snow_precip = snow_rate,
                    .graupel_precip = 0.0f,
                    .cloud_cover = tcc_pct,
                    .lcc = has_cloud_layers ? lcc_pct : 0.0f,
                    .mcc = has_cloud_layers ? mcc_pct : 0.0f,
                    .hcc = has_cloud_layers ? hcc_pct : 0.0f,
                    .has_cloud_layers = has_cloud_layers,
                    .cape = cape,
                    .w700 = w700,
                    .t850 = t850_c,
                    .t500 = t500_c,
                    .pop = pop,
                    .thunderstorm_prob = 0.0f
                };
                int32_t wmo_code = tm_wmo_short_ifs(&wmo_in);

                tm_short_fill_point(
                    &out_points[out_i],
                    ctx->lat_table[y],
                    ctx->lon_table[x],
                    1,
                    wmo_code,
                    pop,
                    0.0f,
                    t_c,
                    app_t,
                    rh,
                    press_hpa,
                    ws,
                    wd,
                    gust,
                    wmo_precip,
                    q90,
                    cond,
                    snow_rate,
                    lcc_pct,
                    mcc_pct,
                    hcc_pct,
                    tcc_pct
                );

                tm_short_stats_update(&local_acc, t_c, pop, tm_short_round_precip(q90), wmo_code);
            }
        }

        float h_tmin = tm_avx2_hmin_ps(v_t_min);
        float h_tmax = tm_avx2_hmax_ps(v_t_max);
        float h_popm = tm_avx2_hmax_ps(v_pop_max);
        float h_q90m = tm_avx2_hmax_ps(v_q90_max);
        if (h_tmin < local_acc.t_min) local_acc.t_min = h_tmin;
        if (h_tmax > local_acc.t_max) local_acc.t_max = h_tmax;
        if (h_popm > local_acc.pop_max) local_acc.pop_max = h_popm;
        if (h_q90m > local_acc.q90_max) local_acc.q90_max = h_q90m;

        #pragma omp critical
        {
            tm_short_stats_merge(&global_acc, &local_acc);
        }
    }
#else
    #pragma omp parallel
    {
        float tile_tp[TM_TILE_SIZE][64];
        TmShortStatsAccum local_acc;
        tm_short_stats_init(&local_acc);

        #pragma omp for schedule(dynamic, 1)
        for (int32_t tile_start = 0; tile_start < n_active; tile_start += TM_TILE_SIZE) {
            int32_t tile_end = tile_start + TM_TILE_SIZE;
            if (tile_end > n_active) {
                tile_end = n_active;
            }
            int32_t tile_len = tile_end - tile_start;

            if (step_hours > 0) {
                for (int32_t k = 0; k < tile_len; ++k) {
                    int32_t g = active_idx ? active_idx[tile_start + k] : (tile_start + k);
                    float curr_det = ctx->tp_det[g];
                    float rate_det = tm_decumulate_mm_per_h(curr_det, ctx->prev_tp_det[g], has_prev_step, dt_hours);
                    ctx->prev_tp_det[g] = curr_det;
                    tile_tp[k][0] = rate_det;
                }

                if (has_enfo) {
                    for (int m = 0; m < n_ens; ++m) {
                        const float* ens_src = ctx->tp_ens + (size_t)m * (size_t)n_pts;
                        uint16_t* ens_prev = ctx->prev_tp_ens + (size_t)m * (size_t)n_pts;
                        for (int32_t k = 0; k < tile_len; ++k) {
                            int32_t g = active_idx ? active_idx[tile_start + k] : (tile_start + k);
                            float curr_m = ens_src[g];
                            float prev_m = has_prev_ens ? _cvtsh_ss(ens_prev[g]) : 0.0f;
                            float rate_m = tm_decumulate_mm_per_h(curr_m, prev_m, has_prev_ens, dt_hours);
                            ens_prev[g] = _cvtss_sh(curr_m, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
                            tile_tp[k][1 + m] = rate_m;
                        }
                    }
                }
            }

            for (int32_t k = 0; k < tile_len; ++k) {
                int32_t out_i = tile_start + k;
                int32_t g = active_idx ? active_idx[out_i] : out_i;
                int32_t y = g / n_lon;
                int32_t x = g - y * n_lon;

                float t_c = ctx->t2m[g] - 273.15f;
                float td_c = ctx->d2m[g] - 273.15f;
                float rh = tm_calc_rh_magnus(t_c, td_c);

                float ws = 0.0f, wd = 0.0f;
                tm_calc_wind(ctx->u10[g], ctx->v10[g], &ws, &wd);
                float app_t = tm_calc_apparent_temp(t_c, rh, ws);
                float press_hpa = ctx->msl[g] * 0.01f;
                float gust = (step_hours > 0) ? ctx->gust[g] : ws;
                if (gust < ws) {
                    gust = ws;
                }

                float tcc_pct = tm_short_clampf(ctx->tcc[g] * tcc_scale, 0.0f, 100.0f);
                float lcc_pct = has_cloud_layers ? tm_short_clampf(ctx->lcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;
                float mcc_pct = has_cloud_layers ? tm_short_clampf(ctx->mcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;
                float hcc_pct = has_cloud_layers ? tm_short_clampf(ctx->hcc[g] * cloud_layers_scale, 0.0f, 100.0f) : nan_f;

                float cape = ctx->mucape[g];
                if (cape < 0.0f) {
                    cape = 0.0f;
                }
                float t850_c = ctx->t850[g] - 273.15f;
                float t500_c = ctx->t500[g] - 273.15f;
                float w700 = ctx->w700[g];

                float pop = 0.0f;
                float q90 = 0.0f;
                float cond = 0.0f;
                float nominal = 0.0f;
                float snow_rate = 0.0f;

                if (step_hours > 0) {
                    float curr_sf = ctx->sf_det[g];
                    snow_rate = tm_decumulate_mm_per_h(curr_sf, ctx->prev_sf_det[g], has_prev_step, dt_hours);
                    ctx->prev_sf_det[g] = curr_sf;

                    if (has_enfo) {
                        tm_precip_1pt_stats(
                            tile_tp[k],
                            total_ens_members,
                            0.02f,
                            15.0f,
                            &pop,
                            &q90,
                            &cond,
                            &nominal
                        );
                    } else {
                        float det_r = tile_tp[k][0];
                        pop = (det_r >= 0.02f) ? 100.0f : 0.0f;
                        q90 = det_r;
                        cond = det_r;
                        nominal = det_r;
                    }
                }

                float wmo_precip = has_enfo ? nominal : ((step_hours > 0) ? tile_tp[k][0] : 0.0f);
                TmWmoShortInput wmo_in = {
                    .temp_c = t_c,
                    .rh_pct = rh,
                    .wind_speed = ws,
                    .gust_speed = gust,
                    .total_precip = wmo_precip,
                    .snow_precip = snow_rate,
                    .graupel_precip = 0.0f,
                    .cloud_cover = tcc_pct,
                    .lcc = has_cloud_layers ? lcc_pct : 0.0f,
                    .mcc = has_cloud_layers ? mcc_pct : 0.0f,
                    .hcc = has_cloud_layers ? hcc_pct : 0.0f,
                    .has_cloud_layers = has_cloud_layers,
                    .cape = cape,
                    .w700 = w700,
                    .t850 = t850_c,
                    .t500 = t500_c,
                    .pop = pop,
                    .thunderstorm_prob = 0.0f
                };
                int32_t wmo_code = tm_wmo_short_ifs(&wmo_in);

                tm_short_fill_point(
                    &out_points[out_i],
                    ctx->lat_table[y],
                    ctx->lon_table[x],
                    1,
                    wmo_code,
                    pop,
                    0.0f,
                    t_c,
                    app_t,
                    rh,
                    press_hpa,
                    ws,
                    wd,
                    gust,
                    wmo_precip,
                    q90,
                    cond,
                    snow_rate,
                    lcc_pct,
                    mcc_pct,
                    hcc_pct,
                    tcc_pct
                );

                tm_short_stats_update(&local_acc, t_c, pop, tm_short_round_precip(q90), wmo_code);
            }
        }

        #pragma omp critical
        {
            tm_short_stats_merge(&global_acc, &local_acc);
        }
    }
#endif

    if (step_hours > 0) {
        ctx->has_prev_step = 1;
        if (has_enfo) {
            ctx->has_prev_ens = 1;
        }
    }

    double t_end = omp_get_wtime();
    local_stats.compute_ms = (t_end - t_comp_start) * 1000.0;
    local_stats.total_ms = (t_end - t_total_start) * 1000.0;
    local_stats.n_lat = ctx->n_lat;
    local_stats.n_lon = ctx->n_lon;
    local_stats.n_points = n_pts;
    local_stats.n_active_points = n_active;
    local_stats.n_ens_members_found = flags.ens_members_found;
    local_stats.has_cloud_layers = has_cloud_layers;
    tm_short_stats_finalize(&global_acc, &local_stats);

    if (out_stats) {
        *out_stats = local_stats;
    }
    return TM_OK;
}
