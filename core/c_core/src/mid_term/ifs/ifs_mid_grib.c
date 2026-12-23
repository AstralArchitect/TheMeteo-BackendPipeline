#include "ifs_mid_internal.h"

#include <eccodes.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>

static int ensure_mid_ctx_grid(TmContext* ctx, const TmGribSpan* span) {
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

static int route_mid_by_ids(uint8_t disc, uint8_t cat, uint8_t num, uint8_t surf_type) {
    if (disc != 0 || surf_type == 100) {
        return -1;
    }
    if (cat == 0 && num == 0) return TM_MID_VAR_2T;
    if (cat == 0 && num == 6) return TM_MID_VAR_2D;
    if (cat == 2 && num == 2) return TM_MID_VAR_10U;
    if (cat == 2 && num == 3) return TM_MID_VAR_10V;
    if (cat == 3 && num == 0) return TM_MID_VAR_MSL;
    if (cat == 2 && num == 22) return TM_MID_VAR_10FG;
    if (cat == 6 && num == 192) return TM_MID_VAR_TCC;
    if (cat == 1 && num == 193) return TM_MID_VAR_TP;
    if (cat == 1 && (num == 198 || num == 56 || num == 66)) return TM_MID_VAR_SF;
    return -1;
}

static int route_mid_by_shortname(const char* sn) {
    if (!sn) return -1;
    if (strcmp(sn, "2t") == 0) return TM_MID_VAR_2T;
    if (strcmp(sn, "2d") == 0) return TM_MID_VAR_2D;
    if (strcmp(sn, "10u") == 0) return TM_MID_VAR_10U;
    if (strcmp(sn, "10v") == 0) return TM_MID_VAR_10V;
    if (strcmp(sn, "msl") == 0) return TM_MID_VAR_MSL;
    if (strncmp(sn, "10fg", 4) == 0) return TM_MID_VAR_10FG;
    if (strcmp(sn, "tcc") == 0) return TM_MID_VAR_TCC;
    if (strcmp(sn, "tp") == 0) return TM_MID_VAR_TP;
    if (strcmp(sn, "sf") == 0) return TM_MID_VAR_SF;
    return -1;
}

int tm_ifs_mid_build_index(
    TmContext* ctx,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmIfsMidIndex* out_idx,
    TmStepStats* out_stats
) {
    memset(out_idx, 0, sizeof(*out_idx));
    for (int v = 0; v < TM_MID_VAR_COUNT; ++v) {
        for (int m = 0; m < TM_MID_MAX_MEMBERS; ++m) {
            out_idx->msg_idx[v][m] = -1;
        }
    }

    double t0 = omp_get_wtime();

    int rc = tm_grib_scan_spans(enfo_buf, enfo_len, &out_idx->spans, &out_idx->n_spans);
    if (rc != TM_OK) {
        return rc;
    }

    rc = ensure_mid_ctx_grid(ctx, &out_idx->spans[0]);
    if (rc != TM_OK) {
        tm_ifs_mid_free_index(out_idx);
        return rc;
    }

    int32_t max_mem = 0;
    for (size_t i = 0; i < out_idx->n_spans; ++i) {
        TmGrib2FastMeta meta;
        int var_id = -1;
        int pert = -1;

        if (tm_grib_parse_sections_fast(out_idx->spans[i].ptr, out_idx->spans[i].length, &meta) == TM_OK) {
            var_id = route_mid_by_ids(meta.discipline, meta.cat, meta.num, meta.surf_type);
            pert = (int)meta.pert_num;
        }

        if (var_id < 0 || pert < 0) {
            codes_handle* h = codes_handle_new_from_message(
                NULL, out_idx->spans[i].ptr, out_idx->spans[i].length
            );
            if (h) {
                char sn[32] = {0};
                size_t slen = sizeof(sn);
                long pnum = 0;
                if (codes_get_string(h, "shortName", sn, &slen) == CODES_SUCCESS) {
                    var_id = route_mid_by_shortname(sn);
                }
                if (codes_get_long(h, "perturbationNumber", &pnum) == CODES_SUCCESS) {
                    pert = (int)pnum;
                }
                codes_handle_delete(h);
            }
        }

        if (var_id >= 0 && pert >= 1 && pert <= ctx->max_ens_members && pert <= TM_MID_MAX_MEMBERS) {
            int slot = pert - 1;
            if (out_idx->msg_idx[var_id][slot] < 0) {
                out_idx->msg_idx[var_id][slot] = (int32_t)i;
                out_idx->var_count[var_id]++;
                if (pert > max_mem) {
                    max_mem = pert;
                }
            }
        }
    }

    out_idx->max_members_seen = max_mem;
    double t1 = omp_get_wtime();
    if (out_stats) {
        out_stats->scan_ms = (t1 - t0) * 1000.0;
    }
    return (max_mem > 0) ? TM_OK : TM_ERR_MISSING_PARAM;
}

void tm_ifs_mid_free_index(TmIfsMidIndex* idx) {
    if (!idx) return;
    free(idx->spans);
    idx->spans = NULL;
    idx->n_spans = 0;
}

int tm_ifs_mid_decode_var(
    TmContext* ctx,
    const TmIfsMidIndex* idx,
    TmMidVarId var_id,
    float* dst_ens,
    int32_t* out_n_members,
    double* io_decode_ms
) {
    if (!ctx || !idx || !dst_ens || var_id < 0 || var_id >= TM_MID_VAR_COUNT) {
        return TM_ERR_INVALID_ARG;
    }

    int32_t msg_list[TM_MID_MAX_MEMBERS];
    int32_t n_mem = 0;
    for (int32_t m = 0; m < ctx->max_ens_members && m < TM_MID_MAX_MEMBERS; ++m) {
        int32_t mi = idx->msg_idx[var_id][m];
        if (mi >= 0) {
            msg_list[n_mem++] = mi;
        }
    }
    if (out_n_members) {
        *out_n_members = n_mem;
    }
    if (n_mem == 0) {
        return TM_OK;
    }

    double t0 = omp_get_wtime();
    const int32_t n_pts = ctx->n_points;
    int global_err = TM_OK;

    #pragma omp parallel
    {
        int tid = omp_get_thread_num();
        uint16_t* scratch = ctx->decode_scratch + (size_t)tid * (size_t)ctx->max_points;

        #pragma omp for schedule(dynamic, 1)
        for (int32_t m = 0; m < n_mem; ++m) {
            int cur_err = TM_OK;
            #pragma omp atomic read
            cur_err = global_err;
            if (cur_err != TM_OK) {
                continue;
            }

            const TmGribSpan* span = &idx->spans[msg_list[m]];
            float* dst = dst_ens + (size_t)m * (size_t)n_pts;

            TmGrib2FastMeta meta;
            int dec_rc = TM_ERR_GRIB_DECODE;
            if (tm_grib_parse_sections_fast(span->ptr, span->length, &meta) == TM_OK && meta.valid_ccsds) {
                dec_rc = tm_grib_decode_ccsds_to_f32(&meta, scratch, dst, n_pts);
            }
            if (dec_rc != TM_OK) {
                dec_rc = tm_grib_fallback_eccodes_decode(span, n_pts, dst);
            }
            if (dec_rc != TM_OK) {
                #pragma omp atomic write
                global_err = dec_rc;
            }
        }
    }

    double t1 = omp_get_wtime();
    if (io_decode_ms) {
        *io_decode_ms += (t1 - t0) * 1000.0;
    }
    return global_err;
}

