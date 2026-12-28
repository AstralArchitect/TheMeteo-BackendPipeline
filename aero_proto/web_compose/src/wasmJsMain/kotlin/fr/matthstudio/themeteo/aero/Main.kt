package fr.matthstudio.themeteo.aero

import fr.matthstudio.themeteo.aero.ui.components.AeroIcons
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.widthIn
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.ExperimentalComposeUiApi
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.ComposeViewport
import fr.matthstudio.themeteo.aero.data.AeroApiClient
import fr.matthstudio.themeteo.aero.data.AirportBriefingResponse
import fr.matthstudio.themeteo.aero.data.PilotPreset
import fr.matthstudio.themeteo.aero.data.RouteBriefingResponse
import fr.matthstudio.themeteo.aero.theme.AeroSkyKind
import fr.matthstudio.themeteo.aero.theme.AeroThemeMode
import fr.matthstudio.themeteo.aero.theme.BentoCard
import fr.matthstudio.themeteo.aero.theme.BlurredBackground
import fr.matthstudio.themeteo.aero.theme.TheMeteoAeroTheme
import fr.matthstudio.themeteo.aero.theme.isThemeDark
import fr.matthstudio.themeteo.aero.ui.components.AirfieldPickerSheet
import fr.matthstudio.themeteo.aero.ui.components.AlertsDetailsDialog
import fr.matthstudio.themeteo.aero.ui.components.SettingsProfileSheet
import fr.matthstudio.themeteo.aero.ui.screens.DetailsScreen
import fr.matthstudio.themeteo.aero.ui.screens.RouteScreen
import fr.matthstudio.themeteo.aero.ui.screens.TerrainScreen
import fr.matthstudio.themeteo.aero.util.skyKindForStep
import kotlinx.browser.document
import kotlinx.coroutines.launch

private enum class AppTab(val label: String) {
    TERRAIN("Terrain"),
    ROUTE("Route"),
    DETAILS("Détails"),
}

private enum class PickerTarget { MAIN, ROUTE_FROM, ROUTE_TO }

@OptIn(ExperimentalComposeUiApi::class)
fun main() {
    ComposeViewport(document.body!!) {
        TheMeteoAeroApp()
    }
}

