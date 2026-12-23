#define _GNU_SOURCE
#include "themeteo_serializer.h"
#include "themeteo_wmo.h"
#include "mid_term_common.h"
#include "simd_internal.h"

#include <errno.h>
#include <fcntl.h>
#include <immintrin.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>
#ifdef __linux__
#include <linux/falloc.h>
#endif

static inline uint16_t f32_to_f16_bits(float val) {
    if (isnan(val)) {
        return 0x7E00u;
    }
    return _cvtss_sh(val, _MM_FROUND_TO_NEAREST_INT | _MM_FROUND_NO_EXC);
}

static inline float f16_bits_to_f32(uint16_t h) {
    return _cvtsh_ss(h);
}

static inline float round_precip_c(float val) {
    return (val > 2.0f) ? roundf(val) : val;
}

static inline uint8_t to_temp_i8(float val, float scale) {
    if (isnan(val)) {
        return 128u;
    }
    int v = (int)roundf(val * scale);
    if (v < -128) v = -128;
    else if (v > 127) v = 127;
    return (uint8_t)(v & 0xFF);
}

static inline uint8_t to_press_u8(float val) {
    if (isnan(val)) {
        return 0u;
    }
    int v = (int)roundf(val - 850.0f);
    if (v < 0) return 0u;
    if (v > 255) return 255u;
    return (uint8_t)v;
}

static inline uint8_t to_i8(float val) {
    if (isnan(val) || val < 0.0f) {
        return 255u;
    }
    int v = (int)roundf(val);
    if (v > 100) return 100u;
    return (uint8_t)v;
}

static inline size_t write_u16_le(uint8_t* buf, size_t off, uint16_t val) {
    buf[off] = (uint8_t)(val & 0xFFu);
    buf[off + 1] = (uint8_t)((val >> 8) & 0xFFu);
    return off + 2;
}

static inline size_t write_u32_le(uint8_t* buf, size_t off, uint32_t val) {
    buf[off] = (uint8_t)(val & 0xFFu);
    buf[off + 1] = (uint8_t)((val >> 8) & 0xFFu);
    buf[off + 2] = (uint8_t)((val >> 16) & 0xFFu);
    buf[off + 3] = (uint8_t)((val >> 24) & 0xFFu);
    return off + 4;
}

static inline size_t write_f32_le(uint8_t* buf, size_t off, float val) {
    uint32_t u = 0;
    memcpy(&u, &val, sizeof(u));
    return write_u32_le(buf, off, u);
}

static inline size_t write_f16_le(uint8_t* buf, size_t off, float val) {
    return write_u16_le(buf, off, f32_to_f16_bits(val));
}

static inline size_t write_varint_u64(uint8_t* buf, size_t off, uint64_t v) {
    while (v >= 128ULL) {
        buf[off++] = (uint8_t)((v & 0x7FULL) | 0x80ULL);
        v >>= 7;
    }
    buf[off++] = (uint8_t)(v & 0x7FULL);
    return off;
}

static inline size_t varint_len_u64(uint64_t v) {
    size_t n = 1;
    while (v >= 128ULL) {
        v >>= 7;
        n++;
    }
    return n;
}

static inline uint32_t zigzag32(int32_t n) {
    return (uint32_t)(((uint32_t)n << 1) ^ (uint32_t)(n >> 31));
}

