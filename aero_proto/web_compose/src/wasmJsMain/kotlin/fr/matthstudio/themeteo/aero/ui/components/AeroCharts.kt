package fr.matthstudio.themeteo.aero.ui.components

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.rotate
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.drawText
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.rememberTextMeasurer
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import fr.matthstudio.themeteo.aero.data.AirportBriefingResponse
import fr.matthstudio.themeteo.aero.data.EphemerisInfo
import fr.matthstudio.themeteo.aero.data.HourlyAeroStep
import fr.matthstudio.themeteo.aero.data.ProfileDiag
import fr.matthstudio.themeteo.aero.data.RouteLeg
import fr.matthstudio.themeteo.aero.data.RoutePoint
import fr.matthstudio.themeteo.aero.data.RunwayInfo
import fr.matthstudio.themeteo.aero.data.RunwayWindInfo
import fr.matthstudio.themeteo.aero.theme.AeroCaution
import fr.matthstudio.themeteo.aero.theme.AeroGo
import fr.matthstudio.themeteo.aero.theme.AeroNoGo
import fr.matthstudio.themeteo.aero.theme.verdictColor
import fr.matthstudio.themeteo.aero.theme.verdictLabelFr
import fr.matthstudio.themeteo.aero.util.fmt1
import fr.matthstudio.themeteo.aero.util.fmtCeilBracket
import fr.matthstudio.themeteo.aero.util.fmtDir
import fr.matthstudio.themeteo.aero.util.fmtSigned1
import fr.matthstudio.themeteo.aero.util.fmtVis
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.max
import kotlin.math.min
import kotlin.math.roundToInt
import kotlin.math.sin

enum class HourlyGraphVar(val label: String, val unit: String) {
    CEILING("Plafond", "ft"),
    WIND("Vent / Raf.", "kt"),
    TEMP("Temp / Td", "C"),
    PRECIP("Pluie", "mm/h"),
    VIS("Visi", "m"),
}

/**
 * TheMeteo-style scrollable hourly chart inside HourlyForecastCard.
 */
