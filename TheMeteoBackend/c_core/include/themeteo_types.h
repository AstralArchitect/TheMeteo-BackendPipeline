#ifndef THEMETEO_TYPES_H
#define THEMETEO_TYPES_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Codes de retour explicites */
typedef enum {
    TM_OK = 0,
    TM_ERR_INVALID_ARG = -1,
    TM_ERR_ALLOC = -2,
    TM_ERR_GRIB_SCAN = -3,
    TM_ERR_GRIB_DECODE = -4,
    TM_ERR_GRID_MISMATCH = -5,
    TM_ERR_MISSING_PARAM = -6
} TmErrorCode;

/*
 * Contrat binaire strict : correspond octet pour octet a FINAL_WEATHER_POINT_DTYPE
 * (TheMeteoBackend/src/IFS/parse_ifs_short_term.py, itemsize = 81 octets).
 */
#pragma pack(push, 1)
typedef struct {
    float latitude;                    /*  0: f4 */
    float longitude;                   /*  4: f4 */
    uint8_t valid_point;               /*  8: bool */
    int32_t wmo_int;                   /*  9: i4 */
    float probability_of_precip;       /* 13: f4 */
    float probability_of_thunderstorm; /* 17: f4 */
    float temperature;                 /* 21: f4 */
    float apparent_temperature;        /* 25: f4 */
    float relative_humidity;           /* 29: f4 */
    float pressure;                    /* 33: f4 */
    float wind_speed;                  /* 37: f4 */
    float wind_direction;              /* 41: f4 */
    float wind_gust_speed;             /* 45: f4 */
    float total_precipitation;         /* 49: f4 */
    float precipitation_q90;           /* 53: f4 */
    float precipitation_cond;          /* 57: f4 */
    float snow_precipitation;          /* 61: f4 */
    float low_cloud_cover;             /* 65: f4 */
    float medium_cloud_cover;          /* 69: f4 */
    float high_cloud_cover;            /* 73: f4 */
    float total_cloud_cover;           /* 77: f4 */
} TmShortTermPoint;
#pragma pack(pop)

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(TmShortTermPoint) == 81, "TmShortTermPoint doit faire exactement 81 octets");
#endif

/*
 * Contrat Historique Compact Court Terme : correspond octet pour octet a
 * src.utils.short_term_history.COMPACT_HISTORY_DTYPE (32 octets).
 */
#pragma pack(push, 1)
typedef struct {
    int16_t wmo_int;                    /*  0: i2 */
    uint16_t temperature;               /*  2: f16 */
    uint16_t apparent_temperature;      /*  4: f16 */
    uint16_t relative_humidity;         /*  6: f16 */
    float pressure;                     /*  8: f4 */
    uint16_t wind_speed;                /* 12: f16 */
    uint16_t wind_direction;            /* 14: f16 */
    uint16_t wind_gust_speed;           /* 16: f16 */
    uint16_t total_precipitation;       /* 18: f16 */
    uint16_t snow_precipitation;        /* 20: f16 */
    uint16_t precipitation_q90;         /* 22: f16 */
    uint16_t precipitation_cond;        /* 24: f16 */
    int8_t low_cloud_cover;             /* 26: i1 */
    int8_t medium_cloud_cover;          /* 27: i1 */
    int8_t high_cloud_cover;            /* 28: i1 */
    int8_t total_cloud_cover;           /* 29: i1 */
    int8_t probability_of_thunderstorm; /* 30: i1 */
    int8_t probability_of_precip;       /* 31: i1 */
} TmCompactHistoryPoint;
#pragma pack(pop)

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(TmCompactHistoryPoint) == 32, "TmCompactHistoryPoint doit faire exactement 32 octets");
#endif

/* Statistiques et diagnostics d'une echeance parsee */
typedef struct {
    double scan_ms;
    double decode_ms;
    double compute_ms;
    double total_ms;
    int32_t n_lat;
    int32_t n_lon;
    int32_t n_points;
    int32_t n_active_points;
    int32_t n_ens_members_found;
    int32_t has_cloud_layers;
    float t_min;
    float t_max;
    float pop_max;
    float q90_max;
    int32_t n_wmo_unique;
    char missing_param[64];
} TmStepStats;

/*
 * Contrat Moyen Terme : correspond octet pour octet a
 * src.IFS.parse_ifs_medium_term.FINAL_WEATHER_POINT_DTYPE (66 octets).
 */
