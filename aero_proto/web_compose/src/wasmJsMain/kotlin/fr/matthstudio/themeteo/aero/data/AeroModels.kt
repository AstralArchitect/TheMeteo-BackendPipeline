package fr.matthstudio.themeteo.aero.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull

@Serializable
data class HealthResponse(
    val ok: Boolean = false,
    @SerialName("binaries_ready") val binariesReady: Boolean = false,
    @SerialName("airports_loaded") val airportsLoaded: Int = 0,
    @SerialName("run_utc") val runUtc: String? = null,
    @SerialName("run_age_min") val runAgeMin: Int? = null,
    @SerialName("n_hours") val nHours: Int = 0,
    val legal: String = "",
)

@Serializable
data class PilotPreset(
    val id: String = "",
    val label: String = "",
    val description: String = "",
    @SerialName("max_wind_kt") val maxWindKt: Double = 18.0,
    @SerialName("max_gust_kt") val maxGustKt: Double = 24.0,
    @SerialName("max_xwind_kt") val maxXwindKt: Double = 12.0,
    @SerialName("min_ceiling_ft") val minCeilingFt: Double = 2000.0,
    @SerialName("min_vis_m") val minVisM: Double = 5000.0,
    @SerialName("max_storm_pct") val maxStormPct: Double = 20.0,
    @SerialName("max_turb_sev") val maxTurbSev: Double = 1.0,
    @SerialName("allow_icing") val allowIcing: Boolean = false,
    @SerialName("allow_night") val allowNight: Boolean = false,
    @SerialName("default_tas_kt") val defaultTasKt: Int = 85,
    @SerialName("default_alt_ft") val defaultAltFt: Int = 2500,
)

@Serializable
data class SeraReminders(
    @SerialName("vfr_day_below_fl100") val vfrDayBelowFl100: String = "",
    @SerialName("vfr_day_below_3000") val vfrDayBelow3000: String = "",
    @SerialName("vfr_night") val vfrNight: String = "",
    val semicircular: String = "",
    @SerialName("min_height") val minHeight: String = "",
    val legal: String = "",
)

@Serializable
data class PresetsResponse(
    val presets: List<PilotPreset> = emptyList(),
    val sera: SeraReminders = SeraReminders(),
)

@Serializable
data class RunwayInfo(
    @SerialName("le_ident") val leIdent: String = "",
    @SerialName("he_ident") val heIdent: String = "",
    @SerialName("le_hdg_true") val leHdgTrue: Double? = null,
    @SerialName("he_hdg_true") val heHdgTrue: Double? = null,
    @SerialName("hdg_estimated") val hdgEstimated: Boolean = false,
    @SerialName("length_ft") val lengthFt: Int? = null,
    @SerialName("length_m") val lengthM: Int? = null,
    @SerialName("width_m") val widthM: Int? = null,
    val surface: String = "",
    @SerialName("is_grass") val isGrass: Boolean = false,
    val lighted: Boolean = false,
)

@Serializable
data class AirportInfo(
    val id: String = "",
    val ident: String = "",
    @SerialName("gps_code") val gpsCode: String = "",
    @SerialName("local_code") val localCode: String = "",
    val iata: String = "",
    val name: String = "",
    val municipality: String = "",
    val country: String = "",
    val type: String = "",
    val lat: Double = 0.0,
    val lon: Double = 0.0,
    @SerialName("elev_ft") val elevFt: Int? = null,
    @SerialName("elev_m") val elevM: Int? = null,
    val runways: List<RunwayInfo> = emptyList(),
    // Populated in nearest/alternates queries
    @SerialName("dist_nm") val distNm: Double? = null,
    @SerialName("bearing_true") val bearingTrue: Int? = null,
    @SerialName("max_runway_m") val maxRunwayM: Int? = null,
    @SerialName("has_paved") val hasPaved: Boolean? = null,
    @SerialName("flt_cat") val fltCat: String? = null,
    @SerialName("metar_age_min") val metarAgeMin: Int? = null,
    @SerialName("along_track_nm") val alongTrackNm: Double? = null,
    @SerialName("xtrack_nm") val xtrackNm: Double? = null,
)

