#define _GNU_SOURCE
#include "arome_alt_internal.h"

#include <errno.h>
#include <fcntl.h>
#include <libaec.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

_Static_assert(AA_LOW_METEO_WIRE_BYTES == 3141, "LOW meteo wire size must be 3141");
_Static_assert(AA_LOW_AERO_WIRE_BYTES == 1875, "LOW aero wire size must be 1875");
_Static_assert(AA_LOW_POINT_BYTES == 5016, "LOW point size must be 5016");
_Static_assert(AA_HIGH_METEO_WIRE_BYTES == 2361, "HIGH meteo wire size must be 2361");
_Static_assert(AA_HIGH_AERO_WIRE_BYTES == 1407, "HIGH aero wire size must be 1407");
_Static_assert(AA_HIGH_POINT_BYTES == 3768, "HIGH point size must be 3768");
_Static_assert(AA_TOTAL_BIN_BYTES == 4222230552LL, "Total bin size must be 4222230552");

static const int32_t LOW_AGL_LEVELS_M[AA_LOW_N_LEVELS] = {
    35, 75, 150, 250, 375, 500, 750, 1000, 1250, 1500, 2000, 3000
};

static const int32_t HIGH_PL_LEVELS_HPA[AA_HIGH_N_LEVELS] = {
    850, 700, 600, 500, 400, 350, 300, 250, 200
};

static const float HIGH_WIND_SCALE_KT[AA_HIGH_N_LEVELS] = {
    1.0f, 2.0f, 2.0f, 2.0f, 2.0f, 2.0f, 2.0f, 2.0f, 2.0f
};

/* Exact thresholds from aero_proto/constants.py HYDRO_4BIT_THRESHOLDS_GKG */
static const float HYDRO_THRESHOLDS_GKG[16] = {
    0.0f, 0.005f, 0.015f, 0.03f, 0.06f, 0.1f, 0.2f, 0.35f,
    0.55f, 0.85f, 1.2f, 1.8f, 2.5f, 3.5f, 5.0f, 7.0f
};

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec * 1e-6;
}

static inline uint16_t read_be16(const uint8_t* p) {
    return (uint16_t)(((uint16_t)p[0] << 8) | (uint16_t)p[1]);
}

static inline uint32_t read_be32(const uint8_t* p) {
    return ((uint32_t)p[0] << 24) |
           ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  |
           ((uint32_t)p[3]);
}

static inline uint64_t read_be64(const uint8_t* p) {
    return ((uint64_t)p[0] << 56) |
           ((uint64_t)p[1] << 48) |
           ((uint64_t)p[2] << 40) |
           ((uint64_t)p[3] << 32) |
           ((uint64_t)p[4] << 24) |
           ((uint64_t)p[5] << 16) |
           ((uint64_t)p[6] << 8)  |
           ((uint64_t)p[7]);
}

static inline float read_be_f32(const uint8_t* p) {
    uint32_t u = read_be32(p);
    float f;
    memcpy(&f, &u, sizeof(f));
    return f;
}

static inline int32_t read_grib2_s8(uint8_t b) {
    return (b & 0x80u) ? -(int32_t)(b & 0x7Fu) : (int32_t)b;
}

static inline int read_grib2_s16(const uint8_t* p) {
    uint16_t u = read_be16(p);
    return (u & 0x8000u) ? -(int)(u & 0x7FFFu) : (int)u;
}

static inline int32_t read_grib2_s32(const uint8_t* p) {
    uint32_t u = read_be32(p);
    return (u & 0x80000000u) ? -(int32_t)(u & 0x7FFFFFFFu) : (int32_t)u;
}

static inline void write_u16_le(uint8_t* buf, size_t off, uint16_t v) {
    buf[off] = (uint8_t)(v & 0xFFu);
    buf[off + 1] = (uint8_t)((v >> 8) & 0xFFu);
}

static inline void write_u32_le(uint8_t* buf, size_t off, uint32_t v) {
    buf[off] = (uint8_t)(v & 0xFFu);
    buf[off + 1] = (uint8_t)((v >> 8) & 0xFFu);
    buf[off + 2] = (uint8_t)((v >> 16) & 0xFFu);
    buf[off + 3] = (uint8_t)((v >> 24) & 0xFFu);
}

static inline void write_f32_le(uint8_t* buf, size_t off, float f) {
    uint32_t u;
    memcpy(&u, &f, sizeof(u));
    write_u32_le(buf, off, u);
}

static inline size_t write_varint_u32(uint8_t* buf, size_t off, uint32_t v) {
    while (v >= 128u) {
        buf[off++] = (uint8_t)((v & 0x7Fu) | 0x80u);
        v >>= 7;
    }
    buf[off++] = (uint8_t)(v & 0x7Fu);
    return off;
}

static int32_t grib_time_to_hours(int32_t val, uint8_t unit) {
    switch (unit) {
        case 0:  return val / 60;
        case 1:  return val;
        case 2:  return val * 24;
        case 10: return val * 3;
        case 11: return val * 6;
        case 12: return val * 12;
        case 13: return val / 3600;
        default: return val;
    }
}

static inline uint32_t read_bits_be(const uint8_t* data, size_t bit_offset, int nbits) {
    uint32_t val = 0;
    for (int i = 0; i < nbits; ++i) {
        size_t pos = bit_offset + (size_t)i;
        uint8_t bit = (uint8_t)((data[pos >> 3] >> (7 - (pos & 7))) & 1u);
        val = (val << 1) | bit;
    }
    return val;
}

static int find_level_index(const int32_t* table, int n, int32_t val) {
    for (int i = 0; i < n; ++i) {
        if (table[i] == val) return i;
    }
    return -1;
}

/* Quantization helpers */
static inline uint8_t quant_i8_scale_kt(float val, float scale_kt) {
    if (!isfinite(val)) return 0x80u; /* -128 */
    long q = lrintf(val / scale_kt);
    if (q < -127) q = -127;
    if (q > 127) q = 127;
    return (uint8_t)((int8_t)q);
}

static inline uint8_t quant_t_shifted_u8(float t_c) {
    if (!isfinite(t_c)) return 255u;
    long q = lrintf((t_c + 80.0f) * 2.0f);
    if (q < 0) q = 0;
    if (q > 254) q = 254;
    return (uint8_t)q;
}

