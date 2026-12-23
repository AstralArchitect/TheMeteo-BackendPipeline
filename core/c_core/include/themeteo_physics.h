#ifndef THEMETEO_PHYSICS_H
#define THEMETEO_PHYSICS_H

#ifdef __cplusplus
extern "C" {
#endif

float tm_calc_rh_magnus(float t_c, float td_c);
float tm_calc_apparent_temp(float t_c, float rh_pct, float ws_ms);
void tm_calc_wind(float u, float v, float* out_ws, float* out_wd);
float tm_decumulate_mm_per_h(float curr_m, float prev_m, int has_prev, float dt_hours);

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_PHYSICS_H */
