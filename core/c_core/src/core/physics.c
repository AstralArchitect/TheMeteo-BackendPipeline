#include "themeteo_physics.h"

#include <math.h>
#include <stdint.h>
#include <string.h>

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

static inline float clampf_local(float v, float lo, float hi) {
    return v < lo ? lo : (v > hi ? hi : v);
}

static inline float tm_fast_expf(float x) {
    x = clampf_local(x, -87.0f, 88.0f);
    float fx = x * 1.44269504f;
    float kf = floorf(fx + 0.5f);
    int k = (int)kf;
    float r = x - kf * 0.69314718f;
    float p = 1.0f + r * (1.0f + r * (0.5f + r * (0.16666667f + r * 0.04166667f)));
    uint32_t bits = (uint32_t)(k + 127) << 23;
    float scale;
    memcpy(&scale, &bits, sizeof(scale));
    return p * scale;
}

static inline float tm_fast_atan2f(float y, float x) {
    float ax = fabsf(x);
    float ay = fabsf(y);
    float mn = ax < ay ? ax : ay;
    float mx = ax < ay ? ay : ax;
    float z = (mx > 0.0f) ? (mn / mx) : 0.0f;
    float z2 = z * z;
    float r = z * (0.9998660f + z2 * (-0.3302995f + z2 * (0.1801410f + z2 * (-0.0851330f + z2 * 0.0208351f))));
    if (ay > ax) {
        r = (float)(M_PI * 0.5) - r;
    }
    if (x < 0.0f) {
        r = (float)M_PI - r;
    }
    if (y < 0.0f) {
        r = -r;
    }
    return (mx == 0.0f) ? 0.0f : r;
}

float tm_calc_rh_magnus(float t_c, float td_c) {
    float factor = 17.67f * ((td_c / (td_c + 243.5f)) - (t_c / (t_c + 243.5f)));
    return clampf_local(100.0f * tm_fast_expf(factor), 0.0f, 100.0f);
}

float tm_calc_apparent_temp(float t_c, float rh_pct, float ws_ms) {
    float e_hpa = (rh_pct / 100.0f) * 6.105f * tm_fast_expf((17.27f * t_c) / (237.7f + t_c));
    return t_c + 0.33f * e_hpa - 0.70f * ws_ms - 4.00f;
}

void tm_calc_wind(float u, float v, float* out_ws, float* out_wd) {
    const float rad_to_deg = 180.0f / (float)M_PI;
    *out_ws = sqrtf(u * u + v * v);
    float wd = tm_fast_atan2f(-u, -v) * rad_to_deg;
    if (wd < 0.0f) {
        wd += 360.0f;
    }
    *out_wd = wd;
}

float tm_decumulate_mm_per_h(float curr_m, float prev_m, int has_prev, float dt_hours) {
    if (dt_hours <= 0.0f) {
        return 0.0f;
    }
    float p = has_prev ? prev_m : 0.0f;
    float delta_mm = (curr_m - p) * 1000.0f;
    if (delta_mm <= 0.0f) {
        return 0.0f;
    }
    return delta_mm / dt_hours;
}