static uint8_t* open_mmap_out(const char* path, size_t total_bytes, int* out_fd) {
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

static void serialize_short_step(
    uint8_t* dst,
    const TmShortTermPoint* s,
    uint8_t zz_step,
    float temp_scale,
    int sanitize_valid_wind
) {
    dst[0] = 0x2A;
    dst[1] = 0x1F;
    dst[2] = 0x08;
    dst[3] = zz_step;

    dst[4] = 0x12;
    dst[5] = 0x0E;

    float ws = s->wind_speed;
    float wdir = s->wind_direction;
    float wg = s->wind_gust_speed;

    if (sanitize_valid_wind && s->valid_point) {
        if (isnan(ws) || ws < 0.0f) ws = 0.0f;
        if (isnan(wdir)) {
            wdir = 0.0f;
        } else {
            wdir = wdir - 360.0f * floorf(wdir * (1.0f / 360.0f));
            if (wdir >= 360.0f) wdir -= 360.0f;
            if (wdir < 0.0f) wdir += 360.0f;
        }
        if (isnan(wg) || wg < ws) wg = ws;
    }

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    __m256 v_f16 = _mm256_set_ps(
        0.0f,
        s->precipitation_cond,
        s->precipitation_q90,
        s->snow_precipitation,
        s->total_precipitation,
        wg,
        wdir,
        ws
    );
    const __m256 precip_mask = _mm256_castsi256_ps(_mm256_setr_epi32(0, 0, 0, -1, -1, -1, -1, 0));
    v_f16 = _mm256_blendv_ps(v_f16, tm_avx2_round_precip_ps(v_f16), precip_mask);
    __m128i h_f16 = tm_avx2_f32_to_f16_exact(v_f16);
    uint64_t f16_lo = (uint64_t)_mm_cvtsi128_si64(h_f16);
    uint64_t f16_hi = (uint64_t)_mm_extract_epi64(h_f16, 1);
    memcpy(dst + 6, &f16_lo, 8);
    memcpy(dst + 14, &f16_hi, 6);

    dst[20] = 0x1A;
    dst[21] = 0x0B;

    __m256 v_b = _mm256_set_ps(
        s->medium_cloud_cover,
        s->low_cloud_cover,
        s->relative_humidity,
        s->probability_of_thunderstorm,
        s->probability_of_precip,
        s->pressure,
        s->apparent_temperature,
        s->temperature
    );
    __m256i v_ti8 = tm_avx2_to_temp_i8_vec(v_b, _mm256_set1_ps(temp_scale));
    __m256i v_pu8 = tm_avx2_to_press_u8_vec(v_b);
    __m256i v_pi8 = tm_avx2_to_i8_vec(v_b);
    const __m256i m_t = _mm256_setr_epi32(-1, -1, 0, 0, 0, 0, 0, 0);
    const __m256i m_p = _mm256_setr_epi32(0, 0, -1, 0, 0, 0, 0, 0);
    __m256i v_comb = _mm256_blendv_epi8(v_pi8, v_ti8, m_t);
    v_comb = _mm256_blendv_epi8(v_comb, v_pu8, m_p);
    uint64_t b8 = tm_avx2_pack_8xi32_to_u64(v_comb);

    int32_t wmo_raw = s->wmo_int;
    uint8_t wmo_u8 = 255u;
    if (wmo_raw >= 0 && wmo_raw != 255) {
        wmo_u8 = (wmo_raw > 99) ? 99u : (uint8_t)wmo_raw;
    }
    uint8_t temp_u8 = (uint8_t)(b8 & 0xFFu);
    if ((wmo_u8 == 45u || wmo_u8 == 48u) && temp_u8 != 128u) {
        wmo_u8 = (temp_u8 >= 1u && temp_u8 <= 127u) ? 45u : 48u;
    }

    dst[22] = wmo_u8;
    memcpy(dst + 23, &b8, 8);
    dst[31] = to_i8(s->high_cloud_cover);
    dst[32] = to_i8(s->total_cloud_cover);
#else
    write_f16_le(dst, 6, ws);
    write_f16_le(dst, 8, wdir);
    write_f16_le(dst, 10, wg);
    write_f16_le(dst, 12, round_precip_c(s->total_precipitation));
    write_f16_le(dst, 14, round_precip_c(s->snow_precipitation));
    write_f16_le(dst, 16, round_precip_c(s->precipitation_q90));
    write_f16_le(dst, 18, round_precip_c(s->precipitation_cond));

    dst[20] = 0x1A;
    dst[21] = 0x0B;

    int32_t wmo_raw = s->wmo_int;
    uint8_t wmo_u8 = 255u;
    if (wmo_raw >= 0 && wmo_raw != 255) {
        wmo_u8 = (wmo_raw > 99) ? 99u : (uint8_t)wmo_raw;
    }

    uint8_t temp_u8 = to_temp_i8(s->temperature, temp_scale);
    if ((wmo_u8 == 45u || wmo_u8 == 48u) && temp_u8 != 128u) {
        wmo_u8 = (temp_u8 >= 1u && temp_u8 <= 127u) ? 45u : 48u;
    }

    dst[22] = wmo_u8;
    dst[23] = temp_u8;
    dst[24] = to_temp_i8(s->apparent_temperature, temp_scale);
    dst[25] = to_press_u8(s->pressure);
    dst[26] = to_i8(s->probability_of_precip);
    dst[27] = to_i8(s->probability_of_thunderstorm);
    dst[28] = to_i8(s->relative_humidity);
    dst[29] = to_i8(s->low_cloud_cover);
    dst[30] = to_i8(s->medium_cloud_cover);
    dst[31] = to_i8(s->high_cloud_cover);
    dst[32] = to_i8(s->total_cloud_cover);
#endif
}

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
) {
    if (!grid || !model_name || !out_buf || dim0 <= 0 || dim1 <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    int32_t n_steps = 0;
    int32_t n_points = 0;
    if (layout == TM_LAYOUT_LAT_LON_STEP) {
        if (dim2 <= 0) return TM_ERR_INVALID_ARG;
        n_points = dim0 * dim1;
        n_steps = dim2;
    } else if (layout == TM_LAYOUT_STEP_LAT_LON) {
        if (dim2 <= 0) return TM_ERR_INVALID_ARG;
        n_steps = dim0;
        n_points = dim1 * dim2;
    } else if (layout == TM_LAYOUT_STEP_POINTS) {
        n_steps = dim0;
        n_points = dim1;
    } else {
        return TM_ERR_INVALID_ARG;
    }

    if (n_steps <= 0 || n_steps > 256 || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    size_t model_len = strlen(model_name);
    if (model_len == 0 || model_len > 64) {
        return TM_ERR_INVALID_ARG;
    }

    uint8_t header_static[96];
    size_t hs_len = 0;
    header_static[hs_len++] = 0x1A;
    hs_len = write_varint_u64(header_static, hs_len, (uint64_t)model_len);
    memcpy(header_static + hs_len, model_name, model_len);
    hs_len += model_len;
    header_static[hs_len++] = 0x20;
    hs_len = write_varint_u64(header_static, hs_len, (uint64_t)reference_00z_ts);

    int32_t header_len = (int32_t)(10 + hs_len);
    int32_t pt_size = header_len + n_steps * 33;
    size_t total_bytes = (size_t)n_points * (size_t)pt_size;
    if (out_buf_bytes < total_bytes) {
        return TM_ERR_GRID_MISMATCH;
    }

    uint8_t step_zigzag[256];
    for (int32_t s = 0; s < n_steps; ++s) {
        step_zigzag[s] = (uint8_t)zigzag32(s - 12);
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        uint8_t* pt_buf = out_buf + (size_t)p * (size_t)pt_size;
        const TmShortTermPoint* sample = (layout == TM_LAYOUT_LAT_LON_STEP)
            ? &grid[(size_t)p * (size_t)n_steps]
            : &grid[(size_t)p];

        pt_buf[0] = 0x0D;
        write_f32_le(pt_buf, 1, sample->latitude);
        pt_buf[5] = 0x15;
        write_f32_le(pt_buf, 6, sample->longitude);
        memcpy(pt_buf + 10, header_static, hs_len);

        uint8_t* step_dst = pt_buf + header_len;
        if (layout == TM_LAYOUT_LAT_LON_STEP) {
            const TmShortTermPoint* base = &grid[(size_t)p * (size_t)n_steps];
            for (int32_t s_idx = 0; s_idx < n_steps; ++s_idx) {
                serialize_short_step(
                    step_dst + (size_t)s_idx * 33,
                    &base[s_idx],
                    step_zigzag[s_idx],
                    temp_scale,
                    sanitize_valid_wind
                );
            }
        } else {
            for (int32_t s_idx = 0; s_idx < n_steps; ++s_idx) {
                const TmShortTermPoint* pt = &grid[(size_t)s_idx * (size_t)n_points + (size_t)p];
                serialize_short_step(
                    step_dst + (size_t)s_idx * 33,
                    pt,
                    step_zigzag[s_idx],
                    temp_scale,
                    sanitize_valid_wind
                );
            }
        }
    }

    double elapsed_ms = (omp_get_wtime() - t0) * 1000.0;
    if (out_res) {
        out_res->point_byte_size = pt_size;
        out_res->header_len = header_len;
        out_res->n_points = n_points;
        out_res->total_bytes = (int64_t)total_bytes;
        out_res->elapsed_ms = elapsed_ms;
    }
    return TM_OK;
}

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
) {
    if (!grid || !model_name || !out_bin_path || dim0 <= 0 || dim1 <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    int32_t n_steps = (layout == TM_LAYOUT_LAT_LON_STEP) ? dim2 : dim0;
    int32_t n_points = (layout == TM_LAYOUT_STEP_POINTS) ? dim1
                     : (layout == TM_LAYOUT_LAT_LON_STEP ? (dim0 * dim1) : (dim1 * dim2));
    if (n_steps <= 0 || n_steps > 256 || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    size_t model_len = strlen(model_name);
    if (model_len == 0 || model_len > 64) {
        return TM_ERR_INVALID_ARG;
    }
    int32_t header_len = (int32_t)(10 + 1 + varint_len_u64((uint64_t)model_len) + model_len
                                     + 1 + varint_len_u64((uint64_t)reference_00z_ts));
    size_t total_bytes = (size_t)n_points * (size_t)(header_len + n_steps * 33);

    int fd = -1;
    uint8_t* out = open_mmap_out(out_bin_path, total_bytes, &fd);
    if (!out) {
        return TM_ERR_ALLOC;
    }

    int rc = tm_serialize_short_term_buf(
        grid, layout, dim0, dim1, dim2, model_name, reference_00z_ts,
        temp_scale, sanitize_valid_wind, out, total_bytes, n_threads, out_res
    );

    munmap(out, total_bytes);
    close(fd);
    return rc;
}

static size_t write_medium_step(
    uint8_t* buf,
    size_t off,
    const TmMediumTermPoint* s,
    int32_t hour_offset
) {
    uint32_t zz = zigzag32(hour_offset);
    size_t zz_len = varint_len_u64((uint64_t)zz);
    uint8_t step_body_len = (uint8_t)(1 + zz_len + 20 + 20);

    buf[off] = 0x22;
    buf[off + 1] = step_body_len;
    off += 2;

    buf[off++] = 0x08;
    off = write_varint_u64(buf, off, (uint64_t)zz);

    buf[off] = 0x12;
    buf[off + 1] = 0x12;
    off += 2;

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const uint8_t* sp = (const uint8_t*)s;
    memcpy(buf + off, sp + 38, 14);
    off += 14;

    __m128i h_pr = _mm_set_epi16(0, 0, 0, 0, 0, 0, (short)s->snow_precipitation, (short)s->total_precipitation);
    __m128 f_pr = _mm_cvtph_ps(h_pr);
    __m256 f_pr256 = _mm256_castps128_ps256(f_pr);
    __m256 r_pr = tm_avx2_round_precip_ps(f_pr256);
    __m128i h_pr_out = tm_avx2_f32_to_f16_exact(r_pr);
    uint32_t pr_u32 = (uint32_t)_mm_cvtsi128_si32(h_pr_out);
    memcpy(buf + off, &pr_u32, 4);
    off += 4;

    buf[off] = 0x1A;
    buf[off + 1] = 0x12;
    off += 2;

    int32_t wmo_raw = (int32_t)s->wmo_int;
    uint8_t wmo_u8 = 255u;
    if (wmo_raw >= 0 && wmo_raw != 255) {
        wmo_u8 = (wmo_raw > 99) ? 99u : (uint8_t)wmo_raw;
    }
    buf[off] = wmo_u8;

    /* Load 8 f16s at offset 14: t_p10..at_p90 (0..5), rh_p10, rh (6..7) */
    __m256 v_a = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(sp + 14)));
    __m256i v_ta = tm_avx2_to_temp_i8_vec(v_a, _mm256_set1_ps(1.0f));
    __m256i v_ra = tm_avx2_to_i8_vec(v_a);
    const __m256i m_0_5 = _mm256_setr_epi32(-1, -1, -1, -1, -1, -1, 0, 0);
    uint64_t u64_a = tm_avx2_pack_8xi32_to_u64(_mm256_blendv_epi8(v_ra, v_ta, m_0_5));
    memcpy(buf + off + 1, &u64_a, 6);
    buf[off + 12] = (uint8_t)((u64_a >> 48) & 0xFFu);
    buf[off + 13] = (uint8_t)((u64_a >> 56) & 0xFFu);

    /* Load 8 f16s at offset 30: rh_p90 (0), press_p10..press_p90 (1..3), ... */
    __m256 v_b = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(sp + 30)));
    __m256i v_pb = tm_avx2_to_press_u8_vec(v_b);
    __m256i v_rb = tm_avx2_to_i8_vec(v_b);
    const __m256i m_1_3 = _mm256_setr_epi32(0, -1, -1, -1, 0, 0, 0, 0);
    uint64_t u64_b = tm_avx2_pack_8xi32_to_u64(_mm256_blendv_epi8(v_rb, v_pb, m_1_3));
    buf[off + 14] = (uint8_t)(u64_b & 0xFFu);
    buf[off + 7] = (uint8_t)((u64_b >> 8) & 0xFFu);
    buf[off + 8] = (uint8_t)((u64_b >> 16) & 0xFFu);
    buf[off + 9] = (uint8_t)((u64_b >> 24) & 0xFFu);

    /* Load pop, p_instab (off 10..13) + tcc_p10, tcc, tcc_p90 (off 60..65) */
    __m128i h_c = _mm_set_epi16(
        0, 0, 0,
        (short)s->total_cloud_cover_p90, (short)s->total_cloud_cover, (short)s->total_cloud_cover_p10,
        (short)s->probability_of_instability, (short)s->probability_of_precip
    );
    __m256 v_c = _mm256_cvtph_ps(h_c);
    uint64_t u64_c = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_i8_vec(v_c));
    buf[off + 10] = (uint8_t)(u64_c & 0xFFu);
    buf[off + 11] = (uint8_t)((u64_c >> 8) & 0xFFu);
    buf[off + 15] = (uint8_t)((u64_c >> 24) & 0xFFu); /* tcc */
    buf[off + 16] = (uint8_t)((u64_c >> 16) & 0xFFu); /* tcc_p10 */
    buf[off + 17] = (uint8_t)((u64_c >> 32) & 0xFFu); /* tcc_p90 */
    return off + 18;
