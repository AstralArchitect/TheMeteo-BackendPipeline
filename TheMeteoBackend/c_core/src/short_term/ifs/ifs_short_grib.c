#include "ifs_short_internal.h"

#include <eccodes.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>

static int ensure_ctx_grid(TmContext* ctx, const TmGribSpan* span) {
    TmGribGridMeta gm;
    int rc = tm_grib_read_grid_meta(span, ctx->max_points, &gm);
    if (rc != TM_OK) {
        return rc;
    }

    if (ctx->grid_initialized &&
        ctx->n_lat == gm.n_lat &&
        ctx->n_lon == gm.n_lon &&
        ctx->lat_first == gm.lat_first &&
        ctx->lon_first == gm.lon_first) {
        return TM_OK;
    }

    tm_aligned_free(ctx->lat_table);
    tm_aligned_free(ctx->lon_table);
    ctx->lat_table = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, (size_t)gm.n_lat * sizeof(float));
    ctx->lon_table = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, (size_t)gm.n_lon * sizeof(float));
    if (!ctx->lat_table || !ctx->lon_table) {
        return TM_ERR_ALLOC;
    }

    ctx->n_lon = gm.n_lon;
    ctx->n_lat = gm.n_lat;
    ctx->n_points = gm.n_points;
    ctx->lat_first = gm.lat_first;
    ctx->lat_last = gm.lat_last;
    ctx->lon_first = gm.lon_first;
    ctx->lon_last = gm.lon_last;

    double dlat = (gm.n_lat > 1) ? (gm.lat_last - gm.lat_first) / (double)(gm.n_lat - 1) : 0.0;
    for (int32_t y = 0; y < ctx->n_lat; ++y) {
        ctx->lat_table[y] = (float)(gm.lat_first + (double)y * dlat);
    }

    double dlon = 360.0 / (double)gm.n_lon;
    const double inv360 = 1.0 / 360.0;
    for (int32_t x = 0; x < ctx->n_lon; ++x) {
        double val = gm.lon_first + (double)x * dlon + 180.0;
        double lon_v = val - 360.0 * floor(val * inv360);
        if (lon_v >= 360.0) {
            lon_v -= 360.0;
        }
        if (lon_v < 0.0) {
            lon_v += 360.0;
        }
        lon_v -= 180.0;
        ctx->lon_table[x] = (float)lon_v;
    }

    ctx->grid_initialized = 1;
    return TM_OK;
}

static void route_oper_by_ids(
    TmContext* ctx,
    TmIfsShortFlags* flags,
    uint8_t disc,
    uint8_t cat,
    uint8_t num,
    uint8_t surf_type,
    uint32_t surf_val,
    float** out_target,
    int** out_flag
) {
    *out_target = NULL;
    *out_flag = NULL;
    if (disc != 0) {
        return;
    }
    if (surf_type == 100) {
        if (cat == 0 && num == 0) {
            if (surf_val == 85000) { *out_target = ctx->t850; *out_flag = &flags->has_t850; }
            else if (surf_val == 50000) { *out_target = ctx->t500; *out_flag = &flags->has_t500; }
        } else if (cat == 2 && num == 8 && surf_val == 70000) {
            *out_target = ctx->w700;
            *out_flag = &flags->has_w700;
        }
        return;
    }

    if (cat == 0 && num == 0) { *out_target = ctx->t2m; *out_flag = &flags->has_2t; }
    else if (cat == 0 && num == 6) { *out_target = ctx->d2m; *out_flag = &flags->has_2d; }
    else if (cat == 2 && num == 2) { *out_target = ctx->u10; *out_flag = &flags->has_10u; }
    else if (cat == 2 && num == 3) { *out_target = ctx->v10; *out_flag = &flags->has_10v; }
    else if (cat == 3 && num == 0) { *out_target = ctx->msl; *out_flag = &flags->has_msl; }
    else if (cat == 6 && num == 192) { *out_target = ctx->tcc; *out_flag = &flags->has_tcc; }
    else if (cat == 6 && num == 193) { *out_target = ctx->lcc; *out_flag = &flags->has_lcc; }
    else if (cat == 6 && num == 194) { *out_target = ctx->mcc; *out_flag = &flags->has_mcc; }
    else if (cat == 6 && num == 195) { *out_target = ctx->hcc; *out_flag = &flags->has_hcc; }
    else if (cat == 7 && num == 6) { *out_target = ctx->mucape; *out_flag = &flags->has_mucape; }
    else if (cat == 1 && num == 193) { *out_target = ctx->tp_det; *out_flag = &flags->has_tp_det; }
    else if (cat == 1 && num == 198) { *out_target = ctx->sf_det; *out_flag = &flags->has_sf_det; }
    else if (cat == 2 && num == 22) { *out_target = ctx->gust; *out_flag = &flags->has_gust; }
}