static inline uint8_t quant_pct_u8(float val) {
    if (!isfinite(val)) return 255u;
    long q = lrintf(val);
    if (q < 0) q = 0;
    if (q > 100) q = 100;
    return (uint8_t)q;
}

static inline uint8_t quant_quad_u8(float val, double scale) {
    if (!isfinite(val)) return 255u;
    float v = val < 0.0f ? 0.0f : val;
    long q = lrintf((float)sqrt((double)v / scale));
    if (q < 0) q = 0;
    if (q > 254) q = 254;
    return (uint8_t)q;
}

static inline uint8_t quant_hydro_4bit(float gkg) {
    if (!isfinite(gkg) || gkg <= 0.0f) return 0u;
    /* Matches np.searchsorted(HYDRO_4BIT_THRESHOLDS_GKG[1:], val, side='right') */
    uint8_t cls = 0;
    for (int i = 1; i < 16; ++i) {
        if (gkg >= HYDRO_THRESHOLDS_GKG[i]) {
            cls = (uint8_t)i;
        } else {
            break;
        }
    }
    return cls;
}

typedef enum {
    AA_TARGET_NONE = 0,
    AA_TARGET_OROG,
    AA_TARGET_U,
    AA_TARGET_V,
    AA_TARGET_T,
    AA_TARGET_RH,
    AA_TARGET_CC,
    AA_TARGET_CLWC,
    AA_TARGET_TKE,
    AA_TARGET_RAIN_MR,
    AA_TARGET_SNOW_MR
} AaFieldTarget;

typedef struct {
    uint8_t disc;
    uint16_t pdt;
    uint8_t cat;
    uint8_t num;
    uint8_t sfc_type;
    int32_t level_val;
    int32_t step_h;
    int32_t n_pts;
    uint16_t drt;
    float ref_val;
    int bin_scale;
    int dec_scale;
    uint8_t bpv;
    uint8_t ccsds_flags;
    uint8_t block_size;
    uint16_t rsi;
    uint8_t bitmap_ind;
    const uint8_t* bitmap_data;
    size_t bitmap_len;
    const uint8_t* sec7_data;
    size_t sec7_len;
} AaGribMeta;

static int aa_parse_grib2_msg(const uint8_t* msg, size_t msg_len, AaGribMeta* out) {
    if (!msg || !out || msg_len < 32) return 0;
    if (msg[0] != 'G' || msg[1] != 'R' || msg[2] != 'I' || msg[3] != 'B' || msg[7] != 2) {
        return 0;
    }
    memset(out, 0, sizeof(*out));
    out->disc = msg[6];
    out->drt = 0xFFFFu;
    out->bitmap_ind = 255u;

    uint64_t total_len = read_be64(msg + 8);
    if (total_len > msg_len) total_len = msg_len;

    int has_s4 = 0, has_s5 = 0, has_s6 = 0, has_s7 = 0;
    size_t pos = 16;
    while (pos + 5 <= total_len) {
        if (msg[pos] == '7' && msg[pos + 1] == '7' && msg[pos + 2] == '7' && msg[pos + 3] == '7') {
            break;
        }
        uint32_t sec_len = read_be32(msg + pos);
        if (sec_len < 5 || pos + sec_len > total_len) return 0;
        const uint8_t* sec = msg + pos;
        uint8_t sec_num = sec[4];

        if (sec_num == 4 && sec_len >= 28) {
            out->pdt = read_be16(sec + 7);
            out->cat = sec[9];
            out->num = sec[10];
            uint8_t tu = sec[17];
            int32_t ft = read_grib2_s32(sec + 18);
            out->step_h = grib_time_to_hours(ft, tu);
            out->sfc_type = sec[22];
            int32_t sfc_scale = read_grib2_s8(sec[23]);
            int32_t sfc_raw = read_grib2_s32(sec + 24);
            double lvl = (sfc_scale != 0) ? ((double)sfc_raw * pow(10.0, -(double)sfc_scale)) : (double)sfc_raw;
            if (out->sfc_type == 100) {
                out->level_val = (int32_t)llround(lvl / 100.0);
            } else {
                out->level_val = (int32_t)llround(lvl);
            }
            has_s4 = 1;
        } else if (sec_num == 5 && sec_len >= 20) {
            out->n_pts = (int32_t)read_be32(sec + 5);
            out->drt = read_be16(sec + 9);
            out->ref_val = read_be_f32(sec + 11);
            out->bin_scale = read_grib2_s16(sec + 15);
            out->dec_scale = read_grib2_s16(sec + 17);
            out->bpv = sec[19];
            if (out->drt == 42 && sec_len >= 25) {
                out->ccsds_flags = sec[21];
                out->block_size = sec[22];
                out->rsi = read_be16(sec + 23);
            }
            has_s5 = 1;
        } else if (sec_num == 6 && sec_len >= 6) {
            out->bitmap_ind = sec[5];
            if (out->bitmap_ind == 0 && sec_len > 6) {
                out->bitmap_data = sec + 6;
                out->bitmap_len = (size_t)(sec_len - 6);
            }
            has_s6 = 1;
        } else if (sec_num == 7 && sec_len >= 5) {
            out->sec7_data = sec + 5;
            out->sec7_len = (size_t)(sec_len - 5);
            has_s7 = 1;
        }
        pos += sec_len;
    }
    return (has_s4 && has_s5 && has_s6 && has_s7);
}

