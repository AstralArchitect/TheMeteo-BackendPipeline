#include "mid_term_common.h"

int16_t tm_wmo_mid_ifs(
    float pop,
    float total_precip_3h,
    float snow_3h,
    float temp_c,
    float cloud_cover_pct,
    int has_cloud_layers,
    float hcc,
    float lcc,
    float mcc
) {
    /* 1. Temps precipitant : PoP >= 45% OU pluie mesurable >= 0.1 mm/3h */
    if (pop >= 45.0f || total_precip_3h >= 0.1f) {
        /* 1.A Neige */
        int is_snow = ((temp_c <= 0.5f && snow_3h >= 0.1f) || (temp_c <= 1.0f && snow_3h > 0.0f));
        if (is_snow) {
            int is_snow_showers = (total_precip_3h < 1.0f) || (cloud_cover_pct < 75.0f);
            if (is_snow_showers) {
                return (total_precip_3h < 3.0f) ? 85 : 86;
            }
            if (total_precip_3h < 3.0f) return 71;
            if (total_precip_3h < 8.0f) return 73;
            return 75;
        }

        /* 1.B Pluie et neige melees */
        if (temp_c > 0.5f && temp_c <= 2.5f && snow_3h > 0.05f) {
            return (total_precip_3h < 3.0f) ? 68 : 69;
        }

        /* 1.C Pluie liquide */
        int is_heavy = (total_precip_3h >= 2.0f);
        int is_stratiform = (cloud_cover_pct >= 75.0f) && !is_heavy;
        if (is_stratiform) {
            if (total_precip_3h < 0.4f) return 51;
            if (total_precip_3h < 2.5f) return 61;
            if (total_precip_3h < 8.0f) return 63;
            return 65;
        }
        return is_heavy ? 81 : 80;
    }

    /* 2. Temps sec : ciel voile si couches nuageuses disponibles, sinon tcc */
    if (has_cloud_layers) {
        if (hcc >= 50.0f && lcc < 25.0f && mcc < 30.0f) {
            return 4;
        }
    }

    if (cloud_cover_pct < 15.0f) return 0;
    if (cloud_cover_pct < 35.0f) return 1;
    if (cloud_cover_pct < 75.0f) return 2;
    return 3;
}

