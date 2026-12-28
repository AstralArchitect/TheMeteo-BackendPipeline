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
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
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
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import fr.matthstudio.themeteo.aero.data.CompactStationObs
import fr.matthstudio.themeteo.aero.data.HourlyAeroStep
import fr.matthstudio.themeteo.aero.data.RouteBriefingResponse
import fr.matthstudio.themeteo.aero.data.RouteLeg
import fr.matthstudio.themeteo.aero.theme.AeroCaution
import fr.matthstudio.themeteo.aero.theme.AeroGo
import fr.matthstudio.themeteo.aero.theme.AeroNoGo
import fr.matthstudio.themeteo.aero.theme.BentoCard
import fr.matthstudio.themeteo.aero.theme.FltCatBadge
import fr.matthstudio.themeteo.aero.theme.O1Badge
import fr.matthstudio.themeteo.aero.theme.verdictColor
import fr.matthstudio.themeteo.aero.theme.verdictContainer
import fr.matthstudio.themeteo.aero.ui.components.ChartLegendSwatch
import fr.matthstudio.themeteo.aero.ui.components.GrametCrossSectionCanvas
import fr.matthstudio.themeteo.aero.ui.components.StatusPill
import fr.matthstudio.themeteo.aero.util.fmt1
import fr.matthstudio.themeteo.aero.util.fmtDir
import fr.matthstudio.themeteo.aero.util.fmtSigned1
import fr.matthstudio.themeteo.aero.util.fmtVis
import kotlin.math.roundToInt

