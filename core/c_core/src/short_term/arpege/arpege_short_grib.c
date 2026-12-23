#define _GNU_SOURCE
#include "arpege_short_internal.h"

#include <eccodes.h>
#include <fcntl.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#if defined(__AVX2__) && defined(__F16C__)
#include <immintrin.h>
#endif

typedef struct {
    size_t span_idx;
    ArpegeFieldId field;
    int32_t step;
    int use_fast;
    TmGrib2FastMeta meta;
} ArpegeDecodeTask;

static double norm_lon_m180_180(double lon) {
    while (lon > 180.0) lon -= 360.0;
    while (lon < -180.0) lon += 360.0;
    return lon;
}

static int validate_arpege_grid(const TmGribSpan* span) {
    codes_handle* h = codes_handle_new_from_message(NULL, span->ptr, span->length);
    if (!h) {
        return TM_ERR_GRIB_DECODE;
    }
    long ni = 0, nj = 0, scan = -1, gdt = -1;
    double lat1 = 0.0, lat2 = 0.0, lon1 = 0.0, lon2 = 0.0;
    int ok = (codes_get_long(h, "Ni", &ni) == 0 &&
              codes_get_long(h, "Nj", &nj) == 0 &&
              codes_get_long(h, "scanningMode", &scan) == 0 &&
              codes_get_long(h, "gridDefinitionTemplateNumber", &gdt) == 0 &&
              codes_get_double(h, "latitudeOfFirstGridPointInDegrees", &lat1) == 0 &&
              codes_get_double(h, "latitudeOfLastGridPointInDegrees", &lat2) == 0 &&
              codes_get_double(h, "longitudeOfFirstGridPointInDegrees", &lon1) == 0 &&
              codes_get_double(h, "longitudeOfLastGridPointInDegrees", &lon2) == 0);
    codes_handle_delete(h);
    if (!ok) {
        return TM_ERR_GRIB_DECODE;
    }

    double lon1_n = norm_lon_m180_180(lon1);
    double lon2_n = norm_lon_m180_180(lon2);
    double dlat = (nj > 1) ? (lat2 - lat1) / (double)(nj - 1) : 0.0;
    double dlon = (ni > 1) ? (lon2_n - lon1_n) / (double)(ni - 1) : 0.0;

    if (ni != ARPEGE_N_LON || nj != ARPEGE_N_LAT || gdt != 0 || scan != 0 ||
        fabs(lat1 - ARPEGE_LAT_MAX) > 0.02 || fabs(lat2 - ARPEGE_LAT_MIN) > 0.02 ||
        fabs(lon1_n - ARPEGE_LON_MIN) > 0.02 || fabs(lon2_n - ARPEGE_LON_MAX) > 0.02 ||
        fabs(dlat + ARPEGE_STEP_DEG) > 0.002 || fabs(dlon - ARPEGE_STEP_DEG) > 0.002) {
        return TM_ERR_GRID_MISMATCH;
    }
    return TM_OK;
}