#else
    off = write_u16_le(buf, off, s->wind_speed_p10);
    off = write_u16_le(buf, off, s->wind_speed);
    off = write_u16_le(buf, off, s->wind_speed_p90);
    off = write_u16_le(buf, off, s->wind_direction);
    off = write_u16_le(buf, off, s->wind_gust_speed_p10);
    off = write_u16_le(buf, off, s->wind_gust_speed);
    off = write_u16_le(buf, off, s->wind_gust_speed_p90);
    off = write_f16_le(buf, off, round_precip_c(f16_bits_to_f32(s->total_precipitation)));
    off = write_f16_le(buf, off, round_precip_c(f16_bits_to_f32(s->snow_precipitation)));

    buf[off] = 0x1A;
    buf[off + 1] = 0x12;
    off += 2;

    int32_t wmo_raw = (int32_t)s->wmo_int;
    uint8_t wmo_u8 = 255u;
    if (wmo_raw >= 0 && wmo_raw != 255) {
        wmo_u8 = (wmo_raw > 99) ? 99u : (uint8_t)wmo_raw;
    }

    buf[off + 0] = wmo_u8;
    buf[off + 1] = to_temp_i8(f16_bits_to_f32(s->temperature_p10), 1.0f);
    buf[off + 2] = to_temp_i8(f16_bits_to_f32(s->temperature), 1.0f);
    buf[off + 3] = to_temp_i8(f16_bits_to_f32(s->temperature_p90), 1.0f);
    buf[off + 4] = to_temp_i8(f16_bits_to_f32(s->apparent_temperature_p10), 1.0f);
    buf[off + 5] = to_temp_i8(f16_bits_to_f32(s->apparent_temperature), 1.0f);
    buf[off + 6] = to_temp_i8(f16_bits_to_f32(s->apparent_temperature_p90), 1.0f);
    buf[off + 7] = to_press_u8(f16_bits_to_f32(s->pressure_p10));
    buf[off + 8] = to_press_u8(f16_bits_to_f32(s->pressure));
    buf[off + 9] = to_press_u8(f16_bits_to_f32(s->pressure_p90));
    buf[off + 10] = to_i8(f16_bits_to_f32(s->probability_of_precip));
    buf[off + 11] = to_i8(f16_bits_to_f32(s->probability_of_instability));
    buf[off + 12] = to_i8(f16_bits_to_f32(s->relative_humidity_p10));
    buf[off + 13] = to_i8(f16_bits_to_f32(s->relative_humidity));
    buf[off + 14] = to_i8(f16_bits_to_f32(s->relative_humidity_p90));
    buf[off + 15] = to_i8(f16_bits_to_f32(s->total_cloud_cover));
    buf[off + 16] = to_i8(f16_bits_to_f32(s->total_cloud_cover_p10));
    buf[off + 17] = to_i8(f16_bits_to_f32(s->total_cloud_cover_p90));
    return off + 18;
#endif
}