@Composable
fun HourlyAeroGraphCardContent(
    hourly: List<HourlyAeroStep>,
    selectedHourIdx: Int,
    dark: Boolean,
    onSelectHour: (Int) -> Unit,
) {
    var chosenVar by remember { mutableStateOf(HourlyGraphVar.WIND) }
    val measurer = rememberTextMeasurer()
    val scroll = rememberScrollState()
    val primary = MaterialTheme.colorScheme.primary
    val onSurface = MaterialTheme.colorScheme.onSecondaryContainer
    val gridColor = onSurface.copy(alpha = 0.14f)

    val lineColor = when (chosenVar) {
        HourlyGraphVar.CEILING -> Color(0xFFF59E0B)
        HourlyGraphVar.WIND -> if (dark) Color(0xFFAED581) else Color(0xFF4D7C0F)
        HourlyGraphVar.TEMP -> if (dark) Color(0xFFFFEE58) else Color(0xFFB45309)
        HourlyGraphVar.PRECIP -> Color(0xFF039BE5)
        HourlyGraphVar.VIS -> Color(0xFF26A69A)
    }

    Column(modifier = Modifier.fillMaxWidth()) {
        // Scrollable curve + status bar + hours
        val itemWidthDp = 44.dp
        val totalWidthDp = itemWidthDp * hourly.size.coerceAtLeast(1)

        Box(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(scroll),
        ) {
            Canvas(
                modifier = Modifier
                    .width(totalWidthDp)
                    .height(148.dp)
                    .pointerInput(hourly.size) {
                        detectTapGestures { offset ->
                            if (hourly.isEmpty()) return@detectTapGestures
                            val stepW = size.width / hourly.size.toFloat()
                            val idx = (offset.x / stepW).toInt().coerceIn(0, hourly.size - 1)
                            onSelectHour(idx)
                        }
                    },
            ) {
                if (hourly.isEmpty()) return@Canvas
                val n = hourly.size
                val stepW = size.width / n.toFloat()
                val topPad = 24f
                val bottomPad = 48f
                val chartH = size.height - topPad - bottomPad

                val vals = hourly.map { st ->
                    when (chosenVar) {
                        HourlyGraphVar.CEILING -> (st.ceilingLowFt ?: 10000).toFloat()
                        HourlyGraphVar.WIND -> (st.windKt ?: 0.0).toFloat()
                        HourlyGraphVar.TEMP -> (st.t2mC ?: 0.0).toFloat()
                        HourlyGraphVar.PRECIP -> (st.precipMmh ?: 0.0).toFloat()
                        HourlyGraphVar.VIS -> (st.visEstM ?: 10000).toFloat()
                    }
                }
                val extraVals = hourly.map { st ->
                    when (chosenVar) {
                        HourlyGraphVar.WIND -> (st.gustKt ?: st.windKt ?: 0.0).toFloat()
                        HourlyGraphVar.TEMP -> (st.td2mC ?: st.t2mC ?: 0.0).toFloat()
                        else -> null
                    }
                }
                val allV = vals + extraVals.filterNotNull()
                val vMin = when (chosenVar) {
                    HourlyGraphVar.PRECIP, HourlyGraphVar.WIND, HourlyGraphVar.CEILING, HourlyGraphVar.VIS -> 0f
                    HourlyGraphVar.TEMP -> (allV.minOrNull() ?: 0f) - 2f
                }
                val vMax = when (chosenVar) {
                    HourlyGraphVar.CEILING -> 10500f
                    HourlyGraphVar.VIS -> 10500f
                    HourlyGraphVar.PRECIP -> max(3f, (allV.maxOrNull() ?: 3f) * 1.2f)
                    HourlyGraphVar.WIND -> max(20f, (allV.maxOrNull() ?: 20f) * 1.15f)
                    HourlyGraphVar.TEMP -> max(vMin + 6f, (allV.maxOrNull() ?: 15f) + 2f)
                }
                fun yOf(v: Float): Float {
                    val f = ((v - vMin) / max(0.01f, vMax - vMin)).coerceIn(0f, 1f)
                    return topPad + chartH * (1f - f)
                }

                // Night shading & selected column highlight
                hourly.forEachIndexed { i, st ->
                    val x = i * stepW
                    if (st.isAeroNight) {
                        drawRect(
                            color = Color.Black.copy(alpha = if (dark) 0.25f else 0.06f),
                            topLeft = Offset(x, topPad),
                            size = Size(stepW, chartH),
                        )
                    }
                    if (i == selectedHourIdx) {
                        drawRect(
                            color = primary.copy(alpha = 0.20f),
                            topLeft = Offset(x, 0f),
                            size = Size(stepW, size.height),
                        )
                    }
                    drawLine(gridColor, Offset(x, topPad), Offset(x, topPad + chartH), 0.7f)
                }

                // Secondary series (gusts or Td)
                if (chosenVar == HourlyGraphVar.WIND || chosenVar == HourlyGraphVar.TEMP) {
                    val p2 = Path()
                    var started = false
                    extraVals.forEachIndexed { i, v ->
                        if (v == null) return@forEachIndexed
                        val x = i * stepW + stepW / 2f
                        val y = yOf(v)
                        if (!started) { p2.moveTo(x, y); started = true } else p2.lineTo(x, y)
                    }
                    drawPath(
                        p2,
                        color = if (chosenVar == HourlyGraphVar.WIND) AeroCaution else Color(0xFF16A34A),
                        style = Stroke(width = 2.2f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(6f, 5f))),
                    )
                }

                // Primary series (bars for precip, line for others)
                if (chosenVar == HourlyGraphVar.PRECIP) {
                    vals.forEachIndexed { i, v ->
                        if (v > 0.05f) {
                            val y = yOf(v)
                            drawRect(
                                color = lineColor,
                                topLeft = Offset(i * stepW + stepW * 0.22f, y),
                                size = Size(stepW * 0.56f, topPad + chartH - y),
                            )
                        }
                    }
                } else {
                    val path = Path()
                    vals.forEachIndexed { i, v ->
                        val x = i * stepW + stepW / 2f
                        val y = yOf(v)
                        if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
                    }
                    drawPath(path, color = lineColor, style = Stroke(width = 3.2f, cap = StrokeCap.Round))
                }

                // Value labels every 2 hours + status ribbon + hour labels
                val smallStyle = TextStyle(color = onSurface, fontSize = 9.5.sp, fontFamily = FontFamily.Monospace)
                val mutedStyle = TextStyle(color = onSurface.copy(alpha = 0.72f), fontSize = 9.sp, fontFamily = FontFamily.Monospace)
                val valStyle = TextStyle(color = lineColor, fontSize = 9.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)

                hourly.forEachIndexed { i, st ->
                    val cx = i * stepW + stepW / 2f
                    // Status bar
                    drawRect(
                        color = verdictColor(st.verdict, dark),
                        topLeft = Offset(i * stepW + 2f, topPad + chartH + 4f),
                        size = Size(stepW - 4f, 7f),
                    )
                    if (i % 2 == 0 || i == selectedHourIdx) {
                        val txt = when (chosenVar) {
                            HourlyGraphVar.CEILING -> if (st.ceilingLowFt != null) "${st.ceilingLowFt / 100}" else ">100"
                            HourlyGraphVar.WIND -> "${(st.windKt ?: 0.0).roundToInt()}"
                            HourlyGraphVar.TEMP -> "${(st.t2mC ?: 0.0).roundToInt()}°"
                            HourlyGraphVar.PRECIP -> if ((st.precipMmh ?: 0.0) >= 0.1) fmt1(st.precipMmh) else ""
                            HourlyGraphVar.VIS -> if ((st.visEstM ?: 10000) >= 10000) "10k" else "${(st.visEstM ?: 0) / 1000}k"
                        }
                        if (txt.isNotEmpty()) {
                            val lay = measurer.measure(txt, valStyle)
                            drawText(lay, topLeft = Offset(cx - lay.size.width / 2f, (yOf(vals[i]) - lay.size.height - 3f).coerceAtLeast(1f)))
                        }
                    }
                    val hLay = measurer.measure("${st.validHhmmUtc.take(2)}h", if (i == selectedHourIdx) smallStyle.copy(fontWeight = FontWeight.Bold) else smallStyle)
                    drawText(hLay, topLeft = Offset(cx - hLay.size.width / 2f, topPad + chartH + 15f))
                    if (i == 0 || st.validHhmmUtc == "00:00Z") {
                        val dLay = measurer.measure(st.dayLabel.take(6), mutedStyle)
                        drawText(dLay, topLeft = Offset(cx - dLay.size.width / 2f, topPad + chartH + 29f))
                    }
                }
            }
        }

        Spacer(Modifier.height(8.dp))

        // Variable selector chips (like OutlinedButton row in TheMeteo HourlyForecastCard)
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .horizontalScroll(rememberScrollState()),
            horizontalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            HourlyGraphVar.entries.forEach { v ->
                FilterChip(
                    selected = chosenVar == v,
                    onClick = { chosenVar = v },
                    label = { Text("${v.label} (${v.unit})", fontSize = 11.sp) },
                )
            }
        }
    }
}

/**
 * QFU runway & wind compass drawn purely in Compose Canvas.
 */