@Serializable
data class AirportSearchResponse(
    val query: String = "",
    val count: Int = 0,
    val results: List<AirportInfo> = emptyList(),
)

@Serializable
data class ByteRangeInfo(
    val file: String = "",
    val offset: Long = 0,
    val end: Long = 0,
    val bytes: Int = 0,
)

@Serializable
data class ByteRangesBundle(
    val sfc: ByteRangeInfo = ByteRangeInfo(),
    val prof: ByteRangeInfo = ByteRangeInfo(),
    @SerialName("total_bytes") val totalBytes: Int = 0,
)

@Serializable
data class ModelInfo(
    val name: String = "",
    @SerialName("run_utc") val runUtc: String = "",
    @SerialName("run_age_min") val runAgeMin: Int? = null,
    @SerialName("model_orog_m") val modelOrogM: Int? = null,
    @SerialName("model_orog_ft") val modelOrogFt: Int? = null,
    @SerialName("elev_diff_m") val elevDiffM: Int? = null,
    @SerialName("grid_lat") val gridLat: Double? = null,
    @SerialName("grid_lon") val gridLon: Double? = null,
    @SerialName("grid_y") val gridY: Int? = null,
    @SerialName("grid_x") val gridX: Int? = null,
    @SerialName("byte_ranges") val byteRanges: ByteRangesBundle = ByteRangesBundle(),
)

@Serializable
data class EphemerisInfo(
    @SerialName("day_offset") val dayOffset: Int? = null,
    @SerialName("date_iso") val dateIso: String? = null,
    val label: String? = null,
    @SerialName("date_short") val dateShort: String? = null,
    @SerialName("sunrise_utc") val sunriseUtc: String = "--:--Z",
    @SerialName("sunset_utc") val sunsetUtc: String = "--:--Z",
    @SerialName("aero_day_start_utc") val aeroDayStartUtc: String = "--:--Z",
    @SerialName("aero_night_start_utc") val aeroNightStartUtc: String = "--:--Z",
    @SerialName("sun_azimuth_deg") val sunAzimuthDeg: Double = 0.0,
    @SerialName("sun_elevation_deg") val sunElevationDeg: Double = 0.0,
    @SerialName("is_aero_night") val isAeroNight: Boolean = false,
)

@Serializable
data class SunGlareAlert(
    val qfu: String = "",
    @SerialName("rwy_id") val rwyId: String = "",
    @SerialName("delta_deg") val deltaDeg: Double = 0.0,
    @SerialName("sun_el_deg") val sunElDeg: Double = 0.0,
    @SerialName("sun_az_deg") val sunAzDeg: Double = 0.0,
    val severity: String = "",
    val label: String = "",
)

@Serializable
data class FlyableWindow(
    val status: String = "GO",
    @SerialName("start_idx") val startIdx: Int = 0,
    @SerialName("end_idx") val endIdx: Int = 0,
    @SerialName("duration_h") val durationH: Int = 0,
    @SerialName("start_hhmm") val startHhmm: String = "",
    @SerialName("end_hhmm") val endHhmm: String = "",
    @SerialName("day_label") val dayLabel: String = "",
    @SerialName("min_ceil_ft") val minCeilFt: Int? = null,
    @SerialName("max_wind_kt") val maxWindKt: Double? = null,
)

@Serializable
data class RunwayPrecipHistory(
    @SerialName("rain_24h_mm") val rain24hMm: Double? = null,
    @SerialName("rain_48h_mm") val rain48hMm: Double? = null,
    @SerialName("rain_72h_mm") val rain72hMm: Double? = null,
)

@Serializable
data class GrassWarning(
    val level: String = "GO",
    val label: String = "",
    @SerialName("total_72h_mm") val total72hMm: Double = 0.0,
)

@Serializable
data class MetarDecoded(
    val freshness: String = "unknown",
    @SerialName("wind_text") val windText: String = "",
    @SerialName("vis_text") val visText: String = "",
    @SerialName("is_cavok") val isCavok: Boolean = false,
    @SerialName("wx_fr") val wxFr: String = "",
    @SerialName("clouds_text") val cloudsText: List<String> = emptyList(),
    @SerialName("spread_c") val spreadC: Double? = null,
    val trend: String? = null,
)