#pragma pack(push, 1)
typedef struct {
    float latitude;                   /*  0: f4 */
    float longitude;                  /*  4: f4 */
    int16_t wmo_int;                  /*  8: i2 */
    uint16_t probability_of_precip;   /* 10: f16 */
    uint16_t probability_of_instability; /* 12: f16 */
    uint16_t temperature_p10;         /* 14: f16 */
    uint16_t temperature;             /* 16: f16 */
    uint16_t temperature_p90;         /* 18: f16 */
    uint16_t apparent_temperature_p10;/* 20: f16 */
    uint16_t apparent_temperature;    /* 22: f16 */
    uint16_t apparent_temperature_p90;/* 24: f16 */
    uint16_t relative_humidity_p10;   /* 26: f16 */
    uint16_t relative_humidity;       /* 28: f16 */
    uint16_t relative_humidity_p90;   /* 30: f16 */
    uint16_t pressure_p10;            /* 32: f16 */
    uint16_t pressure;                /* 34: f16 */
    uint16_t pressure_p90;            /* 36: f16 */
    uint16_t wind_speed_p10;          /* 38: f16 */
    uint16_t wind_speed;              /* 40: f16 */
    uint16_t wind_speed_p90;          /* 42: f16 */
    uint16_t wind_direction;          /* 44: f16 */
    uint16_t wind_gust_speed_p10;     /* 46: f16 */
    uint16_t wind_gust_speed;         /* 48: f16 */
    uint16_t wind_gust_speed_p90;     /* 50: f16 */
    uint16_t total_precipitation_p10; /* 52: f16 */
    uint16_t total_precipitation;     /* 54: f16 */
    uint16_t total_precipitation_p90; /* 56: f16 */
    uint16_t snow_precipitation;      /* 58: f16 */
    uint16_t total_cloud_cover_p10;   /* 60: f16 */
    uint16_t total_cloud_cover;       /* 62: f16 */
    uint16_t total_cloud_cover_p90;   /* 64: f16 */
} TmMediumTermPoint;
#pragma pack(pop)

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(TmMediumTermPoint) == 66, "TmMediumTermPoint doit faire exactement 66 octets");
#endif

/*
 * Contrat Long Terme AIFS-ENS : correspond octet pour octet a
 * src.AIFS.generate_aifs_global_forecast.SCENARIO_DTYPE (328 octets).
 */
#pragma pack(push, 1)
typedef struct {
    float probability;                  /*   0: f4 */
    float temperature_p10[4];           /*   4: f4[4] */
    float temperature[4];               /*  20: f4[4] */
    float temperature_p90[4];           /*  36: f4[4] */
    float apparent_temperature_p10[4];  /*  52: f4[4] */
    float apparent_temperature[4];      /*  68: f4[4] */
    float apparent_temperature_p90[4];  /*  84: f4[4] */
    float pressure_p10[4];              /* 100: f4[4] */
    float pressure[4];                  /* 116: f4[4] */
    float pressure_p90[4];              /* 132: f4[4] */
    float wind_speed_p10[4];            /* 148: f4[4] */
    float wind_speed[4];                /* 164: f4[4] */
    float wind_speed_p90[4];            /* 180: f4[4] */
    float wind_direction[4];            /* 196: f4[4] */
    float wind_gust_speed_p10[4];       /* 212: f4[4] */
    float wind_gust_speed[4];           /* 228: f4[4] */
    float wind_gust_speed_p90[4];       /* 244: f4[4] */
    float precipitation[4];             /* 260: f4[4] */
    float precipitation_probability[4]; /* 276: f4[4] */
    float total_cloud_cover[4];         /* 292: f4[4] */
    int32_t wmo_code[4];                /* 308: i4[4] */
    float precipitation_sum;            /* 324: f4 */
} TmAifsScenario;
#pragma pack(pop)

#if defined(__STDC_VERSION__) && __STDC_VERSION__ >= 201112L
_Static_assert(sizeof(TmAifsScenario) == 328, "TmAifsScenario doit faire exactement 328 octets");
#endif

typedef enum {
    TM_LAYOUT_LAT_LON_STEP = 0, /* (n_lat, n_lon, n_steps) -> AROME */
    TM_LAYOUT_STEP_LAT_LON = 1, /* (n_steps, n_lat, n_lon) -> IFS 0.25° / 0.1° */
    TM_LAYOUT_STEP_POINTS  = 2  /* (n_steps, n_points)     -> Maillage variable */
} TmSerializeLayout;

typedef struct {
    int32_t point_byte_size;
    int32_t header_len;
    int32_t n_points;
    int64_t total_bytes;
    double elapsed_ms;
} TmSerializeResult;

#ifdef __cplusplus
}
#endif

#endif /* THEMETEO_TYPES_H */