static int aa_decode_to_full_f32(const AaGribMeta* m, float* full_dst) {
    if (m->bitmap_ind == 255u && m->n_pts != AA_FULL_N_POINTS) {
        return TM_ERR_GRID_MISMATCH;
    }
    if (m->bitmap_ind != 255u && m->bitmap_ind != 0u) {
        return TM_ERR_GRIB_DECODE;
    }
    if (m->n_pts <= 0 || m->n_pts > AA_FULL_N_POINTS) {
        return TM_ERR_GRID_MISMATCH;
    }
    if (m->drt != 42u && m->drt != 0u) {
        return TM_ERR_GRIB_DECODE;
    }

    double inv_10d = pow(10.0, -(double)m->dec_scale);
    float ref_scaled = (float)((double)m->ref_val * inv_10d);

    if (m->bpv == 0) {
        if (m->bitmap_ind == 255u) {
            for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) full_dst[p] = ref_scaled;
        } else {
            for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) {
                size_t byte_i = (size_t)p >> 3;
                int bit_i = 7 - (p & 7);
                full_dst[p] = (byte_i < m->bitmap_len && ((m->bitmap_data[byte_i] >> bit_i) & 1u))
                    ? ref_scaled : NAN;
            }
        }
        return TM_OK;
    }

    float total_scale = (float)(ldexp(1.0, m->bin_scale) * inv_10d);
    float* unpacked = (m->bitmap_ind == 0u)
        ? (float*)malloc((size_t)m->n_pts * sizeof(float))
        : full_dst;
    if (!unpacked) return TM_ERR_ALLOC;

    if (m->drt == 42u) {
        if (m->bpv > 32) {
            if (m->bitmap_ind == 0u) free(unpacked);
            return TM_ERR_GRIB_DECODE;
        }
        size_t sample_bytes = (m->bpv <= 8) ? 1 : ((m->bpv <= 16) ? 2 : 4);
        size_t raw_size = (size_t)m->n_pts * sample_bytes;
        unsigned char* raw = (unsigned char*)malloc(raw_size);
        if (!raw) {
            if (m->bitmap_ind == 0u) free(unpacked);
            return TM_ERR_ALLOC;
        }

        struct aec_stream strm;
        memset(&strm, 0, sizeof(strm));
        strm.bits_per_sample = m->bpv;
        strm.block_size = m->block_size;
        strm.rsi = m->rsi;
        strm.flags = (unsigned int)(m->ccsds_flags & ~AEC_DATA_MSB);
        strm.next_in = m->sec7_data;
        strm.avail_in = m->sec7_len;
        strm.next_out = raw;
        strm.avail_out = raw_size;

        int rc = aec_buffer_decode(&strm);
        if (rc != AEC_OK) {
            free(raw);
            if (m->bitmap_ind == 0u) free(unpacked);
            return TM_ERR_GRIB_DECODE;
        }

        if (sample_bytes == 1) {
            const uint8_t* s = (const uint8_t*)raw;
            for (int32_t i = 0; i < m->n_pts; ++i) unpacked[i] = ref_scaled + (float)s[i] * total_scale;
        } else if (sample_bytes == 2) {
            const uint16_t* s = (const uint16_t*)raw;
            for (int32_t i = 0; i < m->n_pts; ++i) unpacked[i] = ref_scaled + (float)s[i] * total_scale;
        } else {
            const uint32_t* s = (const uint32_t*)raw;
            for (int32_t i = 0; i < m->n_pts; ++i) unpacked[i] = ref_scaled + (float)s[i] * total_scale;
        }
        free(raw);
    } else {
        /* DRT 0: Simple packing */
        if (m->bpv > 32 || (size_t)m->n_pts * (size_t)m->bpv > m->sec7_len * 8u) {
            if (m->bitmap_ind == 0u) free(unpacked);
            return TM_ERR_GRIB_DECODE;
        }
        size_t bit_pos = 0;
        for (int32_t i = 0; i < m->n_pts; ++i) {
            uint32_t v = read_bits_be(m->sec7_data, bit_pos, (int)m->bpv);
            unpacked[i] = ref_scaled + (float)v * total_scale;
            bit_pos += (size_t)m->bpv;
        }
    }

    if (m->bitmap_ind == 0u) {
        int32_t u_idx = 0;
        for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) {
            size_t byte_i = (size_t)p >> 3;
            int bit_i = 7 - (p & 7);
            if (byte_i < m->bitmap_len && ((m->bitmap_data[byte_i] >> bit_i) & 1u) && u_idx < m->n_pts) {
                full_dst[p] = unpacked[u_idx++];
            } else {
                full_dst[p] = NAN;
            }
        }
        free(unpacked);
    }

    return TM_OK;
}

static int route_message(
    int32_t pkg_id,
    const AaGribMeta* m,
    int32_t run_hour,
    AaFieldTarget* out_target,
    int* out_is_high,
    int* out_lvl_idx,
    int* out_slot_h
) {
    *out_target = AA_TARGET_NONE;
    *out_is_high = 0;
    *out_lvl_idx = -1;
    *out_slot_h = -1;

    if (m->disc != 0 || m->pdt != 0) return 0;

    if (pkg_id == TM_AROME_ALT_PKG_SP2) {
        if (m->cat == 3 && m->num == 6 && m->sfc_type == 1 && m->step_h == 0) {
            *out_target = AA_TARGET_OROG;
            return 1;
        }
        return 0;
    }

    int32_t slot_h = run_hour + m->step_h;
    if (slot_h < 0 || slot_h >= AA_N_HOURS) return 0;
    *out_slot_h = slot_h;

    if (pkg_id == TM_AROME_ALT_PKG_HP1 || pkg_id == TM_AROME_ALT_PKG_HP2) {
        if (m->sfc_type != 103) return 0;
        int li = find_level_index(LOW_AGL_LEVELS_M, AA_LOW_N_LEVELS, m->level_val);
        if (li < 0) return 0;
        *out_is_high = 0;
        *out_lvl_idx = li;

        if (pkg_id == TM_AROME_ALT_PKG_HP1) {
            if (m->cat == 0 && m->num == 0) { *out_target = AA_TARGET_T; return 1; }
            if (m->cat == 1 && m->num == 1) { *out_target = AA_TARGET_RH; return 1; }
            if (m->cat == 2 && m->num == 2) { *out_target = AA_TARGET_U; return 1; }
            if (m->cat == 2 && m->num == 3) { *out_target = AA_TARGET_V; return 1; }
        } else {
            if (m->cat == 6 && m->num == 32) {
                if (m->step_h == 0 && m->bpv == 0) return 0;
                *out_target = AA_TARGET_CC;
                return 1;
            }
            if (m->cat == 1 && m->num == 83) { *out_target = AA_TARGET_CLWC; return 1; }
            if (m->cat == 19 && m->num == 11) { *out_target = AA_TARGET_TKE; return 1; }
            if (m->cat == 1 && m->num == 85) { *out_target = AA_TARGET_RAIN_MR; return 1; }
            if (m->cat == 1 && m->num == 86) { *out_target = AA_TARGET_SNOW_MR; return 1; }
        }
        return 0;
    }

    if (pkg_id == TM_AROME_ALT_PKG_IP1 || pkg_id == TM_AROME_ALT_PKG_IP2 || pkg_id == TM_AROME_ALT_PKG_IP4) {
        if (m->sfc_type != 100) return 0;
        int li = find_level_index(HIGH_PL_LEVELS_HPA, AA_HIGH_N_LEVELS, m->level_val);
        if (li < 0) return 0;
        *out_is_high = 1;
        *out_lvl_idx = li;

        if (pkg_id == TM_AROME_ALT_PKG_IP1) {
            if (m->cat == 0 && m->num == 0) { *out_target = AA_TARGET_T; return 1; }
            if (m->cat == 1 && m->num == 1) { *out_target = AA_TARGET_RH; return 1; }
            if (m->cat == 2 && m->num == 2) { *out_target = AA_TARGET_U; return 1; }
            if (m->cat == 2 && m->num == 3) { *out_target = AA_TARGET_V; return 1; }
        } else if (pkg_id == TM_AROME_ALT_PKG_IP2) {
            if (m->cat == 6 && m->num == 32) {
                if (m->step_h == 0 && m->bpv == 0) return 0;
                *out_target = AA_TARGET_CC;
                return 1;
            }
            if (m->cat == 1 && m->num == 83) { *out_target = AA_TARGET_CLWC; return 1; }
            if (m->cat == 1 && m->num == 85) { *out_target = AA_TARGET_RAIN_MR; return 1; }
            if (m->cat == 1 && m->num == 86) { *out_target = AA_TARGET_SNOW_MR; return 1; }
        } else {
            if (m->cat == 19 && m->num == 11) { *out_target = AA_TARGET_TKE; return 1; }
        }
        return 0;
    }

    return 0;
}

