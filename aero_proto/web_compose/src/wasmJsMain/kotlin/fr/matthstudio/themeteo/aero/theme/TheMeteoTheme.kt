package fr.matthstudio.themeteo.aero.theme

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.ColorScheme
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp

enum class AeroThemeMode(val label: String) {
    WEATHER("Météo dynamique"),
    LIGHT("Clair"),
    DARK("Sombre"),
    COCKPIT_NIGHT("Cockpit Nuit"),
}

enum class AeroSkyKind {
    SUNNY,
    CLEAR_NIGHT,
    CLOUDY,
    FOGGY,
    RAINY,
    SNOWY,
    STORMY,
}

private val lightScheme = lightColorScheme(
    primary = primaryLight,
    onPrimary = onPrimaryLight,
    primaryContainer = primaryContainerLight,
    onPrimaryContainer = onPrimaryContainerLight,
    secondary = secondaryLight,
    onSecondary = onSecondaryLight,
    secondaryContainer = secondaryContainerLight,
    onSecondaryContainer = onSecondaryContainerLight,
    tertiary = tertiaryLight,
    onTertiary = onTertiaryLight,
    tertiaryContainer = tertiaryContainerLight,
    onTertiaryContainer = onTertiaryContainerLight,
    error = errorLight,
    onError = onErrorLight,
    errorContainer = errorContainerLight,
    onErrorContainer = onErrorContainerLight,
    background = backgroundLight,
    onBackground = onBackgroundLight,
    surface = surfaceLight,
    onSurface = onSurfaceLight,
    surfaceVariant = surfaceVariantLight,
    onSurfaceVariant = onSurfaceVariantLight,
    outline = outlineLight,
    outlineVariant = outlineVariantLight,
    scrim = scrimLight,
    inverseSurface = inverseSurfaceLight,
    inverseOnSurface = inverseOnSurfaceLight,
    inversePrimary = inversePrimaryLight,
    surfaceDim = surfaceDimLight,
    surfaceBright = surfaceBrightLight,
    surfaceContainerLowest = surfaceContainerLowestLight,
    surfaceContainerLow = surfaceContainerLowLight,
    surfaceContainer = surfaceContainerLight,
    surfaceContainerHigh = surfaceContainerHighLight,
    surfaceContainerHighest = surfaceContainerHighestLight,
)

private val darkScheme = darkColorScheme(
    primary = primaryDark,
    onPrimary = onPrimaryDark,
    primaryContainer = primaryContainerDark,
    onPrimaryContainer = onPrimaryContainerDark,
    secondary = secondaryDark,
    onSecondary = onSecondaryDark,
    secondaryContainer = secondaryContainerDark,
    onSecondaryContainer = onSecondaryContainerDark,
    tertiary = tertiaryDark,
    onTertiary = onTertiaryDark,
    tertiaryContainer = tertiaryContainerDark,
    onTertiaryContainer = onTertiaryContainerDark,
    error = errorDark,
    onError = onErrorDark,
    errorContainer = errorContainerDark,
    onErrorContainer = onErrorContainerDark,
    background = backgroundDark,
    onBackground = onBackgroundDark,
    surface = surfaceDark,
    onSurface = onSurfaceDark,
    surfaceVariant = surfaceVariantDark,
    onSurfaceVariant = onSurfaceVariantDark,
    outline = outlineDark,
    outlineVariant = outlineVariantDark,
    scrim = scrimDark,
    inverseSurface = inverseSurfaceDark,
    inverseOnSurface = inverseOnSurfaceDark,
    inversePrimary = inversePrimaryDark,
    surfaceDim = surfaceDimDark,
    surfaceBright = surfaceBrightDark,
    surfaceContainerLowest = surfaceContainerLowestDark,
    surfaceContainerLow = surfaceContainerLowDark,
    surfaceContainer = surfaceContainerDark,
    surfaceContainerHigh = surfaceContainerHighDark,
    surfaceContainerHighest = surfaceContainerHighestDark,
)

