#ifndef THEMETEO_IFS_MID_INTERNAL_H
#define THEMETEO_IFS_MID_INTERNAL_H

#include "context_internal.h"
#include "themeteo_grib.h"
#include "themeteo_types.h"

#ifdef __cplusplus
extern "C" {
#endif

#define TM_MID_MAX_MEMBERS 128

typedef enum {
    TM_MID_VAR_2T = 0,
    TM_MID_VAR_2D,
    TM_MID_VAR_10U,
    TM_MID_VAR_10V,
    TM_MID_VAR_MSL,
    TM_MID_VAR_10FG,
    TM_MID_VAR_TCC,
    TM_MID_VAR_TP,
    TM_MID_VAR_SF,
    TM_MID_VAR_COUNT
} TmMidVarId;

typedef struct {
    TmGribSpan* spans;
    size_t n_spans;
    int32_t msg_idx[TM_MID_VAR_COUNT][TM_MID_MAX_MEMBERS];
    int32_t var_count[TM_MID_VAR_COUNT];
    uint8_t var_is_ccsds[TM_MID_VAR_COUNT];
    int32_t max_members_seen;
} TmIfsMidIndex;

int tm_ifs_mid_build_index(
    TmContext* ctx,
    const uint8_t* enfo_buf,
    size_t enfo_len,
    TmIfsMidIndex* out_idx,
    TmStepStats* out_stats
);

void tm_ifs_mid_free_index(TmIfsMidIndex* idx);

int tm_ifs_mid_decode_var(
    TmContext* ctx,
    const TmIfsMidIndex* idx,
    TmMidVarId var_id,
    float* dst_ens,
    int32_t* out_n_members,
    double* io_decode_ms
);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_IFS_MID_INTERNAL_H */