static int route_arpege_ids(
    uint8_t disc,
    uint16_t pdt,
    uint8_t cat,
    uint8_t num,
    uint8_t surf1_type,
    uint32_t surf1_val,
    uint8_t surf2_type,
    int32_t stat_type,
    int32_t forecast_time,
    int32_t valid_step_hours,
    int32_t max_step,
    ArpegeFieldId* out_field,
    int32_t* out_step
) {
    if (disc != 0) {
        return 0;
    }

    if (pdt == 0) {
        if (valid_step_hours < 0 || valid_step_hours > max_step) {
            return 0;
        }
        *out_step = valid_step_hours;

        if (cat == 0 && num == 0 && surf1_type == 103 && surf1_val == 2 && surf2_type == 255) {
            *out_field = ARPEGE_F_T2M;
            return 1;
        }
        if (cat == 1 && num == 1 && surf1_type == 103 && surf1_val == 2 && surf2_type == 255) {
            *out_field = ARPEGE_F_RH;
            return 1;
        }
        if (cat == 2 && num == 2 && surf1_type == 103 && surf1_val == 10 && surf2_type == 255) {
            *out_field = ARPEGE_F_U10;
            return 1;
        }
        if (cat == 2 && num == 3 && surf1_type == 103 && surf1_val == 10 && surf2_type == 255) {
            *out_field = ARPEGE_F_V10;
            return 1;
        }
        if (cat == 3 && num == 1 && surf1_type == 101 && surf2_type == 255) {
            *out_field = ARPEGE_F_MSL;
            return 1;
        }
        if (cat == 6 && num == 1 && surf1_type == 1 && surf2_type == 255) {
            *out_field = ARPEGE_F_TCC;
            return 1;
        }
        if (cat == 6 && num == 3 && surf1_type == 1 && surf2_type == 255) {
            *out_field = ARPEGE_F_LCC;
            return 1;
        }
        if (cat == 6 && num == 4 && surf1_type == 1 && surf2_type == 255) {
            *out_field = ARPEGE_F_MCC;
            return 1;
        }
        if (cat == 6 && num == 5 && surf1_type == 1 && surf2_type == 255) {
            *out_field = ARPEGE_F_HCC;
            return 1;
        }
        if (cat == 7 && num == 6 && surf1_type == 1 && surf2_type == 103) {
            *out_field = ARPEGE_F_CAPE;
            return 1;
        }
        return 0;
    }

    if (pdt == 8) {
        if (stat_type == 1 && forecast_time == 0 && surf1_type == 1 && surf2_type == 255) {
            if (valid_step_hours < 1 || valid_step_hours > max_step) {
                return 0;
            }
            *out_step = valid_step_hours;
            if (cat == 1 && num == 52) {
                *out_field = ARPEGE_F_TP;
                return 1;
            }
            if (cat == 1 && num == 66) {
                *out_field = ARPEGE_F_SF;
                return 1;
            }
            if (cat == 1 && num == 37) {
                *out_field = ARPEGE_F_CP;
                return 1;
            }
            return 0;
        }
        if (stat_type == 2 && cat == 2 && num == 22 &&
            surf1_type == 103 && surf1_val == 10 && surf2_type == 255) {
            /* Rafale max sur [h-1, h] alignee sur l'echeance anticipative s = h - 1 */
            int32_t s_idx = valid_step_hours - 1;
            if (s_idx < 0 || s_idx >= max_step) {
                return 0;
            }
            *out_field = ARPEGE_F_GUST;
            *out_step = s_idx;
            return 1;
        }
    }
    return 0;
}

static int route_arpege_eccodes_fallback(
    const TmGribSpan* span,
    int32_t max_step,
    ArpegeFieldId* out_field,
    int32_t* out_step
) {
    codes_handle* h = codes_handle_new_from_message(NULL, span->ptr, span->length);
    if (!h) {
        return 0;
    }
    long disc = -1, pdt = -1, cat = -1, num = -1;
    long s1t = -1, s1v = 0, s2t = 255, stat = -1, ft = 0, es = -1;
    codes_get_long(h, "discipline", &disc);
    codes_get_long(h, "productDefinitionTemplateNumber", &pdt);
    codes_get_long(h, "parameterCategory", &cat);
    codes_get_long(h, "parameterNumber", &num);
    codes_get_long(h, "typeOfFirstFixedSurface", &s1t);
    codes_get_long(h, "scaledValueOfFirstFixedSurface", &s1v);
    if (codes_get_long(h, "typeOfSecondFixedSurface", &s2t) != 0) s2t = 255;
    if (codes_get_long(h, "typeOfStatisticalProcessing", &stat) != 0) stat = -1;
    codes_get_long(h, "forecastTime", &ft);
    codes_get_long(h, "endStep", &es);
    codes_handle_delete(h);

    return route_arpege_ids(
        (uint8_t)disc, (uint16_t)pdt, (uint8_t)cat, (uint8_t)num,
        (uint8_t)s1t, (uint32_t)s1v, (uint8_t)s2t,
        (int32_t)stat, (int32_t)ft, (int32_t)es, max_step,
        out_field, out_step
    );
}