private val cockpitNightScheme = darkColorScheme(
    primary = Color(0xFFFB7185),
    onPrimary = Color(0xFF2B020B),
    primaryContainer = Color(0xFF4C0D1A),
    onPrimaryContainer = Color(0xFFFFCDD2),
    secondary = Color(0xFFD69E9E),
    onSecondary = Color(0xFF2E1417),
    secondaryContainer = Color(0xFF1F1114),
    onSecondaryContainer = Color(0xFFF3C6C6),
    tertiary = Color(0xFFFCD34D),
    onTertiary = Color(0xFF2A1C00),
    tertiaryContainer = Color(0xFF3E2908),
    onTertiaryContainer = Color(0xFFFDE68A),
    error = Color(0xFFF87171),
    onError = Color(0xFF3B080A),
    errorContainer = Color(0xFF4A1014),
    onErrorContainer = Color(0xFFFECACA),
    background = Color(0xFF090B0E),
    onBackground = Color(0xFFF3C6C6),
    surface = Color(0xFF0F1116),
    onSurface = Color(0xFFF3C6C6),
    surfaceVariant = Color(0xFF2B1B1E),
    onSurfaceVariant = Color(0xFFC09292),
    outline = Color(0xFF6B3E44),
    outlineVariant = Color(0xFF3D2226),
)

fun weatherColorScheme(sky: AeroSkyKind, dark: Boolean): ColorScheme = when (sky) {
    AeroSkyKind.SUNNY -> if (dark) darkScheme.copy(
        primary = primarySunnyDark,
        onPrimary = onPrimarySunnyDark,
        primaryContainer = primaryContainerSunnyDark,
        onPrimaryContainer = onPrimaryContainerSunnyDark,
        secondary = secondarySunnyDark,
        secondaryContainer = secondaryContainerSunnyDark,
        onSecondaryContainer = onSecondaryContainerSunnyDark,
        background = backgroundSunnyDark,
        surface = backgroundSunnyDark,
    ) else lightScheme.copy(
        primary = primarySunnyLight,
        primaryContainer = primaryContainerSunnyLight,
        onPrimaryContainer = onPrimaryContainerSunnyLight,
        secondary = secondarySunnyLight,
        secondaryContainer = secondaryContainerSunnyLight,
        onSecondaryContainer = onSecondaryContainerSunnyLight,
        tertiary = tertiarySunnyLight,
        tertiaryContainer = tertiaryContainerSunnyLight,
        onTertiaryContainer = onTertiaryContainerSunnyLight,
        background = backgroundSunnyLight,
        surface = backgroundSunnyLight,
    )
    AeroSkyKind.CLEAR_NIGHT -> if (dark) darkScheme.copy(
        primary = primaryNightDark,
        onPrimary = onPrimaryNightDark,
        primaryContainer = primaryContainerNightDark,
        onPrimaryContainer = onPrimaryContainerNightDark,
        secondary = secondaryNightDark,
        secondaryContainer = secondaryContainerNightDark,
        background = backgroundNightDark,
        surface = backgroundNightDark,
    ) else lightScheme.copy(
        primary = primaryNightLight,
        primaryContainer = primaryContainerNightLight,
        onPrimaryContainer = onPrimaryContainerNightLight,
        secondary = secondaryNightLight,
        secondaryContainer = secondaryContainerNightLight,
        onSecondaryContainer = onSecondaryContainerNightLight,
        background = backgroundNightLight,
        surface = backgroundNightLight,
    )
    AeroSkyKind.CLOUDY, AeroSkyKind.FOGGY -> if (dark) darkScheme.copy(
        primary = primaryCloudyDark,
        onPrimary = onPrimaryCloudyDark,
        primaryContainer = primaryContainerCloudyDark,
        onPrimaryContainer = onPrimaryContainerCloudyDark,
        secondary = secondaryCloudyDark,
        secondaryContainer = secondaryContainerCloudyDark,
        onSecondaryContainer = onSecondaryContainerCloudyDark,
        background = backgroundCloudyDark,
        surface = backgroundCloudyDark,
    ) else lightScheme.copy(
        primary = primaryCloudyLight,
        primaryContainer = primaryContainerCloudyLight,
        onPrimaryContainer = onPrimaryContainerCloudyLight,
        secondary = secondaryCloudyLight,
        secondaryContainer = secondaryContainerCloudyLight,
        onSecondaryContainer = onSecondaryContainerCloudyLight,
        background = backgroundCloudyLight,
        surface = backgroundCloudyLight,
        onSurface = onSurfaceCloudyLight,
        surfaceVariant = surfaceVariantCloudyLight,
        onSurfaceVariant = onSurfaceVariantCloudyLight,
        outline = outlineCloudyLight,
        outlineVariant = outlineVariantCloudyLight,
    )
    AeroSkyKind.RAINY -> if (dark) darkScheme.copy(
        primary = primaryRainyDark,
        onPrimary = onPrimaryRainyDark,
        primaryContainer = primaryContainerRainyDark,
        onPrimaryContainer = onPrimaryContainerRainyDark,
        secondary = secondaryRainyDark,
        secondaryContainer = secondaryContainerRainyDark,
        background = backgroundRainyDark,
        surface = backgroundRainyDark,
    ) else lightScheme.copy(
        primary = primaryRainyLight,
        primaryContainer = primaryContainerRainyLight,
        onPrimaryContainer = onPrimaryContainerRainyLight,
        secondary = secondaryRainyLight,
        secondaryContainer = secondaryContainerRainyLight,
        onSecondaryContainer = onSecondaryContainerRainyLight,
        background = backgroundRainyLight,
        surface = backgroundRainyLight,
    )
    AeroSkyKind.SNOWY -> if (dark) darkScheme.copy(
        primary = primarySnowyDark,
        onPrimary = onPrimarySnowyDark,
        primaryContainer = primaryContainerSnowyDark,
        onPrimaryContainer = onPrimaryContainerSnowyDark,
        secondary = secondarySnowyDark,
        secondaryContainer = secondaryContainerSnowyDark,
        background = backgroundSnowyDark,
        surface = backgroundSnowyDark,
    ) else lightScheme.copy(
        primary = primarySnowyLight,
        primaryContainer = primaryContainerSnowyLight,
        onPrimaryContainer = onPrimaryContainerSnowyLight,
        secondary = secondarySnowyLight,
        secondaryContainer = secondaryContainerSnowyLight,
        onSecondaryContainer = onSecondaryContainerSnowyLight,
        background = backgroundSnowyLight,
        surface = backgroundSnowyLight,
    )
    AeroSkyKind.STORMY -> if (dark) darkScheme.copy(
        primary = primaryStormyDark,
        onPrimary = onPrimaryStormyDark,
        primaryContainer = primaryContainerStormyDark,
        onPrimaryContainer = onPrimaryContainerStormyDark,
        secondary = secondaryStormyDark,
        secondaryContainer = secondaryContainerStormyDark,
        background = backgroundStormyDark,
        surface = backgroundStormyDark,
    ) else lightScheme.copy(
        primary = primaryStormyLight,
        primaryContainer = primaryContainerStormyLight,
        onPrimaryContainer = onPrimaryContainerStormyLight,
        secondary = secondaryStormyLight,
        secondaryContainer = secondaryContainerStormyLight,
        onSecondaryContainer = onSecondaryContainerStormyLight,
        background = backgroundStormyLight,
        surface = backgroundStormyLight,
    )
}

