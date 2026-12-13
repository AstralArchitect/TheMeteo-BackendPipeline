#include "ifs_short_internal.h"
#include "short_term_common.h"
#include "themeteo_physics.h"
#include "themeteo_stats.h"
#include "themeteo_wmo.h"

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