@Composable
fun QfuWindCompassCanvas(
    runways: List<RunwayInfo>,
    runwayWind: RunwayWindInfo?,
    windKt: Double?,
    maxWindLimit: Double,
    dark: Boolean,
    modifier: Modifier = Modifier.size(210.dp),
) {
    val measurer = rememberTextMeasurer()
    val fg = MaterialTheme.colorScheme.onSecondaryContainer
    val grid = fg.copy(alpha = 0.25f)
    val accent = MaterialTheme.colorScheme.primary
    val nogo = if (dark) Color(0xFFF87171) else AeroNoGo
    val go = if (dark) Color(0xFF4ADE80) else AeroGo

    Canvas(modifier = modifier) {
        val cx = size.width / 2f
        val cy = size.height / 2f
        val r = min(cx, cy) - 24f

        drawCircle(color = grid, radius = r, center = Offset(cx, cy), style = Stroke(width = 2f))

        val labelStyle = TextStyle(color = fg, fontSize = 11.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
        listOf("N" to Offset(0f, -r - 13f), "S" to Offset(0f, r + 13f), "E" to Offset(r + 13f, 0f), "O" to Offset(-r - 13f, 0f)).forEach { (txt, off) ->
            val l = measurer.measure(txt, labelStyle)
            drawText(l, topLeft = Offset(cx + off.x - l.size.width / 2f, cy + off.y - l.size.height / 2f))
        }

        for (deg in 0 until 360 step 30) {
            val a = ((deg - 90) * PI / 180.0)
            drawLine(
                color = grid,
                start = Offset(cx + (cos(a) * (r - 6f)).toFloat(), cy + (sin(a) * (r - 6f)).toFloat()),
                end = Offset(cx + (cos(a) * r).toFloat(), cy + (sin(a) * r).toFloat()),
                strokeWidth = 1.5f,
            )
        }

        val drawn = mutableSetOf<String>()
        runways.forEach { rwy ->
            val hdg = rwy.leHdgTrue ?: return@forEach
            val key = "${rwy.leIdent}/${rwy.heIdent}"
            if (!drawn.add(key)) return@forEach
            rotate(degrees = (hdg - 90.0).toFloat(), pivot = Offset(cx, cy)) {
                val len = r * 1.48f
                val w = 15f
                drawRect(
                    color = if (rwy.isGrass) go.copy(alpha = 0.35f) else fg.copy(alpha = 0.35f),
                    topLeft = Offset(cx - len / 2f, cy - w / 2f),
                    size = Size(len, w),
                )
                drawRect(
                    color = if (rwy.isGrass) go else fg,
                    topLeft = Offset(cx - len / 2f, cy - w / 2f),
                    size = Size(len, w),
                    style = Stroke(width = 1.3f),
                )
                drawLine(
                    color = Color.White,
                    start = Offset(cx - len / 2f + 8f, cy),
                    end = Offset(cx + len / 2f - 8f, cy),
                    strokeWidth = 1.6f,
                    pathEffect = PathEffect.dashPathEffect(floatArrayOf(7f, 6f)),
                )
            }
        }

        val wDir = runwayWind?.windDirTrue
        if (wDir != null && windKt != null) {
            val a = ((wDir - 90.0) * PI / 180.0)
            val start = Offset(cx + (cos(a) * (r - 4f)).toFloat(), cy + (sin(a) * (r - 4f)).toFloat())
            val end = Offset(cx + (cos(a) * 18f).toFloat(), cy + (sin(a) * 18f).toFloat())
            val col = if (windKt > maxWindLimit) nogo else accent
            drawLine(col, start, end, strokeWidth = 5f, cap = StrokeCap.Round)
            val ha = a + PI
            val headLen = 13f
            val path = Path().apply {
                moveTo(end.x, end.y)
                lineTo(end.x - (cos(ha - 0.45) * headLen).toFloat(), end.y - (sin(ha - 0.45) * headLen).toFloat())
                lineTo(end.x - (cos(ha + 0.45) * headLen).toFloat(), end.y - (sin(ha + 0.45) * headLen).toFloat())
                close()
            }
            drawPath(path, col)
        }
    }
}

/**
 * Compact sun arc inspired by TheMeteo Sun card.
 */
@Composable
fun SunArcIndicator(ephemeris: EphemerisInfo, modifier: Modifier = Modifier.fillMaxWidth().height(72.dp)) {
    val measurer = rememberTextMeasurer()
    val fg = MaterialTheme.colorScheme.onSecondaryContainer
    val primary = MaterialTheme.colorScheme.primary
    val sunColor = Color(0xFFF59E0B)

    Canvas(modifier = modifier) {
        val padX = 24f
        val baseY = size.height - 20f
        val arcW = size.width - padX * 2f
        val arcH = size.height - 32f

        // Horizon
        drawLine(fg.copy(alpha = 0.25f), Offset(padX - 6f, baseY), Offset(size.width - padX + 6f, baseY), 1.5f)

        // Sine solar arc
        val path = Path()
        for (i in 0..40) {
            val f = i / 40f
            val x = padX + f * arcW
            val y = baseY - sin(f * PI).toFloat() * arcH
            if (i == 0) path.moveTo(x, y) else path.lineTo(x, y)
        }
        drawPath(path, color = primary.copy(alpha = 0.55f), style = Stroke(width = 2.5f))

        // Sun dot based on current elevation (normalized roughly -15..45 deg)
        val elFrac = ((ephemeris.sunElevationDeg + 10.0) / 55.0).coerceIn(0.05, 0.95)
        if (!ephemeris.isAeroNight) {
            val sx = padX + (elFrac * arcW).toFloat()
            val sy = baseY - sin(elFrac * PI).toFloat() * arcH
            drawCircle(sunColor.copy(alpha = 0.28f), radius = 12f, center = Offset(sx, sy))
            drawCircle(sunColor, radius = 6f, center = Offset(sx, sy))
        }

        val st = TextStyle(color = fg.copy(alpha = 0.8f), fontSize = 9.5.sp, fontFamily = FontFamily.Monospace)
        val l1 = measurer.measure("LS-30 ${ephemeris.aeroDayStartUtc}", st)
        val l2 = measurer.measure("CS+30 ${ephemeris.aeroNightStartUtc}", st)
        drawText(l1, topLeft = Offset(padX, baseY + 4f))
        drawText(l2, topLeft = Offset(size.width - padX - l2.size.width, baseY + 4f))
    }
}

/**
 * Full 48h vertical meteogram (cloud cover, ceiling bracket, icing, iso 0°C, limit, precip).
 */
@Composable
fun Meteogram48hCanvas(
    briefing: AirportBriefingResponse,
    selectedHourIdx: Int,
    dark: Boolean,
    onSelectHour: (Int) -> Unit,
) {
    val measurer = rememberTextMeasurer()
    var hoveredIdx by remember { mutableStateOf<Int?>(null) }
    val fg = MaterialTheme.colorScheme.onSecondaryContainer
    val grid = fg.copy(alpha = 0.2f)
    val accent = MaterialTheme.colorScheme.primary
    val hourly = briefing.hourly
    val profs = briefing.profilesDiag

    Column(modifier = Modifier.fillMaxWidth()) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(250.dp)
                .clip(RoundedCornerShape(14.dp))
                .background(if (dark) Color(0xFF0E1117) else Color(0xFFF1F5F9))
                .pointerInput(hourly.size) {
                    detectTapGestures { off ->
                        if (hourly.isEmpty()) return@detectTapGestures
                        val padL = 62f
                        val padR = 12f
                        val pw = (size.width - padL - padR).coerceAtLeast(1f)
                        val idx = (((off.x - padL) / pw) * (hourly.size - 1)).roundToInt().coerceIn(0, hourly.size - 1)
                        hoveredIdx = idx
                        onSelectHour(idx)
                    }
                },
        ) {
            if (hourly.isEmpty()) return@Canvas
            val n = hourly.size
            val padL = 62f
            val padR = 12f
            val padT = 14f
            val padB = 42f
            val pw = (size.width - padL - padR).coerceAtLeast(1f)
            val ph = (size.height - padT - padB).coerceAtLeast(1f)
            val maxAltFt = 12000f
            fun xOf(i: Int) = padL + (i.toFloat() / max(1, n - 1)) * pw
            fun yOf(ft: Float) = padT + ph * (1f - (ft.coerceIn(0f, maxAltFt) / maxAltFt))
            val bw = max(4f, pw / n + 1f)

            // Night bands
            hourly.forEachIndexed { i, st ->
                if (st.isAeroNight) {
                    drawRect(Color.Black.copy(alpha = if (dark) 0.28f else 0.06f), Offset(xOf(i) - bw / 2f, padT), Size(bw, ph))
                }
            }

            // Cloud heatmap from 15 profile levels
            hourly.forEachIndexed { i, _ ->
                val lvs = profs.getOrNull(i)?.levels ?: emptyList()
                lvs.forEachIndexed { li, lv ->
                    val cc = lv.ccPct ?: return@forEachIndexed
                    if (cc < 10) return@forEachIndexed
                    val low = if (li == 0) 0f else (lvs[li - 1].altAglFt + lv.altAglFt) / 2f
                    val high = if (li == lvs.lastIndex) maxAltFt else (lv.altAglFt + lvs[li + 1].altAglFt) / 2f
                    val alpha = min(0.85f, (cc / 100f) * 0.85f)
                    val col = if (dark) Color(0xFF94A3B8).copy(alpha = alpha * 0.72f) else Color(0xFF475569).copy(alpha = alpha)
                    drawRect(col, Offset(xOf(i) - bw / 2f, yOf(high)), Size(bw, max(2f, yOf(low) - yOf(high))))
                }
            }

            // Ceiling brackets
            hourly.forEachIndexed { i, st ->
                val hi = st.ceilingHighFt ?: return@forEachIndexed
                val lo = st.ceilingLowFt ?: 0
                drawRect(Color(0xFFF59E0B).copy(alpha = 0.40f), Offset(xOf(i) - bw / 2f, yOf(hi.toFloat())), Size(bw, max(2f, yOf(lo.toFloat()) - yOf(hi.toFloat()))))
                drawLine(Color(0xFFD97706), Offset(xOf(i) - bw / 2f, yOf(hi.toFloat())), Offset(xOf(i) + bw / 2f, yOf(hi.toFloat())), 2f)
            }

            // Icing
            hourly.forEachIndexed { i, st ->
                if (st.icingSev >= 1 && st.icingBaseFt != null && st.icingTopFt != null) {
                    drawRect(
                        Color(0xFF38BDF8).copy(alpha = 0.36f),
                        Offset(xOf(i) - bw / 2f, yOf(st.icingTopFt.toFloat())),
                        Size(bw, max(3f, yOf(st.icingBaseFt.toFloat()) - yOf(st.icingTopFt.toFloat()))),
                    )
                }
            }

            // Iso 0°C AGL
            val orogFt = briefing.model.modelOrogFt ?: 0
            val isoPath = Path()
            var started = false
            hourly.forEachIndexed { i, st ->
                val iso = st.iso0Ft
                if (iso == null) { started = false; return@forEachIndexed }
                val agl = max(0, iso - orogFt).toFloat()
                if (!started) { isoPath.moveTo(xOf(i), yOf(agl)); started = true } else isoPath.lineTo(xOf(i), yOf(agl))
            }
            drawPath(isoPath, Color(0xFF0EA5E9), style = Stroke(width = 2.4f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(6f, 4f))))

            // Ceiling limit line
            val limC = briefing.limits.minCeilingFt.toFloat()
            if (limC <= maxAltFt) {
                drawLine(Color(0xFFEF4444), Offset(padL, yOf(limC)), Offset(size.width - padR, yOf(limC)), 1.5f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(4f, 4f)))
            }

            // Altitude grid & labels
            val stLabel = TextStyle(color = fg, fontSize = 9.5.sp, fontFamily = FontFamily.Monospace)
            for (ft in 0..12000 step 3000) {
                val y = yOf(ft.toFloat())
                drawLine(grid, Offset(padL, y), Offset(size.width - padR, y), 0.7f)
                val l = measurer.measure("${ft} ft", stLabel)
                drawText(l, topLeft = Offset((padL - l.size.width - 5f).coerceAtLeast(2f), y - l.size.height / 2f))
            }

            // Time labels & precip bars
            val xStep = if (size.width < 520f) 6 else 4
            hourly.forEachIndexed { i, st ->
                val pm = st.precipMmh ?: 0.0
                if (pm > 0.05) {
                    val bh = min(14f, (pm * 3.0).toFloat())
                    drawRect(Color(0xFF3B82F6), Offset(xOf(i) - 2f, padT + ph + 16f - bh), Size(4f, bh))
                }
                if (i % xStep == 0 || i == n - 1) {
                    val tl = measurer.measure("${st.validHhmmUtc.take(2)}Z", stLabel)
                    drawText(tl, topLeft = Offset(xOf(i) - tl.size.width / 2f, size.height - tl.size.height - 4f))
                }
            }

            // Selected cursor
            val sx = xOf(selectedHourIdx.coerceIn(0, n - 1))
            drawLine(accent, Offset(sx, padT), Offset(sx, padT + ph), 2.5f)
        }

        val infoStep = hourly.getOrNull(hoveredIdx ?: selectedHourIdx)
        if (infoStep != null) {
            Spacer(Modifier.height(6.dp))
            Text(
                text = "${infoStep.dayLabel} ${infoStep.validHhmmUtc} (${verdictLabelFr(infoStep.verdict)}) · Plafond ${fmtCeilBracket(infoStep)} · Visi ${fmtVis(infoStep.visEstM)} · Vent ${fmtDir(infoStep.windDirTrue)}/${(infoStep.windKt ?: 0.0).roundToInt()}kt",
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
                color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.85f),
            )
        }
    }
}

