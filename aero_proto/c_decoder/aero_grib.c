#include <libaec.h>
#include <math.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>

#define AERO_OK 0
#define AERO_ERR_INVALID -1
#define AERO_ERR_UNSUPPORTED_DRT -2
#define AERO_ERR_GRID_MISMATCH -3
#define AERO_ERR_ALLOC -4
#define AERO_ERR_DECODE -5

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

static inline uint32_t read_bits_be(const uint8_t* data, size_t bit_offset, int nbits) {
    uint32_t val = 0;
    for (int i = 0; i < nbits; ++i) {
        size_t pos = bit_offset + (size_t)i;
        uint8_t bit = (uint8_t)((data[pos >> 3] >> (7 - (pos & 7))) & 1u);
        val = (val << 1) | bit;
    }
    return val;
}

static void scatter_with_bitmap_crop(
    const float* unpacked,
    int32_t n_unpacked,
    const uint8_t* bitmap_data,
    size_t bitmap_len,
    int32_t full_ni,
    int32_t full_nj,
    int32_t y0,
    int32_t y1,
    int32_t y_step,
    int32_t x0,
    int32_t x1,
    int32_t x_step,
    float* dst_crop
) {
    int32_t full_n = full_ni * full_nj;
    int32_t out_idx = 0;

    if (!bitmap_data) {
        for (int32_t y = y0; y <= y1; y += y_step) {
            const float* row = unpacked + (size_t)y * (size_t)full_ni;
            for (int32_t x = x0; x <= x1; x += x_step) {
                dst_crop[out_idx++] = row[x];
            }
        }
        return;
    }

    float* full = (float*)malloc((size_t)full_n * sizeof(float));
    if (!full) {
        return;
    }
    int32_t u_idx = 0;
    for (int32_t p = 0; p < full_n; ++p) {
        size_t byte_i = (size_t)p >> 3;
        int bit_i = 7 - (p & 7);
        if (byte_i < bitmap_len && ((bitmap_data[byte_i] >> bit_i) & 1u) && u_idx < n_unpacked) {
            full[p] = unpacked[u_idx++];
        } else {
            full[p] = NAN;
        }
    }
    for (int32_t y = y0; y <= y1; y += y_step) {
        const float* row = full + (size_t)y * (size_t)full_ni;
        for (int32_t x = x0; x <= x1; x += x_step) {
            dst_crop[out_idx++] = row[x];
        }
    }
    free(full);
}

/**
 * Decode a single GRIB2 message (DRT 42 CCSDS/libaec or DRT 0 simple packing)
 * and write only the requested cropped & strided slice directly into dst_crop.
 *
 * Slices are inclusive: y in [y0..y1] step y_step, x in [x0..x1] step x_step.
 */
