package fr.matthstudio.themeteo.aero.ui.components

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Checkbox
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.compose.ui.window.Dialog
import fr.matthstudio.themeteo.aero.data.AeroApiClient
import fr.matthstudio.themeteo.aero.data.AirportBriefingResponse
import fr.matthstudio.themeteo.aero.data.AirportInfo
import fr.matthstudio.themeteo.aero.data.HourlyAeroStep
import fr.matthstudio.themeteo.aero.data.PilotPreset
import fr.matthstudio.themeteo.aero.theme.AeroThemeMode
import kotlinx.coroutines.delay

val QUICK_AIRFIELDS = listOf("LFPN", "LFLL", "LFBI", "LFMN", "LFKJ", "LFNG")

/**
 * TheMeteo LocationManagementSheet equivalent for selecting airfields / ULM strips.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun AirfieldPickerSheet(
    title: String = "Choisir un aérodrome",
    onSelect: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var query by remember { mutableStateOf("") }
    var results by remember { mutableStateOf<List<AirportInfo>>(emptyList()) }
    var loading by remember { mutableStateOf(false) }

    LaunchedEffect(query) {
        delay(120)
        loading = true
        runCatching { AeroApiClient.searchAirports(query, limit = 24) }
            .onSuccess { results = it.results }
        loading = false
    }

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 20.dp)
                .padding(bottom = 24.dp),
        ) {
            Text(title, style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)
            Spacer(Modifier.height(10.dp))

            OutlinedTextField(
                value = query,
                onValueChange = { query = it },
                placeholder = { Text("OACI, nom ou ville (LFLL, Lyon, herbe…)") },
                leadingIcon = { Icon(AeroIcons.Search, contentDescription = null) },
                trailingIcon = {
                    if (query.isNotEmpty()) {
                        IconButton(onClick = { query = "" }) {
                            Icon(AeroIcons.Close, contentDescription = "Effacer")
                        }
                    }
                },
                singleLine = true,
                shape = RoundedCornerShape(16.dp),
                modifier = Modifier.fillMaxWidth(),
            )

            Spacer(Modifier.height(10.dp))
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                QUICK_AIRFIELDS.forEach { icao ->
                    FilterChip(
                        selected = false,
                        onClick = { onSelect(icao); onDismiss() },
                        label = { Text(icao, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold) },
                        leadingIcon = {
                            if (icao == "LFNG") Icon(AeroIcons.Grass, null, modifier = Modifier.size(16.dp))
                            else Icon(AeroIcons.Flight, null, modifier = Modifier.size(16.dp))
                        },
                    )
                }
            }

            Spacer(Modifier.height(8.dp))
            if (loading && results.isEmpty()) {
                Text("Recherche en cours…", color = MaterialTheme.colorScheme.onSurfaceVariant, fontSize = 13.sp)
            }

            LazyColumn(
                modifier = Modifier
                    .fillMaxWidth()
                    .heightIn(max = 380.dp),
            ) {
                items(results, key = { it.id.ifEmpty { it.ident } }) { ap ->
                    val rwyMax = ap.runways.maxOfOrNull { it.lengthM ?: 0 } ?: 0
                    val allGrass = ap.runways.isNotEmpty() && ap.runways.all { it.isGrass }
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clickable {
                                onSelect(ap.ident)
                                onDismiss()
                            }
                            .padding(vertical = 10.dp, horizontal = 4.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                                Text(ap.ident, fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Bold, fontSize = 14.sp)
                                Text(ap.country, color = MaterialTheme.colorScheme.onSurfaceVariant, fontSize = 11.sp)
                                if (allGrass) {
                                    Icon(AeroIcons.Grass, null, tint = MaterialTheme.colorScheme.primary, modifier = Modifier.size(14.dp))
                                }
                            }
                            Text(
                                text = listOfNotNull(ap.name, ap.municipality.takeIf { it.isNotBlank() }).joinToString(" · "),
                                fontSize = 12.sp,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 1,
                            )
                        }
                        if (rwyMax > 0) {
                            Text("${rwyMax} m", fontFamily = FontFamily.Monospace, fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        }
                    }
                    HorizontalDivider(color = MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.4f))
                }
            }
        }
    }
}

/**
 * Settings / Pilot profile / Personal limits / Theme sheet styled like TheMeteo SettingsActivity.
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsProfileSheet(
    presets: List<PilotPreset>,
    currentPresetId: String,
    currentLimits: PilotPreset,
    themeMode: AeroThemeMode,
    onChangeTheme: (AeroThemeMode) -> Unit,
    onApplyPresetAndLimits: (presetId: String, overrides: Map<String, String>) -> Unit,
    onResetPreset: (presetId: String) -> Unit,
    onDismiss: () -> Unit,
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
    var selPreset by remember(currentPresetId) { mutableStateOf(currentPresetId) }
    var maxWind by remember(currentLimits) { mutableStateOf(currentLimits.maxWindKt.toInt().toString()) }
    var maxGust by remember(currentLimits) { mutableStateOf(currentLimits.maxGustKt.toInt().toString()) }
    var maxXwind by remember(currentLimits) { mutableStateOf(currentLimits.maxXwindKt.toInt().toString()) }
    var minCeil by remember(currentLimits) { mutableStateOf(currentLimits.minCeilingFt.toInt().toString()) }
    var minVis by remember(currentLimits) { mutableStateOf(currentLimits.minVisM.toInt().toString()) }
    var maxStorm by remember(currentLimits) { mutableStateOf(currentLimits.maxStormPct.toInt().toString()) }
    var maxTurb by remember(currentLimits) { mutableStateOf(currentLimits.maxTurbSev.toInt().toString()) }
    var allowIce by remember(currentLimits) { mutableStateOf(currentLimits.allowIcing) }
    var allowNight by remember(currentLimits) { mutableStateOf(currentLimits.allowNight) }

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        shape = RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .verticalScroll(rememberScrollState())
                .padding(horizontal = 20.dp)
                .padding(bottom = 28.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text("Profil pilote, limites & thème", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)

            // Theme selector
            Text("Apparence", style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.primary)
            Row(
                modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                AeroThemeMode.entries.forEach { m ->
                    FilterChip(
                        selected = themeMode == m,
                        onClick = { onChangeTheme(m) },
                        label = { Text(m.label, fontSize = 12.sp) },
                    )
                }
            }

            // Preset selector
            Text("Profil machine / pilote", style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.primary)
            Row(
                modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(6.dp),
            ) {
                presets.forEach { p ->
                    FilterChip(
                        selected = selPreset == p.id,
                        onClick = {
                            selPreset = p.id
                            maxWind = p.maxWindKt.toInt().toString()
                            maxGust = p.maxGustKt.toInt().toString()
                            maxXwind = p.maxXwindKt.toInt().toString()
                            minCeil = p.minCeilingFt.toInt().toString()
                            minVis = p.minVisM.toInt().toString()
                            maxStorm = p.maxStormPct.toInt().toString()
                            maxTurb = p.maxTurbSev.toInt().toString()
                            allowIce = p.allowIcing
                            allowNight = p.allowNight
                        },
                        label = { Text(p.label, fontSize = 12.sp) },
                    )
                }
            }

            Text("Limites personnelles (GO / VIGILANCE / NO-GO)", style = MaterialTheme.typography.labelLarge, color = MaterialTheme.colorScheme.primary)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                OutlinedTextField(maxWind, { maxWind = it }, label = { Text("Vent (kt)") }, singleLine = true, modifier = Modifier.weight(1f))
                OutlinedTextField(maxGust, { maxGust = it }, label = { Text("Rafale (kt)") }, singleLine = true, modifier = Modifier.weight(1f))
                OutlinedTextField(maxXwind, { maxXwind = it }, label = { Text("Travers (kt)") }, singleLine = true, modifier = Modifier.weight(1f))
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                OutlinedTextField(minCeil, { minCeil = it }, label = { Text("Plafond (ft)") }, singleLine = true, modifier = Modifier.weight(1f))
                OutlinedTextField(minVis, { minVis = it }, label = { Text("Visi (m)") }, singleLine = true, modifier = Modifier.weight(1f))
            }
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), modifier = Modifier.fillMaxWidth()) {
                OutlinedTextField(maxStorm, { maxStorm = it }, label = { Text("Orage (%)") }, singleLine = true, modifier = Modifier.weight(1f))
                OutlinedTextField(maxTurb, { maxTurb = it }, label = { Text("Turb (0–3)") }, singleLine = true, modifier = Modifier.weight(1f))
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = allowIce, onCheckedChange = { allowIce = it })
                Text("Tolérer givrage cellule", fontSize = 13.sp)
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(checked = allowNight, onCheckedChange = { allowNight = it })
                Text("VFR Nuit autorisé", fontSize = 13.sp)
            }

            Row(horizontalArrangement = Arrangement.spacedBy(10.dp), modifier = Modifier.fillMaxWidth()) {
                OutlinedButton(
                    onClick = { onResetPreset(selPreset); onDismiss() },
                    modifier = Modifier.weight(1f),
                ) { Text("Réinitialiser") }
                Button(
                    onClick = {
                        onApplyPresetAndLimits(
                            selPreset,
                            mapOf(
                                "max_wind_kt" to maxWind,
                                "max_gust_kt" to maxGust,
                                "max_xwind_kt" to maxXwind,
                                "min_ceiling_ft" to minCeil,
                                "min_vis_m" to minVis,
                                "max_storm_pct" to maxStorm,
                                "max_turb_sev" to maxTurb,
                                "allow_icing" to allowIce.toString(),
                                "allow_night" to allowNight.toString(),
                            ),
                        )
                        onDismiss()
                    },
                    modifier = Modifier.weight(1f),
                ) { Text("Appliquer") }
            }
        }
    }
}

/**
 * Rounded 32dp vigilance details dialog styled after TheMeteo VigilanceDetailsDialog.
 */