/**
 * Interactive GRAMET vertical cross-section canvas for outbound/return legs.
 */
@Composable
fun GrametCrossSectionCanvas(
    leg: RouteLeg,
    dark: Boolean,
) {
    val pts = leg.points
    if (pts.isEmpty()) return
    val measurer = rememberTextMeasurer()
    var selPtIdx by remember(leg) { mutableStateOf<Int?>(null) }
    val fg = if (dark) Color(0xFFE2E8F0) else Color(0xFF0F172A)
    val grid = fg.copy(alpha = 0.18f)

    Column(modifier = Modifier.fillMaxWidth()) {
        Canvas(
            modifier = Modifier
                .fillMaxWidth()
                .height(275.dp)
                .clip(RoundedCornerShape(14.dp))
                .background(if (dark) Color(0xFF0D1117) else Color(0xFFE0F2FE))
                .pointerInput(pts.size) {
                    detectTapGestures { off ->
                        val padL = 62f
                        val padR = 16f
                        val pw = (size.width - padL - padR).coerceAtLeast(1f)
                        val idx = (((off.x - padL) / pw) * (pts.size - 1)).roundToInt().coerceIn(0, pts.size - 1)
                        selPtIdx = idx
                    }
                },
        ) {
            val n = pts.size
            val padL = 62f
            val padR = 16f
            val padT = 18f
            val padB = 42f
            val pw = (size.width - padL - padR).coerceAtLeast(1f)
            val ph = (size.height - padT - padB).coerceAtLeast(1f)
            val maxAltFt = max(12000f, max((leg.cruiseAltFt + 3000).toFloat(), (leg.maxTerrainFt + 4000).toFloat()))
            fun xOf(i: Int) = padL + (i.toFloat() / max(1, n - 1)) * pw
            fun yOf(ft: Float) = padT + ph * (1f - (ft.coerceIn(0f, maxAltFt) / maxAltFt))
            val bw = max(5f, pw / n + 1f)

            // Night shade
            pts.forEachIndexed { i, p ->
                if (p.isAeroNight) {
                    drawRect(Color(0xFF0F172A).copy(alpha = 0.24f), Offset(xOf(i) - bw / 2f, padT), Size(bw, ph))
                }
            }

            // Clouds, icing, ceiling AMSL
            pts.forEachIndexed { i, p ->
                val lvs = p.levels
                lvs.forEachIndexed { li, lv ->
                    val cc = lv.ccPct ?: return@forEachIndexed
                    if (cc < 12) return@forEachIndexed
                    val low = if (li == 0) p.orogFt.toFloat() else (lvs[li - 1].altAmslFt + lv.altAmslFt) / 2f
                    val high = if (li == lvs.lastIndex) min(maxAltFt, lv.altAmslFt + 2500f) else (lv.altAmslFt + lvs[li + 1].altAmslFt) / 2f
                    val a = min(0.88f, (cc / 100f) * 0.85f)
                    val col = if (dark) Color(0xFFCBD5E1).copy(alpha = a * 0.65f) else Color(0xFF334155).copy(alpha = a)
                    drawRect(col, Offset(xOf(i) - bw / 2f, yOf(high)), Size(bw, max(2f, yOf(low) - yOf(high))))
                }
                if (p.icingSev >= 1 && p.icingBaseAmslFt != null && p.icingTopAmslFt != null) {
                    drawRect(Color(0xFF38BDF8).copy(alpha = 0.42f), Offset(xOf(i) - bw / 2f, yOf(p.icingTopAmslFt.toFloat())), Size(bw, max(3f, yOf(p.icingBaseAmslFt.toFloat()) - yOf(p.icingTopAmslFt.toFloat()))))
                }
                if (p.ceilingHighAmslFt != null) {
                    drawRect(Color(0xFFF59E0B).copy(alpha = 0.36f), Offset(xOf(i) - bw / 2f, yOf(p.ceilingHighAmslFt.toFloat())), Size(bw, max(2f, yOf((p.ceilingLowAmslFt ?: p.orogFt).toFloat()) - yOf(p.ceilingHighAmslFt.toFloat()))))
                }
            }

            // Terrain relief polygon
            val terrainPath = Path().apply {
                moveTo(xOf(0), yOf(0f))
                pts.forEachIndexed { i, p -> lineTo(xOf(i), yOf(p.orogFt.toFloat())) }
                lineTo(xOf(n - 1), yOf(0f))
                close()
            }
            drawPath(terrainPath, if (dark) Color(0xFF3A2922) else Color(0xFF785A3D))

            // Iso 0°C line
            val isoPath = Path()
            var started = false
            pts.forEachIndexed { i, p ->
                val iso = p.iso0Ft ?: run { started = false; return@forEachIndexed }
                if (!started) { isoPath.moveTo(xOf(i), yOf(iso.toFloat())); started = true } else isoPath.lineTo(xOf(i), yOf(iso.toFloat()))
            }
            drawPath(isoPath, Color(0xFF0EA5E9), style = Stroke(width = 2.4f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(6f, 4f))))

            // Cruise altitude line
            val cy = yOf(leg.cruiseAltFt.toFloat())
            drawLine(Color(0xFF22C55E), Offset(padL, cy), Offset(size.width - padR, cy), 2.8f)
            val crLay = measurer.measure("Croisière ${leg.cruiseAltFt} ft", TextStyle(color = if (dark) Color(0xFF4ADE80) else Color(0xFF14532D), fontSize = 10.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace))
            drawText(crLay, topLeft = Offset(padL + 6f, (cy - crLay.size.height - 3f).coerceAtLeast(padT)))

            // Cruise wind vectors
            val wStep = if (size.width < 520f) 6 else 4
            val wStyle = TextStyle(color = fg, fontSize = 8.5.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace)
            for (i in 0 until n step wStep) {
                val p = pts[i]
                val wd = p.cruiseWindDir ?: continue
                val wk = p.cruiseWindKt ?: continue
                val cx = xOf(i)
                val ang = ((wd - 90.0) * PI / 180.0) + PI
                drawLine(fg, Offset(cx, cy), Offset(cx + (cos(ang) * 14f).toFloat(), cy + (sin(ang) * 14f).toFloat()), 1.8f)
                val wl = measurer.measure("${wk.roundToInt()}kt", wStyle)
                drawText(wl, topLeft = Offset(cx - wl.size.width / 2f, cy + 4f))
            }

            // Grid & axis labels
            val axStyle = TextStyle(color = fg, fontSize = 9.5.sp, fontFamily = FontFamily.Monospace)
            val altStep = if (maxAltFt > 14000f) 4000 else 2000
            var ft = 0
            while (ft <= maxAltFt.toInt()) {
                val y = yOf(ft.toFloat())
                drawLine(grid, Offset(padL, y), Offset(size.width - padR, y), 0.7f)
                val l = measurer.measure("${ft} ft", axStyle)
                drawText(l, topLeft = Offset((padL - l.size.width - 5f).coerceAtLeast(2f), y - l.size.height / 2f))
                ft += altStep
            }

            val xStep = if (size.width < 520f) 8 else 4
            pts.forEachIndexed { i, p ->
                drawRect(verdictColor(p.verdict, dark), Offset(xOf(i) - bw / 2f, padT + ph + 3f), Size(bw, 6f))
                if (i % xStep == 0 || i == n - 1) {
                    val dl = measurer.measure("${p.distNm.roundToInt()} NM", axStyle)
                    val hl = measurer.measure(p.validHhmmUtc, axStyle.copy(color = fg.copy(alpha = 0.72f), fontSize = 8.5.sp))
                    drawText(dl, topLeft = Offset(xOf(i) - dl.size.width / 2f, padT + ph + 12f))
                    drawText(hl, topLeft = Offset(xOf(i) - hl.size.width / 2f, padT + ph + 24f))
                }
            }

            selPtIdx?.let { si ->
                val sx = xOf(si.coerceIn(0, n - 1))
                drawLine(Color(0xFFE11D48), Offset(sx, padT), Offset(sx, padT + ph), 2f)
            }
        }

        val p: RoutePoint? = pts.getOrNull(selPtIdx ?: -1)
        if (p != null) {
            Spacer(Modifier.height(6.dp))
            Text(
                text = "${p.distNm} NM (${p.validHhmmUtc}) · Relief ${p.orogFt} ft · QNH ${fmt1(p.qnhHpa)} · Vent cr. ${fmtDir(p.cruiseWindDir)}/${(p.cruiseWindKt ?: 0.0).roundToInt()}kt (GS ${p.gsKt}kt) · Iso 0° ${p.iso0Ft ?: "Sol"} ft",
                fontSize = 11.sp,
                fontFamily = FontFamily.Monospace,
                color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.85f),
            )
        } else {
            Spacer(Modifier.height(4.dp))
            Text(
                text = "Touchez un point de la coupe pour lire le détail météo.",
                fontSize = 10.5.sp,
                color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.65f),
            )
        }
    }
}