static void store_f32_to_f16_scaled(
    const float* restrict src,
    uint16_t* restrict dst,
    int32_t n_pts,
    float offset,
    float lo,
    float hi,
    int clamp_range
) {
    int32_t p = 0;
#if defined(__AVX2__) && defined(__F16C__)
    const __m256 v_off = _mm256_set1_ps(offset);
    const __m256 v_lo = _mm256_set1_ps(lo);
    const __m256 v_hi = _mm256_set1_ps(hi);
    for (; p + 8 <= n_pts; p += 8) {
        __m256 v = _mm256_add_ps(_mm256_loadu_ps(src + p), v_off);
        if (clamp_range) {
            v = _mm256_min_ps(v_hi, _mm256_max_ps(v_lo, v));
        }
        __m128i h = _mm256_cvtps_ph(v, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
        _mm_storeu_si128((__m128i*)(dst + p), h);
    }
#endif
    for (; p < n_pts; ++p) {
        float v = src[p] + offset;
        if (isnan(v)) {
            v = clamp_range ? lo : 0.0f;
        } else if (clamp_range) {
            v = arp_clampf(v, lo, hi);
        }
        dst[p] = arp_f32_to_f16(v);
    }
}

static void store_field_into_arena(
    TmArpegeArena* arena,
    ArpegeFieldId field,
    int32_t step,
    const float* restrict vals
) {
    const int32_t n_pts = arena->n_pts;
    const size_t off = (size_t)step * (size_t)n_pts;

    switch (field) {
        case ARPEGE_F_T2M:
            store_f32_to_f16_scaled(vals, arena->t2m + off, n_pts, -273.15f, -90.0f, 65.0f, 0);
            break;
        case ARPEGE_F_RH:
            store_f32_to_f16_scaled(vals, arena->rh + off, n_pts, 0.0f, 0.0f, 100.0f, 1);
            break;
        case ARPEGE_F_U10:
            store_f32_to_f16_scaled(vals, arena->u10 + off, n_pts, 0.0f, 0.0f, 0.0f, 0);
            break;
        case ARPEGE_F_V10:
            store_f32_to_f16_scaled(vals, arena->v10 + off, n_pts, 0.0f, 0.0f, 0.0f, 0);
            break;
        case ARPEGE_F_GUST:
            store_f32_to_f16_scaled(vals, arena->gust + off, n_pts, 0.0f, 0.0f, 150.0f, 1);
            break;
        case ARPEGE_F_CAPE:
            store_f32_to_f16_scaled(vals, arena->cape + off, n_pts, 0.0f, 0.0f, 20000.0f, 1);
            break;
        case ARPEGE_F_MSL: {
            float* dst = arena->msl + off;
            for (int32_t p = 0; p < n_pts; ++p) {
                float v = vals[p] * 0.01f;
                dst[p] = (isnan(v) || v < 800.0f || v > 1150.0f) ? 0.0f : v;
            }
            break;
        }
        case ARPEGE_F_TP:
        case ARPEGE_F_SF:
        case ARPEGE_F_CP: {
            float* base = (field == ARPEGE_F_TP) ? arena->tp : ((field == ARPEGE_F_SF) ? arena->sf : arena->cp);
            float* dst = base + off;
            for (int32_t p = 0; p < n_pts; ++p) {
                float v = vals[p];
                dst[p] = (isnan(v) || v < 0.0f) ? 0.0f : v;
            }
            break;
        }
        case ARPEGE_F_TCC:
        case ARPEGE_F_LCC:
        case ARPEGE_F_MCC:
        case ARPEGE_F_HCC: {
            uint8_t* base = (field == ARPEGE_F_TCC) ? arena->tcc :
                            (field == ARPEGE_F_LCC) ? arena->lcc :
                            (field == ARPEGE_F_MCC) ? arena->mcc : arena->hcc;
            uint8_t* dst = base + off;
            for (int32_t p = 0; p < n_pts; ++p) {
                float v = vals[p];
                if (isnan(v)) {
                    dst[p] = 255u;
                } else {
                    int iv = (int)lrintf(arp_clampf(v, 0.0f, 100.0f));
                    dst[p] = (uint8_t)iv;
                }
            }
            break;
        }
        default:
            return;
    }

    #pragma omp atomic write
    arena->has_field[(size_t)field * (size_t)arena->n_raw_steps + (size_t)step] = 1u;
}

int tm_arpege_decode_files(
    TmArpegeArena* arena,
    const char* const* grib_paths,
    int32_t n_files,
    int32_t unlink_grib_after_read,
    int32_t n_threads,
    int32_t* out_n_files_decoded,
    int32_t* out_n_messages_decoded,
    double* out_decode_ms
) {
    if (!arena || !grib_paths || n_files <= 0) {
        return TM_ERR_INVALID_ARG;
    }
    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    double t0 = omp_get_wtime();
    int32_t files_ok = 0;
    int32_t msgs_ok = 0;
    int grid_checked = 0;
    const int32_t n_pts = arena->n_pts;
    const int32_t max_step = arena->max_step;

    int max_thr = omp_get_max_threads();
    if (n_threads > 0 && n_threads < max_thr) {
        max_thr = n_threads;
    }
    if (max_thr < 1) max_thr = 1;

    float* thr_vals = (float*)malloc((size_t)max_thr * (size_t)n_pts * sizeof(float));
    uint16_t* thr_u16 = (uint16_t*)malloc((size_t)max_thr * (size_t)n_pts * sizeof(uint16_t));
    if (!thr_vals || !thr_u16) {
        free(thr_vals);
        free(thr_u16);
        return TM_ERR_ALLOC;
    }

    int rc = TM_OK;
    for (int32_t f = 0; f < n_files; ++f) {
        const char* path = grib_paths[f];
        if (!path || path[0] == '\0') {
            continue;
        }
        int fd = open(path, O_RDONLY);
        if (fd < 0) {
            rc = TM_ERR_GRIB_SCAN;
            break;
        }
        struct stat st;
        if (fstat(fd, &st) != 0 || st.st_size < 16) {
            close(fd);
            rc = TM_ERR_GRIB_SCAN;
            break;
        }
        size_t flen = (size_t)st.st_size;
        uint8_t* buf = (uint8_t*)mmap(NULL, flen, PROT_READ, MAP_PRIVATE, fd, 0);
        if (buf == MAP_FAILED) {
            close(fd);
            rc = TM_ERR_ALLOC;
            break;
        }
        madvise(buf, flen, MADV_SEQUENTIAL);

        TmGribSpan* spans = NULL;
        size_t n_spans = 0;
        rc = tm_grib_scan_spans(buf, flen, &spans, &n_spans);
        if (rc != TM_OK) {
            munmap(buf, flen);
            close(fd);
            break;
        }

        if (!grid_checked) {
            rc = validate_arpege_grid(&spans[0]);
            if (rc != TM_OK) {
                free(spans);
                munmap(buf, flen);
                close(fd);
                break;
            }
            grid_checked = 1;
        }

        ArpegeDecodeTask* tasks = (ArpegeDecodeTask*)malloc(n_spans * sizeof(ArpegeDecodeTask));
        if (!tasks) {
            free(spans);
            munmap(buf, flen);
            close(fd);
            rc = TM_ERR_ALLOC;
            break;
        }
        size_t n_tasks = 0;
        for (size_t i = 0; i < n_spans; ++i) {
            TmGrib2FastMeta meta;
            ArpegeFieldId fid = ARPEGE_F_T2M;
            int32_t step = -1;
            if (tm_grib_parse_sections_fast(spans[i].ptr, spans[i].length, &meta)) {
                if (route_arpege_ids(
                        meta.discipline, meta.pdt, meta.cat, meta.num,
                        meta.surf_type, meta.surf_val, meta.surf2_type,
                        meta.stat_type, meta.forecast_time, meta.valid_step_hours,
                        max_step, &fid, &step)) {
                    tasks[n_tasks].span_idx = i;
                    tasks[n_tasks].field = fid;
                    tasks[n_tasks].step = step;
                    tasks[n_tasks].use_fast = 1;
                    tasks[n_tasks].meta = meta;
                    n_tasks++;
                }
            } else {
                if (route_arpege_eccodes_fallback(&spans[i], max_step, &fid, &step)) {
                    tasks[n_tasks].span_idx = i;
                    tasks[n_tasks].field = fid;
                    tasks[n_tasks].step = step;
                    tasks[n_tasks].use_fast = 0;
                    memset(&tasks[n_tasks].meta, 0, sizeof(meta));
                    n_tasks++;
                }
            }
        }

        int file_err = TM_OK;
        int32_t file_msgs = 0;
        #pragma omp parallel reduction(+:file_msgs)
        {
            int tid = omp_get_thread_num();
            if (tid >= max_thr) tid = max_thr - 1;
            float* vals = thr_vals + (size_t)tid * (size_t)n_pts;
            uint16_t* u16 = thr_u16 + (size_t)tid * (size_t)n_pts;

            #pragma omp for schedule(dynamic, 2)
            for (size_t t = 0; t < n_tasks; ++t) {
                int cur_err = TM_OK;
                #pragma omp atomic read
                cur_err = file_err;
                if (cur_err != TM_OK) {
                    continue;
                }

                int dec_rc;
                if (tasks[t].use_fast) {
                    dec_rc = tm_grib_decode_ccsds_to_f32(&tasks[t].meta, u16, vals, n_pts);
                } else {
                    #pragma omp critical(tm_arpege_eccodes)
                    {
                        dec_rc = tm_grib_fallback_eccodes_decode(&spans[tasks[t].span_idx], n_pts, vals);
                    }
                }
                if (dec_rc != TM_OK) {
                    #pragma omp atomic write
                    file_err = dec_rc;
                    continue;
                }

                store_field_into_arena(arena, tasks[t].field, tasks[t].step, vals);
                file_msgs++;
            }
        }

        free(tasks);
        free(spans);
        munmap(buf, flen);
        close(fd);

        if (file_err != TM_OK) {
            rc = file_err;
            break;
        }
        if (unlink_grib_after_read) {
            unlink(path);
        }
        files_ok++;
        msgs_ok += file_msgs;
    }

    free(thr_vals);
    free(thr_u16);

    if (out_n_files_decoded) *out_n_files_decoded = files_ok;
    if (out_n_messages_decoded) *out_n_messages_decoded = msgs_ok;
    if (out_decode_ms) *out_decode_ms = (omp_get_wtime() - t0) * 1000.0;
    return rc;
}
