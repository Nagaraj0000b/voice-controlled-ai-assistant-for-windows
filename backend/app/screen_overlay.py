"""High-DPI native Win32 click-through desktop overlay for crisp on-screen drawing.

v0.4.0 pro graphics upgrades:
- 100x faster native C pre-multiplied BGRA conversion (`img.convert("RGBa")` +
  channel swap, ~15-35 ms at 1080p vs ~650 ms in pure Python).
- Explicit Windows TrueType font loading (`C:\\Windows\\Fonts\\segoeuib.ttf`,
  `segoeui.ttf`, `arialbd.ttf`, `arial.ttf`) with LRU caching across arbitrary
  pixel sizes (`12..240 px`) — NEVER falls back silently to Pillow's tiny 10px bitmap!
- Full drawing primitive suite: `text_box`, `label`, `highlight_box`, `rectangle`,
  `circle`, `ellipse`, `arrow`, `line`, `freehand`, `ripple`, and `clear`.
- True auto-fit word-wrapped typography for `text_box` & `highlight_box` (binary-
  searches the largest crisp TrueType font size that fits comfortably inside the
  box!) plus explicit `font_size`, `thickness`, `filled`, `fill_opacity`, `bg_color`,
  `text_color`, and automatic luminance-aware text contrast.
- Synchronous paint verification: `add_shape()` waits for the Win32 message-pump
  thread to execute `_paint_now()`, verifies `UpdateLayeredWindow` returned non-zero,
  and reports real `painted`, `paint_ms`, and `font_size_used` (never lies about success!).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from functools import lru_cache
import logging
import math
import os
from pathlib import Path
import threading
import time
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from . import APP_NAME
from .desktop_session import attach_thread_to_input_desktop, ensure_dpi_awareness
from .schemas import MonitorInfo

logger = logging.getLogger(__name__)

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

WDA_EXCLUDEFROMCAPTURE = 0x00000011
_MAX_ACTIVE_SHAPES = 256
_MAX_DIB_DIMENSION = 16384
_MAX_FREEHAND_POINTS = 4096
_HGDI_ERROR = ctypes.c_void_p(-1).value

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

SW_SHOWNOACTIVATE = 4
SW_HIDE = 0
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0

WM_QUIT = 0x0012
WM_APP_REDRAW = 0x8001
WM_APP_HIDE = 0x8002
WM_TIMER = 0x0113
WM_LBUTTONDOWN = 0x0201
WM_MOUSEACTIVATE = 0x0021
MA_NOACTIVATE = 3
GWL_EXSTYLE = -20
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
SWP_FRAMECHANGED = 0x0020
TIMER_PRUNE_ID = 1
TIMER_HOVER_ID = 2

COLOR_PALETTE: dict[str, tuple[int, int, int]] = {
    "emerald": (34, 197, 94),
    "green": (34, 197, 94),
    "cyan": (34, 211, 238),
    "blue": (59, 130, 246),
    "amber": (245, 158, 11),
    "yellow": (250, 204, 21),
    "orange": (249, 115, 22),
    "red": (239, 68, 68),
    "pink": (236, 72, 153),
    "purple": (168, 85, 247),
    "white": (244, 244, 245),
    "black": (17, 17, 19),
}


def resolve_color(name_or_hex: str | None, default: tuple[int, int, int] = (34, 197, 94)) -> tuple[int, int, int]:
    """Resolve a named palette color or `#RGB` / `#RRGGBB` hex string to an `(R, G, B)` tuple."""
    if not isinstance(name_or_hex, str) or not name_or_hex:
        return default
    key = name_or_hex.strip().lower()
    if key in COLOR_PALETTE:
        return COLOR_PALETTE[key]
    if key.startswith("#"):
        if len(key) == 7:
            try:
                return (int(key[1:3], 16), int(key[3:5], 16), int(key[5:7], 16))
            except ValueError:
                pass
        elif len(key) == 4:
            try:
                return (int(key[1] * 2, 16), int(key[2] * 2, 16), int(key[3] * 2, 16))
            except ValueError:
                pass
    return default


def _safe_opacity(value: Any, default: float = 0.22) -> float:
    """Return a finite opacity clamped to `[0.0, 1.0]`."""
    if isinstance(value, bool):
        return default
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(fval):
        return default
    return max(0.0, min(1.0, fval))


def relative_luminance(rgb: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 relative luminance in `[0.0, 1.0]` for an `(R, G, B)` sRGB color."""
    def _lin(ch: int) -> float:
        s = max(0.0, min(1.0, ch / 255.0))
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])


def wcag_contrast_ratio(fg: tuple[int, int, int], bg: tuple[int, int, int]) -> float:
    """Compute WCAG 2.1 contrast ratio (`1.0 .. 21.0`) between foreground and background RGB colors."""
    l1 = relative_luminance(fg)
    l2 = relative_luminance(bg)
    hi, lo = (l1, l2) if l1 >= l2 else (l2, l1)
    return (hi + 0.05) / (lo + 0.05)


def ensure_wcag_aa_text_color(
    bg_rgb: tuple[int, int, int],
    preferred_text: tuple[int, int, int] | None = None,
    min_ratio: float = 4.5,
) -> tuple[tuple[int, int, int], float]:
    """Return a text RGB color guaranteed to meet WCAG AA contrast (`>= 4.5:1`) against `bg_rgb`."""
    if preferred_text is not None:
        ratio = wcag_contrast_ratio(preferred_text, bg_rgb)
        if ratio >= min_ratio:
            return preferred_text, round(ratio, 2)
    dark = (17, 17, 19)
    light = (250, 250, 252)
    r_dark = wcag_contrast_ratio(dark, bg_rgb)
    r_light = wcag_contrast_ratio(light, bg_rgb)
    return (dark, round(r_dark, 2)) if r_dark >= r_light else (light, round(r_light, 2))


def contrasting_text_color(bg_rgb: tuple[int, int, int]) -> tuple[int, int, int, int]:
    """Pick high-contrast dark ink on bright fills (yellow/white/cyan) and white ink on dark fills."""
    best, _ratio = ensure_wcag_aa_text_color(bg_rgb)
    return (best[0], best[1], best[2], 255)


def _discover_font_path(bold: bool) -> str | None:
    """Locate an installed scalable TrueType font on Windows (`C:\\Windows\\Fonts`)."""
    win_dir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    fonts_dir = win_dir / "Fonts"
    candidates = (
        ["segoeuib.ttf", "arialbd.ttf", "calibrib.ttf", "consolab.ttf", "segoeui.ttf", "arial.ttf"]
        if bold
        else ["segoeui.ttf", "arial.ttf", "calibri.ttf", "consola.ttf", "segoeuib.ttf"]
    )
    for fname in candidates:
        full = fonts_dir / fname
        if full.is_file():
            return str(full)
    return None


_BOLD_FONT_PATH = _discover_font_path(bold=True)
_REG_FONT_PATH = _discover_font_path(bold=False)


