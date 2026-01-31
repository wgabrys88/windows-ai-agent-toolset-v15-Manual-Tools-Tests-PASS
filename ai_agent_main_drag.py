from __future__ import annotations

"""
Windows UI agent (stateless VLM loop) with annotated image history.

Key properties:
- Sends TWO annotated screenshots to the model each step: previous + current.
- Uses cursor-free, overlay-free raw capture for change detection (CRC32).
- Saves annotated screenshots to dump/run_*/stepXXX_screen.png.
- On-screen overlay remains topmost (even over Start menu).
- Fixes the double-_step() bug that caused repeated actions/loops.

Test mode:
  python main.py --test
"""

import base64
import ctypes
import ctypes.wintypes as w
import json
import os
import re
import struct
import sys
import time
import urllib.request
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from enum import IntFlag
from functools import cache
from pathlib import Path
from typing import Any, Callable, Literal, cast

# ----------------------------
# Win32 DLLs / DPI
# ----------------------------

@cache
def get_dll(name: str) -> ctypes.WinDLL:
    return ctypes.WinDLL(name, use_last_error=True)

user32 = get_dll("user32")
gdi32 = get_dll("gdi32")
kernel32 = get_dll("kernel32")

def set_dpi_awareness() -> None:
    try:
        ctypes.WinDLL("Shcore", use_last_error=True).SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass

set_dpi_awareness()

# ----------------------------
# Configuration
# ----------------------------

MODEL_NAME = "qwen3-vl-4b-instruct-1m"
API_URL = "http://localhost:1234/v1/chat/completions"
REQUEST_TIMEOUT = 60

MAX_API_RETRIES = 3
BACKOFF_FACTOR = 2.0

# Keep bounded to prevent runaway loops.
MAX_STEPS = 60
MAX_RETRIES = 3
RETRY_DELAY = 1.5

MAX_CONSECUTIVE_FAILURES = 4
MAX_STAGNANT_STEPS = 5

# Post-action settle polling: capture until raw screen changes or timeout.
POST_ACTION_TIMEOUT_S = 2.5
POST_ACTION_POLL_S = 0.25
MIN_POST_ACTION_SLEEP_S = 0.10

# Screenshot scaling for the model.
SCREENSHOT_QUALITY = 2  # 1: 1536x864, 2: 1024x576, 3: 512x288

INPUT_DELAY = 0.05

# Visualization
CROSS_SIZE = 30
LINE_THICKNESS = 3
ARROW_SIZE = 18

DEFAULT_TASK = (
    "Open Microsoft Paint from the Start menu then use the mouse to draw a simple cat face "
    "with two circles for eyes one triangle for nose and curved line for smile then save the "
    "file as cat in the Pictures folder and close Paint when done"
)

SCREEN_W, SCREEN_H = {1: (1536, 864), 2: (1024, 576), 3: (512, 288)}[SCREENSHOT_QUALITY]

# History: EXACTLY TWO images (previous + current).
HISTORY_IMAGES = 2

ActionTool = Literal["click", "move", "drag", "type", "scroll", "annotate", "recall", "done"]
PixelBuffer = ctypes.Array[ctypes.c_uint32]

# ----------------------------
# Win32 constants and structs
# ----------------------------

class MouseEvent(IntFlag):
    MOVE = 0x0001
    ABSOLUTE = 0x8000
    LEFT_DOWN = 0x0002
    LEFT_UP = 0x0004
    WHEEL = 0x0800
    HWHEEL = 0x1000

class KeyEvent(IntFlag):
    KEYUP = 0x0002
    UNICODE = 0x0004

class WinStyle(IntFlag):
    EX_TOPMOST = 0x00000008
    EX_LAYERED = 0x00080000
    EX_TRANSPARENT = 0x00000020
    EX_NOACTIVATE = 0x08000000
    EX_TOOLWINDOW = 0x00000080
    POPUP = 0x80000000

INPUT_MOUSE, INPUT_KEYBOARD = 0, 1
WHEEL_DELTA, SRCCOPY = 120, 0x00CC0020

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

ULW_ALPHA, AC_SRC_ALPHA = 2, 1

SWP_NOSIZE = 1
SWP_NOMOVE = 2
SWP_NOACTIVATE = 16
SWP_SHOWWINDOW = 64
HWND_TOPMOST = -1

COLOR_RED = 0xFFFF0000
COLOR_GREEN = 0xFF00FF00
COLOR_YELLOW = 0xFFFFFF00
COLOR_MAGENTA = 0xFFFF00FF

ANNOTATE_COLOR = COLOR_YELLOW

LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, WPARAM, LPARAM)
ULONG_PTR = ctypes.c_size_t

user32.DefWindowProcW.argtypes = [w.HWND, w.UINT, WPARAM, LPARAM]
user32.DefWindowProcW.restype = LRESULT

class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]

class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]

class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]

class _INPUTunion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

class INPUT(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", w.DWORD), ("union", _INPUTunion)]

class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", w.DWORD),
        ("biWidth", w.LONG),
        ("biHeight", w.LONG),
        ("biPlanes", w.WORD),
        ("biBitCount", w.WORD),
        ("biCompression", w.DWORD),
        ("biSizeImage", w.DWORD),
        ("biXPelsPerMeter", w.LONG),
        ("biYPelsPerMeter", w.LONG),
        ("biClrUsed", w.DWORD),
        ("biClrImportant", w.DWORD),
    ]

class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", ctypes.c_uint * 1)]

class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", w.DWORD), ("flags", w.DWORD), ("hCursor", w.HANDLE), ("ptScreenPos", w.POINT)]

class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte), ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

class WNDCLASS(ctypes.Structure):
    _fields_ = [
        ("style", ctypes.c_uint),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", w.HINSTANCE),
        ("hIcon", w.HANDLE),
        ("hCursor", w.HANDLE),
        ("hbrBackground", w.HANDLE),
        ("lpszMenuName", w.LPCWSTR),
        ("lpszClassName", w.LPCWSTR),
    ]

_SendInput: Any = user32.SendInput
_SendInput.argtypes = (w.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_SendInput.restype = w.UINT

# ----------------------------
# Geometry / coordinate conversion
# ----------------------------

def get_screen_size() -> tuple[int, int]:
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)

class CoordConverter:
    def __init__(self, screen_w: int, screen_h: int, model_w: int, model_h: int):
        self.sw, self.sh, self.mw, self.mh = screen_w, screen_h, model_w, model_h

    def norm_to_screen(self, xn: float, yn: float) -> tuple[int, int]:
        return int(xn * self.sw / 1000), int(yn * self.sh / 1000)

    def screen_to_model(self, sx: int, sy: int) -> tuple[int, int]:
        return int(sx * self.mw / self.sw), int(sy * self.mh / self.sh)

    def to_win32_normalized(self, x: int, y: int) -> tuple[int, int]:
        # absolute coordinate system is 0..65535
        return (
            max(0, min(65535, int(x * 65535 / max(1, (self.sw - 1))))),
            max(0, min(65535, int(y * 65535 / max(1, (self.sh - 1))))),
        )

