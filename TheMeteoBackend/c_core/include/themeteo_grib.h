#ifndef THEMETEO_GRIB_H
#define THEMETEO_GRIB_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    const uint8_t* ptr;
    size_t length;
} TmGribSpan;

typedef struct {
    int valid_ccsds;
    uint8_t discipline;
    uint16_t pdt;
    uint8_t cat;
    uint8_t num;
    uint8_t surf_type;
    int32_t surf_scale;
    uint32_t surf_val;
    uint8_t surf2_type;
    int32_t surf2_scale;
    uint32_t surf2_val;
    uint8_t time_unit;
    int32_t forecast_time;
    int32_t stat_type;
    uint8_t stat_time_unit;
    int32_t stat_len;
    int32_t valid_step_hours;
    uint8_t pert_num;
    uint32_t n_pts;
    uint16_t drt;
    float ref_val;
    int bin_scale;
    int dec_scale;
    uint8_t bpv;
    uint8_t ccsds_flags;
    uint8_t block_size;
    uint16_t rsi;
    uint8_t bitmap_ind;
    const uint8_t* sec7_data;
    size_t sec7_len;
} TmGrib2FastMeta;

typedef struct {
    int32_t n_lat;
    int32_t n_lon;
    int32_t n_points;
    double lat_first;
    double lat_last;
    double lon_first;
    double lon_last;
} TmGribGridMeta;

int tm_grib_scan_spans(
    const uint8_t* buf,
    size_t len,
    TmGribSpan** out_spans,
    size_t* out_count
);

int tm_grib_read_grid_meta(
    const TmGribSpan* span,
    int32_t max_points,
    TmGribGridMeta* out_grid
);

int tm_grib_parse_sections_fast(
    const uint8_t* msg,
    size_t len,
    TmGrib2FastMeta* out_meta
);

int tm_grib_decode_ccsds_to_f32(
    const TmGrib2FastMeta* meta,
    uint16_t* scratch_u16,
    float* dst,
    int32_t n_pts
);

int tm_grib_fallback_eccodes_decode(
    const TmGribSpan* span,
    int32_t n_pts,
    float* dst
);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_GRIB_H */
