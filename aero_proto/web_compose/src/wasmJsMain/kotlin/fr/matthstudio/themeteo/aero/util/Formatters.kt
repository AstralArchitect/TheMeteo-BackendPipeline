package fr.matthstudio.themeteo.aero.util

import fr.matthstudio.themeteo.aero.data.HourlyAeroStep
import fr.matthstudio.themeteo.aero.theme.AeroSkyKind
import kotlin.math.abs
import kotlin.math.roundToInt

fun fmtInt(v: Double?, unit: String = ""): String =
    if (v == null || v.isNaN()) "—" else "${v.roundToInt()}$unit"

fun fmt1(v: Double?, unit: String = ""): String {
    if (v == null || v.isNaN()) return "—"
    val r = (v * 10.0).roundToInt()
    val sign = if (r < 0) "-" else ""
    val a = abs(r)
    return "$sign${a / 10}.${a % 10}$unit"
}

fun fmt2(v: Double?, unit: String = ""): String {
    if (v == null || v.isNaN()) return "—"
    val r = (v * 100.0).roundToInt()
    val sign = if (r < 0) "-" else ""
    val a = abs(r)
    val frac = (a % 100).toString().padStart(2, '0')
    return "$sign${a / 100}.$frac$unit"
}

fun fmt3(v: Double?, unit: String = ""): String {
    if (v == null || v.isNaN()) return "—"
    val r = (v * 1000.0).roundToInt()
    val sign = if (r < 0) "-" else ""
    val a = abs(r)
    val frac = (a % 1000).toString().padStart(3, '0')
    return "$sign${a / 1000}.$frac$unit"
}

fun fmtSigned1(v: Double?, unit: String = ""): String {
    if (v == null || v.isNaN()) return "—"
    val r = (v * 10.0).roundToInt()
    val sign = if (r > 0) "+" else if (r < 0) "-" else ""
    val a = abs(r)
    return "$sign${a / 10}.${a % 10}$unit"
}

fun fmtSignedInt(v: Int?, unit: String = ""): String {
    if (v == null) return "—"
    return "${if (v > 0) "+" else ""}$v$unit"
}

fun fmtDir(deg: Int?): String {
    if (deg == null) return "VRB"
    val d = ((deg % 360) + 360) % 360
    return "${d.toString().padStart(3, '0')}°"
}

fun fmtDir(deg: Double?): String = if (deg == null) "VRB" else fmtDir(deg.roundToInt())

fun fmtAge(min: Int?): String {
    if (min == null) return "—"
    if (min < 60) return "$min min"
    val h = min / 60
    val m = min % 60
    return "${h}h${m.toString().padStart(2, '0')}"
}

fun fmtVis(m: Int?): String {
    if (m == null) return "—"
    if (m >= 10000) return ">= 10 km"
    if (m >= 1000) {
        val km = (m / 100.0).roundToInt()
        val frac = km % 10
        return if (frac == 0) "${km / 10} km" else "${km / 10}.${frac} km"
    }
    return "$m m"
}

fun fmtCeilBracket(step: HourlyAeroStep?): String {
    if (step?.ceilingHighFt == null) return "CAVOK / > 10 000 ft"
    return "${step.ceilingLowFt ?: 0}–${step.ceilingHighFt} ft"
}

fun fmtCeilShort(lowFt: Int?, highFt: Int?): String =
    if (highFt == null) ">10k" else "${lowFt ?: 0}–$highFt"

fun skyKindForStep(step: HourlyAeroStep?): AeroSkyKind {
    if (step == null) return AeroSkyKind.CLOUDY
    return when {
        (step.stormProbPct ?: 0) >= 25 -> AeroSkyKind.STORMY
        step.snowMmh >= 0.2 -> AeroSkyKind.SNOWY
        (step.precipMmh ?: 0.0) >= 0.3 -> AeroSkyKind.RAINY
        step.fog10m || (step.visEstM ?: 10000) <= 1500 -> AeroSkyKind.FOGGY
        (step.maxOctas3km >= 5) || ((step.lccPct ?: 0) >= 65) -> AeroSkyKind.CLOUDY
        step.isAeroNight -> AeroSkyKind.CLEAR_NIGHT
        else -> AeroSkyKind.SUNNY
    }
}

fun airportTypeLabel(t: String): String = when (t) {
    "large_airport" -> "Grand aéroport"
    "medium_airport" -> "Aéroport moyen"
    "small_airport" -> "Aérodrome / ULM"
    "seaplane_base" -> "Hydrobase"
    "heliport" -> "Héliport"
    else -> t
}
