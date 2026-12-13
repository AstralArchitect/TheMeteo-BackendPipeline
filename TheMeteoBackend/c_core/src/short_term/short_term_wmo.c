#include "themeteo_wmo.h"

int32_t tm_wmo_classify_snow(float total_precip, int is_convective) {
    if (is_convective) {
        return (total_precip < 1.0f) ? 85 : 86;
    }
    if (total_precip < 1.0f) {
        return 71;
    }
    return (total_precip < 3.0f) ? 73 : 75;
}

int32_t tm_wmo_classify_mix(float total_precip, int is_convective) {
    if (is_convective) {
        return 83;
    }
    return (total_precip < 2.0f) ? 68 : 69;
}

int32_t tm_wmo_classify_freezing_rain(float total_precip) {
    return (total_precip < 2.5f) ? 66 : 67;
}

int32_t tm_wmo_classify_liquid_rain(float total_precip, int is_convective) {
    if ((total_precip <= 0.30f) && !is_convective) {
        return 51;
    }
    if (is_convective) {
        if (total_precip < 2.0f) {
            return 80;
        }
        return (total_precip < 6.0f) ? 81 : 82;
    }
    if (total_precip < 2.0f) {
        return 61;
    }
    return (total_precip < 6.0f) ? 63 : 65;
}

int32_t tm_wmo_classify_dry(
    float temp_c,
    float rh_pct,
    float wind_speed,
    float cloud_cover,
    float lcc,
    float mcc,
    float hcc,
    int has_cloud_layers
) {
    if ((rh_pct >= 95.0f) && (wind_speed <= 2.5f)) {
        return (temp_c <= 0.0f) ? 48 : 45;
    }
    if (has_cloud_layers && (hcc >= 50.0f) && (lcc < 25.0f) && (mcc < 30.0f)) {
        return 4;
    }
    if (cloud_cover < 15.0f) {
        return 0;
    }
    if (cloud_cover < 35.0f) {
        return 1;
    }
    if (cloud_cover < 75.0f) {
        return 2;
    }
    return 3;
}

int32_t tm_wmo_short_ifs(const TmWmoShortInput* in) {
    float dt_850_500 = in->t850 - in->t500;
    int has_dyn_updraft = (in->w700 <= -0.3f);

    int is_convective = ((in->gust_speed - in->wind_speed) > 6.0f) ||
                        (in->gust_speed > 16.0f) ||
                        (in->cape >= 300.0f) ||
                        has_dyn_updraft;

    if (in->total_precip >= 0.05f) {
        int storm_trigger = (in->cape >= 800.0f) || ((in->cape >= 400.0f) && has_dyn_updraft);
        int storm = storm_trigger && (in->total_precip >= 0.5f) && is_convective;
        if (storm) {
            int is_hail = ((in->temp_c <= 3.0f) && (in->snow_precip > 0.1f)) ||
                          ((in->cape >= 1200.0f) && (in->w700 <= -0.4f) &&
                           (dt_850_500 >= 28.0f) && (in->temp_c <= 6.0f));
            if (is_hail) {
                return 96;
            }
            int is_severe = (in->total_precip >= 5.0f) ||
                            (in->gust_speed >= 25.0f) ||
                            (in->cape >= 1800.0f) ||
                            ((in->w700 <= -0.4f) && (in->cape >= 1000.0f)) ||
                            ((dt_850_500 >= 28.0f) && (in->w700 <= -0.2f) && (in->total_precip >= 3.0f));
            return is_severe ? 99 : 95;
        }

        float denom = (in->total_precip > 0.01f) ? in->total_precip : 0.01f;
        float snow_ratio = in->snow_precip / denom;
        int is_snow = (snow_ratio > 0.50f) || ((in->temp_c <= 0.5f) && (in->snow_precip > 0.0f));
        if (is_snow) {
            return tm_wmo_classify_snow(in->total_precip, is_convective);
        }

        int is_mix = (in->temp_c > 0.5f) && (in->temp_c <= 2.5f) && (in->snow_precip > 0.05f);
        if (is_mix) {
            return tm_wmo_classify_mix(in->total_precip, is_convective);
        }

        if (in->temp_c <= 0.0f) {
            return tm_wmo_classify_freezing_rain(in->total_precip);
        }

        return tm_wmo_classify_liquid_rain(in->total_precip, is_convective);
    }

    return tm_wmo_classify_dry(
        in->temp_c, in->rh_pct, in->wind_speed, in->cloud_cover,
        in->lcc, in->mcc, in->hcc, in->has_cloud_layers
    );
}

int32_t tm_wmo_short_arome(const TmWmoShortInput* in) {
    int is_convective = ((in->gust_speed - in->wind_speed) > 6.0f) ||
                        (in->gust_speed > 16.0f) ||
                        (in->thunderstorm_prob >= 30.0f);

    if (in->total_precip >= 0.05f) {
        if (in->thunderstorm_prob >= 40.0f && in->total_precip >= 0.3f) {
            if (in->graupel_precip > 0.1f) {
                return 96;
            }
            return (in->total_precip >= 5.0f || in->gust_speed >= 25.0f) ? 99 : 95;
        }

        float denom = (in->total_precip > 0.01f) ? in->total_precip : 0.01f;
        float snow_ratio = in->snow_precip / denom;
        if ((snow_ratio > 0.50f) || ((in->temp_c <= 0.5f) && (in->snow_precip > 0.0f))) {
            return tm_wmo_classify_snow(in->total_precip, is_convective);
        }

        if ((in->temp_c > 0.5f) && (in->temp_c <= 2.5f) && (in->snow_precip > 0.05f)) {
            return tm_wmo_classify_mix(in->total_precip, is_convective);
        }

        if (in->temp_c <= 0.0f) {
            return tm_wmo_classify_freezing_rain(in->total_precip);
        }

        return tm_wmo_classify_liquid_rain(in->total_precip, is_convective);
    }

    return tm_wmo_classify_dry(
        in->temp_c, in->rh_pct, in->wind_speed, in->cloud_cover,
        in->lcc, in->mcc, in->hcc, in->has_cloud_layers
    );
}
