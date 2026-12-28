package fr.matthstudio.themeteo.aero.data

import kotlinx.browser.window
import kotlinx.coroutines.await
import kotlinx.serialization.json.Json
import org.w3c.fetch.Response
import kotlin.js.JsString

object AeroApiClient {
    val json = Json {
        ignoreUnknownKeys = true
        isLenient = true
        coerceInputValues = true
    }

    private fun encodeParam(v: String): String {
        val sb = StringBuilder()
        for (ch in v) {
            when {
                ch.isLetterOrDigit() || ch == '-' || ch == '_' || ch == '.' -> sb.append(ch)
                ch == ' ' -> sb.append("%20")
                else -> sb.append(ch)
            }
        }
        return sb.toString()
    }

    private suspend fun getText(url: String): String {
        val resp: Response = window.fetch(url).await()
        if (!resp.ok) {
            throw IllegalStateException("HTTP ${resp.status} sur $url")
        }
        val jsTxt: JsString = resp.text().await()
        return jsTxt.toString()
    }

    suspend fun getHealth(): HealthResponse =
        json.decodeFromString(getText("/api/health"))

    suspend fun getPresets(): PresetsResponse =
        json.decodeFromString(getText("/api/presets"))

    suspend fun searchAirports(query: String, limit: Int = 20): AirportSearchResponse =
        json.decodeFromString(getText("/api/airports/search?q=${encodeParam(query)}&limit=$limit"))

    suspend fun getAirportBriefing(
        ident: String,
        preset: String,
        overrides: Map<String, String> = emptyMap(),
        hourIdx: Int? = null,
    ): AirportBriefingResponse {
        val qs = buildString {
            append("preset=").append(encodeParam(preset))
            if (hourIdx != null) append("&hour_idx=").append(hourIdx)
            for ((k, v) in overrides) {
                if (v.isNotBlank()) append("&").append(k).append("=").append(encodeParam(v))
            }
        }
        return json.decodeFromString(getText("/api/airport/${encodeParam(ident.uppercase())}?$qs"))
    }

    suspend fun getRouteBriefing(
        fromId: String,
        toId: String,
        tasKt: Int,
        altFt: Int,
        depHourIdx: Int,
        stayHours: Int,
        preset: String,
        overrides: Map<String, String> = emptyMap(),
    ): RouteBriefingResponse {
        val qs = buildString {
            append("from=").append(encodeParam(fromId.uppercase()))
            append("&to=").append(encodeParam(toId.uppercase()))
            append("&tas_kt=").append(tasKt)
            append("&alt_ft=").append(altFt)
            append("&dep_hour_idx=").append(depHourIdx)
            append("&stay_hours=").append(stayHours)
            append("&preset=").append(encodeParam(preset))
            for ((k, v) in overrides) {
                if (v.isNotBlank()) append("&").append(k).append("=").append(encodeParam(v))
            }
        }
        return json.decodeFromString(getText("/api/route?$qs"))
    }
}
