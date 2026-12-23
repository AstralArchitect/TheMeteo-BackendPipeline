#define _POSIX_C_SOURCE 200809L
#include "context_internal.h"

#include <omp.h>
#include <stdlib.h>
#include <string.h>

void* tm_aligned_alloc(size_t alignment, size_t size) {
    if (size == 0) {
        size = alignment;
    }
    void* ptr = NULL;
    if (posix_memalign(&ptr, alignment, size) != 0) {
        return NULL;
    }
    return ptr;
}

void tm_aligned_free(void* ptr) {
    free(ptr);
}

TmContext* tm_ctx_create(int32_t max_points, int32_t max_ens_members, int32_t n_threads) {
    if (max_points <= 0 || max_ens_members < 0 || max_ens_members > 128) {
        return NULL;
    }

    TmContext* ctx = (TmContext*)calloc(1, sizeof(TmContext));
    if (!ctx) {
        return NULL;
    }

    ctx->max_points = max_points;
    ctx->max_ens_members = max_ens_members;
    ctx->n_threads = (n_threads > 0) ? n_threads : omp_get_max_threads();
    omp_set_num_threads(ctx->n_threads);

    size_t pts_bytes = (size_t)max_points * sizeof(float);
    size_t ens_bytes = (size_t)max_ens_members * pts_bytes;
    size_t ens_f16_bytes = (size_t)max_ens_members * (size_t)max_points * sizeof(uint16_t);

    /* Buffers d'etat inter-steps */
    ctx->prev_tp_det = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->prev_sf_det = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    if (max_ens_members > 0) {
        ctx->prev_tp_ens = (uint16_t*)tm_aligned_alloc(TM_ALIGN_BYTES, ens_f16_bytes);
        ctx->tp_ens = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, ens_bytes);
    }

    /* Arenes de travail par step */
    ctx->t2m = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->d2m = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->u10 = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->v10 = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->msl = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->gust = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->tp_det = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->sf_det = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->tcc = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->lcc = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->mcc = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->hcc = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->mucape = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->t850 = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->t500 = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->w700 = (float*)tm_aligned_alloc(TM_ALIGN_BYTES, pts_bytes);
    ctx->decode_scratch = (uint16_t*)tm_aligned_alloc(
        TM_ALIGN_BYTES, (size_t)ctx->n_threads * (size_t)max_points * sizeof(uint16_t)
    );

    if (!ctx->prev_tp_det || !ctx->prev_sf_det ||
        (max_ens_members > 0 && (!ctx->prev_tp_ens || !ctx->tp_ens)) ||
        !ctx->t2m || !ctx->d2m || !ctx->u10 || !ctx->v10 || !ctx->msl ||
        !ctx->gust || !ctx->tp_det || !ctx->sf_det || !ctx->tcc ||
        !ctx->lcc || !ctx->mcc || !ctx->hcc || !ctx->mucape ||
        !ctx->t850 || !ctx->t500 || !ctx->w700 || !ctx->decode_scratch) {
        tm_ctx_destroy(ctx);
        return NULL;
    }

    tm_ctx_reset_run(ctx);
    return ctx;
}

void tm_ctx_destroy(TmContext* ctx) {
    if (!ctx) {
        return;
    }
    tm_aligned_free(ctx->lat_table);
    tm_aligned_free(ctx->lon_table);
    tm_aligned_free(ctx->active_indices);
    tm_aligned_free(ctx->prev_tp_det);
    tm_aligned_free(ctx->prev_sf_det);
    tm_aligned_free(ctx->prev_tp_ens);
    tm_aligned_free(ctx->t2m);
    tm_aligned_free(ctx->d2m);
    tm_aligned_free(ctx->u10);
    tm_aligned_free(ctx->v10);
    tm_aligned_free(ctx->msl);
    tm_aligned_free(ctx->gust);
    tm_aligned_free(ctx->tp_det);
    tm_aligned_free(ctx->sf_det);
    tm_aligned_free(ctx->tcc);
    tm_aligned_free(ctx->lcc);
    tm_aligned_free(ctx->mcc);
    tm_aligned_free(ctx->hcc);
    tm_aligned_free(ctx->mucape);
    tm_aligned_free(ctx->t850);
    tm_aligned_free(ctx->t500);
    tm_aligned_free(ctx->w700);
    tm_aligned_free(ctx->tp_ens);
    tm_aligned_free(ctx->ens_buf_b);
    tm_aligned_free(ctx->prev_sf_ens);
    tm_aligned_free(ctx->decode_scratch);
    free(ctx);
}

void tm_ctx_reset_run(TmContext* ctx) {
    if (!ctx) {
        return;
    }
    size_t pts_bytes = (size_t)ctx->max_points * sizeof(float);
    ctx->has_prev_step = 0;
    ctx->has_prev_ens = 0;
    ctx->has_prev_sf_ens = 0;
    if (ctx->prev_tp_det) {
        memset(ctx->prev_tp_det, 0, pts_bytes);
    }
    if (ctx->prev_sf_det) {
        memset(ctx->prev_sf_det, 0, pts_bytes);
    }
    if (ctx->prev_tp_ens && ctx->max_ens_members > 0) {
        memset(ctx->prev_tp_ens, 0, (size_t)ctx->max_ens_members * (size_t)ctx->max_points * sizeof(uint16_t));
    }
    if (ctx->prev_sf_ens && ctx->max_ens_members > 0) {
        memset(ctx->prev_sf_ens, 0, (size_t)ctx->max_ens_members * (size_t)ctx->max_points * sizeof(uint16_t));
    }
}

int tm_ctx_set_active_mask(TmContext* ctx, const int32_t* active_indices, int32_t n_active) {
    if (!ctx) {
        return TM_ERR_INVALID_ARG;
    }
    tm_aligned_free(ctx->active_indices);
    ctx->active_indices = NULL;
    ctx->n_active = 0;

    if (!active_indices || n_active <= 0) {
        return TM_OK;
    }
    if (n_active > ctx->max_points) {
        return TM_ERR_INVALID_ARG;
    }
    ctx->active_indices = (int32_t*)tm_aligned_alloc(TM_ALIGN_BYTES, (size_t)n_active * sizeof(int32_t));
    if (!ctx->active_indices) {
        return TM_ERR_ALLOC;
    }
    memcpy(ctx->active_indices, active_indices, (size_t)n_active * sizeof(int32_t));
    ctx->n_active = n_active;
    return TM_OK;
}

const char* tm_strerror(int err_code) {
    switch (err_code) {
        case TM_OK: return "OK";
        case TM_ERR_INVALID_ARG: return "Argument invalide";
        case TM_ERR_ALLOC: return "Echec d'allocation memoire";
        case TM_ERR_GRIB_SCAN: return "Aucun message GRIB2 valide trouve dans le tampon";
        case TM_ERR_GRIB_DECODE: return "Erreur libeccodes lors du decodage GRIB2";
        case TM_ERR_GRID_MISMATCH: return "Incoherence de dimensions de grille ou capacite depassee";
        case TM_ERR_MISSING_PARAM: return "Parametre meteorologique vital absent du GRIB2";
        default: return "Erreur inconnue";
    }
}
