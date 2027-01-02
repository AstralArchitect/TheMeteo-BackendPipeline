#ifndef THEMETEO_API_H
#define THEMETEO_API_H

#include <stddef.h>
#include <stdint.h>
#include "themeteo_types.h"

#ifdef __cplusplus
extern "C" {
#endif

typedef struct TmContext TmContext;

/**
 * Cree un contexte persistant pour un run complet (zero malloc pendant la boucle des steps).
 * n_threads <= 0 utilise le nombre de threads OpenMP par defaut.
 */
TmContext* tm_ctx_create(int32_t max_points, int32_t max_ens_members, int32_t n_threads);

/**
 * Libere le contexte et toutes ses arenes memoire alignees.
 */
void tm_ctx_destroy(TmContext* ctx);

/**
 * Reinitialise les accumulateurs inter-echeances (prev_tp_det, prev_sf_det, prev_tp_ens)
 * au demarrage d'un nouveau run.
 */
void tm_ctx_reset_run(TmContext* ctx);

/**
 * Definit un masque d'indices actifs (ex: maillage variable terres+iles / oceans).
 * Si active_indices == NULL ou n_active <= 0, toute la grille est traitee.
 */
int tm_ctx_set_active_mask(TmContext* ctx, const int32_t* active_indices, int32_t n_active);

/**
 * Decode une echeance IFS Short 0.1° depuis des tampons GRIB2 en RAM et ecrit
 * directement dans out_points (contrat FINAL_WEATHER_POINT_DTYPE, 81 octets/point).
 */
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
);

/**
 * Interpole temporellement une tranche court terme 3h -> 1h (OpenMP).
 * src_3h : (n_steps_3h, n_points), dst_72 : (target_window_hours, n_points).
 */
int tm_short_interpolate_3h_to_1h(
    const TmShortTermPoint* src_3h,
    int32_t n_steps_3h,
    int32_t n_points,
    int32_t max_step_hours,
    int32_t start_hour_idx,
    int32_t run_hour,
    int32_t target_window_hours,
    TmShortTermPoint* dst_72,
    int32_t n_threads
);

/**
 * Compacte n_points TmShortTermPoint (81B) -> TmCompactHistoryPoint (32B) avec OpenMP + F16C.
 */
int tm_short_pack_history(
    const TmShortTermPoint* src,
    TmCompactHistoryPoint* dst,
    int32_t n_points,
    int32_t n_threads
);

/**
 * Decompacte n_points TmCompactHistoryPoint (32B) -> TmShortTermPoint (81B) avec OpenMP + F16C
 * tout en preservant dst[p].latitude et dst[p].longitude.
 */
int tm_short_unpack_history(
    const TmCompactHistoryPoint* src,
    TmShortTermPoint* dst,
    int32_t n_points,
    int32_t n_threads
);

/**
 * Decode une echeance IFS Moyen Terme (50 membres enfo/pf -> centiles P10/P50/P90)
 * depuis un tampon GRIB2 en RAM et ecrit dans out_points (66 octets/point).
 */
int tm_ifs_mid_parse_step(
    TmContext* ctx,
    int32_t step_hours,
    float dt_hours,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmMediumTermPoint* out_points,
    int32_t out_capacity,
    TmStepStats* out_stats
);

/**
 * Finalise une grille moyen terme : interpolation temporelle (3h/6h -> 3h uniforme),
 * decalage anticipatif de 3h sur les precipitations et reevaluation WMO.
 */
int tm_mid_finalize_3h_grid(
    const TmMediumTermPoint* src,
    const int32_t* src_steps,
    int32_t n_src_steps,
    int32_t n_points,
    const int32_t* target_steps,
    int32_t n_target_steps,
    TmMediumTermPoint* dst,
    int32_t n_threads
);

/**
 * Diagnostics et metriques de performance d'un run ARPEGE Europe 0.1° traite en C.
 */
typedef struct {
    double decode_ms;
    double physics_ms;
    double pop_storm_ms;
    double assemble_serialize_ms;
    double total_ms;
    int32_t n_files_decoded;
    int32_t n_messages_decoded;
    int32_t n_steps_future;
    int32_t past_hours_filled;
    int32_t point_byte_size;
    int64_t total_bin_bytes;
    float t_min;
    float t_max;
    float pop_max;
    float tp_max;
    float storm_max;
} TmArpegeRunStats;

/**
 * Traite un run deterministe ARPEGE Europe 0.1° (EURAT01, 521x741) 100% en C :
 * decodage GRIB2 CCSDS/libaec mmap, desaccumulation anticipative, physique,
 * PoP spatiale 3x3 style AROME, probabilite d'orage 3x3x(+-1h), WMO physique,
 * assemblage 72h avec historique compact, et serialisation Protobuf 3 directe.
 */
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
);

/**
 * Ecrivain persistant mmap + OpenMP pour le binaire O(1) arome_alt.bin
 * (section LOW 0.025° 12 niveaux AGL + section HIGH 0.1° 9 niveaux PL, 52 pas horaires).
 */
typedef struct TmAromeAltWriter TmAromeAltWriter;

typedef enum {
    TM_AROME_ALT_PKG_SP2 = 0,
    TM_AROME_ALT_PKG_HP1 = 1,
    TM_AROME_ALT_PKG_HP2 = 2,
    TM_AROME_ALT_PKG_IP1 = 3,
    TM_AROME_ALT_PKG_IP2 = 4,
    TM_AROME_ALT_PKG_IP4 = 5
} TmAromeAltPkgId;

typedef struct {
    double init_ms;
    double decode_ms;
    double scatter_ms;
    double total_ms;
    int32_t n_messages_ingested;
    int32_t n_messages_skipped;
    int32_t has_orog;
    int64_t low_offset_bytes;
    int32_t low_meteo_bytes;
    int32_t low_aero_bytes;
    int32_t low_point_bytes;
    int64_t high_offset_bytes;
    int32_t high_meteo_bytes;
    int32_t high_aero_bytes;
    int32_t high_point_bytes;
    int64_t total_bin_bytes;
    float t_min;
    float t_max;
} TmAromeAltStats;

TmAromeAltWriter* tm_arome_alt_open(
    const char* out_bin_path,
    uint32_t run_ts_utc,
    int32_t run_hour,
    int32_t n_threads
);

int tm_arome_alt_ingest_grib_msg(
    TmAromeAltWriter* writer,
    int32_t pkg_id,
    const uint8_t* msg_buf,
    size_t msg_len
);

int tm_arome_alt_ingest_grib_file(
    TmAromeAltWriter* writer,
    int32_t pkg_id,
    const char* grib_path,
    int32_t unlink_after
);

int tm_arome_alt_begin_low_block(
    TmAromeAltWriter* writer,
    int32_t slot_start,
    int32_t slot_count
);

int tm_arome_alt_flush_low_block(
    TmAromeAltWriter* writer
);

int tm_arome_alt_close(
    TmAromeAltWriter* writer,
    TmAromeAltStats* out_stats
);

/**
 * Retourne un libelle lisible pour un code d'erreur TmErrorCode.
 */
const char* tm_strerror(int err_code);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_API_H */