@Serializable
data class MetarObs(
    val icao: String = "",
    val name: String = "",
    val lat: Double? = null,
    val lon: Double? = null,
    @SerialName("obs_time_utc") val obsTimeUtc: String? = null,
    @SerialName("age_min") val ageMin: Int? = null,
    val raw: String = "",
    @SerialName("flt_cat") val fltCat: String = "",
    @SerialName("temp_c") val tempC: Double? = null,
    @SerialName("dewp_c") val dewpC: Double? = null,
    val wdir: JsonPrimitive? = null,
    @SerialName("wspd_kt") val wspdKt: Double? = null,
    @SerialName("wgst_kt") val wgstKt: Double? = null,
    @SerialName("qnh_hpa") val qnhHpa: Double? = null,
    @SerialName("vis_m") val visM: Int? = null,
    @SerialName("ceiling_ft") val ceilingFt: Int? = null,
    val decoded: MetarDecoded? = null,
    @SerialName("dist_nm") val distNm: Double? = null,
    @SerialName("bearing_true") val bearingTrue: Int? = null,
) {
    fun wdirDisplay(): String {
        val p = wdir ?: return "VRB"
        p.doubleOrNull?.let { return "${it.toInt().toString().padStart(3, '0')}°" }
        return p.contentOrNull ?: "VRB"
    }
}

@Serializable
data class TafPeriod(
    @SerialName("change_type") val changeType: String = "",
    @SerialName("is_base") val isBase: Boolean = false,
    @SerialName("from_utc") val fromUtc: String = "",
    @SerialName("to_utc") val toUtc: String = "",
    @SerialName("wind_text") val windText: String = "",
    @SerialName("vis_text") val visText: String = "",
    @SerialName("wx_fr") val wxFr: String = "",
    @SerialName("clouds_text") val cloudsText: List<String> = emptyList(),
    @SerialName("wind_shear_text") val windShearText: String? = null,
    @SerialName("flt_cat") val fltCat: String = "VFR",
)

@Serializable
data class TafObs(
    val icao: String = "",
    val name: String = "",
    @SerialName("age_min") val ageMin: Int? = null,
    val raw: String = "",
    @SerialName("decoded_periods") val decodedPeriods: List<TafPeriod> = emptyList(),
    @SerialName("dist_nm") val distNm: Double? = null,
)

@Serializable
data class PioupiouBeacon(
    val id: Int? = null,
    val name: String = "",
    @SerialName("wind_avg_kt") val windAvgKt: Double? = null,
    @SerialName("wind_max_kt") val windMaxKt: Double? = null,
    @SerialName("wind_dir") val windDir: Int? = null,
    @SerialName("age_min") val ageMin: Int? = null,
    @SerialName("dist_nm") val distNm: Double? = null,
)

@Serializable
data class SigmetInfo(
    @SerialName("fir_id") val firId: String = "",
    @SerialName("fir_name") val firName: String = "",
    val hazard: String = "",
    val raw: String = "",
    @SerialName("is_france") val isFrance: Boolean = false,
)

@Serializable
data class FeedStatusItem(
    @SerialName("age_s") val ageS: Double? = null,
    val error: String? = null,
    val ok: Boolean = false,
)

@Serializable
data class FeedStatusBundle(
    val metar: FeedStatusItem = FeedStatusItem(),
    val taf: FeedStatusItem = FeedStatusItem(),
    val pioupiou: FeedStatusItem = FeedStatusItem(),
    val sigmet: FeedStatusItem = FeedStatusItem(),
)

@Serializable
data class LiveObsBundle(
    val metar: MetarObs? = null,
    val taf: TafObs? = null,
    @SerialName("nearest_metars") val nearestMetars: List<MetarObs> = emptyList(),
    @SerialName("nearest_taf") val nearestTaf: TafObs? = null,
    @SerialName("nearest_beacons") val nearestBeacons: List<PioupiouBeacon> = emptyList(),
    val sigmets: List<SigmetInfo> = emptyList(),
    @SerialName("feed_status") val feedStatus: FeedStatusBundle = FeedStatusBundle(),
)

