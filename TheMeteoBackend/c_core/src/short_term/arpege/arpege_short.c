#define _GNU_SOURCE
#include "arpege_short_internal.h"
#include "context_internal.h"
#include "short_term_common.h"
#include "themeteo_physics.h"
#include "themeteo_serializer.h"
#include "themeteo_wmo.h"

#include <fcntl.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

static int arena_init(TmArpegeArena* a, int32_t max_step) {
    memset(a, 0, sizeof(*a));
    if (max_step < 1 || max_step >= ARPEGE_MAX_RAW_STEPS) {
        return TM_ERR_INVALID_ARG;
    }
    a->max_step = max_step;
    a->n_raw_steps = max_step + 1;
    a->n_future = max_step;
    a->n_pts = ARPEGE_N_PTS;

    size_t n_total = (size_t)a->n_raw_steps * (size_t)a->n_pts;
    size_t n_fut = (size_t)a->n_future * (size_t)a->n_pts;

    a->tp = (float*)calloc(n_total, sizeof(float));
    a->sf = (float*)calloc(n_total, sizeof(float));
    a->cp = (float*)calloc(n_total, sizeof(float));
    a->msl = (float*)calloc(n_total, sizeof(float));

    a->t2m = (uint16_t*)calloc(n_total, sizeof(uint16_t));
    a->rh = (uint16_t*)calloc(n_total, sizeof(uint16_t));
    a->u10 = (uint16_t*)calloc(n_total, sizeof(uint16_t));
    a->v10 = (uint16_t*)calloc(n_total, sizeof(uint16_t));
    a->gust = (uint16_t*)calloc(n_total, sizeof(uint16_t));
    a->cape = (uint16_t*)calloc(n_total, sizeof(uint16_t));

    a->tcc = (uint8_t*)malloc(n_total);
    a->lcc = (uint8_t*)malloc(n_total);
    a->mcc = (uint8_t*)malloc(n_total);
    a->hcc = (uint8_t*)malloc(n_total);
    a->pop = (uint8_t*)calloc(n_fut, 1);
    a->p_th = (uint8_t*)calloc(n_fut, 1);
    a->wmo = (uint8_t*)malloc(n_fut);
    a->has_field = (uint8_t*)calloc((size_t)ARPEGE_F_COUNT * (size_t)a->n_raw_steps, 1);

    if (!a->tp || !a->sf || !a->cp || !a->msl ||
        !a->t2m || !a->rh || !a->u10 || !a->v10 || !a->gust || !a->cape ||
        !a->tcc || !a->lcc || !a->mcc || !a->hcc ||
        !a->pop || !a->p_th || !a->wmo || !a->has_field) {
        return TM_ERR_ALLOC;
    }

    memset(a->tcc, 255, n_total);
    memset(a->lcc, 255, n_total);
    memset(a->mcc, 255, n_total);
    memset(a->hcc, 255, n_total);
    memset(a->wmo, 255, n_fut);
    return TM_OK;
}

static void arena_free(TmArpegeArena* a) {
    free(a->tp);
    free(a->sf);
    free(a->cp);
    free(a->msl);
    free(a->t2m);
    free(a->rh);
    free(a->u10);
    free(a->v10);
    free(a->gust);
    free(a->cape);
    free(a->tcc);
    free(a->lcc);
    free(a->mcc);
    free(a->hcc);
    free(a->pop);
    free(a->p_th);
    free(a->wmo);
    free(a->has_field);
    memset(a, 0, sizeof(*a));
}

static size_t varint_len_u64_local(uint64_t v) {
    size_t n = 1;
    while (v >= 128ULL) {
        v >>= 7;
        n++;
    }
    return n;
}