int aero_decode_grib2_crop(
    const uint8_t* msg,
    size_t msg_len,
    int32_t full_ni,
    int32_t full_nj,
    int32_t y0,
    int32_t y1,
    int32_t y_step,
    int32_t x0,
    int32_t x1,
    int32_t x_step,
    float* dst_crop,
    int32_t* out_bpv
) {
    if (!msg || !dst_crop || msg_len < 32 || full_ni <= 0 || full_nj <= 0) {
        return AERO_ERR_INVALID;
    }
    if (msg[0] != 'G' || msg[1] != 'R' || msg[2] != 'I' || msg[3] != 'B' || msg[7] != 2) {
        return AERO_ERR_INVALID;
    }
    if (y0 < 0 || y1 >= full_nj || y0 > y1 || y_step <= 0 ||
        x0 < 0 || x1 >= full_ni || x0 > x1 || x_step <= 0) {
        return AERO_ERR_INVALID;
    }

    uint64_t total_len = read_be64(msg + 8);
    if (total_len > msg_len) {
        total_len = msg_len;
    }

    int32_t n_pts = 0;
    uint16_t drt = 0xFFFFu;
    float ref_val = 0.0f;
    int bin_scale = 0;
    int dec_scale = 0;
    uint8_t bpv = 0;
    uint8_t ccsds_flags = 0;
    uint8_t block_size = 0;
    uint16_t rsi = 0;
    uint8_t bitmap_ind = 255;
    const uint8_t* bitmap_data = NULL;
    size_t bitmap_len = 0;
    const uint8_t* sec7_data = NULL;
    size_t sec7_len = 0;
    int has_s5 = 0, has_s6 = 0, has_s7 = 0;

    size_t pos = 16;
    while (pos + 5 <= total_len) {
        if (msg[pos] == '7' && msg[pos + 1] == '7' && msg[pos + 2] == '7' && msg[pos + 3] == '7') {
            break;
        }
        uint32_t sec_len = read_be32(msg + pos);
        if (sec_len < 5 || pos + sec_len > total_len) {
            return AERO_ERR_INVALID;
        }
        const uint8_t* sec = msg + pos;
        uint8_t sec_num = sec[4];

        if (sec_num == 5 && sec_len >= 20) {
            n_pts = (int32_t)read_be32(sec + 5);
            drt = read_be16(sec + 9);
            ref_val = read_be_f32(sec + 11);
            bin_scale = read_grib2_s16(sec + 15);
            dec_scale = read_grib2_s16(sec + 17);
            bpv = sec[19];
            if (drt == 42 && sec_len >= 25) {
                ccsds_flags = sec[21];
                block_size = sec[22];
                rsi = read_be16(sec + 23);
            }
            has_s5 = 1;
        } else if (sec_num == 6 && sec_len >= 6) {
            bitmap_ind = sec[5];
            if (bitmap_ind == 0 && sec_len > 6) {
                bitmap_data = sec + 6;
                bitmap_len = (size_t)(sec_len - 6);
            }
            has_s6 = 1;
        } else if (sec_num == 7 && sec_len >= 5) {
            sec7_data = sec + 5;
            sec7_len = (size_t)(sec_len - 5);
            has_s7 = 1;
        }
        pos += sec_len;
    }

    if (!has_s5 || !has_s6 || !has_s7) {
        return AERO_ERR_INVALID;
    }
    if (out_bpv) {
        *out_bpv = (int32_t)bpv;
    }

    int32_t full_n = full_ni * full_nj;
    if (bitmap_ind == 255 && n_pts != full_n) {
        return AERO_ERR_GRID_MISMATCH;
    }
    if (bitmap_ind != 255 && bitmap_ind != 0) {
        return AERO_ERR_DECODE;
    }
    if (n_pts <= 0 || n_pts > full_n) {
        return AERO_ERR_GRID_MISMATCH;
    }
    if (drt != 42 && drt != 0) {
        return AERO_ERR_UNSUPPORTED_DRT;
    }

    double inv_10d = pow(10.0, -(double)dec_scale);
    float ref_scaled = (float)((double)ref_val * inv_10d);

    /* Fast path for constant field (bpv == 0) */
    if (bpv == 0) {
        int32_t out_idx = 0;
        if (bitmap_ind == 255) {
            for (int32_t y = y0; y <= y1; y += y_step) {
                for (int32_t x = x0; x <= x1; x += x_step) {
                    dst_crop[out_idx++] = ref_scaled;
                }
            }
        } else {
            for (int32_t y = y0; y <= y1; y += y_step) {
                for (int32_t x = x0; x <= x1; x += x_step) {
                    int32_t p = y * full_ni + x;
                    size_t byte_i = (size_t)p >> 3;
                    int bit_i = 7 - (p & 7);
                    dst_crop[out_idx++] = (byte_i < bitmap_len && ((bitmap_data[byte_i] >> bit_i) & 1u))
                        ? ref_scaled : NAN;
                }
            }
        }
        return AERO_OK;
    }

    float total_scale = (float)(ldexp(1.0, bin_scale) * inv_10d);
    float* unpacked = (float*)malloc((size_t)n_pts * sizeof(float));
    if (!unpacked) {
        return AERO_ERR_ALLOC;
    }

    if (drt == 42) {
        if (bpv > 32) {
            free(unpacked);
            return AERO_ERR_DECODE;
        }
        size_t sample_bytes = (bpv <= 8) ? 1 : ((bpv <= 16) ? 2 : 4);
        size_t raw_size = (size_t)n_pts * sample_bytes;
        unsigned char* raw = (unsigned char*)malloc(raw_size);
        if (!raw) {
            free(unpacked);
            return AERO_ERR_ALLOC;
        }

        struct aec_stream strm;
        memset(&strm, 0, sizeof(strm));
        strm.bits_per_sample = bpv;
        strm.block_size = block_size;
        strm.rsi = rsi;
        strm.flags = (unsigned int)(ccsds_flags & ~AEC_DATA_MSB);
        strm.next_in = sec7_data;
        strm.avail_in = sec7_len;
        strm.next_out = raw;
        strm.avail_out = raw_size;

        int rc = aec_buffer_decode(&strm);
        if (rc != AEC_OK) {
            free(raw);
            free(unpacked);
            return AERO_ERR_DECODE;
        }

        if (sample_bytes == 1) {
            const uint8_t* s = (const uint8_t*)raw;
            for (int32_t i = 0; i < n_pts; ++i) {
                unpacked[i] = ref_scaled + (float)s[i] * total_scale;
            }
        } else if (sample_bytes == 2) {
            const uint16_t* s = (const uint16_t*)raw;
            for (int32_t i = 0; i < n_pts; ++i) {
                unpacked[i] = ref_scaled + (float)s[i] * total_scale;
            }
        } else {
            const uint32_t* s = (const uint32_t*)raw;
            for (int32_t i = 0; i < n_pts; ++i) {
                unpacked[i] = ref_scaled + (float)s[i] * total_scale;
            }
        }
        free(raw);
    } else {
        /* DRT 0: Simple Packing */
        if (bpv > 32 || (size_t)n_pts * (size_t)bpv > sec7_len * 8u) {
            free(unpacked);
            return AERO_ERR_DECODE;
        }
        size_t bit_pos = 0;
        for (int32_t i = 0; i < n_pts; ++i) {
            uint32_t v = read_bits_be(sec7_data, bit_pos, (int)bpv);
            unpacked[i] = ref_scaled + (float)v * total_scale;
            bit_pos += (size_t)bpv;
        }
    }

    /* Check for bitmap scatter edge case: if bitmap_ind==0 and n_pts==full_n, wait —
       in GRIB2 with bitmap_ind==0, Section 5 dataPoints equals count of 1-bits in bitmap. */
    if (bitmap_ind == 0) {
        scatter_with_bitmap_crop(
            unpacked, n_pts, bitmap_data, bitmap_len,
            full_ni, full_nj, y0, y1, y_step, x0, x1, x_step, dst_crop
        );
    } else {
        scatter_with_bitmap_crop(
            unpacked, n_pts, NULL, 0,
            full_ni, full_nj, y0, y1, y_step, x0, x1, x_step, dst_crop
        );
    }

    free(unpacked);
    return AERO_OK;
}
