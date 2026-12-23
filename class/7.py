"""
YouTube Live Wallpaper + Synced YouTube Desktop App (Windows 10/11)
Uses your PC's REAL Chromium browser (Brave / Microsoft Edge / Google Chrome)
controlled via Chrome DevTools Protocol (CDP) and pinned behind desktop icons.

Why this eliminates the 45-second "Something went wrong" cutoff permanently:
- Full hardware-accelerated H.264, AAC, VP9, and AV1 codecs
- Full Widevine & real browser attestation (no QtWebEngine 45s YouTube drop)
- Native ad-blocking (Brave Shields built-in, or install uBlock Origin in Edge/Chrome)

Requirements:
    py -m pip install PyQt6

Run:
    py youtube_wallpaper.py
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import socket
import struct
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from PyQt6.QtCore import QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QAction, QColor, QIcon, QPainter, QPixmap, QPolygon
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

IS_WINDOWS = sys.platform == "win32"
CONFIG_PATH = Path.home() / ".yt_wallpaper_config.json"
WP_PROFILE_DIR = Path.home() / ".yt_wallpaper_browser_wp"
APP_PROFILE_DIR = Path.home() / ".yt_wallpaper_browser_app"

WP_CDP_PORT = 9224
APP_CDP_PORT = 9225


# ---------------------------------------------------------------------------
# YouTube URL Parsing
# ---------------------------------------------------------------------------

YT_ID_REGEX = re.compile(
    r"(?:v=|/v/|/embed/|/shorts/|/live/|youtu\.be/)([A-Za-z0-9_-]{11})"
)
RAW_ID_REGEX = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_id(url_or_id: str) -> str | None:
    text = url_or_id.strip()
    if not text:
        return None
    if RAW_ID_REGEX.match(text):
        return text
    match = YT_ID_REGEX.search(text)
    if match:
        return match.group(1)
    parsed = urllib.parse.urlparse(text)
    qs = urllib.parse.parse_qs(parsed.query)
    if "v" in qs and RAW_ID_REGEX.match(qs["v"][0]):
        return qs["v"][0]
    return None


# ---------------------------------------------------------------------------
# Installed Chromium Browser Discovery (Brave -> Edge -> Chrome)
# ---------------------------------------------------------------------------

def discover_browsers() -> list[tuple[str, str]]:
    """Return list of (display_name, exe_path) for installed Chromium browsers."""
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
    pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")

    candidates = [
        (
            "Brave (Built-in AdBlock)",
            [
                Path(pf) / "BraveSoftware/Brave-Browser/Application/brave.exe",
                Path(pf86) / "BraveSoftware/Brave-Browser/Application/brave.exe",
                Path(local) / "BraveSoftware/Brave-Browser/Application/brave.exe",
            ],
        ),
        (
            "Microsoft Edge",
            [
                Path(pf86) / "Microsoft/Edge/Application/msedge.exe",
                Path(pf) / "Microsoft/Edge/Application/msedge.exe",
                Path(local) / "Microsoft/Edge/Application/msedge.exe",
            ],
        ),
        (
            "Google Chrome",
            [
                Path(pf) / "Google/Chrome/Application/chrome.exe",
                Path(pf86) / "Google/Chrome/Application/chrome.exe",
                Path(local) / "Google/Chrome/Application/chrome.exe",
            ],
        ),
    ]

    found: list[tuple[str, str]] = []
    for name, paths in candidates:
        for p in paths:
            if p.exists():
                found.append((name, str(p)))
                break
    return found


# ---------------------------------------------------------------------------
# Lightweight Pure-Python Chrome DevTools Protocol (CDP) Client (No Extra Pip)
# ---------------------------------------------------------------------------

def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_send_text(sock: socket.socket, text: str) -> None:
    payload = text.encode("utf-8")
    n = len(payload)
    header = bytearray([0x81])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    mask = os.urandom(4)
    header.extend(mask)
    masked = bytes(b ^ mask[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_recv_text(sock: socket.socket) -> str:
    while True:
        b0, b1 = _recv_exact(sock, 2)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _recv_exact(sock, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
        mask = _recv_exact(sock, 4) if masked else b""
        data = _recv_exact(sock, length)
        if masked:
            data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
        if opcode == 0x8:
            raise ConnectionError("WebSocket close frame")
        if opcode == 0x9:
            # Ping -> Pong
            continue
        if opcode == 0x1:
            return data.decode("utf-8", errors="replace")


def cdp_get_page_ws(port: int) -> tuple[str | None, str | None]:
    """Return (webSocketDebuggerUrl, page_url) for the active YouTube/page target."""
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/json/list", timeout=1.0
        ) as resp:
            targets = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None, None

    page_targets = [
        t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")
    ]
    if not page_targets:
        return None, None

    for t in page_targets:
        if "youtube.com" in t.get("url", ""):
            return t["webSocketDebuggerUrl"], t.get("url", "")
    return page_targets[0]["webSocketDebuggerUrl"], page_targets[0].get("url", "")


def cdp_command(port: int, method: str, params: dict | None = None):
    """Send a single CDP JSON-RPC command over localhost WebSocket and return result."""
    ws_url, _ = cdp_get_page_ws(port)
    if not ws_url:
        return None

    parsed = urllib.parse.urlparse(ws_url)
    host = parsed.hostname or "127.0.0.1"
    ws_port = parsed.port or port
    path = parsed.path + (f"?{parsed.query}" if parsed.query else "")

    sock = socket.create_connection((host, ws_port), timeout=1.5)
    try:
        sock.settimeout(1.5)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{ws_port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))

        # Read HTTP upgrade response headers
        resp_buf = b""
        while b"\r\n\r\n" not in resp_buf:
            chunk = sock.recv(4096)
            if not chunk:
                return None
            resp_buf += chunk

        payload = {"id": 1, "method": method, "params": params or {}}
        _ws_send_text(sock, json.dumps(payload))

        for _ in range(10):
            msg = json.loads(_ws_recv_text(sock))
            if msg.get("id") == 1:
                return msg.get("result")
    except Exception:
        return None
    finally:
        try:
            sock.close()
        except Exception:
            pass
    return None


def cdp_eval(port: int, expression: str):
    res = cdp_command(
        port,
        "Runtime.evaluate",
        {"expression": expression, "returnByValue": True},
    )
    if isinstance(res, dict) and "result" in res:
        return res["result"].get("value")
    return None


# ---------------------------------------------------------------------------
# Injected Fullscreen Wallpaper CSS & Loop JS (Runs inside Real Edge/Brave/Chrome)
# ---------------------------------------------------------------------------

WALLPAPER_INJECT_JS = r"""
(function() {
  const DESIRED_MUTED = __MUTED__;
  const DESIRED_VOL = __VOL__;

  if (!document.getElementById("yt-wp-style")) {
    const style = document.createElement("style");
    style.id = "yt-wp-style";
    style.textContent = `
      html, body {
        margin: 0 !important;
        padding: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        overflow: hidden !important;
        background: #000 !important;
      }
      #masthead-container, ytd-masthead, #secondary, #below, #comments,
      #related, #chat, ytd-mini-guide-renderer, tp-yt-app-drawer,
      ytd-popup-container, tp-yt-iron-overlay-backdrop,
      .ytp-chrome-top, .ytp-chrome-bottom, .ytp-gradient-top,
      .ytp-gradient-bottom, .ytp-watermark, .ytp-pause-overlay,
      .ytp-ce-element, .ytp-bezel, .ytp-bezel-text-hide,
      .ytp-spinner, .ytp-paid-content-overlay, .ytp-suggested-action,
      .ytp-cards-teaser, .ytp-ad-overlay-container, .ytp-ad-module,
      .ytp-cued-thumbnail-overlay, .ytp-title, .iv-branding {
        display: none !important;
        opacity: 0 !important;
        pointer-events: none !important;
      }
      ytd-app, #content, #page-manager, ytd-watch-flexy, #columns, #primary,
      #primary-inner, #player, #player-container-outer, #player-container-inner,
      #player-container, #player-full-bleed-container, #ytd-player,
      #container.ytd-player, #movie_player, .html5-video-player,
      .html5-video-container {
        position: fixed !important;
        top: 0 !important;
        left: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        max-width: 100vw !important;
        max-height: 100vh !important;
        min-width: 100vw !important;
        min-height: 100vh !important;
        margin: 0 !important;
        padding: 0 !important;
        transform: none !important;
        background: #000 !important;
        overflow: hidden !important;
      }
      video.html5-main-video, video {
        position: fixed !important;
        top: 0 !important;
        left: 0 !important;
        width: 100vw !important;
        height: 100vh !important;
        object-fit: cover !important;
        z-index: 2147483647 !important;
        background: #000 !important;
      }
    `;
    (document.head || document.documentElement).appendChild(style);
  }

  window.__wpDesiredMuted = DESIRED_MUTED;
  window.__wpDesiredVol = DESIRED_VOL;
  if (typeof window.__wpUserPaused === "undefined") {
    window.__wpUserPaused = false;
  }

  function getVideo() {
    return document.querySelector("video.html5-main-video") || document.querySelector("video");
  }

  function isAdPlaying() {
    const mp = document.getElementById("movie_player");
    return Boolean(mp && (mp.classList.contains("ad-showing") || mp.classList.contains("ad-interrupting")));
  }

  function tick() {
    const confirmBtn = document.querySelector(
      "yt-confirm-dialog-renderer #confirm-button button, " +
      "yt-confirm-dialog-renderer yt-button-renderer#confirm-button"
    );
    if (confirmBtn) confirmBtn.click();

    const skipBtn = document.querySelector(
      ".ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern"
    );
    if (skipBtn) skipBtn.click();

    const v = getVideo();
    if (!v) return;

    const adActive = isAdPlaying();
    v.loop = !adActive;
    v.muted = adActive ? true : window.__wpDesiredMuted;
    v.volume = Math.max(0, Math.min(1, window.__wpDesiredVol / 100));

    v.style.setProperty("position", "fixed", "important");
    v.style.setProperty("top", "0", "important");
    v.style.setProperty("left", "0", "important");
    v.style.setProperty("width", "100vw", "important");
    v.style.setProperty("height", "100vh", "important");
    v.style.setProperty("object-fit", "cover", "important");

    if (!adActive && (v.ended || (v.duration > 5 && v.currentTime >= v.duration - 0.4))) {
      v.currentTime = 0;
      if (!window.__wpUserPaused) v.play().catch(() => {});
    }

    if (!window.__wpUserPaused && v.paused && v.readyState >= 2) {
      v.play().catch(() => {});
    }
  }

  if (!window.__wpInstalled) {
    window.__wpInstalled = true;
    setInterval(tick, 600);
  }
  tick();
  return true;
})();
"""

APP_STATE_JS = r"""
(function() {
  // Inject a sleek floating "Sync Wallpaper" button directly inside the YouTube App
  if (!document.getElementById("yt-wp-sync-btn") && document.body) {
    const btn = document.createElement("button");
    btn.id = "yt-wp-sync-btn";
    btn.textContent = "🖥 Sync Wallpaper";
    btn.title = "Sync Desktop Live Wallpaper to this video & timestamp";
    btn.style.cssText = [
      "position: fixed",
      "top: 66px",
      "right: 24px",
      "z-index: 2147483647",
      "background: linear-gradient(135deg, #e11d48, #be123c)",
      "color: #ffffff",
      "border: 1px solid rgba(255,255,255,0.22)",
      "border-radius: 999px",
      "padding: 9px 16px",
      "font-family: 'Segoe UI', system-ui, sans-serif",
      "font-size: 13px",
      "font-weight: 600",
      "cursor: pointer",
      "box-shadow: 0 6px 20px rgba(0,0,0,0.45)",
      "transition: transform 0.12s ease, opacity 0.15s ease",
      "opacity: 0.94"
    ].join(" !important;") + " !important;";

    btn.addEventListener("mouseenter", () => {
      btn.style.setProperty("transform", "scale(1.04)", "important");
      btn.style.setProperty("opacity", "1", "important");
    });
    btn.addEventListener("mouseleave", () => {
      btn.style.setProperty("transform", "scale(1)", "important");
      btn.style.setProperty("opacity", "0.94", "important");
    });
    btn.addEventListener("click", () => {
      const vid = document.querySelector("video.html5-main-video") || document.querySelector("video");
      if (!vid || !/watch\?v=|\/shorts\/|\/live\//.test(window.location.href)) {
        btn.textContent = "Open a video first";
        setTimeout(() => { btn.textContent = "🖥 Sync Wallpaper"; }, 1400);
        return;
      }
      window.__ytWpManualSync = {
        url: window.location.href,
        currentTime: vid.currentTime || 0,
        paused: Boolean(vid.paused)
      };
      btn.textContent = "✓ Synced to Wallpaper!";
      btn.style.setProperty("background", "linear-gradient(135deg, #16a34a, #15803d)", "important");
      setTimeout(() => {
        btn.textContent = "🖥 Sync Wallpaper";
        btn.style.setProperty("background", "linear-gradient(135deg, #e11d48, #be123c)", "important");
      }, 1500);
    });
    document.body.appendChild(btn);
  }

  const v = document.querySelector("video.html5-main-video") || document.querySelector("video");
  const manualSync = window.__ytWpManualSync || null;
  if (manualSync) {
    window.__ytWpManualSync = null;
  }

  return {
    url: window.location.href,
    hasVideo: Boolean(v),
    currentTime: v ? v.currentTime : 0,
    paused: v ? v.paused : true,
    manualSync: manualSync
  };
})();
"""


# ---------------------------------------------------------------------------
# Windows Desktop WorkerW Hook (64-bit Safe for Win10 & Win11 24H2/25H2)
# ---------------------------------------------------------------------------

if IS_WINDOWS:
    user32 = ctypes.windll.user32

    EnumWindowsProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
    )

    GetWindowLongPtrW = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    SetWindowLongPtrW = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    GetWindowLongPtrW.restype = ctypes.c_ssize_t
    SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    SetWindowLongPtrW.restype = ctypes.c_ssize_t

    user32.SetParent.argtypes = [wintypes.HWND, wintypes.HWND]
    user32.SetParent.restype = wintypes.HWND
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL

    HWND_BOTTOM = 1
    SWP_NOACTIVATE = 0x0010
    SWP_SHOWWINDOW = 0x0040
    SWP_FRAMECHANGED = 0x0020
    SMTO_NORMAL = 0x0000
    GWL_STYLE = -16
    GWL_EXSTYLE = -20
    WS_CHILD = 0x40000000
    WS_POPUP = 0x80000000
    WS_VISIBLE = 0x10000000
    WS_CAPTION = 0x00C00000
    WS_THICKFRAME = 0x00040000
    WS_BORDER = 0x00800000
    WS_SYSMENU = 0x00080000
    WS_EX_NOACTIVATE = 0x08000000
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_TRANSPARENT = 0x00000020
    SPI_SETDESKWALLPAPER = 0x0014
    SPIF_SENDCHANGE = 0x0002

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def list_chromium_hwnds() -> set[int]:
    """Return all currently visible top-level Chrome_WidgetWin_1 HWNDs."""
    if not IS_WINDOWS:
        return set()
    found: set[int] = set()

    def _cb(hwnd: int, _lparam: int) -> bool:
        if user32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, buf, 128)
            if buf.value == "Chrome_WidgetWin_1":
                found.add(hwnd)
        return True

    user32.EnumWindows(EnumWindowsProc(_cb), 0)
    return found


def find_desktop_target() -> tuple[int, int]:
    if not IS_WINDOWS:
        return 0, 0

    progman = user32.FindWindowW("Progman", None)
    if not progman:
        return 0, 0

    result = ctypes.c_ulong()
    user32.SendMessageTimeoutW(
        progman, 0x052C, 0xD, 0x1, SMTO_NORMAL, 1000, ctypes.byref(result)
    )
    user32.SendMessageTimeoutW(
        progman, 0x052C, 0, 0, SMTO_NORMAL, 1000, ctypes.byref(result)
    )

    sibling_workerw = 0

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        nonlocal sibling_workerw
        shell_view = user32.FindWindowExW(hwnd, 0, "SHELLDLL_DefView", None)
        if shell_view:
            candidate = user32.FindWindowExW(0, hwnd, "WorkerW", None)
            if candidate:
                sibling_workerw = candidate
                return False
        return True

    user32.EnumWindows(EnumWindowsProc(_enum_cb), 0)
    if sibling_workerw:
        return sibling_workerw, HWND_BOTTOM

    defview_in_progman = user32.FindWindowExW(progman, 0, "SHELLDLL_DefView", None)
    child_workerw = user32.FindWindowExW(progman, 0, "WorkerW", None)
    if child_workerw:
        return child_workerw, HWND_BOTTOM
    if defview_in_progman:
        return progman, defview_in_progman
    return progman, HWND_BOTTOM


def attach_window_to_desktop(
    hwnd: int, phys_x: int, phys_y: int, phys_w: int, phys_h: int
) -> bool:
    if not IS_WINDOWS or not hwnd:
        return False

    parent_hwnd, insert_after = find_desktop_target()
    if not parent_hwnd:
        return False

    # Remove titlebar/frame and convert to true WS_CHILD so it stays strictly behind icons
    style = GetWindowLongPtrW(hwnd, GWL_STYLE)
    strip = WS_POPUP | WS_CAPTION | WS_THICKFRAME | WS_BORDER | WS_SYSMENU
    style = ctypes.c_int32((style & ~strip) | WS_CHILD | WS_VISIBLE).value
    SetWindowLongPtrW(hwnd, GWL_STYLE, style)

    ex_style = GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
    ex_style = ctypes.c_int32(
        ex_style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
    ).value
    SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex_style)

    user32.SetParent(hwnd, parent_hwnd)

    pt = POINT(phys_x, phys_y)
    user32.ScreenToClient(parent_hwnd, ctypes.byref(pt))

    user32.SetWindowPos(
        hwnd,
        insert_after,
        pt.x,
        pt.y,
        phys_w,
        phys_h,
        SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
    )
    return True


def refresh_windows_desktop() -> None:
    if not IS_WINDOWS:
        return
    user32.SystemParametersInfoW(SPI_SETDESKWALLPAPER, 0, None, SPIF_SENDCHANGE)


def is_fullscreen_app_running(exclude_hwnds: set[int]) -> bool:
    if not IS_WINDOWS:
        return False

    fg = user32.GetForegroundWindow()
    if not fg or fg in exclude_hwnds:
        return False

    class_buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(fg, class_buf, 256)
    if class_buf.value in (
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
    ):
        return False

    rect = RECT()
    if not user32.GetWindowRect(fg, ctypes.byref(rect)):
        return False

    w = rect.right - rect.left
    h = rect.bottom - rect.top
    if w <= 0 or h <= 0:
        return False

    for screen in QApplication.screens():
        geo = screen.geometry()
        dpr = screen.devicePixelRatio()
        sw = int(geo.width() * dpr)
        sh = int(geo.height() * dpr)
        if w >= sw - 4 and h >= sh - 4:
            return True
    return False


# ---------------------------------------------------------------------------
# Browser-Backed Wallpaper Controller (Real Brave / Edge / Chrome)
# ---------------------------------------------------------------------------

def suppress_brave_banners(profile_dir: Path) -> None:
    """Pre-acknowledge and disable Brave's P3A analytics infobar in Local State."""
    profile_dir.mkdir(parents=True, exist_ok=True)
    local_state = profile_dir / "Local State"
    data = {}
    if local_state.exists():
        try:
            data = json.loads(local_state.read_text(encoding="utf-8"))
        except Exception:
            data = {}
    if not isinstance(data, dict):
        data = {}
    brave_cfg = data.setdefault("brave", {})
    if not isinstance(brave_cfg, dict):
        brave_cfg = {}
        data["brave"] = brave_cfg
    p3a_cfg = brave_cfg.setdefault("p3a", {})
    if not isinstance(p3a_cfg, dict):
        p3a_cfg = {}
        brave_cfg["p3a"] = p3a_cfg
    p3a_cfg["enabled"] = False
    p3a_cfg["notice_acknowledged"] = True
    try:
        local_state.write_text(json.dumps(data), encoding="utf-8")
    except Exception:
        pass