static uint8_t* arpege_open_mmap_out(const char* path, size_t total_bytes, int* out_fd) {
    int fd = open(path, O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        return NULL;
    }
    if (ftruncate(fd, (off_t)total_bytes) != 0) {
        close(fd);
        return NULL;
    }
    void* ptr = mmap(NULL, total_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (ptr == MAP_FAILED) {
        close(fd);
        return NULL;
    }
    *out_fd = fd;
    return (uint8_t*)ptr;
}

static inline float arpege_hit_weight(float p, float rh, uint8_t lcc_u8) {
    if (p >= 0.10f) {
        return 1.0f;
    }
    int is_drizzle_env = (rh >= 90.0f && lcc_u8 != 255u && (float)lcc_u8 >= 85.0f);
    if (is_drizzle_env && p >= 0.04f) {
        return 0.25f + 0.50f * ((p - 0.04f) / 0.06f);
    }
    if (p >= 0.05f) {
        return 0.45f * ((p - 0.05f) / 0.05f);
    }
    return 0.0f;
}

void tm_arpege_compute_pop_3x3_slice(
    const float* restrict tp_1h,
    const float* restrict rh_pct,
    const uint8_t* restrict lcc_pct,
    int32_t n_lat,
    int32_t n_lon,
    float* restrict hit_scratch,
    uint8_t* restrict out_pop_u8
) {
    const int32_t n_pts = n_lat * n_lon;
    for (int32_t p = 0; p < n_pts; ++p) {
        hit_scratch[p] = arpege_hit_weight(tp_1h[p], rh_pct[p], lcc_pct[p]);
    }

    for (int32_t y = 0; y < n_lat; ++y) {
        int32_t ym = (y > 0) ? (y - 1) : ((n_lat > 1) ? 1 : 0);
        int32_t yp = (y + 1 < n_lat) ? (y + 1) : ((n_lat > 1) ? (n_lat - 2) : 0);
        const float* row_m = hit_scratch + (size_t)ym * (size_t)n_lon;
        const float* row_c = hit_scratch + (size_t)y * (size_t)n_lon;
        const float* row_p = hit_scratch + (size_t)yp * (size_t)n_lon;
        uint8_t* out_row = out_pop_u8 + (size_t)y * (size_t)n_lon;

        for (int32_t x = 0; x < n_lon; ++x) {
            int32_t xm = (x > 0) ? (x - 1) : ((n_lon > 1) ? 1 : 0);
            int32_t xp = (x + 1 < n_lon) ? (x + 1) : ((n_lon > 1) ? (n_lon - 2) : 0);

            float h_center = row_c[x];
            float v0 = row_m[xm], v1 = row_m[x], v2 = row_m[xp];
            float v3 = row_c[xm],                v4 = row_c[xp];
            float v5 = row_p[xm], v6 = row_p[x], v7 = row_p[xp];

            float count_1 = v0 + v1 + v2 + v3 + v4 + v5 + v6 + v7;
            float max_v1 = fmaxf(
                fmaxf(fmaxf(v0, v1), fmaxf(v2, v3)),
                fmaxf(fmaxf(v4, v5), fmaxf(v6, v7))
            );

            float score_p = 0.80f * h_center;
            float raw_1 = (count_1 >= 2.0f) ? 0.20f :
                          ((count_1 >= 0.25f) ? (0.075f * count_1) : 0.0f);
            float score_1 = fminf(raw_1, 0.20f * max_v1);
            float pop = arp_clampf((score_p + score_1) * 100.0f, 0.0f, 100.0f);
            out_row[x] = (uint8_t)lrintf(pop);
        }
    }
}

static void interpolate_cape_missing_steps(TmArpegeArena* a) {
    const int32_t n_pts = a->n_pts;
    for (int32_t s = 0; s < a->n_future; ++s) {
        if (arp_has(a, ARPEGE_F_CAPE, s)) {
            continue;
        }
        int32_t prev = -1;
        for (int32_t k = s - 1; k >= 0; --k) {
            if (arp_has(a, ARPEGE_F_CAPE, k)) {
                prev = k;
                break;
            }
        }
        int32_t next = -1;
        for (int32_t k = s + 1; k < a->n_raw_steps; ++k) {
            if (arp_has(a, ARPEGE_F_CAPE, k)) {
                next = k;
                break;
            }
        }
        uint16_t* dst = a->cape + (size_t)s * (size_t)n_pts;
        if (prev >= 0 && next >= 0) {
            float alpha = (float)(s - prev) / (float)(next - prev);
            float w0 = 1.0f - alpha;
            const uint16_t* c0 = a->cape + (size_t)prev * (size_t)n_pts;
            const uint16_t* c1 = a->cape + (size_t)next * (size_t)n_pts;
            #pragma omp parallel for schedule(static)
            for (int32_t p = 0; p < n_pts; ++p) {
                float v = w0 * arp_f16_to_f32(c0[p]) + alpha * arp_f16_to_f32(c1[p]);
                dst[p] = arp_f32_to_f16(v > 0.0f ? v : 0.0f);
            }
        } else if (prev >= 0) {
            memcpy(dst, a->cape + (size_t)prev * (size_t)n_pts, (size_t)n_pts * sizeof(uint16_t));
        } else if (next >= 0) {
            memcpy(dst, a->cape + (size_t)next * (size_t)n_pts, (size_t)n_pts * sizeof(uint16_t));
        }
        arp_set_has(a, ARPEGE_F_CAPE, s, 1u);
    }
}

static void repair_missing_and_decumulate(TmArpegeArena* a) {
    const int32_t n_pts = a->n_pts;
    const int32_t n_fut = a->n_future;

    /* Backfill simple si un pas est absent sur les champs instantanes */
    const ArpegeFieldId f16_fields[5] = {
        ARPEGE_F_T2M, ARPEGE_F_RH, ARPEGE_F_U10, ARPEGE_F_V10, ARPEGE_F_GUST
    };
    for (int fi = 0; fi < 5; ++fi) {
        ArpegeFieldId fid = f16_fields[fi];
        uint16_t* base = (fid == ARPEGE_F_T2M) ? a->t2m :
                         (fid == ARPEGE_F_RH)  ? a->rh  :
                         (fid == ARPEGE_F_U10) ? a->u10 :
                         (fid == ARPEGE_F_V10) ? a->v10 : a->gust;
        for (int32_t s = 0; s < n_fut; ++s) {
            if (arp_has(a, fid, s)) continue;
            if (s > 0 && arp_has(a, fid, s - 1)) {
                memcpy(base + (size_t)s * (size_t)n_pts, base + (size_t)(s - 1) * (size_t)n_pts, (size_t)n_pts * sizeof(uint16_t));
                arp_set_has(a, fid, s, 1u);
            } else if (s + 1 < a->n_raw_steps && arp_has(a, fid, s + 1)) {
                memcpy(base + (size_t)s * (size_t)n_pts, base + (size_t)(s + 1) * (size_t)n_pts, (size_t)n_pts * sizeof(uint16_t));
                arp_set_has(a, fid, s, 1u);
            }
        }
    }

    /* Reparation MSLP (< 850 hPa) entre pas voisins */
    for (int32_t s = 0; s < n_fut; ++s) {
        float* cur = a->msl + (size_t)s * (size_t)n_pts;
        if (!arp_has(a, ARPEGE_F_MSL, s)) {
            if (s > 0 && arp_has(a, ARPEGE_F_MSL, s - 1)) {
                memcpy(cur, a->msl + (size_t)(s - 1) * (size_t)n_pts, (size_t)n_pts * sizeof(float));
                arp_set_has(a, ARPEGE_F_MSL, s, 1u);
            } else if (s + 1 < a->n_raw_steps && arp_has(a, ARPEGE_F_MSL, s + 1)) {
                memcpy(cur, a->msl + (size_t)(s + 1) * (size_t)n_pts, (size_t)n_pts * sizeof(float));
                arp_set_has(a, ARPEGE_F_MSL, s, 1u);
            }
        }
        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_pts; ++p) {
            if (cur[p] < 850.0f) {
                float repl = 1013.25f;
                if (s > 0 && a->msl[(size_t)(s - 1) * (size_t)n_pts + (size_t)p] >= 850.0f) {
                    repl = a->msl[(size_t)(s - 1) * (size_t)n_pts + (size_t)p];
                } else if (s + 1 < a->n_raw_steps && a->msl[(size_t)(s + 1) * (size_t)n_pts + (size_t)p] >= 850.0f) {
                    repl = a->msl[(size_t)(s + 1) * (size_t)n_pts + (size_t)p];
                }
                cur[p] = repl;
            }
        }
    }

    /* Reconstruction TCC si absent depuis LCC/MCC/HCC */
    for (int32_t s = 0; s < n_fut; ++s) {
        size_t off = (size_t)s * (size_t)n_pts;
        if (!arp_has(a, ARPEGE_F_TCC, s) &&
            (arp_has(a, ARPEGE_F_LCC, s) || arp_has(a, ARPEGE_F_MCC, s) || arp_has(a, ARPEGE_F_HCC, s))) {
            #pragma omp parallel for schedule(static)
            for (int32_t p = 0; p < n_pts; ++p) {
                float l = (a->lcc[off + p] == 255u) ? 0.0f : (float)a->lcc[off + p] * 0.01f;
                float m = (a->mcc[off + p] == 255u) ? 0.0f : (float)a->mcc[off + p] * 0.01f;
                float h = (a->hcc[off + p] == 255u) ? 0.0f : (float)a->hcc[off + p] * 0.01f;
                float t = (1.0f - (1.0f - l) * (1.0f - m) * (1.0f - h)) * 100.0f;
                a->tcc[off + p] = (uint8_t)lrintf(arp_clampf(t, 0.0f, 100.0f));
            }
            arp_set_has(a, ARPEGE_F_TCC, s, 1u);
        }
    }

    /* Interpolation lineaire 3h -> 1h pour CAPE (steps 49,50,52,53,55,56,58,59) */
    interpolate_cape_missing_steps(a);

    /* Desaccumulation anticipative en place : hourly[s] = max(0, cum[s+1] - cum[s]) (kg/m2 = mm) */
    for (int32_t s = 0; s < n_fut; ++s) {
        size_t o0 = (size_t)s * (size_t)n_pts;
        size_t o1 = (size_t)(s + 1) * (size_t)n_pts;
        int has_tp1 = arp_has(a, ARPEGE_F_TP, s + 1);
        int has_sf1 = arp_has(a, ARPEGE_F_SF, s + 1);
        int has_cp1 = arp_has(a, ARPEGE_F_CP, s + 1);

        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_pts; ++p) {
            float tp_h = 0.0f;
            if (has_tp1) {
                float diff = a->tp[o1 + p] - a->tp[o0 + p];
                tp_h = (diff > 0.0f) ? diff : 0.0f;
            }
            a->tp[o0 + p] = tp_h;

            float sf_h = 0.0f;
            if (has_sf1) {
                float diff = a->sf[o1 + p] - a->sf[o0 + p];
                sf_h = (diff > 0.0f) ? diff : 0.0f;
                if (sf_h > tp_h) sf_h = tp_h;
            }
            a->sf[o0 + p] = sf_h;

            float cp_h = 0.0f;
            if (has_cp1) {
                float diff = a->cp[o1 + p] - a->cp[o0 + p];
                cp_h = (diff > 0.0f) ? diff : 0.0f;
                if (cp_h > tp_h) cp_h = tp_h;
            }
            a->cp[o0 + p] = cp_h;

            /* Coherence rafale >= vent moyen */
            float u = arp_f16_to_f32(a->u10[o0 + p]);
            float v = arp_f16_to_f32(a->v10[o0 + p]);
            float ws = sqrtf(u * u + v * v);
            float g = arp_f16_to_f32(a->gust[o0 + p]);
            if (!arp_has(a, ARPEGE_F_GUST, s) || g < ws) {
                a->gust[o0 + p] = arp_f32_to_f16(ws);
            }
        }
    }
}