static void init_section_points(
    uint8_t* base,
    int32_t n_lat,
    int32_t n_lon,
    double res_deg,
    uint32_t run_ts_utc,
    uint8_t base_flags,
    uint32_t n_levels,
    size_t meteo_cube_bytes,
    size_t aero_cube_bytes,
    size_t meteo_wire_bytes,
    size_t point_bytes
) {
    /* Precompute fixed 5-byte meteo & 3-byte aero NaN sentinel level templates */
    const uint8_t meteo_nan[5] = { 0x80u, 0x80u, 0xFFu, 0xFFu, 0xFFu };
    const uint8_t aero_nan[3]  = { 0xFFu, 0xFFu, 0x00u };

    uint8_t meteo_prefix[21];
    size_t p = 0;
    meteo_prefix[p++] = 0x0Au; /* field 1, length-delimited */
    meteo_prefix[p++] = (uint8_t)AA_HEADER_BYTES;
    p += AA_HEADER_BYTES;
    meteo_prefix[p++] = 0x12u; /* field 2, length-delimited */
    p = write_varint_u32(meteo_prefix, p, (uint32_t)meteo_cube_bytes);

    uint8_t aero_prefix[3];
    size_t ap = 0;
    aero_prefix[ap++] = 0x0Au; /* field 1, length-delimited */
    ap = write_varint_u32(aero_prefix, ap, (uint32_t)aero_cube_bytes);

    (void)n_levels;

    #pragma omp parallel for schedule(static)
    for (int32_t y = 0; y < n_lat; ++y) {
        float lat = (float)(AA_LAT_MAX - (double)y * res_deg);
        for (int32_t x = 0; x < n_lon; ++x) {
            float lon = (float)(AA_LON_MIN + (double)x * res_deg);
            size_t pt_idx = (size_t)y * (size_t)n_lon + (size_t)x;
            uint8_t* pt = base + pt_idx * point_bytes;

            /* AltProfileMeteoPayload header prefix */
            pt[0] = 0x0Au;
            pt[1] = (uint8_t)AA_HEADER_BYTES;
            write_f32_le(pt, 2, lat);
            write_f32_le(pt, 6, lon);
            write_u32_le(pt, 10, run_ts_utc);
            write_u16_le(pt, 14, 65535u); /* model_orog_m = NaN */
            pt[16] = (uint8_t)AA_FIRST_STEP_HOUR;
            pt[17] = base_flags;
            pt[18] = 0x12u;
            write_varint_u32(pt, 19, (uint32_t)meteo_cube_bytes);

            /* Meteo NaN fill */
            uint8_t* mc = pt + p;
            for (size_t off = 0; off < meteo_cube_bytes; off += 5) {
                memcpy(mc + off, meteo_nan, 5);
            }

            /* AltProfileAeroPayload prefix + NaN fill */
            uint8_t* ae = pt + meteo_wire_bytes;
            memcpy(ae, aero_prefix, ap);
            uint8_t* ac = ae + ap;
            for (size_t off = 0; off < aero_cube_bytes; off += 3) {
                memcpy(ac + off, aero_nan, 3);
            }
        }
    }
}

static void free_stage_buffers(TmAromeAltWriter* w) {
    free(w->stage_u);    w->stage_u = NULL;
    free(w->stage_v);    w->stage_v = NULL;
    free(w->stage_t);    w->stage_t = NULL;
    free(w->stage_rh);   w->stage_rh = NULL;
    free(w->stage_cc);   w->stage_cc = NULL;
    free(w->stage_clwc); w->stage_clwc = NULL;
    free(w->stage_tke);  w->stage_tke = NULL;
    free(w->stage_rain); w->stage_rain = NULL;
    free(w->stage_snow); w->stage_snow = NULL;
}