class BrowserWallpaperController:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.hwnd: int = 0
        self.current_video_id: str | None = None
        self.muted: bool = True
        self.volume: int = 35
        self.phys_geo: tuple[int, int, int, int] = (0, 0, 1920, 1080)

    def is_alive(self) -> bool:
        if not self.proc or self.proc.poll() is not None:
            return False
        if IS_WINDOWS and self.hwnd:
            return bool(user32.IsWindow(self.hwnd))
        return True

    def start_or_switch(
        self,
        browser_exe: str,
        video_id: str,
        phys_geo: tuple[int, int, int, int],
        muted: bool,
        volume: int,
        start_sec: int = 0,
    ) -> bool:
        self.muted = muted
        self.volume = volume
        self.current_video_id = video_id
        url = f"https://www.youtube.com/watch?v={video_id}"
        if start_sec > 2:
            url += f"&t={start_sec}s"

        # If browser wallpaper is already running & pinned, just navigate via CDP
        if self.is_alive() and self.phys_geo == phys_geo:
            res = cdp_command(WP_CDP_PORT, "Page.navigate", {"url": url})
            if res is not None:
                return True

        # Otherwise launch a fresh dedicated browser instance for the wallpaper
        self.stop()
        self.phys_geo = phys_geo
        suppress_brave_banners(WP_PROFILE_DIR)

        before_hwnds = list_chromium_hwnds()
        cmd = [
            browser_exe,
            "--kiosk",
            url,
            f"--user-data-dir={WP_PROFILE_DIR}",
            f"--remote-debugging-port={WP_CDP_PORT}",
            "--autoplay-policy=no-user-gesture-required",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=TranslateUI,BraveP3A",
            "--disable-infobars",
            "--disable-notifications",
            "--disable-session-crashed-bubble",
        ]
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait up to 8s for the browser window HWND to appear, then pin behind icons
        deadline = time.monotonic() + 8.0
        new_hwnd = 0
        while time.monotonic() < deadline:
            diff = list_chromium_hwnds() - before_hwnds
            if diff:
                new_hwnd = next(iter(diff))
                break
            time.sleep(0.15)

        if new_hwnd and IS_WINDOWS:
            self.hwnd = new_hwnd
            px, py, pw, ph = phys_geo
            attach_window_to_desktop(self.hwnd, px, py, pw, ph)
            return True
        return False

    def inject_fullscreen_css(self) -> None:
        if not self.is_alive():
            return
        js = (
            WALLPAPER_INJECT_JS
            .replace("__MUTED__", "true" if self.muted else "false")
            .replace("__VOL__", str(int(self.volume)))
        )
        cdp_eval(WP_CDP_PORT, js)

    def repin(self) -> None:
        if IS_WINDOWS and self.hwnd and user32.IsWindow(self.hwnd):
            px, py, pw, ph = self.phys_geo
            attach_window_to_desktop(self.hwnd, px, py, pw, ph)

    def play(self) -> None:
        cdp_eval(
            WP_CDP_PORT,
            "window.__wpUserPaused = false; const v = document.querySelector('video'); if (v) v.play().catch(()=>{});",
        )

    def pause(self) -> None:
        cdp_eval(
            WP_CDP_PORT,
            "window.__wpUserPaused = true; const v = document.querySelector('video'); if (v) v.pause();",
        )

    def set_muted(self, muted: bool) -> None:
        self.muted = muted
        val = "true" if muted else "false"
        cdp_eval(
            WP_CDP_PORT,
            f"window.__wpDesiredMuted = {val}; const v = document.querySelector('video'); if (v) v.muted = {val};",
        )

    def set_volume(self, volume: int) -> None:
        self.volume = volume
        cdp_eval(
            WP_CDP_PORT,
            f"window.__wpDesiredVol = {int(volume)}; const v = document.querySelector('video'); if (v) v.volume = {max(0.0, min(1.0, volume / 100.0)):.2f};",
        )

    def seek_to(self, seconds: float) -> None:
        cdp_eval(
            WP_CDP_PORT,
            f"(function(){{ const mp=document.getElementById('movie_player'); if(mp&&mp.classList.contains('ad-showing')) return; const v=document.querySelector('video'); if(v && Math.abs(v.currentTime - {seconds:.2f}) > 4.0) v.currentTime = {seconds:.2f}; }})();",
        )

    def stop(self) -> None:
        if self.proc:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        self.hwnd = 0
        self.current_video_id = None
        refresh_windows_desktop()