@Serializable
data class ReasonItem(
    val severity: String = "GO",
    val code: String = "",
    val text: String = "",
)

@Serializable
data class RunwayWindEnd(
    @SerialName("rwy_id") val rwyId: String = "",
    val qfu: String = "",
    @SerialName("hdg_true") val hdgTrue: Double = 0.0,
    @SerialName("hdg_mag") val hdgMag: Double = 0.0,
    @SerialName("length_m") val lengthM: Int? = null,
    val surface: String = "",
    @SerialName("is_grass") val isGrass: Boolean = false,
    val lighted: Boolean = false,
    @SerialName("headwind_kt") val headwindKt: Double = 0.0,
    @SerialName("crosswind_kt") val crosswindKt: Double = 0.0,
    @SerialName("crosswind_side") val crosswindSide: String = "-",
    @SerialName("gust_crosswind_kt") val gustCrosswindKt: Double = 0.0,
)

@Serializable
data class RunwayWindInfo(
    @SerialName("declination_deg") val declinationDeg: Double = 0.0,
    @SerialName("wind_dir_true") val windDirTrue: Double? = null,
    @SerialName("wind_dir_mag") val windDirMag: Double? = null,
    @SerialName("best_qfu") val bestQfu: RunwayWindEnd? = null,
    val ends: List<RunwayWindEnd> = emptyList(),
)

@Serializable
data class DensityAltInfo(
    @SerialName("qnh_floor_hpa") val qnhFloorHpa: Int? = null,
    @SerialName("pressure_alt_ft") val pressureAltFt: Int? = null,
    @SerialName("density_alt_ft") val densityAltFt: Int? = null,
    @SerialName("isa_temp_c") val isaTempC: Double? = null,
    @SerialName("delta_isa_c") val deltaIsaC: Double? = null,
)

@Serializable
data class CarbIcingInfo(
    val level: String = "UNKNOWN",
    val code: Int = -1,
    val label: String = "",
    val detail: String = "",
)

@Serializable
data class PerfEstimate(
    @SerialName("roll_factor") val rollFactor: Double = 1.0,
    @SerialName("roll_pct_delta") val rollPctDelta: Int = 0,
    @SerialName("climb_pct_delta") val climbPctDelta: Int = 0,
    val notes: List<String> = emptyList(),
    val disclaimer: String = "",
)

@Serializable
data class CeilingFlagExplained(
    val code: String = "",
    val label: String = "",
    val detail: String = "",
)

@Serializable
data class CeilingDetail(
    @SerialName("has_ceiling") val hasCeiling: Boolean = false,
    @SerialName("low_agl_ft") val lowAglFt: Int? = null,
    @SerialName("high_agl_ft") val highAglFt: Int? = null,
    @SerialName("low_amsl_ft") val lowAmslFt: Int? = null,
    @SerialName("high_amsl_ft") val highAmslFt: Int? = null,
    @SerialName("top_agl_ft") val topAglFt: Int? = null,
    @SerialName("top_amsl_ft") val topAmslFt: Int? = null,
    @SerialName("thickness_ft") val thicknessFt: Int? = null,
    @SerialName("on_top_possible") val onTopPossible: Boolean = false,
    @SerialName("on_top_reason") val onTopReason: String = "",
    @SerialName("flags_explained") val flagsExplained: List<CeilingFlagExplained> = emptyList(),
)

