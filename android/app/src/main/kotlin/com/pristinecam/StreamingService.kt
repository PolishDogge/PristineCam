package com.pristinecam

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.os.BatteryManager
import android.content.Intent
import android.graphics.ImageFormat
import android.graphics.Rect
import android.graphics.YuvImage
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CaptureRequest
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Binder
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.util.Range
import android.util.Size
import androidx.camera.camera2.interop.Camera2CameraControl
import androidx.camera.camera2.interop.Camera2CameraInfo
import androidx.camera.camera2.interop.CaptureRequestOptions
import androidx.camera.camera2.interop.ExperimentalCamera2Interop
import androidx.camera.core.Camera
import androidx.camera.core.CameraSelector
import androidx.camera.core.FocusMeteringAction
import androidx.camera.core.ImageAnalysis
import androidx.camera.core.ImageProxy
import androidx.camera.core.MeteringPoint
import androidx.camera.core.Preview
import androidx.camera.core.UseCase
import androidx.camera.core.resolutionselector.AspectRatioStrategy
import androidx.camera.core.resolutionselector.ResolutionSelector
import androidx.camera.core.resolutionselector.ResolutionStrategy
import androidx.camera.lifecycle.ProcessCameraProvider
import androidx.camera.view.PreviewView
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.lifecycle.LifecycleService
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import java.io.ByteArrayOutputStream
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * Foreground service that owns the camera and the MJPEG HTTP server.
 *
 * Lifecycle:
 *   - The service is bound by MainActivity, which registers/unregisters the
 *     Preview use case by calling [attachPreview].
 *   - ImageAnalysis always runs while the service is alive, so the stream
 *     continues even when the screen is dimmed or the app is backgrounded.
 *   - A PARTIAL_WAKE_LOCK keeps the CPU awake during streaming.
 *
 * Performance:
 *   - Resolution is pinned via [ResolutionSelector] + [ResolutionStrategy]
 *     (720p by default, selectable to 480p/1080p via [setResolution]).
 *   - STRATEGY_KEEP_ONLY_LATEST drops stale frames so the analysis
 *     executor never queues up behind a slow encoder.
 *   - Frame encoding runs on a dedicated single-thread executor; the MJPEG
 *     server simply reads the latest pre-compressed JPEG from an
 *     AtomicReference — zero contention between camera and HTTP threads.
 *
 * Privacy:
 *   - No analytics, no telemetry, no external network calls.
 *   - The only outbound traffic is the MJPEG stream on the local network.
 */
class StreamingService : LifecycleService() {

    // ── Public observable state ───────────────────────────────────────────────

    private val _isStreaming = MutableStateFlow(false)
    val isStreaming: StateFlow<Boolean> = _isStreaming.asStateFlow()

    private val _streamUrl = MutableStateFlow<String?>(null)
    val streamUrl: StateFlow<String?> = _streamUrl.asStateFlow()

    /** Currently active resolution preset, observable by the UI. */
    private val _resolution = MutableStateFlow(StreamResolution.RES_720P)
    val resolution: StateFlow<StreamResolution> = _resolution.asStateFlow()

    /** Target framerate preset (30 or 60 FPS), observable by the UI. */
    private val _targetFps = MutableStateFlow(30)
    val targetFps: StateFlow<Int> = _targetFps.asStateFlow()

    fun setTargetFps(fps: Int) {
        if (fps == _targetFps.value) return
        _targetFps.value = fps
        if (_isStreaming.value) {
            rebindCamera()
        }
    }

    /** OLED saver — true = pure black overlay + brightness 0. Auto-set after 1 min of streaming. */
    private val _isScreenSaverActive = MutableStateFlow(false)
    val isScreenSaverActive: StateFlow<Boolean> = _isScreenSaverActive.asStateFlow()

    // ── Camera controls state ─────────────────────────────────────────────────

    private val _torchEnabled = MutableStateFlow(false)
    val torchEnabled: StateFlow<Boolean> = _torchEnabled.asStateFlow()

    private val _exposureIndex = MutableStateFlow(0)
    val exposureIndex: StateFlow<Int> = _exposureIndex.asStateFlow()

    private val _exposureRange = MutableStateFlow(Range(-4, 4))
    val exposureRange: StateFlow<Range<Int>> = _exposureRange.asStateFlow()

