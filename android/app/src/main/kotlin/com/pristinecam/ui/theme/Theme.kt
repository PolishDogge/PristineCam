package com.pristinecam.ui.theme

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color

private val PristineDarkColors = darkColorScheme(
    primary             = TealAccent,
    onPrimary           = Color(0xFF081412),
    primaryContainer    = TealContainer,
    onPrimaryContainer  = Color(0xFFA9F4E6),
    secondary           = TealDeep,
    onSecondary         = Color(0xFF081412),
    tertiaryContainer   = Color(0xFF2B2212),
    onTertiaryContainer = Color(0xFFFAD89D),
    background          = ChassisBg,
    onBackground        = IvoryText,
    surface             = ChassisBg,
    onSurface           = IvoryText,
    surfaceVariant      = PanelBg,
    onSurfaceVariant    = AshText,
    outline             = Hairline,
    error               = TallyRed,
    onError             = Color(0xFFFFFFFF)
)

@Composable
fun PristineCamTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = PristineDarkColors,
        typography  = AppTypography,
        content     = content
    )
}