static int compute_pop_storm_wmo(TmArpegeArena* a, int32_t n_threads) {
    const int32_t n_pts = a->n_pts;
    const int32_t n_fut = a->n_future;
    const int32_t n_lat = ARPEGE_N_LAT;
    const int32_t n_lon = ARPEGE_N_LON;

    int max_thr = omp_get_max_threads();
    if (n_threads > 0 && n_threads < max_thr) max_thr = n_threads;
    if (max_thr < 1) max_thr = 1;

    float* thr_hit = (float*)malloc((size_t)max_thr * (size_t)n_pts * sizeof(float));
    float* thr_rh = (float*)malloc((size_t)max_thr * (size_t)n_pts * sizeof(float));
    uint8_t* raw_th = (uint8_t*)malloc((size_t)n_fut * (size_t)n_pts);
    uint8_t* spatial_th = (uint8_t*)malloc((size_t)n_fut * (size_t)n_pts);
    if (!thr_hit || !thr_rh || !raw_th || !spatial_th) {
        free(thr_hit);
        free(thr_rh);
        free(raw_th);
        free(spatial_th);
        return TM_ERR_ALLOC;
    }

    /* 1. PoP spatiale 3x3 style AROME + potentiel orageux ponctuel */
    #pragma omp parallel
    {
        int tid = omp_get_thread_num();
        if (tid >= max_thr) tid = max_thr - 1;
        float* hit = thr_hit + (size_t)tid * (size_t)n_pts;
        float* rh_buf = thr_rh + (size_t)tid * (size_t)n_pts;

        #pragma omp for schedule(static)
        for (int32_t s = 0; s < n_fut; ++s) {
            size_t off = (size_t)s * (size_t)n_pts;
            for (int32_t p = 0; p < n_pts; ++p) {
                rh_buf[p] = arp_f16_to_f32(a->rh[off + p]);
            }
            tm_arpege_compute_pop_3x3_slice(
                a->tp + off, rh_buf, a->lcc + off,
                n_lat, n_lon, hit, a->pop + off
            );

            uint8_t* dst_raw = raw_th + off;
            for (int32_t p = 0; p < n_pts; ++p) {
                float tc = arp_f16_to_f32(a->t2m[off + p]);
                float cape = arp_f16_to_f32(a->cape[off + p]);
                if (tc <= 2.0f && cape < 100.0f) {
                    dst_raw[p] = 0u;
                    continue;
                }
                float cp_h = a->cp[off + p];
                float tp_h = a->tp[off + p];
                float u = arp_f16_to_f32(a->u10[off + p]);
                float v = arp_f16_to_f32(a->v10[off + p]);
                float ws = sqrtf(u * u + v * v);
                float g = arp_f16_to_f32(a->gust[off + p]);

                int active_conv = (cape >= 120.0f && (cp_h >= 0.05f || tp_h >= 0.2f)) ||
                                  (cp_h >= 1.0f && tc > 6.0f && (g - ws) >= 6.0f);
                if (!active_conv) {
                    dst_raw[p] = 0u;
                    continue;
                }
                float cape_n = arp_clampf((cape - 120.0f) / 1100.0f, 0.0f, 1.0f);
                float cp_n = arp_clampf((cp_h - 0.4f) / 4.5f, 0.0f, 1.0f);
                float tp_n = arp_clampf((tp_h - 2.0f) / 8.0f, 0.0f, 1.0f);
                float g_n = arp_clampf(((g - ws) - 5.0f) / 8.0f, 0.0f, 1.0f);
                float f_therm = (cape >= 250.0f) ? 1.0f : arp_clampf((tc - 2.0f) / 8.0f, 0.0f, 1.0f);
                float score = (0.45f * cape_n + 0.35f * cp_n + 0.10f * tp_n + 0.20f * g_n) * f_therm;
                dst_raw[p] = (uint8_t)lrintf(arp_clampf(score * 100.0f, 0.0f, 100.0f));
            }
        }
    }

    free(thr_hit);
    free(thr_rh);

    /* 2. Voisinage spatial 3x3 (~30 km) pour la probabilite d'orage */
    #pragma omp parallel for schedule(static)
    for (int32_t s = 0; s < n_fut; ++s) {
        size_t off = (size_t)s * (size_t)n_pts;
        const uint8_t* src = raw_th + off;
        uint8_t* dst = spatial_th + off;

        for (int32_t y = 0; y < n_lat; ++y) {
            int32_t ym = (y > 0) ? (y - 1) : ((n_lat > 1) ? 1 : 0);
            int32_t yp = (y + 1 < n_lat) ? (y + 1) : ((n_lat > 1) ? (n_lat - 2) : 0);
            const uint8_t* rm = src + (size_t)ym * (size_t)n_lon;
            const uint8_t* rc = src + (size_t)y * (size_t)n_lon;
            const uint8_t* rp = src + (size_t)yp * (size_t)n_lon;
            uint8_t* out_r = dst + (size_t)y * (size_t)n_lon;

            for (int32_t x = 0; x < n_lon; ++x) {
                int32_t xm = (x > 0) ? (x - 1) : ((n_lon > 1) ? 1 : 0);
                int32_t xp = (x + 1 < n_lon) ? (x + 1) : ((n_lon > 1) ? (n_lon - 2) : 0);
                uint8_t vals[9] = {
                    rm[xm], rm[x], rm[xp],
                    rc[xm], rc[x], rc[xp],
                    rp[xm], rp[x], rp[xp]
                };
                int sum = 0;
                uint8_t mx = 0;
                for (int k = 0; k < 9; ++k) {
                    sum += vals[k];
                    if (vals[k] > mx) mx = vals[k];
                }
                float mean = (float)sum * (1.0f / 9.0f);
                float sp = 0.65f * (float)mx + 0.35f * mean;
                out_r[x] = (uint8_t)lrintf(arp_clampf(sp, 0.0f, 100.0f));
            }
        }
    }

    /* 3. Lissage temporel +-1h avec anti-bavage sur heures seches + classification WMO */
    #pragma omp parallel for schedule(static)
    for (int32_t s = 0; s < n_fut; ++s) {
        size_t off = (size_t)s * (size_t)n_pts;
        int32_t sp_prev_idx = (s > 0) ? (s - 1) : 0;
        int32_t sp_next_idx = (s + 1 < n_fut) ? (s + 1) : (n_fut - 1);
        const uint8_t* sp_prev = spatial_th + (size_t)sp_prev_idx * (size_t)n_pts;
        const uint8_t* sp_cur = spatial_th + off;
        const uint8_t* sp_next = spatial_th + (size_t)sp_next_idx * (size_t)n_pts;

        for (int32_t p = 0; p < n_pts; ++p) {
            float p_th = 0.25f * (float)sp_prev[p] + 0.50f * (float)sp_cur[p] + 0.25f * (float)sp_next[p];
            float tp_h = a->tp[off + p];
            float cp_h = a->cp[off + p];
            if (tp_h < 0.1f && cp_h < 0.05f) {
                float cap = 0.35f * (float)sp_cur[p];
                if (p_th > cap) p_th = cap;
            }
            uint8_t th_u8 = (uint8_t)lrintf(arp_clampf(p_th, 0.0f, 100.0f));
            a->p_th[off + p] = th_u8;

            float u = arp_f16_to_f32(a->u10[off + p]);
            float v = arp_f16_to_f32(a->v10[off + p]);
            float ws = sqrtf(u * u + v * v);
            float gust = arp_f16_to_f32(a->gust[off + p]);
            if (gust < ws) gust = ws;

            uint8_t lcc_u8 = a->lcc[off + p];
            uint8_t mcc_u8 = a->mcc[off + p];
            uint8_t hcc_u8 = a->hcc[off + p];
            uint8_t tcc_u8 = a->tcc[off + p];
            int has_layers = (lcc_u8 != 255u || mcc_u8 != 255u || hcc_u8 != 255u);

            TmWmoShortInput wi;
            memset(&wi, 0, sizeof(wi));
            wi.temp_c = arp_f16_to_f32(a->t2m[off + p]);
            wi.rh_pct = arp_f16_to_f32(a->rh[off + p]);
            wi.wind_speed = ws;
            wi.gust_speed = gust;
            wi.total_precip = tp_h;
            wi.snow_precip = a->sf[off + p];
            wi.conv_precip = cp_h;
            wi.cape = arp_f16_to_f32(a->cape[off + p]);
            wi.lcc = (lcc_u8 == 255u) ? 0.0f : (float)lcc_u8;
            wi.mcc = (mcc_u8 == 255u) ? 0.0f : (float)mcc_u8;
            wi.hcc = (hcc_u8 == 255u) ? 0.0f : (float)hcc_u8;
            wi.cloud_cover = (tcc_u8 == 255u) ? wi.lcc : (float)tcc_u8;
            wi.has_cloud_layers = has_layers;
            wi.pop = (float)a->pop[off + p];
            wi.thunderstorm_prob = (float)th_u8;

            int32_t wmo = tm_wmo_short_arpege(&wi);
            a->wmo[off + p] = (wmo >= 0 && wmo <= 99) ? (uint8_t)wmo : 255u;
        }
    }

    free(raw_th);
    free(spatial_th);
    return TM_OK;
}