@Serializable
data class HourlyAeroStep(
    @SerialName("step_hour") val stepHour: Int = 0,
    @SerialName("valid_ts_utc") val validTsUtc: Long = 0,
    @SerialName("valid_iso_utc") val validIsoUtc: String = "",
    @SerialName("valid_hhmm_utc") val validHhmmUtc: String = "",
    @SerialName("day_label") val dayLabel: String = "",
    @SerialName("ceiling_low_ft") val ceilingLowFt: Int? = null,
    @SerialName("ceiling_high_ft") val ceilingHighFt: Int? = null,
    @SerialName("ceiling_top_ft") val ceilingTopFt: Int? = null,
    @SerialName("sct_base_ft") val sctBaseFt: Int? = null,
    @SerialName("layer2_base_ft") val layer2BaseFt: Int? = null,
    @SerialName("layer2_octas") val layer2Octas: Int? = null,
    @SerialName("max_octas_3km") val maxOctas3km: Int = 0,
    @SerialName("ceiling_soft_grad") val ceilingSoftGrad: Boolean = false,
    @SerialName("ceiling_thin_cloud") val ceilingThinCloud: Boolean = false,
    @SerialName("ceiling_is_overlap") val ceilingIsOverlap: Boolean = false,
    @SerialName("fog_10m") val fog10m: Boolean = false,
    @SerialName("blh_ft") val blhFt: Int? = null,
    @SerialName("cape_jkg") val capeJkg: Int? = null,
    @SerialName("iso0_ft") val iso0Ft: Int? = null,
    @SerialName("qnh_hpa") val qnhHpa: Double? = null,
    @SerialName("qnh_floor_hpa") val qnhFloorHpa: Int? = null,
    @SerialName("qfe_hpa") val qfeHpa: Double? = null,
    @SerialName("lcl_ft") val lclFt: Int? = null,
    @SerialName("vis_est_m") val visEstM: Int? = null,
    @SerialName("icing_base_ft") val icingBaseFt: Int? = null,
    @SerialName("icing_top_ft") val icingTopFt: Int? = null,
    @SerialName("icing_sev") val icingSev: Int = 0,
    @SerialName("turb_sev") val turbSev: Int = 0,
    @SerialName("shear_sev") val shearSev: Int = 0,
    @SerialName("fzra_inversion") val fzraInversion: Boolean = false,
    val virga: Boolean = false,
    @SerialName("wind_500m_kt") val wind500mKt: Int? = null,
    @SerialName("wind_500m_dir_true") val wind500mDirTrue: Int? = null,
    @SerialName("t2m_c") val t2mC: Double? = null,
    @SerialName("td2m_c") val td2mC: Double? = null,
    @SerialName("spread_c") val spreadC: Double? = null,
    @SerialName("wind_kt") val windKt: Double? = null,
    @SerialName("gust_kt") val gustKt: Double? = null,
    @SerialName("wind_dir_true") val windDirTrue: Int? = null,
    @SerialName("precip_mmh") val precipMmh: Double? = null,
    @SerialName("snow_mmh") val snowMmh: Double = 0.0,
    @SerialName("graupel_mmh") val graupelMmh: Double = 0.0,
    @SerialName("storm_prob_pct") val stormProbPct: Int? = null,
    @SerialName("lcc_pct") val lccPct: Int? = null,
    @SerialName("mcc_pct") val mccPct: Int? = null,
    @SerialName("hcc_pct") val hccPct: Int? = null,
    val verdict: String = "GO",
    val reasons: List<ReasonItem> = emptyList(),
    @SerialName("is_aero_night") val isAeroNight: Boolean = false,
    @SerialName("runway_wind") val runwayWind: RunwayWindInfo = RunwayWindInfo(),
    @SerialName("density_alt") val densityAlt: DensityAltInfo = DensityAltInfo(),
    @SerialName("carb_icing") val carbIcing: CarbIcingInfo = CarbIcingInfo(),
    @SerialName("perf_estimate") val perfEstimate: PerfEstimate = PerfEstimate(),
    @SerialName("ceiling_detail") val ceilingDetail: CeilingDetail = CeilingDetail(),
)