@Composable
fun TheMeteoAeroTheme(
    themeMode: AeroThemeMode,
    skyKind: AeroSkyKind,
    isNight: Boolean,
    content: @Composable () -> Unit,
) {
    val scheme = when (themeMode) {
        AeroThemeMode.COCKPIT_NIGHT -> cockpitNightScheme
        AeroThemeMode.DARK -> darkScheme
        AeroThemeMode.LIGHT -> lightScheme
        AeroThemeMode.WEATHER -> weatherColorScheme(skyKind, dark = isNight)
    }
    MaterialTheme(
        colorScheme = scheme,
        content = content,
    )
}

fun isThemeDark(themeMode: AeroThemeMode, isNight: Boolean): Boolean = when (themeMode) {
    AeroThemeMode.COCKPIT_NIGHT, AeroThemeMode.DARK -> true
    AeroThemeMode.LIGHT -> false
    AeroThemeMode.WEATHER -> isNight
}

/**
 * Exact mesh radial-gradient background ported from TheMeteo ActivityMainElements.kt BlurredBackground.
 */
@Composable
fun BlurredBackground(
    skyKind: AeroSkyKind,
    isNight: Boolean,
    isCockpitNight: Boolean = false,
) {
    val (baseColor, meshColors) = if (isCockpitNight) {
        Color(0xFF07080A) to listOf(
            Color(0xFF3E0A14).copy(alpha = 0.72f),
            Color(0xFF21090E).copy(alpha = 0.62f),
            Color(0xFF1A0D10).copy(alpha = 0.55f),
        )
    } else when (skyKind) {
        AeroSkyKind.STORMY -> if (isNight) {
            Color(0xFF0D001A) to listOf(
                Color(0xFF311B92).copy(alpha = 0.7f),
                Color(0xFF1A237E).copy(alpha = 0.5f),
                Color(0xFF4A148C).copy(alpha = 0.4f),
            )
        } else {
            Color(0xFF1B0033) to listOf(
                Color(0xFF673AB7).copy(alpha = 0.8f),
                Color(0xFF3F51B5).copy(alpha = 0.6f),
                Color(0xFF9C27B0).copy(alpha = 0.5f),
            )
        }
        AeroSkyKind.SNOWY -> if (isNight) {
            Color(0xFF101416) to listOf(
                Color(0xFF37474F).copy(alpha = 0.7f),
                Color(0xFF263238).copy(alpha = 0.6f),
                Color(0xFF455A64).copy(alpha = 0.4f),
            )
        } else {
            Color(0xFF37474F) to listOf(
                Color(0xFFCFD8DC).copy(alpha = 0.8f),
                Color(0xFF90A4AE).copy(alpha = 0.6f),
                Color(0xFF607D8B).copy(alpha = 0.5f),
            )
        }
        AeroSkyKind.RAINY -> if (isNight) {
            Color(0xFF090C29) to listOf(
                Color(0xFF1A237E).copy(alpha = 0.7f),
                Color(0xFF0D47A1).copy(alpha = 0.6f),
                Color(0xFF01579B).copy(alpha = 0.4f),
            )
        } else {
            Color(0xFF1A237E) to listOf(
                Color(0xFF3949AB).copy(alpha = 0.8f),
                Color(0xFF5C6BC0).copy(alpha = 0.6f),
                Color(0xFF283593).copy(alpha = 0.5f),
            )
        }
        AeroSkyKind.FOGGY -> if (isNight) {
            Color(0xFF1A2124) to listOf(
                Color(0xFF37474F).copy(alpha = 0.7f),
                Color(0xFF263238).copy(alpha = 0.6f),
                Color(0xFF455A64).copy(alpha = 0.4f),
            )
        } else {
            Color(0xFF546E7A) to listOf(
                Color(0xFFB0BEC5).copy(alpha = 0.8f),
                Color(0xFFCFD8DC).copy(alpha = 0.6f),
                Color(0xFF90A4AE).copy(alpha = 0.5f),
            )
        }
        AeroSkyKind.CLOUDY -> if (isNight) {
            Color(0xFF161B1E) to listOf(
                Color(0xFF263238).copy(alpha = 0.7f),
                Color(0xFF37474F).copy(alpha = 0.6f),
                Color(0xFF212121).copy(alpha = 0.4f),
            )
        } else {
            Color(0xFF455A64) to listOf(
                Color(0xFF90A4AE).copy(alpha = 0.8f),
                Color(0xFFB0BEC5).copy(alpha = 0.6f),
                Color(0xFF78909C).copy(alpha = 0.5f),
            )
        }
        AeroSkyKind.SUNNY, AeroSkyKind.CLEAR_NIGHT -> if (isNight) {
            Color(0xFF000814) to listOf(
                Color(0xFF001D3D).copy(alpha = 0.8f),
                Color(0xFF003566).copy(alpha = 0.6f),
                Color(0xFF1B263B).copy(alpha = 0.5f),
            )
        } else {
            Color(0xFF1565C0) to listOf(
                Color(0xFFFFB74D).copy(alpha = 0.8f),
                Color(0xFFFFD740).copy(alpha = 0.6f),
                Color(0xFF42A5F5).copy(alpha = 0.5f),
            )
        }
    }

    Box(
        modifier = Modifier
            .fillMaxSize()
            .background(baseColor),
    ) {
        Canvas(modifier = Modifier.fillMaxSize()) {
            drawRect(
                brush = Brush.verticalGradient(
                    0.0f to Color.Black.copy(alpha = 0.14f),
                    0.5f to Color.Transparent,
                    1.0f to Color.Black.copy(alpha = 0.22f),
                ),
            )
            drawRect(
                brush = Brush.radialGradient(
                    colors = listOf(meshColors[0], Color.Transparent),
                    center = Offset(size.width * 0.1f, size.height * 0.2f),
                    radius = size.maxDimension * 0.8f,
                ),
            )
            drawRect(
                brush = Brush.radialGradient(
                    colors = listOf(meshColors[1], Color.Transparent),
                    center = Offset(size.width * 0.9f, size.height * 0.1f),
                    radius = size.maxDimension * 0.8f,
                ),
            )
            drawRect(
                brush = Brush.radialGradient(
                    colors = listOf(meshColors[2], Color.Transparent),
                    center = Offset(size.width * 0.5f, size.height * 0.9f),
                    radius = size.maxDimension * 0.8f,
                ),
            )
        }
    }
}