/**
 * Vertical sounding canvas (simplified emagram: T, Td, clouds, icing, inversions, Iso 0°C, BLH, winds).
 */
@Composable
fun VerticalSoundingCanvas(
    diag: ProfileDiag,
    step: HourlyAeroStep,
    dark: Boolean,
) {
    val lvs = diag.levels
    if (lvs.isEmpty()) return
    val measurer = rememberTextMeasurer()
    val fg = MaterialTheme.colorScheme.onSecondaryContainer
    val grid = fg.copy(alpha = 0.18f)

    Canvas(
        modifier = Modifier
            .fillMaxWidth()
            .height(290.dp)
            .clip(RoundedCornerShape(14.dp))
            .background(if (dark) Color(0xFF0E1117) else Color(0xFFF8FAFC)),
    ) {
        val padL = 62f
        val padR = if (size.width < 460f) 66f else 84f
        val padT = 16f
        val padB = 30f
        val pw = (size.width - padL - padR).coerceAtLeast(1f)
        val ph = (size.height - padT - padB).coerceAtLeast(1f)
        val maxAltFt = max(12000f, (lvs.maxOfOrNull { it.altAglFt } ?: 12000).toFloat())

        val temps = buildList {
            lvs.forEach { l -> l.tC?.let(::add); l.tdC?.let(::add) }
        }
        val minT = ((min(-15.0, temps.minOrNull() ?: -15.0) - 2.0) / 5.0).toInt() * 5f
        val maxT = ((max(20.0, temps.maxOrNull() ?: 20.0) + 2.0) / 5.0).toInt() * 5f
        fun xOf(t: Float) = padL + ((t - minT) / max(10f, maxT - minT)) * pw
        fun yOf(ft: Float) = padT + ph * (1f - (ft.coerceIn(0f, maxAltFt) / maxAltFt))

        // Inversion bands
        diag.inversions.forEach { iv ->
            drawRect(
                Color(0xFFF97316).copy(alpha = 0.22f),
                Offset(padL, yOf(iv.topAglFt.toFloat())),
                Size(pw, max(3f, yOf(iv.baseAglFt.toFloat()) - yOf(iv.topAglFt.toFloat()))),
            )
        }

        // Cloud cover bars
        lvs.forEach { lv ->
            val cc = lv.ccPct ?: return@forEach
            if (cc < 8) return@forEach
            val y = yOf(lv.altAglFt.toFloat())
            val col = if (lv.icingLevelSev >= 1) Color(0xFF38BDF8).copy(alpha = 0.34f) else Color(0xFF64748B).copy(alpha = 0.24f)
            drawRect(col, Offset(padL, y - 5f), Size((cc / 100f) * pw * 0.45f, 10f))
        }

        // Grid
        val lblStyle = TextStyle(color = fg, fontSize = 9.5.sp, fontFamily = FontFamily.Monospace)
        val altStep = if (maxAltFt > 15000f) 4000 else 2000
        var ft = 0
        while (ft <= maxAltFt.toInt()) {
            val y = yOf(ft.toFloat())
            drawLine(grid, Offset(padL, y), Offset(padL + pw, y), 0.7f)
            val l = measurer.measure("${ft} ft", lblStyle)
            drawText(l, topLeft = Offset((padL - l.size.width - 5f).coerceAtLeast(2f), y - l.size.height / 2f))
            ft += altStep
        }
        var t = minT.toInt()
        while (t <= maxT.toInt()) {
            val x = xOf(t.toFloat())
            drawLine(grid, Offset(x, padT), Offset(x, padT + ph), 0.7f)
            val l = measurer.measure("${t}°", lblStyle)
            drawText(l, topLeft = Offset(x - l.size.width / 2f, padT + ph + 6f))
            t += 10
        }

        // 0°C line
        if (0f in minT..maxT) {
            drawLine(Color(0xFF0EA5E9), Offset(xOf(0f), padT), Offset(xOf(0f), padT + ph), 2f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(5f, 4f)))
        }

        // BLH line
        step.blhFt?.let { blh ->
            if (blh <= maxAltFt) {
                val y = yOf(blh.toFloat())
                drawLine(Color(0xFFA855F7), Offset(padL, y), Offset(padL + pw, y), 1.5f, pathEffect = PathEffect.dashPathEffect(floatArrayOf(4f, 4f)))
                val l = measurer.measure("BLH $blh", TextStyle(color = Color(0xFFA855F7), fontSize = 9.sp, fontWeight = FontWeight.Bold, fontFamily = FontFamily.Monospace))
                drawText(l, topLeft = Offset(padL + pw - l.size.width - 4f, (y - l.size.height - 2f).coerceAtLeast(padT)))
            }
        }

        // Td(z) green & T(z) red
        val tdPath = Path()
        val tPath = Path()
        var tdStart = false
        var tStart = false
        lvs.forEach { lv ->
            lv.tdC?.let { td ->
                val p = Offset(xOf(td.toFloat()), yOf(lv.altAglFt.toFloat()))
                if (!tdStart) { tdPath.moveTo(p.x, p.y); tdStart = true } else tdPath.lineTo(p.x, p.y)
            }
            lv.tC?.let { tc ->
                val p = Offset(xOf(tc.toFloat()), yOf(lv.altAglFt.toFloat()))
                if (!tStart) { tPath.moveTo(p.x, p.y); tStart = true } else tPath.lineTo(p.x, p.y)
            }
        }
        drawPath(tdPath, Color(0xFF16A34A), style = Stroke(width = 2.6f))
        drawPath(tPath, Color(0xFFDC2626), style = Stroke(width = 3f))

        // Right-margin wind column (de-overlapped vertically)
        val wStyle = TextStyle(color = fg, fontSize = 8.5.sp, fontFamily = FontFamily.Monospace)
        var lastLabelY = Float.POSITIVE_INFINITY
        lvs.forEachIndexed { idx, lv ->
            val wk = lv.windKt ?: return@forEachIndexed
            val y = yOf(lv.altAglFt.toFloat())
            val isEdge = idx == 0 || idx == lvs.lastIndex
            if (!isEdge && kotlin.math.abs(lastLabelY - y) < 16f) return@forEachIndexed
            lastLabelY = y
            val l = measurer.measure("${fmtDir(lv.windDirMag)} ${wk.roundToInt()}kt", wStyle)
            drawText(l, topLeft = Offset(padL + pw + 5f, y - l.size.height / 2f))
        }
    }
}