static size_t write_long_term_scenario(
    uint8_t* buf,
    size_t off,
    const TmAifsScenario* scen
) {
    buf[off] = 0x22;
    buf[off + 1] = 0x80;
    buf[off + 2] = 0x01;
    off += 3;

    float prob = scen->probability;
    int is_valid = (prob > 0.0f);

    buf[off++] = 0x0D;
    off = write_f32_le(buf, off, is_valid ? prob : 0.0f);

    buf[off] = 0x10;
    buf[off + 1] = is_valid ? 0x01 : 0x00;
    off += 2;

    buf[off] = 0x1A;
    buf[off + 1] = 0x40;
    off += 2;

    if (is_valid) {
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
        const float* fp = (const float*)scen;
        /* wind_speed_p10[4]..precipitation[4] = 32 contiguous floats at offset 148 (index 37) */
        __m256 w0 = _mm256_loadu_ps(fp + 37);
        __m256 w1 = _mm256_loadu_ps(fp + 45);
        __m256 w2 = _mm256_loadu_ps(fp + 53);
        __m256 w3 = _mm256_loadu_ps(fp + 61);
        const __m256 hi4_mask = _mm256_castsi256_ps(_mm256_setr_epi32(0, 0, 0, 0, -1, -1, -1, -1));
        w3 = _mm256_blendv_ps(w3, tm_avx2_round_precip_ps(w3), hi4_mask);
        _mm_storeu_si128((__m128i*)(buf + off + 0),  tm_avx2_f32_to_f16_exact(w0));
        _mm_storeu_si128((__m128i*)(buf + off + 16), tm_avx2_f32_to_f16_exact(w1));
        _mm_storeu_si128((__m128i*)(buf + off + 32), tm_avx2_f32_to_f16_exact(w2));
        _mm_storeu_si128((__m128i*)(buf + off + 48), tm_avx2_f32_to_f16_exact(w3));
        off += 64;
#else
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed_p10[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed_p90[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_direction[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed_p10[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed_p90[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, round_precip_c(scen->precipitation[k]));
#endif
    } else {
        memset(buf + off, 0, 64);
        off += 64;
    }

    buf[off] = 0x22;
    buf[off + 1] = 0x30;
    off += 2;

    if (is_valid) {
#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
        const float* fp = (const float*)scen;
        for (int k = 0; k < 4; ++k) {
            int32_t w = scen->wmo_code[k];
            buf[off + k] = (w >= 0 && w != 255) ? (uint8_t)(w > 99 ? 99 : w) : 255u;
        }
        off += 4;

        /* temperature_p10[4]..apparent_temperature_p90[4] = 24 floats at offset 4 (index 1) */
        const __m256 v_one = _mm256_set1_ps(1.0f);
        uint64_t t0_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_temp_i8_vec(_mm256_loadu_ps(fp + 1), v_one));
        uint64_t t1_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_temp_i8_vec(_mm256_loadu_ps(fp + 9), v_one));
        uint64_t t2_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_temp_i8_vec(_mm256_loadu_ps(fp + 17), v_one));
        memcpy(buf + off + 0,  &t0_u64, 8);
        memcpy(buf + off + 8,  &t1_u64, 8);
        memcpy(buf + off + 16, &t2_u64, 8);
        off += 24;

        /* pressure_p10[4]..pressure_p90[4] = 12 floats at offset 100 (index 25) */
        uint64_t p0_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_press_u8_vec(_mm256_loadu_ps(fp + 25)));
        uint64_t p1_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_press_u8_vec(_mm256_castps128_ps256(_mm_loadu_ps(fp + 33))));
        memcpy(buf + off + 0, &p0_u64, 8);
        memcpy(buf + off + 8, &p1_u64, 4);
        off += 12;

        /* precipitation_probability[4], total_cloud_cover[4] = 8 floats at offset 276 (index 69) */
        uint64_t pr_u64 = tm_avx2_pack_8xi32_to_u64(tm_avx2_to_i8_vec(_mm256_loadu_ps(fp + 69)));
        memcpy(buf + off, &pr_u64, 8);
        off += 8;
#else
        for (int k = 0; k < 4; ++k) {
            int32_t w = scen->wmo_code[k];
            buf[off + k] = (w >= 0 && w != 255) ? (uint8_t)(w > 99 ? 99 : w) : 255u;
        }
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->temperature_p10[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->temperature[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->temperature_p90[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->apparent_temperature_p10[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->apparent_temperature[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_temp_i8(scen->apparent_temperature_p90[k], 1.0f);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_press_u8(scen->pressure_p10[k]);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_press_u8(scen->pressure[k]);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_press_u8(scen->pressure_p90[k]);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_i8(scen->precipitation_probability[k]);
        off += 4;
        for (int k = 0; k < 4; ++k) buf[off + k] = to_i8(scen->total_cloud_cover[k]);
        off += 4;
#endif
    } else {
        memset(buf + off, 0, 48);
        off += 48;
    }

    buf[off++] = 0x2D;
    off = write_f32_le(buf, off, is_valid ? scen->precipitation_sum : 0.0f);
    return off;
}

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
) {
    if (!med_grid || !hour_offsets || !out_bin_path || n_steps <= 0 || n_lat <= 0 || n_lon <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    int has_aifs = (aifs_grid != NULL && n_long_days > 0);
    size_t header_len = 1 + 4 + 1 + 4 + 1 + varint_len_u64((uint64_t)reference_00z_ts);

    size_t med_bytes = 0;
    for (int32_t s = 0; s < n_steps; ++s) {
        uint32_t zz = zigzag32(hour_offsets[s]);
        size_t zz_len = varint_len_u64((uint64_t)zz);
        med_bytes += 2 + 1 + zz_len + 20 + 20;
    }

    size_t aifs_bytes = 0;
    if (has_aifs) {
        for (int32_t d = 0; d < n_long_days; ++d) {
            int64_t day_num = 8 + d;
            int64_t day_ts = reference_00z_ts + day_num * 86400LL;
            /* 3(tag+len) + 1+varint(day_num) + 1+varint(day_ts) + 2(is_entire) + 3*131(scenarios) */
            aifs_bytes += 3 + 1 + varint_len_u64((uint64_t)day_num)
                            + 1 + varint_len_u64((uint64_t)day_ts)
                            + 2 + 3 * 131;
        }
    }

    int32_t pt_size = (int32_t)(header_len + med_bytes + 30 + aifs_bytes);
    int32_t n_points = n_lat * n_lon;
    size_t total_bytes = (size_t)n_points * (size_t)pt_size;

    int fd = -1;
    uint8_t* out = open_mmap_out(out_bin_path, total_bytes, &fd);
    if (!out) {
        return TM_ERR_ALLOC;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    #pragma omp parallel for schedule(static)
    for (int32_t y = 0; y < n_lat; ++y) {
        float lat = (float)(lat_max - (double)y * grid_step_deg);
        for (int32_t x = 0; x < n_lon; ++x) {
            float lon = (float)(lon_min + (double)x * grid_step_deg);
            size_t pt_idx = (size_t)y * (size_t)n_lon + (size_t)x;
            uint8_t* buf = out + pt_idx * (size_t)pt_size;
            size_t off = 0;

            buf[off++] = 0x0D;
            off = write_f32_le(buf, off, lat);
            buf[off++] = 0x15;
            off = write_f32_le(buf, off, lon);
            buf[off++] = 0x18;
            off = write_varint_u64(buf, off, (uint64_t)reference_00z_ts);

            for (int32_t s_idx = 0; s_idx < n_steps; ++s_idx) {
                const TmMediumTermPoint* s = &med_grid[(size_t)s_idx * (size_t)n_points + pt_idx];
                off = write_medium_step(buf, off, s, hour_offsets[s_idx]);
            }

            /* Tag 6: medium_term_daily_precipitation (deprecated, 30 octets) */
            buf[off] = 0x32;
            buf[off + 1] = 0x1C;
            memset(buf + off + 2, 0, 28);
            off += 30;

            if (has_aifs) {
                int shift = (int)round((double)lon / 90.0);
                if (shift < -2) shift = -2;
                else if (shift > 2) shift = 2;

                for (int32_t d_idx = 0; d_idx < n_long_days; ++d_idx) {
                    int64_t day_num = 8 + d_idx;
                    int64_t day_ts = reference_00z_ts + day_num * 86400LL;
                    int64_t max_step = (day_num * 24 + 18 - 6 * shift) - (int64_t)run_hour;
                    uint8_t is_entire = (max_step <= 360) ? 0x01 : 0x00;

                    buf[off] = 0x2A;
                    buf[off + 1] = 0x93;
                    buf[off + 2] = 0x03;
                    off += 3;

                    buf[off++] = 0x08;
                    off = write_varint_u64(buf, off, (uint64_t)day_num);
                    buf[off++] = 0x10;
                    off = write_varint_u64(buf, off, (uint64_t)day_ts);
                    buf[off] = 0x18;
                    buf[off + 1] = is_entire;
                    off += 2;

                    for (int sc_idx = 0; sc_idx < 3; ++sc_idx) {
                        size_t sc_off = (((size_t)d_idx * (size_t)n_points + pt_idx) * 3u) + (size_t)sc_idx;
                        off = write_long_term_scenario(buf, off, &aifs_grid[sc_off]);
                    }
                }
            }
        }
    }

    munmap(out, total_bytes);
    close(fd);

    double elapsed_ms = (omp_get_wtime() - t0) * 1000.0;
    if (out_res) {
        out_res->point_byte_size = pt_size;
        out_res->header_len = (int32_t)header_len;
        out_res->n_points = n_points;
        out_res->total_bytes = (int64_t)total_bytes;
        out_res->elapsed_ms = elapsed_ms;
    }
    return TM_OK;
}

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
) {
    if (!med_grid || !hour_offsets || !out_buf || n_steps <= 0 || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    size_t header_len = 1 + 4 + 1 + 4 + 1 + varint_len_u64((uint64_t)reference_00z_ts);
    size_t med_bytes = 0;
    for (int32_t s = 0; s < n_steps; ++s) {
        uint32_t zz = zigzag32(hour_offsets[s]);
        size_t zz_len = varint_len_u64((uint64_t)zz);
        med_bytes += 2 + 1 + zz_len + 20 + 20;
    }

    int32_t pt_size = (int32_t)(header_len + med_bytes + 30);
    size_t total_bytes = (size_t)n_points * (size_t)pt_size;
    if (out_buf_bytes < total_bytes) {
        return TM_ERR_INVALID_ARG;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    #pragma omp parallel for schedule(static)
    for (int32_t pt_idx = 0; pt_idx < n_points; ++pt_idx) {
        const TmMediumTermPoint* sample = &med_grid[pt_idx];
        uint8_t* buf = out_buf + (size_t)pt_idx * (size_t)pt_size;
        size_t off = 0;

        buf[off++] = 0x0D;
        off = write_f32_le(buf, off, sample->latitude);
        buf[off++] = 0x15;
        off = write_f32_le(buf, off, sample->longitude);
        buf[off++] = 0x18;
        off = write_varint_u64(buf, off, (uint64_t)reference_00z_ts);

        for (int32_t s_idx = 0; s_idx < n_steps; ++s_idx) {
            const TmMediumTermPoint* s = &med_grid[(size_t)s_idx * (size_t)n_points + (size_t)pt_idx];
            off = write_medium_step(buf, off, s, hour_offsets[s_idx]);
        }

        /* Tag 6: medium_term_daily_precipitation (deprecated, 30 octets) */
        buf[off] = 0x32;
        buf[off + 1] = 0x1C;
        memset(buf + off + 2, 0, 28);
    }

    double elapsed_ms = (omp_get_wtime() - t0) * 1000.0;
    if (out_res) {
        out_res->point_byte_size = pt_size;
        out_res->header_len = (int32_t)header_len;
        out_res->n_points = n_points;
        out_res->total_bytes = (int64_t)total_bytes;
        out_res->elapsed_ms = elapsed_ms;
    }
    return TM_OK;
}

int tm_downscale_bin_by_index_map(
    const char* src_bin_path,
    const char* dst_bin_path,
    int32_t src_n_points,
    int32_t point_byte_size,
    const int32_t* dst_to_src_idx,
    int32_t n_lat,
    int32_t n_lon,
    double lat_max,
    double lon_min,
    double grid_step_deg,
    int32_t overwrite_lat_lon,
    int32_t n_threads,
    TmSerializeResult* out_res
) {
    if (!src_bin_path || !dst_bin_path || !dst_to_src_idx ||
        src_n_points <= 0 || point_byte_size <= 10 || n_lat <= 0 || n_lon <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    int src_fd = open(src_bin_path, O_RDONLY);
    if (src_fd < 0) {
        return TM_ERR_ALLOC;
    }
    struct stat st_src;
    if (fstat(src_fd, &st_src) != 0) {
        close(src_fd);
        return TM_ERR_ALLOC;
    }
    size_t src_expected = (size_t)src_n_points * (size_t)point_byte_size;
    if ((size_t)st_src.st_size < src_expected) {
        close(src_fd);
        return TM_ERR_GRID_MISMATCH;
    }

    const uint8_t* src_mmap = (const uint8_t*)mmap(
        NULL, src_expected, PROT_READ, MAP_SHARED, src_fd, 0
    );
    if (src_mmap == MAP_FAILED) {
        close(src_fd);
        return TM_ERR_ALLOC;
    }

    int32_t dst_n_points = n_lat * n_lon;
    size_t dst_bytes = (size_t)dst_n_points * (size_t)point_byte_size;
    int dst_fd = -1;
    uint8_t* dst_mmap = open_mmap_out(dst_bin_path, dst_bytes, &dst_fd);
    if (!dst_mmap) {
        munmap((void*)src_mmap, src_expected);
        close(src_fd);
        return TM_ERR_ALLOC;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    size_t pt_sz = (size_t)point_byte_size;
    #pragma omp parallel for schedule(static)
    for (int32_t y = 0; y < n_lat; ++y) {
        float lat = (float)(lat_max - (double)y * grid_step_deg);
        for (int32_t x = 0; x < n_lon; ++x) {
            size_t dst_idx = (size_t)y * (size_t)n_lon + (size_t)x;
            int32_t s_idx = dst_to_src_idx[dst_idx];
            if (s_idx < 0) s_idx = 0;
            else if (s_idx >= src_n_points) s_idx = src_n_points - 1;

            uint8_t* dst_pt = dst_mmap + dst_idx * pt_sz;
            const uint8_t* src_pt = src_mmap + (size_t)s_idx * pt_sz;
            memcpy(dst_pt, src_pt, pt_sz);

            if (overwrite_lat_lon) {
                float lon = (float)(lon_min + (double)x * grid_step_deg);
                write_f32_le(dst_pt, 1, lat);
                write_f32_le(dst_pt, 6, lon);
            }
        }
    }

    munmap(dst_mmap, dst_bytes);
    close(dst_fd);
    munmap((void*)src_mmap, src_expected);
    close(src_fd);

    double elapsed_ms = (omp_get_wtime() - t0) * 1000.0;
    if (out_res) {
        out_res->point_byte_size = point_byte_size;
        out_res->header_len = 0;
        out_res->n_points = dst_n_points;
        out_res->total_bytes = (int64_t)dst_bytes;
        out_res->elapsed_ms = elapsed_ms;
    }
    return TM_OK;
}

static int read_exact_at(int fd, uint8_t* dst, size_t n_bytes, off_t offset) {
    size_t done = 0;
    while (done < n_bytes) {
        ssize_t r = pread(fd, dst + done, n_bytes - done, offset + (off_t)done);
        if (r < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        if (r == 0) {
            return -1;
        }
        done += (size_t)r;
    }
    return 0;
}

static int write_exact_seq(int fd, const uint8_t* src, size_t n_bytes) {
    size_t done = 0;
    while (done < n_bytes) {
        ssize_t w = write(fd, src + done, n_bytes - done);
        if (w < 0) {
            if (errno == EINTR) continue;
            return -1;
        }
        done += (size_t)w;
    }
    return 0;
}

static void punch_hole_range(int fd, off_t start_off, off_t end_off) {
#if defined(__linux__) && defined(FALLOC_FL_PUNCH_HOLE) && defined(FALLOC_FL_KEEP_SIZE)
    const off_t page_sz = 4096;
    off_t aligned_start = (start_off + page_sz - 1) & ~(page_sz - 1);
    off_t aligned_end = end_off & ~(page_sz - 1);
    if (aligned_end > aligned_start) {
        fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE, aligned_start, aligned_end - aligned_start);
    }
#else
    (void)fd;
    (void)start_off;
    (void)end_off;
#endif
}

int tm_splice_extended_bin(
    const char* med_0p25_bin_path,
    int32_t med_point_byte_size,
    const char* aifs_bin_path,
    int32_t aifs_point_byte_size,
    int32_t aifs_header_skip,
    const char* out_bin_path,
    int32_t n_points,
    int32_t consume_inputs,
    int32_t n_threads,
    TmSerializeResult* out_res
) {
    if (!med_0p25_bin_path || !aifs_bin_path || !out_bin_path ||
        med_point_byte_size <= 0 || aifs_point_byte_size <= 0 ||
        aifs_header_skip < 0 || aifs_header_skip >= aifs_point_byte_size || n_points <= 0) {
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    int in_flags = consume_inputs ? O_RDWR : O_RDONLY;
    int med_fd = open(med_0p25_bin_path, in_flags);
    if (med_fd < 0) {
        return TM_ERR_ALLOC;
    }
    int aifs_fd = open(aifs_bin_path, in_flags);
    if (aifs_fd < 0) {
        close(med_fd);
        return TM_ERR_ALLOC;
    }

    struct stat st_med, st_aifs;
    if (fstat(med_fd, &st_med) != 0 || fstat(aifs_fd, &st_aifs) != 0) {
        close(med_fd);
        close(aifs_fd);
        return TM_ERR_ALLOC;
    }
    size_t med_expected = (size_t)n_points * (size_t)med_point_byte_size;
    size_t aifs_expected = (size_t)n_points * (size_t)aifs_point_byte_size;
    if ((size_t)st_med.st_size < med_expected || (size_t)st_aifs.st_size < aifs_expected) {
        close(med_fd);
        close(aifs_fd);
        return TM_ERR_GRID_MISMATCH;
    }

    int out_fd = open(out_bin_path, O_RDWR | O_CREAT | O_TRUNC, 0664);
    if (out_fd < 0) {
        close(med_fd);
        close(aifs_fd);
        return TM_ERR_ALLOC;
    }

    const int32_t CHUNK_PTS = 65536;
    size_t med_pt = (size_t)med_point_byte_size;
    size_t aifs_pt = (size_t)aifs_point_byte_size;
    size_t aifs_skip = (size_t)aifs_header_skip;
    size_t aifs_body = aifs_pt - aifs_skip;
    size_t out_pt = med_pt + aifs_body;

    uint8_t* med_buf = (uint8_t*)malloc((size_t)CHUNK_PTS * med_pt);
    uint8_t* aifs_buf = (uint8_t*)malloc((size_t)CHUNK_PTS * aifs_pt);
    uint8_t* out_buf = (uint8_t*)malloc((size_t)CHUNK_PTS * out_pt);
    if (!med_buf || !aifs_buf || !out_buf) {
        free(med_buf);
        free(aifs_buf);
        free(out_buf);
        close(med_fd);
        close(aifs_fd);
        close(out_fd);
        return TM_ERR_ALLOC;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    int rc = TM_OK;
    for (int32_t p0 = 0; p0 < n_points; p0 += CHUNK_PTS) {
        int32_t cur_pts = n_points - p0;
        if (cur_pts > CHUNK_PTS) cur_pts = CHUNK_PTS;

        off_t med_off = (off_t)((size_t)p0 * med_pt);
        off_t aifs_off = (off_t)((size_t)p0 * aifs_pt);
        size_t med_bytes = (size_t)cur_pts * med_pt;
        size_t aifs_bytes = (size_t)cur_pts * aifs_pt;
        size_t out_bytes = (size_t)cur_pts * out_pt;

        if (read_exact_at(med_fd, med_buf, med_bytes, med_off) != 0 ||
            read_exact_at(aifs_fd, aifs_buf, aifs_bytes, aifs_off) != 0) {
            rc = TM_ERR_ALLOC;
            break;
        }

        #pragma omp parallel for schedule(static)
        for (int32_t i = 0; i < cur_pts; ++i) {
            uint8_t* dst = out_buf + (size_t)i * out_pt;
            memcpy(dst, med_buf + (size_t)i * med_pt, med_pt);
            memcpy(dst + med_pt, aifs_buf + (size_t)i * aifs_pt + aifs_skip, aifs_body);
        }

        if (write_exact_seq(out_fd, out_buf, out_bytes) != 0) {
            rc = TM_ERR_ALLOC;
            break;
        }

        if (consume_inputs) {
            punch_hole_range(med_fd, med_off, med_off + (off_t)med_bytes);
            punch_hole_range(aifs_fd, aifs_off, aifs_off + (off_t)aifs_bytes);
        }
    }

    free(med_buf);
    free(aifs_buf);
    free(out_buf);
    close(med_fd);
    close(aifs_fd);
    close(out_fd);

    if (rc != TM_OK) {
        unlink(out_bin_path);
        return rc;
    }

    double elapsed_ms = (omp_get_wtime() - t0) * 1000.0;
    if (out_res) {
        out_res->point_byte_size = (int32_t)out_pt;
        out_res->header_len = 0;
        out_res->n_points = n_points;
        out_res->total_bytes = (int64_t)((size_t)n_points * out_pt);
        out_res->elapsed_ms = elapsed_ms;
    }
    return TM_OK;
}

/* ============================================================================
 *  Ecriture directe au fil de l'eau dans ifs_medium_term_0p1.bin (zero .npy)
 * ==========================================================================*/

struct TmMediumBinStream {
    char* out_path;
    int fd;
    uint8_t* out_mmap;
    size_t total_bytes;
    int32_t n_points;
    int32_t n_target_steps;
    int32_t n_threads;
    int64_t reference_00z_ts;
    int32_t header_len;
    int32_t pt_size;
    size_t tag6_offset;
    int32_t* target_steps;
    int32_t* hour_offsets;
    size_t* step_byte_offsets;
    TmMediumTermPoint* prev_src;
    TmMediumTermPoint* pending_3h;
    TmMediumTermPoint* interp_buf;
    int32_t has_first_step;
    int32_t prev_src_step;
    int32_t pending_tgt_idx;
    int32_t next_tgt_idx;
    double total_write_ms;
};

static inline float stream_lerp_f32(float a, float b, float w) {
    return a + w * (b - a);
}

static inline float stream_wrap_360_f32(float x) {
    float r = x - 360.0f * floorf(x * (1.0f / 360.0f));
    if (r >= 360.0f) r -= 360.0f;
    if (r < 0.0f) r += 360.0f;
    return r;
}

static inline float stream_lerp_angle_deg(float a_deg, float b_deg, float w) {
    float diff = stream_wrap_360_f32(b_deg - a_deg + 540.0f) - 180.0f;
    return stream_wrap_360_f32(a_deg + w * diff);
}

static void lerp_mid_step_omp(
    const TmMediumTermPoint* a_arr,
    const TmMediumTermPoint* b_arr,
    float w,
    TmMediumTermPoint* dst_arr,
    int32_t n_points,
    int32_t n_threads
) {
    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }
    uint16_t zero_f16 = tm_mid_f32_to_f16(0.0f);

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    const __m256 vw = _mm256_set1_ps(w);
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const uint8_t* ap = (const uint8_t*)&a_arr[p];
        const uint8_t* bp = (const uint8_t*)&b_arr[p];
        uint8_t* op = (uint8_t*)&dst_arr[p];

        memcpy(op, ap, 10);

        #define STREAM_LERP_8F16(byte_off) do { \
            __m256 va = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(ap + (byte_off)))); \
            __m256 vb = _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)(bp + (byte_off)))); \
            __m256 vo = _mm256_fmadd_ps(vw, _mm256_sub_ps(vb, va), va); \
            _mm_storeu_si128((__m128i*)(op + (byte_off)), _mm256_cvtps_ph(vo, 0)); \
        } while (0)

        STREAM_LERP_8F16(10);
        STREAM_LERP_8F16(26);
        STREAM_LERP_8F16(42);
        STREAM_LERP_8F16(50);

        #undef STREAM_LERP_8F16

        dst_arr[p].probability_of_instability = zero_f16;
        float wdir = stream_lerp_angle_deg(
            tm_mid_f16_to_f32(a_arr[p].wind_direction),
            tm_mid_f16_to_f32(b_arr[p].wind_direction),
            w
        );
        dst_arr[p].wind_direction = tm_mid_f32_to_f16(wdir);
    }
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const TmMediumTermPoint* a = &a_arr[p];
        const TmMediumTermPoint* b = &b_arr[p];
        TmMediumTermPoint* out = &dst_arr[p];

        out->latitude = a->latitude;
        out->longitude = a->longitude;
        out->probability_of_instability = zero_f16;

        #define STREAM_LERP_F16(field) do { \
            float va = tm_mid_f16_to_f32(a->field); \
            float vb = tm_mid_f16_to_f32(b->field); \
            out->field = tm_mid_f32_to_f16(stream_lerp_f32(va, vb, w)); \
        } while (0)

        STREAM_LERP_F16(probability_of_precip);
        STREAM_LERP_F16(temperature_p10);
        STREAM_LERP_F16(temperature);
        STREAM_LERP_F16(temperature_p90);
        STREAM_LERP_F16(apparent_temperature_p10);
        STREAM_LERP_F16(apparent_temperature);
        STREAM_LERP_F16(apparent_temperature_p90);
        STREAM_LERP_F16(relative_humidity_p10);
        STREAM_LERP_F16(relative_humidity);
        STREAM_LERP_F16(relative_humidity_p90);
        STREAM_LERP_F16(pressure_p10);
        STREAM_LERP_F16(pressure);
        STREAM_LERP_F16(pressure_p90);
        STREAM_LERP_F16(wind_speed_p10);
        STREAM_LERP_F16(wind_speed);
        STREAM_LERP_F16(wind_speed_p90);
        STREAM_LERP_F16(wind_gust_speed_p10);
        STREAM_LERP_F16(wind_gust_speed);
        STREAM_LERP_F16(wind_gust_speed_p90);
        STREAM_LERP_F16(total_precipitation_p10);
        STREAM_LERP_F16(total_precipitation);
        STREAM_LERP_F16(total_precipitation_p90);
        STREAM_LERP_F16(snow_precipitation);
        STREAM_LERP_F16(total_cloud_cover_p10);
        STREAM_LERP_F16(total_cloud_cover);
        STREAM_LERP_F16(total_cloud_cover_p90);

        #undef STREAM_LERP_F16

        float wdir = stream_lerp_angle_deg(
            tm_mid_f16_to_f32(a->wind_direction),
            tm_mid_f16_to_f32(b->wind_direction),
            w
        );
        out->wind_direction = tm_mid_f32_to_f16(wdir);
        out->wmo_int = a->wmo_int;
    }
#endif
}

