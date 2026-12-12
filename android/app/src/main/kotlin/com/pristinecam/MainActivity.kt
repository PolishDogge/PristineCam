package com.pristinecam

import android.Manifest
import android.content.ComponentName
import android.content.Intent
import android.content.ServiceConnection
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.IBinder
import android.view.WindowManager
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.camera.view.PreviewView
import androidx.compose.animation.animateColorAsState
import androidx.compose.animation.core.tween
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.statusBarsPadding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Cameraswitch
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.ContentCopy
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Visibility
import androidx.compose.material.icons.filled.VisibilityOff
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Slider
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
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
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.viewinterop.AndroidView
import androidx.core.content.ContextCompat
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.pristinecam.ui.theme.Hairline
import com.pristinecam.ui.theme.PanelBg
import com.pristinecam.ui.theme.PristineCamTheme
import com.pristinecam.ui.theme.TallyRed
import com.pristinecam.ui.theme.TealAccent
import kotlinx.coroutines.delay
import kotlin.math.roundToInt

class MainActivity : ComponentActivity() {

    /** Non-null once the service is bound; Compose reacts to changes automatically. */
    private var service by mutableStateOf<StreamingService?>(null)
    private var serviceBound = false

    private val serviceConnection = object : ServiceConnection {
        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            service = (binder as StreamingService.LocalBinder).service()
            serviceBound = true
        }
        override fun onServiceDisconnected(name: ComponentName) {
            service = null
            serviceBound = false
        }
    }

    private val permissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestMultiplePermissions()
    ) { results ->
        val camGranted = results[Manifest.permission.CAMERA] == true ||
            ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED
        if (camGranted) bindToService() else finish()
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        checkAndRequestPermission()
        setContent {
            androidx.compose.runtime.CompositionLocalProvider(LocalLifecycleOwner provides this) {
                PristineCamTheme {
                    val svc = service
                    if (svc != null) {
                        MainScreen(service = svc, activity = this)
                    } else {
                        SplashScreen()
                    }
                }
            }
        }
    }

    override fun onDestroy() {
        if (serviceBound) {
            service?.attachPreview(null)
            unbindService(serviceConnection)
            serviceBound = false
        }
        super.onDestroy()
    }

    private fun checkAndRequestPermission() {
        val hasCam = ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) ==
            PackageManager.PERMISSION_GRANTED
        val missing = mutableListOf<String>()
        if (!hasCam) missing.add(Manifest.permission.CAMERA)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) !=
            PackageManager.PERMISSION_GRANTED
        ) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (hasCam) bindToService()
        if (missing.isNotEmpty()) permissionLauncher.launch(missing.toTypedArray())
    }

    private fun bindToService() {
        val intent = Intent(this, StreamingService::class.java)
        bindService(intent, serviceConnection, BIND_AUTO_CREATE)
    }
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun MainScreen(service: StreamingService, activity: ComponentActivity) {
    val isStreaming       by service.isStreaming.collectAsStateWithLifecycle()
    val streamUrl         by service.streamUrl.collectAsStateWithLifecycle()
    val currentRes        by service.resolution.collectAsStateWithLifecycle()
    val targetFps         by service.targetFps.collectAsStateWithLifecycle()
    val screenSaverActive by service.isScreenSaverActive.collectAsStateWithLifecycle()
    val torchEnabled      by service.torchEnabled.collectAsStateWithLifecycle()
    val exposureIndex     by service.exposureIndex.collectAsStateWithLifecycle()
    val exposureRange     by service.exposureRange.collectAsStateWithLifecycle()
    val wbMode            by service.wbMode.collectAsStateWithLifecycle()
    val isFrontCamera     by service.isFrontCamera.collectAsStateWithLifecycle()

    var showPreview        by remember { mutableStateOf(true) }
    var showOptions        by remember { mutableStateOf(false) }
    var showCameraControls by remember { mutableStateOf(false) }
    var focusTap           by remember { mutableStateOf<Offset?>(null) }
    var copiedUrl          by remember { mutableStateOf(false) }
    val previewView        = remember { PreviewView(activity) }
    val clipboard          = LocalClipboardManager.current

    LaunchedEffect(showPreview, isStreaming) {
        service.attachPreview(if (showPreview && isStreaming) previewView else null)
    }
    DisposableEffect(Unit) {
        onDispose { service.attachPreview(null) }
    }
    LaunchedEffect(focusTap) {
        if (focusTap != null) {
            delay(900)
            focusTap = null
        }
    }
    LaunchedEffect(copiedUrl) {
        if (copiedUrl) {
            delay(1500)
            copiedUrl = false
        }
    }

    SideEffect {
        activity.window?.let { w ->
            if (isStreaming || screenSaverActive) {
                w.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            } else {
                w.clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            }
            w.attributes = w.attributes.apply {
                screenBrightness = when {
                    screenSaverActive -> 0.0f
                    isStreaming       -> 0.01f
                    else              -> WindowManager.LayoutParams.BRIGHTNESS_OVERRIDE_NONE
                }
            }
        }
    }

    val btnColor by animateColorAsState(
        targetValue   = if (isStreaming) TallyRed else TealAccent,
        animationSpec = tween(220),
        label         = "btnColor"
    )
    val frameBorder by animateColorAsState(
        targetValue   = if (isStreaming) TealAccent.copy(alpha = 0.55f) else Hairline,
        animationSpec = tween(220),
        label         = "frameBorder"
    )

    // Keep PreviewView mounted under the OLED overlay so CameraX surface never drops.
    Box(modifier = Modifier.fillMaxSize()) {
        Column(
            modifier = Modifier
                .fillMaxSize()
                .background(MaterialTheme.colorScheme.background)
                .statusBarsPadding()
                .navigationBarsPadding()
        ) {
            // ── Header ──────────────────────────────────────────────────────────
            Row(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(horizontal = 20.dp, vertical = 14.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Box(
                    modifier = Modifier
                        .size(9.dp)
                        .clip(CircleShape)
                        .background(if (isStreaming) TallyRed else TealAccent)
                )
                Spacer(Modifier.width(10.dp))
                Text(
                    text  = "PristineCam",
                    style = MaterialTheme.typography.titleLarge
                )
                Spacer(Modifier.weight(1f))
                Surface(
                    shape  = RoundedCornerShape(8.dp),
                    color  = PanelBg,
                    border = BorderStroke(1.dp, Hairline)
                ) {
                    Text(
                        text     = if (isStreaming) "Live ${currentRes.label} ${targetFps}fps" else "${currentRes.label} ${targetFps}fps",
                        style    = MaterialTheme.typography.labelSmall,
                        color    = if (isStreaming) TealAccent else MaterialTheme.colorScheme.onSurfaceVariant,
                        modifier = Modifier.padding(horizontal = 10.dp, vertical = 5.dp)
                    )
                }
                Spacer(Modifier.width(6.dp))
                IconButton(onClick = { showOptions = true }) {
                    Icon(
                        imageVector        = Icons.Default.Settings,
                        contentDescription = "Options",
                        tint               = MaterialTheme.colorScheme.onSurface
                    )
                }
            }

            // ── Scrollable body ─────────────────────────────────────────────────
            Column(
                modifier = Modifier
                    .weight(1f)
                    .verticalScroll(rememberScrollState())
                    .padding(horizontal = 16.dp)
                    .padding(bottom = 20.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp)
            ) {
                // ── 16:9 Viewfinder ────────────────────────────────────────────
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .aspectRatio(16f / 9f)
                        .clip(RoundedCornerShape(16.dp))
                        .background(Color(0xFF08090B))
                        .border(1.dp, frameBorder, RoundedCornerShape(16.dp)),
                    contentAlignment = Alignment.Center
                ) {
                    if (showPreview && isStreaming) {
                        AndroidView(
                            factory  = { previewView },
                            modifier = Modifier
                                .fillMaxSize()
                                .pointerInput(Unit) {
                                    detectTapGestures { offset ->
                                        focusTap = offset
                                        val point = previewView.meteringPointFactory.createPoint(
                                            offset.x, offset.y
                                        )
                                        service.tapToFocus(point)
                                    }
                                }
                        )
                        focusTap?.let { tap ->
                            Canvas(modifier = Modifier.fillMaxSize()) {
                                val boxSize = 52.dp.toPx()
                                drawRect(
                                    color   = TealAccent,
                                    topLeft = Offset(tap.x - boxSize / 2f, tap.y - boxSize / 2f),
                                    size    = Size(boxSize, boxSize),
                                    style   = Stroke(width = 1.75.dp.toPx())
                                )
                            }
                        }
                    } else {
                        ViewfinderGuides(
                            isStreaming = isStreaming,
                            modifier    = Modifier.fillMaxSize()
                        )
                        Text(
                            text  = if (!isStreaming) "Tap Start streaming to open camera" else "Preview paused to save battery",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }

                // ── Connection strip ───────────────────────────────────────────
                Surface(
                    modifier = Modifier.fillMaxWidth(),
                    shape    = RoundedCornerShape(12.dp),
                    color    = PanelBg,
                    border   = BorderStroke(1.dp, Hairline)
                ) {
                    Row(
                        modifier = Modifier.padding(horizontal = 14.dp, vertical = 12.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text(
                                text  = if (isStreaming) "Stream address" else "Standby",
                                style = MaterialTheme.typography.labelSmall,
                                color = if (isStreaming) TealAccent else MaterialTheme.colorScheme.onSurfaceVariant
                            )
                            Spacer(Modifier.height(2.dp))
                            Text(
                                text     = streamUrl ?: "Ready for Wi-Fi or USB connection",
                                style    = MaterialTheme.typography.bodyMedium.copy(
                                    fontFamily = if (streamUrl != null) FontFamily.Monospace else FontFamily.Default
                                ),
                                color    = if (streamUrl != null) MaterialTheme.colorScheme.onSurface else MaterialTheme.colorScheme.onSurfaceVariant,
                                maxLines = 1,
                                overflow = TextOverflow.Ellipsis
                            )
                        }
                        if (streamUrl != null) {
                            Spacer(Modifier.width(8.dp))
                            OutlinedButton(
                                onClick = {
                                    clipboard.setText(AnnotatedString(streamUrl!!))
                                    copiedUrl = true
                                },
                                shape          = RoundedCornerShape(8.dp),
                                border         = BorderStroke(1.dp, Hairline),
                                contentPadding = PaddingValues(horizontal = 10.dp, vertical = 6.dp)
                            ) {
                                Icon(
                                    imageVector        = if (copiedUrl) Icons.Default.Check else Icons.Default.ContentCopy,
                                    contentDescription = "Copy address",
                                    tint               = if (copiedUrl) TealAccent else MaterialTheme.colorScheme.onSurface,
                                    modifier           = Modifier.size(15.dp)
                                )
                                Spacer(Modifier.width(5.dp))
                                Text(
                                    text  = if (copiedUrl) "Copied" else "Copy",
                                    style = MaterialTheme.typography.labelMedium,
                                    color = if (copiedUrl) TealAccent else MaterialTheme.colorScheme.onSurface
                                )
                            }
                        }
                    }
                }

                // ── Primary action ─────────────────────────────────────────────
                Button(
                    onClick = {
                        val action = if (isStreaming) StreamingService.ACTION_STOP
                        else StreamingService.ACTION_START
                        ContextCompat.startForegroundService(
                            activity,
                            Intent(activity, StreamingService::class.java).apply { this.action = action }
                        )
                    },
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(52.dp),
                    shape  = RoundedCornerShape(12.dp),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = btnColor,
                        contentColor   = if (isStreaming) Color.White else Color(0xFF081412)
                    )
                ) {
                    Text(
                        text  = if (isStreaming) "Stop streaming" else "Start streaming",
                        style = MaterialTheme.typography.labelLarge
                    )
                }

                // ── Preview & Lens row ─────────────────────────────────────────
                Row(
                    modifier              = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.spacedBy(10.dp)
                ) {
                    OutlinedButton(
                        onClick  = { showPreview = !showPreview },
                        modifier = Modifier.weight(1f).height(46.dp),
                        shape    = RoundedCornerShape(12.dp),
                        border   = BorderStroke(1.dp, Hairline),
                        colors   = ButtonDefaults.outlinedButtonColors(
                            containerColor = if (showPreview) PanelBg else Color.Transparent,
                            contentColor   = MaterialTheme.colorScheme.onSurface
                        )
                    ) {
                        Icon(
                            imageVector        = if (showPreview) Icons.Default.Visibility else Icons.Default.VisibilityOff,
                            contentDescription = null,
                            tint               = if (showPreview) TealAccent else MaterialTheme.colorScheme.onSurfaceVariant,
                            modifier           = Modifier.size(16.dp)
                        )
                        Spacer(Modifier.width(7.dp))
                        Text(
                            text  = if (showPreview) "Preview on" else "Preview off",
                            style = MaterialTheme.typography.labelMedium
                        )
                    }

                    OutlinedButton(
                        onClick  = { service.setLensFacing(!isFrontCamera) },
                        modifier = Modifier.weight(1f).height(46.dp),
                        shape    = RoundedCornerShape(12.dp),
                        border   = BorderStroke(1.dp, Hairline),
                        colors   = ButtonDefaults.outlinedButtonColors(
                            containerColor = PanelBg,
                            contentColor   = MaterialTheme.colorScheme.onSurface
                        )
                    ) {
                        Icon(
                            imageVector        = Icons.Default.Cameraswitch,
                            contentDescription = null,
                            tint               = TealAccent,
                            modifier           = Modifier.size(16.dp)
                        )
                        Spacer(Modifier.width(7.dp))
                        Text(
                            text  = if (isFrontCamera) "Front camera" else "Back camera",
                            style = MaterialTheme.typography.labelMedium
                        )
                    }
                }

                // ── Advanced camera controls ───────────────────────────────────
                if (showCameraControls && isStreaming) {
                    Surface(
                        modifier = Modifier.fillMaxWidth(),
                        shape    = RoundedCornerShape(12.dp),
                        color    = PanelBg,
                        border   = BorderStroke(1.dp, Hairline)
                    ) {
                        Column(
                            modifier = Modifier.padding(14.dp),
                            verticalArrangement = Arrangement.spacedBy(12.dp)
                        ) {
                            Row(
                                verticalAlignment     = Alignment.CenterVertically,
                                horizontalArrangement = Arrangement.SpaceBetween,
                                modifier              = Modifier.fillMaxWidth()
                            ) {
                                Text("Torch", style = MaterialTheme.typography.bodyMedium)
                                Switch(
                                    checked         = torchEnabled,
                                    onCheckedChange = { service.setTorch(it) }
                                )
                            }

                            if (exposureRange.upper > exposureRange.lower) {
                                Column {
                                    Row(
                                        modifier              = Modifier.fillMaxWidth(),
                                        horizontalArrangement = Arrangement.SpaceBetween
                                    ) {
                                        Text("Exposure", style = MaterialTheme.typography.bodyMedium)
                                        Text(
                                            text  = if (exposureIndex > 0) "+$exposureIndex" else "$exposureIndex",
                                            style = MaterialTheme.typography.labelMedium,
                                            color = TealAccent
                                        )
                                    }
                                    Slider(
                                        value         = exposureIndex.toFloat(),
                                        onValueChange = { service.stepExposure(it.roundToInt()) },
                                        valueRange    = exposureRange.lower.toFloat()..exposureRange.upper.toFloat(),
                                        steps         = (exposureRange.upper - exposureRange.lower - 1).coerceAtLeast(0)
                                    )
                                }
                            }

                            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                Text("White balance", style = MaterialTheme.typography.bodyMedium)
                                val wbOptions = listOf(
                                    "AUTO" to "Auto",
                                    "DAYLIGHT" to "Daylight",
                                    "CLOUDY" to "Cloudy",
                                    "FLUORESCENT" to "Fluorescent",
                                    "INCANDESCENT" to "Tungsten"
                                )
                                Row(
                                    modifier              = Modifier.horizontalScroll(rememberScrollState()),
                                    horizontalArrangement = Arrangement.spacedBy(6.dp)
                                ) {
                                    wbOptions.forEach { (key, label) ->
                                        val selected = key == wbMode
                                        Surface(
                                            onClick = { service.setWhiteBalance(key) },
                                            shape   = RoundedCornerShape(8.dp),
                                            color   = if (selected) MaterialTheme.colorScheme.primaryContainer else MaterialTheme.colorScheme.background,
                                            border  = BorderStroke(1.dp, if (selected) TealAccent else Hairline)
                                        ) {
                                            Text(
                                                text     = label,
                                                style    = MaterialTheme.typography.labelMedium,
                                                color    = if (selected) TealAccent else MaterialTheme.colorScheme.onSurfaceVariant,
                                                modifier = Modifier.padding(horizontal = 10.dp, vertical = 7.dp)
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        if (screenSaverActive) {
            Box(
                modifier = Modifier
                    .fillMaxSize()
                    .background(Color.Black)
                    .pointerInput(Unit) {
                        detectTapGestures { service.dismissScreenSaver() }
                    }
            )
        }
    }

    if (showOptions) {
        val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)
        ModalBottomSheet(
            onDismissRequest = { showOptions = false },
            sheetState       = sheetState,
            containerColor   = PanelBg,
            shape            = RoundedCornerShape(topStart = 20.dp, topEnd = 20.dp)
        ) {
            OptionsSheet(
                currentRes             = currentRes,
                targetFps              = targetFps,
                showCameraControls     = showCameraControls,
                onResolutionChange     = { service.setResolution(it) },
                onFpsChange            = { service.setTargetFps(it) },
                onCameraControlsToggle = { showCameraControls = it },
                onDismiss              = { showOptions = false }
            )
        }
    }
}

@Composable
private fun ViewfinderGuides(isStreaming: Boolean, modifier: Modifier = Modifier) {
    val guideColor = if (isStreaming) TealAccent.copy(alpha = 0.45f) else Hairline
    Canvas(modifier = modifier) {
        val pad = 18.dp.toPx()
        val arm = 18.dp.toPx()
        val stroke = 1.5.dp.toPx()
        val w = size.width
        val h = size.height

        // Corner brackets
        val corners = listOf(
            Offset(pad, pad) to Pair(Offset(pad + arm, pad), Offset(pad, pad + arm)),
            Offset(w - pad, pad) to Pair(Offset(w - pad - arm, pad), Offset(w - pad, pad + arm)),
            Offset(pad, h - pad) to Pair(Offset(pad + arm, h - pad), Offset(pad, h - pad - arm)),
            Offset(w - pad, h - pad) to Pair(Offset(w - pad - arm, h - pad), Offset(w - pad, h - pad - arm))
        )
        corners.forEach { (origin, ends) ->
            drawLine(guideColor, origin, ends.first, strokeWidth = stroke)
            drawLine(guideColor, origin, ends.second, strokeWidth = stroke)
        }
    }
}

@Composable
private fun OptionsSheet(
    currentRes: StreamingService.StreamResolution,
    targetFps: Int,
    showCameraControls: Boolean,
    onResolutionChange: (StreamingService.StreamResolution) -> Unit,
    onFpsChange: (Int) -> Unit,
    onCameraControlsToggle: (Boolean) -> Unit,
    onDismiss: () -> Unit,
) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 20.dp)
            .padding(bottom = 28.dp)
    ) {
        Text(
            text     = "Stream options",
            style    = MaterialTheme.typography.titleMedium,
            modifier = Modifier.padding(bottom = 16.dp)
        )

        Text(
            text     = "Resolution",
            style    = MaterialTheme.typography.labelMedium,
            color    = MaterialTheme.colorScheme.onSurfaceVariant,
            modifier = Modifier.padding(bottom = 8.dp)
        )
        Row(
            modifier              = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            StreamingService.StreamResolution.entries.forEach { res ->
                val selected = res == currentRes
                Surface(
                    onClick  = { onResolutionChange(res); onDismiss() },
                    modifier = Modifier.weight(1f),
                    shape    = RoundedCornerShape(10.dp),
                    color    = if (selected) MaterialTheme.colorScheme.primaryContainer else MaterialTheme.colorScheme.background,
                    border   = BorderStroke(1.dp, if (selected) TealAccent else Hairline)
                ) {
                    Column(
                        modifier            = Modifier.padding(vertical = 10.dp, horizontal = 8.dp),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        Text(
                            text       = res.label,
                            style      = MaterialTheme.typography.bodyMedium,
                            fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
                            color      = if (selected) TealAccent else MaterialTheme.colorScheme.onSurface
                        )
                        Text(
                            text  = "${res.size.width}\u00d7${res.size.height}",
                            style = MaterialTheme.typography.labelSmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                }
            }
        }

        Spacer(Modifier.height(16.dp))

        Text(
            text     = "Framerate",
            style    = MaterialTheme.typography.labelMedium,
            color    = MaterialTheme.colorScheme.onSurfaceVariant,
            modifier = Modifier.padding(bottom = 8.dp)
        )
        Row(
            modifier              = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            listOf(30 to "30 fps", 60 to "60 fps").forEach { (fps, label) ->
                val selected = fps == targetFps
                Surface(
                    onClick  = { onFpsChange(fps) },
                    modifier = Modifier.weight(1f),
                    shape    = RoundedCornerShape(10.dp),
                    color    = if (selected) MaterialTheme.colorScheme.primaryContainer else MaterialTheme.colorScheme.background,
                    border   = BorderStroke(1.dp, if (selected) TealAccent else Hairline)
                ) {
                    Box(
                        modifier         = Modifier.padding(vertical = 11.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text       = label,
                            style      = MaterialTheme.typography.bodyMedium,
                            fontWeight = if (selected) FontWeight.SemiBold else FontWeight.Normal,
                            color      = if (selected) TealAccent else MaterialTheme.colorScheme.onSurface
                        )
                    }
                }
            }
        }

        if (targetFps == 60) {
            Spacer(Modifier.height(8.dp))
            Surface(
                shape  = RoundedCornerShape(10.dp),
                color  = MaterialTheme.colorScheme.tertiaryContainer,
                border = BorderStroke(1.dp, MaterialTheme.colorScheme.onTertiaryContainer.copy(alpha = 0.25f)),
                modifier = Modifier.fillMaxWidth()
            ) {
                Text(
                    text     = "60 fps works best in bright light over 5 GHz Wi-Fi or USB.",
                    style    = MaterialTheme.typography.bodySmall,
                    color    = MaterialTheme.colorScheme.onTertiaryContainer,
                    modifier = Modifier.padding(10.dp)
                )
            }
        }

        HorizontalDivider(color = Hairline, modifier = Modifier.padding(vertical = 18.dp))

        Row(
            modifier              = Modifier.fillMaxWidth(),
            verticalAlignment     = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text       = "Camera controls",
                    style      = MaterialTheme.typography.bodyMedium,
                    fontWeight = FontWeight.Medium
                )
                Text(
                    text  = "Torch, exposure, white balance",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
            }
            Spacer(Modifier.width(12.dp))
            Switch(
                checked         = showCameraControls,
                onCheckedChange = onCameraControlsToggle
            )
        }
    }
}

@Composable
private fun SplashScreen() {
    Box(
        modifier         = Modifier
            .fillMaxSize()
            .background(MaterialTheme.colorScheme.background),
        contentAlignment = Alignment.Center
    ) {
        Column(
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(16.dp)
        ) {
            Box(
                modifier = Modifier
                    .size(14.dp)
                    .clip(CircleShape)
                    .background(TealAccent)
            )
            Text(
                text  = "PristineCam",
                style = MaterialTheme.typography.headlineMedium
            )
            CircularProgressIndicator(
                modifier    = Modifier.size(24.dp),
                color       = TealAccent,
                strokeWidth = 2.dp
            )
        }
    }
}