int tm_ifs_short_decode_grib(
    TmContext* ctx,
    int32_t step_hours,
    const uint8_t* oper_buf,
    size_t oper_len,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmIfsShortFlags* out_flags,
    TmStepStats* out_stats
) {
    (void)step_hours;
    memset(out_flags, 0, sizeof(TmIfsShortFlags));

    double t0 = omp_get_wtime();

    TmGribSpan* oper_spans = NULL;
    size_t n_oper = 0;
    int rc = tm_grib_scan_spans(oper_buf, oper_len, &oper_spans, &n_oper);
    if (rc != TM_OK) {
        return rc;
    }

    TmGribSpan* enfo_spans = NULL;
    size_t n_enfo = 0;
    if (enfo_buf && enfo_len > 0) {
        rc = tm_grib_scan_spans(enfo_buf, enfo_len, &enfo_spans, &n_enfo);
        if (rc != TM_OK) {
            free(oper_spans);
            return rc;
        }
    }

    double t1 = omp_get_wtime();
    out_stats->scan_ms = (t1 - t0) * 1000.0;

    rc = ensure_ctx_grid(ctx, &oper_spans[0]);
    if (rc != TM_OK) {
        free(oper_spans);
        free(enfo_spans);
        return rc;
    }

    const int32_t n_pts = ctx->n_points;
    int global_err = TM_OK;

    #pragma omp parallel
    {
        int tid = omp_get_thread_num();
        uint16_t* scratch = ctx->decode_scratch + (size_t)tid * (size_t)ctx->max_points;

        #pragma omp for schedule(dynamic, 1)
        for (size_t i = 0; i < n_oper; ++i) {
            int cur_err = TM_OK;
            #pragma omp atomic read
            cur_err = global_err;
            if (cur_err != TM_OK) {
                continue;
            }

            TmGrib2FastMeta meta;
            if (tm_grib_parse_sections_fast(oper_spans[i].ptr, oper_spans[i].length, &meta)) {
                float* target = NULL;
                int* flag_ptr = NULL;
                route_oper_by_ids(
                    ctx, out_flags, meta.discipline, meta.cat, meta.num,
                    meta.surf_type, meta.surf_val, &target, &flag_ptr
                );
                if (!target) {
                    continue;
                }
                int dec_rc = tm_grib_decode_ccsds_to_f32(&meta, scratch, target, n_pts);
                if (dec_rc != TM_OK) {
                    #pragma omp atomic write
                    global_err = dec_rc;
                    continue;
                }
                #pragma omp atomic write
                *flag_ptr = 1;
            } else {
                codes_handle* h = codes_handle_new_from_message(
                    NULL, oper_spans[i].ptr, oper_spans[i].length
                );
                if (!h) {
                    #pragma omp atomic write
                    global_err = TM_ERR_GRIB_DECODE;
                    continue;
                }
                char short_name[32] = {0};
                char levtype[32] = {0};
                size_t sn_len = sizeof(short_name);
                size_t lt_len = sizeof(levtype);
                long level = 0;
                codes_get_string(h, "shortName", short_name, &sn_len);
                codes_get_string(h, "typeOfLevel", levtype, &lt_len);
                codes_get_long(h, "level", &level);
                codes_handle_delete(h);

                float* target = NULL;
                int* flag_ptr = NULL;
                if (strcmp(levtype, "isobaricInhPa") == 0) {
                    if (strcmp(short_name, "t") == 0) {
                        if (level == 850) { target = ctx->t850; flag_ptr = &out_flags->has_t850; }
                        else if (level == 500) { target = ctx->t500; flag_ptr = &out_flags->has_t500; }
                    } else if (strcmp(short_name, "w") == 0 && level == 700) {
                        target = ctx->w700;
                        flag_ptr = &out_flags->has_w700;
                    }
                } else {
                    if (strcmp(short_name, "2t") == 0) { target = ctx->t2m; flag_ptr = &out_flags->has_2t; }
                    else if (strcmp(short_name, "2d") == 0) { target = ctx->d2m; flag_ptr = &out_flags->has_2d; }
                    else if (strcmp(short_name, "10u") == 0) { target = ctx->u10; flag_ptr = &out_flags->has_10u; }
                    else if (strcmp(short_name, "10v") == 0) { target = ctx->v10; flag_ptr = &out_flags->has_10v; }
                    else if (strcmp(short_name, "msl") == 0) { target = ctx->msl; flag_ptr = &out_flags->has_msl; }
                    else if (strcmp(short_name, "tcc") == 0) { target = ctx->tcc; flag_ptr = &out_flags->has_tcc; }
                    else if (strcmp(short_name, "lcc") == 0) { target = ctx->lcc; flag_ptr = &out_flags->has_lcc; }
                    else if (strcmp(short_name, "mcc") == 0) { target = ctx->mcc; flag_ptr = &out_flags->has_mcc; }
                    else if (strcmp(short_name, "hcc") == 0) { target = ctx->hcc; flag_ptr = &out_flags->has_hcc; }
                    else if (strcmp(short_name, "mucape") == 0) { target = ctx->mucape; flag_ptr = &out_flags->has_mucape; }
                    else if (strcmp(short_name, "tp") == 0) { target = ctx->tp_det; flag_ptr = &out_flags->has_tp_det; }
                    else if (strcmp(short_name, "sf") == 0) { target = ctx->sf_det; flag_ptr = &out_flags->has_sf_det; }
                    else if (strcmp(short_name, "10fg") == 0 || strcmp(short_name, "10fg3") == 0) {
                        target = ctx->gust;
                        flag_ptr = &out_flags->has_gust;
                    }
                }
                if (target) {
                    int dec_rc = tm_grib_fallback_eccodes_decode(&oper_spans[i], n_pts, target);
                    if (dec_rc != TM_OK) {
                        #pragma omp atomic write
                        global_err = dec_rc;
                        continue;
                    }
                    #pragma omp atomic write
                    *flag_ptr = 1;
                }
            }
        }

        if (enfo_spans && n_enfo > 0 && ctx->max_ens_members > 0) {
            #pragma omp for schedule(dynamic, 1)
            for (size_t i = 0; i < n_enfo; ++i) {
                int cur_err = TM_OK;
                #pragma omp atomic read
                cur_err = global_err;
                if (cur_err != TM_OK) {
                    continue;
                }

                TmGrib2FastMeta meta;
                if (tm_grib_parse_sections_fast(enfo_spans[i].ptr, enfo_spans[i].length, &meta)) {
                    if (meta.discipline != 0 || meta.cat != 1 || meta.num != 193 ||
                        (meta.pdt != 1 && meta.pdt != 11)) {
                        continue;
                    }
                    int32_t m_idx = (int32_t)meta.pert_num - 1;
                    if (m_idx < 0 || m_idx >= ctx->max_ens_members) {
                        continue;
                    }
                    float* dst = ctx->tp_ens + (size_t)m_idx * (size_t)n_pts;
                    int dec_rc = tm_grib_decode_ccsds_to_f32(&meta, scratch, dst, n_pts);
                    if (dec_rc != TM_OK) {
                        #pragma omp atomic write
                        global_err = dec_rc;
                        continue;
                    }
                    #pragma omp atomic write
                    out_flags->ens_member_seen[m_idx] = 1;
                } else {
                    codes_handle* h = codes_handle_new_from_message(
                        NULL, enfo_spans[i].ptr, enfo_spans[i].length
                    );
                    if (!h) {
                        #pragma omp atomic write
                        global_err = TM_ERR_GRIB_DECODE;
                        continue;
                    }
                    char short_name[32] = {0};
                    size_t sn_len = sizeof(short_name);
                    long number = 0;
                    codes_get_string(h, "shortName", short_name, &sn_len);
                    int has_num = (codes_get_long(h, "perturbationNumber", &number) == 0);
                    codes_handle_delete(h);
                    if (strcmp(short_name, "tp") != 0 || !has_num) {
                        continue;
                    }
                    int32_t m_idx = (int32_t)(number - 1);
                    if (m_idx < 0 || m_idx >= ctx->max_ens_members) {
                        continue;
                    }
                    float* dst = ctx->tp_ens + (size_t)m_idx * (size_t)n_pts;
                    int dec_rc = tm_grib_fallback_eccodes_decode(&enfo_spans[i], n_pts, dst);
                    if (dec_rc != TM_OK) {
                        #pragma omp atomic write
                        global_err = dec_rc;
                        continue;
                    }
                    #pragma omp atomic write
                    out_flags->ens_member_seen[m_idx] = 1;
                }
            }
        }
    }

    free(oper_spans);
    free(enfo_spans);

    int ens_count = 0;
    for (int m = 0; m < ctx->max_ens_members; ++m) {
        if (out_flags->ens_member_seen[m]) {
            ens_count++;
        }
    }
    out_flags->ens_members_found = ens_count;

    double t2 = omp_get_wtime();
    out_stats->decode_ms = (t2 - t1) * 1000.0;

    return global_err;
}