static void write_headers_and_tag6_omp(
    TmMediumBinStream* st,
    const TmMediumTermPoint* first_pts
) {
    if (st->n_threads > 0) {
        omp_set_num_threads(st->n_threads);
    }
    int32_t n_points = st->n_points;
    int32_t pt_size = st->pt_size;
    size_t tag6_off = st->tag6_offset;
    int64_t ref_ts = st->reference_00z_ts;
    uint8_t* base_mmap = st->out_mmap;

    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
        const TmMediumTermPoint* sample = &first_pts[p];
        uint8_t* buf = base_mmap + (size_t)p * (size_t)pt_size;
        size_t off = 0;

        buf[off++] = 0x0D;
        off = write_f32_le(buf, off, sample->latitude);
        buf[off++] = 0x15;
        off = write_f32_le(buf, off, sample->longitude);
        buf[off++] = 0x18;
        write_varint_u64(buf, off, (uint64_t)ref_ts);

        /* Tag 6: medium_term_daily_precipitation (deprecated, 30 octets) */
        buf[tag6_off] = 0x32;
        buf[tag6_off + 1] = 0x1C;
        memset(buf + tag6_off + 2, 0, 28);
    }
}

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
static inline __m256 ser_load_f16_8(const TmMediumTermPoint* pts, size_t field_off) {
    uint16_t tmp[8];
    const uint8_t* base = (const uint8_t*)pts + field_off;
    for (int j = 0; j < 8; ++j) {
        memcpy(&tmp[j], base + (size_t)j * sizeof(TmMediumTermPoint), 2);
    }
    return _mm256_cvtph_ps(_mm_loadu_si128((const __m128i*)tmp));
}
#endif