static int alloc_stage_buffers(TmAromeAltWriter* w) {
    size_t plane_sz = (size_t)AA_MAX_STAGE_SLOTS * (size_t)AA_LOW_N_LEVELS * (size_t)AA_FULL_N_POINTS;
    w->stage_u    = (uint8_t*)malloc(plane_sz);
    w->stage_v    = (uint8_t*)malloc(plane_sz);
    w->stage_t    = (uint8_t*)malloc(plane_sz);
    w->stage_rh   = (uint8_t*)malloc(plane_sz);
    w->stage_cc   = (uint8_t*)malloc(plane_sz);
    w->stage_clwc = (uint8_t*)malloc(plane_sz);
    w->stage_tke  = (uint8_t*)malloc(plane_sz);
    w->stage_rain = (uint8_t*)malloc(plane_sz);
    w->stage_snow = (uint8_t*)malloc(plane_sz);
    if (!w->stage_u || !w->stage_v || !w->stage_t || !w->stage_rh || !w->stage_cc ||
        !w->stage_clwc || !w->stage_tke || !w->stage_rain || !w->stage_snow) {
        free_stage_buffers(w);
        return TM_ERR_ALLOC;
    }
    return TM_OK;
}

static void reset_stage_sentinels(TmAromeAltWriter* w, int32_t slot_count) {
    size_t active_sz = (size_t)slot_count * (size_t)AA_LOW_N_LEVELS * (size_t)AA_FULL_N_POINTS;
    memset(w->stage_u,    0x80, active_sz);
    memset(w->stage_v,    0x80, active_sz);
    memset(w->stage_t,    0xFF, active_sz);
    memset(w->stage_rh,   0xFF, active_sz);
    memset(w->stage_cc,   0xFF, active_sz);
    memset(w->stage_clwc, 0xFF, active_sz);
    memset(w->stage_tke,  0xFF, active_sz);
    memset(w->stage_rain, 0x00, active_sz);
    memset(w->stage_snow, 0x00, active_sz);
}

int tm_arome_alt_begin_low_block(
    TmAromeAltWriter* w,
    int32_t slot_start,
    int32_t slot_count
) {
    if (!w || !w->map_ptr) return TM_ERR_INVALID_ARG;
    if (slot_start < 0 || slot_count <= 0 || slot_count > AA_MAX_STAGE_SLOTS ||
        slot_start + slot_count > AA_N_HOURS) {
        return TM_ERR_INVALID_ARG;
    }
    if (w->stage_slot_count > 0) {
        int rc = tm_arome_alt_flush_low_block(w);
        if (rc != TM_OK) return rc;
    }
    reset_stage_sentinels(w, slot_count);
    w->stage_slot_start = slot_start;
    w->stage_slot_count = slot_count;
    return TM_OK;
}

int tm_arome_alt_flush_low_block(TmAromeAltWriter* w) {
    if (!w || !w->map_ptr) return TM_ERR_INVALID_ARG;
    if (w->stage_slot_count <= 0 || w->stage_slot_start < 0) return TM_OK;

    double t0 = now_ms();
    const int32_t s_start = w->stage_slot_start;
    const int32_t s_cnt   = w->stage_slot_count;
    const size_t n_pts    = (size_t)AA_FULL_N_POINTS;
    uint8_t* low_base     = w->map_ptr + AA_LOW_SECTION_OFFSET;

    int prev_threads = omp_get_max_threads();
    omp_set_num_threads(w->n_threads);

    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) {
        uint8_t* pt = low_base + (size_t)p * (size_t)AA_LOW_POINT_BYTES;
        uint8_t* mc_base = pt + AA_LOW_METEO_CUBE_OFF + (size_t)s_start * (AA_LOW_N_LEVELS * AA_METEO_LEVEL_BYTES);
        uint8_t* ac_base = pt + AA_LOW_METEO_WIRE_BYTES + AA_LOW_AERO_CUBE_OFF + (size_t)s_start * (AA_LOW_N_LEVELS * AA_AERO_LEVEL_BYTES);

        for (int32_t sr = 0; sr < s_cnt; ++sr) {
            uint8_t mbuf[AA_LOW_N_LEVELS * AA_METEO_LEVEL_BYTES];
            uint8_t abuf[AA_LOW_N_LEVELS * AA_AERO_LEVEL_BYTES];
            size_t lvl_base = (size_t)sr * (size_t)AA_LOW_N_LEVELS;
            for (int32_t li = 0; li < AA_LOW_N_LEVELS; ++li) {
                size_t idx = (lvl_base + (size_t)li) * n_pts + (size_t)p;
                mbuf[li * 5 + 0] = w->stage_u[idx];
                mbuf[li * 5 + 1] = w->stage_v[idx];
                mbuf[li * 5 + 2] = w->stage_t[idx];
                mbuf[li * 5 + 3] = w->stage_rh[idx];
                mbuf[li * 5 + 4] = w->stage_cc[idx];

                abuf[li * 3 + 0] = w->stage_clwc[idx];
                abuf[li * 3 + 1] = w->stage_tke[idx];
                abuf[li * 3 + 2] = (uint8_t)((w->stage_snow[idx] << 4) | (w->stage_rain[idx] & 0x0Fu));
            }
            memcpy(mc_base + (size_t)sr * sizeof(mbuf), mbuf, sizeof(mbuf));
            memcpy(ac_base + (size_t)sr * sizeof(abuf), abuf, sizeof(abuf));
        }
    }

    omp_set_num_threads(prev_threads);
    w->stage_slot_start = -1;
    w->stage_slot_count = 0;
    w->stats.scatter_ms += (now_ms() - t0);
    return TM_OK;
}

