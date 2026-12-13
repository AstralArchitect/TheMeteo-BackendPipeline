#define _POSIX_C_SOURCE 200809L
#include "themeteo_serializer.h"

#include <fcntl.h>
#include <immintrin.h>
#include <math.h>
#include <omp.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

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
            wdir = fmodf(wdir, 360.0f);
            if (wdir < 0.0f) wdir += 360.0f;
        }
        if (isnan(wg) || wg < ws) wg = ws;
    }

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
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed_p10[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_speed_p90[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_direction[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed_p10[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, scen->wind_gust_speed_p90[k]);
        for (int k = 0; k < 4; ++k) off = write_f16_le(buf, off, round_precip_c(scen->precipitation[k]));
    } else {
        memset(buf + off, 0, 64);
        off += 64;
    }

    buf[off] = 0x22;
    buf[off + 1] = 0x30;
    off += 2;

    if (is_valid) {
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