# ---------------------------------------------------------------------------
# App Icon Helper
# ---------------------------------------------------------------------------

def create_app_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#e11d48"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawRoundedRect(4, 10, 56, 44, 12, 12)
    painter.setBrush(QColor("#ffffff"))
    triangle = QPolygon([QPoint(26, 21), QPoint(26, 43), QPoint(45, 32)])
    painter.drawPolygon(triangle)
    painter.end()
    return QIcon(pixmap)


# ---------------------------------------------------------------------------
# Main Control Panel & System Tray
# ---------------------------------------------------------------------------

STYLESHEET = """
QWidget {
    background-color: #121318;
    color: #f1f5f9;
    font-family: "Segoe UI", system-ui, sans-serif;
    font-size: 13px;
}
QLabel#title {
    font-size: 18px;
    font-weight: 700;
    color: #ffffff;
}
QLabel#subtitle {
    font-size: 12px;
    color: #94a3b8;
}
QLineEdit, QComboBox {
    background-color: #1e2028;
    border: 1px solid #2e3240;
    border-radius: 8px;
    padding: 8px 10px;
    color: #f8fafc;
}
QLineEdit:focus, QComboBox:focus {
    border: 1px solid #e11d48;
}
QPushButton {
    background-color: #262936;
    border: 1px solid #35394a;
    border-radius: 8px;
    padding: 8px 12px;
    font-weight: 600;
    color: #f8fafc;
}
QPushButton:hover {
    background-color: #323647;
}
QPushButton#primary {
    background-color: #e11d48;
    border: none;
    color: #ffffff;
}
QPushButton#primary:hover {
    background-color: #f43f5e;
}
QPushButton#accent {
    background-color: #2563eb;
    border: none;
    color: #ffffff;
}
QPushButton#accent:hover {
    background-color: #3b82f6;
}
QPushButton#danger {
    background-color: #2b1d24;
    border: 1px solid #5c2735;
    color: #fda4af;
}
QPushButton#danger:hover {
    background-color: #3f222d;
}
QFrame#divider {
    background-color: #242733;
    max-height: 1px;
}
QSlider::groove:horizontal {
    height: 6px;
    background: #2a2e3d;
    border-radius: 3px;
}
QSlider::handle:horizontal {
    background: #e11d48;
    width: 14px;
    height: 14px;
    margin: -4px 0;
    border-radius: 7px;
}
"""


