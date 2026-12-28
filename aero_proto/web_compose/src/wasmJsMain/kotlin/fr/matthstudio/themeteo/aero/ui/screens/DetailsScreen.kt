package fr.matthstudio.themeteo.aero.ui.screens

import fr.matthstudio.themeteo.aero.ui.components.AeroIcons
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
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
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shadow
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import fr.matthstudio.themeteo.aero.data.AirportBriefingResponse
import fr.matthstudio.themeteo.aero.data.FeedStatusItem
import fr.matthstudio.themeteo.aero.theme.AeroCaution
import fr.matthstudio.themeteo.aero.theme.AeroGo
import fr.matthstudio.themeteo.aero.theme.AeroNoGo
import fr.matthstudio.themeteo.aero.theme.BentoCard
import fr.matthstudio.themeteo.aero.theme.ModelBadge
import fr.matthstudio.themeteo.aero.theme.O1Badge
import fr.matthstudio.themeteo.aero.theme.OfficialBadge
import fr.matthstudio.themeteo.aero.theme.verdictColor
import fr.matthstudio.themeteo.aero.theme.verdictContainer
import fr.matthstudio.themeteo.aero.ui.components.CarbIcingDiagramCanvas
import fr.matthstudio.themeteo.aero.ui.components.ChartLegendSwatch
import fr.matthstudio.themeteo.aero.ui.components.Meteogram48hCanvas
import fr.matthstudio.themeteo.aero.ui.components.StatusPill
import fr.matthstudio.themeteo.aero.ui.components.VerticalSoundingCanvas
import fr.matthstudio.themeteo.aero.util.fmt1
import fr.matthstudio.themeteo.aero.util.fmt2
import fr.matthstudio.themeteo.aero.util.fmtAge
import fr.matthstudio.themeteo.aero.util.fmtCeilBracket
import fr.matthstudio.themeteo.aero.util.fmtDir
import fr.matthstudio.themeteo.aero.util.fmtSignedInt
import fr.matthstudio.themeteo.aero.util.fmtVis
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.contentOrNull
import kotlin.math.roundToInt

enum class DetailSection(val id: String, val label: String) {
    ALL("all", "Tout"),
    CMP("cmp", "Modèle vs METAR"),
    SOUNDING("sounding", "Sondage"),
    NUAGES("nuages", "Nuages"),
    CARBU("carbu", "Carbu & Pistes"),
    TABLE("table", "Tableau 48 h"),
    TECH("tech", "Technique & SERA"),
}

private fun primText(p: JsonPrimitive?): String = p?.contentOrNull?.takeIf { it.isNotBlank() } ?: "—"