int tm_arpege_short_process_run(
    TmContext* ctx,
    const char* const* grib_paths,
    int32_t n_files,
    int32_t run_hour,
    int64_t reference_00z_ts,
    int32_t unlink_grib_after_read,
    const TmCompactHistoryPoint* past_hist_steps,
    const int32_t* past_slot_to_hist_idx,
    const char* out_bin_path,
    TmCompactHistoryPoint* out_hist_compact,
    int32_t n_hist_keep,
    TmArpegeRunStats* out_stats
) {
    if (!grib_paths || n_files <= 0 || !out_bin_path || run_hour < 0 || run_hour > 23) {
        return TM_ERR_INVALID_ARG;
    }
    int32_t start_idx = 12 + run_hour;
    int32_t n_future = ARPEGE_WINDOW_HOURS - start_idx; /* 60 - run_hour */
    if (n_future < 1 || n_future > 60) {
        return TM_ERR_INVALID_ARG;
    }
    if (n_hist_keep < 0 || n_hist_keep > ARPEGE_WINDOW_HOURS) {
        return TM_ERR_INVALID_ARG;
    }

    int32_t n_threads = (ctx && ctx->n_threads > 0) ? ctx->n_threads : omp_get_max_threads();
    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    double t_start = omp_get_wtime();
    if (out_stats) {
        memset(out_stats, 0, sizeof(*out_stats));
        out_stats->t_min = 1e9f;
        out_stats->t_max = -1e9f;
    }

    TmArpegeArena arena;
    int rc = arena_init(&arena, n_future);
    if (rc != TM_OK) {
        arena_free(&arena);
        return rc;
    }

    /* 1. Decodage GRIB2 CCSDS/libaec 100% C */
    int32_t files_ok = 0, msgs_ok = 0;
    double decode_ms = 0.0;
    rc = tm_arpege_decode_files(
        &arena, grib_paths, n_files, unlink_grib_after_read,
        n_threads, &files_ok, &msgs_ok, &decode_ms
    );
    if (rc != TM_OK) {
        arena_free(&arena);
        return rc;
    }

    /* Verification minimale des champs vitaux */
    if (!arp_has(&arena, ARPEGE_F_T2M, 0) || !arp_has(&arena, ARPEGE_F_TP, 1)) {
        arena_free(&arena);
        return TM_ERR_MISSING_PARAM;
    }

    /* 2. Backfills + desaccumulation anticipative + interpolation CAPE */
    double t1 = omp_get_wtime();
    repair_missing_and_decumulate(&arena);
    double physics_ms = (omp_get_wtime() - t1) * 1000.0;

    /* 3. PoP 3x3 style AROME + Probabilite d'orage 3x3x(+-1h) + WMO */
    double t2 = omp_get_wtime();
    rc = compute_pop_storm_wmo(&arena, n_threads);
    if (rc != TM_OK) {
        arena_free(&arena);
        return rc;
    }
    double pop_storm_ms = (omp_get_wtime() - t2) * 1000.0;

    /* 4. Assemblage 72h par tuiles (L3-friendly) + historique + serialisation Protobuf 3 directe */
    double t3 = omp_get_wtime();
    const char* model_name = "ARPEGE";
    size_t model_len = strlen(model_name);
    int32_t header_len = (int32_t)(10 + 1 + varint_len_u64_local((uint64_t)model_len) + model_len
                                     + 1 + varint_len_u64_local((uint64_t)reference_00z_ts));
    int32_t pt_size = header_len + ARPEGE_WINDOW_HOURS * 33;
    size_t total_bin_bytes = (size_t)ARPEGE_N_PTS * (size_t)pt_size;

    int out_fd = -1;
    uint8_t* out_bin = arpege_open_mmap_out(out_bin_path, total_bin_bytes, &out_fd);
    if (!out_bin) {
        arena_free(&arena);
        return TM_ERR_ALLOC;
    }

    TmShortTermPoint* tile_72 = (TmShortTermPoint*)malloc(
        (size_t)ARPEGE_WINDOW_HOURS * (size_t)ARPEGE_TILE_PTS * sizeof(TmShortTermPoint)
    );
    if (!tile_72) {
        munmap(out_bin, total_bin_bytes);
        close(out_fd);
        arena_free(&arena);
        return TM_ERR_ALLOC;
    }

    int32_t past_filled = 0;
    for (int32_t h = 0; h < start_idx; ++h) {
        if (past_hist_steps && past_slot_to_hist_idx && past_slot_to_hist_idx[h] >= 0) {
            past_filled++;
        }
    }

    float g_tmin = 1e9f, g_tmax = -1e9f, g_popmax = 0.0f, g_tpmax = 0.0f, g_stormmax = 0.0f;

    for (int32_t p0 = 0; p0 < ARPEGE_N_PTS; p0 += ARPEGE_TILE_PTS) {
        int32_t chunk = ARPEGE_N_PTS - p0;
        if (chunk > ARPEGE_TILE_PTS) chunk = ARPEGE_TILE_PTS;

        /* Pre-remplir les coordonnees lat/lon pour les 72 pas (preservees par tm_short_unpack_history) */
        #pragma omp parallel for schedule(static)
        for (int32_t k = 0; k < chunk; ++k) {
            int32_t p = p0 + k;
            int32_t y = p / ARPEGE_N_LON;
            int32_t x = p - y * ARPEGE_N_LON;
            float lat = (float)(ARPEGE_LAT_MAX - (double)y * ARPEGE_STEP_DEG);
            float lon = (float)(ARPEGE_LON_MIN + (double)x * ARPEGE_STEP_DEG);
            for (int32_t h = 0; h < ARPEGE_WINDOW_HOURS; ++h) {
                TmShortTermPoint* pt = &tile_72[(size_t)h * (size_t)chunk + (size_t)k];
                pt->latitude = lat;
                pt->longitude = lon;
                pt->valid_point = 1u;
            }
        }

        /* Heures passees [0 .. start_idx - 1] depuis historique compact */
        #pragma omp parallel for schedule(static)
        for (int32_t h = 0; h < start_idx; ++h) {
            TmShortTermPoint* dst_h = tile_72 + (size_t)h * (size_t)chunk;
            int32_t hidx = (past_hist_steps && past_slot_to_hist_idx) ? past_slot_to_hist_idx[h] : -1;
            if (hidx >= 0) {
                const TmCompactHistoryPoint* src_h =
                    past_hist_steps + (size_t)hidx * (size_t)ARPEGE_N_PTS + (size_t)p0;
                tm_short_unpack_history(src_h, dst_h, chunk, 1);
            } else {
                for (int32_t k = 0; k < chunk; ++k) {
                    TmShortTermPoint* pt = &dst_h[k];
                    pt->wmo_int = -1;
                    pt->probability_of_precip = 0.0f;
                    pt->probability_of_thunderstorm = 0.0f;
                    pt->temperature = 0.0f;
                    pt->apparent_temperature = 0.0f;
                    pt->relative_humidity = 0.0f;
                    pt->pressure = 1013.25f;
                    pt->wind_speed = 0.0f;
                    pt->wind_direction = 0.0f;
                    pt->wind_gust_speed = 0.0f;
                    pt->total_precipitation = 0.0f;
                    pt->precipitation_q90 = 0.0f;
                    pt->precipitation_cond = 0.0f;
                    pt->snow_precipitation = 0.0f;
                    pt->low_cloud_cover = NAN;
                    pt->medium_cloud_cover = NAN;
                    pt->high_cloud_cover = NAN;
                    pt->total_cloud_cover = 0.0f;
                }
            }
        }
        if (n_threads > 0) {
            omp_set_num_threads(n_threads);
        }

        /* Heures futures [start_idx .. 71] : membre 0 deterministe + PoP 3x3 + storm + WMO */
        #pragma omp parallel for schedule(static) reduction(min:g_tmin) reduction(max:g_tmax,g_popmax,g_tpmax,g_stormmax)
        for (int32_t s = 0; s < n_future; ++s) {
            int32_t h = start_idx + s;
            size_t base_off = (size_t)s * (size_t)ARPEGE_N_PTS + (size_t)p0;
            TmShortTermPoint* dst_h = tile_72 + (size_t)h * (size_t)chunk;

            for (int32_t k = 0; k < chunk; ++k) {
                size_t idx = base_off + (size_t)k;
                float t_c = arp_f16_to_f32(arena.t2m[idx]);
                float rh = arp_f16_to_f32(arena.rh[idx]);
                float u = arp_f16_to_f32(arena.u10[idx]);
                float v = arp_f16_to_f32(arena.v10[idx]);
                float ws = 0.0f, wd = 0.0f;
                tm_calc_wind(u, v, &ws, &wd);
                float gust = arp_f16_to_f32(arena.gust[idx]);
                if (gust < ws) gust = ws;
                float app_t = tm_calc_apparent_temp(t_c, rh, ws);
                float tp_h = arena.tp[idx];
                float sf_h = arena.sf[idx];
                float pop_f = (float)arena.pop[idx];
                float th_f = (float)arena.p_th[idx];
                float press = arena.msl[idx];
                uint8_t lcc_u8 = arena.lcc[idx];
                uint8_t mcc_u8 = arena.mcc[idx];
                uint8_t hcc_u8 = arena.hcc[idx];
                uint8_t tcc_u8 = arena.tcc[idx];
                float lcc_f = (lcc_u8 == 255u) ? NAN : (float)lcc_u8;
                float mcc_f = (mcc_u8 == 255u) ? NAN : (float)mcc_u8;
                float hcc_f = (hcc_u8 == 255u) ? NAN : (float)hcc_u8;
                float tcc_f = (tcc_u8 == 255u) ? 0.0f : (float)tcc_u8;
                int32_t wmo = (arena.wmo[idx] == 255u) ? -1 : (int32_t)arena.wmo[idx];

                TmShortTermPoint* pt = &dst_h[k];
                tm_short_fill_point(
                    pt, pt->latitude, pt->longitude, 1u, wmo,
                    pop_f, th_f, t_c, app_t, rh, press,
                    ws, wd, gust,
                    tp_h, tp_h, tp_h, sf_h,
                    lcc_f, mcc_f, hcc_f, tcc_f
                );

                if (t_c < g_tmin) g_tmin = t_c;
                if (t_c > g_tmax) g_tmax = t_c;
                if (pop_f > g_popmax) g_popmax = pop_f;
                if (tp_h > g_tpmax) g_tpmax = tp_h;
                if (th_f > g_stormmax) g_stormmax = th_f;
            }
        }

        /* Garde-fou continuite MSLP sur les heures passees (< 850 hPa ou NaN) */
        for (int32_t h = start_idx - 1; h >= 0; --h) {
            TmShortTermPoint* cur_h = tile_72 + (size_t)h * (size_t)chunk;
            const TmShortTermPoint* nxt_h = tile_72 + (size_t)(h + 1) * (size_t)chunk;
            for (int32_t k = 0; k < chunk; ++k) {
                float p_cur = cur_h[k].pressure;
                if (isnan(p_cur) || p_cur < 850.0f) {
                    float p_nxt = nxt_h[k].pressure;
                    cur_h[k].pressure = (!isnan(p_nxt) && p_nxt >= 850.0f) ? p_nxt : 1013.25f;
                }
            }
        }

        /* Compactage de l'historique glissant */
        if (out_hist_compact && n_hist_keep > 0) {
            #pragma omp parallel for schedule(static)
            for (int32_t h = 0; h < n_hist_keep; ++h) {
                tm_short_pack_history(
                    tile_72 + (size_t)h * (size_t)chunk,
                    out_hist_compact + (size_t)h * (size_t)ARPEGE_N_PTS + (size_t)p0,
                    chunk, 1
                );
            }
            if (n_threads > 0) {
                omp_set_num_threads(n_threads);
            }
        }

        /* Serialisation Protobuf 3 directe dans mmap arpege_short_term.bin (temp_scale = 2.0f -> 0.5°C) */
        TmSerializeResult sres;
        rc = tm_serialize_short_term_buf(
            tile_72, TM_LAYOUT_STEP_POINTS,
            ARPEGE_WINDOW_HOURS, chunk, 0,
            model_name, reference_00z_ts,
            2.0f, 0,
            out_bin + (size_t)p0 * (size_t)pt_size,
            (size_t)chunk * (size_t)pt_size,
            n_threads, &sres
        );
        if (rc != TM_OK) {
            free(tile_72);
            munmap(out_bin, total_bin_bytes);
            close(out_fd);
            arena_free(&arena);
            return rc;
        }
    }

    free(tile_72);
    munmap(out_bin, total_bin_bytes);
#ifdef POSIX_FADV_DONTNEED
    posix_fadvise(out_fd, 0, 0, POSIX_FADV_DONTNEED);
#endif
    close(out_fd);
    arena_free(&arena);

    double assemble_ms = (omp_get_wtime() - t3) * 1000.0;
    double total_ms = (omp_get_wtime() - t_start) * 1000.0;

    if (out_stats) {
        out_stats->decode_ms = decode_ms;
        out_stats->physics_ms = physics_ms;
        out_stats->pop_storm_ms = pop_storm_ms;
        out_stats->assemble_serialize_ms = assemble_ms;
        out_stats->total_ms = total_ms;
        out_stats->n_files_decoded = files_ok;
        out_stats->n_messages_decoded = msgs_ok;
        out_stats->n_steps_future = n_future;
        out_stats->past_hours_filled = past_filled;
        out_stats->point_byte_size = pt_size;
        out_stats->total_bin_bytes = (int64_t)total_bin_bytes;
        out_stats->t_min = g_tmin;
        out_stats->t_max = g_tmax;
        out_stats->pop_max = g_popmax;
        out_stats->tp_max = g_tpmax;
        out_stats->storm_max = g_stormmax;
    }
    return TM_OK;
}