/**
 * Exact BentoCard signature & styling from TheMeteo ActivityMainElements.kt.
 */
@Composable
fun BentoCard(
    modifier: Modifier = Modifier,
    onClick: (() -> Unit)? = null,
    content: @Composable () -> Unit,
) {
    Surface(
        modifier = if (onClick != null) modifier.clickable { onClick() } else modifier,
        color = MaterialTheme.colorScheme.secondaryContainer.copy(alpha = 0.92f),
        contentColor = MaterialTheme.colorScheme.onSecondaryContainer,
        shape = RoundedCornerShape(28.dp),
        tonalElevation = 12.dp,
        border = BorderStroke(1.dp, MaterialTheme.colorScheme.outlineVariant.copy(alpha = 0.35f)),
    ) {
        content()
    }
}

@Composable
fun SourceBadge(
    text: String,
    container: Color,
    contentColor: Color,
    borderColor: Color? = null,
    icon: ImageVector? = null,
) {
    Row(
        modifier = Modifier
            .background(container, RoundedCornerShape(999.dp))
            .then(
                if (borderColor != null) Modifier.border(1.dp, borderColor, RoundedCornerShape(999.dp))
                else Modifier,
            )
            .padding(horizontal = 8.dp, vertical = 3.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.spacedBy(4.dp),
    ) {
        if (icon != null) {
            Icon(icon, contentDescription = null, tint = contentColor, modifier = Modifier.size(12.dp))
        }
        Text(
            text = text,
            color = contentColor,
            fontSize = 10.sp,
            fontWeight = FontWeight.Bold,
            letterSpacing = 0.2.sp,
            maxLines = 1,
        )
    }
}

@Composable
fun OfficialBadge(label: String = "OFFICIEL / OBSERVÉ") {
    SourceBadge(
        text = label,
        container = AeroOfficialBg,
        contentColor = Color.White,
    )
}

@Composable
fun ModelBadge(label: String = "ESTIMÉ MODÈLE", dark: Boolean = false) {
    SourceBadge(
        text = label,
        container = if (dark) Color(0xFF3A2908) else AeroModelSoft,
        contentColor = if (dark) Color(0xFFFCD34D) else AeroModelText,
        borderColor = AeroModelBg,
    )
}

@Composable
fun O1Badge(label: String, dark: Boolean = false) {
    SourceBadge(
        text = label,
        container = if (dark) Color(0xFF2B1B4E) else AeroO1Soft,
        contentColor = if (dark) Color(0xFFD8B4FE) else AeroO1Text,
    )
}

@Composable
fun FltCatBadge(cat: String?) {
    if (cat.isNullOrBlank()) {
        SourceBadge(
            text = "SANS METAR",
            container = MaterialTheme.colorScheme.surfaceVariant,
            contentColor = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        return
    }
    val bg = when (cat.uppercase()) {
        "VFR" -> FltVfr
        "MVFR" -> FltMvfr
        "IFR" -> FltIfr
        "LIFR" -> FltLifr
        else -> MaterialTheme.colorScheme.surfaceVariant
    }
    SourceBadge(text = cat.uppercase(), container = bg, contentColor = Color.White)
}

fun verdictColor(status: String, dark: Boolean): Color = when (status.uppercase()) {
    "GO", "OK", "COHERENT" -> if (dark) AeroGoBright else AeroGo
    "CAUTION", "MODERATE" -> if (dark) AeroCautionBright else AeroCaution
    "NOGO", "DIVERGENCE" -> if (dark) AeroNoGoBright else AeroNoGo
    else -> Color(0xFF64748B)
}

fun verdictContainer(status: String, dark: Boolean): Color = when (status.uppercase()) {
    "GO", "OK", "COHERENT" -> if (dark) AeroGoContainerDark else AeroGoContainer
    "CAUTION", "MODERATE" -> if (dark) AeroCautionContainerDark else AeroCautionContainer
    "NOGO", "DIVERGENCE" -> if (dark) AeroNoGoContainerDark else AeroNoGoContainer
    else -> Color(0xFFE2E8F0)
}

fun verdictLabelFr(status: String): String = when (status.uppercase()) {
    "GO" -> "GO"
    "CAUTION" -> "VIGILANCE"
    "NOGO" -> "NO-GO"
    else -> status
}