@Serializable
data class ProfileLevelDiag(
    val type: String = "",
    val label: String = "",
    @SerialName("alt_agl_m") val altAglM: Int = 0,
    @SerialName("alt_agl_ft") val altAglFt: Int = 0,
    @SerialName("alt_amsl_m") val altAmslM: Int = 0,
    @SerialName("alt_amsl_ft") val altAmslFt: Int = 0,
    @SerialName("wind_kt") val windKt: Double? = null,
    @SerialName("wind_dir_true") val windDirTrue: Int? = null,
    @SerialName("wind_dir_mag") val windDirMag: Int? = null,
    @SerialName("t_c") val tC: Double? = null,
    @SerialName("td_c") val tdC: Double? = null,
    @SerialName("spread_c") val spreadC: Double? = null,
    @SerialName("lapse_rate_c_per_1000ft") val lapseRate: Double? = null,
    @SerialName("is_inversion") val isInversion: Boolean = false,
    @SerialName("rh_pct") val rhPct: Int? = null,
    @SerialName("cc_pct") val ccPct: Int? = null,
    @SerialName("cloud_octas") val cloudOctas: Int? = null,
    @SerialName("clwc_gkg") val clwcGkg: Double? = null,
    @SerialName("tke_m2s2") val tkeM2s2: Double? = null,
    @SerialName("rain_mr_gkg") val rainMrGkg: Double = 0.0,
    @SerialName("snow_mr_gkg") val snowMrGkg: Double = 0.0,
    @SerialName("icing_level_sev") val icingLevelSev: Int = 0,
)

@Serializable
data class InversionInfo(
    @SerialName("base_agl_ft") val baseAglFt: Int = 0,
    @SerialName("top_agl_ft") val topAglFt: Int = 0,
    @SerialName("base_amsl_ft") val baseAmslFt: Int = 0,
    @SerialName("top_amsl_ft") val topAmslFt: Int = 0,
    @SerialName("delta_t_c") val deltaTC: Double = 0.0,
)

@Serializable
data class MaxWindRef(
    val label: String = "",
    @SerialName("alt_amsl_ft") val altAmslFt: Int = 0,
    @SerialName("wind_kt") val windKt: Double = 0.0,
    @SerialName("wind_dir_mag") val windDirMag: Int? = null,
)

@Serializable
data class MaxTkeRef(
    val label: String = "",
    @SerialName("alt_amsl_ft") val altAmslFt: Int = 0,
    @SerialName("tke_m2s2") val tkeM2s2: Double = 0.0,
)

@Serializable
data class ProfileDiag(
    val levels: List<ProfileLevelDiag> = emptyList(),
    val inversions: List<InversionInfo> = emptyList(),
    @SerialName("max_wind") val maxWind: MaxWindRef? = null,
    @SerialName("max_tke") val maxTke: MaxTkeRef? = null,
)

@Serializable
data class ModelVsMetarRow(
    val key: String = "",
    val label: String = "",
    val unit: String = "",
    val obs: JsonPrimitive? = null,
    val model: JsonPrimitive? = null,
    val delta: JsonPrimitive? = null,
    val status: String = "neutral",
)

@Serializable
data class ModelVsMetar(
    val icao: String = "",
    @SerialName("is_direct") val isDirect: Boolean = true,
    @SerialName("dist_nm") val distNm: Double = 0.0,
    @SerialName("obs_age_min") val obsAgeMin: Int? = null,
    @SerialName("model_hhmm_utc") val modelHhmmUtc: String = "",
    @SerialName("model_step_hour") val modelStepHour: Int = 0,
    val verdict: String = "COHERENT",
    @SerialName("verdict_label") val verdictLabel: String = "",
    val rows: List<ModelVsMetarRow> = emptyList(),
)

@Serializable
data class MetarDerived(
    @SerialName("runway_wind") val runwayWind: RunwayWindInfo = RunwayWindInfo(),
    @SerialName("density_alt") val densityAlt: DensityAltInfo = DensityAltInfo(),
    @SerialName("carb_icing") val carbIcing: CarbIcingInfo = CarbIcingInfo(),
    @SerialName("qfe_hpa") val qfeHpa: Double? = null,
    @SerialName("lcl_ft") val lclFt: Int? = null,
    @SerialName("perf_estimate") val perfEstimate: PerfEstimate = PerfEstimate(),
)