TmAromeAltWriter* tm_arome_alt_open(
    const char* out_bin_path,
    uint32_t run_ts_utc,
    int32_t run_hour,
    int32_t n_threads
) {
    if (!out_bin_path || run_hour < 0 || run_hour > 23) {
        return NULL;
    }

    double t0 = now_ms();
    TmAromeAltWriter* w = (TmAromeAltWriter*)calloc(1, sizeof(TmAromeAltWriter));
    if (!w) return NULL;

    w->fd = -1;
    w->run_ts_utc = run_ts_utc;
    w->run_hour = run_hour;
    w->n_threads = n_threads > 0 ? n_threads : omp_get_max_threads();
    w->t_open_start_s = t0;
    w->stage_slot_start = -1;
    w->stage_slot_count = 0;
    pthread_mutex_init(&w->lock, NULL);

    if (alloc_stage_buffers(w) != TM_OK) {
        pthread_mutex_destroy(&w->lock);
        free(w);
        return NULL;
    }

    w->stats.low_offset_bytes  = AA_LOW_SECTION_OFFSET;
    w->stats.low_meteo_bytes   = AA_LOW_METEO_WIRE_BYTES;
    w->stats.low_aero_bytes    = AA_LOW_AERO_WIRE_BYTES;
    w->stats.low_point_bytes   = AA_LOW_POINT_BYTES;
    w->stats.high_offset_bytes = AA_HIGH_SECTION_OFFSET;
    w->stats.high_meteo_bytes  = AA_HIGH_METEO_WIRE_BYTES;
    w->stats.high_aero_bytes   = AA_HIGH_AERO_WIRE_BYTES;
    w->stats.high_point_bytes  = AA_HIGH_POINT_BYTES;
    w->stats.total_bin_bytes   = AA_TOTAL_BIN_BYTES;
    w->stats.t_min = 1e9f;
    w->stats.t_max = -1e9f;

    int fd = open(out_bin_path, O_RDWR | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) {
        free_stage_buffers(w);
        pthread_mutex_destroy(&w->lock);
        free(w);
        return NULL;
    }
    w->fd = fd;

    if (ftruncate(fd, (off_t)AA_TOTAL_BIN_BYTES) != 0) {
        close(fd);
        free_stage_buffers(w);
        pthread_mutex_destroy(&w->lock);
        free(w);
        return NULL;
    }

    void* ptr = mmap(NULL, (size_t)AA_TOTAL_BIN_BYTES, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (ptr == MAP_FAILED) {
        close(fd);
        free_stage_buffers(w);
        pthread_mutex_destroy(&w->lock);
        free(w);
        return NULL;
    }
    w->map_ptr = (uint8_t*)ptr;
    w->map_size = (size_t)AA_TOTAL_BIN_BYTES;

    int prev_threads = omp_get_max_threads();
    omp_set_num_threads(w->n_threads);

    init_section_points(
        w->map_ptr + AA_LOW_SECTION_OFFSET,
        AA_FULL_N_LAT,
        AA_FULL_N_LON,
        AA_LOW_RES,
        run_ts_utc,
        (uint8_t)(AA_FLAG_HAS_CC | AA_FLAG_HAS_AERO_SUFFIX),
        AA_LOW_N_LEVELS,
        AA_LOW_METEO_CUBE_BYTES,
        AA_LOW_AERO_CUBE_BYTES,
        AA_LOW_METEO_WIRE_BYTES,
        AA_LOW_POINT_BYTES
    );

    init_section_points(
        w->map_ptr + AA_HIGH_SECTION_OFFSET,
        AA_HIGH_N_LAT,
        AA_HIGH_N_LON,
        AA_HIGH_RES,
        run_ts_utc,
        (uint8_t)(AA_FLAG_HIGH_PL | AA_FLAG_HAS_CC | AA_FLAG_HAS_AERO_SUFFIX),
        AA_HIGH_N_LEVELS,
        AA_HIGH_METEO_CUBE_BYTES,
        AA_HIGH_AERO_CUBE_BYTES,
        AA_HIGH_METEO_WIRE_BYTES,
        AA_HIGH_POINT_BYTES
    );

    omp_set_num_threads(prev_threads);
    w->stats.init_ms = now_ms() - t0;
    return w;
}

static void scatter_orog(TmAromeAltWriter* w, const float* full) {
    uint8_t* low_base = w->map_ptr + AA_LOW_SECTION_OFFSET;
    uint8_t* high_base = w->map_ptr + AA_HIGH_SECTION_OFFSET;

    int prev_threads = omp_get_max_threads();
    omp_set_num_threads(w->n_threads);

    #pragma omp parallel for schedule(static)
    for (int32_t y = 0; y < AA_FULL_N_LAT; ++y) {
        for (int32_t x = 0; x < AA_FULL_N_LON; ++x) {
            float om = full[(size_t)y * AA_FULL_N_LON + (size_t)x];
            uint16_t om_u16 = 65535u;
            if (isfinite(om)) {
                long q = lrintf(om);
                if (q < 0) q = 0;
                if (q > 65534) q = 65534;
                om_u16 = (uint16_t)q;
            }
            size_t pt_idx = (size_t)y * AA_FULL_N_LON + (size_t)x;
            uint8_t* pt = low_base + pt_idx * AA_LOW_POINT_BYTES;
            write_u16_le(pt, 14, om_u16);
            pt[17] |= (uint8_t)AA_FLAG_HAS_OROG;
        }
    }

    #pragma omp parallel for schedule(static)
    for (int32_t hy = 0; hy < AA_HIGH_N_LAT; ++hy) {
        int32_t fy = hy * AA_HIGH_STRIDE;
        for (int32_t hx = 0; hx < AA_HIGH_N_LON; ++hx) {
            int32_t fx = hx * AA_HIGH_STRIDE;
            float om = full[(size_t)fy * AA_FULL_N_LON + (size_t)fx];
            uint16_t om_u16 = 65535u;
            if (isfinite(om)) {
                long q = lrintf(om);
                if (q < 0) q = 0;
                if (q > 65534) q = 65534;
                om_u16 = (uint16_t)q;
            }
            size_t pt_idx = (size_t)hy * AA_HIGH_N_LON + (size_t)hx;
            uint8_t* pt = high_base + pt_idx * AA_HIGH_POINT_BYTES;
            write_u16_le(pt, 14, om_u16);
            pt[17] |= (uint8_t)AA_FLAG_HAS_OROG;
        }
    }

    omp_set_num_threads(prev_threads);
    pthread_mutex_lock(&w->lock);
    w->stats.has_orog = 1;
    pthread_mutex_unlock(&w->lock);
}

int tm_arome_alt_ingest_grib_msg(
    TmAromeAltWriter* w,
    int32_t pkg_id,
    const uint8_t* msg_buf,
    size_t msg_len
) {
    if (!w || !w->map_ptr || !msg_buf) return TM_ERR_INVALID_ARG;

    AaGribMeta m;
    if (!aa_parse_grib2_msg(msg_buf, msg_len, &m)) {
        return TM_ERR_GRIB_SCAN;
    }

    AaFieldTarget target = AA_TARGET_NONE;
    int is_high = 0, lvl_idx = -1, slot_h = -1;
    if (!route_message(pkg_id, &m, w->run_hour, &target, &is_high, &lvl_idx, &slot_h)) {
        pthread_mutex_lock(&w->lock);
        w->stats.n_messages_skipped++;
        pthread_mutex_unlock(&w->lock);
        return TM_OK;
    }

    float* full = (float*)malloc((size_t)AA_FULL_N_POINTS * sizeof(float));
    if (!full) return TM_ERR_ALLOC;

    double t_dec0 = now_ms();
    int rc = aa_decode_to_full_f32(&m, full);
    double dec_ms = now_ms() - t_dec0;
    if (rc != TM_OK) {
        free(full);
        return rc;
    }

    double t_sc0 = now_ms();

    if (target == AA_TARGET_OROG) {
        scatter_orog(w, full);
        double sc_ms = now_ms() - t_sc0;
        free(full);
        pthread_mutex_lock(&w->lock);
        w->stats.decode_ms += dec_ms;
        w->stats.scatter_ms += sc_ms;
        w->stats.n_messages_ingested++;
        pthread_mutex_unlock(&w->lock);
        return TM_OK;
    }

    /* Check CC auto-scale (0..1 vs 0..100) */
    float cc_scale = 1.0f;
    if (target == AA_TARGET_CC) {
        float max_v = -1.0f;
        for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) {
            float v = full[p];
            if (isfinite(v) && v > max_v) max_v = v;
        }
        if (max_v >= 0.0f && max_v <= 1.5f) cc_scale = 100.0f;
    }

    float local_tmin = 1e9f;
    float local_tmax = -1e9f;

    /* Fast contiguous planar staging path for LOW section (zero mmap thrashing, zero lock!) */
    if (!is_high && w->stage_slot_count > 0 &&
        slot_h >= w->stage_slot_start && slot_h < w->stage_slot_start + w->stage_slot_count) {
        size_t sr = (size_t)(slot_h - w->stage_slot_start);
        size_t plane_off = (sr * (size_t)AA_LOW_N_LEVELS + (size_t)lvl_idx) * (size_t)AA_FULL_N_POINTS;
        uint8_t* dst = NULL;
        switch (target) {
            case AA_TARGET_U:       dst = w->stage_u + plane_off;    break;
            case AA_TARGET_V:       dst = w->stage_v + plane_off;    break;
            case AA_TARGET_T:       dst = w->stage_t + plane_off;    break;
            case AA_TARGET_RH:      dst = w->stage_rh + plane_off;   break;
            case AA_TARGET_CC:      dst = w->stage_cc + plane_off;   break;
            case AA_TARGET_CLWC:    dst = w->stage_clwc + plane_off; break;
            case AA_TARGET_TKE:     dst = w->stage_tke + plane_off;  break;
            case AA_TARGET_RAIN_MR: dst = w->stage_rain + plane_off; break;
            case AA_TARGET_SNOW_MR: dst = w->stage_snow + plane_off; break;
            default: break;
        }
        if (dst) {
            switch (target) {
                case AA_TARGET_U:
                case AA_TARGET_V:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_i8_scale_kt(full[p] * (float)AA_MS_TO_KT, 1.0f);
                    break;
                case AA_TARGET_T:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p) {
                        float t_c = full[p] - 273.15f;
                        dst[p] = quant_t_shifted_u8(t_c);
                        if (isfinite(t_c)) {
                            if (t_c < local_tmin) local_tmin = t_c;
                            if (t_c > local_tmax) local_tmax = t_c;
                        }
                    }
                    break;
                case AA_TARGET_RH:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_pct_u8(full[p]);
                    break;
                case AA_TARGET_CC:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_pct_u8(full[p] * cc_scale);
                    break;
                case AA_TARGET_CLWC:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_quad_u8(full[p] * 1000.0f, AA_CLWC_QUAD_SCALE);
                    break;
                case AA_TARGET_TKE:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_quad_u8(full[p], AA_TKE_QUAD_SCALE);
                    break;
                case AA_TARGET_RAIN_MR:
                case AA_TARGET_SNOW_MR:
                    for (int32_t p = 0; p < AA_FULL_N_POINTS; ++p)
                        dst[p] = quant_hydro_4bit(full[p] * 1000.0f);
                    break;
                default:
                    break;
            }
        }
        double sc_ms = now_ms() - t_sc0;
        free(full);
        pthread_mutex_lock(&w->lock);
        w->stats.decode_ms += dec_ms;
        w->stats.scatter_ms += sc_ms;
        w->stats.n_messages_ingested++;
        if (local_tmin < w->stats.t_min) w->stats.t_min = local_tmin;
        if (local_tmax > w->stats.t_max) w->stats.t_max = local_tmax;
        pthread_mutex_unlock(&w->lock);
        return TM_OK;
    }

    /* Direct mmap write (used for HIGH 0.1° [only 190 MB] or unstaged LOW fallback) */
    int32_t n_lat = is_high ? AA_HIGH_N_LAT : AA_FULL_N_LAT;
    int32_t n_lon = is_high ? AA_HIGH_N_LON : AA_FULL_N_LON;
    int32_t stride = is_high ? AA_HIGH_STRIDE : 1;
    int32_t n_levels = is_high ? AA_HIGH_N_LEVELS : AA_LOW_N_LEVELS;
    size_t point_bytes = is_high ? AA_HIGH_POINT_BYTES : AA_LOW_POINT_BYTES;
    size_t meteo_wire_bytes = is_high ? AA_HIGH_METEO_WIRE_BYTES : AA_LOW_METEO_WIRE_BYTES;
    size_t meteo_cube_off = is_high ? AA_HIGH_METEO_CUBE_OFF : AA_LOW_METEO_CUBE_OFF;
    size_t aero_cube_off = is_high ? AA_HIGH_AERO_CUBE_OFF : AA_LOW_AERO_CUBE_OFF;
    uint8_t* sec_base = w->map_ptr + (is_high ? AA_HIGH_SECTION_OFFSET : AA_LOW_SECTION_OFFSET);
    float wind_scale_kt = is_high ? HIGH_WIND_SCALE_KT[lvl_idx] : 1.0f;

    size_t meteo_rel = meteo_cube_off + ((size_t)slot_h * (size_t)n_levels + (size_t)lvl_idx) * AA_METEO_LEVEL_BYTES;
    size_t aero_rel  = meteo_wire_bytes + aero_cube_off + ((size_t)slot_h * (size_t)n_levels + (size_t)lvl_idx) * AA_AERO_LEVEL_BYTES;

    if (target == AA_TARGET_RAIN_MR || target == AA_TARGET_SNOW_MR) {
        int is_snow = (target == AA_TARGET_SNOW_MR);
        pthread_mutex_lock(&w->lock);
        for (int32_t y = 0; y < n_lat; ++y) {
            int32_t fy = y * stride;
            for (int32_t x = 0; x < n_lon; ++x) {
                int32_t fx = x * stride;
                float gkg = full[(size_t)fy * AA_FULL_N_LON + (size_t)fx] * 1000.0f;
                uint8_t cls = quant_hydro_4bit(gkg);
                uint8_t* dst = sec_base + ((size_t)y * n_lon + (size_t)x) * point_bytes + aero_rel + 2;
                if (is_snow) {
                    *dst = (uint8_t)((*dst & 0x0Fu) | (cls << 4));
                } else {
                    *dst = (uint8_t)((*dst & 0xF0u) | (cls & 0x0Fu));
                }
            }
        }
        pthread_mutex_unlock(&w->lock);
    } else {
        for (int32_t y = 0; y < n_lat; ++y) {
            int32_t fy = y * stride;
            for (int32_t x = 0; x < n_lon; ++x) {
                int32_t fx = x * stride;
                float raw = full[(size_t)fy * AA_FULL_N_LON + (size_t)fx];
                uint8_t* pt = sec_base + ((size_t)y * n_lon + (size_t)x) * point_bytes;
                switch (target) {
                    case AA_TARGET_U:
                        pt[meteo_rel + 0] = quant_i8_scale_kt(raw * (float)AA_MS_TO_KT, wind_scale_kt);
                        break;
                    case AA_TARGET_V:
                        pt[meteo_rel + 1] = quant_i8_scale_kt(raw * (float)AA_MS_TO_KT, wind_scale_kt);
                        break;
                    case AA_TARGET_T: {
                        float t_c = raw - 273.15f;
                        pt[meteo_rel + 2] = quant_t_shifted_u8(t_c);
                        if (isfinite(t_c)) {
                            if (t_c < local_tmin) local_tmin = t_c;
                            if (t_c > local_tmax) local_tmax = t_c;
                        }
                        break;
                    }
                    case AA_TARGET_RH:
                        pt[meteo_rel + 3] = quant_pct_u8(raw);
                        break;
                    case AA_TARGET_CC:
                        pt[meteo_rel + 4] = quant_pct_u8(raw * cc_scale);
                        break;
                    case AA_TARGET_CLWC:
                        pt[aero_rel + 0] = quant_quad_u8(raw * 1000.0f, AA_CLWC_QUAD_SCALE);
                        break;
                    case AA_TARGET_TKE:
                        pt[aero_rel + 1] = quant_quad_u8(raw, AA_TKE_QUAD_SCALE);
                        break;
                    default:
                        break;
                }
            }
        }
    }

    double sc_ms = now_ms() - t_sc0;
    free(full);

    pthread_mutex_lock(&w->lock);
    w->stats.decode_ms += dec_ms;
    w->stats.scatter_ms += sc_ms;
    w->stats.n_messages_ingested++;
    if (local_tmin < w->stats.t_min) w->stats.t_min = local_tmin;
    if (local_tmax > w->stats.t_max) w->stats.t_max = local_tmax;
    pthread_mutex_unlock(&w->lock);

    return TM_OK;
}