@Composable
fun RouteScreen(
    fromIcao: String,
    toIcao: String,
    tasKt: Int,
    altFt: Int,
    depHourIdx: Int,
    stayHours: Int,
    availableHours: List<HourlyAeroStep>,
    routeData: RouteBriefingResponse?,
    loading: Boolean,
    error: String?,
    dark: Boolean,
    onPickFrom: () -> Unit,
    onPickTo: () -> Unit,
    onSwap: () -> Unit,
    onChangeTas: (Int) -> Unit,
    onChangeAlt: (Int) -> Unit,
    onChangeDepHour: (Int) -> Unit,
    onChangeStayHours: (Int) -> Unit,
    onCompute: () -> Unit,
    onComputeWithAlt: (Int) -> Unit,
    onSelectAlternateAirport: (String) -> Unit,
) {
    var tasText by remember(tasKt) { mutableStateOf(tasKt.toString()) }
    var altText by remember(altFt) { mutableStateOf(altFt.toString()) }
    var stayText by remember(stayHours) { mutableStateOf(stayHours.toString()) }
    var depMenuOpen by remember { mutableStateOf(false) }

    val heroShadow = Shadow(color = Color.Black.copy(alpha = 0.30f), offset = Offset(0f, 2f), blurRadius = 8f)
    val heroStyle = TextStyle(color = Color.White, shadow = heroShadow)

    Column(
        modifier = Modifier
            .fillMaxWidth()
            .verticalScroll(rememberScrollState())
            .padding(horizontal = 16.dp, vertical = 14.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        // Header
        Column(modifier = Modifier.fillMaxWidth(), horizontalAlignment = Alignment.CenterHorizontally) {
            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Icon(AeroIcons.AltRoute, null, tint = Color.White, modifier = Modifier.size(24.dp))
                Text("Route & GRAMET", style = heroStyle.copy(fontSize = 24.sp, fontWeight = FontWeight.Bold))
            }
            Text(
                "Aller-retour, comparateur d'altitudes & coupe verticale",
                style = heroStyle.copy(fontSize = 12.5.sp, color = Color.White.copy(alpha = 0.88f)),
            )
        }

        // Form BentoCard
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    OutlinedButton(
                        onClick = onPickFrom,
                        shape = RoundedCornerShape(14.dp),
                        modifier = Modifier.weight(1f),
                    ) {
                        Icon(AeroIcons.FlightTakeoff, null, modifier = Modifier.size(16.dp))
                        Spacer(Modifier.width(6.dp))
                        Text(fromIcao, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold)
                    }
                    IconButton(onClick = onSwap) {
                        Icon(AeroIcons.SwapHoriz, contentDescription = "Inverser départ et arrivée")
                    }
                    OutlinedButton(
                        onClick = onPickTo,
                        shape = RoundedCornerShape(14.dp),
                        modifier = Modifier.weight(1f),
                    ) {
                        Icon(AeroIcons.FlightLand, null, modifier = Modifier.size(16.dp))
                        Spacer(Modifier.width(6.dp))
                        Text(toIcao, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold)
                    }
                }

                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    OutlinedTextField(
                        value = tasText,
                        onValueChange = {
                            tasText = it
                            it.toIntOrNull()?.let { v -> if (v in 40..300) onChangeTas(v) }
                        },
                        label = { Text("VP / TAS (kt)") },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedTextField(
                        value = altText,
                        onValueChange = {
                            altText = it
                            it.toIntOrNull()?.let { v -> if (v in 500..18000) onChangeAlt(v) }
                        },
                        label = { Text("Alt. (ft)") },
                        singleLine = true,
                        modifier = Modifier.weight(1f),
                    )
                    OutlinedTextField(
                        value = stayText,
                        onValueChange = {
                            stayText = it
                            it.toIntOrNull()?.let { v -> if (v in 0..36) onChangeStayHours(v) }
                        },
                        label = { Text("Escale (h)") },
                        singleLine = true,
                        modifier = Modifier.weight(0.85f),
                    )
                }

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Box(modifier = Modifier.weight(1f)) {
                        val depLabel = availableHours.getOrNull(depHourIdx)?.let { "Départ H+${it.stepHour} (${it.validHhmmUtc})" } ?: "Départ H+$depHourIdx"
                        OutlinedButton(
                            onClick = { depMenuOpen = true },
                            shape = RoundedCornerShape(14.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text(depLabel, fontSize = 12.sp, maxLines = 1)
                        }
                        DropdownMenu(expanded = depMenuOpen, onDismissRequest = { depMenuOpen = false }) {
                            availableHours.forEachIndexed { idx, st ->
                                DropdownMenuItem(
                                    text = { Text("H+${st.stepHour} · ${st.dayLabel} ${st.validHhmmUtc}", fontFamily = FontFamily.Monospace, fontSize = 12.sp) },
                                    onClick = { onChangeDepHour(idx); depMenuOpen = false },
                                )
                            }
                        }
                    }

                    Button(
                        onClick = onCompute,
                        enabled = !loading,
                        shape = RoundedCornerShape(14.dp),
                    ) {
                        if (loading) {
                            CircularProgressIndicator(modifier = Modifier.size(16.dp), strokeWidth = 2.dp, color = MaterialTheme.colorScheme.onPrimary)
                            Spacer(Modifier.width(6.dp))
                        }
                        Text("Calculer la route")
                    }
                }

                if (error != null) {
                    Text(error, color = MaterialTheme.colorScheme.error, fontSize = 12.sp)
                }
            }
        }

        if (routeData == null) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(20.dp), horizontalAlignment = Alignment.CenterHorizontally) {
                    Text("Configurez un trajet A -> B puis cliquez sur « Calculer la route ».", fontSize = 13.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.8f))
                }
            }
            return@Column
        }

        // Roundtrip alert banner
        val rtCol = verdictColor(routeData.roundtripAlert.level, dark)
        BentoCard(modifier = Modifier.fillMaxWidth()) {
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(verdictContainer(routeData.roundtripAlert.level, dark).copy(alpha = 0.65f))
                    .padding(14.dp),
                verticalAlignment = Alignment.CenterVertically,
                horizontalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                Icon(AeroIcons.Warning, null, tint = rtCol, modifier = Modifier.size(20.dp))
                Text(routeData.roundtripAlert.message, fontSize = 12.5.sp, fontWeight = FontWeight.Medium)
            }
        }

        // Departure vs Arrival cards
        BoxWithConstraints(modifier = Modifier.fillMaxWidth()) {
            val twoCol = maxWidth >= 500.dp
            if (twoCol) {
                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                    StationCompactCard("Départ", routeData.departureObs, routeData.outbound.worstStatus, dark, Modifier.weight(1f))
                    StationCompactCard("Arrivée", routeData.arrivalObs, routeData.inbound.worstStatus, dark, Modifier.weight(1f))
                }
            } else {
                Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    StationCompactCard("Départ", routeData.departureObs, routeData.outbound.worstStatus, dark, Modifier.fillMaxWidth())
                    StationCompactCard("Arrivée", routeData.arrivalObs, routeData.inbound.worstStatus, dark, Modifier.fillMaxWidth())
                }
            }
        }

        // Cruise altitude comparator (clickable rows)
        if (routeData.outbound.altitudeComparison.isNotEmpty()) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("Comparateur d'altitudes (Aller)", fontWeight = FontWeight.Bold, fontSize = 14.5.sp)
                    Text("Touchez une ligne pour recalculer la route à cette altitude.", fontSize = 11.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.7f))
                    Column(
                        modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                        verticalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        Row(modifier = Modifier.padding(horizontal = 6.dp, vertical = 4.dp), horizontalArrangement = Arrangement.spacedBy(10.dp)) {
                            Text("Alt.", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(68.dp))
                            Text("Semi", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(38.dp))
                            Text("GS", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(56.dp))
                            Text("ETE", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(52.dp))
                            Text("Marge", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(62.dp))
                            Text("Nuag.", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(48.dp))
                            Text("Giv.", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(38.dp))
                            Text("Turb.", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(40.dp))
                            Text("Statut", fontSize = 10.5.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(74.dp))
                        }
                        routeData.outbound.altitudeComparison.forEach { row ->
                            Row(
                                modifier = Modifier
                                    .clip(RoundedCornerShape(10.dp))
                                    .background(
                                        if (row.isSelected) MaterialTheme.colorScheme.primary.copy(alpha = 0.16f)
                                        else MaterialTheme.colorScheme.surface.copy(alpha = 0.4f),
                                    )
                                    .clickable { onComputeWithAlt(row.altFt) }
                                    .padding(horizontal = 6.dp, vertical = 7.dp),
                                horizontalArrangement = Arrangement.spacedBy(10.dp),
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text("${row.altFt} ft", fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 11.5.sp, modifier = Modifier.width(68.dp))
                                Text(if (row.semicircularOk) "OK" else "NON", fontSize = 11.sp, color = if (row.semicircularOk) (if (dark) Color(0xFF4ADE80) else AeroGo) else (if (dark) Color(0xFFFBBF24) else AeroCaution), modifier = Modifier.width(38.dp))
                                Text("${fmt1(row.avgGsKt)}kt", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(56.dp))
                                Text("${row.eteMin}m", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(52.dp))
                                Text("${row.minClearanceFt} ft", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(62.dp))
                                Text("${row.cloudPctRoute}%", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(48.dp))
                                Text("${row.icingPoints}", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(38.dp))
                                Text("${row.worstTurb}", fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.width(40.dp))
                                Box(modifier = Modifier.width(74.dp)) { StatusPill(row.status, dark) }
                            }
                        }
                    }
                }
            }
        }

        // Outbound & Return GRAMET
        RouteLegCard("Aller", routeData.outbound, dark)
        RouteLegCard("Retour (escale ${fmt1(routeData.stayHours, " h")})", routeData.inbound, dark)

        // En-route alternates
        if (routeData.outbound.alternates.isNotEmpty()) {
            BentoCard(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        Icon(AeroIcons.NearMe, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(18.dp))
                        Text("Déroutements en route (+/- 20 NM)", fontWeight = FontWeight.Bold, fontSize = 14.sp)
                    }
                    routeData.outbound.alternates.forEach { alt ->
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(RoundedCornerShape(12.dp))
                                .clickable { onSelectAlternateAirport(alt.ident) }
                                .background(MaterialTheme.colorScheme.surface.copy(alpha = 0.42f))
                                .padding(horizontal = 10.dp, vertical = 8.dp),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Column(modifier = Modifier.weight(1f)) {
                                Text("${alt.ident} · ${alt.name}", fontWeight = FontWeight.SemiBold, fontSize = 12.5.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                                Text(
                                    "à ${fmt1(alt.alongTrackNm, " NM")} sur route · écart ${fmt1(alt.xtrackNm, " NM")} · piste max ${alt.maxRunwayM ?: "—"} m",
                                    fontSize = 11.sp,
                                    color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f),
                                )
                            }
                            Text("Ouvrir", fontSize = 11.5.sp, fontWeight = FontWeight.Bold, color = MaterialTheme.colorScheme.primary)
                        }
                    }
                }
            }
        }

        Spacer(Modifier.height(12.dp))
    }
}