@Serializable
data class AirportBriefingResponse(
    val airport: AirportInfo = AirportInfo(),
    @SerialName("declination_deg") val declinationDeg: Double = 0.0,
    @SerialName("all_runways_grass") val allRunwaysGrass: Boolean = false,
    val model: ModelInfo = ModelInfo(),
    val limits: PilotPreset = PilotPreset(),
    @SerialName("selected_hour_idx") val selectedHourIdx: Int = 0,
    val ephemeris: EphemerisInfo = EphemerisInfo(),
    @SerialName("ephemeris_days") val ephemerisDays: List<EphemerisInfo> = emptyList(),
    @SerialName("sun_glare") val sunGlare: List<SunGlareAlert> = emptyList(),
    @SerialName("flyable_windows") val flyableWindows: List<FlyableWindow> = emptyList(),
    @SerialName("runway_precip_history") val runwayPrecipHistory: RunwayPrecipHistory = RunwayPrecipHistory(),
    @SerialName("grass_warning") val grassWarning: GrassWarning? = null,
    val live: LiveObsBundle = LiveObsBundle(),
    @SerialName("metar_derived") val metarDerived: MetarDerived? = null,
    @SerialName("model_vs_metar") val modelVsMetar: ModelVsMetar? = null,
    val hourly: List<HourlyAeroStep> = emptyList(),
    @SerialName("profiles_diag") val profilesDiag: List<ProfileDiag> = emptyList(),
    val alternates: List<AirportInfo> = emptyList(),
    val sera: SeraReminders = SeraReminders(),
)

// Route models
@Serializable
data class SemicircularCheck(
    val applies: Boolean = false,
    val eastbound: Boolean = false,
    val compliant: Boolean = true,
    val rule: String = "",
    @SerialName("suggested_ft") val suggestedFt: Int? = null,
)

@Serializable
data class RouteLevelCol(
    @SerialName("alt_amsl_ft") val altAmslFt: Int = 0,
    @SerialName("alt_agl_ft") val altAglFt: Int = 0,
    @SerialName("cc_pct") val ccPct: Int? = null,
    @SerialName("clwc_gkg") val clwcGkg: Double? = null,
    @SerialName("tke_m2s2") val tkeM2s2: Double? = null,
    @SerialName("t_c") val tC: Double? = null,
    @SerialName("wind_kt") val windKt: Double? = null,
    @SerialName("wind_dir_true") val windDirTrue: Int? = null,
)

@Serializable
data class RoutePoint(
    val idx: Int = 0,
    val frac: Double = 0.0,
    @SerialName("dist_nm") val distNm: Double = 0.0,
    val lat: Double = 0.0,
    val lon: Double = 0.0,
    @SerialName("valid_hhmm_utc") val validHhmmUtc: String = "",
    @SerialName("orog_ft") val orogFt: Int = 0,
    @SerialName("ceiling_low_ft") val ceilingLowFt: Int? = null,
    @SerialName("ceiling_high_ft") val ceilingHighFt: Int? = null,
    @SerialName("ceiling_low_amsl_ft") val ceilingLowAmslFt: Int? = null,
    @SerialName("ceiling_high_amsl_ft") val ceilingHighAmslFt: Int? = null,
    @SerialName("iso0_ft") val iso0Ft: Int? = null,
    @SerialName("icing_sev") val icingSev: Int = 0,
    @SerialName("icing_base_amsl_ft") val icingBaseAmslFt: Int? = null,
    @SerialName("icing_top_amsl_ft") val icingTopAmslFt: Int? = null,
    @SerialName("turb_sev") val turbSev: Int = 0,
    @SerialName("storm_prob_pct") val stormProbPct: Int = 0,
    @SerialName("qnh_hpa") val qnhHpa: Double? = null,
    @SerialName("vis_est_m") val visEstM: Int? = null,
    @SerialName("sfc_wind_kt") val sfcWindKt: Double? = null,
    @SerialName("sfc_wind_dir") val sfcWindDir: Int? = null,
    @SerialName("cruise_wind_kt") val cruiseWindKt: Double? = null,
    @SerialName("cruise_wind_dir") val cruiseWindDir: Int? = null,
    @SerialName("headwind_kt") val headwindKt: Double = 0.0,
    @SerialName("wca_deg") val wcaDeg: Double = 0.0,
    @SerialName("gs_kt") val gsKt: Double = 0.0,
    val verdict: String = "GO",
    @SerialName("is_aero_night") val isAeroNight: Boolean = false,
    val levels: List<RouteLevelCol> = emptyList(),
)