/**
 * BEA/CAA carburetor icing diagram (T vs Td) with 48h trajectory + current hour + observed METAR dot.
 */
@Composable
fun CarbIcingDiagramCanvas(
    briefing: AirportBriefingResponse,
    selectedHourIdx: Int,
    dark: Boolean,
) {
    val measurer = rememberTextMeasurer()
    val fg = MaterialTheme.colorScheme.onSecondaryContainer
    val grid = fg.copy(alpha = 0.18f)

    Canvas(
        modifier = Modifier
            .fillMaxWidth()
            .height(235.dp)
            .clip(RoundedCornerShape(14.dp))
            .background(if (dark) Color(0xFF0E1117) else Color(0xFFF8FAFC)),
    ) {
        val padL = 44f
        val padR = 14f
        val padT = 14f
        val padB = 28f
        val pw = (size.width - padL - padR).coerceAtLeast(1f)
        val ph = (size.height - padT - padB).coerceAtLeast(1f)
        val minT = -12f; val maxT = 32f
        val minTd = -18f; val maxTd = 26f
        fun xOf(t: Float) = padL + ((t - minT) / (maxT - minT)) * pw
        fun yOf(td: Float) = padT + ph * (1f - (td - minTd) / (maxTd - minTd))

        fun drawBand(t0: Float, t1: Float, spread: Float, col: Color) {
            val p = Path().apply {
                moveTo(xOf(t0), yOf(max(minTd, t0)))
                lineTo(xOf(t1), yOf(min(maxTd, t1)))
                lineTo(xOf(t1), yOf(max(minTd, t1 - spread)))
                lineTo(xOf(t0), yOf(max(minTd, t0 - spread)))
                close()
            }
            drawPath(p, col)
        }
        drawBand(-5f, 30f, 14f, Color(0xFFFACC15).copy(alpha = 0.22f))
        drawBand(-8f, 26f, 6.5f, Color(0xFFF97316).copy(alpha = 0.30f))
        drawBand(-5f, 22f, 3.0f, Color(0xFFEF4444).copy(alpha = 0.36f))

        val lbl = TextStyle(color = fg, fontSize = 9.sp, fontFamily = FontFamily.Monospace)
        for (t in -10..30 step 10) {
            drawLine(grid, Offset(xOf(t.toFloat()), padT), Offset(xOf(t.toFloat()), padT + ph), 0.7f)
            val l = measurer.measure("${t}°", lbl)
            drawText(l, topLeft = Offset(xOf(t.toFloat()) - l.size.width / 2f, padT + ph + 5f))
        }
        for (td in -15..25 step 10) {
            drawLine(grid, Offset(padL, yOf(td.toFloat())), Offset(padL + pw, yOf(td.toFloat())), 0.7f)
            val l = measurer.measure("${td}°", lbl)
            drawText(l, topLeft = Offset((padL - l.size.width - 4f).coerceAtLeast(2f), yOf(td.toFloat()) - l.size.height / 2f))
        }

        // 48h curve
        val path = Path()
        var started = false
        briefing.hourly.forEach { st ->
            val t = st.t2mC?.toFloat() ?: return@forEach
            val td = st.td2mC?.toFloat() ?: return@forEach
            val p = Offset(xOf(t.coerceIn(minT, maxT)), yOf(td.coerceIn(minTd, maxTd)))
            if (!started) { path.moveTo(p.x, p.y); started = true } else path.lineTo(p.x, p.y)
        }
        drawPath(path, Color(0xFF3B82F6), style = Stroke(width = 2.2f))

        // Selected hour dot (orange)
        briefing.hourly.getOrNull(selectedHourIdx)?.let { cur ->
            val t = cur.t2mC?.toFloat() ?: return@let
            val td = cur.td2mC?.toFloat() ?: return@let
            val pt = Offset(xOf(t.coerceIn(minT, maxT)), yOf(td.coerceIn(minTd, maxTd)))
            drawCircle(Color(0xFF0F172A), radius = 8f, center = pt)
            drawCircle(Color(0xFFF59E0B), radius = 6f, center = pt)
        }

        // Observed METAR dot (blue)
        briefing.live.metar?.let { m ->
            val t = m.tempC?.toFloat() ?: return@let
            val td = m.dewpC?.toFloat() ?: return@let
            val pt = Offset(xOf(t.coerceIn(minT, maxT)), yOf(td.coerceIn(minTd, maxTd)))
            drawCircle(Color.White, radius = 8f, center = pt)
            drawCircle(Color(0xFF1D4ED8), radius = 6f, center = pt)
        }
    }
}

@Composable
fun ChartLegendSwatch(color: Color, label: String) {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
        Box(modifier = Modifier.size(width = 11.dp, height = 7.dp).background(color, RoundedCornerShape(2.dp)))
        Text(label, fontSize = 10.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.78f))
    }
}

@Composable
fun StatusPill(status: String, dark: Boolean, labelOverride: String? = null) {
    val col = verdictColor(status, dark)
    val bg = col.copy(alpha = if (dark) 0.22f else 0.14f)
    Box(
        modifier = Modifier
            .background(bg, RoundedCornerShape(8.dp))
            .border(1.dp, col.copy(alpha = 0.55f), RoundedCornerShape(8.dp))
            .padding(horizontal = 8.dp, vertical = 3.dp),
    ) {
        Text(
            text = labelOverride ?: verdictLabelFr(status),
            color = col,
            fontSize = 10.5.sp,
            fontWeight = FontWeight.Bold,
            maxLines = 1,
        )
    }
}