static void flush_target_step_omp(
    TmMediumBinStream* st,
    int32_t tgt_idx,
    const TmMediumTermPoint* cur_3h,
    const TmMediumTermPoint* next_3h
) {
    if (st->n_threads > 0) {
        omp_set_num_threads(st->n_threads);
    }
    int32_t n_points = st->n_points;
    int32_t pt_size = st->pt_size;
    size_t step_off = st->step_byte_offsets[tgt_idx];
    int32_t h_off = st->hour_offsets[tgt_idx];
    uint8_t* base_mmap = st->out_mmap;
    uint16_t zero_f16 = tm_mid_f32_to_f16(0.0f);

#if defined(__AVX2__) && defined(__FMA__) && defined(__F16C__)
    int32_t vec_points = n_points & ~7;
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < vec_points; p += 8) {
        const TmMediumTermPoint* p_src = (next_3h != NULL) ? &next_3h[p] : NULL;
        __m256 pop = p_src ? ser_load_f16_8(p_src, offsetof(TmMediumTermPoint, probability_of_precip)) : _mm256_setzero_ps();
        __m256 tp = p_src ? ser_load_f16_8(p_src, offsetof(TmMediumTermPoint, total_precipitation)) : _mm256_setzero_ps();
        __m256 sf = p_src ? ser_load_f16_8(p_src, offsetof(TmMediumTermPoint, snow_precipitation)) : _mm256_setzero_ps();
        __m256 temp = ser_load_f16_8(&cur_3h[p], offsetof(TmMediumTermPoint, temperature));
        __m256 tcc = ser_load_f16_8(&cur_3h[p], offsetof(TmMediumTermPoint, total_cloud_cover));

        __m256i wmo_v = tm_avx2_wmo_mid_ifs(pop, tp, sf, temp, tcc);
        __attribute__((aligned(32))) int32_t a_wmo[8];
        _mm256_store_si256((__m256i*)a_wmo, wmo_v);

        for (int j = 0; j < 8; ++j) {
            TmMediumTermPoint tmp = cur_3h[p + j];
            if (next_3h != NULL) {
                const TmMediumTermPoint* nxt = &next_3h[p + j];
                tmp.total_precipitation_p10 = nxt->total_precipitation_p10;
                tmp.total_precipitation = nxt->total_precipitation;
                tmp.total_precipitation_p90 = nxt->total_precipitation_p90;
                tmp.snow_precipitation = nxt->snow_precipitation;
                tmp.probability_of_precip = nxt->probability_of_precip;
            } else {
                tmp.total_precipitation_p10 = zero_f16;
                tmp.total_precipitation = zero_f16;
                tmp.total_precipitation_p90 = zero_f16;
                tmp.snow_precipitation = zero_f16;
                tmp.probability_of_precip = zero_f16;
            }
            tmp.wmo_int = (int16_t)a_wmo[j];
            uint8_t* pt_buf = base_mmap + (size_t)(p + j) * (size_t)pt_size;
            write_medium_step(pt_buf, step_off, &tmp, h_off);
        }
    }
    for (int32_t p = vec_points; p < n_points; ++p) {
#else
    #pragma omp parallel for schedule(static)
    for (int32_t p = 0; p < n_points; ++p) {
#endif
        TmMediumTermPoint tmp = cur_3h[p];
        if (next_3h != NULL) {
            const TmMediumTermPoint* nxt = &next_3h[p];
            tmp.total_precipitation_p10 = nxt->total_precipitation_p10;
            tmp.total_precipitation = nxt->total_precipitation;
            tmp.total_precipitation_p90 = nxt->total_precipitation_p90;
            tmp.snow_precipitation = nxt->snow_precipitation;
            tmp.probability_of_precip = nxt->probability_of_precip;
        } else {
            tmp.total_precipitation_p10 = zero_f16;
            tmp.total_precipitation = zero_f16;
            tmp.total_precipitation_p90 = zero_f16;
            tmp.snow_precipitation = zero_f16;
            tmp.probability_of_precip = zero_f16;
        }

        tmp.wmo_int = tm_wmo_mid_ifs(
            tm_mid_f16_to_f32(tmp.probability_of_precip),
            tm_mid_f16_to_f32(tmp.total_precipitation),
            tm_mid_f16_to_f32(tmp.snow_precipitation),
            tm_mid_f16_to_f32(tmp.temperature),
            tm_mid_f16_to_f32(tmp.total_cloud_cover),
            0,
            0.0f,
            0.0f,
            0.0f
        );

        uint8_t* pt_buf = base_mmap + (size_t)p * (size_t)pt_size;
        write_medium_step(pt_buf, step_off, &tmp, h_off);
    }
}

