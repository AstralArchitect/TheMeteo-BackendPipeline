#ifndef THEMETEO_SERIALIZER_H
#define THEMETEO_SERIALIZER_H

#include <stddef.h>
#include <stdint.h>
#include "themeteo_types.h"

#ifdef __cplusplus
extern "C" {
#endif

/**
 * Serialise une grille Court Terme (AROME, IFS 0.25°, IFS 0.1° ou maillage variable)
 * directement en Protobuf 3 dans un tampon memoire pre-alloue (ex: tranche streaming).
 */
int tm_serialize_short_term_buf(
    const TmShortTermPoint* grid,
    int32_t layout,
    int32_t dim0,
    int32_t dim1,
    int32_t dim2,
    const char* model_name,
    int64_t reference_00z_ts,
    float temp_scale,
    int32_t sanitize_valid_wind,
    uint8_t* out_buf,
    size_t out_buf_bytes,
    int32_t n_threads,
    TmSerializeResult* out_res
);

/**
 * Serialise une grille Court Terme (AROME, IFS 0.25°, IFS 0.1° ou maillage variable)
 * directement en Protobuf 3 dans un fichier binaire via mmap + OpenMP + F16C.
 */
int tm_serialize_short_term_bin(
    const TmShortTermPoint* grid,
    int32_t layout,
    int32_t dim0,
    int32_t dim1,
    int32_t dim2,
    const char* model_name,
    int64_t reference_00z_ts,
    float temp_scale,
    int32_t sanitize_valid_wind,
    const char* out_bin_path,
    int32_t n_threads,
    TmSerializeResult* out_res
);

/**
 * Serialise une grille Moyen Terme (ex: IFS 0.1° maillage variable)
 * directement en Protobuf 3 (ExtendedForecastPointPayload sans long terme) dans un tampon pre-alloue.
 */
int tm_serialize_medium_term_buf(
    const TmMediumTermPoint* med_grid,
    int32_t n_steps,
    int32_t n_points,
    int64_t reference_00z_ts,
    const int32_t* hour_offsets,
    uint8_t* out_buf,
    size_t out_buf_bytes,
    int32_t n_threads,
    TmSerializeResult* out_res
);

/**
 * Serialise le conteneur binaire Etendu (IFS Moyen Terme + AIFS Long Terme optionnel)
 * directement en Protobuf 3 dans un fichier binaire via mmap + OpenMP + F16C.
 */
int tm_serialize_extended_bin(
    const TmMediumTermPoint* med_grid,
    int32_t n_steps,
    int32_t n_lat,
    int32_t n_lon,
    const TmAifsScenario* aifs_grid,
    int32_t n_long_days,
    int64_t reference_00z_ts,
    const int32_t* hour_offsets,
    int32_t run_hour,
    double lat_max,
    double lon_min,
    double grid_step_deg,
    const char* out_bin_path,
    int32_t n_threads,
    TmSerializeResult* out_res
);

typedef struct TmMediumBinStream TmMediumBinStream;

/**
 * Ouvre un flux d'ecriture directe au fil de l'eau vers un .bin Moyen Terme (mmap).
 * Elimine completement data_mid_raw.npy en interpolant (6h->3h), decalant les precipitations
 * de 3h et recalculant le WMO directement dans le .bin.
 */
TmMediumBinStream* tm_med_stream_open(
    const char* out_bin_path,
    int32_t n_points,
    int64_t reference_00z_ts,
    const int32_t* target_steps,
    const int32_t* hour_offsets,
    int32_t n_target_steps,
    int32_t n_threads,
    TmSerializeResult* out_layout
);

int tm_med_stream_push_step(
    TmMediumBinStream* st,
    int32_t step_hours,
    const TmMediumTermPoint* pts,
    int32_t n_points
);

int tm_med_stream_finish(
    TmMediumBinStream* st,
    TmSerializeResult* out_res
);

void tm_med_stream_abort(TmMediumBinStream* st);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_SERIALIZER_H */