@Composable
private fun TheMeteoAeroApp() {
    val scope = rememberCoroutineScope()

    var presets by remember { mutableStateOf<List<PilotPreset>>(emptyList()) }
    var presetId by remember { mutableStateOf("ulm_multiaxe") }
    var limitOverrides by remember { mutableStateOf<Map<String, String>>(emptyMap()) }
    var themeMode by remember { mutableStateOf(AeroThemeMode.WEATHER) }

    var currentIcao by remember { mutableStateOf("LFPN") }
    var selectedHourIdx by remember { mutableStateOf(0) }
    var briefing by remember { mutableStateOf<AirportBriefingResponse?>(null) }
    var loading by remember { mutableStateOf(true) }
    var error by remember { mutableStateOf<String?>(null) }

    var routeFrom by remember { mutableStateOf("LFPN") }
    var routeTo by remember { mutableStateOf("LFLL") }
    var routeTasKt by remember { mutableStateOf(95) }
    var routeAltFt by remember { mutableStateOf(4500) }
    var routeDepHourIdx by remember { mutableStateOf(0) }
    var routeStayHours by remember { mutableStateOf(3) }
    var routeData by remember { mutableStateOf<RouteBriefingResponse?>(null) }
    var routeLoading by remember { mutableStateOf(false) }
    var routeError by remember { mutableStateOf<String?>(null) }

    var activeTab by remember { mutableStateOf(AppTab.TERRAIN) }
    var detailInitialSection by remember { mutableStateOf<String?>(null) }
    var pickerTarget by remember { mutableStateOf<PickerTarget?>(null) }
    var showSettings by remember { mutableStateOf(false) }
    var showAlertsDialog by remember { mutableStateOf(false) }

    fun loadAirport(icao: String, hourOverride: Int? = null, pId: String = presetId, overrides: Map<String, String> = limitOverrides) {
        scope.launch {
            loading = true
            error = null
            runCatching {
                AeroApiClient.getAirportBriefing(
                    ident = icao,
                    preset = pId,
                    overrides = overrides,
                    hourIdx = hourOverride,
                )
            }.onSuccess { resp ->
                briefing = resp
                currentIcao = resp.airport.ident
                selectedHourIdx = hourOverride ?: resp.selectedHourIdx
                if (routeDepHourIdx == 0) routeDepHourIdx = resp.selectedHourIdx
            }.onFailure { t ->
                error = t.message ?: "Erreur de chargement du terrain $icao"
            }
            loading = false
        }
    }

    fun computeRoute(
        fromId: String = routeFrom,
        toId: String = routeTo,
        tas: Int = routeTasKt,
        alt: Int = routeAltFt,
        depIdx: Int = routeDepHourIdx,
        stayH: Int = routeStayHours,
    ) {
        scope.launch {
            routeLoading = true
            routeError = null
            runCatching {
                AeroApiClient.getRouteBriefing(
                    fromId = fromId,
                    toId = toId,
                    tasKt = tas,
                    altFt = alt,
                    depHourIdx = depIdx,
                    stayHours = stayH,
                    preset = presetId,
                    overrides = limitOverrides,
                )
            }.onSuccess { resp ->
                routeData = resp
            }.onFailure { t ->
                routeError = t.message ?: "Erreur lors du calcul de la route"
            }
            routeLoading = false
        }
    }

    // Hide initial HTML loading overlay & bootstrap data
    LaunchedEffect(Unit) {
        document.getElementById("loading-overlay")?.let { el ->
            el.setAttribute("style", "display:none;")
        }
        runCatching { AeroApiClient.getPresets() }
            .onSuccess { presets = it.presets }
        loadAirport("LFPN")
    }

    val currentStep = briefing?.hourly?.getOrNull(selectedHourIdx)
    val skyKind = skyKindForStep(currentStep)
    val isNight = currentStep?.isAeroNight ?: false
    val dark = isThemeDark(themeMode, isNight)

    TheMeteoAeroTheme(themeMode = themeMode, skyKind = skyKind, isNight = isNight) {
        Box(modifier = Modifier.fillMaxSize()) {
            BlurredBackground(
                skyKind = if (themeMode == AeroThemeMode.DARK) AeroSkyKind.CLEAR_NIGHT else skyKind,
                isNight = when (themeMode) {
                    AeroThemeMode.LIGHT -> false
                    AeroThemeMode.DARK, AeroThemeMode.COCKPIT_NIGHT -> true
                    AeroThemeMode.WEATHER -> isNight
                },
                isCockpitNight = themeMode == AeroThemeMode.COCKPIT_NIGHT,
            )

            Scaffold(
                containerColor = Color.Transparent,
                bottomBar = {
                    NavigationBar(
                        containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.88f),
                        tonalElevation = 8.dp,
                    ) {
                        NavigationBarItem(
                            selected = activeTab == AppTab.TERRAIN,
                            onClick = { activeTab = AppTab.TERRAIN },
                            icon = { Icon(AeroIcons.Flight, contentDescription = null) },
                            label = { Text(AppTab.TERRAIN.label) },
                        )
                        NavigationBarItem(
                            selected = activeTab == AppTab.ROUTE,
                            onClick = {
                                activeTab = AppTab.ROUTE
                                if (routeData == null && !routeLoading) {
                                    routeFrom = currentIcao
                                    computeRoute(fromId = currentIcao)
                                }
                            },
                            icon = { Icon(AeroIcons.AltRoute, contentDescription = null) },
                            label = { Text(AppTab.ROUTE.label) },
                        )
                        NavigationBarItem(
                            selected = activeTab == AppTab.DETAILS,
                            onClick = { activeTab = AppTab.DETAILS },
                            icon = { Icon(AeroIcons.Analytics, contentDescription = null) },
                            label = { Text(AppTab.DETAILS.label) },
                        )
                    }
                },
            ) { innerPadding ->
                Box(
                    modifier = Modifier
                        .fillMaxSize()
                        .padding(innerPadding),
                    contentAlignment = Alignment.TopCenter,
                ) {
                    Box(modifier = Modifier.widthIn(max = 820.dp).fillMaxWidth()) {
                        val b = briefing
                        when {
                            b == null && loading -> {
                                Column(
                                    modifier = Modifier.fillMaxSize(),
                                    verticalArrangement = Arrangement.Center,
                                    horizontalAlignment = Alignment.CenterHorizontally,
                                ) {
                                    CircularProgressIndicator(color = Color.White)
                                    Spacer(Modifier.height(12.dp))
                                    Text("Chargement du briefing AROME…", color = Color.White)
                                }
                            }
                            b == null && error != null -> {
                                BentoCard(modifier = Modifier.padding(20.dp).fillMaxWidth()) {
                                    Column(
                                        modifier = Modifier.padding(20.dp),
                                        verticalArrangement = Arrangement.spacedBy(10.dp),
                                        horizontalAlignment = Alignment.CenterHorizontally,
                                    ) {
                                        Text(error ?: "Erreur inconnue", color = MaterialTheme.colorScheme.error)
                                        Button(onClick = { loadAirport(currentIcao) }) { Text("Réessayer") }
                                    }
                                }
                            }
                            b != null -> {
                                when (activeTab) {
                                    AppTab.TERRAIN -> TerrainScreen(
                                        briefing = b,
                                        selectedHourIdx = selectedHourIdx,
                                        dark = dark,
                                        onSelectHour = { selectedHourIdx = it },
                                        onSelectAirport = { loadAirport(it) },
                                        onOpenPicker = { pickerTarget = PickerTarget.MAIN },
                                        onOpenSettings = { showSettings = true },
                                        onOpenAlertsDialog = { showAlertsDialog = true },
                                        onOpenRoute = {
                                            routeFrom = b.airport.ident
                                            activeTab = AppTab.ROUTE
                                            computeRoute(fromId = b.airport.ident)
                                        },
                                        onOpenDetails = { sec ->
                                            detailInitialSection = sec
                                            activeTab = AppTab.DETAILS
                                        },
                                    )
                                    AppTab.ROUTE -> RouteScreen(
                                        fromIcao = routeFrom,
                                        toIcao = routeTo,
                                        tasKt = routeTasKt,
                                        altFt = routeAltFt,
                                        depHourIdx = routeDepHourIdx,
                                        stayHours = routeStayHours,
                                        availableHours = b.hourly,
                                        routeData = routeData,
                                        loading = routeLoading,
                                        error = routeError,
                                        dark = dark,
                                        onPickFrom = { pickerTarget = PickerTarget.ROUTE_FROM },
                                        onPickTo = { pickerTarget = PickerTarget.ROUTE_TO },
                                        onSwap = {
                                            val tmp = routeFrom
                                            routeFrom = routeTo
                                            routeTo = tmp
                                        },
                                        onChangeTas = { routeTasKt = it },
                                        onChangeAlt = { routeAltFt = it },
                                        onChangeDepHour = { routeDepHourIdx = it },
                                        onChangeStayHours = { routeStayHours = it },
                                        onCompute = { computeRoute() },
                                        onComputeWithAlt = { newAlt ->
                                            routeAltFt = newAlt
                                            computeRoute(alt = newAlt)
                                        },
                                        onSelectAlternateAirport = { ident ->
                                            loadAirport(ident)
                                            activeTab = AppTab.TERRAIN
                                        },
                                    )
                                    AppTab.DETAILS -> DetailsScreen(
                                        briefing = b,
                                        selectedHourIdx = selectedHourIdx,
                                        initialSectionId = detailInitialSection,
                                        dark = dark,
                                        onSelectHour = { selectedHourIdx = it },
                                    )
                                }
                            }
                        }
                    }
                }
            }

            // Sheets & Dialogs
            pickerTarget?.let { target ->
                val title = when (target) {
                    PickerTarget.MAIN -> "Choisir un aérodrome"
                    PickerTarget.ROUTE_FROM -> "Aérodrome de départ"
                    PickerTarget.ROUTE_TO -> "Aérodrome d'arrivée"
                }
                AirfieldPickerSheet(
                    title = title,
                    onSelect = { icao ->
                        when (target) {
                            PickerTarget.MAIN -> loadAirport(icao)
                            PickerTarget.ROUTE_FROM -> routeFrom = icao
                            PickerTarget.ROUTE_TO -> routeTo = icao
                        }
                    },
                    onDismiss = { pickerTarget = null },
                )
            }

            if (showSettings && briefing != null) {
                SettingsProfileSheet(
                    presets = presets,
                    currentPresetId = presetId,
                    currentLimits = briefing!!.limits,
                    themeMode = themeMode,
                    onChangeTheme = { themeMode = it },
                    onApplyPresetAndLimits = { pId, overrides ->
                        presetId = pId
                        limitOverrides = overrides
                        loadAirport(currentIcao, hourOverride = selectedHourIdx, pId = pId, overrides = overrides)
                        if (routeData != null) computeRoute()
                    },
                    onResetPreset = { pId ->
                        presetId = pId
                        limitOverrides = emptyMap()
                        loadAirport(currentIcao, hourOverride = selectedHourIdx, pId = pId, overrides = emptyMap())
                    },
                    onDismiss = { showSettings = false },
                )
            }

            if (showAlertsDialog && briefing != null && currentStep != null) {
                AlertsDetailsDialog(
                    briefing = briefing!!,
                    step = currentStep,
                    dark = dark,
                    onDismiss = { showAlertsDialog = false },
                )
            }
        }
    }
}