static void emit_target_3h(TmMediumBinStream* st, const TmMediumTermPoint* cur_3h) {
    size_t pts_bytes = (size_t)st->n_points * sizeof(TmMediumTermPoint);
    if (st->pending_tgt_idx < 0) {
        memcpy(st->pending_3h, cur_3h, pts_bytes);
        st->pending_tgt_idx = 0;
    } else {
        flush_target_step_omp(st, st->pending_tgt_idx, st->pending_3h, cur_3h);
        memcpy(st->pending_3h, cur_3h, pts_bytes);
        st->pending_tgt_idx++;
    }
}

static void free_stream_resources(TmMediumBinStream* st) {
    if (!st) return;
    free(st->out_path);
    free(st->target_steps);
    free(st->hour_offsets);
    free(st->step_byte_offsets);
    free(st->prev_src);
    free(st->pending_3h);
    free(st->interp_buf);
    free(st);
}

TmMediumBinStream* tm_med_stream_open(
    const char* out_bin_path,
    int32_t n_points,
    int64_t reference_00z_ts,
    const int32_t* target_steps,
    const int32_t* hour_offsets,
    int32_t n_target_steps,
    int32_t n_threads,
    TmSerializeResult* out_layout
) {
    if (!out_bin_path || !target_steps || !hour_offsets || n_points <= 0 || n_target_steps <= 0) {
        return NULL;
    }

    TmMediumBinStream* st = (TmMediumBinStream*)calloc(1, sizeof(TmMediumBinStream));
    if (!st) return NULL;
    st->fd = -1;
    st->pending_tgt_idx = -1;
    st->n_points = n_points;
    st->n_target_steps = n_target_steps;
    st->n_threads = n_threads;
    st->reference_00z_ts = reference_00z_ts;

    size_t path_len = strlen(out_bin_path);
    st->out_path = (char*)malloc(path_len + 1);
    st->target_steps = (int32_t*)malloc((size_t)n_target_steps * sizeof(int32_t));
    st->hour_offsets = (int32_t*)malloc((size_t)n_target_steps * sizeof(int32_t));
    st->step_byte_offsets = (size_t*)malloc((size_t)n_target_steps * sizeof(size_t));
    size_t step_buf_bytes = (size_t)n_points * sizeof(TmMediumTermPoint);
    st->prev_src = (TmMediumTermPoint*)malloc(step_buf_bytes);
    st->pending_3h = (TmMediumTermPoint*)malloc(step_buf_bytes);
    st->interp_buf = (TmMediumTermPoint*)malloc(step_buf_bytes);

    if (!st->out_path || !st->target_steps || !st->hour_offsets || !st->step_byte_offsets ||
        !st->prev_src || !st->pending_3h || !st->interp_buf) {
        free_stream_resources(st);
        return NULL;
    }

    memcpy(st->out_path, out_bin_path, path_len + 1);
    memcpy(st->target_steps, target_steps, (size_t)n_target_steps * sizeof(int32_t));
    memcpy(st->hour_offsets, hour_offsets, (size_t)n_target_steps * sizeof(int32_t));

    size_t header_len = 1 + 4 + 1 + 4 + 1 + varint_len_u64((uint64_t)reference_00z_ts);
    size_t cur_off = header_len;
    for (int32_t s = 0; s < n_target_steps; ++s) {
        st->step_byte_offsets[s] = cur_off;
        uint32_t zz = zigzag32(hour_offsets[s]);
        size_t zz_len = varint_len_u64((uint64_t)zz);
        cur_off += 2 + 1 + zz_len + 20 + 20;
    }

    st->header_len = (int32_t)header_len;
    st->tag6_offset = cur_off;
    st->pt_size = (int32_t)(cur_off + 30);
    st->total_bytes = (size_t)n_points * (size_t)st->pt_size;

    st->out_mmap = open_mmap_out(out_bin_path, st->total_bytes, &st->fd);
    if (!st->out_mmap) {
        free_stream_resources(st);
        return NULL;
    }

    if (out_layout) {
        out_layout->point_byte_size = st->pt_size;
        out_layout->header_len = st->header_len;
        out_layout->n_points = n_points;
        out_layout->total_bytes = (int64_t)st->total_bytes;
        out_layout->elapsed_ms = 0.0;
    }
    return st;
}

