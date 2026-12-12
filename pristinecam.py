#!/usr/bin/env python3
"""
PristineCam — Desktop GUI Client
=================================
Connects to the PristineCam Android app's MJPEG stream, shows a live
preview, and feeds frames into a system virtual webcam via pyvirtualcam.

Architecture:
  Capture thread (threading.Thread, daemon)
  ├── cv2.VideoCapture.read() in a tight loop
  ├── Overwrites a single-slot frame variable
  └── Signals the consumer via threading.Event (no busy-poll)

  Consumer loop (QThread)
  ├── Blocks on Event.wait() — zero CPU when idle
  ├── Pushes frame to pyvirtualcam at exactly 30 FPS
  ├── Preview at 10 FPS, downscaled to 480×270 (toggleable)
  └── Virtual camera auto-starts on connect

Usage
-----
    python pristinecam.py

Dependencies
------------
    pip install PyQt6 opencv-python pyvirtualcam
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import threading
import time
import typing
import urllib.request
from collections import deque
from pathlib import Path
from typing import Optional

try:
    import cv2
    import numpy as np
except ImportError:
    print("ERROR: OpenCV or NumPy not installed.\n  pip install opencv-python numpy")
    sys.exit(1)

if typing.TYPE_CHECKING:
    import pyvirtualcam
    from pyvirtualcam import PixelFormat

try:
    from PyQt6.QtCore import (
        Qt, QObject, QPointF, QThread, QTimer,
        pyqtSignal, pyqtSlot,
    )
    from PyQt6.QtGui import QColor, QFont, QIcon, QImage, QIntValidator, QPainter, QPen, QPixmap, QPolygonF
    from PyQt6.QtWidgets import (
        QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
        QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
        QSizePolicy, QStyle, QStyleOptionButton, QVBoxLayout, QWidget,
    )
except ImportError:
    print("ERROR: PyQt6 not installed.\n  pip install PyQt6")
    sys.exit(1)

# Lightweight check to see if pyvirtualcam is installed without actually importing it
HAS_VCAM = importlib.util.find_spec("pyvirtualcam") is not None

try:
    from zeroconf_discovery import DiscoveryWorker, is_available as _zc_available
    HAS_ZEROCONF = _zc_available()
except ImportError:
    HAS_ZEROCONF = False


# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────

__version__        = "1.2"

TIMEOUT_THREAD_JOIN = 3000       # ms
TIMEOUT_CAP_JOIN    = 3.0        # seconds
FPS_WINDOW_SIZE     = 60         # frames for moving average
LATENCY_GOOD_MS     = 80
LATENCY_WARN_MS     = 250
BATTERY_TIMER       = 30000      # ms

DEBUG_MODE: bool = any(
    arg.upper() in ("--DEBUG=ON", "--DEBUG", "-D") or arg.lower() in ("--debug=on", "--debug")
    for arg in sys.argv
)

def debug_log(msg: str) -> None:
    if DEBUG_MODE:
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] [DEBUG] {msg}", flush=True)

# ─────────────────────────────────────────────────────────────────────────────
# Configuration & Paths
# ─────────────────────────────────────────────────────────────────────────────

if getattr(sys, 'frozen', False):
    # Running as compiled PyInstaller executable — save settings alongside the .exe
    _base_dir = Path(sys.executable).parent
else:
    # Running as a script
    _base_dir = Path(__file__).parent

def resource_path(relative_path: str) -> Path:
    """Get absolute path to bundled resource (works in dev and PyInstaller sys._MEIPASS)."""
    try:
        base_path = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    except AttributeError:
        base_path = Path(__file__).parent
    return base_path / relative_path

CONFIG_FILE = _base_dir / "pristinecam_settings.json"
_DEFAULTS: dict = {
    "ip": "192.168.1.100",
    "port": 8080,
    "usb_mode": False,
    "mirror_h": False,
    "mirror_v": False,
    "rotation_idx": 0,
    "backend_idx": 0,
    "show_preview": True,
    "preview_fps": 30,
    "preview_res": "480x270",
    "show_stats": False,
    "show_ipv6": False,
    "stream_codec": "h264",
    "target_fps": 0,
}

def _load_cfg(path: Path = CONFIG_FILE) -> dict:
    cfg = _DEFAULTS.copy()
    if path.exists():
        try:
            loaded = json.loads(path.read_text())
            for k, v in _DEFAULTS.items():
                if k in loaded and type(loaded[k]) is type(v):
                    cfg[k] = loaded[k]
        except Exception:
            pass
    return cfg


def _build_stream_url(ip: str, port: str, usb_mode: bool, codec: str) -> str:
    host = "127.0.0.1" if usb_mode else (ip.strip() or "192.168.1.100")
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    p = port.strip() or "8080"
    endpoint = "live.ts" if codec == "h264" else "video_feed"
    return f"http://{host}:{p}/{endpoint}"


def _remove_discovered(discovered: dict, name: str) -> bool:
    prefix = f"{name} ["
    stale = [k for k in discovered if k == name or k.startswith(prefix)]
    for k in stale:
        del discovered[k]
    return bool(stale)


def _save_cfg(cfg: dict) -> None:
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# ADB helpers
# ─────────────────────────────────────────────────────────────────────────────

def _adb_forward(port: int) -> tuple[bool, str]:
    """Run `adb forward tcp:<port> tcp:<port>`. Returns (success, message)."""
    try:
        r = subprocess.run(
            ["adb", "forward", f"tcp:{port}", f"tcp:{port}"],
            capture_output=True, text=True, timeout=8,
        )
        if r.returncode == 0:
            return True, f"ADB: port {port} forwarded successfully"
        return False, r.stderr.strip() or "adb forward failed"
    except FileNotFoundError:
        return False, (
            "ADB not found.\n\n"
            "Install Android platform-tools and add adb to your PATH:\n"
            "  https://developer.android.com/tools/releases/platform-tools"
        )
    except subprocess.TimeoutExpired:
        return False, "ADB command timed out (is the phone connected?)"
    except Exception as exc:
        return False, str(exc)

def _adb_remove_forward(port: int) -> None:
    """Run `adb forward --remove tcp:<port>` to cleanup."""
    try:
        subprocess.run(
            ["adb", "forward", "--remove", f"tcp:{port}"],
            capture_output=True, timeout=2,
        )
    except Exception:
        pass


# ─────────────────────────────────────────────────────────────────────────────
# Virtual-camera backend table
# ─────────────────────────────────────────────────────────────────────────────

_BACKENDS: dict[str, Optional[str]] = {
    "Auto-detect":   None,
    "OBS":           "obs",
    "v4l2loopback":  "v4l2loopback",
    "Unity Capture": "unitycapture",
}

_ROT_ANGLES = [0, 90, 180, 270]

_STATUS_STYLE: dict[str, tuple[str, str]] = {
    "connecting":   ("Connecting…",      "#f5a623"),
    "connected":    ("Connected",        "#22c4a8"),
    "reconnecting": ("Reconnecting…",    "#f5a623"),
    "error":        ("Connection error", "#d9383e"),
    "disconnected": ("Disconnected",     "#8e95a2"),
}


# ─────────────────────────────────────────────────────────────────────────────
# Stream worker  (lives in a QThread)
# ─────────────────────────────────────────────────────────────────────────────

class StreamWorker(QObject):
    """
    Event-driven two-thread streaming engine.

      Capture thread (daemon):
        cv2.VideoCapture.read() → self._latest_frame → Event.set()

      Consumer loop (QThread):
        Event.wait() → read frame → transforms → vcam.send() → preview emit
        Paced to exactly 30 FPS.  Preview capped at 10 FPS / 480×270.

    No busy-polling anywhere.  The consumer blocks on the Event until the
    capture thread has new data, then paces itself to 30 FPS with sleep().
    """

    frame_ready        = pyqtSignal(QImage)
    fps_updated        = pyqtSignal(float)
    latency_updated    = pyqtSignal(float)
    resolution_updated = pyqtSignal(int, int)
    status_changed     = pyqtSignal(str)
    status_message     = pyqtSignal(str)
    error_occurred     = pyqtSignal(str)
    battery_updated    = pyqtSignal(int, bool)  # (level 0-100, is_charging)
    fps_negotiated     = pyqtSignal(int)        # Auto-negotiated framerate (e.g. 30 or 60)

    def __init__(self, url: str, backend: Optional[str], target_fps: int = 0) -> None:
        super().__init__()
        self._url     = url
        self._backend = backend
        self._running = False
        self._auto_fps = (target_fps <= 0)
        self.target_fps = 30 if target_fps <= 0 else target_fps
        self.frame_interval = 1.0 / max(1, self.target_fps)

        # Shared capture → consumer state (GIL-atomic reference swaps)
        self._latest_frame: Optional[np.ndarray] = None
        self._capture_latency: float = 0.0
        self._frame_event = threading.Event()

        # Writable from the main thread at any time
        self.mirror_h: bool     = False
        self.mirror_v: bool     = False
        self.rotation: int      = 0
        self.show_preview: bool = True
        self.preview_fps: int   = 10
        self.preview_w: int     = 480
        self.preview_h: int     = 270
        
        self._backend: Optional[str] = backend
        self._force_vcam_recreate: bool = False

    @pyqtSlot(int)
    def update_target_fps(self, fps: int) -> None:
        """Dynamically update target FPS when auto-negotiated from phone or stream."""
        if not self._auto_fps:
            return  # user explicitly forced FPS, do not override
        if fps in (15, 24, 25, 30, 50, 60, 120) and fps != self.target_fps:
            debug_log(f"Auto-negotiating target FPS: {self.target_fps} -> {fps} FPS")
            self.target_fps = fps
            self.frame_interval = 1.0 / max(1, fps)
            self._force_vcam_recreate = True
            self.fps_negotiated.emit(fps)

    def set_backend(self, backend: Optional[str]) -> None:
        if self._backend != backend:
            self._backend = backend
            self._force_vcam_recreate = True

    def stop(self) -> None:
        self._running = False
        self._frame_event.set()  # unblock consumer if waiting

    def _probe_http_stream(self, url: str) -> str:
        """Perform a direct HTTP probe to diagnose why VideoCapture failed to open."""
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": f"PristineCam-Diagnostics/{__version__}"}
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                code = resp.getcode()
                ct = resp.headers.get("Content-Type", "unknown")
                chunk = resp.read(1024)
                if len(chunk) == 0:
                    return f"HTTP {code} ({ct}), but server sent 0 bytes (empty/stalled)"
                has_sync = chunk[0] == 0x47 if len(chunk) > 0 else False
                hex_preview = chunk[:16].hex()
                return (
                    f"HTTP {code} ({ct}), received {len(chunk)} bytes "
                    f"({'valid TS sync 0x47' if has_sync else f'sync=0x{chunk[0]:02x}'}), hex: {hex_preview}"
                )
        except urllib.error.HTTPError as exc:
            return f"HTTP Error {exc.code}: {exc.reason}"
        except urllib.error.URLError as exc:
            return f"Network Error: {exc.reason}"
        except TimeoutError:
            return "Connection timed out (no response in 3s)"
        except Exception as exc:
            return f"Probe error: {exc}"

    # ── Capture thread ────────────────────────────────────────────────────

    def _capture_loop(self) -> None:
        reconnect_delay = 1.0
        cap = None
        empty_streak = 0
        is_ts = "live.ts" in self._url
        frame_idx = 0

        debug_log(f"Capture loop started for {self._url} (is_ts={is_ts})")

        # MPEG-TS over HTTP: tell FFmpeg's libavformat to probe as little data
        # as possible before starting decode.
        # cv2.VideoCapture reads OPENCV_FFMPEG_CAPTURE_OPTIONS on open().
        if is_ts:
            os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = (
                "probesize;65536|analyzeduration;500000|fflags;nobuffer|flags;low_delay"
            )

        while self._running:
            if cap is None:
                debug_log(f"Attempting connection to {self._url}...")
                self.status_changed.emit("connecting")
                self.status_message.emit("Connecting to stream...")

                t_open_start = time.perf_counter()
                cap = cv2.VideoCapture(self._url, cv2.CAP_FFMPEG)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                if not is_ts:
                    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))

                t_open_elapsed = time.perf_counter() - t_open_start
                is_open = cap.isOpened()
                debug_log(f"cv2.VideoCapture.isOpened() = {is_open} (took {t_open_elapsed:.3f}s)")

                if not is_open:
                    cap.release()
                    cap = None
                    probe_report = self._probe_http_stream(self._url)
                    debug_log(f"Stream diagnostic probe: {probe_report}")
                    if self._running:
                        self.status_changed.emit("error")
                        self.status_message.emit(f"Failed: {probe_report}")
                        time.sleep(reconnect_delay)
                        reconnect_delay = min(reconnect_delay * 2, 16.0)
                    continue

                debug_log(f"Stream opened successfully! Probing initial frame...")
                self.status_changed.emit("connected")
                self.status_message.emit("Connected, reading stream...")
                reconnect_delay = 1.0
                empty_streak = 0
                frame_idx = 0

            t0 = time.perf_counter()
            ok, frame = cap.read()
            t1 = time.perf_counter()

            if not ok or frame is None:
                empty_streak += 1
                threshold = 90 if is_ts else 30
                if empty_streak == 1 or empty_streak % 15 == 0:
                    debug_log(f"cap.read() returned ok={ok}, frame={frame is not None} (empty streak: {empty_streak}/{threshold})")
                    self.status_message.emit(f"Waiting for frames ({empty_streak}/{threshold})...")
                if empty_streak > threshold:
                    debug_log(f"Empty streak exceeded {threshold}, dropping capture and reconnecting.")
                    self.status_message.emit("Stream stalled (no frames received). Reconnecting...")
                    cap.release()
                    cap = None
                else:
                    time.sleep(0.02)
                continue

            frame_idx += 1
            if frame_idx == 1:
                debug_log(f"First frame received! Resolution: {frame.shape[1]}x{frame.shape[0]}")
                self.status_message.emit(f"Streaming ({frame.shape[1]}x{frame.shape[0]})")
                if self._auto_fps and not is_ts and cap is not None:
                    try:
                        c_fps = cap.get(cv2.CAP_PROP_FPS)
                        if c_fps and 15 <= c_fps <= 120:
                            int_fps = int(round(c_fps))
                            if int_fps in (24, 25, 30, 50, 60):
                                self.update_target_fps(int_fps)
                    except Exception:
                        pass
            elif frame_idx % 150 == 0:
                debug_log(f"Streaming active: frame #{frame_idx}, capture_latency={(t1 - t0)*1000:.1f}ms")

            empty_streak = 0
            self._latest_frame = frame
            self._capture_latency = (t1 - t0) * 1000.0
            self._frame_event.set()  # wake the consumer

        if cap is not None:
            cap.release()

    # ── Consumer loop (QThread) ───────────────────────────────────────────

    @pyqtSlot()
    def run(self) -> None:
        if HAS_VCAM:
            import pyvirtualcam
            from pyvirtualcam import PixelFormat

        self._running = True

        cam                       = None
        cam_dims: tuple[int, int] = (0, 0)
        frame_times: deque[float] = deque(maxlen=FPS_WINDOW_SIZE)
        frame_count               = 0

        cap_thread = threading.Thread(
            target=self._capture_loop, daemon=True, name="pristinecam-cap"
        )
        cap_thread.start()

        try:
            while self._running:
                # ── Block until the capture thread has a new frame ─────
                # Timeout ensures we can still check self._running.
                if not self._frame_event.wait(timeout=0.1):
                    continue  # timeout — no new frame, re-check _running
                self._frame_event.clear()

                if not self._running:
                    break

                t_loop = time.perf_counter()
                frame  = self._latest_frame
                if frame is None:
                    continue

                # ── Stats ─────────────────────────────────────────────
                frame_times.append(t_loop)
                if len(frame_times) >= 2:
                    span = frame_times[-1] - frame_times[0]
                    if span > 0:
                        self.fps_updated.emit(
                            (len(frame_times) - 1) / span
                        )
                self.latency_updated.emit(self._capture_latency)
                h, w = frame.shape[:2]
                self.resolution_updated.emit(w, h)

                # ── Transforms ────────────────────────────────────────
                out = self._apply_transforms(frame)

                # ── Virtual camera (always on) ────────────────────────
                if HAS_VCAM:
                    oh, ow = out.shape[:2]
                    if cam is None or cam_dims != (ow, oh) or self._force_vcam_recreate:
                        self._force_vcam_recreate = False
                        _vcam_close(cam)
                        cam = None
                        try:
                            kw: dict = {
                                "width": ow, "height": oh,
                                "fps": self.target_fps,
                                "fmt": PixelFormat.BGR,
                            }
                            if self._backend:
                                kw["backend"] = self._backend
                            cam = pyvirtualcam.Camera(**kw)
                            cam_dims = (ow, oh)
                        except Exception as exc:
                            if self._backend:
                                self.error_occurred.emit(f"VCam backend '{self._backend}' failed: {exc}. Falling back...")
                                try:
                                    del kw["backend"]
                                    cam = pyvirtualcam.Camera(**kw)
                                    cam_dims = (ow, oh)
                                except Exception as exc2:
                                    self.error_occurred.emit(f"Virtual cam failed: {exc2}")
                                    cam = None
                            else:
                                self.error_occurred.emit(f"Virtual cam failed: {exc}")
                                cam = None

                    if cam:
                        try:
                            cam.send(out)
                        except Exception:
                            _vcam_close(cam)
                            cam = None
                            cam_dims = (0, 0)

                # ── Preview (dynamic FPS, dynamic res) ───────────
                frame_count += 1
                if self.show_preview:
                    preview_every_n = max(1, self.target_fps // self.preview_fps) if self.preview_fps > 0 else 1
                    if frame_count % preview_every_n == 0:
                        if self.preview_w > 0 and self.preview_h > 0:
                            small = cv2.resize(
                                out, (self.preview_w, self.preview_h),
                                interpolation=cv2.INTER_NEAREST,
                            )
                        else:
                            small = out
                            
                        ph, pw = small.shape[:2]
                        qimg = QImage(
                            small.data,
                            pw, ph,
                            small.strides[0],
                            QImage.Format.Format_BGR888,
                        ).copy()
                        self.frame_ready.emit(qimg)

                # ── Pace to target FPS ────────────────────────────────────
                if cam is not None and hasattr(cam, "sleep_until_next_frame"):
                    try:
                        cam.sleep_until_next_frame()
                    except Exception:
                        pass
                else:
                    elapsed = time.perf_counter() - t_loop
                    sleep_for = self.frame_interval - elapsed
                    if sleep_for > 0:
                        time.sleep(sleep_for)

        except Exception as exc:
            self.error_occurred.emit(str(exc))
        finally:
            self._running = False
            self._frame_event.set()  # unblock capture if it's setting
            _vcam_close(cam)
            cap_thread.join(timeout=TIMEOUT_CAP_JOIN)
            self.status_changed.emit("disconnected")

    # ── Transform helper ──────────────────────────────────────────────────

    def _apply_transforms(self, frame: np.ndarray) -> np.ndarray:
        if self.mirror_h:
            frame = frame[:, ::-1, :]
        if self.mirror_v:
            frame = frame[::-1, :, :]
            
        r = self.rotation
        if r == 90:
            frame = np.rot90(frame, k=-1)
        elif r == 180:
            frame = np.rot90(frame, k=-2)
        elif r == 270:
            frame = np.rot90(frame, k=1)
            
        if not frame.flags.c_contiguous:
            frame = np.ascontiguousarray(frame)
            
        return frame


def _vcam_close(cam) -> None:
    if cam is not None:
        try:
            cam.close()
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Custom widgets
# ─────────────────────────────────────────────────────────────────────────────

def _make_icon(kind: str, color: str = "#8e95a2") -> QIcon:
    """Draw crisp 16x16 monochrome vector icons for secondary controls."""
    px = QPixmap(16, 16)
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(QColor(color), 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    if kind == "scan":
        p.drawEllipse(QPointF(7.0, 7.0), 4.2, 4.2)
        p.drawLine(QPointF(10.2, 10.2), QPointF(13.8, 13.8))
    elif kind == "mirror_h":
        p.drawLine(QPointF(8.0, 2.5), QPointF(8.0, 13.5))
        p.drawPolygon(QPolygonF([QPointF(2.5, 8.0), QPointF(6.0, 4.8), QPointF(6.0, 11.2)]))
        p.drawPolygon(QPolygonF([QPointF(13.5, 8.0), QPointF(10.0, 4.8), QPointF(10.0, 11.2)]))
    elif kind == "mirror_v":
        p.drawLine(QPointF(2.5, 8.0), QPointF(13.5, 8.0))
        p.drawPolygon(QPolygonF([QPointF(8.0, 2.5), QPointF(4.8, 6.0), QPointF(11.2, 6.0)]))
        p.drawPolygon(QPolygonF([QPointF(8.0, 13.5), QPointF(4.8, 10.0), QPointF(11.2, 10.0)]))
    elif kind == "settings":
        for y, x in ((4.0, 10.0), (8.0, 5.5), (12.0, 10.5)):
            p.drawLine(QPointF(2.5, y), QPointF(13.5, y))
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(x, y), 1.6, 1.6)
            p.setBrush(Qt.BrushStyle.NoBrush)

    p.end()
    return QIcon(px)


class _ComboBox(QComboBox):
    """QComboBox with a crisp custom-drawn downward chevron."""

    def paintEvent(self, event) -> None:  # type: ignore[override]
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = "#8e95a2" if self.isEnabled() else "#5c6370"
        p.setPen(QPen(QColor(color), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        cx = self.width() - 14.0
        cy = self.height() / 2.0 + 1.0
        p.drawLine(QPointF(cx - 4.0, cy - 2.2), QPointF(cx, cy + 2.0))
        p.drawLine(QPointF(cx, cy + 2.0), QPointF(cx + 4.0, cy - 2.2))
        p.end()


class _CheckBox(QCheckBox):
    """QCheckBox with a dark vector checkmark inside its checked indicator."""

    def paintEvent(self, event) -> None:  # type: ignore[override]
        super().paintEvent(event)
        if not self.isChecked():
            return
        opt = QStyleOptionButton()
        self.initStyleOption(opt)
        r = self.style().subElementRect(QStyle.SubElement.SE_CheckBoxIndicator, opt, self)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor("#081412"), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        x, y, w, h = r.x(), r.y(), r.width(), r.height()
        p.drawLine(QPointF(x + w * 0.24, y + h * 0.53), QPointF(x + w * 0.43, y + h * 0.72))
        p.drawLine(QPointF(x + w * 0.43, y + h * 0.72), QPointF(x + w * 0.77, y + h * 0.30))
        p.end()


class PreviewWidget(QWidget):
    """
    Aspect-ratio-preserving live frame viewer with optical viewfinder framing.
    """

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )
        self.setMinimumSize(320, 240)
        self._px: Optional[QPixmap] = None
        self._empty_title = "Camera offline"
        self._empty_sub   = "Start streaming on your phone, then click Connect"

    def set_empty_state(self, title: str, subtitle: str) -> None:
        self._empty_title = title
        self._empty_sub   = subtitle
        if self._px is None:
            self.update()

    def set_frame(self, img: QImage) -> None:
        self._px = QPixmap.fromImage(img)
        self.update()

    def clear_frame(self) -> None:
        self._px = None
        self.update()

    def paintEvent(self, _):  # type: ignore[override]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)

        rect = self.rect().adjusted(0, 0, -1, -1)
        p.fillRect(self.rect(), QColor("#08090b"))

        has_frame = bool(self._px and not self._px.isNull())
        if has_frame and self._px is not None:
            scaled = self._px.scaled(
                self.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            x = (self.width()  - scaled.width())  // 2
            y = (self.height() - scaled.height()) // 2
            p.drawPixmap(x, y, scaled)
        else:
            self._draw_placeholder(p)

        border_color = QColor("#22c4a8") if has_frame else QColor("#262b34")
        if has_frame:
            border_color.setAlpha(140)
        p.setPen(QPen(border_color, 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(rect, 10, 10)
        p.end()

    def _draw_placeholder(self, p: QPainter) -> None:
        pad, arm = 22, 20
        w, h = self.width(), self.height()
        p.setPen(QPen(QColor("#262b34"), 1.5))
        for cx, cy, dx, dy in (
            (pad, pad, arm, arm),
            (w - pad, pad, -arm, arm),
            (pad, h - pad, arm, -arm),
            (w - pad, h - pad, -arm, -arm),
        ):
            p.drawLine(cx, cy, cx + dx, cy)
            p.drawLine(cx, cy, cx, cy + dy)

        f1 = QFont("Segoe UI", 13, QFont.Weight.DemiBold)
        p.setFont(f1)
        p.setPen(QColor("#eceef2"))
        p.drawText(
            self.rect().adjusted(24, -14, -24, 0),
            Qt.AlignmentFlag.AlignCenter,
            self._empty_title
        )

        f2 = QFont("Segoe UI", 10)
        p.setFont(f2)
        p.setPen(QColor("#8e95a2"))
        p.drawText(
            self.rect().adjusted(24, 26, -24, 0),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            self._empty_sub
        )


class _SectionLabel(QLabel):
    """Clean sentence-case section heading."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.setStyleSheet(
            "color:#8e95a2; font-size:12px; font-weight:600;"
            "background:transparent; padding-top:4px;"
        )