int tm_arome_alt_ingest_grib_file(
    TmAromeAltWriter* w,
    int32_t pkg_id,
    const char* grib_path,
    int32_t unlink_after
) {
    if (!w || !grib_path) return TM_ERR_INVALID_ARG;

    int fd = open(grib_path, O_RDONLY);
    if (fd < 0) return TM_ERR_GRIB_SCAN;

    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size <= 0) {
        close(fd);
        if (unlink_after) unlink(grib_path);
        return TM_ERR_GRIB_SCAN;
    }
    size_t fsize = (size_t)st.st_size;
    void* ptr = mmap(NULL, fsize, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (ptr == MAP_FAILED) {
        if (unlink_after) unlink(grib_path);
        return TM_ERR_ALLOC;
    }

    const uint8_t* buf = (const uint8_t*)ptr;
    size_t pos = 0;
    int last_rc = TM_OK;
    while (pos + 16 <= fsize) {
        if (buf[pos] == 'G' && buf[pos + 1] == 'R' && buf[pos + 2] == 'I' && buf[pos + 3] == 'B') {
            uint64_t msg_len = read_be64(buf + pos + 8);
            if (msg_len >= 20 && pos + msg_len <= fsize) {
                int rc = tm_arome_alt_ingest_grib_msg(w, pkg_id, buf + pos, (size_t)msg_len);
                if (rc != TM_OK) last_rc = rc;
                pos += (size_t)msg_len;
                continue;
            }
        }
        pos++;
    }

    munmap(ptr, fsize);
    if (unlink_after) unlink(grib_path);
    return last_rc;
}

int tm_arome_alt_close(
    TmAromeAltWriter* w,
    TmAromeAltStats* out_stats
) {
    if (!w) return TM_ERR_INVALID_ARG;

    int rc = TM_OK;
    if (w->stage_slot_count > 0) {
        rc = tm_arome_alt_flush_low_block(w);
    }
    free_stage_buffers(w);

    if (w->map_ptr) {
        if (msync(w->map_ptr, w->map_size, MS_SYNC) != 0) {
            rc = TM_ERR_ALLOC;
        }
        munmap(w->map_ptr, w->map_size);
        w->map_ptr = NULL;
    }
    if (w->fd >= 0) {
        close(w->fd);
        w->fd = -1;
    }

    w->stats.total_ms = now_ms() - w->t_open_start_s;
    if (w->stats.t_min > w->stats.t_max) {
        w->stats.t_min = NAN;
        w->stats.t_max = NAN;
    }
    if (out_stats) {
        *out_stats = w->stats;
    }

    pthread_mutex_destroy(&w->lock);
    free(w);
    return rc;
}