@Composable
fun AlertsDetailsDialog(
    briefing: AirportBriefingResponse,
    step: HourlyAeroStep,
    dark: Boolean,
    onDismiss: () -> Unit,
) {
    Dialog(onDismissRequest = onDismiss) {
        Surface(
            shape = RoundedCornerShape(32.dp),
            color = MaterialTheme.colorScheme.surface,
            tonalElevation = 6.dp,
            modifier = Modifier.fillMaxWidth(),
        ) {
            Column(
                modifier = Modifier
                    .padding(22.dp)
                    .verticalScroll(rememberScrollState()),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    Icon(AeroIcons.Warning, null, tint = MaterialTheme.colorScheme.primary)
                    Text("Alertes & motifs (H+${step.stepHour})", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.Bold)
                }

                step.reasons.forEach { r ->
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .background(MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.55f), RoundedCornerShape(14.dp))
                            .padding(10.dp),
                        horizontalArrangement = Arrangement.spacedBy(8.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        StatusPill(r.severity, dark)
                        Text(r.text, fontSize = 12.5.sp, modifier = Modifier.weight(1f))
                    }
                }

                val frSigs = briefing.live.sigmets.filter { it.isFrance }
                if (frSigs.isNotEmpty()) {
                    Text("SIGMET France actifs (${frSigs.size})", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    frSigs.forEach { s ->
                        Surface(
                            color = MaterialTheme.colorScheme.errorContainer.copy(alpha = 0.6f),
                            shape = RoundedCornerShape(12.dp),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text(s.raw, fontFamily = FontFamily.Monospace, fontSize = 11.sp, modifier = Modifier.padding(10.dp))
                        }
                    }
                }

                if (briefing.sunGlare.isNotEmpty()) {
                    Text("Éblouissement solaire", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    briefing.sunGlare.forEach { g -> Text("• ${g.label}", fontSize = 12.sp) }
                }

                Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
                    TextButton(onClick = onDismiss) { Text("Fermer") }
                }
            }
        }
    }
}
