#ifndef AROME_ALT_INTERNAL_H
#define AROME_ALT_INTERNAL_H

#include <stdint.h>
#include <stddef.h>
#include <pthread.h>

#include "themeteo_api.h"

/* Full AROME 0.025° grid (EURW1S40) */
#define AA_FULL_N_LAT 717
#define AA_FULL_N_LON 1121
#define AA_FULL_N_POINTS (AA_FULL_N_LAT * AA_FULL_N_LON) /* 803,757 */

#define AA_LAT_MAX 55.4
#define AA_LAT_MIN 37.5
#define AA_LON_MIN (-12.0)
#define AA_LON_MAX 16.0
#define AA_LOW_RES 0.025

/* HIGH 0.1° subgrid: exact stride-4 of 0.025° (y=0,4..716, x=0,4..1120) */
#define AA_HIGH_STRIDE 4
#define AA_HIGH_N_LAT (((AA_FULL_N_LAT - 1) / AA_HIGH_STRIDE) + 1) /* 180 */
#define AA_HIGH_N_LON (((AA_FULL_N_LON - 1) / AA_HIGH_STRIDE) + 1) /* 281 */
#define AA_HIGH_N_POINTS (AA_HIGH_N_LAT * AA_HIGH_N_LON)           /* 50,580 */
#define AA_HIGH_RES 0.1

/* Fixed 52-hour window: H00..H+51 relative to 00:00 UTC of run day */
#define AA_N_HOURS 52
#define AA_FIRST_STEP_HOUR 0

/* Vertical levels */
#define AA_LOW_N_LEVELS 12
#define AA_HIGH_N_LEVELS 9

/* Per-level byte widths */
#define AA_METEO_LEVEL_BYTES 5 /* u_kt, v_kt, t_q, rh_pct, cc_pct */
#define AA_AERO_LEVEL_BYTES  3 /* clwc_q, tke_q, hydro_4b4b */
#define AA_HEADER_BYTES      16

/* Protobuf wire overhead for fixed fields:
 *   AltProfileMeteoPayload: tag1(0x0A)+len(0x10)+hdr(16) + tag2(0x12)+varint2(cube_len)+cube_len
 *   AltProfileAeroPayload:  tag1(0x0A)+varint2(cube_len)+cube_len
 * For cube_len in [128..16383], varint length is exactly 2 bytes.
 */
#define AA_LOW_METEO_CUBE_BYTES  (AA_N_HOURS * AA_LOW_N_LEVELS * AA_METEO_LEVEL_BYTES) /* 3120 */
#define AA_LOW_AERO_CUBE_BYTES   (AA_N_HOURS * AA_LOW_N_LEVELS * AA_AERO_LEVEL_BYTES)  /* 1872 */
#define AA_LOW_METEO_HDR_OFF     2
#define AA_LOW_METEO_CUBE_OFF    (2 + AA_HEADER_BYTES + 3) /* 21 */
#define AA_LOW_METEO_WIRE_BYTES  (AA_LOW_METEO_CUBE_OFF + AA_LOW_METEO_CUBE_BYTES)     /* 3141 */
#define AA_LOW_AERO_CUBE_OFF     3
#define AA_LOW_AERO_WIRE_BYTES   (AA_LOW_AERO_CUBE_OFF + AA_LOW_AERO_CUBE_BYTES)       /* 1875 */
#define AA_LOW_POINT_BYTES       (AA_LOW_METEO_WIRE_BYTES + AA_LOW_AERO_WIRE_BYTES)    /* 5016 */

#define AA_HIGH_METEO_CUBE_BYTES (AA_N_HOURS * AA_HIGH_N_LEVELS * AA_METEO_LEVEL_BYTES) /* 2340 */
#define AA_HIGH_AERO_CUBE_BYTES  (AA_N_HOURS * AA_HIGH_N_LEVELS * AA_AERO_LEVEL_BYTES)  /* 1404 */
#define AA_HIGH_METEO_HDR_OFF    2
#define AA_HIGH_METEO_CUBE_OFF   (2 + AA_HEADER_BYTES + 3) /* 21 */
#define AA_HIGH_METEO_WIRE_BYTES (AA_HIGH_METEO_CUBE_OFF + AA_HIGH_METEO_CUBE_BYTES)    /* 2361 */
#define AA_HIGH_AERO_CUBE_OFF    3
#define AA_HIGH_AERO_WIRE_BYTES  (AA_HIGH_AERO_CUBE_OFF + AA_HIGH_AERO_CUBE_BYTES)      /* 1407 */
#define AA_HIGH_POINT_BYTES      (AA_HIGH_METEO_WIRE_BYTES + AA_HIGH_AERO_WIRE_BYTES)   /* 3768 */

#define AA_LOW_SECTION_OFFSET    0LL
#define AA_LOW_SECTION_BYTES     ((int64_t)AA_FULL_N_POINTS * (int64_t)AA_LOW_POINT_BYTES)   /* 4,031,645,112 */
#define AA_HIGH_SECTION_OFFSET   AA_LOW_SECTION_BYTES
#define AA_HIGH_SECTION_BYTES    ((int64_t)AA_HIGH_N_POINTS * (int64_t)AA_HIGH_POINT_BYTES)  /* 190,585,440 */
#define AA_TOTAL_BIN_BYTES       (AA_LOW_SECTION_BYTES + AA_HIGH_SECTION_BYTES)              /* 4,222,230,552 */

/* Header flags */
#define AA_FLAG_HIGH_PL          (1u << 0)
#define AA_FLAG_HAS_OROG         (1u << 1)
#define AA_FLAG_HAS_CC           (1u << 2)
#define AA_FLAG_HAS_AERO_SUFFIX  (1u << 3)

/* Quantization scales */
#define AA_MS_TO_KT              1.9438444924406048
#define AA_CLWC_QUAD_SCALE       0.0001
#define AA_TKE_QUAD_SCALE        0.0005

/* Planar per-block staging for LOW (eliminates 5KB-stride mmap thrashing) */
#define AA_MAX_STAGE_SLOTS       8

/* Internal writer state */
struct TmAromeAltWriter {
    int fd;
    uint8_t* map_ptr;
    size_t map_size;
    uint32_t run_ts_utc;
    int32_t run_hour;
    int32_t n_threads;
    pthread_mutex_t lock;
    TmAromeAltStats stats;
    double t_open_start_s;
    /* Active LOW planar staging block [var][slot_rel][lvl][p] */
    int32_t stage_slot_start;
    int32_t stage_slot_count;
    uint8_t* stage_u;
    uint8_t* stage_v;
    uint8_t* stage_t;
    uint8_t* stage_rh;
    uint8_t* stage_cc;
    uint8_t* stage_clwc;
    uint8_t* stage_tke;
    uint8_t* stage_rain;
    uint8_t* stage_snow;
};

#endif /* AROME_ALT_INTERNAL_H */