    private val _wbMode = MutableStateFlow("AUTO")
    val wbMode: StateFlow<String> = _wbMode.asStateFlow()

    private val _isFrontCamera = MutableStateFlow(false)
    val isFrontCamera: StateFlow<Boolean> = _isFrontCamera.asStateFlow()

    // ── Camera ────────────────────────────────────────────────────────────────

    private var cameraProvider: ProcessCameraProvider? = null
    private var imageAnalysis: ImageAnalysis?          = null
    private var previewUseCase: Preview?               = null
    private var cameraSelector = CameraSelector.DEFAULT_BACK_CAMERA
    private var camera: Camera? = null

    /** Dedicated executor for the ImageAnalysis.Analyzer — keeps encoding off
     *  the main thread and off the CameraX capture thread. */
    private val analysisExecutor = Executors.newSingleThreadExecutor { r ->
        Thread(r, "pristinecam-encoder").apply { isDaemon = true }
    }

    // ── HTTP server ───────────────────────────────────────────────────────────

    private var mjpegServer = MjpegServer(DEFAULT_PORT)
    var jpegQuality: Int = DEFAULT_QUALITY

    // ── H.264 All-Intra Encoder & MPEG-TS Muxer ──────────────────────────────
    private var h264Encoder: H264Encoder? = null
    private val encoderLock = Any()
    @Volatile private var encoderEnabled = false
    private val tsMuxer = TsMuxer()

    // ── Wake lock ─────────────────────────────────────────────────────────────

    private var wakeLock: PowerManager.WakeLock? = null

    // ── OLED saver timer ──────────────────────────────────────────────────────

    private val mainHandler = Handler(Looper.getMainLooper())
    private val screenSaverRunnable = Runnable {
        if (_isStreaming.value) _isScreenSaverActive.value = true
    }

    // ── NSD (mDNS) ────────────────────────────────────────────────────────────

    private var nsdManager: NsdManager? = null
    private var nsdRegistrationListener: NsdManager.RegistrationListener? = null

    // ── Binder (for Activity ↔ Service communication) ─────────────────────────

    inner class LocalBinder : Binder() {
        fun service() = this@StreamingService
    }
    private val binder = LocalBinder()

    override fun onBind(intent: Intent): IBinder {
        super.onBind(intent)
        return binder
    }