int tm_med_stream_push_step(
    TmMediumBinStream* st,
    int32_t step_hours,
    const TmMediumTermPoint* pts,
    int32_t n_points
) {
    if (!st || !pts || n_points != st->n_points) {
        return TM_ERR_INVALID_ARG;
    }
    double t0 = omp_get_wtime();

    if (!st->has_first_step) {
        write_headers_and_tag6_omp(st, pts);
        while (st->next_tgt_idx < st->n_target_steps && st->target_steps[st->next_tgt_idx] <= step_hours) {
            emit_target_3h(st, pts);
            st->next_tgt_idx++;
        }
        memcpy(st->prev_src, pts, (size_t)n_points * sizeof(TmMediumTermPoint));
        st->prev_src_step = step_hours;
        st->has_first_step = 1;
    } else {
        if (step_hours <= st->prev_src_step) {
            return TM_ERR_INVALID_ARG;
        }
        while (st->next_tgt_idx < st->n_target_steps && st->target_steps[st->next_tgt_idx] <= step_hours) {
            int32_t ts = st->target_steps[st->next_tgt_idx];
            if (ts == step_hours) {
                emit_target_3h(st, pts);
            } else {
                float w = (float)(ts - st->prev_src_step) / (float)(step_hours - st->prev_src_step);
                lerp_mid_step_omp(st->prev_src, pts, w, st->interp_buf, st->n_points, st->n_threads);
                emit_target_3h(st, st->interp_buf);
            }
            st->next_tgt_idx++;
        }
        memcpy(st->prev_src, pts, (size_t)n_points * sizeof(TmMediumTermPoint));
        st->prev_src_step = step_hours;
    }

    st->total_write_ms += (omp_get_wtime() - t0) * 1000.0;
    return TM_OK;
}

int tm_med_stream_finish(
    TmMediumBinStream* st,
    TmSerializeResult* out_res
) {
    if (!st) {
        return TM_ERR_INVALID_ARG;
    }
    if (!st->has_first_step) {
        tm_med_stream_abort(st);
        return TM_ERR_INVALID_ARG;
    }

    double t0 = omp_get_wtime();

    while (st->next_tgt_idx < st->n_target_steps) {
        emit_target_3h(st, st->prev_src);
        st->next_tgt_idx++;
    }
    flush_target_step_omp(st, st->pending_tgt_idx, st->pending_3h, NULL);

    double total_ms = st->total_write_ms + (omp_get_wtime() - t0) * 1000.0;

    if (out_res) {
        out_res->point_byte_size = st->pt_size;
        out_res->header_len = st->header_len;
        out_res->n_points = st->n_points;
        out_res->total_bytes = (int64_t)st->total_bytes;
        out_res->elapsed_ms = total_ms;
    }

    if (st->out_mmap && st->total_bytes > 0) {
        munmap(st->out_mmap, st->total_bytes);
    }
    if (st->fd >= 0) {
        close(st->fd);
    }
    free_stream_resources(st);
    return TM_OK;
}

void tm_med_stream_abort(TmMediumBinStream* st) {
    if (!st) return;
    if (st->out_mmap && st->total_bytes > 0) {
        munmap(st->out_mmap, st->total_bytes);
    }
    if (st->fd >= 0) {
        close(st->fd);
    }
    if (st->out_path) {
        unlink(st->out_path);
    }
    free_stream_resources(st);
}
