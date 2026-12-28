package fr.matthstudio.themeteo.aero.ui.screens

import fr.matthstudio.themeteo.aero.ui.components.AeroIcons
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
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
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Shadow
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import fr.matthstudio.themeteo.aero.data.AirportBriefingResponse
import fr.matthstudio.themeteo.aero.data.HourlyAeroStep
import fr.matthstudio.themeteo.aero.data.RunwayWindEnd
import fr.matthstudio.themeteo.aero.theme.AeroCaution
import fr.matthstudio.themeteo.aero.theme.AeroGo
import fr.matthstudio.themeteo.aero.theme.AeroNoGo
import fr.matthstudio.themeteo.aero.theme.AeroSkyKind
import fr.matthstudio.themeteo.aero.theme.BentoCard
import fr.matthstudio.themeteo.aero.theme.FltCatBadge
import fr.matthstudio.themeteo.aero.theme.ModelBadge
import fr.matthstudio.themeteo.aero.theme.O1Badge
import fr.matthstudio.themeteo.aero.theme.OfficialBadge
import fr.matthstudio.themeteo.aero.theme.verdictColor
import fr.matthstudio.themeteo.aero.theme.verdictContainer
import fr.matthstudio.themeteo.aero.theme.verdictLabelFr
import fr.matthstudio.themeteo.aero.ui.components.HourlyAeroGraphCardContent
import fr.matthstudio.themeteo.aero.ui.components.QfuWindCompassCanvas
import fr.matthstudio.themeteo.aero.ui.components.StatusPill
import fr.matthstudio.themeteo.aero.ui.components.SunArcIndicator
import fr.matthstudio.themeteo.aero.util.airportTypeLabel
import fr.matthstudio.themeteo.aero.util.fmt1
import fr.matthstudio.themeteo.aero.util.fmtAge
import fr.matthstudio.themeteo.aero.util.fmtCeilBracket
import fr.matthstudio.themeteo.aero.util.fmtDir
import fr.matthstudio.themeteo.aero.util.fmtSigned1
import fr.matthstudio.themeteo.aero.util.fmtSignedInt
import fr.matthstudio.themeteo.aero.util.fmtVis
import fr.matthstudio.themeteo.aero.util.skyKindForStep
import kotlin.math.roundToInt