# ----------------------------
# Input injection
# ----------------------------

def _send_input(inputs: list[INPUT]) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    sent = _SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise ctypes.WinError(ctypes.get_last_error())
    time.sleep(INPUT_DELAY)

def _get_cursor_pos() -> tuple[int, int]:
    pt = w.POINT()
    if user32.GetCursorPos(ctypes.byref(pt)):
        return int(pt.x), int(pt.y)
    return (0, 0)

def mouse_move(x: int, y: int, conv: CoordConverter) -> None:
    ax, ay = conv.to_win32_normalized(x, y)
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(ax, ay, 0, MouseEvent.MOVE | MouseEvent.ABSOLUTE, 0, 0)
    _send_input([inp])

def mouse_click(x: int, y: int, conv: CoordConverter) -> None:
    ax, ay = conv.to_win32_normalized(x, y)
    base = MouseEvent.MOVE | MouseEvent.ABSOLUTE
    inputs: list[INPUT] = []
    for flags in [base, base | MouseEvent.LEFT_DOWN, base | MouseEvent.LEFT_UP]:
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(ax, ay, 0, flags, 0, 0)
        inputs.append(inp)
    _send_input(inputs)

def mouse_drag(x1: int, y1: int, x2: int, y2: int, conv: CoordConverter, *, steps: int = 14) -> None:
    """Click-and-drag from (x1,y1) to (x2,y2) in screen pixels."""
    ax1, ay1 = conv.to_win32_normalized(x1, y1)
    ax2, ay2 = conv.to_win32_normalized(x2, y2)

    base = MouseEvent.MOVE | MouseEvent.ABSOLUTE
    inputs: list[INPUT] = []

    # Move to start
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(ax1, ay1, 0, base, 0, 0)
    inputs.append(inp)

    # Mouse down at start
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(ax1, ay1, 0, base | MouseEvent.LEFT_DOWN, 0, 0)
    inputs.append(inp)

    # Interpolate move while holding button
    denom = max(2, steps)
    for i in range(1, denom + 1):
        t = i / denom
        ax = int(ax1 + (ax2 - ax1) * t)
        ay = int(ay1 + (ay2 - ay1) * t)
        inp = INPUT(type=INPUT_MOUSE)
        inp.mi = MOUSEINPUT(ax, ay, 0, base, 0, 0)
        inputs.append(inp)

    # Mouse up at end
    inp = INPUT(type=INPUT_MOUSE)
    inp.mi = MOUSEINPUT(ax2, ay2, 0, base | MouseEvent.LEFT_UP, 0, 0)
    inputs.append(inp)

    _send_input(inputs)


def type_text(text: str) -> None:
    if not text:
        return
    inputs: list[INPUT] = []
    for ch in text:
        b = ch.encode("utf-16le")
        for i in range(0, len(b), 2):
            cu = b[i] | (b[i + 1] << 8)
            for flags in [KeyEvent.UNICODE, KeyEvent.UNICODE | KeyEvent.KEYUP]:
                inp = INPUT(type=INPUT_KEYBOARD)
                inp.ki = KEYBDINPUT(0, cu, flags, 0, 0)
                inputs.append(inp)
    _send_input(inputs)

def scroll(dx: float = 0.0, dy: float = 0.0) -> None:
    inputs: list[INPUT] = []
    for delta, flag in [(dy, MouseEvent.WHEEL), (dx, MouseEvent.HWHEEL)]:
        if not delta:
            continue
        ticks = max(1, abs(int(delta)) // 100)
        direction = 1 if delta > 0 else -1
        for _ in range(ticks):
            inp = INPUT(type=INPUT_MOUSE)
            inp.mi = MOUSEINPUT(0, 0, WHEEL_DELTA * direction, flag, 0, 0)
            inputs.append(inp)
    if inputs:
        _send_input(inputs)

# ----------------------------
# Screen capture / PNG encoding
# ----------------------------

def _capture_bgra(sw: int, sh: int, *, include_cursor: bool) -> bytes:
    """Full-res BGRA capture of the desktop. Optionally draws cursor onto capture DC."""
    sdc = user32.GetDC(0)
    mdc = gdi32.CreateCompatibleDC(sdc)

    bmi = BITMAPINFO()
    ctypes.memset(ctypes.byref(bmi), 0, ctypes.sizeof(bmi))
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = sw
    bmi.bmiHeader.biHeight = -sh
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0  # BI_RGB

    bits = ctypes.c_void_p()
    hbm = gdi32.CreateDIBSection(sdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not hbm:
        raise ctypes.WinError(ctypes.get_last_error())

    gdi32.SelectObject(mdc, hbm)

    if not gdi32.BitBlt(mdc, 0, 0, sw, sh, sdc, 0, 0, SRCCOPY):
        raise ctypes.WinError(ctypes.get_last_error())

    if include_cursor:
        ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
        if user32.GetCursorInfo(ctypes.byref(ci)) and ci.flags == 1:
            user32.DrawIcon(mdc, ci.ptScreenPos.x, ci.ptScreenPos.y, ci.hCursor)

    bgra = ctypes.string_at(bits.value, sw * sh * 4)

    user32.ReleaseDC(0, sdc)
    gdi32.DeleteDC(mdc)
    gdi32.DeleteObject(hbm)
    return bgra

def _downsample(src: bytes, sw: int, sh: int, dw: int, dh: int) -> bytes:
    """Simple bilinear downsample BGRA."""
    if sw == dw and sh == dh:
        return src
    dst = bytearray(dw * dh * 4)
    xr = (sw - 1) / dw if dw else 1.0
    yr = (sh - 1) / dh if dh else 1.0

    for dy in range(dh):
        sy = dy * yr
        y1 = int(sy)
        y2 = min(y1 + 1, sh - 1)
        yw = sy - y1
        for dx in range(dw):
            sx = dx * xr
            x1 = int(sx)
            x2 = min(x1 + 1, sw - 1)
            xw = sx - x1

            tl = (y1 * sw + x1) * 4
            tr = (y1 * sw + x2) * 4
            bl = (y2 * sw + x1) * 4
            br = (y2 * sw + x2) * 4
            out = (dy * dw + dx) * 4

            for ch in range(4):
                top = src[tl + ch] * (1.0 - xw) + src[tr + ch] * xw
                bot = src[bl + ch] * (1.0 - xw) + src[br + ch] * xw
                dst[out + ch] = int(top * (1.0 - yw) + bot * yw)

    return bytes(dst)

def _encode_png(bgra: bytes, width: int, height: int) -> bytes:
    """Encode BGRA -> RGB PNG (no alpha)."""
    raw = bytearray((width * 3 + 1) * height)
    for i in range(height):
        row = bgra[i * width * 4 : (i + 1) * width * 4]
        idx = i * (width * 3 + 1)
        raw[idx] = 0
        raw[idx + 1 : idx + 1 + width * 3 : 3] = row[2::4]  # R
        raw[idx + 2 : idx + 1 + width * 3 : 3] = row[1::4]  # G
        raw[idx + 3 : idx + 1 + width * 3 : 3] = row[0::4]  # B
    comp = zlib.compress(bytes(raw))
    ihdr_data = struct.pack(">2I5B", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        [
            struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr_data)),
            struct.pack(">I", len(comp)) + b"IDAT" + comp + struct.pack(">I", zlib.crc32(b"IDAT" + comp)),
            struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND")),
        ]
    )

