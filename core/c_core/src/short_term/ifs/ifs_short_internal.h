#ifndef THEMETEO_IFS_SHORT_INTERNAL_H
#define THEMETEO_IFS_SHORT_INTERNAL_H

#include "context_internal.h"
#include "themeteo_grib.h"

typedef struct {
    int has_2t;
    int has_2d;
    int has_10u;
    int has_10v;
    int has_msl;
    int has_tcc;
    int has_lcc;
    int has_mcc;
    int has_hcc;
    int has_mucape;
    int has_tp_det;
    int has_sf_det;
    int has_gust;
    int has_t850;
    int has_t500;
    int has_w700;
    int ens_members_found;
    uint8_t ens_member_seen[128];
} TmIfsShortFlags;

int tm_ifs_short_decode_grib(
    TmContext* ctx,
    int32_t step_hours,
    const uint8_t* oper_buf,
    size_t oper_len,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmIfsShortFlags* out_flags,
    TmStepStats* out_stats
);

#endif /* THEMETEO_IFS_SHORT_INTERNAL_H */