    // ── Service lifecycle ─────────────────────────────────────────────────────

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        super.onStartCommand(intent, flags, startId)
        when (intent?.action) {
            ACTION_START -> startStreaming()
            ACTION_STOP  -> stopStreamingAndSelf()
        }
        return START_NOT_STICKY
    }

    override fun onDestroy() {
        stopStreaming()
        analysisExecutor.shutdown()
        super.onDestroy()
    }

    // ── Public API ────────────────────────────────────────────────────────────

    /** Start the HTTP server, acquire wake lock, and begin capturing frames. */
    fun startStreaming() {
        if (_isStreaming.value) return
        acquireWakeLock()
        postForegroundNotification(DEFAULT_PORT)

        var started = false
        var currentPort = DEFAULT_PORT
        // Try up to 10 different ports if 8080 is in use
        for (p in DEFAULT_PORT..DEFAULT_PORT + 10) {
            try {
                val server = MjpegServer(p)
                server.onAllClientsDisconnected = {
                    mainHandler.post { stopStreamingAndSelf() }
                }
                server.statusProvider = {
                    val (level, charging) = readBatteryStatus()
                    val res = _resolution.value.size
                    MjpegServer.StreamStatus(
                        battery = level,
                        charging = charging,
                        fps = _targetFps.value,
                        width = res.width,
                        height = res.height,
                        codec = "h264"
                    )
                }
                server.start()
                mjpegServer = server
                currentPort = p
                started = true
                break
            } catch (_: Exception) {
                // Port in use, retry next port
            }
        }
        
        if (!started) {
            // Failed to bind to any port, abort streaming
            releaseWakeLock()
            stopForeground(STOP_FOREGROUND_REMOVE)
            _isStreaming.value = false
            return
        }

        // Update notification with the actual bound port
        postForegroundNotification(currentPort)
        
        registerNsd(currentPort)
        mjpegServer.onH264ClientConnected = {
            synchronized(encoderLock) { h264Encoder?.requestKeyFrame() }
        }
        synchronized(encoderLock) { encoderEnabled = true }
        initCamera()
        _isStreaming.value = true
        refreshStreamUrl(currentPort)

        // Schedule OLED saver after 1 minute of streaming.
        mainHandler.postDelayed(screenSaverRunnable, SCREEN_SAVER_DELAY_MS)
    }

    private fun readBatteryStatus(): Pair<Int, Boolean> {
        val bm = getSystemService(BATTERY_SERVICE) as BatteryManager
        val level = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY)
        val charging = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            bm.isCharging
        } else {
            val intent = registerReceiver(null, android.content.IntentFilter(android.content.Intent.ACTION_BATTERY_CHANGED))
            val status = intent?.getIntExtra(BatteryManager.EXTRA_STATUS, -1) ?: -1
            status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL
        }
        return Pair(level, charging)
    }

    /** Stop all streaming activity; the service stays alive if still bound. */
    fun stopStreaming() {
        if (!_isStreaming.value) return
        mainHandler.removeCallbacks(screenSaverRunnable)
        _isScreenSaverActive.value = false
        unregisterNsd()
        releaseCamera()
        synchronized(encoderLock) {
            encoderEnabled = false
            h264Encoder?.release()
            h264Encoder = null
        }
        mjpegServer.onAllClientsDisconnected = null  // prevent stale callbacks
        mjpegServer.onH264ClientConnected    = null
        mjpegServer.statusProvider           = null
        mjpegServer.stop()
        releaseWakeLock()
        stopForeground(STOP_FOREGROUND_REMOVE)
        _isStreaming.value = false
        _streamUrl.value   = null
    }

    private fun stopStreamingAndSelf() {
        stopStreaming()
        stopSelf()
    }

    /**
     * Dismiss the OLED saver overlay (called when the user taps the black screen).
     * Resets the auto-timer so it will trigger again after another minute.
     */
    fun dismissScreenSaver() {
        _isScreenSaverActive.value = false
        if (_isStreaming.value) {
            mainHandler.removeCallbacks(screenSaverRunnable)
            mainHandler.postDelayed(screenSaverRunnable, SCREEN_SAVER_DELAY_MS)
        }
    }

    /**
     * Switch between front and back camera.
     * Safe to call while streaming; triggers a camera rebind.
     */
    fun setLensFacing(useFront: Boolean) {
        _isFrontCamera.value = useFront
        cameraSelector = if (useFront)
            CameraSelector.DEFAULT_FRONT_CAMERA
        else
            CameraSelector.DEFAULT_BACK_CAMERA
        if (_isStreaming.value) rebindCamera()
    }

    /**
     * Change the stream resolution. Rebuilds ImageAnalysis with the new
     * ResolutionStrategy and rebinds the camera if currently streaming.
     */
    fun setResolution(res: StreamResolution) {
        if (res == _resolution.value) return
        _resolution.value = res
        if (_isStreaming.value) {
            imageAnalysis = buildImageAnalysis()
            rebindCamera()
        }
    }

    /**
     * Attach a [PreviewView] to show live camera output in the Activity.
     * Pass null to detach the preview (e.g. when Activity is paused).
     * ImageAnalysis — and therefore streaming — continues either way.
     */
    fun attachPreview(previewView: PreviewView?) {
        previewUseCase = previewView?.let { pv ->
            Preview.Builder().build().also { it.setSurfaceProvider(pv.surfaceProvider) }
        }
        if (_isStreaming.value) rebindCamera()
    }

    // ── Advanced camera controls ──────────────────────────────────────────────

    fun setTorch(enabled: Boolean) {
        camera?.cameraControl?.enableTorch(enabled)
        _torchEnabled.value = enabled
    }

    fun stepExposure(index: Int) {
        val r = _exposureRange.value
        val clamped = index.coerceIn(r.lower, r.upper)
        camera?.cameraControl?.setExposureCompensationIndex(clamped)
        _exposureIndex.value = clamped
    }

    fun setWhiteBalance(modeName: String) {
        _wbMode.value = modeName
        applyCamera2Options()
    }

    @androidx.annotation.OptIn(ExperimentalCamera2Interop::class)
    private fun applyCamera2Options() {
        val cam = camera ?: return
        val awbMode = when (_wbMode.value) {
            "DAYLIGHT"     -> 5
            "CLOUDY"       -> 7
            "FLUORESCENT"  -> 3
            "INCANDESCENT" -> 2
            else           -> 1  // AUTO
        }
        val fps = _targetFps.value
        val supported = Camera2CameraInfo.from(cam.cameraInfo)
            .getCameraCharacteristic(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES)
        val range = supported?.let { ranges ->
            ranges.firstOrNull { it.lower == fps && it.upper == fps }
                ?: ranges.filter { it.upper >= fps }.maxWithOrNull(compareBy({ it.lower }, { it.upper }))
                ?: ranges.maxWithOrNull(compareBy({ it.upper }, { it.lower }))
        } ?: Range(fps, fps)

        Camera2CameraControl.from(cam.cameraControl).captureRequestOptions = CaptureRequestOptions.Builder()
            .setCaptureRequestOption(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, range)
            .setCaptureRequestOption(CaptureRequest.CONTROL_AWB_MODE, awbMode)
            .build()
    }

    fun tapToFocus(meteringPoint: MeteringPoint) {
        val action = FocusMeteringAction.Builder(meteringPoint)
            .addPoint(meteringPoint, FocusMeteringAction.FLAG_AF or FocusMeteringAction.FLAG_AE)
            .setAutoCancelDuration(3, TimeUnit.SECONDS)
            .build()
        camera?.cameraControl?.startFocusAndMetering(action)
    }

    // ── Camera internals ──────────────────────────────────────────────────────

    private fun initCamera() {
        ProcessCameraProvider.getInstance(this).also { future ->
            future.addListener({
                cameraProvider = future.get()
                imageAnalysis  = buildImageAnalysis()
                rebindCamera()
            }, ContextCompat.getMainExecutor(this))
        }
    }

    /**
     * Builds an [ImageAnalysis] use case pinned to the currently selected
     * resolution via [ResolutionSelector].
     */
    private fun buildImageAnalysis(): ImageAnalysis {
        val target = _resolution.value.size

        val resolutionSelector = ResolutionSelector.Builder()
            .setResolutionStrategy(
                ResolutionStrategy(
                    target,
                    ResolutionStrategy.FALLBACK_RULE_CLOSEST_LOWER_THEN_HIGHER
                )
            )
            .setAspectRatioStrategy(AspectRatioStrategy.RATIO_16_9_FALLBACK_AUTO_STRATEGY)
            .build()

        return ImageAnalysis.Builder()
            .setResolutionSelector(resolutionSelector)
            .setBackpressureStrategy(ImageAnalysis.STRATEGY_KEEP_ONLY_LATEST)
            .setOutputImageFormat(ImageAnalysis.OUTPUT_IMAGE_FORMAT_YUV_420_888)
            .build()
            .also { analysis ->
                analysis.setAnalyzer(analysisExecutor) { proxy -> encodeAndPush(proxy) }
            }
    }

    private fun rebindCamera() {
        val provider = cameraProvider ?: return
        provider.unbindAll()
        val useCases = buildList<UseCase> {
            imageAnalysis?.let { add(it) }
            previewUseCase?.let { add(it) }
        }
        if (useCases.isNotEmpty()) {
            val bound = try {
                camera = provider.bindToLifecycle(this, cameraSelector, *useCases.toTypedArray())
                true
            } catch (e: Exception) {
                Log.w("StreamingService", "Camera bind failed, retrying without preview", e)
                val analysis = imageAnalysis
                if (previewUseCase != null && analysis != null) {
                    runCatching {
                        provider.unbindAll()
                        camera = provider.bindToLifecycle(this, cameraSelector, analysis)
                    }.isSuccess
                } else false
            }
            if (!bound) {
                Log.e("StreamingService", "Failed to bind camera use cases; stopping stream")
                stopStreaming()
                return
            }
            applyCamera2Options()
            camera?.cameraInfo?.exposureState?.exposureCompensationRange?.let { r ->
                _exposureRange.value = r
                val clamped = _exposureIndex.value.coerceIn(r.lower, r.upper)
                if (clamped != _exposureIndex.value) _exposureIndex.value = clamped
            }
            if (_torchEnabled.value) camera?.cameraControl?.enableTorch(true)
            if (_exposureIndex.value != 0) camera?.cameraControl?.setExposureCompensationIndex(_exposureIndex.value)
        }
    }

    private fun releaseCamera() {
        cameraProvider?.unbindAll()
        camera = null
        cameraProvider = null
        imageAnalysis  = null
        previewUseCase = null
    }

    // ── Frame encoding ────────────────────────────────────────────────────────

    private var reusableNv21 = ByteArray(0)
    private val reusableOutStream = ByteArrayOutputStream(1024 * 1024)

    /**
     * Convert YUV_420_888 → NV21 → H.264 (hardware) / JPEG (fallback)
     * on the dedicated analysis executor, pushing compressed packets to MjpegServer.
     */
    private fun encodeAndPush(proxy: ImageProxy) {
        try {
            val needH264 = mjpegServer.hasH264Clients()
            val needMjpeg = mjpegServer.hasMjpegClients()
            if (!needH264 && !needMjpeg) return

            val width  = proxy.width
            val height = proxy.height
            val expectedSize = width * height * 3 / 2
            if (reusableNv21.size != expectedSize) {
                reusableNv21 = ByteArray(expectedSize)
            }
            yuvToNv21(proxy, reusableNv21)

            if (needH264) {
                val ptsUs = proxy.imageInfo.timestamp / 1000L
                // Feed hardware H.264 encoder under lock so stop/resize never races
                synchronized(encoderLock) {
                    if (encoderEnabled) {
                        ensureH264Encoder(width, height)
                        h264Encoder?.encodeFrame(reusableNv21, ptsUs)
                    }
                }
            }

            if (needMjpeg) {
                val yuvImg = YuvImage(reusableNv21, ImageFormat.NV21, width, height, null)
                reusableOutStream.reset()
                yuvImg.compressToJpeg(Rect(0, 0, width, height), jpegQuality, reusableOutStream)
                mjpegServer.pushFrame(reusableOutStream.toByteArray())
            }
        } finally {
            proxy.close()
        }
    }

    private fun ensureH264Encoder(
        w: Int = _resolution.value.size.width,
        h: Int = _resolution.value.size.height
    ) {
        val fps = _targetFps.value
        val bitrate = when {
            h >= 1080 || w >= 1080 -> if (fps >= 60) 10_000_000 else 6_000_000
            h >= 720  || w >= 720  -> if (fps >= 60) 6_000_000 else 3_500_000
            else                   -> if (fps >= 60) 3_000_000 else 2_000_000
        }

        if (h264Encoder == null || h264Encoder?.width != w || h264Encoder?.height != h || h264Encoder?.fps != fps) {
            h264Encoder?.release()
            h264Encoder = H264Encoder(w, h, fps, bitrate) { nalBytes, isKey ->
                val ptsUs = System.nanoTime() / 1000L
                val tsPacket = synchronized(tsMuxer) { tsMuxer.muxNal(nalBytes, ptsUs, isKey) }
                mjpegServer.pushH264Ts(tsPacket)
            }
        }
    }

    /**
     * Converts a CameraX YUV_420_888 [ImageProxy] to a packed NV21 byte array.
     */
    private fun yuvToNv21(image: ImageProxy, nv21: ByteArray) {
        val w = image.width
        val h = image.height
        val yPlane = image.planes[0]
        val uPlane = image.planes[1]
        val vPlane = image.planes[2]

        val ySize = w * h

        val yBuf = yPlane.buffer
        val yRow = yPlane.rowStride
        if (yRow == w) {
            yBuf.get(nv21, 0, ySize)
        } else {
            var pos = 0
            for (row in 0 until h) {
                yBuf.position(row * yRow)
                yBuf.get(nv21, pos, w)
                pos += w
            }
        }

        val vBuf    = vPlane.buffer
        val uBuf    = uPlane.buffer
        val vRowStr = vPlane.rowStride
        val vPixStr = vPlane.pixelStride
        val uRowStr = uPlane.rowStride
        val uPixStr = uPlane.pixelStride

        var offset = ySize
        val halfH  = h / 2
        val halfW  = w / 2
        for (row in 0 until halfH) {
            for (col in 0 until halfW) {
                val vIdx = row * vRowStr + col * vPixStr
                val uIdx = row * uRowStr + col * uPixStr
                nv21[offset++] = vBuf.get(vIdx)
                nv21[offset++] = uBuf.get(uIdx)
            }
        }
    }

    // ── Wake lock ─────────────────────────────────────────────────────────────

    private fun acquireWakeLock() {
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKELOCK_TAG)
            .apply { acquire(MAX_STREAM_MS) }
    }

    private fun releaseWakeLock() {
        wakeLock?.takeIf { it.isHeld }?.release()
        wakeLock = null
    }

    // ── NSD (mDNS) ────────────────────────────────────────────────────────────

    private fun registerNsd(activePort: Int = DEFAULT_PORT) {
        val serviceInfo = NsdServiceInfo().apply {
            serviceName = "PristineCam"
            serviceType = "_pristinecam._tcp."
            port = activePort
        }
        val listener = object : NsdManager.RegistrationListener {
            override fun onServiceRegistered(info: NsdServiceInfo) {}
            override fun onRegistrationFailed(info: NsdServiceInfo, errorCode: Int) {}
            override fun onServiceUnregistered(info: NsdServiceInfo) {}
            override fun onUnregistrationFailed(info: NsdServiceInfo, errorCode: Int) {}
        }
        nsdRegistrationListener = listener
        nsdManager = getSystemService(NSD_SERVICE) as NsdManager
        nsdManager?.registerService(serviceInfo, NsdManager.PROTOCOL_DNS_SD, listener)
    }

    private fun unregisterNsd() {
        try {
            nsdRegistrationListener?.let { nsdManager?.unregisterService(it) }
        } catch (_: Exception) {}
        nsdRegistrationListener = null
        nsdManager = null
    }

    // ── Foreground notification ───────────────────────────────────────────────

    private fun postForegroundNotification(activePort: Int = DEFAULT_PORT) {
        val nm = getSystemService(NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            nm.createNotificationChannel(
                NotificationChannel(NOTIF_CHANNEL_ID, "Camera Stream", NotificationManager.IMPORTANCE_LOW)
                    .apply { description = "PristineCam is streaming" }
            )
        }

        val stopPi = PendingIntent.getService(
            this, 0,
            Intent(this, StreamingService::class.java).apply { action = ACTION_STOP },
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val openPi = PendingIntent.getActivity(
            this, 1,
            Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )

        val notification: Notification = NotificationCompat.Builder(this, NOTIF_CHANNEL_ID)
            .setContentTitle("PristineCam — Streaming")
            .setContentText("Serving camera on port $activePort")
            .setSmallIcon(android.R.drawable.ic_menu_camera)
            .setOngoing(true)
            .setContentIntent(openPi)
            .addAction(android.R.drawable.ic_delete, "Stop", stopPi)
            .build()

        startForeground(NOTIF_ID, notification)
    }

    private fun refreshStreamUrl(activePort: Int = DEFAULT_PORT) {
        val ip = NetworkUtils.getLocalIpAddress() ?: "?.?.?.?"
        _streamUrl.value = "http://$ip:$activePort/video_feed"
    }

    // ── Resolution presets ────────────────────────────────────────────────────

    enum class StreamResolution(val label: String, val size: Size) {
        RES_480P("480p",  Size(848,  480)),
        RES_720P("720p",  Size(1280, 720)),
        RES_1080P("1080p", Size(1920, 1080));
    }

    // ── Constants ─────────────────────────────────────────────────────────────

    companion object {
        const val ACTION_START    = "com.pristinecam.ACTION_START"
        const val ACTION_STOP     = "com.pristinecam.ACTION_STOP"
        const val DEFAULT_PORT    = 8080
        const val DEFAULT_QUALITY = 80  // JPEG quality 0–100

        private const val NOTIF_CHANNEL_ID   = "pristinecam_stream"
        private const val NOTIF_ID           = 1
        private const val WAKELOCK_TAG       = "PristineCam:StreamWakeLock"
        private const val MAX_STREAM_MS      = 6L * 60 * 60 * 1000 // 6 hours max
        private const val SCREEN_SAVER_DELAY_MS = 60_000L           // 1 minute
    }
}