@Composable
private fun StationCompactCard(
    role: String,
    obs: CompactStationObs,
    worstStatus: String,
    dark: Boolean,
    modifier: Modifier,
) {
    val m = obs.metar ?: obs.nearestMetar
    BentoCard(modifier = modifier) {
        Column(modifier = Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) {
            Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                Text("$role · ${obs.ident}", fontWeight = FontWeight.Bold, fontSize = 13.5.sp)
                StatusPill(worstStatus, dark)
            }
            if (m != null) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    FltCatBadge(m.fltCat)
                    Text(if (obs.metar != null) "METAR direct" else "Voisin ${m.icao}", fontSize = 11.sp, color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.72f))
                }
                Text(
                    "Vent ${m.wdirDisplay()}/${fmt1(m.wspdKt)}kt · Visi ${fmtVis(m.visM)} · QNH ${fmt1(m.qnhHpa)}",
                    fontFamily = FontFamily.Monospace,
                    fontSize = 11.sp,
                )
            } else {
                Text("Aucun METAR disponible.", fontSize = 11.5.sp)
            }
        }
    }
}

@Composable
private fun RouteLegCard(title: String, leg: RouteLeg, dark: Boolean) {
    var navOpen by remember(leg) { mutableStateOf(false) }

    BentoCard(modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Column(modifier = Modifier.weight(1f)) {
                    Text("$title : ${leg.from.ident} -> ${leg.to.ident}", fontWeight = FontWeight.Bold, fontSize = 15.sp)
                    Text(
                        "${leg.depHhmmUtc} -> ${leg.arrHhmmUtc} · ${fmt1(leg.distanceNm, " NM")} · R ${leg.trackTrueDeg}°V / ${leg.trackMagDeg}°M · ETE ${leg.eteMin} min",
                        fontSize = 11.sp,
                        fontFamily = FontFamily.Monospace,
                        color = MaterialTheme.colorScheme.onSecondaryContainer.copy(alpha = 0.75f),
                    )
                }
                StatusPill(leg.worstStatus, dark)
            }

            Row(
                modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Surface(shape = RoundedCornerShape(8.dp), color = MaterialTheme.colorScheme.surface.copy(alpha = 0.55f)) {
                    Text("GS moy. ${fmt1(leg.avgGsKt, " kt")} (face ${fmtSigned1(leg.meanHeadwindKt, " kt")})", fontSize = 11.sp, fontFamily = FontFamily.Monospace, modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp))
                }
                Surface(shape = RoundedCornerShape(8.dp), color = MaterialTheme.colorScheme.surface.copy(alpha = 0.55f)) {
                    val semiTxt = if (!leg.semicircular.applies) "Semi-circ. <3000 ft" else if (leg.semicircular.compliant) "Semi-circ. OK" else "Semi-circ. NON (${leg.semicircular.suggestedFt ?: "?"} ft)"
                    Text(semiTxt, fontSize = 11.sp, modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp))
                }
                O1Badge("${fmt1(leg.byteStats.totalKb, " Ko")}", dark)
            }

            GrametCrossSectionCanvas(leg = leg, dark = dark)

            Row(
                modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                ChartLegendSwatch(Color(0xFF475569), "Nuages")
                ChartLegendSwatch(Color(0xFFF59E0B), "Plafond")
                ChartLegendSwatch(Color(0xFF38BDF8), "Givrage")
                ChartLegendSwatch(Color(0xFF0EA5E9), "Iso 0°C")
                ChartLegendSwatch(Color(0xFF22C55E), "Croisière")
                ChartLegendSwatch(Color(0xFF785A3D), "Relief")
            }

            // Collapsible navlog
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .clip(RoundedCornerShape(10.dp))
                    .clickable { navOpen = !navOpen }
                    .background(MaterialTheme.colorScheme.surface.copy(alpha = 0.42f))
                    .padding(horizontal = 10.dp, vertical = 8.dp),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text("Log de navigation point par point (${leg.points.size} pts)", fontWeight = FontWeight.SemiBold, fontSize = 12.5.sp)
                Icon(if (navOpen) AeroIcons.ExpandLess else AeroIcons.ExpandMore, null)
            }

            if (navOpen) {
                Column(modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState())) {
                    Row(modifier = Modifier.padding(vertical = 4.dp), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        Text("Dist.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(50.dp))
                        Text("UTC", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(54.dp))
                        Text("Rel.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(52.dp))
                        Text("Plaf. AGL", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(74.dp))
                        Text("Iso 0°", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(54.dp))
                        Text("Vent cr.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(68.dp))
                        Text("Der.", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(46.dp))
                        Text("GS", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(48.dp))
                        Text("QNH", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(50.dp))
                        Text("Statut", fontSize = 10.sp, fontWeight = FontWeight.Bold, modifier = Modifier.width(68.dp))
                    }
                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                    leg.points.forEach { p ->
                        Row(
                            modifier = Modifier.padding(vertical = 4.dp),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text("${fmt1(p.distNm)}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(50.dp))
                            Text(p.validHhmmUtc, fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(54.dp))
                            Text("${p.orogFt}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(52.dp))
                            Text(if (p.ceilingHighFt != null) "${p.ceilingLowFt ?: 0}-${p.ceilingHighFt}" else ">10k", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(74.dp))
                            Text(p.iso0Ft?.toString() ?: "Sol", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(54.dp))
                            Text("${fmtDir(p.cruiseWindDir)}/${(p.cruiseWindKt ?: 0.0).roundToInt()}", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(68.dp))
                            Text("${fmtSigned1(p.wcaDeg)}°", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(46.dp))
                            Text("${p.gsKt.roundToInt()}kt", fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(48.dp))
                            Text(fmt1(p.qnhHpa), fontFamily = FontFamily.Monospace, fontSize = 10.5.sp, modifier = Modifier.width(50.dp))
                            Box(modifier = Modifier.width(68.dp)) { StatusPill(p.verdict, dark) }
                        }
                    }
                }
            }
        }
    }
}