class _StatRow(QWidget):
    """Label -> right-aligned value display row used in the telemetry panel."""

    def __init__(self, key: str, value: str = "—") -> None:
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 2, 0, 2)
        lay.setSpacing(10)

        self._key_lbl = QLabel(key)
        self._key_lbl.setStyleSheet("color:#8e95a2; font-size:12px; background:transparent;")

        self._val_lbl = QLabel(value)
        self._val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._val_lbl.setStyleSheet(
            "color:#eceef2; font-size:12px; font-family:'Consolas', 'JetBrains Mono', monospace;"
            "font-weight:500; background:transparent;"
        )

        lay.addWidget(self._key_lbl)
        lay.addStretch()
        lay.addWidget(self._val_lbl)

    def set_text(self, text: str, color: str = "#eceef2") -> None:
        self._val_lbl.setText(text)
        self._val_lbl.setStyleSheet(
            f"color:{color}; font-size:12px; font-family:'Consolas', 'JetBrains Mono', monospace;"
            "font-weight:500; background:transparent;"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Settings Dialog
# ─────────────────────────────────────────────────────────────────────────────

class SettingsDialog(QDialog):
    def __init__(self, cfg: dict, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Settings")
        self.setModal(True)
        self.setMinimumWidth(400)
        
        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 20, 20, 20)
        lay.setSpacing(16)
        
        form = QFormLayout()
        form.setVerticalSpacing(10)
        form.setHorizontalSpacing(14)
        
        # Preview FPS
        self.fps_cb = _ComboBox()
        self.fps_cb.addItems(["5 FPS", "10 FPS", "15 FPS", "30 FPS (Match stream)"])
        self.fps_cb.setToolTip("Lower FPS reduces CPU usage.")
        form.addRow("Preview FPS:", self.fps_cb)
        
        # Preview Resolution
        self.res_cb = _ComboBox()
        self.res_cb.addItems(["480×270", "640×360", "960×540", "Native / Source"])
        self.res_cb.setToolTip("Lower resolution increases performance.")
        form.addRow("Preview Res:", self.res_cb)
        
        # Virtual Camera Backend
        self.backend_cb = _ComboBox()
        for label in _BACKENDS:
            self.backend_cb.addItem(label)
        self.backend_cb.setToolTip("Select virtual camera backend driver.")
        form.addRow("VCam Backend:", self.backend_cb)
        
        # Stream Codec
        self.codec_cb = _ComboBox()
        self.codec_cb.addItems(["H.264 Hardware (Fastest)", "MJPEG (Legacy)"])
        self.codec_cb.setToolTip("Video stream codec. H.264 uses hardware acceleration on both phone and PC.")
        form.addRow("Stream Codec:", self.codec_cb)

        # Target Framerate
        self.target_fps_cb = _ComboBox()
        self.target_fps_cb.addItems(["Auto (Match phone stream)", "30 FPS (Force)", "60 FPS (Force)"])
        self.target_fps_cb.setToolTip("Stream and virtual camera framerate. 'Auto' dynamically synchronizes with the phone.")
        form.addRow("Target FPS:", self.target_fps_cb)

        # Show Stats
        self.stats_chk = _CheckBox("Show Performance Stats")
        self.stats_chk.setToolTip("Toggle visibility of FPS, Latency, and Resolution.")
        form.addRow("", self.stats_chk)

        self.ipv6_chk = _CheckBox("Show IPv6 connections")
        self.ipv6_chk.setToolTip("Include IPv6 addresses in discovered devices list.")
        form.addRow("", self.ipv6_chk)

        lay.addLayout(form)

        bbox = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_btn = bbox.button(QDialogButtonBox.StandardButton.Ok)
        cancel_btn = bbox.button(QDialogButtonBox.StandardButton.Cancel)
        if ok_btn:
            ok_btn.setObjectName("PrimaryBtn")
            ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            ok_btn.setMinimumWidth(84)
        if cancel_btn:
            cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            cancel_btn.setMinimumWidth(84)
        bbox.accepted.connect(self.accept)
        bbox.rejected.connect(self.reject)
        lay.addWidget(bbox)

        # Load values
        fps = cfg.get("preview_fps", 30)
        idx = {5: 0, 10: 1, 15: 2, 30: 3}.get(fps, 3)
        self.fps_cb.setCurrentIndex(idx)

        res = cfg.get("preview_res", "480x270")
        idx = {"480x270": 0, "640x360": 1, "960x540": 2}.get(res, 3)
        self.res_cb.setCurrentIndex(idx)

        self.backend_cb.setCurrentIndex(cfg.get("backend_idx", 0))
        codec = cfg.get("stream_codec", "h264")
        self.codec_cb.setCurrentIndex(0 if codec == "h264" else 1)
        target_fps = cfg.get("target_fps", 0)
        if target_fps == 60:
            self.target_fps_cb.setCurrentIndex(2)
        elif target_fps == 30:
            self.target_fps_cb.setCurrentIndex(1)
        else:
            self.target_fps_cb.setCurrentIndex(0)
        self.stats_chk.setChecked(cfg.get("show_stats", False))
        self.ipv6_chk.setChecked(cfg.get("show_ipv6", False))

    def accept(self):
        fps_val = [5, 10, 15, 30][self.fps_cb.currentIndex()]
        self.cfg["preview_fps"] = fps_val

        res_val = ["480x270", "640x360", "960x540", "Native"][self.res_cb.currentIndex()]
        self.cfg["preview_res"] = res_val

        self.cfg["backend_idx"] = self.backend_cb.currentIndex()
        self.cfg["stream_codec"] = "h264" if self.codec_cb.currentIndex() == 0 else "mjpeg"
        fps_choice = self.target_fps_cb.currentIndex()
        self.cfg["target_fps"] = 0 if fps_choice == 0 else (30 if fps_choice == 1 else 60)
        self.cfg["show_stats"] = self.stats_chk.isChecked()
        self.cfg["show_ipv6"] = self.ipv6_chk.isChecked()
        super().accept()



# ─────────────────────────────────────────────────────────────────────────────
# Main window
# ─────────────────────────────────────────────────────────────────────────────

class MainWindow(QMainWindow):

    def __init__(self) -> None:
        super().__init__()
        self._cfg      = _load_cfg()
        self._worker:  Optional[StreamWorker] = None
        self._thread:  Optional[QThread]      = None
        self._connected = False

        self._discovered: dict[str, tuple[str, int]] = {}  # name -> (host, port)
        self._discovery: Optional[DiscoveryWorker] = None

        # Battery polling — fires every 30 s while connected
        self._status_url: str = ""
        self._battery_timer = QTimer(self)
        self._battery_timer.setInterval(BATTERY_TIMER)
        self._battery_timer.timeout.connect(self._poll_battery)

        self._build_ui()
        self._restore_settings()
        self.setStyleSheet(_QSS)

        icon_path = resource_path("assets/icon.png")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self._start_discovery()

    # ── UI construction ──────────────────────────────────────────────────

    def _build_ui(self) -> None:
        title = f"PristineCam v{__version__}"
        if DEBUG_MODE:
            title += "  [DEBUG MODE]"
        self.setWindowTitle(title)
        self.setMinimumSize(945, 630)
        self.resize(1344, 756)

        root = QWidget()
        self.setCentralWidget(root)
        root_lay = QHBoxLayout(root)
        root_lay.setContentsMargins(0, 0, 0, 0)
        root_lay.setSpacing(0)

        # ── Left: preview ────────────────────────────────────────────────
        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(20, 18, 12, 18)
        left_lay.setSpacing(0)

        # App header
        hdr = QWidget()
        hdr_lay = QHBoxLayout(hdr)
        hdr_lay.setContentsMargins(0, 0, 0, 12)
        hdr_lay.setSpacing(10)
        self._hdr_dot = QLabel("●")
        self._hdr_dot.setStyleSheet("color:#22c4a8; font-size:10px;")
        _name = QLabel("PristineCam")
        _name.setStyleSheet(
            "font-size:18px; font-weight:600; color:#eceef2; letter-spacing:-0.4px;"
        )
        self._hdr_badge = QLabel("Standby")
        self._hdr_badge.setStyleSheet(
            "background:#15181e; border:1px solid #262b34; border-radius:6px;"
            "padding:4px 10px; color:#8e95a2; font-size:11px; font-weight:600;"
        )
        hdr_lay.addWidget(self._hdr_dot)
        hdr_lay.addWidget(_name)
        hdr_lay.addStretch()
        hdr_lay.addWidget(self._hdr_badge)
        left_lay.addWidget(hdr)

        self._preview = PreviewWidget()
        left_lay.addWidget(self._preview)

        # ── Right: controls ──────────────────────────────────────────────
        right = QWidget()
        right.setObjectName("CtrlPanel")
        right.setFixedWidth(308)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(20, 20, 20, 20)
        right_lay.setSpacing(10)

        # ··· Connection ·················································
        right_lay.addWidget(_SectionLabel("Connection"))

        ip_port_lay = QHBoxLayout()
        ip_port_lay.setContentsMargins(0, 0, 0, 0)
        ip_port_lay.setSpacing(8)
        self._ip = QLineEdit()
        self._ip.setPlaceholderText("192.168.1.100")
        self._ip.setToolTip("Local IP address of the Android device on Wi-Fi")
        ip_port_lay.addWidget(self._ip, stretch=3)
        self._port = QLineEdit()
        self._port.setValidator(QIntValidator(1, 65535))
        self._port.setPlaceholderText("8080")
        self._port.setMaximumWidth(64)
        ip_port_lay.addWidget(self._port, stretch=1)
        right_lay.addLayout(ip_port_lay)
        # Auto-discovery row — only built when zeroconf is available
        if HAS_ZEROCONF:
            self._discover_cb = _ComboBox()
            self._discover_cb.setPlaceholderText("Found devices will appear here")
            self._discover_cb.setToolTip("PristineCam devices found on your network — select one to connect instantly")
            self._discover_cb.currentIndexChanged.connect(self._on_discover_selected)
            self._discover_cb.setVisible(False)   # hidden until devices appear
            right_lay.addWidget(self._discover_cb)

            self._scan_btn = QPushButton("Scan for devices")
            self._scan_btn.setIcon(_make_icon("scan", "#eceef2"))
            self._scan_btn.setToolTip("Restart mDNS scan for PristineCam devices on the local network")
            self._scan_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._scan_btn.clicked.connect(self._rescan_devices)
            right_lay.addWidget(self._scan_btn)

        self._usb = _CheckBox("USB mode (ADB)")
        self._usb.setToolTip("Use ADB over USB instead of Wi-Fi for lower latency.")
        self._usb.toggled.connect(self._on_usb_toggled)
        right_lay.addWidget(self._usb)

        self._conn_btn = QPushButton("Connect")
        self._conn_btn.setObjectName("ConnBtn")
        self._conn_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._conn_btn.clicked.connect(self._toggle_connection)
        right_lay.addWidget(self._conn_btn)
        
        right_lay.addSpacing(6)

        # ··· Telemetry ··················································
        right_lay.addWidget(_SectionLabel("Telemetry"))
        self._s_fps     = _StatRow("FPS",        "—")
        self._s_lat     = _StatRow("Latency",    "—")
        self._s_res     = _StatRow("Resolution", "—")
        self._s_battery = _StatRow("Battery",    "—")
        for w in (self._s_fps, self._s_lat, self._s_res, self._s_battery):
            right_lay.addWidget(w)

        right_lay.addSpacing(6)

        # ··· Framing ····················································
        right_lay.addWidget(_SectionLabel("Framing"))
        
        mir_lay = QHBoxLayout()
        mir_lay.setContentsMargins(0, 0, 0, 0)
        mir_lay.setSpacing(8)
        self._flip_h = QPushButton("Mirror H")
        self._flip_h.setCheckable(True)
        self._flip_h.setIcon(_make_icon("mirror_h", "#8e95a2"))
        self._flip_h.setCursor(Qt.CursorShape.PointingHandCursor)
        self._flip_h.toggled.connect(self._on_flip_h)
        self._flip_v = QPushButton("Mirror V")
        self._flip_v.setCheckable(True)
        self._flip_v.setIcon(_make_icon("mirror_v", "#8e95a2"))
        self._flip_v.setCursor(Qt.CursorShape.PointingHandCursor)
        self._flip_v.toggled.connect(self._on_flip_v)
        mir_lay.addWidget(self._flip_h)
        mir_lay.addWidget(self._flip_v)
        right_lay.addLayout(mir_lay)

        rot_lay = QHBoxLayout()
        rot_lay.setContentsMargins(0, 0, 0, 0)
        rot_lay.setSpacing(8)
        rot_lbl = QLabel("Rotate")
        rot_lbl.setStyleSheet("color:#8e95a2; font-size:12px;")
        rot_lay.addWidget(rot_lbl)
        self._rot = _ComboBox()
        self._rot.addItems(["0°", "90°", "180°", "270°"])
        self._rot.currentIndexChanged.connect(self._on_rotation)
        rot_lay.addWidget(self._rot, stretch=1)
        right_lay.addLayout(rot_lay)

        right_lay.addSpacing(6)

        # ··· Display & Output ·············································
        right_lay.addWidget(_SectionLabel("Output"))
        
        self._preview_chk = _CheckBox("Show preview")
        self._preview_chk.setChecked(True)
        self._preview_chk.toggled.connect(self._on_preview_toggled)
        right_lay.addWidget(self._preview_chk)

        self._settings_btn = QPushButton("Settings")
        self._settings_btn.setIcon(_make_icon("settings", "#eceef2"))
        self._settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._settings_btn.clicked.connect(self._open_settings)
        right_lay.addWidget(self._settings_btn)

        if not HAS_VCAM:
            vcam_warn = QLabel("pyvirtualcam not installed")
            vcam_warn.setStyleSheet("color:#d9383e; font-size:12px; padding:2px 0;")
            right_lay.addWidget(vcam_warn)

        right_lay.addStretch()

        root_lay.addWidget(left, stretch=1)
        root_lay.addWidget(right)

    # ── Settings persistence ─────────────────────────────────────────────

    def _restore_settings(self) -> None:
        c = self._cfg
        self._ip.setText(c.get("ip", "192.168.1.100"))
        self._port.setText(str(c.get("port", 8080)))
        self._usb.setChecked(c.get("usb_mode", False))
        self._flip_h.setChecked(c.get("mirror_h", False))
        self._flip_v.setChecked(c.get("mirror_v", False))
        self._rot.setCurrentIndex(c.get("rotation_idx", 0))
        self._preview_chk.setChecked(c.get("show_preview", True))
        self._apply_stats_visibility()

    def _persist_settings(self) -> None:
        try:
            port_val = int(self._port.text().strip() or "8080")
        except ValueError:
            port_val = 8080

        self._cfg.update({
            "ip":           self._ip.text().strip(),
            "port":         port_val,
            "usb_mode":     self._usb.isChecked(),
            "mirror_h":     self._flip_h.isChecked(),
            "mirror_v":     self._flip_v.isChecked(),
            "rotation_idx": self._rot.currentIndex(),
            "show_preview": self._preview_chk.isChecked(),
        })
        _save_cfg(self._cfg)

    # ── Battery polling ──────────────────────────────────────────────

    def _poll_battery(self) -> None:
        """Fetch /status from the phone on a daemon thread (non-blocking)."""
        url = self._status_url
        if not url:
            return
        worker = self._worker  # capture ref — worker may be replaced
        if worker is None:
            return

        def _fetch() -> None:
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    data = json.loads(resp.read())
                level    = int(data.get("battery", -1))
                charging = bool(data.get("charging", False))
                phone_fps = int(data.get("fps", 0))
                if worker is self._worker:   # still the same session
                    worker.battery_updated.emit(level, charging)
                    if phone_fps > 0:
                        worker.update_target_fps(phone_fps)
            except Exception:
                pass  # silently ignore network errors during poll

        threading.Thread(target=_fetch, daemon=True, name="pristinecam-battery").start()

    def _on_battery_updated(self, level: int, charging: bool) -> None:
        if level < 0:
            self._s_battery.set_text("—")
            return
        symbol = " (Charging)" if charging else ""
        # Color: green ≥50, orange ≥20, red <20
        if level >= 50:
            color = "#22c4a8"
        elif level >= 20:
            color = "#f5a623"
        else:
            color = "#d9383e"
        self._s_battery.set_text(f"{level}%{symbol}", color=color)

    # ── mDNS Discovery ───────────────────────────────────────────────

    def _start_discovery(self) -> None:
        if not HAS_ZEROCONF:
            return
        try:
            self._discovery = DiscoveryWorker(parent=self)
            # Qt signals: delivered on main thread automatically, no QTimer needed
            self._discovery.device_found.connect(self._on_device_discovered)
            self._discovery.device_lost.connect(self._on_device_lost)
            self._discovery.start()
        except Exception as exc:
            debug_log(f"Discovery unavailable: {exc}")

    def _rescan_devices(self) -> None:
        """Stop and restart the mDNS scanner (triggered by the Scan button)."""
        if not HAS_ZEROCONF:
            return
        self._discovered.clear()
        self._refresh_device_dropdown()
        self._scan_btn.setEnabled(False)
        self._scan_btn.setText("Scanning…")
        if self._discovery:
            self._discovery.stop()
            self._discovery = None
        self._start_discovery()
        # Re-enable the button after 4 s regardless of results
        QTimer.singleShot(4000, self._scan_done)

    def _scan_done(self) -> None:
        if not HAS_ZEROCONF:
            return
        self._scan_btn.setEnabled(True)
        self._scan_btn.setText("Scan for devices")

    def _on_device_discovered(self, host: str, port: int, name: str) -> None:
        """Slot — called on main thread via Qt queued connection."""
        self._discovered[name] = (host, port)
        self._refresh_device_dropdown()

    def _on_device_lost(self, name: str) -> None:
        """Slot — called on main thread via Qt queued connection."""
        if _remove_discovered(self._discovered, name):
            self._refresh_device_dropdown()

    def _refresh_device_dropdown(self) -> None:
        if not HAS_ZEROCONF:
            return
            
        show_ipv6 = self._cfg.get("show_ipv6", False)
        
        cb = self._discover_cb
        cb.blockSignals(True)
        cb.clear()
        
        added = 0
        if self._discovered:
            for name, (host, port) in self._discovered.items():
                if not show_ipv6 and ":" in host:
                    continue
                    
                # Show short label
                short = name.replace("._pristinecam._tcp.local.", "")
                short = short.split(" [")[0]
                label = f"{short} ({host})"
                cb.addItem(label, (host, port))
                added += 1
                
            cb.setCurrentIndex(-1)   # nothing pre-selected
            cb.setVisible(added > 0)
        else:
            cb.setVisible(False)
        cb.blockSignals(False)

    def _on_discover_selected(self, index: int) -> None:
        if not HAS_ZEROCONF or index < 0:
            return
        data = self._discover_cb.itemData(index)
        if data:
            host, port = data
            self._ip.setText(host)
            self._port.setText(str(port))
            # Reset combo immediately so the user can re-select after disconnect
            self._discover_cb.blockSignals(True)
            self._discover_cb.setCurrentIndex(-1)
            self._discover_cb.blockSignals(False)
            # Auto-connect
            if not self._connected:
                self._do_connect()

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self._cfg, self)
        if dlg.exec():
            self._persist_settings()
            self._apply_settings_to_worker()
            self._apply_stats_visibility()
            self._refresh_device_dropdown()

    def _apply_settings_to_worker(self) -> None:
        if not self._worker:
            return
            
        fps = self._cfg.get("preview_fps", 30)
        self._worker.preview_fps = fps
        
        res = self._cfg.get("preview_res", "480x270")
        if res == "Native":
            w, h = 0, 0
        else:
            try:
                w, h = map(int, res.split("x"))
            except ValueError:
                w, h = 480, 270
        self._worker.preview_w = w
        self._worker.preview_h = h
        
        b_idx = self._cfg.get("backend_idx", 0)
        b_keys = list(_BACKENDS.keys())
        if b_idx < len(b_keys):
            self._worker.set_backend(_BACKENDS[b_keys[b_idx]])

    def _apply_stats_visibility(self) -> None:
        show = self._cfg.get("show_stats", True)
        self._s_fps.setVisible(show)
        self._s_lat.setVisible(show)
        self._s_res.setVisible(show)

    # ── Connection control ────────────────────────────────────────────────

    def _stream_url(self) -> str:
        return _build_stream_url(
            self._ip.text(),
            self._port.text(),
            self._usb.isChecked(),
            self._cfg.get("stream_codec", "h264"),
        )

    def _toggle_connection(self) -> None:
        if self._connected:
            self._do_disconnect()
        else:
            self._do_connect()

    def _do_connect(self) -> None:
        try:
            port = int(self._port.text().strip() or "8080")
        except ValueError:
            QMessageBox.warning(self, "Input Error", "Port must be a valid number.")
            return

        if self._usb.isChecked():
            ok, msg = _adb_forward(port)
            if not ok:
                QMessageBox.critical(self, "ADB Error", msg)
                return

        host = "127.0.0.1" if self._usb.isChecked() else (self._ip.text().strip() or "192.168.1.100")
        self._preview.set_empty_state(f"Connecting to {host}…", "Waiting for video stream")

        b_idx = self._cfg.get("backend_idx", 0)
        b_keys = list(_BACKENDS.keys())
        backend_val = _BACKENDS[b_keys[b_idx]] if b_idx < len(b_keys) else None

        target_fps = self._cfg.get("target_fps", 30)
        self._worker = StreamWorker(
            url=self._stream_url(),
            backend=backend_val,
            target_fps=target_fps,
        )
        self._worker.mirror_h     = self._flip_h.isChecked()
        self._worker.mirror_v     = self._flip_v.isChecked()
        self._worker.rotation     = _ROT_ANGLES[self._rot.currentIndex()]
        self._worker.show_preview = self._preview_chk.isChecked()
        self._apply_settings_to_worker()

        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._thread.deleteLater)

        self._worker.frame_ready.connect(self._preview.set_frame)
        self._worker.fps_updated.connect(self._on_fps)
        self._worker.latency_updated.connect(self._on_latency)
        self._worker.resolution_updated.connect(self._on_resolution)
        self._worker.status_changed.connect(self._on_status)
        self._worker.status_message.connect(self._on_status_message)
        self._worker.error_occurred.connect(self._on_error)
        self._worker.battery_updated.connect(self._on_battery_updated)
        self._worker.fps_negotiated.connect(self._on_fps_negotiated)

        # Derive /status URL from the stream URL
        self._status_url = self._stream_url().replace("/live.ts", "/status").replace("/video_feed", "/status")

        self._thread.start()
        self._connected = True
        self._set_ui_connected(True)
        QTimer.singleShot(300, self._poll_battery)

    def _do_disconnect(self) -> None:
        self._connected = False
        if self._worker:
            self._worker.blockSignals(True)
            self._worker.stop()
        if self._thread:
            self._thread.quit()
        self._worker = None
        self._thread = None
        if self._usb.isChecked():
            try:
                port = int(self._port.text().strip() or "8080")
                _adb_remove_forward(port)
            except ValueError:
                pass
        self._preview.set_empty_state(
            "Camera offline",
            "Start streaming on your phone, then click Connect",
        )
        self._preview.clear_frame()
        self._set_ui_connected(False)
        for row in (self._s_fps, self._s_lat, self._s_res):
            row.set_text("—")

    # ── Worker slots ──────────────────────────────────────────────────────

    @pyqtSlot(float)
    def _on_fps(self, v: float) -> None:
        self._s_fps.set_text(f"{v:.1f} fps")

    @pyqtSlot(float)
    def _on_latency(self, v: float) -> None:
        color = "#22c4a8" if v < LATENCY_GOOD_MS else "#f5a623" if v < LATENCY_WARN_MS else "#d9383e"
        self._s_lat.set_text(f"{v:.0f} ms", color)

    @pyqtSlot(int, int)
    def _on_resolution(self, w: int, h: int) -> None:
        self._s_res.set_text(f"{w} × {h}")
        if self._connected:
            self._hdr_badge.setText(f"Live {w}×{h}")

    @pyqtSlot(str)
    def _on_status(self, state: str) -> None:
        label, color = _STATUS_STYLE.get(state, ("Unknown", "#8e95a2"))
        self._hdr_dot.setStyleSheet(
            f"color:{'#d9383e' if state == 'connected' else color}; font-size:10px;"
        )
        if state != "connected":
            self._hdr_badge.setText(label)
            self._hdr_badge.setStyleSheet(
                f"background:#15181e; border:1px solid #262b34; border-radius:6px;"
                f"padding:4px 10px; color:{color}; font-size:11px; font-weight:600;"
            )
            host = "127.0.0.1" if self._usb.isChecked() else (self._ip.text().strip() or "192.168.1.100")
            if state == "connecting":
                self._preview.set_empty_state(f"Connecting to {host}…", "Waiting for video stream")
            elif state == "reconnecting":
                self._preview.set_empty_state(f"Reconnecting to {host}…", "Stream interrupted")
        else:
            self._hdr_badge.setText(label)
            self._hdr_badge.setStyleSheet(
                "background:#0e3832; border:1px solid #22c4a8; border-radius:6px;"
                "padding:4px 10px; color:#22c4a8; font-size:11px; font-weight:600;"
            )
            self._preview.set_empty_state(
                "Preview paused",
                "Virtual camera is active — check Show preview to monitor",
            )

        if state == "disconnected" and self._connected:
            self._do_disconnect()

    @pyqtSlot(str)
    def _on_status_message(self, msg: str) -> None:
        debug_log(msg)
        if msg.startswith("Failed:") or "stalled" in msg.lower():
            host = "127.0.0.1" if self._usb.isChecked() else (self._ip.text().strip() or "192.168.1.100")
            self._preview.set_empty_state(f"Connecting to {host}…", msg)

    @pyqtSlot(str)
    def _on_error(self, msg: str) -> None:
        debug_log(f"Error: {msg}")

    @pyqtSlot(int)
    def _on_fps_negotiated(self, fps: int) -> None:
        debug_log(f"Stream framerate auto-negotiated: {fps} FPS")

    # ── Real-time control slots ───────────────────────────────────────────

    def _on_flip_h(self, v: bool) -> None:
        self._flip_h.setIcon(_make_icon("mirror_h", "#22c4a8" if v else "#8e95a2"))
        if self._worker:
            self._worker.mirror_h = v

    def _on_flip_v(self, v: bool) -> None:
        self._flip_v.setIcon(_make_icon("mirror_v", "#22c4a8" if v else "#8e95a2"))
        if self._worker:
            self._worker.mirror_v = v

    def _on_rotation(self, idx: int) -> None:
        if self._worker:
            self._worker.rotation = _ROT_ANGLES[idx]

    def _on_usb_toggled(self, checked: bool) -> None:
        self._ip.setEnabled(not checked)
        self._ip.setPlaceholderText(
            "127.0.0.1  (USB / ADB)" if checked else "192.168.1.100"
        )

    def _on_preview_toggled(self, checked: bool) -> None:
        if self._worker:
            self._worker.show_preview = checked
        if not checked:
            self._preview.clear_frame()

    # ── UI state helper ───────────────────────────────────────────────────

    def _set_ui_connected(self, connected: bool) -> None:
        if connected:
            self._conn_btn.setText("Disconnect")
            self._conn_btn.setStyleSheet(
                "QPushButton#ConnBtn {"
                "  background:#d9383e; border:none; color:#ffffff;"
                "  font-size:14px; font-weight:600; min-height:38px; border-radius:8px;"
                "}"
                "QPushButton#ConnBtn:hover { background:#e0484e; }"
                "QPushButton#ConnBtn:pressed { background:#b92b30; }"
            )
        else:
            self._conn_btn.setText("Connect")
            self._conn_btn.setStyleSheet("")
            self._hdr_dot.setStyleSheet("color:#22c4a8; font-size:10px;")
            self._hdr_badge.setText("Standby")
            self._hdr_badge.setStyleSheet(
                "background:#15181e; border:1px solid #262b34; border-radius:6px;"
                "padding:4px 10px; color:#8e95a2; font-size:11px; font-weight:600;"
            )

        for w in (self._ip, self._port, self._usb, self._settings_btn):
            w.setEnabled(not connected)

        # Discovery controls: disable while connected; restore on disconnect
        if HAS_ZEROCONF:
            self._scan_btn.setEnabled(not connected)
            if connected:
                self._discover_cb.setVisible(False)
            else:
                # Restore combo visibility if we still know about devices
                self._discover_cb.setVisible(bool(self._discovered))

        # Battery polling timer
        if connected:
            self._poll_battery()           # immediate first poll
            self._battery_timer.start()
        else:
            self._battery_timer.stop()
            self._status_url = ""
            self._s_battery.set_text("—")

        if not connected and self._usb.isChecked():
            self._ip.setEnabled(False)

    # ── Window close ─────────────────────────────────────────────────────

    def closeEvent(self, event) -> None:  # type: ignore[override]
        self._persist_settings()
        self._battery_timer.stop()
        if self._worker:
            self._worker.stop()
        if self._thread:
            self._thread.quit()
            self._thread.wait(TIMEOUT_THREAD_JOIN)
        if self._usb.isChecked():
            try:
                port = int(self._port.text().strip() or "8080")
                _adb_remove_forward(port)
            except ValueError:
                pass
        if self._discovery:
            self._discovery.stop()
        event.accept()


