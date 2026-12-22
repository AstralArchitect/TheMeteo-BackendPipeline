#include "themeteo_wmo.h"
#include <math.h>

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

static inline float wmo_clampf(float v, float lo, float hi) {
    return (v < lo) ? lo : ((v > hi) ? hi : v);
}

int32_t tm_wmo_short_arpege(const TmWmoShortInput* in) {
    float temp_c = in->temp_c;
    float rh_pct = in->rh_pct;
    float ws = (in->wind_speed > 0.0f) ? in->wind_speed : 0.0f;
    float gust = (in->gust_speed > ws) ? in->gust_speed : ws;
    float lcc = wmo_clampf(in->lcc, 0.0f, 100.0f);
    float mcc = wmo_clampf(in->mcc, 0.0f, 100.0f);
    float hcc = wmo_clampf(in->hcc, 0.0f, 100.0f);
    float tcc = wmo_clampf(in->cloud_cover, 0.0f, 100.0f);
    float precip = (in->total_precip > 0.0f) ? in->total_precip : 0.0f;
    float snow = (in->snow_precip > 0.0f) ? in->snow_precip : 0.0f;
    float cp = (in->conv_precip > 0.0f) ? in->conv_precip : 0.0f;
    float cape = (in->cape > 0.0f) ? in->cape : 0.0f;
    float pop = wmo_clampf(in->pop, 0.0f, 100.0f);
    float p_th = wmo_clampf(in->thunderstorm_prob, 0.0f, 100.0f);

    /* 1. Orage (WMO 95 / 96 / 99) */
    if (p_th >= 35.0f && (temp_c > 2.0f || cape >= 150.0f)) {
        if ((p_th >= 75.0f && precip >= 10.0f) || (cape >= 1800.0f && precip >= 7.0f)) {
            return 99;
        }
        if ((p_th >= 55.0f && precip >= 4.0f) || (cape >= 1000.0f && precip >= 3.0f)) {
            return 96;
        }
        return 95;
    }

    /* 2. Regime precipitant actif (PoP >= 50% & p >= 0.05 mm/h, ou bruine >= 0.04 mm/h & PoP >= 45%) */
    int is_drizzle_env = (rh_pct >= 90.0f && lcc >= 85.0f);
    if ((pop >= 50.0f && precip >= 0.05f) || (is_drizzle_env && pop >= 45.0f && precip >= 0.04f)) {
        float denom = (precip > 1e-4f) ? precip : 1e-4f;
        float sr = wmo_clampf(snow / denom, 0.0f, 1.0f);
        int is_conv = ((gust - ws) >= 6.0f) ||
                      (cp >= 0.45f * precip && precip >= 0.3f) ||
                      (cape >= 250.0f) ||
                      (lcc >= 40.0f && tcc < 82.0f) ||
                      (precip >= 4.0f && tcc < 92.0f);

        /* Neige solide (evite d'ecraser la pluie verglacante quand sr < 0.15) */
        if (sr >= 0.75f || (sr >= 0.50f && temp_c <= -0.5f)) {
            if (is_conv) {
                return (precip < 2.5f) ? 85 : 86;
            }
            if (precip < 1.0f) return 71;
            return (precip < 3.0f) ? 73 : 75;
        }

        /* Pluie et neige melees / gresil */
        if ((sr >= 0.15f && sr < 0.75f) || (sr >= 0.10f && temp_c > -0.5f && temp_c <= 2.0f)) {
            if (is_conv) {
                return 83;
            }
            return (precip < 2.5f) ? 68 : 69;
        }

        /* Pluie verglacante */
        if (sr < 0.15f && temp_c < 0.0f) {
            return (precip < 2.5f) ? 66 : 67;
        }

        /* Bruine */
        if (!is_conv && precip < 0.5f && lcc >= 80.0f && rh_pct >= 85.0f &&
            p_th < 15.0f && sr < 0.05f && temp_c >= 0.0f) {
            return 51;
        }

        /* Averses convectives vs pluie stratiforme */
        if (is_conv) {
            if (precip < 2.0f) return 80;
            return (precip < 7.0f) ? 81 : 82;
        }
        if (precip < 1.5f) return 61;
        return (precip < 5.0f) ? 63 : 65;
    }

    /* 3. Brouillard (45/48) et Brume (10) physiques par Magnus-Tetens si precip < 0.1 mm */
    if (precip < 0.1f) {
        float rh_c = wmo_clampf(rh_pct, 1.0f, 100.0f);
        float gamma = logf(rh_c * 0.01f) + (17.62f * temp_c) / (243.12f + temp_c);
        float td = (243.12f * gamma) / (17.62f - gamma);
        float spread = temp_c - td;
        if (spread < 0.0f) spread = 0.0f;

        int fog_near_sat = (rh_pct >= 96.0f && spread <= 0.6f);
        int fog_cond = (lcc >= 50.0f) || (rh_pct >= 98.0f && lcc >= 30.0f);
        int fog_rad = (fog_near_sat && fog_cond && ws >= 0.5f && ws <= 2.8f && gust <= 5.5f) ||
                      (rh_pct >= 98.0f && spread <= 0.4f && lcc >= 75.0f && ws < 0.5f && gust <= 4.0f);
        int fog_adv = (rh_pct >= 97.5f && spread <= 0.4f && lcc >= 85.0f && ws <= 4.5f && gust <= 8.0f);
        if (fog_rad || fog_adv) {
            return (temp_c <= 0.0f) ? 48 : 45;
        }

        int mist_near_sat = (rh_pct >= 90.0f && spread <= 1.6f);
        int mist_cond = (lcc >= 40.0f) || (rh_pct >= 93.0f && spread <= 1.1f && lcc >= 20.0f);
        int mist_rad = (mist_near_sat && mist_cond && ws <= 3.0f && gust <= 6.0f);
        int mist_clear = (rh_pct >= 95.0f && spread <= 0.8f && ws <= 2.5f && gust <= 5.0f);
        int mist_adv = (rh_pct >= 95.0f && spread <= 0.8f && lcc >= 80.0f && ws <= 5.0f && gust <= 8.5f);
        if (mist_rad || mist_clear || mist_adv) {
            return 10;
        }
    }

    /* 4. Regime de ciel sec (voile haut = 4, sinon couverture effective) */
    int32_t wmo;
    if (in->has_cloud_layers && hcc >= 50.0f && lcc < 25.0f && mcc < 30.0f && tcc >= 35.0f) {
        wmo = 4;
    } else {
        float eff_cloud = fmaxf(fmaxf(lcc, mcc), fmaxf(0.35f * hcc, 0.70f * tcc));
        if (eff_cloud < 15.0f) {
            wmo = 0;
        } else if (eff_cloud < 45.0f) {
            wmo = 1;
        } else if (eff_cloud < 80.0f) {
            wmo = 2;
        } else {
            wmo = 3;
        }
    }

    /* 5. Coherence PoP / Ciel (anti-contradiction) */
    if (wmo == 0 && pop >= 30.0f) {
        wmo = 1;
    }
    if ((wmo == 0 || wmo == 1) && pop >= 45.0f) {
        wmo = 2;
    }
    return wmo;
}
