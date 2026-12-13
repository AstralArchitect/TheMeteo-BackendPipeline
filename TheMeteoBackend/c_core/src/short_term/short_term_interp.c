#include "themeteo_api.h"
#include "themeteo_physics.h"
#include "short_term_common.h"

#include <math.h>
#include <omp.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static inline float interp_pct_preserve_nan(float a, float b, float w0, float w1) {
    if (isnan(a) || isnan(b)) {
        return NAN;
    }
    return tm_short_clampf(w0 * a + w1 * b, 0.0f, 100.0f);
}

int tm_short_interpolate_3h_to_1h(
    const TmShortTermPoint* src_3h,
    int32_t n_steps_3h,
    int32_t n_points,
    int32_t max_step_hours,
    int32_t start_hour_idx,
    int32_t run_hour,
    int32_t target_window_hours,
    TmShortTermPoint* dst_72,
    int32_t n_threads
) {
    if (!src_3h || !dst_72 || n_steps_3h <= 0 || n_points <= 0 ||
        start_hour_idx < 0 || start_hour_idx >= target_window_hours) {
        return TM_ERR_INVALID_ARG;
    }

    if (n_threads > 0) {
        omp_set_num_threads(n_threads);
    }

    const float deg_to_rad = (float)M_PI / 180.0f;

    for (int32_t h_win = start_hour_idx; h_win < target_window_hours; ++h_win) {
        int32_t hour_rel_00z = h_win - 12;
        int32_t forecast_h = hour_rel_00z - run_hour;

        int32_t s0 = 0;
        int32_t s1 = 0;
        float alpha = 0.0f;

        if (forecast_h <= 0) {
            s0 = 0;
            s1 = 0;
            alpha = 0.0f;
        } else if (forecast_h >= max_step_hours) {
            s0 = n_steps_3h - 1;
            s1 = n_steps_3h - 1;
            alpha = 0.0f;
        } else {
            s0 = forecast_h / 3;
            s1 = (s0 + 1 < n_steps_3h) ? (s0 + 1) : s0;
            alpha = (float)(forecast_h - s0 * 3) / 3.0f;
        }

        const TmShortTermPoint* p0_arr = src_3h + (size_t)s0 * (size_t)n_points;
        const TmShortTermPoint* p1_arr = src_3h + (size_t)s1 * (size_t)n_points;
        TmShortTermPoint* out_arr = dst_72 + (size_t)h_win * (size_t)n_points;

        if (alpha == 0.0f || s0 == s1) {
            memcpy(out_arr, p0_arr, (size_t)n_points * sizeof(TmShortTermPoint));
            continue;
        }

        const float w0 = 1.0f - alpha;
        const float w1 = alpha;
        const int use_p0_wmo = (alpha < 0.5f);

        #pragma omp parallel for schedule(static)
        for (int32_t p = 0; p < n_points; ++p) {
            const TmShortTermPoint* a = &p0_arr[p];
            const TmShortTermPoint* b = &p1_arr[p];
            TmShortTermPoint* o = &out_arr[p];

            float temp_c = w0 * a->temperature + w1 * b->temperature;
            int32_t wmo = use_p0_wmo ? a->wmo_int : b->wmo_int;
            if (wmo == 45 || wmo == 48) {
                wmo = (temp_c <= 0.0f) ? 48 : 45;
            }

            float ws0 = (a->wind_speed > 0.0f) ? a->wind_speed : 0.0f;
            float ws1 = (b->wind_speed > 0.0f) ? b->wind_speed : 0.0f;
            float r0 = a->wind_direction * deg_to_rad;
            float r1 = b->wind_direction * deg_to_rad;
            float u = w0 * (-ws0 * sinf(r0)) + w1 * (-ws1 * sinf(r1));
            float v = w0 * (-ws0 * cosf(r0)) + w1 * (-ws1 * cosf(r1));
            float ws = 0.0f;
            float wd = 0.0f;
            tm_calc_wind(u, v, &ws, &wd);

            o->latitude = a->latitude;
            o->longitude = a->longitude;
            o->valid_point = 1;
            o->wmo_int = wmo;
            o->probability_of_precip = w0 * a->probability_of_precip + w1 * b->probability_of_precip;
            o->probability_of_thunderstorm = w0 * a->probability_of_thunderstorm + w1 * b->probability_of_thunderstorm;
            o->temperature = temp_c;
            o->apparent_temperature = w0 * a->apparent_temperature + w1 * b->apparent_temperature;
            o->relative_humidity = interp_pct_preserve_nan(a->relative_humidity, b->relative_humidity, w0, w1);
            o->pressure = w0 * a->pressure + w1 * b->pressure;
            o->wind_speed = ws;
            o->wind_direction = wd;
            o->wind_gust_speed = w0 * a->wind_gust_speed + w1 * b->wind_gust_speed;
            o->total_precipitation = w0 * a->total_precipitation + w1 * b->total_precipitation;
            o->precipitation_q90 = w0 * a->precipitation_q90 + w1 * b->precipitation_q90;
            o->precipitation_cond = w0 * a->precipitation_cond + w1 * b->precipitation_cond;
            o->snow_precipitation = w0 * a->snow_precipitation + w1 * b->snow_precipitation;
            o->low_cloud_cover = interp_pct_preserve_nan(a->low_cloud_cover, b->low_cloud_cover, w0, w1);
            o->medium_cloud_cover = interp_pct_preserve_nan(a->medium_cloud_cover, b->medium_cloud_cover, w0, w1);
            o->high_cloud_cover = interp_pct_preserve_nan(a->high_cloud_cover, b->high_cloud_cover, w0, w1);
            o->total_cloud_cover = interp_pct_preserve_nan(a->total_cloud_cover, b->total_cloud_cover, w0, w1);
        }
    }

    return TM_OK;
}