class ControlWindow(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("YouTube Live Wallpaper")
        self.setFixedWidth(470)
        self.app_icon = create_app_icon()
        self.setWindowIcon(self.app_icon)
        self.setStyleSheet(STYLESHEET)

        self.browsers = discover_browsers()
        self.wallpaper = BrowserWallpaperController()
        self.yt_app_proc: subprocess.Popen | None = None

        self.is_running = False
        self.is_paused = False
        self.auto_paused = False
        self._last_sync_app_time = -1.0
        self._last_sync_wall_ts = 0.0
        self._last_seek_sent_ts = 0.0
        self.config = self._load_config()

        self._build_ui()
        self._build_tray()

        # Re-apply fullscreen wallpaper CSS periodically (handles YouTube SPA navigation)
        self._wp_style_timer = QTimer(self)
        self._wp_style_timer.setInterval(2000)
        self._wp_style_timer.timeout.connect(self._maintain_wallpaper)
        self._wp_style_timer.start()

        # Poll the Synced YouTube App browser via CDP every 1.2s
        self._sync_timer = QTimer(self)
        self._sync_timer.setInterval(700)
        self._sync_timer.timeout.connect(self._poll_synced_app)
        self._sync_timer.start()

        # Fullscreen auto-pause check
        self._fs_timer = QTimer(self)
        self._fs_timer.setInterval(1800)
        self._fs_timer.timeout.connect(self._check_fullscreen)
        self._fs_timer.start()

    # -- UI Setup -----------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSpacing(11)
        root.setContentsMargins(20, 20, 20, 20)

        title = QLabel("YouTube Live Wallpaper")
        title.setObjectName("title")
        subtitle = QLabel(
            "Powered by your real Brave / Edge / Chrome browser — zero 45s cutoffs."
        )
        subtitle.setObjectName("subtitle")
        root.addWidget(title)
        root.addWidget(subtitle)

        # Browser selector
        br_label = QLabel("Browser Engine (Brave recommended for built-in AdBlock)")
        self.browser_combo = QComboBox()
        for name, exe in self.browsers:
            self.browser_combo.addItem(name, exe)
        if not self.browsers:
            self.browser_combo.addItem("No Chromium browser found", "")
        root.addWidget(br_label)
        root.addWidget(self.browser_combo)

        # Open Synced YouTube App button
        self.open_yt_btn = QPushButton("▶  Open Synced YouTube App")
        self.open_yt_btn.setObjectName("accent")
        self.open_yt_btn.clicked.connect(self.open_youtube_app)
        root.addWidget(self.open_yt_btn)

        # Sync checkboxes
        sync_row = QHBoxLayout()
        self.sync_checkbox = QCheckBox("Sync YouTube App → Wallpaper")
        self.sync_checkbox.setChecked(True)
        self.mute_when_app_open = QCheckBox("Mute Wallpaper while App open")
        self.mute_when_app_open.setChecked(True)
        sync_row.addWidget(self.sync_checkbox)
        sync_row.addWidget(self.mute_when_app_open)
        root.addLayout(sync_row)

        url_label = QLabel("Or paste a YouTube URL / Video ID directly")
        self.url_input = QLineEdit()
        self.url_input.setPlaceholderText("https://www.youtube.com/watch?v=...")
        self.url_input.setText(self.config.get("last_url", ""))
        self.url_input.returnPressed.connect(self.apply_wallpaper)
        root.addWidget(url_label)
        root.addWidget(self.url_input)

        mon_label = QLabel("Target Display")
        self.monitor_combo = QComboBox()
        self._populate_monitors()
        root.addWidget(mon_label)
        root.addWidget(self.monitor_combo)

        audio_row = QHBoxLayout()
        self.mute_checkbox = QCheckBox("Mute wallpaper")
        self.mute_checkbox.setChecked(self.config.get("muted", True))
        self.mute_checkbox.toggled.connect(self._on_mute_toggled)

        self.vol_label = QLabel(f"{self.config.get('volume', 35)}%")
        self.vol_label.setFixedWidth(36)
        self.vol_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        self.vol_slider = QSlider(Qt.Orientation.Horizontal)
        self.vol_slider.setRange(0, 100)
        self.vol_slider.setValue(self.config.get("volume", 35))
        self.vol_slider.valueChanged.connect(self._on_volume_changed)

        audio_row.addWidget(self.mute_checkbox)
        audio_row.addSpacing(10)
        audio_row.addWidget(self.vol_slider)
        audio_row.addWidget(self.vol_label)
        root.addLayout(audio_row)

        self.autopause_checkbox = QCheckBox(
            "Auto-pause when another app is fullscreen"
        )
        self.autopause_checkbox.setChecked(self.config.get("auto_pause", False))
        self.autopause_checkbox.toggled.connect(self._save_config)
        root.addWidget(self.autopause_checkbox)

        divider = QFrame()
        divider.setObjectName("divider")
        root.addWidget(divider)

        btn_row = QHBoxLayout()
        self.apply_btn = QPushButton("Set as Wallpaper")
        self.apply_btn.setObjectName("primary")
        self.apply_btn.clicked.connect(self.apply_wallpaper)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self.toggle_pause)

        self.stop_btn = QPushButton("Stop")
        self.stop_btn.setObjectName("danger")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop_wallpaper)

        btn_row.addWidget(self.apply_btn, 2)
        btn_row.addWidget(self.pause_btn, 1)
        btn_row.addWidget(self.stop_btn, 1)
        root.addLayout(btn_row)

        self.status_label = QLabel("Idle — open the YouTube App or paste a link.")
        self.status_label.setObjectName("subtitle")
        root.addWidget(self.status_label)

    def _populate_monitors(self) -> None:
        self.monitor_combo.clear()
        screens = QApplication.screens()
        for idx, screen in enumerate(screens):
            geo = screen.geometry()
            dpr = screen.devicePixelRatio()
            pw, ph = int(geo.width() * dpr), int(geo.height() * dpr)
            primary_tag = " (Primary)" if screen == QApplication.primaryScreen() else ""
            self.monitor_combo.addItem(
                f"Display {idx + 1}{primary_tag} — {pw}×{ph}", idx
            )
        if len(screens) > 1:
            self.monitor_combo.addItem("Span All Displays", -1)

    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(self.app_icon, self)
        self.tray.setToolTip("YouTube Live Wallpaper")

        menu = QMenu()
        open_yt_act = QAction("Open YouTube App", self)
        open_yt_act.triggered.connect(self.open_youtube_app)

        open_act = QAction("Open Controls", self)
        open_act.triggered.connect(self.show_and_focus)

        repin_act = QAction("Re-pin Behind Icons", self)
        repin_act.triggered.connect(self.wallpaper.repin)

        pause_act = QAction("Pause / Resume", self)
        pause_act.triggered.connect(self.toggle_pause)

        stop_act = QAction("Stop Wallpaper", self)
        stop_act.triggered.connect(self.stop_wallpaper)

        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(self.quit_app)

        menu.addAction(open_yt_act)
        menu.addAction(open_act)
        menu.addAction(repin_act)
        menu.addAction(pause_act)
        menu.addAction(stop_act)
        menu.addSeparator()
        menu.addAction(quit_act)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    # -- Helpers ------------------------------------------------------------

    def _selected_browser(self) -> str:
        return self.browser_combo.currentData() or ""

    def _is_yt_app_open(self) -> bool:
        return bool(self.yt_app_proc and self.yt_app_proc.poll() is None)

    def _effective_wallpaper_muted(self) -> bool:
        if self._is_yt_app_open() and self.mute_when_app_open.isChecked():
            return True
        return self.mute_checkbox.isChecked()

    def _get_target_physical_geometry(self) -> tuple[int, int, int, int]:
        screens = QApplication.screens()
        choice = self.monitor_combo.currentData()
        if choice == -1 and len(screens) > 1:
            p_min_x = min(int(s.geometry().x() * s.devicePixelRatio()) for s in screens)
            p_min_y = min(int(s.geometry().y() * s.devicePixelRatio()) for s in screens)
            p_max_x = max(
                int((s.geometry().x() + s.geometry().width()) * s.devicePixelRatio())
                for s in screens
            )
            p_max_y = max(
                int((s.geometry().y() + s.geometry().height()) * s.devicePixelRatio())
                for s in screens
            )
            return p_min_x, p_min_y, p_max_x - p_min_x, p_max_y - p_min_y

        idx = choice if isinstance(choice, int) and 0 <= choice < len(screens) else 0
        screen = screens[idx]
        geo = screen.geometry()
        dpr = screen.devicePixelRatio()
        return (
            int(geo.x() * dpr),
            int(geo.y() * dpr),
            int(geo.width() * dpr),
            int(geo.height() * dpr),
        )

    # -- Synced YouTube App -------------------------------------------------

    def open_youtube_app(self) -> None:
        exe = self._selected_browser()
        if not exe:
            QMessageBox.warning(
                self, "No Browser Found", "Please install Brave, Edge, or Chrome."
            )
            return
        if self._is_yt_app_open():
            self.status_label.setText("Synced YouTube App is already open.")
            return

        suppress_brave_banners(APP_PROFILE_DIR)
        cmd = [
            exe,
            "--app=https://www.youtube.com",
            f"--user-data-dir={APP_PROFILE_DIR}",
            f"--remote-debugging-port={APP_CDP_PORT}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        self.yt_app_proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        self.status_label.setText("Opened Synced YouTube App — pick any video to sync.")
        if self.is_running:
            self.wallpaper.set_muted(self._effective_wallpaper_muted())

    def _poll_synced_app(self) -> None:
        if not self._is_yt_app_open():
            if self.is_running:
                self.wallpaper.set_muted(self._effective_wallpaper_muted())
            return

        state = cdp_eval(APP_CDP_PORT, APP_STATE_JS)
        if not isinstance(state, dict):
            return

        # Handle explicit click on the in-app "🖥 Sync Wallpaper" button (works anytime!)
        manual = state.get("manualSync")
        if isinstance(manual, dict):
            m_vid = extract_youtube_id(manual.get("url", ""))
            if m_vid:
                m_time = float(manual.get("currentTime", 0.0))
                m_paused = bool(manual.get("paused", False))
                self.url_input.setText(f"https://www.youtube.com/watch?v={m_vid}")
                if not self.is_running or self.wallpaper.current_video_id != m_vid:
                    self._start_wallpaper_for_id(m_vid, start_sec=int(m_time))
                else:
                    # Force-seek exact timestamp and match play/pause immediately
                    cdp_eval(
                        WP_CDP_PORT,
                        f"const v=document.querySelector('video'); if(v) v.currentTime={m_time:.2f};",
                    )
                    if m_paused:
                        self.wallpaper.pause()
                        self.is_paused = True
                        self.pause_btn.setText("Resume")
                    else:
                        self.wallpaper.play()
                        self.is_paused = False
                        self.pause_btn.setText("Pause")
                self.status_label.setText(f"Synced wallpaper to {m_vid} @ {int(m_time)}s")
                self._last_sync_app_time = m_time
                self._last_sync_wall_ts = time.monotonic()
                return

        if not self.sync_checkbox.isChecked() or not state.get("hasVideo"):
            return

        vid = extract_youtube_id(state.get("url", ""))
        if not vid:
            return

        cur_time = float(state.get("currentTime", 0.0))
        paused = bool(state.get("paused", False))

        # 1. Switch wallpaper video automatically when YouTube App plays a new video
        if not self.is_running or self.wallpaper.current_video_id != vid:
            self.url_input.setText(f"https://www.youtube.com/watch?v={vid}")
            self._start_wallpaper_for_id(vid, start_sec=int(cur_time))
            return

        # 2. Keep mute state clean so there's no double audio echo
        self.wallpaper.set_muted(self._effective_wallpaper_muted())

        # 3. Sync play/pause
        if paused and not self.is_paused:
            self.wallpaper.pause()
            self.is_paused = True
            self.pause_btn.setText("Resume")
            self.status_label.setText(f"Synced (Paused) — {vid}")
        elif not paused and self.is_paused:
            self.wallpaper.play()
            self.is_paused = False
            self.pause_btn.setText("Pause")
            self.status_label.setText(f"Synced (Playing) — {vid}")

        # 4. Sync timestamp only when user intentionally scrubs/jumps
        now = time.monotonic()
        if not paused:
            if self._last_sync_app_time >= 0:
                expected = self._last_sync_app_time + (now - self._last_sync_wall_ts)
                if abs(cur_time - expected) > 3.0 and (now - self._last_seek_sent_ts) > 5.0:
                    self.wallpaper.seek_to(cur_time)
                    self._last_seek_sent_ts = now
            self._last_sync_app_time = cur_time
            self._last_sync_wall_ts = now

    # -- Wallpaper Actions --------------------------------------------------

    def _maintain_wallpaper(self) -> None:
        if not self.is_running:
            return
        if not self.wallpaper.is_alive():
            self.is_running = False
            self.pause_btn.setEnabled(False)
            self.stop_btn.setEnabled(False)
            self.status_label.setText("Wallpaper browser closed.")
            return
        self.wallpaper.inject_fullscreen_css()

    def _start_wallpaper_for_id(self, video_id: str, start_sec: int = 0) -> None:
        exe = self._selected_browser()
        if not exe:
            QMessageBox.warning(
                self, "No Browser Found", "Please install Brave, Edge, or Chrome."
            )
            return

        phys_geo = self._get_target_physical_geometry()
        muted = self._effective_wallpaper_muted()
        volume = self.vol_slider.value()

        self.status_label.setText(f"Launching wallpaper ({video_id})...")
        QApplication.processEvents()

        ok = self.wallpaper.start_or_switch(
            exe, video_id, phys_geo, muted=muted, volume=volume, start_sec=start_sec
        )
        if not ok:
            self.status_label.setText("Could not attach browser window — try again.")
            return

        self.is_running = True
        self.is_paused = False
        self.auto_paused = False
        self.pause_btn.setEnabled(True)
        self.pause_btn.setText("Pause")
        self.stop_btn.setEnabled(True)
        self.status_label.setText(f"Playing continuously — {video_id}")
        self._save_config()

        # Inject fullscreen CSS and verify desktop z-order shortly after page load
        QTimer.singleShot(1500, self.wallpaper.inject_fullscreen_css)
        QTimer.singleShot(1800, self.wallpaper.repin)

    def apply_wallpaper(self) -> None:
        raw = self.url_input.text().strip()
        video_id = extract_youtube_id(raw)
        if not video_id:
            QMessageBox.warning(
                self,
                "Invalid YouTube URL",
                "Please enter a valid YouTube link (watch, youtu.be, shorts, live) "
                "or an 11-character video ID.",
            )
            return
        self._start_wallpaper_for_id(video_id)

    def toggle_pause(self) -> None:
        if not self.is_running:
            return
        if self.is_paused:
            self.wallpaper.play()
            self.is_paused = False
            self.pause_btn.setText("Pause")
            self.status_label.setText("Playing wallpaper.")
        else:
            self.wallpaper.pause()
            self.is_paused = True
            self.pause_btn.setText("Resume")
            self.status_label.setText("Paused.")

    def stop_wallpaper(self) -> None:
        self.wallpaper.stop()
        self.is_running = False
        self.is_paused = False
        self.auto_paused = False
        self.pause_btn.setEnabled(False)
        self.pause_btn.setText("Pause")
        self.stop_btn.setEnabled(False)
        self.status_label.setText("Stopped — desktop wallpaper restored.")

    def _on_mute_toggled(self, _checked: bool) -> None:
        if self.is_running:
            self.wallpaper.set_muted(self._effective_wallpaper_muted())
        self._save_config()

    def _on_volume_changed(self, value: int) -> None:
        self.vol_label.setText(f"{value}%")
        if self.is_running:
            self.wallpaper.set_volume(value)
        self._save_config()

    def _check_fullscreen(self) -> None:
        if (
            not self.is_running
            or self.is_paused
            or not self.autopause_checkbox.isChecked()
        ):
            return
        exclude = {int(self.winId()), self.wallpaper.hwnd}
        fs_active = is_fullscreen_app_running(exclude)
        if fs_active and not self.auto_paused:
            self.wallpaper.pause()
            self.auto_paused = True
        elif not fs_active and self.auto_paused:
            self.wallpaper.play()
            self.auto_paused = False

    # -- Tray & Lifecycle ---------------------------------------------------

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.show_and_focus()

    def show_and_focus(self) -> None:
        self.showNormal()
        self.activateWindow()
        self.raise_()

    def closeEvent(self, event) -> None:
        event.ignore()
        self.hide()
        self.tray.showMessage(
            "YouTube Live Wallpaper",
            "Running in the system tray. Right-click the tray icon to open or quit.",
            QSystemTrayIcon.MessageIcon.Information,
            2500,
        )

    def quit_app(self) -> None:
        self._wp_style_timer.stop()
        self._sync_timer.stop()
        self._fs_timer.stop()
        self.stop_wallpaper()
        if self.yt_app_proc:
            try:
                self.yt_app_proc.terminate()
            except Exception:
                pass
        self.tray.hide()
        QApplication.quit()

    # -- Persistence --------------------------------------------------------

    def _load_config(self) -> dict:
        if CONFIG_PATH.exists():
            try:
                return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
        return {}

    def _save_config(self) -> None:
        data = {
            "last_url": self.url_input.text().strip(),
            "muted": self.mute_checkbox.isChecked(),
            "volume": self.vol_slider.value(),
            "auto_pause": self.autopause_checkbox.isChecked(),
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except OSError:
            pass


def main() -> None:
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    window = ControlWindow()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()