@Composable
fun TerrainScreen(
    briefing: AirportBriefingResponse,
    selectedHourIdx: Int,
    dark: Boolean,
    onSelectHour: (Int) -> Unit,
    onSelectAirport: (String) -> Unit,
    onOpenPicker: () -> Unit,
    onOpenSettings: () -> Unit,
    onOpenAlertsDialog: () -> Unit,
    onOpenRoute: () -> Unit,
    onOpenDetails: (String?) -> Unit,
) {
    val step = briefing.hourly.getOrNull(selectedHourIdx) ?: briefing.hourly.firstOrNull()
    val skyKind = skyKindForStep(step)
    val scroll = rememberScrollState()
    var qfuSource by remember(briefing.airport.ident) {
        mutableStateOf(if (briefing.metarDerived != null) "METAR" else "AROME")
    }

    val heroShadow = Shadow(color = Color.Black.copy(alpha = 0.32f), offset = Offset(0f, 2f), blurRadius = 8f)
    val heroTextStyle = TextStyle(color = Color.White, shadow = heroShadow)

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(scroll)
            .padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        // Top bar (mirrors TheMeteo profile pill + settings button)
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Surface(
                shape = RoundedCornerShape(999.dp),
                color = Color.White.copy(alpha = 0.18f),
                modifier = Modifier.clickable { onOpenSettings() },
            ) {
                Row(
                    modifier = Modifier.padding(horizontal = 12.dp, vertical = 6.dp),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    Icon(AeroIcons.Speed, contentDescription = null, tint = Color.White, modifier = Modifier.size(14.dp))
                    val runShort = briefing.model.runUtc.substringAfter("T", briefing.model.runUtc).take(5)
                    Text(
                        text = "${briefing.limits.label} · Run ${runShort}Z",
                        color = Color.White,
                        fontSize = 11.5.sp,
                        fontWeight = FontWeight.SemiBold,
                        maxLines = 1,
                    )
                }
            }

            FilledIconButton(
                onClick = onOpenSettings,
                colors = IconButtonDefaults.filledIconButtonColors(
                    containerColor = Color.White.copy(alpha = 0.22f),
                    contentColor = Color.White,
                ),
            ) {
                Icon(AeroIcons.Settings, contentDescription = "Paramètres & profil")
            }
        }

        // Centered Hero (mirrors ForecastMainActivityScreen)
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(top = 6.dp, bottom = 10.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Row(
                modifier = Modifier
                    .clip(RoundedCornerShape(999.dp))
                    .clickable { onOpenPicker() }
                    .padding(horizontal = 12.dp, vertical = 4.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                Icon(AeroIcons.LocationOn, contentDescription = null, tint = Color.White, modifier = Modifier.size(20.dp))
                Text(
                    text = briefing.airport.name,
                    style = heroTextStyle.copy(fontSize = 20.sp, fontWeight = FontWeight.Bold),
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis,
                )
                Icon(AeroIcons.ArrowDropDown, contentDescription = "Changer de terrain", tint = Color.White)
            }

            Row(
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Surface(
                    shape = RoundedCornerShape(8.dp),
                    color = Color.White.copy(alpha = 0.20f),
                ) {
                    Text(
                        text = briefing.airport.ident,
                        color = Color.White,
                        fontFamily = FontFamily.Monospace,
                        fontWeight = FontWeight.Bold,
                        fontSize = 12.sp,
                        modifier = Modifier.padding(horizontal = 7.dp, vertical = 2.dp),
                    )
                }
                Text(
                    text = "${airportTypeLabel(briefing.airport.type)} · ${briefing.airport.elevFt ?: 0} ft · Déc. ${fmtSigned1(briefing.declinationDeg, "°")}",
                    style = heroTextStyle.copy(fontSize = 12.sp, color = Color.White.copy(alpha = 0.90f)),
                )
            }

            Spacer(Modifier.height(14.dp))

            if (step != null) {
                val vCol = verdictColor(step.verdict, dark = true)
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    Icon(
                        imageVector = weatherIconForSky(skyKind),
                        contentDescription = null,
                        tint = Color.White,
                        modifier = Modifier.size(44.dp),
                    )
                    Text(
                        text = verdictLabelFr(step.verdict),
                        style = heroTextStyle.copy(
                            fontSize = if (step.verdict == "CAUTION") 42.sp else 54.sp,
                            fontWeight = FontWeight.ExtraLight,
                            letterSpacing = (-1).sp,
                        ),
                    )
                    Box(
                        modifier = Modifier
                            .size(16.dp)
                            .background(vCol, CircleShape)
                            .border(2.dp, Color.White, CircleShape),
                    )
                }

                Spacer(Modifier.height(6.dp))

                // Hour stepper + Flight category pill
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(6.dp),
                ) {
                    IconButton(
                        onClick = { if (selectedHourIdx > 0) onSelectHour(selectedHourIdx - 1) },
                        enabled = selectedHourIdx > 0,
                        modifier = Modifier.size(30.dp),
                    ) {
                        Icon(AeroIcons.ChevronLeft, contentDescription = "Heure précédente", tint = Color.White)
                    }
                    Text(
                        text = "H+${step.stepHour} · ${step.dayLabel} ${step.validHhmmUtc}",
                        style = heroTextStyle.copy(fontSize = 13.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.SemiBold),
                    )
                    IconButton(
                        onClick = { if (selectedHourIdx < briefing.hourly.lastIndex) onSelectHour(selectedHourIdx + 1) },
                        enabled = selectedHourIdx < briefing.hourly.lastIndex,
                        modifier = Modifier.size(30.dp),
                    ) {
                        Icon(AeroIcons.ChevronRight, contentDescription = "Heure suivante", tint = Color.White)
                    }
                    val fltCat = briefing.live.metar?.fltCat ?: briefing.live.nearestMetars.firstOrNull()?.fltCat
                    FltCatBadge(fltCat)
                }

                Spacer(Modifier.height(6.dp))
                Text(
                    text = "Plaf. ${fmtCeilBracket(step)} · Visi ${fmtVis(step.visEstM)} · Vent ${fmtDir(step.windDirTrue)}/${(step.windKt ?: 0.0).roundToInt()} kt · QNH ${fmt1(step.qnhHpa)}",
                    style = heroTextStyle.copy(fontSize = 12.5.sp, color = Color.White.copy(alpha = 0.94f)),
                    textAlign = TextAlign.Center,
                )
                if (step.isAeroNight) {
                    Spacer(Modifier.height(4.dp))
                    Row(
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.spacedBy(4.dp),
                        modifier = Modifier
                            .background(Color(0xFF0F172A).copy(alpha = 0.55f), RoundedCornerShape(999.dp))
                            .padding(horizontal = 10.dp, vertical = 3.dp),
                    ) {
                        Icon(AeroIcons.Bedtime, null, tint = Color(0xFFFDE68A), modifier = Modifier.size(13.dp))
                        Text("Nuit aéronautique (après CS+30)", color = Color(0xFFFDE68A), fontSize = 11.sp, fontWeight = FontWeight.SemiBold)
                    }
                }
            }
        }

        // 1. Vigilance / Alertes card (mirrors TheMeteo VigilanceCard)
        if (step != null) {
            val frSigs = briefing.live.sigmets.filter { it.isFrance }
            val topCol = verdictColor(step.verdict, dark)
            val tintBg = verdictContainer(step.verdict, dark)
            BentoCard(onClick = onOpenAlertsDialog, modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Row(
                            modifier = Modifier.weight(1f),
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(32.dp)
                                    .background(tintBg, CircleShape),
                                contentAlignment = Alignment.Center,
                            ) {
                                Icon(AeroIcons.Warning, null, tint = topCol, modifier = Modifier.size(18.dp))
                            }
                            Column(modifier = Modifier.weight(1f)) {
                                Text(
                                    text = "Vigilance & motifs du verdict",
                                    fontWeight = FontWeight.Bold,
                                    fontSize = 14.5.sp,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer,
                                )
                                Text(
                                    text = "${step.reasons.size} critère(s) analysé(s) · Touchez pour tout lire",
                                    fontSize = 11.5.sp,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.7f),
                                )
                            }
                        }
                        StatusPill(step.verdict, dark)
                    }

                    step.reasons.take(3).forEach { r ->
                        Row(
                            verticalAlignment = Alignment.CenterVertically,
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                        ) {
                            Box(
                                modifier = Modifier
                                    .size(8.dp)
                                    .background(verdictColor(r.severity, dark), CircleShape),
                            )
                            Text(
                                text = r.text,
                                fontSize = 12.5.sp,
                                color = MaterialTheme.colorScheme.onSecondaryContainer,
                                maxLines = 2,
                                overflow = TextOverflow.Ellipsis,
                            )
                        }
                    }

                    if (frSigs.isNotEmpty() || briefing.grassWarning != null || briefing.sunGlare.isNotEmpty()) {
                        Row(
                            modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                            horizontalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            if (frSigs.isNotEmpty()) {
                                StatusPill("NOGO", dark, "${frSigs.size} SIGMET France")
                            }
                            briefing.grassWarning?.let { gw ->
                                StatusPill(gw.level, dark, "Herbe: ${fmt1(gw.total72hMm, " mm")}")
                            }
                            if (briefing.sunGlare.isNotEmpty()) {
                                StatusPill("CAUTION", dark, "Soleil bas piste ${briefing.sunGlare.first().qfu}")
                            }
                        }
                    }
                }
            }
        }

        // 2. Flyable windows card (mirrors TheMeteo RainAlertCard)
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Icon(AeroIcons.Schedule, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                        Text("Meilleurs créneaux volables (48 h)", fontWeight = FontWeight.Bold, fontSize = 14.sp)
                    }
                    ModelBadge("AROME", dark)
                }
                if (briefing.flyableWindows.isEmpty()) {
                    Text(
                        text = "Aucun créneau continu GO/VIGILANCE détecté selon vos limites personnelles.",
                        fontSize = 12.sp,
                        color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f),
                    )
                } else {
                    Row(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        briefing.flyableWindows.forEach { w ->
                            val col = verdictColor(w.status, dark)
                            Column(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(14.dp))
                                    .background(col.copy(alpha = if (dark) 0.18f else 0.11f))
                                    .border(1.dp, col.copy(alpha = 0.45f), RoundedCornerShape(14.dp))
                                    .clickable { onSelectHour(w.startIdx) }
                                    .padding(horizontal = 12.dp, vertical = 8.dp),
                            ) {
                                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                    Text(w.dayLabel, fontSize = 11.sp, fontWeight = FontWeight.Bold, color = col)
                                    Text("${w.durationH} h", fontSize = 10.sp, fontFamily = FontFamily.Monospace, color = col)
                                }
                                Text(
                                    text = "${w.startHhmm} - ${w.endHhmm}",
                                    fontFamily = FontFamily.Monospace,
                                    fontWeight = FontWeight.Bold,
                                    fontSize = 12.sp,
                                )
                                Text(
                                    text = "Plaf. >= ${w.minCeilFt ?: ">10k"} · Vent <= ${fmt1(w.maxWindKt, "kt")}",
                                    fontSize = 10.sp,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f),
                                )
                            }
                        }
                    }
                }
            }
        }

        // 3. Hourly Forecast Card (exact mirror of TheMeteo HourlyForecastCard)
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Row(
                    modifier = Modifier
                        .fillMaxWidth()
                        .clickable { onOpenDetails("nuages") },
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Icon(AeroIcons.Schedule, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                        Text("Évolution horaire (48 h)", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                    }
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                        Text("Détails", fontSize = 11.5.sp, color = MaterialTheme.colorScheme.primary, fontWeight = FontWeight.SemiBold)
                        Icon(AeroIcons.ArrowForward, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(16.dp))
                    }
                }
                HourlyAeroGraphCardContent(
                    hourly = briefing.hourly,
                    selectedHourIdx = selectedHourIdx,
                    dark = dark,
                    onSelectHour = onSelectHour,
                )
            }
        }

        // 4. Official & Observed card (METAR / TAF decoded / Pioupiou / SIGMET)
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text("Officiel & Observé", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                    OfficialBadge()
                }

                val directMetar = briefing.live.metar
                val shownMetar = directMetar ?: briefing.live.nearestMetars.firstOrNull()
                if (shownMetar != null) {
                    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                Text(
                                    text = if (directMetar != null) "METAR ${shownMetar.icao}" else "METAR voisin ${shownMetar.icao} (${fmt1(shownMetar.distNm, " NM")})",
                                    fontWeight = FontWeight.Bold,
                                    fontSize = 13.sp,
                                )
                                FltCatBadge(shownMetar.fltCat)
                            }
                            Text(
                                text = "Il y a ${fmtAge(shownMetar.ageMin)}",
                                fontSize = 11.sp,
                                fontFamily = FontFamily.Monospace,
                                color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f),
                            )
                        }
                        if (directMetar == null) {
                            Text(
                                text = "Pas de station METAR sur ce terrain : observation la plus proche affichée à titre indicatif.",
                                fontSize = 11.sp,
                                color = if (dark) Color(0xFFFCD34D) else AeroCaution,
                            )
                        }
                        shownMetar.decoded?.let { dec ->
                            val summary = buildList {
                                if (dec.windText.isNotBlank()) add("Vent: ${dec.windText}")
                                if (dec.visText.isNotBlank()) add("Visi: ${dec.visText}")
                                if (dec.wxFr.isNotBlank()) add(dec.wxFr)
                                if (dec.cloudsText.isNotEmpty()) add(dec.cloudsText.joinToString(", "))
                                shownMetar.qnhHpa?.let { add("QNH ${it.roundToInt()} hPa") }
                                if (shownMetar.tempC != null) add("${fmt1(shownMetar.tempC)} / ${fmt1(shownMetar.dewpC)} °C")
                            }.joinToString(" · ")
                            Text(summary, fontSize = 12.5.sp, fontWeight = FontWeight.Medium)
                            dec.trend?.takeIf { it.isNotBlank() }?.let {
                                Text("Tendance : $it", fontSize = 11.5.sp, color = MaterialTheme.colorScheme.primary)
                            }
                        }
                        Surface(
                            color = MaterialTheme.colorScheme.surface.copy(alpha = 0.55f),
                            shape = RoundedCornerShape(10.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text(
                                text = shownMetar.raw,
                                fontFamily = FontFamily.Monospace,
                                fontSize = 11.sp,
                                modifier = Modifier.padding(8.dp),
                            )
                        }
                    }
                } else {
                    Text("Aucun METAR disponible à proximité.", fontSize = 12.5.sp)
                }

                // TAF
                val taf = briefing.live.taf ?: briefing.live.nearestTaf
                if (taf != null) {
                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    Column(verticalArrangement = Arrangement.spacedBy(5.dp)) {
                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                text = if (briefing.live.taf != null) "TAF ${taf.icao}" else "TAF voisin ${taf.icao} (${fmt1(taf.distNm, " NM")})",
                                fontWeight = FontWeight.Bold,
                                fontSize = 13.sp,
                            )
                            Text("Il y a ${fmtAge(taf.ageMin)}", fontSize = 11.sp, fontFamily = FontFamily.Monospace, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f))
                        }
                        taf.decodedPeriods.take(5).forEach { p ->
                            Row(
                                modifier = Modifier
                                    .fillMaxWidth()
                                    .background(MaterialTheme.colorScheme.surface.copy(alpha = 0.45f), RoundedCornerShape(10.dp))
                                    .padding(horizontal = 8.dp, vertical = 5.dp),
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text(
                                    text = p.changeType.ifBlank { "BASE" },
                                    fontSize = 10.sp,
                                    fontFamily = FontFamily.Monospace,
                                    fontWeight = FontWeight.Bold,
                                    color = MaterialTheme.colorScheme.primary,
                                    modifier = Modifier.width(50.dp),
                                )
                                Column(modifier = Modifier.weight(1f)) {
                                    Text("${p.fromUtc} -> ${p.toUtc}", fontSize = 10.5.sp, fontFamily = FontFamily.Monospace, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f))
                                    Text(
                                        listOfNotNull(
                                            p.windText.takeIf { it.isNotBlank() },
                                            p.visText.takeIf { it.isNotBlank() },
                                            p.wxFr.takeIf { it.isNotBlank() },
                                            p.cloudsText.joinToString(", ").takeIf { it.isNotBlank() },
                                            p.windShearText?.takeIf { it.isNotBlank() },
                                        ).joinToString(" · "),
                                        fontSize = 11.5.sp,
                                    )
                                }
                                FltCatBadge(p.fltCat)
                            }
                        }
                    }
                }

                // Pioupiou beacon
                val beacon = briefing.live.nearestBeacons.firstOrNull()
                if (beacon != null) {
                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp), modifier = Modifier.weight(1f)) {
                            Icon(AeroIcons.Air, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(16.dp))
                            Text("Balise ${beacon.name} (${fmt1(beacon.distNm, " NM")})", fontSize = 12.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                        }
                        Text(
                            text = "${fmtDir(beacon.windDir)} ${fmt1(beacon.windAvgKt)}/${fmt1(beacon.windMaxKt, " kt")} (${fmtAge(beacon.ageMin)})",
                            fontFamily = FontFamily.Monospace,
                            fontSize = 11.5.sp,
                            fontWeight = FontWeight.Bold,
                        )
                    }
                }

                // SIGMET summary
                val frSigs = briefing.live.sigmets.filter { it.isFrance }
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(
                        text = if (frSigs.isEmpty()) "Aucun SIGMET actif sur les FIR France" else "${frSigs.size} SIGMET France actif(s)",
                        fontSize = 12.sp,
                        fontWeight = if (frSigs.isEmpty()) FontWeight.Normal else FontWeight.Bold,
                        color = if (frSigs.isEmpty()) (if (dark) Color(0xFF4ADE80) else AeroGo) else (if (dark) Color(0xFFF87171) else AeroNoGo),
                    )
                    if (frSigs.isNotEmpty()) {
                        Text(
                            "Voir",
                            fontSize = 12.sp,
                            fontWeight = FontWeight.Bold,
                            color = MaterialTheme.colorScheme.primary,
                            modifier = Modifier.clickable { onOpenAlertsDialog() },
                        )
                    }
                }
            }
        }

        // 5. QFU Wind & Runways card
        if (step != null) {
            val useMetar = qfuSource == "METAR" && briefing.metarDerived != null
            val rw = if (useMetar) briefing.metarDerived!!.runwayWind else step.runwayWind
            val wKt = if (useMetar) briefing.live.metar?.wspdKt else step.windKt
            val gKt = if (useMetar) briefing.live.metar?.wgstKt else step.gustKt

            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column {
                            Text("Vent & Pistes (QFU)", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                            Text(
                                "Caps magnétiques (décl. ${fmtSigned1(rw.declinationDeg, "°")})",
                                fontSize = 11.sp,
                                color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.7f),
                            )
                        }
                        if (briefing.metarDerived != null) {
                            Row(horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                                FilterChip(
                                    selected = qfuSource == "METAR",
                                    onClick = { qfuSource = "METAR" },
                                    label = { Text("METAR", fontSize = 10.5.sp) },
                                )
                                FilterChip(
                                    selected = qfuSource == "AROME",
                                    onClick = { qfuSource = "AROME" },
                                    label = { Text("AROME", fontSize = 10.5.sp) },
                                )
                            }
                        } else {
                            ModelBadge("AROME H+${step.stepHour}", dark)
                        }
                    }

                    BoxWithConstraints(modifier = Modifier.fillMaxWidth()) {
                        val wide = maxWidth >= 520.dp
                        if (wide) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.spacedBy(16.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                QfuWindCompassCanvas(
                                    runways = briefing.airport.runways,
                                    runwayWind = rw,
                                    windKt = wKt,
                                    maxWindLimit = briefing.limits.maxWindKt,
                                    dark = dark,
                                    modifier = Modifier.size(190.dp),
                                )
                                Column(modifier = Modifier.weight(1f), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                    QfuSummaryAndEnds(rw.bestQfu, rw.ends, wKt, gKt, briefing.limits.maxXwindKt, dark)
                                }
                            }
                        } else {
                            Column(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalAlignment = Alignment.CenterHorizontally,
                                verticalArrangement = Arrangement.spacedBy(10.dp),
                            ) {
                                QfuWindCompassCanvas(
                                    runways = briefing.airport.runways,
                                    runwayWind = rw,
                                    windKt = wKt,
                                    maxWindLimit = briefing.limits.maxWindKt,
                                    dark = dark,
                                    modifier = Modifier.size(195.dp),
                                )
                                QfuSummaryAndEnds(rw.bestQfu, rw.ends, wKt, gKt, briefing.limits.maxXwindKt, dark)
                            }
                        }
                    }
                }
            }
        }

        // 6. Route preview CTA card (mirrors TheMeteo RainMapPreviewCard)
        BentoCard(onClick = onOpenRoute, modifier = Modifier.fillMaxWidth()) {
            Row(
                modifier = Modifier.fillMaxWidth().padding(16.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Row(
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(12.dp),
                    modifier = Modifier.weight(1f),
                ) {
                    Box(
                        modifier = Modifier
                            .size(44.dp)
                            .background(MaterialTheme.colorScheme.primaryContainer, RoundedCornerShape(14.dp)),
                        contentAlignment = Alignment.Center,
                    ) {
                        Icon(AeroIcons.AltRoute, null, tint = MaterialTheme.colorScheme.onPrimaryContainer)
                    }
                    Column {
                        Text("Route & Coupe GRAMET", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                        Text(
                            "Préparer un vol depuis ${briefing.airport.ident} : aller/retour, vent croisière, déroutements",
                            fontSize = 11.5.sp,
                            color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f),
                        )
                    }
                }
                Icon(AeroIcons.ArrowForward, null, tint = MaterialTheme.colorScheme.primary)
            }
        }

        // 7. 2-column thematic Bento cards
        if (step != null) {
            BoxWithConstraints(modifier = Modifier.fillMaxWidth()) {
                val twoCol = maxWidth >= 520.dp
                val skyCard: @Composable (Modifier) -> Unit = { mod ->
                    BentoCard(onClick = { onOpenDetails("nuages") }, modifier = mod) {
                        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text("Ciel, Givrage & Couche", fontWeight = FontWeight.Bold, fontSize = 13.5.sp)
                                Icon(AeroIcons.Cloud, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                            }
                            MetricRow("Plafond BKN/OVC", fmtCeilBracket(step))
                            MetricRow("On-top", if (step.ceilingDetail.onTopPossible) "Possible" else "Déconseillé")
                            MetricRow("Iso 0 °C AMSL", step.iso0Ft?.let { "$it ft" } ?: "Sol")
                            MetricRow("Givrage cellule", if (step.icingSev == 0) "Aucun" else "Niv. ${step.icingSev} (${step.icingBaseFt ?: 0}-${step.icingTopFt ?: 0} ft)")
                            MetricRow("Turb. / Cisail.", "Niv. ${step.turbSev} / ${step.shearSev}")
                            MetricRow("Orage / CAPE", "${step.stormProbPct ?: 0} % / ${step.capeJkg ?: 0} J/kg")
                            MetricRow("BLH / LCL", "${step.blhFt ?: "—"} / ${step.lclFt ?: "—"} ft")
                        }
                    }
                }
                val perfCard: @Composable (Modifier) -> Unit = { mod ->
                    BentoCard(onClick = { onOpenDetails("carbu") }, modifier = mod) {
                        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text("Perfo, Carbu & Éphém.", fontWeight = FontWeight.Bold, fontSize = 13.5.sp)
                                Icon(AeroIcons.WbTwilight, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                            }
                            SunArcIndicator(briefing.ephemeris)
                            MetricRow("Alt. Densité / Pression", "${step.densityAlt.densityAltFt ?: "—"} / ${step.densityAlt.pressureAltFt ?: "—"} ft")
                            MetricRow("QNH / QFE est.", "${fmt1(step.qnhHpa)} / ${fmt1(step.qfeHpa)} hPa")
                            MetricRow("Givrage carbu", step.carbIcing.label.ifBlank { step.carbIcing.level })
                            MetricRow("Roulage décoll. est.", "${fmtSignedInt(step.perfEstimate.rollPctDelta, " %")}")
                            MetricRow("T / Td (écart)", "${fmt1(step.t2mC)} / ${fmt1(step.td2mC)} °C (${fmt1(step.spreadC)})")
                        }
                    }
                }

                if (twoCol) {
                    Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                        skyCard(Modifier.weight(1f))
                        perfCard(Modifier.weight(1f))
                    }
                } else {
                    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                        skyCard(Modifier.fillMaxWidth())
                        perfCard(Modifier.fillMaxWidth())
                    }
                }
            }
        }

        // 8. Alternates card
        if (briefing.alternates.isNotEmpty()) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Icon(AeroIcons.NearMe, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                        Text("Dégagements proches (< 50 NM)", fontWeight = FontWeight.Bold, fontSize = 14.sp)
                    }
                    briefing.alternates.forEach { alt ->
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(12.dp))
                                .clickable { onSelectAirport(alt.ident) }
                                .background(MaterialTheme.colorScheme.surface.copy(alpha = 0.42f))
                                .padding(horizontal = 10.dp, vertical = 8.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                    Text(alt.ident, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 13.sp)
                                    Text(alt.name, fontSize = 12.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                }
                                Text(
                                    "${fmt1(alt.distNm, " NM")} · Rel. ${fmtDir(alt.bearingTrue)} · Piste max ${alt.maxRunwayM ?: "—"} m ${if (alt.hasPaved == true) "(dur)" else "(herbe)"}",
                                    fontSize = 10.5.sp,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f),
                                )
                            }
                            FltCatBadge(alt.fltCat)
                        }
                    }
                }
            }
        }

        // 9. AdditionalInfos footer (mirrors TheMeteo)
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        Icon(AeroIcons.Info, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(16.dp))
                        Text("Source & accès O(1)", fontWeight = FontWeight.Bold, fontSize = 12.5.sp)
                    }
                    O1Badge("${briefing.model.byteRanges.totalBytes} octets", dark)
                }
                Text(
                    text = "${briefing.model.name} · Run ${briefing.model.runUtc} (${fmtAge(briefing.model.runAgeMin)}) · Maille (${briefing.model.gridY}, ${briefing.model.gridX}) · Orog. ${briefing.model.modelOrogM ?: "—"} m",
                    fontSize = 11.sp,
                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f),
                )
                Text(
                    text = briefing.sera.legal,
                    fontSize = 11.sp,
                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.70f),
                )
            }
        }

        Spacer(Modifier.height(12.dp))
    }
}

