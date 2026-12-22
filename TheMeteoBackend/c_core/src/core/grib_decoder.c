#include "themeteo_grib.h"
#include "themeteo_types.h"

#include <eccodes.h>
#include <libaec.h>
#include <math.h>
#include <stdlib.h>
#include <string.h>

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

static inline int read_grib2_s16(const uint8_t* p) {
    uint16_t u = read_be16(p);
    return (u & 0x8000u) ? -(int)(u & 0x7FFFu) : (int)u;
}

static inline int32_t read_grib2_s8(uint8_t u) {
    return (u & 0x80u) ? -(int32_t)(u & 0x7Fu) : (int32_t)u;
}

static inline int32_t read_grib2_s32(const uint8_t* p) {
    uint32_t u = read_be32(p);
    return (u & 0x80000000u) ? -(int32_t)(u & 0x7FFFFFFFu) : (int32_t)u;
}

static int32_t grib_time_to_hours(int32_t val, uint8_t unit) {
    switch (unit) {
        case 0:  return val / 60;      /* minute */
        case 1:  return val;           /* hour */
        case 2:  return val * 24;      /* day */
        case 10: return val * 3;       /* 3 hours */
        case 11: return val * 6;       /* 6 hours */
        case 12: return val * 12;      /* 12 hours */
        case 13: return val / 3600;    /* second */
        default: return val;
    }
}

int tm_grib_scan_spans(
    const uint8_t* buf,
    size_t len,
    TmGribSpan** out_spans,
    size_t* out_count
) {
    size_t cap = 64;
    size_t count = 0;
    TmGribSpan* spans = (TmGribSpan*)malloc(cap * sizeof(TmGribSpan));
    if (!spans) {
        return TM_ERR_ALLOC;
    }

    size_t pos = 0;
    while (pos + 16 <= len) {
        if (buf[pos] == 'G' && buf[pos + 1] == 'R' &&
            buf[pos + 2] == 'I' && buf[pos + 3] == 'B') {
            uint64_t msg_len = read_be64(buf + pos + 8);
            if (msg_len >= 16 && pos + msg_len <= len) {
                if (count == cap) {
                    cap *= 2;
                    TmGribSpan* tmp = (TmGribSpan*)realloc(spans, cap * sizeof(TmGribSpan));
                    if (!tmp) {
                        free(spans);
                        return TM_ERR_ALLOC;
                    }
                    spans = tmp;
                }
                spans[count].ptr = buf + pos;
                spans[count].length = (size_t)msg_len;
                count++;
                pos += (size_t)msg_len;
                continue;
            }
        }
        pos++;
    }

    if (count == 0) {
        free(spans);
        return TM_ERR_GRIB_SCAN;
    }

    *out_spans = spans;
    *out_count = count;
    return TM_OK;
}

int tm_grib_read_grid_meta(
    const TmGribSpan* span,
    int32_t max_points,
    TmGribGridMeta* out_grid
) {
    if (!span || !out_grid) {
        return TM_ERR_INVALID_ARG;
    }
    codes_handle* h = codes_handle_new_from_message(NULL, span->ptr, span->length);
    if (!h) {
        return TM_ERR_GRIB_DECODE;
    }
    long ni = 0, nj = 0;
    if (codes_get_long(h, "Ni", &ni) != 0 || codes_get_long(h, "Nj", &nj) != 0) {
        codes_handle_delete(h);
        return TM_ERR_GRIB_DECODE;
    }
    long n_pts_long = ni * nj;
    if (n_pts_long <= 0 || n_pts_long > (long)max_points) {
        codes_handle_delete(h);
        return TM_ERR_GRID_MISMATCH;
    }

    out_grid->n_lon = (int32_t)ni;
    out_grid->n_lat = (int32_t)nj;
    out_grid->n_points = (int32_t)n_pts_long;
    codes_get_double(h, "latitudeOfFirstGridPointInDegrees", &out_grid->lat_first);
    codes_get_double(h, "latitudeOfLastGridPointInDegrees", &out_grid->lat_last);
    codes_get_double(h, "longitudeOfFirstGridPointInDegrees", &out_grid->lon_first);
    codes_get_double(h, "longitudeOfLastGridPointInDegrees", &out_grid->lon_last);
    codes_handle_delete(h);
    return TM_OK;
}