@Serializable
data class RouteByteStats(
    @SerialName("unique_sfc_pts") val uniqueSfcPts: Int = 0,
    @SerialName("total_bytes") val totalBytes: Int = 0,
    @SerialName("total_kb") val totalKb: Double = 0.0,
)

@Serializable
data class AltitudeCompRow(
    @SerialName("alt_ft") val altFt: Int = 0,
    @SerialName("is_selected") val isSelected: Boolean = false,
    @SerialName("semicircular_ok") val semicircularOk: Boolean = true,
    @SerialName("avg_gs_kt") val avgGsKt: Double = 0.0,
    @SerialName("mean_headwind_kt") val meanHeadwindKt: Double = 0.0,
    @SerialName("ete_min") val eteMin: Int = 0,
    @SerialName("min_clearance_ft") val minClearanceFt: Int = 0,
    @SerialName("cloud_pct_route") val cloudPctRoute: Int = 0,
    @SerialName("icing_points") val icingPoints: Int = 0,
    @SerialName("worst_turb") val worstTurb: Int = 0,
    val status: String = "GO",
)

@Serializable
data class RouteLeg(
    val from: AirportInfo = AirportInfo(),
    val to: AirportInfo = AirportInfo(),
    @SerialName("distance_nm") val distanceNm: Double = 0.0,
    @SerialName("track_true_deg") val trackTrueDeg: Int = 0,
    @SerialName("track_mag_deg") val trackMagDeg: Int = 0,
    @SerialName("tas_kt") val tasKt: Int = 100,
    @SerialName("cruise_alt_ft") val cruiseAltFt: Int = 4500,
    @SerialName("avg_gs_kt") val avgGsKt: Double = 100.0,
    @SerialName("mean_headwind_kt") val meanHeadwindKt: Double = 0.0,
    @SerialName("ete_min") val eteMin: Int = 0,
    @SerialName("dep_hhmm_utc") val depHhmmUtc: String = "",
    @SerialName("arr_hhmm_utc") val arrHhmmUtc: String = "",
    val semicircular: SemicircularCheck = SemicircularCheck(),
    @SerialName("worst_status") val worstStatus: String = "GO",
    @SerialName("max_terrain_ft") val maxTerrainFt: Int = 0,
    @SerialName("has_icing") val hasIcing: Boolean = false,
    @SerialName("has_storm") val hasStorm: Boolean = false,
    @SerialName("byte_stats") val byteStats: RouteByteStats = RouteByteStats(),
    val points: List<RoutePoint> = emptyList(),
    val alternates: List<AirportInfo> = emptyList(),
    @SerialName("altitude_comparison") val altitudeComparison: List<AltitudeCompRow> = emptyList(),
)

@Serializable
data class RoundtripAlert(
    val level: String = "OK",
    val message: String = "",
)

@Serializable
data class CompactStationObs(
    val ident: String = "",
    val metar: MetarObs? = null,
    val taf: TafObs? = null,
    @SerialName("nearest_metar") val nearestMetar: MetarObs? = null,
    @SerialName("nearest_taf") val nearestTaf: TafObs? = null,
)

@Serializable
data class RouteBriefingResponse(
    val model: ModelInfo = ModelInfo(),
    @SerialName("stay_hours") val stayHours: Double = 3.0,
    val outbound: RouteLeg = RouteLeg(),
    @SerialName("return") val inbound: RouteLeg = RouteLeg(),
    @SerialName("roundtrip_alert") val roundtripAlert: RoundtripAlert = RoundtripAlert(),
    @SerialName("departure_obs") val departureObs: CompactStationObs = CompactStationObs(),
    @SerialName("arrival_obs") val arrivalObs: CompactStationObs = CompactStationObs(),
    val sigmets: List<SigmetInfo> = emptyList(),
    val sera: SeraReminders = SeraReminders(),
)