@Composable
fun DetailsScreen(
    briefing: AirportBriefingResponse,
    selectedHourIdx: Int,
    initialSectionId: String?,
    dark: Boolean,
    onSelectHour: (Int) -> Unit,
) {
    var section by remember(initialSectionId) {
        mutableStateOf(DetailSection.entries.firstOrNull { it.id == initialSectionId } ?: DetailSection.ALL)
    }
    var hourMenuOpen by remember { mutableStateOf(false) }
    var tableFilter by remember { mutableStateOf("all") }

    val step = briefing.hourly.getOrNull(selectedHourIdx) ?: briefing.hourly.firstOrNull()
    val diag = briefing.profilesDiag.getOrNull(selectedHourIdx)
    val heroShadow = Shadow(color = Color.Black.copy(alpha = 0.30f), offset = Offset(0f, 2f), blurRadius = 8f)
    val heroStyle = TextStyle(color = Color.White, shadow = heroShadow)

    fun show(target: DetailSection) = section == DetailSection.ALL || section == target

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 16.dp, vertical = 14.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        // Header (mirrors DayGraphsActivity)
        Column(modifier = Modifier.fillMaxWidth(), horizontalAlignment = Alignment.CenterHorizontally) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Icon(AeroIcons.Analytics, null, tint = Color.White, modifier = Modifier.size(22.dp))
                Text(
                    "Analyse détaillée · ${briefing.airport.ident}",
                    style = heroStyle.copy(fontSize = 22.sp, fontWeight = FontWeight.Bold),
                )
            }
            Text(
                briefing.airport.name,
                style = heroStyle.copy(fontSize = 12.5.sp, color = Color.White.copy(alpha = 0.88f)),
            )
        }

        // Synchronized hour bar + section filter chips
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                if (step != null) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Row(
                            modifier = Modifier.weight(1f),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(2.dp),
                        ) {
                            IconButton(
                                onClick = { if (selectedHourIdx > 0) onSelectHour(selectedHourIdx - 1) },
                                enabled = selectedHourIdx > 0,
                                modifier = Modifier.size(30.dp),
                            ) { Icon(AeroIcons.ChevronLeft, "Précédent") }
                            Box(modifier = Modifier.weight(1f, fill = false)) {
                                OutlinedButton(
                                    onClick = { hourMenuOpen = true },
                                    shape = RoundedCornerShape(12.dp),
                                    contentPadding = androidx.compose.foundation.layout.PaddingValues(horizontal = 10.dp, vertical = 4.dp),
                                ) {
                                    Text(
                                        "H+${step.stepHour} · ${step.dayLabel.take(3)} ${step.validHhmmUtc}",
                                        fontFamily = FontFamily.Monospace,
                                        fontSize = 11.5.sp,
                                        fontWeight = FontWeight.Bold,
                                        maxLines = 1,
                                    )
                                }
                                DropdownMenu(expanded = hourMenuOpen, onDismissRequest = { hourMenuOpen = false }) {
                                    briefing.hourly.forEachIndexed { idx, h ->
                                        DropdownMenuItem(
                                            text = { Text("H+${h.stepHour} · ${h.dayLabel} ${h.validHhmmUtc} (${h.verdict})", fontFamily = FontFamily.Monospace, fontSize = 12.sp) },
                                            onClick = { onSelectHour(idx); hourMenuOpen = false },
                                        )
                                    }
                                }
                            }
                            IconButton(
                                onClick = { if (selectedHourIdx < briefing.hourly.lastIndex) onSelectHour(selectedHourIdx + 1) },
                                enabled = selectedHourIdx < briefing.hourly.lastIndex,
                                modifier = Modifier.size(30.dp),
                            ) { Icon(AeroIcons.ChevronRight, "Suivant") }
                        }
                        StatusPill(step.verdict, dark)
                    }
                }

                Row(
                    modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    DetailSection.entries.forEach { s ->
                        FilterChip(
                            selected = section == s,
                            onClick = { section = s },
                            label = { Text(s.label, fontSize = 11.5.sp) },
                        )
                    }
                }
            }
        }

        // 3.1 Model vs METAR
        if (show(DetailSection.CMP)) {
            val cmp = briefing.modelVsMetar
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.1 Modèle AROME vs METAR", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        OfficialBadge("CROISEMENT")
                    }
                    if (cmp == null) {
                        Text("Aucun METAR disponible pour confronter le modèle.", fontSize = 12.sp)
                    } else {
                        Surface(
                            color = verdictContainer(cmp.verdict, dark).copy(alpha = 0.7f),
                            shape = RoundedCornerShape(12.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Column(modifier = Modifier.padding(10.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
                                Text(
                                    "${cmp.icao}${if (!cmp.isDirect) " (voisin ${fmt1(cmp.distNm, " NM")})" else ""} · obs il y a ${fmtAge(cmp.obsAgeMin)} vs H+${cmp.modelStepHour} (${cmp.modelHhmmUtc})",
                                    fontFamily = FontFamily.Monospace,
                                    fontSize = 11.sp,
                                    fontWeight = FontWeight.Bold,
                                )
                                Text(cmp.verdictLabel, fontSize = 12.sp)
                            }
                        }

                        Column(modifier = Modifier.fillMaxWidth()) {
                            Row(
                                modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
                                horizontalArrangement = Arrangement.spacedBy(6.dp),
                            ) {
                                Text("Paramètre", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1.25f))
                                Text("Observé", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                                Text("AROME", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                                Text("Écart", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.weight(0.65f))
                            }
                            HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                            cmp.rows.forEach { r ->
                                val stCol = when (r.status) {
                                    "ok" -> if (dark) Color(0xFF4ADE80) else AeroGo
                                    "warn" -> if (dark) Color(0xFFFBBF24) else AeroCaution
                                    "bad" -> if (dark) Color(0xFFF87171) else AeroNoGo
                                    else -> MaterialTheme.colorScheme.onSecondaryContainer
                                }
                                fun fmtVal(txt: String): String = when {
                                    txt == "—" -> txt
                                    r.unit.isBlank() || txt.endsWith(r.unit) || txt.contains("BKN/OVC") || txt.startsWith(">") -> txt
                                    else -> "$txt ${r.unit}"
                                }
                                Row(
                                    modifier = Modifier.fillMaxWidth().padding(vertical = 5.dp),
                                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                                    verticalAlignment = Alignment.CenterVertically,
                                ) {
                                    Text(r.label, fontSize = 11.sp, modifier = Modifier.weight(1.25f))
                                    Text(fmtVal(primText(r.obs)), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.weight(1f))
                                    Text(fmtVal(primText(r.model)), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.weight(1f))
                                    Text(primText(r.delta), fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 10.5.sp, color = stCol, modifier = Modifier.weight(0.65f))
                                }
                            }
                        }
                    }
                }
            }
        }

        // 3.2 Vertical sounding (15 levels)
        if (show(DetailSection.SOUNDING) && step != null && diag != null) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.2 Sondage vertical (15 niveaux)", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        ModelBadge("H+${step.stepHour}", dark)
                    }
                    VerticalSoundingCanvas(diag = diag, step = step, dark = dark)
                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        ChartLegendSwatch(Color(0xFFDC2626), "T (°C)")
                        ChartLegendSwatch(Color(0xFF16A34A), "Td (°C)")
                        ChartLegendSwatch(Color(0xFF64748B), "Nuages")
                        ChartLegendSwatch(Color(0xFF38BDF8), "Givrage")
                        ChartLegendSwatch(Color(0xFFF97316), "Inversion")
                        ChartLegendSwatch(Color(0xFF0EA5E9), "0°C")
                        ChartLegendSwatch(Color(0xFFA855F7), "BLH")
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        diag.maxWind?.let {
                            Surface(shape = RoundedCornerShape(8.dp), color = MaterialTheme.colorScheme.surface.copy(alpha = 0.5f)) {
                                Text("Vent max: ${it.label} ${fmtDir(it.windDirMag)}/${it.windKt.roundToInt()} kt", fontSize = 11.sp, fontFamily = FontFamily.Monospace, modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp))
                            }
                        }
                        diag.maxTke?.let {
                            Surface(shape = RoundedCornerShape(8.dp), color = MaterialTheme.colorScheme.surface.copy(alpha = 0.5f)) {
                                Text("TKE max: ${it.label} (${fmt2(it.tkeM2s2)} m2/s2)", fontSize = 11.sp, fontFamily = FontFamily.Monospace, modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp))
                            }
                        }
                        diag.inversions.forEach { iv ->
                            StatusPill("CAUTION", dark, "Inv. ${iv.baseAglFt}-${iv.topAglFt} ft (+${fmt1(iv.deltaTC)}°C)")
                        }
                    }

                    // 15-level table
                    Column(modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState())) {
                        Row(modifier = Modifier.padding(vertical = 4.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Text("Niv.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(66.dp))
                            Text("AGL/AMSL", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(86.dp))
                            Text("Vent (M)", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(68.dp))
                            Text("T / Td", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(74.dp))
                            Text("HR / CC", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(66.dp))
                            Text("CLWC", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(48.dp))
                            Text("TKE", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(46.dp))
                            Text("Giv.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(36.dp))
                        }
                        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                        diag.levels.reversed().forEach { lv ->
                            Row(
                                modifier = Modifier
                                    .background(if (lv.isInversion) Color(0xFFF97316).copy(alpha = 0.14f) else Color.Transparent)
                                    .padding(vertical = 4.dp),
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                            ) {
                                Text(lv.label, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 10.5.sp, modifier = Modifier.width(66.dp))
                                Text("${lv.altAglFt}/${lv.altAmslFt}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(86.dp))
                                Text("${fmtDir(lv.windDirMag)}/${(lv.windKt ?: 0.0).roundToInt()}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(68.dp))
                                Text("${fmt1(lv.tC)}/${fmt1(lv.tdC)}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(74.dp))
                                Text("${lv.rhPct ?: "—"}%/${lv.ccPct ?: "—"}%", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(66.dp))
                                Text(fmt2(lv.clwcGkg), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(48.dp))
                                Text(fmt2(lv.tkeM2s2), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(46.dp))
                                Text("${lv.icingLevelSev}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(36.dp))
                            }
                        }
                    }
                }
            }
        }

        // 3.3 Clouds, ceiling, convection & 48h meteogram
        if (show(DetailSection.NUAGES) && step != null) {
            val cd = step.ceilingDetail
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.3 Nuages, Plafond & Convection", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        ModelBadge("48 H", dark)
                    }

                    Meteogram48hCanvas(briefing = briefing, selectedHourIdx = selectedHourIdx, dark = dark, onSelectHour = onSelectHour)

                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        ChartLegendSwatch(Color(0xFF475569), "Nuages")
                        ChartLegendSwatch(Color(0xFFF59E0B), "Plafond")
                        ChartLegendSwatch(Color(0xFF38BDF8), "Givrage")
                        ChartLegendSwatch(Color(0xFF0EA5E9), "Iso 0°C")
                        ChartLegendSwatch(Color(0xFFEF4444), "Limite")
                        ChartLegendSwatch(Color(0xFF3B82F6), "Pluie")
                    }

                    MetricRow("Plafond AGL (fourchette)", fmtCeilBracket(step))
                    MetricRow("Plafond AMSL", if (cd.hasCeiling) "${cd.lowAmslFt ?: 0}-${cd.highAmslFt ?: 0} ft" else "—")
                    MetricRow("Sommet / Épaisseur", "${cd.topAglFt ?: "—"} ft / ${cd.thicknessFt ?: "—"} ft")
                    MetricRow("On-top", if (cd.onTopPossible) "Possible · ${cd.onTopReason}" else "Déconseillé · ${cd.onTopReason}")

                    // LCC / MCC / HCC bars
                    CloudBarRow("Bas (LCC)", step.lccPct ?: 0)
                    CloudBarRow("Moyens (MCC)", step.mccPct ?: 0)
                    CloudBarRow("Hauts (HCC)", step.hccPct ?: 0)

                    if (cd.flagsExplained.isNotEmpty()) {
                        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                        Text("Indicateurs plafond expliqués", fontWeight = FontWeight.Bold, fontSize = 12.5.sp)
                        cd.flagsExplained.forEach { f ->
                            Text("• ${f.label} : ${f.detail}", fontSize = 11.5.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.82f))
                        }
                    }
                }
            }
        }

        // 3.4 Carb icing, runways, perf & 3-day ephemeris
        if (show(DetailSection.CARBU) && step != null) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.4 Carburateur, Pistes & Éphémérides", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        StatusPill(if (step.carbIcing.code >= 2) "CAUTION" else "GO", dark, step.carbIcing.label.ifBlank { step.carbIcing.level })
                    }

                    CarbIcingDiagramCanvas(briefing = briefing, selectedHourIdx = selectedHourIdx, dark = dark)
                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        ChartLegendSwatch(Color(0xFF3B82F6), "Trajectoire 48h")
                        ChartLegendSwatch(Color(0xFFF59E0B), "H+${step.stepHour}")
                        ChartLegendSwatch(Color(0xFF1D4ED8), "METAR")
                        ChartLegendSwatch(Color(0xFFFACC15), "Faible")
                        ChartLegendSwatch(Color(0xFFF97316), "Modéré")
                        ChartLegendSwatch(Color(0xFFEF4444), "Sévère")
                    }
                    if (step.carbIcing.detail.isNotBlank()) {
                        Text(step.carbIcing.detail, fontSize = 12.sp)
                    }

                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    Text("Performances décollage estimées", fontWeight = FontWeight.Bold, fontSize = 13.sp)
                    MetricRow("Distance de roulage", "${fmtSignedInt(step.perfEstimate.rollPctDelta, " %")} (x${fmt2(step.perfEstimate.rollFactor)})")
                    MetricRow("Taux de montée", fmtSignedInt(step.perfEstimate.climbPctDelta, " %"))
                    step.perfEstimate.notes.forEach { n -> Text("• $n", fontSize = 11.5.sp) }
                    if (step.perfEstimate.disclaimer.isNotBlank()) {
                        Text(step.perfEstimate.disclaimer, fontSize = 10.5.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.65f))
                    }

                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    val rh = briefing.runwayPrecipHistory
                    Text("Historique pluie pistes", fontWeight = FontWeight.Bold, fontSize = 13.sp)
                    MetricRow("J-1 / J-2 / J-3", "${fmt1(rh.rain24hMm)} / ${fmt1(rh.rain48hMm)} / ${fmt1(rh.rain72hMm)} mm")
                    briefing.grassWarning?.let { gw ->
                        Text("${gw.label} (cumul ${fmt1(gw.total72hMm, " mm")})", fontSize = 11.5.sp, color = verdictColor(gw.level, dark), fontWeight = FontWeight.SemiBold)
                    }

                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    Text("Éphémérides aéronautiques (J à J+2)", fontWeight = FontWeight.Bold, fontSize = 13.sp)
                    briefing.ephemerisDays.forEach { e ->
                        Row(
                            modifier = Modifier.fillMaxWidth().background(MaterialTheme.colorScheme.surface.copy(alpha = 0.4f), RoundedCornerShape(8.dp)).padding(horizontal = 8.dp, vertical = 5.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                        ) {
                            Text("${e.label ?: "J"} ${e.dateShort ?: ""}", fontWeight = FontWeight.Bold, fontSize = 11.5.sp)
                            Text("LS-30 ${e.aeroDayStartUtc} · LS ${e.sunriseUtc} · CS ${e.sunsetUtc} · CS+30 ${e.aeroNightStartUtc}", fontFamily = FontFamily.Monospace, fontSize = 10.sp)
                        }
                    }
                }
            }
        }

        // 3.5 Full 48h table
        if (show(DetailSection.TABLE)) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.5 Tableau horaire complet (48 h)", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                            FilterChip(selected = tableFilter == "all", onClick = { tableFilter = "all" }, label = { Text("Tout", fontSize = 10.5.sp) })
                            FilterChip(selected = tableFilter == "day", onClick = { tableFilter = "day" }, label = { Text("Jour", fontSize = 10.5.sp) })
                            FilterChip(selected = tableFilter == "alerts", onClick = { tableFilter = "alerts" }, label = { Text("Alertes", fontSize = 10.5.sp) })
                        }
                    }

                    val rows = briefing.hourly.mapIndexed { idx, h -> idx to h }.filter { (_, h) ->
                        when (tableFilter) {
                            "day" -> !h.isAeroNight
                            "alerts" -> h.verdict != "GO"
                            else -> true
                        }
                    }

                    Column(modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState())) {
                        Row(modifier = Modifier.padding(vertical = 4.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                            Text("H+", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(42.dp))
                            Text("UTC", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(56.dp))
                            Text("Statut", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(74.dp))
                            Text("Plafond", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(84.dp))
                            Text("Visi", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(62.dp))
                            Text("Vent / Raf", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(78.dp))
                            Text("Pluie", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(48.dp))
                            Text("T/Td", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(64.dp))
                            Text("QNH", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(50.dp))
                            Text("Giv/T", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(42.dp))
                        }
                        HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                        rows.forEach { (idx, h) ->
                            Row(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(8.dp))
                                    .background(if (idx == selectedHourIdx) MaterialTheme.colorScheme.primary.copy(alpha = 0.16f) else Color.Transparent)
                                    .clickable { onSelectHour(idx) }
                                    .padding(vertical = 4.dp),
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text("H+${h.stepHour}", fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 10.5.sp, modifier = Modifier.width(42.dp))
                                Text(h.validHhmmUtc, fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(56.dp))
                                Box(modifier = Modifier.width(74.dp)) { StatusPill(h.verdict, dark) }
                                Text(if (h.ceilingHighFt != null) "${h.ceilingLowFt ?: 0}-${h.ceilingHighFt}" else ">10k", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(84.dp))
                                Text(fmtVis(h.visEstM), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(62.dp))
                                Text("${fmtDir(h.windDirTrue)}/${(h.windKt ?: 0.0).roundToInt()}G${(h.gustKt ?: 0.0).roundToInt()}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(78.dp))
                                Text(fmt1(h.precipMmh), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(48.dp))
                                Text("${fmt1(h.t2mC)}/${fmt1(h.td2mC)}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(64.dp))
                                Text(fmt1(h.qnhHpa), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(50.dp))
                                Text("${h.icingSev}/${h.turbSev}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(42.dp))
                            }
                        }
                    }
                }
            }
        }

        // 3.6 Technical O(1), live feeds & SERA reminders
        if (show(DetailSection.TECH)) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                        Text("3.6 Technique O(1), flux live & SERA", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        O1Badge("${briefing.model.byteRanges.totalBytes} B", dark)
                    }
                    MetricRow("Bin. SFC (Range)", "${briefing.model.byteRanges.sfc.offset}-${briefing.model.byteRanges.sfc.end} (${briefing.model.byteRanges.sfc.bytes} B)")
                    MetricRow("Bin. PROF (Range)", "${briefing.model.byteRanges.prof.offset}-${briefing.model.byteRanges.prof.end} (${briefing.model.byteRanges.prof.bytes} B)")
                    MetricRow("Écart orog. terrain/modèle", "${briefing.model.elevDiffM ?: "—"} m")

                    val fs = briefing.live.feedStatus
                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        FeedChip("METAR", fs.metar, dark)
                        FeedChip("TAF", fs.taf, dark)
                        FeedChip("Pioupiou", fs.pioupiou, dark)
                        FeedChip("SIGMET", fs.sigmet, dark)
                    }

                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    Text("Rappels réglementaires SERA", fontWeight = FontWeight.Bold, fontSize = 13.sp)
                    Text("• VFR < FL100 : ${briefing.sera.vfrDayBelowFl100}", fontSize = 11.5.sp)
                    Text("• VFR < 3000 ft : ${briefing.sera.vfrDayBelow3000}", fontSize = 11.5.sp)
                    Text("• VFR Nuit : ${briefing.sera.vfrNight}", fontSize = 11.5.sp)
                    Text("• Semi-circulaire : ${briefing.sera.semicircular}", fontSize = 11.5.sp)
                    Text("• Hauteur minimale : ${briefing.sera.minHeight}", fontSize = 11.5.sp)
                    Text(briefing.sera.legal, fontSize = 11.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f))
                }
            }
        }

        Spacer(Modifier.height(12.dp))
    }
}

@Composable
private fun CloudBarRow(label: String, pct: Int) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        Text(label, fontSize = 11.5.sp, modifier = Modifier.width(96.dp))
        LinearProgressIndicator(
            progress = { (pct / 100f).coerceIn(0f, 1f) },
            modifier = Modifier.weight(1f).height(8.dp).clip(RoundedCornerShape(4.dp)),
        )
        Text("$pct %", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(42.dp))
    }
}

@Composable
private fun FeedChip(name: String, st: FeedStatusItem, dark: Boolean) {
    val col = if (st.ok) (if (dark) Color(0xFF4ADE80) else AeroGo) else (if (dark) Color(0xFFF87171) else AeroNoGo)
    Text(
        text = "$name: ${if (st.ok) "OK" else "ERR"}",
        fontSize = 10.5.sp,
        fontFamily = FontFamily.Monospace,
        fontWeight = FontWeight.Bold,
        color = col,
        modifier = Modifier
            .background(col.copy(alpha = 0.14f), RoundedCornerShape(8.dp))
            .border(1.dp, col.copy(alpha = 0.45f), RoundedCornerShape(8.dp))
            .padding(horizontal = 8.dp, vertical = 3.dp),
    )
}
