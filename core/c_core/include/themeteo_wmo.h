#ifndef THEMETEO_WMO_H
#define THEMETEO_WMO_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct {
    float temp_c;
    float rh_pct;
    float wind_speed;
    float gust_speed;
    float total_precip;
    float snow_precip;
    float graupel_precip;
    float cloud_cover;
    float lcc;
    float mcc;
    float hcc;
    int has_cloud_layers;
    float cape;
    float w700;
    float t850;
    float t500;
    float pop;
    float thunderstorm_prob;
    float conv_precip;
} TmWmoShortInput;

/* Briques partagees de classification WMO (utilisees par IFS Short, ARPEGE et AROME) */
int32_t tm_wmo_classify_snow(float total_precip, int is_convective);
int32_t tm_wmo_classify_mix(float total_precip, int is_convective);
int32_t tm_wmo_classify_freezing_rain(float total_precip);
int32_t tm_wmo_classify_liquid_rain(float total_precip, int is_convective);
int32_t tm_wmo_classify_dry(
    float temp_c,
    float rh_pct,
    float wind_speed,
    float cloud_cover,
    float lcc,
    float mcc,
    float hcc,
    int has_cloud_layers
);

/* Points d'entree modeles */
int32_t tm_wmo_short_ifs(const TmWmoShortInput* in);
int32_t tm_wmo_short_arome(const TmWmoShortInput* in);
int32_t tm_wmo_short_arpege(const TmWmoShortInput* in);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_WMO_H */