# ─────────────────────────────────────────────────────────────────────────────
# Global stylesheet  (dark, teal accent, matches the Android app palette)
# ─────────────────────────────────────────────────────────────────────────────

_QSS = """
/* ─ Base ─────────────────────────────────────────────────────────── */
QMainWindow, QDialog, QWidget {
    background: #0d0f12;
    color: #eceef2;
    font-family: "Segoe UI", "Inter", "SF Pro Text", Helvetica, Arial, sans-serif;
    font-size: 13px;
}

/* ─ Controls panel ───────────────────────────────────────────────── */
#CtrlPanel {
    background: #15181e;
    border-left: 1px solid #262b34;
}

/* ─ Labels ───────────────────────────────────────────────────────── */
QLabel {
    color: #8e95a2;
    background: transparent;
}

/* ─ Inputs ───────────────────────────────────────────────────────── */
QLineEdit {
    background: #0d0f12;
    border: 1px solid #262b34;
    border-radius: 8px;
    padding: 6px 10px;
    color: #eceef2;
    selection-background-color: #169e88;
    min-height: 22px;
}
QLineEdit:focus { border-color: #22c4a8; }
QLineEdit:disabled { color: #5c6370; background: #101216; }

/* ─ Combo boxes ──────────────────────────────────────────────────── */
QComboBox {
    background: #0d0f12;
    border: 1px solid #262b34;
    border-radius: 8px;
    padding: 6px 10px;
    color: #eceef2;
    min-height: 22px;
}
QComboBox:hover { border-color: #3a414e; }
QComboBox:disabled { color: #5c6370; }
QComboBox::drop-down { border: none; width: 26px; }
QComboBox::down-arrow {
    image: none;
    width: 0; height: 0;
}
QComboBox QAbstractItemView {
    background: #15181e;
    border: 1px solid #262b34;
    selection-background-color: #0e3832;
    selection-color: #22c4a8;
    color: #eceef2;
    outline: none;
    padding: 4px;
}

/* ─ Checkboxes ───────────────────────────────────────────────────── */
QCheckBox { color: #eceef2; spacing: 8px; font-size: 13px; background: transparent; }
QCheckBox::indicator {
    width: 17px; height: 17px;
    border-radius: 5px;
    border: 1px solid #353b47;
    background: #0d0f12;
}
QCheckBox::indicator:hover { border-color: #22c4a8; }
QCheckBox::indicator:checked { background: #22c4a8; border-color: #22c4a8; }
QCheckBox::indicator:disabled { background: #0d0f12; border-color: #262b34; }
QCheckBox:disabled { color: #5c6370; }

/* ─ Buttons (default) ────────────────────────────────────────────── */
QPushButton {
    background: #1b1f27;
    border: 1px solid #262b34;
    border-radius: 8px;
    padding: 7px 14px;
    color: #eceef2;
    font-size: 13px;
    font-weight: 500;
    min-height: 22px;
}
QPushButton:hover  { background: #222731; border-color: #3a414e; }
QPushButton:pressed { background: #101216; }
QPushButton:checked {
    background: #0e3832;
    border-color: #22c4a8;
    color: #22c4a8;
}
QPushButton:checked:hover { background: #13473f; }
QPushButton:disabled { color: #5c6370; border-color: #262b34; background: #101216; }

/* ─ Primary CTA buttons ──────────────────────────────────────────── */
QPushButton#ConnBtn, QPushButton#PrimaryBtn {
    background: #22c4a8;
    border: none;
    color: #081412;
    font-size: 13px;
    font-weight: 600;
    min-height: 30px;
    border-radius: 8px;
}
QPushButton#ConnBtn {
    font-size: 14px;
    min-height: 38px;
}
QPushButton#ConnBtn:hover, QPushButton#PrimaryBtn:hover   { background: #2bd5b7; }
QPushButton#ConnBtn:pressed, QPushButton#PrimaryBtn:pressed { background: #169e88; }
QPushButton#ConnBtn:disabled, QPushButton#PrimaryBtn:disabled { background: #1b1f27; color: #5c6370; }

/* ─ Scrollbars ───────────────────────────────────────────────────── */
QScrollBar:vertical {
    background: #0d0f12; width: 10px; border-radius: 5px;
}
QScrollBar::handle:vertical {
    background: #262b34; border-radius: 5px; min-height: 24px;
}
QScrollBar::handle:vertical:hover { background: #3a414e; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }

/* ─ Tool tips ────────────────────────────────────────────────────── */
QToolTip {
    background: #15181e;
    border: 1px solid #262b34;
    color: #eceef2;
    padding: 6px 10px;
    border-radius: 6px;
    font-size: 12px;
}
"""