def _crc32(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF

# ----------------------------
# Annotation drawing on images (for model history)
# ----------------------------

@dataclass
class DrawContext:
    buf: bytearray
    w: int
    h: int

    def _set(self, x: int, y: int, color: int) -> None:
        if 0 <= x < self.w and 0 <= y < self.h:
            idx = (y * self.w + x) * 4
            # BGRA in buffer
            b = color & 0xFF
            g = (color >> 8) & 0xFF
            r = (color >> 16) & 0xFF
            self.buf[idx:idx+3] = bytes((b, g, r))

    def cross(self, x: int, y: int, sz: int, color: int) -> None:
        for i in range(x - sz, x + sz + 1):
            self._set(i, y, color)
        for i in range(y - sz, y + sz + 1):
            self._set(x, i, color)

    def rect(self, x: int, y: int, width: int, height: int, color: int, thickness: int = 2) -> None:
        x2 = x + max(1, width)
        y2 = y + max(1, height)
        for t in range(thickness):
            for i in range(x - t, x2 + t + 1):
                self._set(i, y - t, color)
                self._set(i, y2 + t, color)
            for j in range(y - t, y2 + t + 1):
                self._set(x - t, j, color)
                self._set(x2 + t, j, color)

    def line(self, x1: int, y1: int, x2: int, y2: int, color: int, thickness: int = 2) -> None:
        dx = x2 - x1
        dy = y2 - y1
        steps = max(1, int((dx * dx + dy * dy) ** 0.5))
        for i in range(steps + 1):
            x = int(x1 + dx * i / steps)
            y = int(y1 + dy * i / steps)
            for tx in range(-(thickness // 2), thickness // 2 + 1):
                for ty in range(-(thickness // 2), thickness // 2 + 1):
                    self._set(x + tx, y + ty, color)

    def arrowhead(self, x: int, y: int, color: int) -> None:
        # Simple diamond arrowhead marker.
        for dx in range(-ARROW_SIZE, ARROW_SIZE + 1):
            for dy in range(-ARROW_SIZE, ARROW_SIZE + 1):
                if abs(dx) + abs(dy) <= ARROW_SIZE:
                    self._set(x + dx, y + dy, color)

def _annotate_model_bgra(
    model_bgra: bytes,
    conv: CoordConverter,
    *,
    action_viz: dict[str, Any] | None,
    annotations_viz: dict[str, Any] | None,
) -> bytes:
    viz = bytearray(model_bgra)
    ctx = DrawContext(viz, SCREEN_W, SCREEN_H)

    # Draw saved annotations (yellow boxes).
    if annotations_viz:
        for a in annotations_viz.values():
            sx = int(a.get("x", 0))
            sy = int(a.get("y", 0))
            w0 = int(a.get("width", 120))
            h0 = int(a.get("height", 120))
            px, py = conv.screen_to_model(sx, sy)
            rw, rh = conv.screen_to_model(w0, h0)
            ctx.rect(px, py, rw, rh, ANNOTATE_COLOR, thickness=2)

    # Draw action path + target.
    if action_viz and action_viz.get("tool") in ("click", "move", "drag"):
        sx1 = int(action_viz.get("from_px", action_viz.get("px", 0)))
        sy1 = int(action_viz.get("from_py", action_viz.get("py", 0)))
        sx2 = int(action_viz.get("px", 0))
        sy2 = int(action_viz.get("py", 0))
        x1, y1 = conv.screen_to_model(sx1, sy1)
        x2, y2 = conv.screen_to_model(sx2, sy2)
        ctx.line(x1, y1, x2, y2, COLOR_GREEN, thickness=LINE_THICKNESS)
        ctx.arrowhead(x2, y2, COLOR_GREEN)
        if action_viz.get("tool") == "click":
            ctx.cross(x2, y2, CROSS_SIZE // 2, COLOR_RED)

        elif action_viz.get("tool") == "drag":
            # Mark drag endpoints.
            ctx.cross(x1, y1, CROSS_SIZE // 3, COLOR_MAGENTA)
            ctx.cross(x2, y2, CROSS_SIZE // 3, COLOR_RED)

    elif action_viz and action_viz.get("tool") == "scroll":
        # Light frame to indicate scroll occurred.
        ctx.rect(2, 2, SCREEN_W - 6, SCREEN_H - 6, COLOR_RED, thickness=2)

    return bytes(viz)

# ----------------------------
# Overlay (on-screen) for human observation
# ----------------------------

def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

_wndproc_cb: WNDPROC = WNDPROC(_wndproc)

class OverlayManager:
    def __init__(self, sw: int, sh: int) -> None:
        self.hwnd: w.HWND | None = None
        self.hdc: w.HDC | None = None
        self.hbitmap: w.HBITMAP | None = None
        self.bits: Any = None
        self.w, self.h = sw, sh

    def __enter__(self) -> "OverlayManager":
        self._init()
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _init(self) -> None:
        if self.hwnd:
            return
        hinst = kernel32.GetModuleHandleW(None)
        cn = "AIAgentOverlayWindow"

        wc = WNDCLASS()
        wc.style = 0
        wc.lpfnWndProc = ctypes.cast(_wndproc_cb, ctypes.c_void_p)
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = hinst
        wc.hIcon = None
        wc.hCursor = user32.LoadCursorW(None, 32512)
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = cn

        atom = user32.RegisterClassW(ctypes.byref(wc))
        if atom == 0 and ctypes.get_last_error() != 1410:  # already registered
            raise ctypes.WinError(ctypes.get_last_error())

        ex = (
            WinStyle.EX_LAYERED
            | WinStyle.EX_TRANSPARENT
            | WinStyle.EX_TOPMOST
            | WinStyle.EX_NOACTIVATE
            | WinStyle.EX_TOOLWINDOW
        )
        self.hwnd = user32.CreateWindowExW(
            ex,
            cn,
            "AI Overlay",
            WinStyle.POPUP,
            0,
            0,
            self.w,
            self.h,
            0,
            0,
            hinst,
            None,
        )
        if not self.hwnd:
            raise ctypes.WinError(ctypes.get_last_error())

        self.hdc = gdi32.CreateCompatibleDC(0)

        bmi = BITMAPINFO()
        ctypes.memset(ctypes.byref(bmi), 0, ctypes.sizeof(bmi))
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0

        self.bits = ctypes.c_void_p()
        self.hbitmap = gdi32.CreateDIBSection(0, ctypes.byref(bmi), 0, ctypes.byref(self.bits), None, 0)
        if not self.hbitmap or not self.bits:
            self.close()
            raise ctypes.WinError(ctypes.get_last_error())

        gdi32.SelectObject(self.hdc, self.hbitmap)
        ctypes.memset(self.bits, 0, self.w * self.h * 4)

        self._refresh()
        user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        self.bring_to_front()

    def bring_to_front(self) -> None:
        if not self.hwnd:
            return
        user32.SetWindowPos(
            self.hwnd,
            HWND_TOPMOST,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )

    def hide(self) -> None:
        if self.hwnd:
            user32.ShowWindow(self.hwnd, SW_HIDE)

    def show(self) -> None:
        if self.hwnd:
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            self.bring_to_front()

    def close(self) -> None:
        if self.hwnd:
            user32.DestroyWindow(self.hwnd)
        if self.hbitmap:
            gdi32.DeleteObject(self.hbitmap)
        if self.hdc:
            gdi32.DeleteDC(self.hdc)
        try:
            user32.UnregisterClassW("AIAgentOverlayWindow", kernel32.GetModuleHandleW(None))
        except Exception:
            pass
        self.hwnd = self.hdc = self.hbitmap = self.bits = None

    def _refresh(self) -> None:
        if not self.hwnd or not self.hdc:
            return
        bf = BLENDFUNCTION(0, 0, 255, AC_SRC_ALPHA)
        sz = w.SIZE(self.w, self.h)
        ps = w.POINT(0, 0)
        pd = w.POINT(0, 0)
        user32.UpdateLayeredWindow(
            self.hwnd,
            0,
            ctypes.byref(pd),
            ctypes.byref(sz),
            self.hdc,
            ctypes.byref(ps),
            0,
            ctypes.byref(bf),
            ULW_ALPHA,
        )
        self.bring_to_front()

    def _clear(self) -> None:
        if self.bits:
            ctypes.memset(self.bits, 0, self.w * self.h * 4)

    def _thick_h(self, p: PixelBuffer, y: int, x1: int, x2: int, c: int, t: int) -> None:
        for dy in range(-(t // 2), t // 2 + 1):
            yy = y + dy
            if 0 <= yy < self.h:
                row = yy * self.w
                for xx in range(max(0, x1), min(self.w, x2 + 1)):
                    p[row + xx] = c

    def _thick_v(self, p: PixelBuffer, x: int, y1: int, y2: int, c: int, t: int) -> None:
        for dx in range(-(t // 2), t // 2 + 1):
            xx = x + dx
            if 0 <= xx < self.w:
                for yy in range(max(0, y1), min(self.h, y2 + 1)):
                    p[yy * self.w + xx] = c

    def _rect(self, p: PixelBuffer, x: int, y: int, width: int, height: int, c: int, t: int) -> None:
        x2 = x + max(1, width)
        y2 = y + max(1, height)
        self._thick_h(p, y, x, x2, c, t)
        self._thick_h(p, y2, x, x2, c, t)
        self._thick_v(p, x, y, y2, c, t)
        self._thick_v(p, x2, y, y2, c, t)

    def _line(self, p: PixelBuffer, x1: int, y1: int, x2: int, y2: int, c: int, t: int) -> None:
        dx, dy = x2 - x1, y2 - y1
        steps = max(1, int((dx * dx + dy * dy) ** 0.5))
        for i in range(steps + 1):
            xx = int(x1 + dx * i / steps)
            yy = int(y1 + dy * i / steps)
            self._thick_h(p, yy, xx - t, xx + t, c, t)

    def _arrow(self, p: PixelBuffer, x: int, y: int, c: int) -> None:
        for i in range(-ARROW_SIZE, ARROW_SIZE + 1):
            for j in range(-ARROW_SIZE, ARROW_SIZE + 1):
                if abs(i) + abs(j) <= ARROW_SIZE:
                    xx = x + i
                    yy = y + j
                    if 0 <= xx < self.w and 0 <= yy < self.h:
                        p[yy * self.w + xx] = c

    def update(self, tool: ActionTool, *, x: int | None = None, y: int | None = None, x2: int | None = None, y2: int | None = None, width: int | None = None, height: int | None = None, text: str = "") -> None:
        if not self.bits:
            return
        self._clear()
        p = ctypes.cast(self.bits, ctypes.POINTER(ctypes.c_uint32))

        match tool:
            case "click" if x is not None and y is not None:
                self._thick_h(p, y, x - CROSS_SIZE, x + CROSS_SIZE, COLOR_RED, LINE_THICKNESS)
                self._thick_v(p, x, y - CROSS_SIZE, y + CROSS_SIZE, COLOR_RED, LINE_THICKNESS)
            case "move" if x is not None and y is not None:
                sx, sy = _get_cursor_pos()
                self._line(p, sx, sy, x, y, COLOR_GREEN, LINE_THICKNESS)
                self._arrow(p, x, y, COLOR_GREEN)
            case "drag" if x is not None and y is not None and x2 is not None and y2 is not None:
                # Visualize drag segment start->end.
                self._line(p, x, y, x2, y2, COLOR_GREEN, LINE_THICKNESS)
                self._arrow(p, x2, y2, COLOR_GREEN)
                # Endpoint markers (magenta=start, red=end)
                self._thick_h(p, y, x - (CROSS_SIZE // 2), x + (CROSS_SIZE // 2), COLOR_MAGENTA, LINE_THICKNESS)
                self._thick_v(p, x, y - (CROSS_SIZE // 2), y + (CROSS_SIZE // 2), COLOR_MAGENTA, LINE_THICKNESS)
                self._thick_h(p, y2, x2 - (CROSS_SIZE // 2), x2 + (CROSS_SIZE // 2), COLOR_RED, LINE_THICKNESS)
                self._thick_v(p, x2, y2 - (CROSS_SIZE // 2), y2 + (CROSS_SIZE // 2), COLOR_RED, LINE_THICKNESS)
            case "scroll":
                self._rect(p, 2, 2, self.w - 6, self.h - 6, COLOR_RED, 3)
            case "annotate" | "recall" if x is not None and y is not None:
                c = COLOR_MAGENTA if tool == "recall" else ANNOTATE_COLOR
                self._rect(p, x, y, int(width or 120), int(height or 120), c, 3)
            case "type":
                # no geometry overlay for typing
                pass

        # Text rendering omitted for overlay stability. If needed, implement GDI text here.
        # Keeping overlay purely geometric avoids extra variability and reduces capture artifacts.
        self._refresh()

# ----------------------------
# Annotation store
# ----------------------------

class AnnotationManager:
    def __init__(self, path: Path, conv: CoordConverter):
        self.path, self.conv = path, conv
        self._data: dict[str, dict[str, Any]] = {}
        if path.exists():
            try:
                self._data = cast(dict[str, dict[str, Any]], json.loads(path.read_text(encoding="utf-8")))
            except Exception:
                pass

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def add(self, label: str, xn: int, yn: int, width: int, height: int, desc: str, conf: float = 1.0) -> None:
        px, py = self.conv.norm_to_screen(float(xn), float(yn))
        self._data[label] = {
            "x": px,
            "y": py,
            "x_norm": xn,
            "y_norm": yn,
            "width": width,
            "height": height,
            "description": desc,
            "timestamp": datetime.now().isoformat(),
            "confidence": float(conf),
        }
        self._save()

    def get_all(self) -> dict[str, dict[str, Any]]:
        return self._data

    def get_norm(self, label: str) -> tuple[int, int] | None:
        a = self._data.get(label)
        if not a:
            return None
        if "x_norm" in a and "y_norm" in a:
            return (int(a["x_norm"]), int(a["y_norm"]))
        # fallback
        return (int(a.get("x", 0) * 1000 / self.conv.sw), int(a.get("y", 0) * 1000 / self.conv.sh))

    def clear_old(self, max_count: int = 1000) -> None:
        if len(self._data) <= max_count:
            return
        items = sorted(self._data.items(), key=lambda kv: str(kv[1].get("timestamp", "")), reverse=True)[:max_count]
        self._data = dict(items)
        self._save()

# ----------------------------
# Agent command / execution
# ----------------------------

@dataclass
class ActionResult:
    log_msg: str
    model_msg: str
    viz: dict[str, Any] | None
    success: bool

@dataclass
class ActionCommand:
    tool: ActionTool
    justification: str = ""
    x: float | None = None
    y: float | None = None
    x2: float | None = None
    y2: float | None = None
    width: int = 120
    height: int = 120
    text: str = ""
    label: str = ""
    dx: float = 0.0
    dy: float = 0.0
    description: str = ""
    confidence: float = 1.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "ActionCommand":
        def pc(v: Any) -> float | None:
            return None if v is None else float(v[0] if isinstance(v, list) and v else v)
        return cls(
            tool=cast(ActionTool, d.get("tool", "")),
            justification=str(d.get("justification", "")).strip(),
            x=pc(d.get("x")) if "x" in d else None,
            y=pc(d.get("y")) if "y" in d else None,
            x2=pc(d.get("x2")) if "x2" in d else None,
            y2=pc(d.get("y2")) if "y2" in d else None,
            width=int(d.get("width", 120)),
            height=int(d.get("height", 120)),
            text=str(d.get("text", "")),
            label=str(d.get("label", "")).strip(),
            dx=pc(d.get("dx", 0)) or 0.0,
            dy=pc(d.get("dy", 0)) or 0.0,
            description=str(d.get("description", "")).strip(),
            confidence=float(d.get("confidence", 1.0)),
        )

    def validate(self) -> tuple[bool, str]:
        match self.tool:
            case "click" | "move":
                if self.x is None or self.y is None:
                    return False, f"{self.tool} requires x,y"
                if not (0 <= self.x <= 1000 and 0 <= self.y <= 1000):
                    return False, f"coords out of range: {self.x},{self.y}"
            case "drag":
                if self.x is None or self.y is None or self.x2 is None or self.y2 is None:
                    return False, "drag requires x,y,x2,y2"
                if not (0 <= self.x <= 1000 and 0 <= self.y <= 1000 and 0 <= self.x2 <= 1000 and 0 <= self.y2 <= 1000):
                    return False, f"coords out of range: ({self.x},{self.y})->({self.x2},{self.y2})"
            case "scroll":
                if abs(self.dx) > 10000 or abs(self.dy) > 10000:
                    return False, f"scroll too large: {self.dx},{self.dy}"
            case "type":
                if len(self.text) > 2000:
                    return False, "text too long"
            case "annotate":
                if self.x is None or self.y is None or not self.label or not self.description:
                    return False, "annotate missing fields"
                if not (0 <= self.x <= 1000 and 0 <= self.y <= 1000):
                    return False, f"coords out of range: {self.x},{self.y}"
            case "recall":
                if not self.label:
                    return False, "recall missing label"
            case "done":
                pass
            case _:
                return False, f"unknown tool: {self.tool}"
        return True, "ok"

    def signature(self) -> str:
        match self.tool:
            case "click" | "move" | "annotate":
                return f"{self.tool}:{int(self.x or 0)}:{int(self.y or 0)}:{self.label or ''}"
            case "drag":
                return f"drag:{int(self.x or 0)}:{int(self.y or 0)}->{int(self.x2 or 0)}:{int(self.y2 or 0)}"
            case "scroll":
                return f"scroll:{int(self.dx)}:{int(self.dy)}"
            case "type":
                return f"type:{len(self.text)}"
            case "recall":
                return f"recall:{self.label}"
            case _:
                return self.tool

class ActionExecutor:
    def __init__(self, conv: CoordConverter, ann: AnnotationManager, ov: OverlayManager):
        self.conv, self.ann, self.ov = conv, ann, ov

    def _exec_coord(self, cmd: ActionCommand, fn: Callable[[int, int, CoordConverter], None], tool: str) -> ActionResult:
        assert cmd.x is not None and cmd.y is not None
        from_sx, from_sy = _get_cursor_pos()
        sx, sy = self.conv.norm_to_screen(cmd.x, cmd.y)
        self.ov.update(cast(ActionTool, tool), x=sx, y=sy)
        fn(sx, sy, self.conv)
        self.ov.bring_to_front()
        return ActionResult(
            f"{tool} norm({int(cmd.x)},{int(cmd.y)})",
            f"{tool} at ({int(cmd.x)},{int(cmd.y)})",
            {"tool": tool, "from_px": from_sx, "from_py": from_sy, "px": sx, "py": sy, "justification": cmd.justification},
            True,
        )

def _exec_drag(self, cmd: ActionCommand) -> ActionResult:
    assert cmd.x is not None and cmd.y is not None and cmd.x2 is not None and cmd.y2 is not None
    sx1, sy1 = self.conv.norm_to_screen(cmd.x, cmd.y)
    sx2, sy2 = self.conv.norm_to_screen(cmd.x2, cmd.y2)
    self.ov.update("drag", x=sx1, y=sy1, x2=sx2, y2=sy2)
    mouse_drag(sx1, sy1, sx2, sy2, self.conv)
    self.ov.bring_to_front()
    return ActionResult(
        f"drag norm({int(cmd.x)},{int(cmd.y)})->({int(cmd.x2)},{int(cmd.y2)})",
        f"Dragged ({int(cmd.x)},{int(cmd.y)}) -> ({int(cmd.x2)},{int(cmd.y2)})",
        {"tool": "drag", "from_px": sx1, "from_py": sy1, "px": sx2, "py": sy2, "justification": cmd.justification},
        True,
    )


    def execute(self, cmd: ActionCommand) -> ActionResult:
        match cmd.tool:
            case "click":
                return self._exec_coord(cmd, mouse_click, "click")
            case "move":
                return self._exec_coord(cmd, mouse_move, "move")
            case "drag":
                return self._exec_drag(cmd)
            case "type":
                self.ov.update("type")
                type_text(cmd.text)
                self.ov.bring_to_front()
                return ActionResult(
                    f"typed {len(cmd.text)} chars",
                    f"Typed ({len(cmd.text)} chars)",
                    {"tool": "type", "text": cmd.text, "justification": cmd.justification},
                    True,
                )
            case "scroll":
                self.ov.update("scroll")
                scroll(cmd.dx, cmd.dy)
                self.ov.bring_to_front()
                return ActionResult(
                    f"scrolled dx={cmd.dx} dy={cmd.dy}",
                    f"Scrolled dx={int(cmd.dx)} dy={int(cmd.dy)}",
                    {"tool": "scroll", "dx": cmd.dx, "dy": cmd.dy, "justification": cmd.justification},
                    True,
                )
            case "annotate":
                assert cmd.x is not None and cmd.y is not None
                lbl = cmd.label
                xn, yn = int(cmd.x), int(cmd.y)
                self.ann.add(lbl, xn, yn, cmd.width, cmd.height, cmd.description, cmd.confidence)
                sx, sy = self.conv.norm_to_screen(cmd.x, cmd.y)
                self.ov.update("annotate", x=sx, y=sy, width=cmd.width, height=cmd.height)
                self.ov.bring_to_front()
                return ActionResult(
                    f"annotated {lbl} norm({xn},{yn})",
                    f"Annotated {lbl} at ({xn},{yn})",
                    {"tool": "annotate", "px": sx, "py": sy, "w": cmd.width, "h": cmd.height, "justification": cmd.description},
                    True,
                )
            case "recall":
                coords = self.ann.get_norm(cmd.label)
                if not coords:
                    self.ov.update("recall")
                    self.ov.bring_to_front()
                    return ActionResult(f"recall {cmd.label} failed", f"Recall {cmd.label} failed", None, False)
                xn, yn = coords
                sx, sy = self.conv.norm_to_screen(float(xn), float(yn))
                self.ov.update("recall", x=sx, y=sy)
                self.ov.bring_to_front()
                return ActionResult(
                    f"recalled {cmd.label} norm({xn},{yn})",
                    f"Recalled {cmd.label} at ({xn},{yn})",
                    {"tool": "recall", "px": sx, "py": sy, "justification": cmd.label},
                    True,
                )
            case "done":
                self.ov.update("type")
                self.ov.bring_to_front()
                return ActionResult("done", "Done", None, True)
            case _:
                return ActionResult("unknown", "Unknown", None, False)

# ----------------------------
# Model prompting
# ----------------------------

SYSTEM_PROMPT = """
You control a Windows 11 computer via tools. Output one JSON object only — no extra text.

Tools:
click    -> {"tool":"click","x":500,"y":300,"justification":"..."}
move     -> {"tool":"move","x":500,"y":300,"justification":"..."}
drag     -> {"tool":"drag","x":450,"y":320,"x2":650,"y2":520,"justification":"..."}
type     -> {"tool":"type","text":"...","justification":"..."}
scroll   -> {"tool":"scroll","dx":0,"dy":-300,"justification":"..."}
annotate -> {"tool":"annotate","label":"...","x":500,"y":300,"description":"...","width":120,"height":120}
recall   -> {"tool":"recall","label":"...","justification":"..."}
done     -> {"tool":"done","justification":"..."}

Rules:
- x,y are normalized 0..1000 (0,0 top-left; 1000,1000 bottom-right).
- drag uses (x,y) as START and (x2,y2) as END (click-and-drag).
- Use the CURRENT screenshot primarily. Use the PREVIOUS screenshot only as context for changes.
- If you can label an important UI element (button/icon/field), use annotate. Later use recall for that label.
- Every command MUST include a short justification describing what you see and why the action helps.
- Avoid loops: if an action doesn't change the screen or fails, do NOT repeat it unchanged.
"""

@dataclass
class HistoryEntry:
    tool: str
    justification: str
    result: str
    success: bool
    timestamp: datetime = field(default_factory=datetime.now)

def _encode_image(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")

def _format_annotations(anns: dict[str, Any]) -> str:
    if not anns:
        return ""
    out: list[str] = []
    for lbl in list(anns)[:8]:
        d = anns.get(lbl, {})
        desc = str(d.get("description", "")).strip()
        out.append(f"{lbl}: {desc}" if desc else lbl)
    return "\n".join(out)

def _build_messages(
    goal: str,
    recent: list[HistoryEntry],
    anns: dict[str, Any],
    prev_png: bytes | None,
    curr_png: bytes,
) -> list[dict[str, Any]]:
    parts: list[str] = [f"Goal: {goal}\n\n"]

    if recent:
        parts.append("Recent actions (last 4):\n")
        for e in recent[-4:]:
            status = "OK" if e.success else "FAIL"
            parts.append(f"- {e.tool} ({status}): {e.justification}\n")
        parts.append("\n")

    labels = _format_annotations(anns)
    if labels:
        parts.append("Labels:\n")
        parts.append(labels)
        parts.append("\n\n")

    parts.append("Decide the next action using the screenshots.\n")
    content: list[dict[str, Any]] = [{"type": "text", "text": "".join(parts)}]

    if prev_png is not None:
        content.append({"type": "text", "text": "Previous screenshot (t-1):"})
        content.append({"type": "image_url", "image_url": {"url": _encode_image(prev_png), "detail": "auto"}})

    content.append({"type": "text", "text": "Current screenshot (t):"})
    content.append({"type": "image_url", "image_url": {"url": _encode_image(curr_png), "detail": "auto"}})

    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]

def call_vlm(goal: str, recent: list[HistoryEntry], anns: dict[str, Any], prev_png: bytes | None, curr_png: bytes) -> str:
    payload = {
        "model": MODEL_NAME,
        "messages": _build_messages(goal, recent, anns, prev_png, curr_png),
        "temperature": 0.2,
        "max_tokens": 250,
    }

    last_err: Exception | None = None
    for attempt in range(MAX_API_RETRIES):
        try:
            req = urllib.request.Request(
                API_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT * (1 + attempt)) as resp:
                data = json.load(resp)

            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError("No choices in response")

            content = choices[0].get("message", {}).get("content", "")
            if isinstance(content, list):
                return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
            return str(content)

        except Exception as e:
            last_err = e
            time.sleep(BACKOFF_FACTOR ** attempt)

    raise RuntimeError(f"VLM call failed: {last_err}")

def parse_response(resp: str) -> dict[str, Any] | None:
    # Strip code fences if present.
    s = resp.strip()
    if s.startswith("```"):
        s = "\n".join(line for line in s.splitlines() if not line.strip().startswith("```")).strip()

    start = s.find("{")
    if start == -1:
        return None

    # Extract first balanced JSON object.
    brace = 0
    end = None
    for i in range(start, len(s)):
        if s[i] == "{":
            brace += 1
        elif s[i] == "}":
            brace -= 1
            if brace == 0:
                end = i
                break
    if end is None:
        return None

    candidate = s[start : end + 1]

    # Repair common VLM formatting errors.
    # 1) "x":14,972  (missing "y") => "x":14,"y":972
    candidate = re.sub(
        r'"x"\s*:\s*(-?\d+)\s*,\s*(-?\d+)(?!\s*,\s*"y"\s*:)',
        r'"x":\1,"y":\2',
        candidate,
    )
    # 2) Remove commas in digits: 14,972 => 14972
    candidate = re.sub(r'(\d)\s*,\s*(\d)', r'\1\2', candidate)

    try:
        return cast(dict[str, Any], json.loads(candidate))
    except Exception:
        return None

# ----------------------------
# Capture pipeline
# ----------------------------

def capture_model_bgra(conv: CoordConverter, ov: OverlayManager | None) -> bytes:
    """
    Returns model-sized BGRA bytes.
    Ensures overlay does NOT appear in the capture by hiding it temporarily.
    Cursor is excluded for stability.
    """
    if ov is not None:
        ov.hide()
    try:
        full_bgra = _capture_bgra(conv.sw, conv.sh, include_cursor=False)
    finally:
        if ov is not None:
            ov.show()

    model_bgra = _downsample(full_bgra, conv.sw, conv.sh, SCREEN_W, SCREEN_H)
    return model_bgra

def save_annotated_screenshot(
    path: Path,
    model_bgra: bytes,
    conv: CoordConverter,
    *,
    action_viz: dict[str, Any] | None,
    annotations_viz: dict[str, Any] | None,
) -> bytes:
    annotated_bgra = _annotate_model_bgra(model_bgra, conv, action_viz=action_viz, annotations_viz=annotations_viz)
    annotated_png = _encode_png(annotated_bgra, SCREEN_W, SCREEN_H)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(annotated_png)
    return annotated_png

# ----------------------------
# Runner
# ----------------------------

class AgentRunner:
    def __init__(self, goal: str):
        self.goal = goal
        sw, sh = get_screen_size()
        self.conv = CoordConverter(sw, sh, SCREEN_W, SCREEN_H)

        self.run_dir = Path("dump") / f"run_{time.strftime('%Y%m%d_%H%M%S')}"
        self.run_dir.mkdir(parents=True, exist_ok=True)

        self.ann = AnnotationManager(self.run_dir / "annotations.json", self.conv)
        self.recent: list[HistoryEntry] = []
        self.sigs: list[str] = []

        self.stagnant = 0
        self.failures = 0
        self.last_crc: int | None = None

        self.prev_annotated: bytes | None = None
        self.curr_annotated: bytes | None = None

    def _should_reset(self) -> bool:
        repeating = (len(self.sigs) >= 4 and len(set(self.sigs[-4:])) == 1)
        return repeating or self.stagnant >= MAX_STAGNANT_STEPS or self.failures >= MAX_CONSECUTIVE_FAILURES

    def _reset(self, logf: Any, step: int) -> None:
        reason = "repetition"
        if self.stagnant >= MAX_STAGNANT_STEPS:
            reason = "stagnation"
        elif self.failures >= MAX_CONSECUTIVE_FAILURES:
            reason = "consecutive_failures"
        logf.write(f"RESET step {step:03d}: {reason}\n")
        logf.flush()
        self.recent.clear()
        self.sigs.clear()
        self.stagnant = 0
        self.failures = 0

    def _capture_after_action(
        self,
        ov: OverlayManager,
        before_crc: int,
        *,
        action_viz: dict[str, Any] | None,
    ) -> tuple[bytes, int]:
        """
        Poll raw captures until screen changes from before_crc or timeout.
        Returns annotated_png + new_crc computed from raw model_bgra.
        """
        deadline = time.time() + POST_ACTION_TIMEOUT_S
        last_bgra: bytes | None = None
        last_crc: int = before_crc

        time.sleep(MIN_POST_ACTION_SLEEP_S)

        while True:
            bgra = capture_model_bgra(self.conv, ov)
            crc = _crc32(bgra)
            last_bgra, last_crc = bgra, crc
            if crc != before_crc:
                break
            if time.time() >= deadline:
                break
            time.sleep(POST_ACTION_POLL_S)

        assert last_bgra is not None
        step_path = self.run_dir / f"step{self._step_index:03d}_screen.png"
        annotated_png = save_annotated_screenshot(
            step_path,
            last_bgra,
            self.conv,
            action_viz=action_viz,
            annotations_viz=self.ann.get_all(),
        )
        return annotated_png, last_crc

    def _step(self, step: int, ov: OverlayManager, logf: Any) -> bool:
        """
        Executes ONE agent step:
        - call model with prev+curr annotated screenshots
        - execute action
        - capture settled post-action screenshot (annotated) + update crc
        """
        self._step_index = step  # used by _capture_after_action

        assert self.curr_annotated is not None
        ex = ActionExecutor(self.conv, self.ann, ov)

        for attempt in range(MAX_RETRIES):
            try:
                resp = call_vlm(self.goal, self.recent, self.ann.get_all(), self.prev_annotated, self.curr_annotated)
                cmd_dict = parse_response(resp)
                if not cmd_dict:
                    raise ValueError("parse_failed")

                cmd = ActionCommand.from_dict(cmd_dict)
                ok, why = cmd.validate()
                if not ok:
                    raise ValueError(f"invalid: {why}")

                if cmd.tool == "done":
                    logf.write(f"Step {step:03d}: DONE\n{cmd.justification}\n")
                    logf.flush()
                    return False

                # before_crc for change detection
                before_crc = self.last_crc if self.last_crc is not None else 0

                res = ex.execute(cmd)

                # Capture settled post-action state and save annotated screenshot (stepXXX).
                new_annotated, after_crc = self._capture_after_action(ov, before_crc, action_viz=res.viz)

                changed = (after_crc != before_crc)
                # Success semantics:
                # - annotate/recall are allowed to not change the screen.
                allow_unchanged = cmd.tool in ("annotate", "recall")
                step_ok = bool(res.success and (changed or allow_unchanged))

                # Update counters
                if changed:
                    self.stagnant = 0
                else:
                    if cmd.tool not in ("annotate", "recall"):
                        self.stagnant += 1

                self.failures = 0 if step_ok else (self.failures + 1)

                # Update signatures
                self.sigs.append(cmd.signature())
                if len(self.sigs) > 10:
                    self.sigs = self.sigs[-10:]

                # Log
                logf.write(f"Step {step:03d}: {cmd.tool} {'OK' if step_ok else 'FAIL'} changed={changed} sig={cmd.signature()}\n")
                if cmd.justification:
                    logf.write(f"  just: {cmd.justification}\n")
                logf.flush()

                # Update history
                self.recent.append(HistoryEntry(cmd.tool, cmd.justification, res.model_msg, step_ok))
                if len(self.recent) > 8:
                    self.recent = self.recent[-8:]

                # Advance image history
                self.prev_annotated = self.curr_annotated
                self.curr_annotated = new_annotated
                self.last_crc = after_crc

                self.ann.clear_old(1000)
                return True

            except Exception as e:
                if attempt == MAX_RETRIES - 1:
                    logf.write(f"ERROR step {step:03d}: {e}\n")
                    logf.flush()
                    # treat as failed/no progress; keep images unchanged
                    self.failures += 1
                    return True
                time.sleep(RETRY_DELAY)

        return True

    def run(self) -> None:
        with OverlayManager(self.conv.sw, self.conv.sh) as ov, open(self.run_dir / "log.txt", "w", encoding="utf-8") as logf:
            logf.write(f"Goal: {self.goal}\n")
            logf.write(f"Screen: {self.conv.sw}x{self.conv.sh}\n")
            logf.write(f"Model: {MODEL_NAME}\n")
            logf.write(f"Start: {datetime.now().isoformat()}\n")
            logf.write("-" * 80 + "\n\n")
            logf.flush()

            # Initial capture -> step000_screen.png (annotated, with existing labels)
            model_bgra0 = capture_model_bgra(self.conv, ov)
            self.last_crc = _crc32(model_bgra0)

            step0 = self.run_dir / "step000_screen.png"
            self.curr_annotated = save_annotated_screenshot(
                step0,
                model_bgra0,
                self.conv,
                action_viz=None,
                annotations_viz=self.ann.get_all(),
            )
            self.prev_annotated = None

            logf.write("Step 000: Initial\n\n")
            logf.flush()

            for step in range(1, MAX_STEPS + 1):
                cont = self._step(step, ov, logf)
                if not cont:
                    break
                if self._should_reset():
                    self._reset(logf, step)

# ----------------------------
# Test mode (manual tools)
# ----------------------------

def test_mode() -> None:
    print("=== TEST MODE ===")
    print("Commands: click, move, type, scroll, annotate, recall, done, quit")
    print("Coordinates: normalized 0-1000\n")
    sw, sh = get_screen_size()
    conv = CoordConverter(sw, sh, SCREEN_W, SCREEN_H)
    run_dir = Path("dump") / f"test_{time.strftime('%Y%m%d_%H%M%S')}"
    run_dir.mkdir(parents=True, exist_ok=True)
    ann = AnnotationManager(run_dir / "annotations.json", conv)
    step = 0

    with OverlayManager(sw, sh) as ov:
        bgra0 = capture_model_bgra(conv, ov)
        save_annotated_screenshot(run_dir / f"test{step:03d}.png", bgra0, conv, action_viz=None, annotations_viz=ann.get_all())
        print(f"Screenshot: test{step:03d}.png\n")

        while True:
            cmd_str = input("Tool> ").strip().lower()
            if not cmd_str or cmd_str == "quit":
                break

            if cmd_str == "done":
                print("Done.")
                break

            step += 1
            ex = ActionExecutor(conv, ann, ov)

            try:
                cmd: ActionCommand | None = None
                match cmd_str:
                    case "click":
                        cmd = ActionCommand(tool="click", x=float(input("  x: ")), y=float(input("  y: ")), justification=input("  just: "))
                    case "move":
                        cmd = ActionCommand(tool="move", x=float(input("  x: ")), y=float(input("  y: ")), justification=input("  just: "))
                    case "type":
                        cmd = ActionCommand(tool="type", text=input("  text: "), justification=input("  just: "))
                    case "scroll":
                        cmd = ActionCommand(tool="scroll", dx=float(input("  dx: ") or "0"), dy=float(input("  dy: ") or "0"), justification=input("  just: "))
                    case "annotate":
                        cmd = ActionCommand(
                            tool="annotate",
                            label=input("  label: ").strip(),
                            x=float(input("  x: ")),
                            y=float(input("  y: ")),
                            description=input("  desc: ").strip(),
                            width=int(input("  width (default 120): ") or "120"),
                            height=int(input("  height (default 120): ") or "120"),
                        )
                    case "recall":
                        cmd = ActionCommand(tool="recall", label=input("  label: ").strip(), justification="")
                    case _:
                        print(f"Unknown: {cmd_str}")
                        continue

                if cmd is None:
                    continue
                ok, why = cmd.validate()
                if not ok:
                    print(f"Invalid: {why}\n")
                    continue

                res = ex.execute(cmd)

                bgra = capture_model_bgra(conv, ov)
                img_path = run_dir / f"test{step:03d}.png"
                save_annotated_screenshot(img_path, bgra, conv, action_viz=res.viz, annotations_viz=ann.get_all())
                print(f"Result: {res.log_msg}\nScreenshot: {img_path.name}\n")

            except Exception as e:
                print(f"Error: {e}\n")

# ----------------------------
# CLI entry
# ----------------------------

def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "--test":
        test_mode()
        return

    print(f"Default task: {DEFAULT_TASK}")
    choice = input("Press ENTER to accept, or type 'n' for custom: ").strip().lower()
    goal = input("Enter task: ").strip() if choice == "n" else DEFAULT_TASK
    if not goal:
        print("No task provided")
        return

    AgentRunner(goal).run()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        raise SystemExit(0)