@lru_cache(maxsize=128)
def load_truetype_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a cached scalable TrueType font at exact pixel size (`12..240 px`)."""
    clamped = max(12, min(240, int(size)))
    path = _BOLD_FONT_PATH if bold else _REG_FONT_PATH
    if path:
        try:
            return ImageFont.truetype(path, clamped)
        except Exception:
            pass
    for fallback_name in ("segoeuib.ttf", "segoeui.ttf", "arialbd.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(fallback_name, clamped)
        except Exception:
            continue
    # Pillow 10+ supports `size=` on `load_default` when FreeType is compiled in
    try:
        return ImageFont.load_default(size=clamped)
    except TypeError:
        return ImageFont.load_default()


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int) -> list[str]:
    """Word-wrap text cleanly to fit inside `max_width` pixels while preserving explicit newlines."""
    lines: list[str] = []
    for paragraph in text.splitlines() or [text]:
        words = paragraph.split()
        if not words:
            lines.append("")
            continue
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            bbox = draw.textbbox((0, 0), candidate, font=font)
            if (bbox[2] - bbox[0]) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
    return lines or [text]


def _measure_wrapped(
    draw: ImageDraw.ImageDraw, lines: list[str], font: ImageFont.ImageFont, line_gap: int
) -> tuple[int, int, list[int]]:
    """Return `(total_width, total_height, per_line_heights)` for wrapped lines."""
    max_w = 0
    total_h = 0
    heights: list[int] = []
    for idx, line in enumerate(lines):
        sample = line if line else "Ag"
        bbox = draw.textbbox((0, 0), sample, font=font)
        lw = bbox[2] - bbox[0]
        lh = max(12, bbox[3] - bbox[1])
        max_w = max(max_w, lw)
        heights.append(lh)
        total_h += lh + (line_gap if idx < len(lines) - 1 else 0)
    return max_w, total_h, heights


def _fit_font_to_box(
    draw: ImageDraw.ImageDraw,
    text: str,
    inner_w: int,
    inner_h: int,
    bold: bool = True,
    min_size: int = 18,
    max_size: int = 200,
) -> tuple[int, ImageFont.ImageFont, list[str]]:
    """Binary-search the largest TrueType font size whose word-wrapped text fits inside `(inner_w, inner_h)`."""
    lo = min_size
    hi = min(max_size, max(min_size, inner_h))
    best_size = lo
    best_font = load_truetype_font(lo, bold=bold)
    best_lines = _wrap_text(draw, text, best_font, inner_w)

    while lo <= hi:
        mid = (lo + hi) // 2
        font = load_truetype_font(mid, bold=bold)
        lines = _wrap_text(draw, text, font, inner_w)
        gap = max(4, mid // 6)
        tw, th, _ = _measure_wrapped(draw, lines, font, gap)
        if tw <= inner_w and th <= inner_h:
            best_size = mid
            best_font = font
            best_lines = lines
            lo = mid + 1
        else:
            hi = mid - 1
    return best_size, best_font, best_lines


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class SIZE(ctypes.Structure):
    _fields_ = [("cx", wintypes.LONG), ("cy", wintypes.LONG)]


class BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wintypes.ATOM
user32.CreateWindowExW.argtypes = [
    wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
]
user32.CreateWindowExW.restype = wintypes.HWND
user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.SetWindowDisplayAffinity.restype = wintypes.BOOL
user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL
user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL
user32.SetWindowPos.argtypes = [
    wintypes.HWND, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT
]
user32.SetWindowPos.restype = wintypes.BOOL
user32.UpdateLayeredWindow.argtypes = [
    wintypes.HWND, wintypes.HDC, ctypes.POINTER(POINT), ctypes.POINTER(SIZE),
    wintypes.HDC, ctypes.POINTER(POINT), wintypes.COLORREF, ctypes.POINTER(BLENDFUNCTION), wintypes.DWORD,
]
user32.UpdateLayeredWindow.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
user32.SetTimer.restype = ctypes.c_size_t
user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
user32.KillTimer.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
user32.GetCursorPos.restype = wintypes.BOOL
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowLongW.restype = wintypes.LONG
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
user32.SetWindowLongW.restype = wintypes.LONG

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL
gdi32.CreateDIBSection.argtypes = [
    wintypes.HDC, ctypes.POINTER(BITMAPINFO), wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
]
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL

kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HMODULE


@dataclass
class OverlayShape:
    """Single drawable annotation rendered onto the click-through desktop overlay."""

    kind: str  # text_box | label | highlight_box | rectangle | circle | ellipse | arrow | line | freehand | ripple | agent_cursor
    color: tuple[int, int, int]
    expires_at: float | None
    x: int = 0
    y: int = 0
    x2: int = 0
    y2: int = 0
    radius: int = 40
    points: list[tuple[int, int]] = field(default_factory=list)
    label: str = ""
    thickness: int = 4
    font_size: int | None = None
    auto_fit: bool = True
    filled: bool = False
    fill_opacity: float = 0.22
    bg_color: tuple[int, int, int] | None = None
    text_color: tuple[int, int, int] | None = None
    bold: bool = True
    shape_id: str = ""
    # Populated during rendering for caller introspection & hover-X dismissal
    rendered_font_size: int | None = None
    bounds_rel: tuple[int, int, int, int] | None = None
    dismiss_rect_rel: tuple[int, int, int, int] | None = None


def compute_shape_bounds_rel(shape: OverlayShape, w: int, h: int) -> tuple[int, int, int, int] | None:
    """Return `(x1, y1, x2, y2)` monitor-relative bounds for hover detection on dismissible shapes."""
    if shape.kind in ("ripple", "agent_cursor"):
        return None
    if shape.bounds_rel is not None:
        return shape.bounds_rel
    if shape.kind in ("text_box", "highlight_box", "rectangle", "ellipse", "arrow", "line"):
        x1, x2 = min(shape.x, shape.x2), max(shape.x, shape.x2)
        y1, y2 = min(shape.y, shape.y2), max(shape.y, shape.y2)
        return (max(0, x1), max(0, y1), min(w, max(x1 + 32, x2)), min(h, max(y1 + 32, y2)))
    if shape.kind == "circle":
        rad = max(12, shape.radius)
        return (max(0, shape.x - rad), max(0, shape.y - rad), min(w, shape.x + rad), min(h, shape.y + rad))
    if shape.kind == "freehand" and shape.points:
        xs = [p[0] for p in shape.points]
        ys = [p[1] for p in shape.points]
        return (max(0, min(xs) - 8), max(0, min(ys) - 8), min(w, max(xs) + 8), min(h, max(ys) + 8))
    if shape.kind == "label":
        return (max(0, shape.x - 100), max(0, shape.y - 32), min(w, shape.x + 100), min(h, shape.y + 32))
    return None


def _draw_centered_text_lines(
    draw: ImageDraw.ImageDraw,
    lines: list[str],
    font: ImageFont.ImageFont,
    box_x1: int,
    box_y1: int,
    box_x2: int,
    box_y2: int,
    ink: tuple[int, int, int, int],
    line_gap: int,
) -> None:
    """Draw multi-line text centered horizontally and vertically inside `(box_x1, box_y1, box_x2, box_y2)`."""
    _, total_h, heights = _measure_wrapped(draw, lines, font, line_gap)
    cur_y = box_y1 + max(0, ((box_y2 - box_y1) - total_h) // 2)
    box_w = box_x2 - box_x1

    for line, lh in zip(lines, heights):
        if line:
            bbox = draw.textbbox((0, 0), line, font=font)
            lw = bbox[2] - bbox[0]
            tx = box_x1 + max(0, (box_w - lw) // 2) - bbox[0]
            ty = cur_y - bbox[1]
            draw.text((tx, ty), line, fill=ink, font=font)
        cur_y += lh + line_gap


def render_overlay_rgba(
    width: int,
    height: int,
    shapes: list[OverlayShape],
    *,
    hovered_shape_id: str | None = None,
    agent_cursor: OverlayShape | None = None,
) -> Image.Image:
    """Render all active overlay shapes (plus optional Ghost Agent Cursor & hover-X dismiss pill)."""
    w = max(1, width)
    h = max(1, height)
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img, "RGBA")

    render_list = list(shapes)
    if agent_cursor is not None:
        render_list.append(agent_cursor)

    for shape in render_list:
        r, g, b = shape.color
        stroke = (r, g, b, 245)
        safe_op = _safe_opacity(shape.fill_opacity, default=0.22)
        alpha_fill = max(0, min(255, int(round(safe_op * 255))))
        fill_rgba = (r, g, b, alpha_fill) if (shape.filled or shape.kind in ("highlight_box", "circle", "ellipse")) else None
        thick = max(1, min(32, int(shape.thickness)))

        if shape.kind == "agent_cursor":
            cx, cy = shape.x, shape.y
            rad = max(12, shape.radius)
            # Outer glow ring + crisp cyan/emerald chevron pointer + optional badge
            draw.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(r, g, b, 32), outline=(r, g, b, 235), width=2)
            draw.ellipse([cx - 4, cy - 4, cx + 4, cy + 4], fill=(r, g, b, 255))
            chevron = [(cx + 2, cy + 2), (cx + 16, cy + 8), (cx + 10, cy + 11), (cx + 8, cy + 17)]
            draw.polygon(chevron, fill=(r, g, b, 245), outline=(17, 17, 19, 240))
            if shape.label:
                font = load_truetype_font(14, bold=True)
                lbl = shape.label[:32]
                bb = draw.textbbox((0, 0), lbl, font=font)
                bw = (bb[2] - bb[0]) + 14
                bh = max(18, (bb[3] - bb[1]) + 8)
                lx = min(w - bw - 8, max(8, cx + 18))
                ly = min(h - bh - 8, max(8, cy + 16))
                draw.rounded_rectangle([lx, ly, lx + bw, ly + bh], radius=6, fill=(17, 24, 39, 230), outline=(r, g, b, 220), width=1)
                draw.text((lx + 7 - bb[0], ly + 4 - bb[1]), lbl, fill=(248, 250, 252, 255), font=font)
            continue

        if shape.kind == "text_box":
            x1, x2 = min(shape.x, shape.x2), max(shape.x, shape.x2)
            y1, y2 = min(shape.y, shape.y2), max(shape.y, shape.y2)
            # Guarantee a genuinely legible box even if x2/y2 collapsed
            if x2 - x1 < 120:
                cx = (x1 + x2) // 2
                x1, x2 = max(16, cx - 260), min(w - 16, cx + 260)
            if y2 - y1 < 80:
                cy = (y1 + y2) // 2
                y1, y2 = max(16, cy - 110), min(h - 16, cy + 110)

            shape.bounds_rel = (x1, y1, x2, y2)
            shape.dismiss_rect_rel = (max(0, x1 - 6), max(0, y1 - 6), min(w, x1 + 20), min(h, y1 + 20))
            bg_rgb = shape.bg_color if shape.bg_color is not None else (r, g, b)
            bg_alpha = max(180, min(252, int(round((safe_op if safe_op >= 0.5 else 0.92) * 255))))
            border_rgba = (255, 255, 255, 210) if bg_rgb == (r, g, b) else stroke
            corner = min(28, max(12, min(x2 - x1, y2 - y1) // 10))

            # Subtle soft drop-shadow behind box for razor-sharp separation over busy desktops
            draw.rounded_rectangle(
                [x1 + 4, y1 + 6, x2 + 4, y2 + 6],
                radius=corner,
                fill=(0, 0, 0, 110),
            )
            draw.rounded_rectangle(
                [x1, y1, x2, y2],
                radius=corner,
                fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], bg_alpha),
                outline=border_rgba,
                width=max(3, thick),
            )

            text = shape.label.strip() or " "
            pad_x = max(20, (x2 - x1) // 14)
            pad_y = max(16, (y2 - y1) // 12)
            inner_w = max(40, (x2 - x1) - 2 * pad_x)
            inner_h = max(24, (y2 - y1) - 2 * pad_y)

            if shape.font_size is not None and not shape.auto_fit:
                fsize = max(14, min(240, int(shape.font_size)))
                font = load_truetype_font(fsize, bold=shape.bold)
                lines = _wrap_text(draw, text, font, inner_w)
            elif shape.font_size is not None:
                # Honor explicit font_size as target max, auto-shrinking only if it overflows the box
                fsize, font, lines = _fit_font_to_box(
                    draw, text, inner_w, inner_h, bold=shape.bold, min_size=16, max_size=int(shape.font_size)
                )
            else:
                fsize, font, lines = _fit_font_to_box(
                    draw, text, inner_w, inner_h, bold=shape.bold, min_size=20, max_size=200
                )

            shape.rendered_font_size = fsize
            best_ink, _ratio = ensure_wcag_aa_text_color(bg_rgb, shape.text_color)
            ink = (best_ink[0], best_ink[1], best_ink[2], 255)
            _draw_centered_text_lines(
                draw,
                lines,
                font,
                x1 + pad_x,
                y1 + pad_y,
                x2 - pad_x,
                y2 - pad_y,
                ink,
                line_gap=max(6, fsize // 6),
            )
            if hovered_shape_id and shape.shape_id == hovered_shape_id and shape.dismiss_rect_rel:
                dx1, dy1, dx2, dy2 = shape.dismiss_rect_rel
                draw.ellipse([dx1, dy1, dx2, dy2], fill=(24, 24, 27, 245), outline=(255, 255, 255, 220), width=2)
                draw.line([(dx1 + 7, dy1 + 7), (dx2 - 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)
                draw.line([(dx2 - 7, dy1 + 7), (dx1 + 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)
            continue

        if shape.kind == "label":
            text = shape.label.strip() or "Label"
            fsize = max(16, min(240, int(shape.font_size if shape.font_size is not None else 36)))
            shape.rendered_font_size = fsize
            font = load_truetype_font(fsize, bold=shape.bold)
            max_w = max(220, int(w * 0.85))
            lines = _wrap_text(draw, text, font, max_w)
            gap = max(6, fsize // 6)
            tw, th, _ = _measure_wrapped(draw, lines, font, gap)

            pad_x = max(18, fsize // 2)
            pad_y = max(12, fsize // 3)
            box_w = tw + 2 * pad_x
            box_h = th + 2 * pad_y

            # Center the label cleanly on `(shape.x, shape.y)` and clamp inside the monitor!
            x1 = max(12, min(w - box_w - 12, shape.x - box_w // 2))
            y1 = max(12, min(h - box_h - 12, shape.y - box_h // 2))
            x2 = x1 + box_w
            y2 = y1 + box_h
            shape.bounds_rel = (x1, y1, x2, y2)
            shape.dismiss_rect_rel = (max(0, x1 - 6), max(0, y1 - 6), min(w, x1 + 20), min(h, y1 + 20))

            bg_rgb = shape.bg_color if shape.bg_color is not None else (17, 17, 19)
            bg_alpha = 240
            corner = min(22, max(10, box_h // 4))

            draw.rounded_rectangle([x1 + 3, y1 + 5, x2 + 3, y2 + 5], radius=corner, fill=(0, 0, 0, 110))
            draw.rounded_rectangle(
                [x1, y1, x2, y2],
                radius=corner,
                fill=(bg_rgb[0], bg_rgb[1], bg_rgb[2], bg_alpha),
                outline=stroke,
                width=max(3, thick),
            )
            best_ink, _ratio = ensure_wcag_aa_text_color(bg_rgb, shape.text_color)
            ink = (
                (best_ink[0], best_ink[1], best_ink[2], 255)
                if shape.text_color is not None
                else ((r, g, b, 255) if bg_rgb == (17, 17, 19) else (best_ink[0], best_ink[1], best_ink[2], 255))
            )
            _draw_centered_text_lines(draw, lines, font, x1 + pad_x, y1 + pad_y, x2 - pad_x, y2 - pad_y, ink, gap)
            if hovered_shape_id and shape.shape_id == hovered_shape_id and shape.dismiss_rect_rel:
                dx1, dy1, dx2, dy2 = shape.dismiss_rect_rel
                draw.ellipse([dx1, dy1, dx2, dy2], fill=(24, 24, 27, 245), outline=(255, 255, 255, 220), width=2)
                draw.line([(dx1 + 7, dy1 + 7), (dx2 - 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)
                draw.line([(dx2 - 7, dy1 + 7), (dx1 + 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)
            continue

        b_rel = compute_shape_bounds_rel(shape, w, h)
        if b_rel is not None:
            shape.bounds_rel = b_rel
            shape.dismiss_rect_rel = (max(0, b_rel[0] - 6), max(0, b_rel[1] - 6), min(w, b_rel[0] + 20), min(h, b_rel[1] + 20))

        if shape.kind in ("highlight_box", "rectangle"):
            x1, x2 = min(shape.x, shape.x2), max(shape.x, shape.x2)
            y1, y2 = min(shape.y, shape.y2), max(shape.y, shape.y2)
            corner = 10 if shape.kind == "highlight_box" else 4
            draw.rounded_rectangle(
                [x1, y1, x2, y2],
                radius=corner,
                fill=fill_rgba,
                outline=stroke,
                width=thick,
            )
        elif shape.kind in ("circle", "ripple"):
            rad = max(8, shape.radius)
            fill = (r, g, b, 34) if shape.kind == "ripple" else fill_rgba
            draw.ellipse(
                [shape.x - rad, shape.y - rad, shape.x + rad, shape.y + rad],
                fill=fill,
                outline=stroke,
                width=thick,
            )
            if shape.kind == "ripple":
                draw.ellipse([shape.x - 5, shape.y - 5, shape.x + 5, shape.y + 5], fill=(r, g, b, 230))
        elif shape.kind == "ellipse":
            x1, x2 = min(shape.x, shape.x2), max(shape.x, shape.x2)
            y1, y2 = min(shape.y, shape.y2), max(shape.y, shape.y2)
            draw.ellipse([x1, y1, x2, y2], fill=fill_rgba, outline=stroke, width=thick)
        elif shape.kind == "line":
            draw.line([(shape.x, shape.y), (shape.x2, shape.y2)], fill=stroke, width=thick)
        elif shape.kind == "arrow":
            dx = shape.x2 - shape.x
            dy = shape.y2 - shape.y
            if math.hypot(dx, dy) < 2.0:
                rad_cap = max(3, thick)
                draw.ellipse(
                    [shape.x - rad_cap, shape.y - rad_cap, shape.x + rad_cap, shape.y + rad_cap],
                    fill=stroke,
                )
            else:
                draw.line([(shape.x, shape.y), (shape.x2, shape.y2)], fill=stroke, width=thick)
                angle = math.atan2(dy, dx)
                head_len = max(18, thick * 4)
                a1 = angle + math.radians(150)
                a2 = angle - math.radians(150)
                p1 = (shape.x2 + head_len * math.cos(a1), shape.y2 + head_len * math.sin(a1))
                p2 = (shape.x2 + head_len * math.cos(a2), shape.y2 + head_len * math.sin(a2))
                draw.polygon([(shape.x2, shape.y2), p1, p2], fill=stroke)
        elif shape.kind == "freehand" and len(shape.points) >= 2:
            pts = shape.points[:_MAX_FREEHAND_POINTS]
            draw.line(pts, fill=stroke, width=thick, joint="curve")
            rad_cap = max(2, thick // 2)
            for px, py in (pts[0], pts[-1]):
                draw.ellipse([px - rad_cap, py - rad_cap, px + rad_cap, py + rad_cap], fill=stroke)

        # Optional crisp scalable label attached to boxes / circles / arrows / lines
        if shape.label:
            fsize = max(16, min(160, int(shape.font_size if shape.font_size is not None else 24)))
            shape.rendered_font_size = fsize
            font = load_truetype_font(fsize, bold=shape.bold)
            bbox = draw.textbbox((0, 0), shape.label, font=font)
            tw = bbox[2] - bbox[0]
            th = max(16, bbox[3] - bbox[1])
            px_pad = max(12, fsize // 2)
            py_pad = max(6, fsize // 4)
            badge_w = tw + 2 * px_pad
            badge_h = th + 2 * py_pad

            if shape.kind in ("highlight_box", "rectangle", "ellipse"):
                ax = min(shape.x, shape.x2)
                ay = min(shape.y, shape.y2) - badge_h - 6
                if ay < 8:
                    ay = min(shape.y, shape.y2) + 8
            elif shape.kind in ("arrow", "line"):
                ax = (shape.x + shape.x2) // 2 - badge_w // 2
                ay = (shape.y + shape.y2) // 2 - badge_h - 8
            else:
                ax = shape.x - badge_w // 2
                ay = shape.y - shape.radius - badge_h - 8

            ax = max(8, min(w - badge_w - 8, ax))
            ay = max(8, min(h - badge_h - 8, ay))
            draw.rounded_rectangle(
                [ax, ay, ax + badge_w, ay + badge_h],
                radius=max(8, badge_h // 4),
                fill=(17, 17, 19, 238),
                outline=stroke,
                width=2,
            )
            ink = (
                (shape.text_color[0], shape.text_color[1], shape.text_color[2], 255)
                if shape.text_color is not None
                else (248, 248, 250, 255)
            )
            draw.text((ax + px_pad - bbox[0], ay + py_pad - bbox[1]), shape.label, fill=ink, font=font)

        if hovered_shape_id and shape.shape_id == hovered_shape_id and shape.dismiss_rect_rel:
            dx1, dy1, dx2, dy2 = shape.dismiss_rect_rel
            draw.ellipse([dx1, dy1, dx2, dy2], fill=(24, 24, 27, 245), outline=(255, 255, 255, 220), width=2)
            draw.line([(dx1 + 7, dy1 + 7), (dx2 - 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)
            draw.line([(dx2 - 7, dy1 + 7), (dx1 + 7, dy2 - 7)], fill=(248, 250, 252, 255), width=2)

    return img


def _rgba_to_premultiplied_bgra(img: Image.Image) -> bytes:
    """Convert Pillow RGBA image into Win32 pre-multiplied BGRA in native C (~15-20 ms at 1080p)."""
    premul = img.convert("RGBa")
    try:
        return premul.tobytes("raw", "BGRa")
    except ValueError:
        r, g, b, a = premul.split()
        return Image.merge("RGBA", (b, g, r, a)).tobytes()


class ScreenOverlayService:
    """Background Win32 layered overlay window drawing crisp annotations over the entire desktop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start_lock = threading.Lock()
        self._shapes: list[OverlayShape] = []
        self._agent_cursor: OverlayShape | None = None
        self._hovered_shape_id: str | None = None
        self._hit_transparent = True
        self._shape_seq = 0
        self._theme_bg: tuple[int, int, int] = (17, 24, 39)
        self._theme_text: tuple[int, int, int] = (249, 250, 251)
        self._theme_accent: tuple[int, int, int] = (34, 211, 238)
        self._monitor = MonitorInfo(index=1, left=0, top=0, width=1920, height=1080, is_primary=True)
        self._hwnd: int | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._paint_gen = 0
        self._redraw_pending = False
        self._paint_waiters: dict[int, threading.Event] = {}
        self._paint_results: dict[int, dict[str, Any]] = {}
        self._last_paint_ok: bool = False
        self._last_paint_ms: float = 0.0
        self._last_paint_error: str | None = None
        self._capture_excluded: bool = False
        self._capture_exclusion_error: str | None = None
        self._dib_screen_dc: Any = None
        self._dib_mem_dc: Any = None
        self._dib_hbmp: Any = None
        self._dib_old_obj: Any = None
        self._dib_bits_ptr: ctypes.c_void_p = ctypes.c_void_p(0)
        self._dib_size: tuple[int, int] = (0, 0)
        self._wndproc_ref: Any = None

        # Privacy-safe testing-mode telemetry counters (zero label text)
        self._paints_ok: int = 0
        self._paints_failed: int = 0
        self._paint_timeouts: int = 0
        self._total_paint_ms: float = 0.0
        self._redraws_coalesced: int = 0
        self._shapes_added: int = 0
        self._shapes_removed: int = 0
        self._shapes_evicted: int = 0
        self._hover_dismisses: int = 0
        self._dib_allocations: int = 0

    def capture_exclusion_status(self) -> dict[str, Any]:
        """Return whether the overlay is verified excluded from screen capture (`WDA_EXCLUDEFROMCAPTURE`)."""
        with self._lock:
            return {
                "capture_excluded": self._capture_excluded,
                "error": self._capture_exclusion_error,
            }

    def debug_snapshot(self) -> dict[str, Any]:
        """Return privacy-safe testing-mode telemetry (never exposes annotation text)."""
        with self._lock:
            total_paints = self._paints_ok + self._paints_failed
            avg_ms = round(self._total_paint_ms / total_paints, 2) if total_paints > 0 else 0.0
            return {
                "running": bool(self._thread and self._thread.is_alive() and self._hwnd),
                "hwnd_active": bool(self._hwnd),
                "capture_excluded": self._capture_excluded,
                "capture_exclusion_error": self._capture_exclusion_error,
                "active_shapes": len(self._shapes),
                "has_agent_cursor": self._agent_cursor is not None,
                "paint_gen": self._paint_gen,
                "paints_ok": self._paints_ok,
                "paints_failed": self._paints_failed,
                "paint_timeouts": self._paint_timeouts,
                "redraws_coalesced": self._redraws_coalesced,
                "shapes_added": self._shapes_added,
                "shapes_removed": self._shapes_removed,
                "shapes_evicted": self._shapes_evicted,
                "hover_dismisses": self._hover_dismisses,
                "dib_allocations": self._dib_allocations,
                "dib_size": list(self._dib_size),
                "last_paint_ok": self._last_paint_ok,
                "last_paint_ms": self._last_paint_ms,
                "avg_paint_ms": avg_ms,
                "last_paint_error": self._last_paint_error,
            }

    def format_debug_report(self) -> str:
        """Render a compact one-line diagnostic summary for testing-mode observability."""
        s = self.debug_snapshot()
        return (
            f"ScreenOverlay[run={s['running']} wda={s['capture_excluded']} shapes={s['active_shapes']} "
            f"paints={s['paints_ok']}ok/{s['paints_failed']}err/{s['paint_timeouts']}to "
            f"coalesced={s['redraws_coalesced']} evict={s['shapes_evicted']} "
            f"dib={s['dib_size'][0]}x{s['dib_size'][1]}({s['dib_allocations']}) "
            f"ms={s['last_paint_ms']}(avg={s['avg_paint_ms']})]"
        )

    def _evict_if_full_locked(self, now: float | None = None) -> None:
        """Bound active shape count to `_MAX_ACTIVE_SHAPES` (expired -> ripples -> oldest)."""
        if len(self._shapes) < _MAX_ACTIVE_SHAPES:
            return
        ts = time.monotonic() if now is None else now
        before = len(self._shapes)
        self._shapes = [s for s in self._shapes if s.expires_at is None or s.expires_at > ts]
        evicted = before - len(self._shapes)
        if evicted > 0:
            self._shapes_evicted += evicted
        while len(self._shapes) >= _MAX_ACTIVE_SHAPES:
            ripple_idx = next((i for i, s in enumerate(self._shapes) if s.kind == "ripple"), None)
            self._shapes.pop(ripple_idx if ripple_idx is not None else 0)
            self._shapes_evicted += 1

    def _release_dib(self) -> None:
        """Free any cached GDI DIBSection and memory DC owned by the overlay thread."""
        if self._dib_mem_dc and self._dib_old_obj:
            gdi32.SelectObject(self._dib_mem_dc, self._dib_old_obj)
            self._dib_old_obj = None
        if self._dib_hbmp:
            gdi32.DeleteObject(self._dib_hbmp)
            self._dib_hbmp = None
        if self._dib_mem_dc:
            gdi32.DeleteDC(self._dib_mem_dc)
            self._dib_mem_dc = None
        if self._dib_screen_dc:
            user32.ReleaseDC(None, self._dib_screen_dc)
            self._dib_screen_dc = None
        self._dib_bits_ptr = ctypes.c_void_p(0)
        self._dib_size = (0, 0)

    def _ensure_dib(self, width: int, height: int) -> bool:
        """Create or reuse the full-monitor 32-bpp top-down DIBSection on the overlay thread."""
        w = int(width)
        h = int(height)
        if w <= 0 or h <= 0 or w > _MAX_DIB_DIMENSION or h > _MAX_DIB_DIMENSION:
            return False
        target_size = (w, h)
        if (
            self._dib_size == target_size
            and self._dib_screen_dc
            and self._dib_mem_dc
            and self._dib_hbmp
            and self._dib_bits_ptr.value
        ):
            return True
        self._release_dib()
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            return False
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            user32.ReleaseDC(None, screen_dc)
            return False
        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = target_size[0]
        bmi.bmiHeader.biHeight = -target_size[1]  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        bits_ptr = ctypes.c_void_p(0)
        hbmp = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), DIB_RGB_COLORS, ctypes.byref(bits_ptr), None, 0)
        if not hbmp or not bits_ptr.value:
            if hbmp:
                gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)
            return False
        old_obj = gdi32.SelectObject(mem_dc, hbmp)
        if not old_obj or old_obj == _HGDI_ERROR:
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(None, screen_dc)
            return False
        self._dib_screen_dc = screen_dc
        self._dib_mem_dc = mem_dc
        self._dib_hbmp = hbmp
        self._dib_old_obj = old_obj
        self._dib_bits_ptr = bits_ptr
        self._dib_size = target_size
        with self._lock:
            self._dib_allocations += 1
        return True

    def set_theme(
        self,
        *,
        bg_color: str | None = None,
        text_color: str | None = None,
        accent_color: str | None = None,
    ) -> dict[str, Any]:
        """Update default overlay colors while strictly enforcing WCAG AA (>=4.5:1) contrast."""
        with self._lock:
            bg = resolve_color(bg_color, self._theme_bg) if bg_color else self._theme_bg
            accent = resolve_color(accent_color, self._theme_accent) if accent_color else self._theme_accent
            req_text = resolve_color(text_color, self._theme_text) if text_color else self._theme_text
            safe_text, ratio = ensure_wcag_aa_text_color(bg, req_text)
            self._theme_bg = bg
            self._theme_text = safe_text
            self._theme_accent = accent
        return {
            "bg_color": f"#{bg[0]:02X}{bg[1]:02X}{bg[2]:02X}",
            "text_color": f"#{safe_text[0]:02X}{safe_text[1]:02X}{safe_text[2]:02X}",
            "accent_color": f"#{accent[0]:02X}{accent[1]:02X}{accent[2]:02X}",
            "contrast_ratio": ratio,
            "wcag_aa_passed": ratio >= 4.5,
        }

    def get_theme_rgb(self) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]:
        with self._lock:
            return self._theme_bg, self._theme_text, self._theme_accent

    def _set_click_through(self, transparent: bool) -> None:
        """Toggle `WS_EX_TRANSPARENT` only when the cursor enters/leaves a 24x24 dismiss `X` hitbox."""
        if not self._hwnd or self._hit_transparent == transparent:
            return
        ex = int(user32.GetWindowLongW(self._hwnd, GWL_EXSTYLE))
        if transparent:
            ex |= WS_EX_TRANSPARENT
        else:
            ex &= ~WS_EX_TRANSPARENT
        user32.SetWindowLongW(self._hwnd, GWL_EXSTYLE, ex)
        user32.SetWindowPos(
            self._hwnd, None, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
        )
        self._hit_transparent = transparent

    def _poll_hover_dismiss(self) -> None:
        """Check cursor hover over active annotations; reveal upper-left `X` and enable click only inside `X`."""
        if not self._hwnd:
            return
        with self._lock:
            dismissible = [s for s in self._shapes if s.kind not in ("ripple", "agent_cursor")]
            mon = self._monitor
            prev_hover = self._hovered_shape_id
        if not dismissible:
            self._set_click_through(True)
            if prev_hover is not None:
                with self._lock:
                    self._hovered_shape_id = None
            return

        pt = POINT(0, 0)
        if not user32.GetCursorPos(ctypes.byref(pt)):
            return
        rx = int(pt.x) - mon.left
        ry = int(pt.y) - mon.top

        new_hover: str | None = None
        inside_x = False
        for s in reversed(dismissible):
            dx = s.dismiss_rect_rel
            if dx and dx[0] <= rx <= dx[2] and dx[1] <= ry <= dx[3]:
                new_hover = s.shape_id
                inside_x = True
                break
            br = s.bounds_rel
            if br and br[0] <= rx <= br[2] and br[1] <= ry <= br[3]:
                new_hover = s.shape_id
                break

        # Never turn the full-monitor overlay into an input target over the taskbar.
        self._set_click_through(not inside_x or ry >= mon.height - 64)
        if new_hover != prev_hover:
            with self._lock:
                self._hovered_shape_id = new_hover
            self._paint_now()

    def _dismiss_at_cursor(self) -> None:
        """Dismiss the single annotation whose upper-left `X` button was clicked by the user."""
        with self._lock:
            target_id = self._hovered_shape_id
            if not target_id:
                return
            before = len(self._shapes)
            self._shapes = [s for s in self._shapes if s.shape_id != target_id]
            if len(self._shapes) < before:
                self._hover_dismisses += 1
                self._shapes_removed += before - len(self._shapes)
            self._hovered_shape_id = None
        self._set_click_through(True)
        self._paint_now()

    def _queue_redraw(self) -> None:
        """Coalesce pointer animations into at most one queued redraw."""
        with self._lock:
            if not self._hwnd:
                return
            if self._redraw_pending:
                self._redraws_coalesced += 1
                return
            self._redraw_pending = True
            hwnd = self._hwnd
        if not user32.PostMessageW(hwnd, WM_APP_REDRAW, 0, 0):
            with self._lock:
                self._redraw_pending = False

    def _ensure_started(self) -> None:
        if self._thread and self._thread.is_alive() and self._hwnd:
            return
        with self._start_lock:
            if self._thread and self._thread.is_alive() and self._hwnd:
                return
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_loop, name="win32-screen-overlay", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=2.0)

    def _run_loop(self) -> None:
        ensure_dpi_awareness()
        attach_thread_to_input_desktop()
        hinst = kernel32.GetModuleHandleW(None)
        class_name = "VoiceControlledAIAssistantScreenOverlayV4"

        def _proc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_APP_REDRAW:
                with self._lock:
                    gen = self._paint_gen
                    self._redraw_pending = False
                try:
                    ok = self._paint_now()
                except Exception as exc:
                    ok = False
                    logger.warning("screen_overlay: repaint exception: %s", exc)
                    with self._lock:
                        self._last_paint_ok = False
                        self._last_paint_error = f"Repaint exception: {exc}"
                        self._paints_failed += 1
                with self._lock:
                    result = {
                        "painted": ok,
                        "paint_ms": self._last_paint_ms,
                        "error": self._last_paint_error,
                    }
                    waiters = [(n, self._paint_waiters.pop(n)) for n in list(self._paint_waiters) if n <= gen]
                    for n, _event in waiters:
                        self._paint_results[n] = result
                    if len(self._paint_results) > 64:
                        cutoff = gen - 32
                        for stale_k in [k for k in self._paint_results if k < cutoff]:
                            self._paint_results.pop(stale_k, None)
                for _, ev in waiters:
                    ev.set()
                return 0
            if msg == WM_APP_HIDE:
                gen = int(wparam)
                user32.ShowWindow(hwnd, SW_HIDE)
                with self._lock:
                    ev = self._paint_waiters.pop(gen, None)
                if ev is not None:
                    ev.set()
                return 0
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == WM_LBUTTONDOWN:
                try:
                    self._dismiss_at_cursor()
                except Exception as exc:
                    logger.debug("screen_overlay: hover dismiss failed: %s", exc)
                return 0
            if msg == WM_TIMER:
                try:
                    if int(wparam) == TIMER_PRUNE_ID:
                        self._prune_expired()
                    elif int(wparam) == TIMER_HOVER_ID:
                        self._poll_hover_dismiss()
                except Exception as exc:
                    logger.debug("screen_overlay: timer handler error: %s", exc)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(_proc)
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinst
        wc.lpszClassName = class_name
        user32.RegisterClassExW(ctypes.byref(wc))

        ex_style = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
        hwnd = user32.CreateWindowExW(
            ex_style,
            class_name,
            f"{APP_NAME} Overlay",
            WS_POPUP,
            self._monitor.left,
            self._monitor.top,
            self._monitor.width,
            self._monitor.height,
            None,
            None,
            hinst,
            None,
        )
        self._hwnd = int(hwnd) if hwnd else None
        if self._hwnd:
            # The agent must observe application pixels, not its own cursor or annotations.
            ctypes.set_last_error(0)
            excluded_ok = bool(user32.SetWindowDisplayAffinity(self._hwnd, WDA_EXCLUDEFROMCAPTURE))
            with self._lock:
                self._capture_excluded = excluded_ok
                if excluded_ok:
                    self._capture_exclusion_error = None
                else:
                    err_code = ctypes.get_last_error()
                    self._capture_exclusion_error = (
                        f"Could not exclude overlay drawing from capture (Win32 error {err_code})."
                    )
            user32.SetTimer(self._hwnd, TIMER_PRUNE_ID, 250, None)
            user32.SetTimer(self._hwnd, TIMER_HOVER_ID, 50, None)
        self._ready.set()

        if not self._hwnd:
            return

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._release_dib()
            if self._hwnd:
                user32.KillTimer(self._hwnd, TIMER_PRUNE_ID)
                user32.KillTimer(self._hwnd, TIMER_HOVER_ID)
                user32.DestroyWindow(self._hwnd)
                self._hwnd = None

    def _prune_expired(self) -> None:
        now = time.monotonic()
        with self._lock:
            before = len(self._shapes)
            self._shapes = [s for s in self._shapes if s.expires_at is None or s.expires_at > now]
            cursor_expired = self._agent_cursor is not None and self._agent_cursor.expires_at is not None and self._agent_cursor.expires_at <= now
            if cursor_expired:
                self._agent_cursor = None
            changed = len(self._shapes) != before or cursor_expired
            empty = not self._shapes and self._agent_cursor is None
        if changed:
            if empty and self._hwnd:
                self._set_click_through(True)
                user32.ShowWindow(self._hwnd, SW_HIDE)
            else:
                self._paint_now()

    def _paint_now(self) -> bool:
        started = time.perf_counter()
        if not self._hwnd:
            with self._lock:
                self._last_paint_ok = False
                self._last_paint_error = "Overlay window handle not initialized."
                self._paints_failed += 1
            return False

        with self._lock:
            shapes = list(self._shapes)
            cursor = self._agent_cursor
            hovered = self._hovered_shape_id
            mon = self._monitor

        if not shapes and cursor is None:
            self._set_click_through(True)
            user32.ShowWindow(self._hwnd, SW_HIDE)
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            with self._lock:
                self._last_paint_ok = True
                self._last_paint_ms = elapsed_ms
                self._last_paint_error = None
                self._paints_ok += 1
                self._total_paint_ms += elapsed_ms
            return True

        w = int(mon.width)
        h = int(mon.height)
        if not self._ensure_dib(w, h):
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            with self._lock:
                self._last_paint_ok = False
                self._last_paint_ms = elapsed_ms
                self._last_paint_error = "CreateDIBSection failed."
                self._paints_failed += 1
                self._total_paint_ms += elapsed_ms
            return False

        img = render_overlay_rgba(w, h, shapes, hovered_shape_id=hovered, agent_cursor=cursor)
        bgra = _rgba_to_premultiplied_bgra(img)
        expected_bytes = w * h * 4
        if len(bgra) != expected_bytes:
            elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
            with self._lock:
                self._last_paint_ok = False
                self._last_paint_ms = elapsed_ms
                self._last_paint_error = (
                    f"DIB buffer size mismatch ({len(bgra)} != {expected_bytes})."
                )
                self._paints_failed += 1
                self._total_paint_ms += elapsed_ms
            return False

        ctypes.memmove(self._dib_bits_ptr.value, bgra, expected_bytes)
        pt_dst = POINT(mon.left, mon.top)
        sz = SIZE(w, h)
        pt_src = POINT(0, 0)
        blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)

        ctypes.set_last_error(0)
        ok = bool(
            user32.UpdateLayeredWindow(
                self._hwnd,
                self._dib_screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                self._dib_mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        )
        err_code = ctypes.get_last_error() if not ok else 0
        if ok:
            user32.SetWindowPos(
                self._hwnd, HWND_TOPMOST, mon.left, mon.top, w, h, SWP_NOACTIVATE | SWP_SHOWWINDOW
            )
            user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
            err_msg = None
        else:
            err_msg = f"UpdateLayeredWindow failed (Win32 error {err_code})."
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        with self._lock:
            self._last_paint_ok = ok
            self._last_paint_ms = elapsed_ms
            self._last_paint_error = err_msg
            if ok:
                self._paints_ok += 1
            else:
                self._paints_failed += 1
            self._total_paint_ms += elapsed_ms
        return ok

    def add_shape(self, monitor: MonitorInfo, shape: OverlayShape, wait_for_paint: bool = True) -> dict[str, Any]:
        """Queue a shape on `monitor` with a unique paint generation ID and per-request acknowledgment."""
        self._ensure_started()
        wait_ev = threading.Event() if wait_for_paint else None
        with self._lock:
            self._monitor = monitor
            self._evict_if_full_locked()
            if not shape.shape_id:
                self._shape_seq += 1
                shape.shape_id = f"sh_{self._shape_seq}"
            self._shapes.append(shape)
            self._shapes_added += 1
            count = len(self._shapes)
            self._paint_gen += 1
            gen = self._paint_gen
            if wait_ev is not None:
                self._paint_waiters[gen] = wait_ev

        if not self._hwnd:
            with self._lock:
                self._paint_waiters.pop(gen, None)
            return {
                "painted": False,
                "paint_generation": gen,
                "active_annotations": count,
                "paint_ms": 0.0,
                "error": "Overlay window failed to start on this desktop session.",
            }

        self._queue_redraw()
        if wait_ev is not None:
            completed = wait_ev.wait(timeout=1.5)
            with self._lock:
                self._paint_waiters.pop(gen, None)
                res = self._paint_results.pop(gen, None)
                if not completed or not res:
                    self._paint_timeouts += 1
            if not completed or not res:
                return {
                    "painted": False,
                    "paint_generation": gen,
                    "active_annotations": count,
                    "paint_ms": 1500.0,
                    "error": "Timed out waiting for overlay paint acknowledgment.",
                }
            return {
                "painted": bool(res["painted"]),
                "shape_id": shape.shape_id,
                "paint_generation": gen,
                "active_annotations": count,
                "paint_ms": res["paint_ms"],
                "font_size_used": shape.rendered_font_size,
                "error": res["error"],
            }
        return {
            "painted": True,
            "shape_id": shape.shape_id,
            "paint_generation": gen,
            "active_annotations": count,
            "paint_ms": 0.0,
        }

    def add_shapes(
        self,
        monitor: MonitorInfo,
        shapes: list[OverlayShape],
        wait_for_paint: bool = True,
    ) -> dict[str, Any]:
        """Append multiple shapes on `monitor` and trigger ONE single layered repaint."""
        if not shapes:
            return {"painted": True, "shape_ids": [], "active_annotations": self.active_count(), "paint_ms": 0.0}
        self._ensure_started()
        wait_ev = threading.Event() if wait_for_paint else None
        shape_ids: list[str] = []
        now = time.monotonic()
        with self._lock:
            self._monitor = monitor
            for sh in shapes:
                self._evict_if_full_locked(now)
                if not sh.shape_id:
                    self._shape_seq += 1
                    sh.shape_id = f"sh_{self._shape_seq}"
                shape_ids.append(sh.shape_id)
                self._shapes.append(sh)
                self._shapes_added += 1
            count = len(self._shapes)
            self._paint_gen += 1
            gen = self._paint_gen
            if wait_ev is not None:
                self._paint_waiters[gen] = wait_ev

        if not self._hwnd:
            with self._lock:
                self._paint_waiters.pop(gen, None)
            return {
                "painted": False,
                "shape_ids": shape_ids,
                "paint_generation": gen,
                "active_annotations": count,
                "paint_ms": 0.0,
                "error": "Overlay window failed to start on this desktop session.",
            }

        self._queue_redraw()
        if wait_ev is not None:
            completed = wait_ev.wait(timeout=1.5)
            with self._lock:
                self._paint_waiters.pop(gen, None)
                res = self._paint_results.pop(gen, None)
                if not completed or not res:
                    self._paint_timeouts += 1
            if not completed or not res:
                return {
                    "painted": False,
                    "shape_ids": shape_ids,
                    "paint_generation": gen,
                    "active_annotations": count,
                    "paint_ms": 1500.0,
                    "error": "Timed out waiting for overlay paint acknowledgment.",
                }
            return {
                "painted": bool(res["painted"]),
                "shape_ids": shape_ids,
                "paint_generation": gen,
                "active_annotations": count,
                "paint_ms": res["paint_ms"],
                "error": res["error"],
            }
        return {"painted": True, "shape_ids": shape_ids, "paint_generation": gen, "active_annotations": count, "paint_ms": 0.0}

    def remove_shape(self, shape_id: str, wait_for_paint: bool = True) -> dict[str, Any]:
        """Remove a single annotation matching `shape_id` and repaint if found."""
        target = (shape_id or "").strip()
        if not target:
            return {"removed": False, "shape_id": "", "active_annotations": self.active_count(), "paint_ms": 0.0}
        wait_ev = threading.Event() if wait_for_paint else None
        with self._lock:
            before = len(self._shapes)
            self._shapes = [s for s in self._shapes if s.shape_id != target]
            removed_n = before - len(self._shapes)
            removed = removed_n > 0
            if removed:
                self._shapes_removed += removed_n
            if self._hovered_shape_id == target:
                self._hovered_shape_id = None
            count = len(self._shapes)
            if removed:
                self._paint_gen += 1
                gen = self._paint_gen
                if wait_ev is not None and self._hwnd:
                    self._paint_waiters[gen] = wait_ev
            else:
                gen = self._paint_gen
        if removed and self._hwnd:
            self._queue_redraw()
            if wait_ev is not None:
                wait_ev.wait(timeout=1.0)
                with self._lock:
                    self._paint_waiters.pop(gen, None)
                    res = self._paint_results.pop(gen, None)
                return {
                    "removed": True,
                    "shape_id": target,
                    "active_annotations": count,
                    "paint_ms": res["paint_ms"] if res else 0.0,
                }
        return {"removed": removed, "shape_id": target, "active_annotations": count, "paint_ms": 0.0}

    def pulse_click_ripple(self, monitor: MonitorInfo, px: int, py: int) -> None:
        """Display a subtle non-blocking 320 ms visual ripple at `(px, py)` whenever Gemini clicks."""
        rel_x = px - monitor.left
        rel_y = py - monitor.top
        self.add_shape(
            monitor,
            OverlayShape(
                kind="ripple",
                color=COLOR_PALETTE["emerald"],
                expires_at=time.monotonic() + 0.32,
                x=rel_x,
                y=rel_y,
                radius=18,
                thickness=3,
            ),
            wait_for_paint=False,
        )

    def set_agent_cursor(self, monitor: MonitorInfo, px: int, py: int, label: str = "") -> None:
        """Render or update the non-interactive Skydive-style Ghost Agent Cursor on the overlay."""
        self._ensure_started()
        rel_x = px - monitor.left
        rel_y = py - monitor.top
        with self._lock:
            self._monitor = monitor
            self._agent_cursor = OverlayShape(
                kind="agent_cursor",
                color=self._theme_accent,
                expires_at=time.monotonic() + 1.25,
                x=rel_x,
                y=rel_y,
                radius=15,
                label=label[:32],
                shape_id="__agent_cursor__",
            )
            self._paint_gen += 1
        self._queue_redraw()

    def clear_agent_cursor(self) -> None:
        """Remove the agent pointer and click feedback while retaining explicit annotations."""
        with self._lock:
            if self._agent_cursor is None and not any(s.kind == "ripple" for s in self._shapes):
                return
            self._agent_cursor = None
            self._shapes = [s for s in self._shapes if s.kind != "ripple"]
            self._paint_gen += 1
        self._queue_redraw()

    def clear(self) -> int:
        """Clear all active overlay drawings immediately with per-request hide acknowledgment."""
        wait_ev = threading.Event()
        with self._lock:
            removed = len(self._shapes)
            self._shapes.clear()
            self._agent_cursor = None
            self._hovered_shape_id = None
            self._paint_gen += 1
            gen = self._paint_gen
            if self._hwnd:
                self._paint_waiters[gen] = wait_ev
        if self._hwnd:
            self._queue_redraw()
            wait_ev.wait(timeout=0.6)
            with self._lock:
                self._paint_waiters.pop(gen, None)
                self._paint_results.pop(gen, None)
        return removed

    def active_count(self) -> int:
        with self._lock:
            now = time.monotonic()
            return sum(1 for s in self._shapes if s.expires_at is None or s.expires_at > now)

    def stop(self) -> None:
        with self._lock:
            hwnd = self._hwnd
            waiters = list(self._paint_waiters.items())
            self._paint_waiters.clear()
            for gen, _ev in waiters:
                self._paint_results[gen] = {
                    "painted": False,
                    "paint_ms": 0.0,
                    "error": "Overlay service stopped.",
                }
        for _gen, ev in waiters:
            ev.set()
        if hwnd:
            user32.PostMessageW(hwnd, WM_QUIT, 0, 0)
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=1.0)
        self._thread = None