@Composable
private fun QfuSummaryAndEnds(
    bestQfu: RunwayWindEnd?,
    ends: List<RunwayWindEnd>,
    windKt: Double?,
    gustKt: Double?,
    maxXwindKt: Double,
    dark: Boolean,
) {
    Column(modifier = Modifier.fillMaxWidth(), verticalArrangement = Arrangement.spacedBy(6.dp)) {
        if (bestQfu != null) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    "Meilleur QFU : ${bestQfu.qfu} (${bestQfu.hdgMag.roundToInt()}°M)",
                    fontWeight = FontWeight.Bold,
                    fontSize = 13.5.sp,
                )
                Text(
                    "Vent ${fmt1(windKt)}${if (gustKt != null && gustKt > (windKt ?: 0.0)) " G${fmt1(gustKt)}" else ""} kt",
                    fontFamily = FontFamily.Monospace,
                    fontWeight = FontWeight.Bold,
                    fontSize = 12.sp,
                )
            }
        }
        ends.forEach { e ->
            val xwBad = e.crosswindKt > maxXwindKt || e.gustCrosswindKt > maxXwindKt
            val xwColor = if (xwBad) (if (dark) Color(0xFFF87171) else AeroNoGo) else MaterialTheme.colorScheme.onSecondaryContainer
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(
                        if (e.qfu == bestQfu?.qfu) MaterialTheme.colorScheme.primary.copy(alpha = 0.14f)
                        else MaterialTheme.colorScheme.surface.copy(alpha = 0.42f),
                        RoundedCornerShape(10.dp),
                    )
                    .padding(horizontal = 8.dp, vertical = 6.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text(e.qfu, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 12.sp)
                    if (e.isGrass) Icon(AeroIcons.Grass, null, tint = if (dark) Color(0xFF4ADE80) else AeroGo, modifier = Modifier.size(13.dp))
                    Text("${e.lengthM ?: "—"} m · ${e.hdgMag.roundToInt()}°M", fontSize = 10.5.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f))
                }
                Text(
                    text = "${if (e.headwindKt >= 0) "Face" else "Arr."} ${fmt1(kotlin.math.abs(e.headwindKt))} · Tr. ${fmt1(e.crosswindKt)}${e.crosswindSide} (G${fmt1(e.gustCrosswindKt)})",
                    fontFamily = FontFamily.Monospace,
                    fontSize = 10.5.sp,
                    fontWeight = if (xwBad) FontWeight.Bold else FontWeight.Normal,
                    color = xwColor,
                )
            }
        }
    }
}

@Composable
fun MetricRow(label: String, value: String) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(label, fontSize = 11.5.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f))
        Text(value, fontSize = 11.5.sp, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.SemiBold, textAlign = TextAlign.End)
    }
}

private fun weatherIconForSky(sky: AeroSkyKind): ImageVector = when (sky) {
    AeroSkyKind.SUNNY -> AeroIcons.WbSunny
    AeroSkyKind.CLEAR_NIGHT -> AeroIcons.Bedtime
    AeroSkyKind.CLOUDY -> AeroIcons.Cloud
    AeroSkyKind.FOGGY -> AeroIcons.Dehaze
    AeroSkyKind.RAINY -> AeroIcons.Umbrella
    AeroSkyKind.SNOWY -> AeroIcons.AcUnit
    AeroSkyKind.STORMY -> AeroIcons.Thunderstorm
}