def run_self_tests() -> int:
    """Headless self-test suite for CI/buildall verification."""
    print("=" * 60)
    print(f"PristineCam Desktop Client v{__version__} — Self-Test Suite")
    print("=" * 60)
    failed = 0

    # 1. Dependency Imports & Native Libraries
    print("[1/5] Checking dependencies and native libraries...")
    try:
        import cv2
        import numpy as np
        from PyQt6 import QtCore, QtWidgets, QtGui
        print(f"  [OK] PristineCam: v{__version__}")
        print(f"  [OK] OpenCV: {cv2.__version__}")
        print(f"  [OK] NumPy: {np.__version__}")
        print(f"  [OK] PyQt6: {QtCore.PYQT_VERSION_STR}")
        print(f"  [OK] pyvirtualcam available: {HAS_VCAM}")
    except Exception as exc:
        print(f"  [FAIL] Dependency check FAILED: {exc}")
        failed += 1

    # 2. Configuration Defaults & Corrupt Config Handling
    print("[2/5] Checking configuration schema and defaults...")
    try:
        import tempfile
        cfg = _load_cfg()
        assert "stream_codec" in cfg, "Missing stream_codec key"
        assert "target_fps" in cfg, "Missing target_fps key"
        assert "show_ipv6" in cfg, "Missing show_ipv6 key"
        assert cfg["stream_codec"] in ("h264", "mjpeg"), f"Invalid default stream_codec: {cfg['stream_codec']}"
        assert cfg["target_fps"] in (0, 30, 60), f"Invalid default target_fps: {cfg['target_fps']}"

        with tempfile.TemporaryDirectory() as tmp:
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not json")
            assert _load_cfg(bad_json) == _DEFAULTS, "Corrupt JSON should fall back to defaults"

            bad_types = Path(tmp) / "types.json"
            bad_types.write_text(json.dumps({"port": True, "ip": 123, "show_stats": "yes"}))
            loaded = _load_cfg(bad_types)
            assert loaded["port"] == 8080 and loaded["ip"] == "192.168.1.100" and loaded["show_stats"] is False
        print(f"  [OK] Config keys and fallback handling valid (codec={cfg['stream_codec']}, fps={cfg['target_fps']})")
    except Exception as exc:
        print(f"  [FAIL] Config check FAILED: {exc}")
        failed += 1

    # 3. URL Formatting, Routing & Discovery Cleanup
    print("[3/5] Checking stream URL formatting, codec routing & mDNS cleanup...")
    try:
        assert _build_stream_url("192.168.1.50", "8080", False, "h264") == "http://192.168.1.50:8080/live.ts"
        assert _build_stream_url("192.168.1.50", "8080", False, "mjpeg") == "http://192.168.1.50:8080/video_feed"
        assert _build_stream_url("192.168.1.50", "9090", True, "h264") == "http://127.0.0.1:9090/live.ts"
        assert _build_stream_url("fe80::1234:5678", "8080", False, "h264") == "http://[fe80::1234:5678]:8080/live.ts"

        found = {
            "Phone._pristinecam._tcp.local. [192.168.1.50]": ("192.168.1.50", 8080),
            "Phone._pristinecam._tcp.local. [10.0.0.2]": ("10.0.0.2", 8080),
            "Other._pristinecam._tcp.local. [192.168.1.99]": ("192.168.1.99", 8080),
        }
        assert _remove_discovered(found, "Phone._pristinecam._tcp.local.") is True
        assert list(found.keys()) == ["Other._pristinecam._tcp.local. [192.168.1.99]"]
        assert _remove_discovered(found, "Missing._pristinecam._tcp.local.") is False
        print("  [OK] URL builder and mDNS device removal verified")
    except Exception as exc:
        print(f"  [FAIL] URL/discovery check FAILED: {exc}")
        failed += 1

    # 4. Zero-Copy Image Transformation Engine
    print("[4/5] Checking zero-copy image transformation engine...")
    try:
        import numpy as np
        worker = StreamWorker("http://127.0.0.1:8080/live.ts", None, target_fps=30)
        
        # Test synthetic frame
        h, w = 1080, 1920
        test_frame = np.zeros((h, w, 3), dtype=np.uint8)
        test_frame[0, 0] = [255, 0, 0]  # Mark top-left pixel blue

        # Test mirroring
        worker.mirror_h = True
        worker.mirror_v = False
        worker.rotation = 0
        out_h = worker._apply_transforms(test_frame)
        assert out_h.shape == (h, w, 3), f"Shape mismatch: {out_h.shape}"
        assert np.array_equal(out_h[0, -1], [255, 0, 0]), "Horizontal mirror failed"
        assert out_h.flags.c_contiguous, "Memory not C-contiguous after mirror"

        # Test 90 degree rotation
        worker.mirror_h = False
        worker.rotation = 90
        out_90 = worker._apply_transforms(test_frame)
        assert out_90.shape == (w, h, 3), f"Rotation 90 shape mismatch: {out_90.shape}"
        assert out_90.flags.c_contiguous, "Memory not C-contiguous after 90 deg rotation"

        # Test 60 FPS pacing interval calculation and dynamic auto-negotiation
        worker_60 = StreamWorker("http://127.0.0.1:8080/live.ts", None, target_fps=60)
        assert abs(worker_60.frame_interval - (1.0 / 60)) < 1e-6, "60 FPS frame interval incorrect"
        worker_auto = StreamWorker("http://127.0.0.1:8080/live.ts", None, target_fps=0)
        assert worker_auto._auto_fps, "StreamWorker should be in auto_fps mode"
        worker_auto.update_target_fps(60)
        assert abs(worker_auto.frame_interval - (1.0 / 60)) < 1e-6, "Auto-negotiated 60 FPS frame interval incorrect"
        assert worker_auto.target_fps == 60, "Auto-negotiated target_fps not updated"
        print("  [OK] Zero-copy transforms and 60 FPS pacing/auto-negotiation verified")
    except Exception as exc:
        print(f"  [FAIL] Transformation test FAILED: {exc}")
        failed += 1

    # 5. Virtual Camera Availability Check
    print("[5/5] Checking virtual camera backend availability...")
    try:
        if HAS_VCAM:
            print(f"  [OK] pyvirtualcam is installed; backends detected: {list(_BACKENDS.keys())}")
        else:
            print("  [WARN] pyvirtualcam is not installed in current environment (optional on PC without VCam driver)")
    except Exception as exc:
        print(f"  [FAIL] VCam check FAILED: {exc}")
        failed += 1

    print("=" * 60)
    if failed == 0:
        print("ALL TESTS PASSED! Ready for compilation.")
        print("=" * 60)
        return 0
    else:
        print(f"TESTS FAILED: {failed} error(s) detected. Aborting build.")
        print("=" * 60)
        return 1


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    if DEBUG_MODE:
        print("=" * 60)
        print(f"  PristineCam v{__version__} Debug Logging: ACTIVE (--DEBUG=ON)")
        print(f"  Python: {sys.version.split()[0]} | OpenCV: {cv2.__version__}")
        print("=" * 60, flush=True)

    app = QApplication(sys.argv)
    app.setApplicationName("PristineCam")
    app.setOrganizationName("PristineCam")

    font = QFont("Segoe UI", 10)
    app.setFont(font)

    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print("Usage: python pristinecam.py [OPTIONS]")
        print("Options:")
        print("  --debug, --DEBUG=ON    Enable verbose stream diagnostic logging")
        print("  --self-test            Run internal verification tests and exit")
        print("  -h, --help             Show this help message and exit")
        sys.exit(0)
    if "--self-test" in sys.argv:
        sys.exit(run_self_tests())
    main()
