#ifndef THEMETEO_CONTEXT_INTERNAL_H
#define THEMETEO_CONTEXT_INTERNAL_H

#include <stddef.h>
#include <stdint.h>
#include "themeteo_api.h"

#define TM_ALIGN_BYTES 64
#define TM_TILE_SIZE 1024

struct TmContext {
    int32_t max_points;
    int32_t max_ens_members;
    int32_t n_threads;

    /* Geometrie courante de la grille */
    int32_t n_lat;
    int32_t n_lon;
    int32_t n_points;
    int grid_initialized;
    double lat_first;
    double lat_last;
    double lon_first;
    double lon_last;
    float* lat_table;
    float* lon_table;

    /* Masque d'indices actifs optionnel (maillage variable) */
    int32_t* active_indices;
    int32_t n_active;

    /* Etat persistant inter-echeances pour de-cumulation */
    int has_prev_step;
    int has_prev_ens;
    int has_prev_sf_ens;
    float* prev_tp_det;
    float* prev_sf_det;
    uint16_t* prev_tp_ens; /* [max_ens_members * max_points] en Float16 F16C */
    uint16_t* prev_sf_ens; /* [max_ens_members * max_points] alloue paresseusement (mid-term) */

    /* Arenes de travail alignees (zero malloc par step) */
    float* t2m;
    float* d2m;
    float* u10;
    float* v10;
    float* msl;
    float* gust;
    float* tp_det;
    float* sf_det;
    float* tcc;
    float* lcc;
    float* mcc;
    float* hcc;
    float* mucape;
    float* t850;
    float* t500;
    float* w700;
    float* tp_ens;            /* [max_ens_members * max_points] (ens_buf_a) */
    float* ens_buf_b;         /* [max_ens_members * max_points] alloue paresseusement (mid-term) */
    uint16_t* decode_scratch; /* [n_threads * max_points] pre-alloue pour libaec */
};

void* tm_aligned_alloc(size_t alignment, size_t size);
void tm_aligned_free(void* ptr);

#endif /* THEMETEO_CONTEXT_INTERNAL_H */
