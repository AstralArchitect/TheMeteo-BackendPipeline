#ifndef THEMETEO_ARPEGE_SHORT_INTERNAL_H
#define THEMETEO_ARPEGE_SHORT_INTERNAL_H

#include <stddef.h>
#include <stdint.h>
#include "themeteo_api.h"
#include "themeteo_grib.h"

#if defined(__F16C__)
#include <immintrin.h>
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define ARPEGE_N_LAT 521
#define ARPEGE_N_LON 741
#define ARPEGE_N_PTS (ARPEGE_N_LAT * ARPEGE_N_LON) /* 386061 */
#define ARPEGE_LAT_MAX 72.0
#define ARPEGE_LAT_MIN 20.0
#define ARPEGE_LON_MIN (-32.0)
#define ARPEGE_LON_MAX 42.0
#define ARPEGE_STEP_DEG 0.1
#define ARPEGE_WINDOW_HOURS 72
#define ARPEGE_MAX_RAW_STEPS 64
#define ARPEGE_TILE_PTS 512

typedef enum {
    ARPEGE_F_T2M = 0,
    ARPEGE_F_RH,
    ARPEGE_F_U10,
    ARPEGE_F_V10,
    ARPEGE_F_GUST,
    ARPEGE_F_CAPE,
    ARPEGE_F_MSL,
    ARPEGE_F_TP,
    ARPEGE_F_SF,
    ARPEGE_F_CP,
    ARPEGE_F_TCC,
    ARPEGE_F_LCC,
    ARPEGE_F_MCC,
    ARPEGE_F_HCC,
    ARPEGE_F_COUNT
} ArpegeFieldId;

typedef struct {
    int32_t max_step;      /* 60 - run_hour */
    int32_t n_raw_steps;   /* max_step + 1 (<= 61) */
    int32_t n_future;      /* 60 - run_hour (<= 60) */
    int32_t n_pts;         /* ARPEGE_N_PTS */

    /* Champs Float32 (zero annulation lors de la desaccumulation cum[s+1]-cum[s]) */
    float* tp;
    float* sf;
    float* cp;
    float* msl;

    /* Champs Float16 compacts (F16C) : 2 octets/pt */
    uint16_t* t2m;
    uint16_t* rh;
    uint16_t* u10;
    uint16_t* v10;
    uint16_t* gust;
    uint16_t* cape;

    /* Champs uint8 compacts : 1 octet/pt (255 = manquant pour les nuages / WMO) */
    uint8_t* tcc;
    uint8_t* lcc;
    uint8_t* mcc;
    uint8_t* hcc;
    uint8_t* pop;
    uint8_t* p_th;
    uint8_t* wmo;

    /* Flags de presence [ARPEGE_F_COUNT * n_raw_steps] */
    uint8_t* has_field;
} TmArpegeArena;

static inline uint16_t arp_f32_to_f16(float f) {
#if defined(__F16C__)
    return (uint16_t)_cvtss_sh(f, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
#else
    union { float f; uint32_t u; } v = { f };
    uint32_t x = v.u;
    uint32_t sign = (x >> 16) & 0x8000u;
    int32_t exp = (int32_t)((x >> 23) & 0xFFu) - 127 + 15;
    uint32_t mant = x & 0x007FFFFFu;
    if (exp <= 0) {
        if (exp < -10) return (uint16_t)sign;
        mant = (mant | 0x00800000u) >> (1 - exp);
        return (uint16_t)(sign | ((mant + 0x00001000u) >> 13));
    }
    if (exp >= 31) {
        return (uint16_t)(sign | 0x7C00u);
    }
    return (uint16_t)(sign | ((uint32_t)exp << 10) | ((mant + 0x00001000u) >> 13));
#endif
}

static inline float arp_f16_to_f32(uint16_t h) {
#if defined(__F16C__)
    return _cvtsh_ss(h);
#else
    uint32_t sign = ((uint32_t)h & 0x8000u) << 16;
    uint32_t exp = (h >> 10) & 0x1Fu;
    uint32_t mant = h & 0x03FFu;
    uint32_t u;
    if (exp == 0) {
        if (mant == 0) {
            u = sign;
        } else {
            exp = 1;
            while ((mant & 0x0400u) == 0) {
                mant <<= 1;
                exp--;
            }
            mant &= 0x03FFu;
            u = sign | ((exp + 127 - 15) << 23) | (mant << 13);
        }
    } else if (exp == 31) {
        u = sign | 0x7F800000u | (mant << 13);
    } else {
        u = sign | ((exp + 127 - 15) << 23) | (mant << 13);
    }
    union { uint32_t u; float f; } out = { u };
    return out.f;
#endif
}

static inline float arp_clampf(float v, float lo, float hi) {
    return (v < lo) ? lo : ((v > hi) ? hi : v);
}

static inline uint8_t arp_has(const TmArpegeArena* a, ArpegeFieldId f, int32_t s) {
    return a->has_field[(size_t)f * (size_t)a->n_raw_steps + (size_t)s];
}

static inline void arp_set_has(TmArpegeArena* a, ArpegeFieldId f, int32_t s, uint8_t v) {
    a->has_field[(size_t)f * (size_t)a->n_raw_steps + (size_t)s] = v;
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
);

void tm_arpege_compute_pop_3x3_slice(
    const float* tp_1h,
    const float* rh_pct,
    const uint8_t* lcc_pct,
    int32_t n_lat,
    int32_t n_lon,
    float* hit_scratch,
    uint8_t* out_pop_u8
);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_ARPEGE_SHORT_INTERNAL_H */