int tm_grib_parse_sections_fast(
    const uint8_t* msg,
    size_t len,
    TmGrib2FastMeta* m
) {
    if (len < 16 || msg[7] != 2) {
        return 0;
    }
    memset(m, 0, sizeof(*m));
    m->discipline = msg[6];
    m->surf2_type = 255;
    m->surf2_val = 0xFFFFFFFFu;
    m->stat_type = -1;
    m->bitmap_ind = 255;

    size_t pos = 16;
    int has_s4 = 0, has_s5 = 0, has_s6 = 0, has_s7 = 0;

    while (pos + 5 <= len) {
        if (msg[pos] == '7' && msg[pos + 1] == '7' && msg[pos + 2] == '7' && msg[pos + 3] == '7') {
            break;
        }
        uint32_t sec_len = read_be32(msg + pos);
        if (sec_len < 5 || pos + sec_len > len) {
            return 0;
        }
        uint8_t sec_num = msg[pos + 4];
        const uint8_t* sec = msg + pos;

        if (sec_num == 4 && sec_len >= 28) {
            m->pdt = read_be16(sec + 7);
            m->cat = sec[9];
            m->num = sec[10];
            m->time_unit = sec[17];
            m->forecast_time = read_grib2_s32(sec + 18);
            m->surf_type = sec[22];
            m->surf_scale = read_grib2_s8(sec[23]);
            m->surf_val = read_be32(sec + 24);
            if (sec_len >= 34) {
                m->surf2_type = sec[28];
                m->surf2_scale = read_grib2_s8(sec[29]);
                m->surf2_val = read_be32(sec + 30);
            }
            int32_t ft_h = grib_time_to_hours(m->forecast_time, m->time_unit);
            m->valid_step_hours = ft_h;
            if (m->pdt == 8 && sec_len >= 55) {
                uint8_t n_ranges = sec[41];
                m->stat_type = (int32_t)sec[46];
                m->stat_time_unit = sec[48];
                m->stat_len = (int32_t)read_be32(sec + 49);
                if (n_ranges >= 1) {
                    int32_t total_len_h = 0;
                    for (uint8_t r = 0; r < n_ranges; ++r) {
                        size_t roff = 46 + (size_t)r * 12;
                        if (roff + 7 <= sec_len) {
                            uint8_t r_unit = sec[roff + 2];
                            int32_t r_len = (int32_t)read_be32(sec + roff + 3);
                            total_len_h += grib_time_to_hours(r_len, r_unit);
                        }
                    }
                    m->valid_step_hours = ft_h + total_len_h;
                }
            }
            if ((m->pdt == 1 || m->pdt == 11) && sec_len >= 36) {
                m->pert_num = sec[35];
            }
            has_s4 = 1;
        } else if (sec_num == 5 && sec_len >= 25) {
            m->n_pts = read_be32(sec + 5);
            m->drt = read_be16(sec + 9);
            if (m->drt == 42) {
                m->ref_val = read_be_f32(sec + 11);
                m->bin_scale = read_grib2_s16(sec + 15);
                m->dec_scale = read_grib2_s16(sec + 17);
                m->bpv = sec[19];
                m->ccsds_flags = sec[21];
                m->block_size = sec[22];
                m->rsi = read_be16(sec + 23);
                has_s5 = 1;
            }
        } else if (sec_num == 6 && sec_len >= 6) {
            m->bitmap_ind = sec[5];
            has_s6 = 1;
        } else if (sec_num == 7 && sec_len >= 5) {
            m->sec7_data = sec + 5;
            m->sec7_len = (size_t)(sec_len - 5);
            has_s7 = 1;
        }
        pos += sec_len;
    }

    m->valid_ccsds = (has_s4 && has_s5 && has_s6 && has_s7 &&
                      m->drt == 42 && m->bitmap_ind == 255 && m->bpv <= 16);
    return m->valid_ccsds;
}

int tm_grib_decode_ccsds_to_f32(
    const TmGrib2FastMeta* restrict m,
    uint16_t* restrict scratch_u16,
    float* restrict dst,
    int32_t n_pts
) {
    if ((int32_t)m->n_pts != n_pts) {
        return TM_ERR_GRID_MISMATCH;
    }

    double inv_10d = pow(10.0, -(double)m->dec_scale);
    float ref_scaled = (float)((double)m->ref_val * inv_10d);

    if (m->bpv == 0) {
        for (int32_t p = 0; p < n_pts; ++p) {
            dst[p] = ref_scaled;
        }
        return TM_OK;
    }

    float total_scale = (float)(ldexp(1.0, m->bin_scale) * inv_10d);
    size_t sample_bytes = (m->bpv <= 8) ? 1 : 2;

    struct aec_stream strm;
    memset(&strm, 0, sizeof(strm));
    strm.bits_per_sample = m->bpv;
    strm.block_size = m->block_size;
    strm.rsi = m->rsi;
    strm.flags = (unsigned int)(m->ccsds_flags & ~AEC_DATA_MSB);
    strm.next_in = m->sec7_data;
    strm.avail_in = m->sec7_len;
    strm.next_out = (unsigned char*)scratch_u16;
    strm.avail_out = (size_t)n_pts * sample_bytes;

    int rc = aec_buffer_decode(&strm);
    if (rc != AEC_OK) {
        return TM_ERR_GRIB_DECODE;
    }

    if (sample_bytes == 1) {
        const uint8_t* raw = (const uint8_t*)scratch_u16;
        for (int32_t p = 0; p < n_pts; ++p) {
            dst[p] = ref_scaled + (float)raw[p] * total_scale;
        }
    } else {
        const uint16_t* raw = scratch_u16;
        for (int32_t p = 0; p < n_pts; ++p) {
            dst[p] = ref_scaled + (float)raw[p] * total_scale;
        }
    }
    return TM_OK;
}

int tm_grib_fallback_eccodes_decode(
    const TmGribSpan* restrict span,
    int32_t n_pts,
    float* restrict dst
) {
    codes_handle* h = codes_handle_new_from_message(NULL, span->ptr, span->length);
    if (!h) {
        return TM_ERR_GRIB_DECODE;
    }
    long ni = 0, nj = 0;
    codes_get_long(h, "Ni", &ni);
    codes_get_long(h, "Nj", &nj);
    if ((int32_t)(ni * nj) != n_pts) {
        codes_handle_delete(h);
        return TM_ERR_GRID_MISMATCH;
    }
    double* tmp = (double*)malloc((size_t)n_pts * sizeof(double));
    if (!tmp) {
        codes_handle_delete(h);
        return TM_ERR_ALLOC;
    }
    size_t val_len = (size_t)n_pts;
    int rc = codes_get_double_array(h, "values", tmp, &val_len);
    codes_handle_delete(h);
    if (rc != 0 || (int32_t)val_len != n_pts) {
        free(tmp);
        return TM_ERR_GRIB_DECODE;
    }
    for (int32_t p = 0; p < n_pts; ++p) {
        dst[p] = (float)tmp[p];
    }
    free(tmp);
    return TM_OK;
}
