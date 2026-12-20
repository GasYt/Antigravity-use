"""AGYUse 极简 Antigravity 四色极光柔雾边界与深空黑曜石毛玻璃顶部 HUD（Pillow 32-bit Premultiplied BGRA + UpdateLayeredWindow）。

特性：
- 极简轻盈的 Google Antigravity 四色极光柔雾（约 75~95px 自适应宽度）：
  左上 Google 蓝 (#4285F4) → 右上星云紫 (#8B5CF6) → 右下暖金琥珀 (#F59E0B) → 左下翡翠青绿 (#34A853) 平滑闭合流转，
  贴边峰值透明度约 84/255（~33%），向屏幕内侧按平滑高斯×线性曲线衰减至 alpha = 0，四角 C1 连续无接缝；
- 顶部居中深空黑曜石毛玻璃 HUD（高度 ~34px，圆角 11px）：
  Antigravity IDE 同款深空黑曜石渐变底（#11131A → #1A1D27，alpha ≈ 212）+ 1.5px 四色极光渐变细描边
  + 外围极淡多彩极光微晕 + 左侧红/黄/绿三色精致小圆点 + 纯白精简文字（默认 `AGYUse 正在控制 · Esc 退出`）；
- 常驻单 Win32 UI 线程 + 空闲 `SW_HIDE` 隐藏复用，消除销毁竞态与冷启动阻塞；
- 支持多显示器与混合 DPI 跟随目标显示器；
- 全窗口通过 UpdateLayeredWindow(ULW_ALPHA, AC_SRC_ALPHA) 逐像素合成，默认启用 WDA_EXCLUDEFROMCAPTURE
  并校验返回值，支持 `suspend_for_capture()` / `resume_after_capture()` 兜底防截屏自污染。
"""

from __future__ import annotations

import ctypes
import functools
import math
import os
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from .dpi import MonitorInfo, Rect, enable_dpi_awareness, get_primary_monitor

DEFAULT_STATUS_TEXT = "AGYUse 正在控制 · Esc 退出"

# Win32 窗口样式与扩展样式
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HUD_EX_STYLE = (
    WS_EX_LAYERED
    | WS_EX_TRANSPARENT
    | WS_EX_TOPMOST
    | WS_EX_NOACTIVATE
    | WS_EX_TOOLWINDOW
)

# ShowWindow / SetWindowPos / UpdateLayeredWindow 常量
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
HWND_TOPMOST = ctypes.c_void_p(-1)
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_HIDEWINDOW = 0x0080
ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
DIB_RGB_COLORS = 0
BI_RGB = 0
WDA_EXCLUDEFROMCAPTURE = 0x00000011
PM_REMOVE = 0x0001

# Win32 消息常量
WM_ERASEBKGND = 0x0014
WM_MOUSEACTIVATE = 0x0021
WM_NCHITTEST = 0x0084
WM_TIMER = 0x0113
WM_QUIT = 0x0012
WM_APP = 0x8000
WM_APP_UPDATE_STATUS = WM_APP + 101
WM_APP_CLOSE = WM_APP + 102
WM_APP_HIDE = WM_APP + 103
WM_APP_SUSPEND = WM_APP + 104

MA_NOACTIVATE = 3
HTTRANSPARENT = -1

# Google Antigravity 四色极光柔雾视觉参数（极简克制）
DEFAULT_GLOW_PX = 84
DEFAULT_MAX_GLOW_ALPHA = 84  # 约 33%，落在 78~92 轻盈区间

_AGY_BLUE_RGB = (66, 133, 244)     # 左上 Google 蓝 #4285F4
_AGY_PURPLE_RGB = (139, 92, 246)   # 右上星云紫 #8B5CF6
_AGY_ROSE_RGB = (224, 96, 168)     # 右边过渡星云粉紫（融合 #EC4899）
_AGY_AMBER_RGB = (245, 158, 11)    # 右下暖金琥珀 #F59E0B
_AGY_GREEN_RGB = (52, 168, 83)     # 左下翡翠青绿 #34A853
_AGY_TEAL_RGB = (56, 156, 178)     # 左边过渡青绿

# 顶部深空黑曜石毛玻璃 HUD 视觉参数
_OBSIDIAN_TOP_RGB = (17, 19, 26)      # #11131A
_OBSIDIAN_BOTTOM_RGB = (26, 29, 39)   # #1A1D27
_OBSIDIAN_FILL_ALPHA = 212

_PRISM_STOPS_RGB = [
    (66, 133, 244),   # #4285F4 蓝
    (168, 85, 247),   # #A855F7 紫
    (251, 188, 5),    # #FBBC05 暖金
    (52, 168, 83),    # #34A853 翠绿
]
_PRISM_BORDER_ALPHA = 196
_PRISM_HALO_ALPHA = 68

_DOT_RED_RGBA = (234, 67, 53, 238)     # #EA4335
_DOT_YELLOW_RGBA = (251, 188, 5, 238)  # #FBBC05
_DOT_GREEN_RGBA = (52, 168, 83, 238)   # #34A853
_HUD_TEXT_RGBA = (248, 250, 252, 246)  # 纯白清晰文字

_TIMER_ID_IDLE = 1
_CLASS_BORDER = "AGYUseAmbientGlowWindow"
_CLASS_PILL = "AGYUseStatusCapsuleWindow"

LRESULT = ctypes.c_ssize_t
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
WNDPROC = _WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class _SIZE(ctypes.Structure):
    _fields_ = [
        ("cx", wintypes.LONG),
        ("cy", wintypes.LONG),
    ]


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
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


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _Win32API:
    """独立 Win32 ctypes 绑定，显式声明 64 位安全的 argtypes/restype。"""

    def __init__(self) -> None:
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        try:
            self.dwmapi: Any = ctypes.WinDLL("dwmapi", use_last_error=True)
        except Exception:
            self.dwmapi = None
        try:
            self.winmm: Any = ctypes.WinDLL("winmm", use_last_error=True)
        except Exception:
            self.winmm = None
        self._bind_signatures()

    def _bind_signatures(self) -> None:
        u = self.user32
        g = self.gdi32
        k = self.kernel32

        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HMODULE
        k.GetCurrentThreadId.argtypes = []
        k.GetCurrentThreadId.restype = wintypes.DWORD

        u.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
        u.RegisterClassExW.restype = wintypes.ATOM

        u.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            wintypes.LPVOID,
        ]
        u.CreateWindowExW.restype = wintypes.HWND

        u.DefWindowProcW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u.DefWindowProcW.restype = LRESULT

        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL

        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.DestroyWindow.restype = wintypes.BOOL

        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL

        u.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u.SetWindowPos.restype = wintypes.BOOL

        u.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(wintypes.POINT),
            ctypes.POINTER(_SIZE),
            wintypes.HDC,
            ctypes.POINTER(wintypes.POINT),
            wintypes.COLORREF,
            ctypes.POINTER(_BLENDFUNCTION),
            wintypes.DWORD,
        ]
        u.UpdateLayeredWindow.restype = wintypes.BOOL

        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC

        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int

        u.SetTimer.argtypes = [
            wintypes.HWND,
            ctypes.c_size_t,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        u.SetTimer.restype = ctypes.c_size_t

        u.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
        u.KillTimer.restype = wintypes.BOOL

        u.GetMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u.GetMessageW.restype = ctypes.c_int

        u.PeekMessageW.argtypes = [
            ctypes.POINTER(_MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u.PeekMessageW.restype = wintypes.BOOL

        u.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
        u.TranslateMessage.restype = wintypes.BOOL

        u.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
        u.DispatchMessageW.restype = LRESULT

        u.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u.PostMessageW.restype = wintypes.BOOL

        u.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u.PostThreadMessageW.restype = wintypes.BOOL

        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None

        try:
            u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
            u.SetWindowDisplayAffinity.restype = wintypes.BOOL
        except AttributeError:
            pass

        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC

        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL

        g.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(_BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        g.CreateDIBSection.restype = wintypes.HBITMAP

        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.SelectObject.restype = wintypes.HGDIOBJ

        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteObject.restype = wintypes.BOOL

        if self.dwmapi is not None:
            try:
                self.dwmapi.DwmFlush.argtypes = []
                self.dwmapi.DwmFlush.restype = ctypes.c_long
            except AttributeError:
                pass

        if self.winmm is not None:
            try:
                self.winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
                self.winmm.timeBeginPeriod.restype = wintypes.UINT
                self.winmm.timeEndPeriod.argtypes = [wintypes.UINT]
                self.winmm.timeEndPeriod.restype = wintypes.UINT
            except AttributeError:
                pass


_API_LOCK = threading.Lock()
_API_INSTANCE: _Win32API | None = None
_CLASSES_REGISTERED = False


def _get_api() -> _Win32API | None:
    global _API_INSTANCE
    if sys.platform != "win32":
        return None
    if _API_INSTANCE is not None:
        return _API_INSTANCE
    with _API_LOCK:
        if _API_INSTANCE is None:
            try:
                _API_INSTANCE = _Win32API()
            except Exception:
                return None
    return _API_INSTANCE


def compute_adaptive_glow_px(
    monitor_rect: Rect, scale: float = 1.0, base_glow_px: int = DEFAULT_GLOW_PX
) -> int:
    """结合屏幕短边与 DPI 计算克制轻盈的极光柔雾宽度（约 75~95px 自适应）。"""
    short_side = min(monitor_rect.width, monitor_rect.height)
    s = max(1.0, float(scale))
    ratio_px = round(short_side * 0.058)
    dpi_px = round(base_glow_px * min(1.35, s))
    target = round((ratio_px + dpi_px) / 2)
    low = round(75 * min(1.2, s))
    high = round(95 * min(1.25, s))
    return max(low, min(high, short_side // 5, target))


def compute_border_rects(
    monitor_rect: Rect, border_px: int = DEFAULT_GLOW_PX
) -> dict[str, tuple[int, int, int, int]]:
    """计算目标屏四周 4 条无重叠柔雾内发光层的 (x, y, width, height) 物理像素坐标。"""
    t = max(4, min(int(border_px), monitor_rect.width // 2, monitor_rect.height // 2))
    inner_h = max(0, monitor_rect.height - 2 * t)
    return {
        "top": (monitor_rect.left, monitor_rect.top, monitor_rect.width, t),
        "bottom": (monitor_rect.left, monitor_rect.bottom - t, monitor_rect.width, t),
        "left": (monitor_rect.left, monitor_rect.top + t, t, inner_h),
        "right": (monitor_rect.right - t, monitor_rect.top + t, t, inner_h),
    }


def compute_pill_rect(
    monitor_rect: Rect,
    pill_width: int,
    pill_height: int,
    top_margin: int = 12,
    halo_pad: int = 0,
) -> tuple[int, int, int, int]:
    """计算目标屏顶部正中深空毛玻璃 HUD 窗口的 (x, y, width, height) 物理像素坐标。"""
    max_w = max(120, monitor_rect.width - 32)
    w = max(120, min(int(pill_width), max_w))
    h = max(24, int(pill_height))
    x = monitor_rect.left + (monitor_rect.width - w) // 2
    y = monitor_rect.top + max(0, int(top_margin) - max(0, int(halo_pad)))
    return (x, y, w, h)


def _glow_falloff(u: float) -> float:
    """归一化平滑高斯×线性羽化曲线：u=0 取 1.0，u=1 严格为 0.0。"""
    if u <= 0.0:
        return 1.0
    if u >= 1.0:
        return 0.0
    return math.exp(-3.5 * u * u) * (1.0 - u)


def _glow_alpha_at(u: float, max_alpha: int) -> int:
    val = max(0, min(255, int(max_alpha))) * _glow_falloff(u)
    return max(0, min(255, int(round(val))))


def build_glow_strip_image(
    edge: str,
    width: int,
    height: int,
    max_alpha: int = DEFAULT_MAX_GLOW_ALPHA,
) -> Image.Image:
    """生成 Google Antigravity 四色极光柔雾内发光层 RGBA 纹理（四角色彩无缝闭合、内侧衰减至 alpha=0）。"""
    w = max(1, int(width))
    h = max(1, int(height))
    clamped_max = max(0, min(255, int(max_alpha)))

    if edge == "top":
        grad_seed = Image.new("RGB", (3, 1))
        grad_seed.putdata([_AGY_BLUE_RGB, (104, 112, 245), _AGY_PURPLE_RGB])
        rgb_img = grad_seed.resize((w, h), Image.Resampling.BILINEAR)
    elif edge == "right":
        grad_seed = Image.new("RGB", (1, 3))
        grad_seed.putdata([_AGY_PURPLE_RGB, _AGY_ROSE_RGB, _AGY_AMBER_RGB])
        rgb_img = grad_seed.resize((w, h), Image.Resampling.BILINEAR)
    elif edge == "bottom":
        grad_seed = Image.new("RGB", (3, 1))
        grad_seed.putdata([_AGY_GREEN_RGB, (148, 163, 47), _AGY_AMBER_RGB])
        rgb_img = grad_seed.resize((w, h), Image.Resampling.BILINEAR)
    else:  # left
        grad_seed = Image.new("RGB", (1, 3))
        grad_seed.putdata([_AGY_BLUE_RGB, _AGY_TEAL_RGB, _AGY_GREEN_RGB])
        rgb_img = grad_seed.resize((w, h), Image.Resampling.BILINEAR)

    if edge in ("top", "bottom"):
        denom = max(1, h - 1)
        col_f = [_glow_falloff((y if edge == "top" else (h - 1 - y)) / denom) for y in range(h)]
        col_alphas = [max(0, min(255, int(round(clamped_max * f)))) for f in col_f]
        a_strip = Image.new("L", (1, h))
        a_strip.putdata(col_alphas)
        alpha_img = a_strip.resize((w, h), Image.Resampling.NEAREST)

        corner = min(h, w // 2)
        if corner > 1:
            sample_n = min(corner, 48)
            s_denom = max(1, sample_n - 1)
            f_lut = [_glow_falloff(i / s_denom) for i in range(sample_n)]
            tl_patch = Image.new("L", (sample_n, sample_n))
            tl_data = [
                max(
                    0,
                    min(
                        255,
                        int(round(clamped_max * (1.0 - (1.0 - f_lut[x]) * (1.0 - f_lut[y])))),
                    ),
                )
                for y in range(sample_n)
                for x in range(sample_n)
            ]
            tl_patch.putdata(tl_data)
            if sample_n != corner:
                tl_patch = tl_patch.resize((corner, corner), Image.Resampling.BILINEAR)

            if edge == "bottom":
                tl_patch = tl_patch.transpose(Image.Transpose.FLIP_TOP_BOTTOM)

            tr_patch = tl_patch.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
            alpha_img.paste(tl_patch, (0, 0))
            alpha_img.paste(tr_patch, (w - corner, 0))
    else:
        denom = max(1, w - 1)
        row_alphas = [
            _glow_alpha_at((x if edge == "left" else (w - 1 - x)) / denom, clamped_max)
            for x in range(w)
        ]
        a_strip = Image.new("L", (w, 1))
        a_strip.putdata(row_alphas)
        alpha_img = a_strip.resize((w, h), Image.Resampling.NEAREST)

    r, g, b = rgb_img.split()
    return Image.merge("RGBA", (r, g, b, alpha_img))


@functools.lru_cache(maxsize=32)
def _load_ui_font(pixel_size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """加载并缓存清晰中文字体（按平台优先加载 macOS PingFang / Windows YaHei UI，回退默认字体）。"""
    candidates: list[tuple[str, int]] = []
    if sys.platform == "darwin":
        candidates.extend(
            [
                ("/System/Library/Fonts/PingFang.ttc", 0),
                ("/System/Library/Fonts/Hiragino Sans GB.ttc", 0),
                ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
                ("/System/Library/Fonts/Supplemental/Arial Unicode.ttf", 0),
                ("/Library/Fonts/Arial Unicode.ttf", 0),
            ]
        )
    else:
        windir = os.environ.get("WINDIR", r"C:\Windows")
        fonts_dir = os.path.join(windir, "Fonts")
        candidates.extend(
            [
                (os.path.join(fonts_dir, "msyh.ttc"), 1),     # Microsoft YaHei UI Regular
                (os.path.join(fonts_dir, "msyh.ttc"), 0),     # Microsoft YaHei Regular
                (os.path.join(fonts_dir, "segoeui.ttf"), 0),  # Segoe UI
                (os.path.join(fonts_dir, "simhei.ttf"), 0),
            ]
        )
    for path, idx in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=max(10, int(pixel_size)), index=idx)
            except Exception:
                continue
    return ImageFont.load_default()


def build_pill_image(
    text: str,
    scale: float = 1.0,
    max_width: int = 960,
) -> Image.Image:
    """使用 Pillow 2x 超采样渲染深空黑曜石毛玻璃 + Antigravity 四色极光细描边顶部 HUD。"""
    s = max(1.0, float(scale))
    ss = 2  # 2x 超采样抗锯齿

    halo_pad = max(9, round(10 * s))
    box_h = max(34, round(34 * s))
    corner_r = max(10, round(11 * s))
    pad_x = round(14 * s)

    dot_d = round(6 * s)
    dot_step = round(5 * s)
    dots_w = dot_d * 3 + dot_step * 2
    dots_gap = round(10 * s)

    font = _load_ui_font(round(12.8 * s * ss))
    probe_img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    probe = ImageDraw.Draw(probe_img)

    display_text = str(text or DEFAULT_STATUS_TEXT)
    bbox = probe.textbbox((0, 0), display_text, font=font)
    text_w_2x = max(0, bbox[2] - bbox[0])

    max_box_w = max(180, int(max_width) - halo_pad * 2)
    avail_text_w_1x = max(80, max_box_w - pad_x * 2 - dots_w - dots_gap - 4)
    if text_w_2x > avail_text_w_1x * ss and len(display_text) > 4:
        trimmed = display_text
        while len(trimmed) > 4:
            trimmed = trimmed[:-1]
            cand = trimmed + "…"
            cb = probe.textbbox((0, 0), cand, font=font)
            if (cb[2] - cb[0]) <= avail_text_w_1x * ss:
                display_text = cand
                bbox = cb
                text_w_2x = max(0, cb[2] - cb[0])
                break
    try:
        probe_img.close()
    except Exception:
        pass

    text_w_1x = math.ceil(text_w_2x / ss)
    box_w = min(max_box_w, max(round(200 * s), pad_x * 2 + dots_w + dots_gap + text_w_1x + 4))

    total_w = box_w + halo_pad * 2
    total_h = box_h + halo_pad * 2
    w2 = total_w * ss
    h2 = total_h * ss

    x0 = halo_pad * ss
    y0 = halo_pad * ss
    x1 = (halo_pad + box_w) * ss - 1
    y1 = (halo_pad + box_h) * ss - 1
    r2 = corner_r * ss

    prism_seed = Image.new("RGB", (len(_PRISM_STOPS_RGB), 1))
    prism_seed.putdata(_PRISM_STOPS_RGB)
    prism_rgb = prism_seed.resize((w2, h2), Image.Resampling.BILINEAR)
    pr, pg, pb = prism_rgb.split()

    halo_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(halo_mask).rounded_rectangle(
        [x0 - ss, y0 - ss, x1 + ss, y1 + ss],
        radius=r2 + ss,
        fill=_PRISM_HALO_ALPHA,
    )
    halo_mask = halo_mask.filter(ImageFilter.GaussianBlur(radius=round(4.5 * s * ss)))
    halo_layer = Image.merge("RGBA", (pr, pg, pb, halo_mask))

    obs_seed = Image.new("RGB", (1, 2))
    obs_seed.putdata([_OBSIDIAN_TOP_RGB, _OBSIDIAN_BOTTOM_RGB])
    obs_rgb = obs_seed.resize((w2, h2), Image.Resampling.BILINEAR)
    or_, og, ob = obs_rgb.split()

    obs_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(obs_mask).rounded_rectangle(
        [x0, y0, x1, y1], radius=r2, fill=_OBSIDIAN_FILL_ALPHA
    )
    obsidian_layer = Image.merge("RGBA", (or_, og, ob, obs_mask))
    canvas = Image.alpha_composite(halo_layer, obsidian_layer)

    stroke_w = max(2, round(1.5 * s * ss))
    border_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(border_mask).rounded_rectangle(
        [x0, y0, x1, y1],
        radius=r2,
        outline=_PRISM_BORDER_ALPHA,
        width=stroke_w,
    )
    border_layer = Image.merge("RGBA", (pr, pg, pb, border_mask))
    canvas = Image.alpha_composite(canvas, border_layer)

    fg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_layer, "RGBA")

    dot_cy = y0 + (y1 - y0 + 1) // 2
    dot_r = (dot_d * ss) / 2.0
    cur_x = x0 + pad_x * ss
    for dot_color in (_DOT_RED_RGBA, _DOT_YELLOW_RGBA, _DOT_GREEN_RGBA):
        cx = cur_x + dot_r
        fg_draw.ellipse(
            [round(cx - dot_r), round(dot_cy - dot_r), round(cx + dot_r), round(dot_cy + dot_r)],
            fill=dot_color,
        )
        cur_x += (dot_d + dot_step) * ss

    text_x = x0 + (pad_x + dots_w + dots_gap) * ss - bbox[0]
    text_h_2x = bbox[3] - bbox[1]
    text_y = y0 + ((y1 - y0 + 1) - text_h_2x) // 2 - bbox[1]
    fg_draw.text((text_x, text_y), display_text, font=font, fill=_HUD_TEXT_RGBA)
    canvas = Image.alpha_composite(canvas, fg_layer)

    return canvas.resize((total_w, total_h), Image.Resampling.LANCZOS)


def premultiply_rgba_to_bgra(img: Image.Image) -> bytes:
    """将 RGBA 图像转换为 Win32 UpdateLayeredWindow 所需的 32-bit Premultiplied BGRA 字节流。"""
    rgba = img.convert("RGBA") if img.mode != "RGBA" else img
    r, g, b, a = rgba.split()
    r_p = ImageChops.multiply(r, a)
    g_p = ImageChops.multiply(g, a)
    b_p = ImageChops.multiply(b, a)
    merged = Image.merge("RGBA", (r_p, g_p, b_p, a))
    try:
        return merged.tobytes("raw", "BGRA")
    finally:
        for tmp in (merged, r_p, g_p, b_p, r, g, b, a):
            try:
                tmp.close()
            except Exception:
                pass
        if rgba is not img:
            try:
                rgba.close()
            except Exception:
                pass


def _push_layered_bgra(
    api: _Win32API,
    hwnd: int,
    x: int,
    y: int,
    bgra: bytes,
    w: int,
    h: int,
    const_alpha: int = 255,
    show: bool = False,
) -> bool:
    """通过 CreateDIBSection + UpdateLayeredWindow(ULW_ALPHA, AC_SRC_ALPHA) 推送预乘 BGRA 字节流。"""
    if w <= 0 or h <= 0 or len(bgra) < w * h * 4:
        return False

    screen_dc = api.user32.GetDC(None)
    if not screen_dc:
        return False

    mem_dc = 0
    hbmp = 0
    old_bmp = 0
    try:
        mem_dc = api.gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            return False

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbmp = api.gdi32.CreateDIBSection(
            screen_dc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbmp or not bits_ptr.value:
            return False

        ctypes.memmove(bits_ptr.value, bgra, w * h * 4)
        old_bmp = api.gdi32.SelectObject(mem_dc, hbmp)

        pt_dst = wintypes.POINT(int(x), int(y))
        pt_src = wintypes.POINT(0, 0)
        sz = _SIZE(w, h)
        alpha_byte = max(0, min(255, int(const_alpha)))
        blend = _BLENDFUNCTION(AC_SRC_OVER, 0, alpha_byte, AC_SRC_ALPHA)

        ok = bool(
            api.user32.UpdateLayeredWindow(
                hwnd,
                screen_dc,
                ctypes.byref(pt_dst),
                ctypes.byref(sz),
                mem_dc,
                ctypes.byref(pt_src),
                0,
                ctypes.byref(blend),
                ULW_ALPHA,
            )
        )
        if ok:
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            if show:
                flags |= SWP_SHOWWINDOW
            api.user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
        return ok
    finally:
        if mem_dc and old_bmp:
            api.gdi32.SelectObject(mem_dc, old_bmp)
        if hbmp:
            api.gdi32.DeleteObject(hbmp)
        if mem_dc:
            api.gdi32.DeleteDC(mem_dc)
        api.user32.ReleaseDC(None, screen_dc)


def _push_layered_image(
    api: _Win32API,
    hwnd: int,
    x: int,
    y: int,
    rgba_img: Image.Image,
    const_alpha: int = 255,
    show: bool = False,
) -> bool:
    """将 Pillow RGBA 图像预乘为 BGRA 并推送至分层窗口（默认不强行改变显隐状态）。"""
    w, h = rgba_img.size
    if w <= 0 or h <= 0:
        return False
    bgra = premultiply_rgba_to_bgra(rgba_img)
    return _push_layered_bgra(api, hwnd, x, y, bgra, w, h, const_alpha=const_alpha, show=show)


def _move_layered_window(api: _Win32API, hwnd: int, x: int, y: int) -> bool:
    """纯位移更新分层窗口位置（零 GDI 分配、零纹理重建）。"""
    pt_dst = wintypes.POINT(int(x), int(y))
    return bool(
        api.user32.UpdateLayeredWindow(
            hwnd,
            None,
            ctypes.byref(pt_dst),
            None,
            None,
            None,
            0,
            None,
            0,
        )
    )


def _set_layered_alpha(
    api: _Win32API, hwnd: int, const_alpha: int, x: int | None = None, y: int | None = None
) -> bool:
    """仅更新分层窗口整体透明度（及可选坐标），零 GDI 分配。"""
    alpha_byte = max(0, min(255, int(const_alpha)))
    blend = _BLENDFUNCTION(AC_SRC_OVER, 0, alpha_byte, AC_SRC_ALPHA)
    pt_dst = wintypes.POINT(int(x), int(y)) if (x is not None and y is not None) else None
    return bool(
        api.user32.UpdateLayeredWindow(
            hwnd,
            None,
            ctypes.byref(pt_dst) if pt_dst is not None else None,
            None,
            None,
            None,
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )
    )


@dataclass
class _HudSession:
    hud: DesktopOverlayHUD
    session_id: int
    monitor_rect: Rect
    scale: float
    border_hwnds: dict[int, str] = field(default_factory=dict)
    pill_hwnd: int = 0
    closed: bool = False
    rendered_rect: Rect | None = None
    rendered_scale: float = 0.0
    rendered_text: str = ""
    surfaces_shown: bool = False


_REGISTRY_LOCK = threading.Lock()
_HWND_TO_SESSION: dict[int, _HudSession] = {}


def _hide_session_windows(api: _Win32API, session: _HudSession) -> None:
    """仅隐藏会话窗口并停止空闲定时器，保持常驻复用（不销毁 HWND）。"""
    try:
        if session.pill_hwnd:
            api.user32.KillTimer(session.pill_hwnd, _TIMER_ID_IDLE)
    except Exception:
        pass

    hwnds = list(session.border_hwnds.keys())
    if session.pill_hwnd:
        hwnds.append(session.pill_hwnd)
    for h in hwnds:
        try:
            if api.user32.IsWindow(h):
                api.user32.ShowWindow(h, SW_HIDE)
        except Exception:
            pass
    session.surfaces_shown = False


def _teardown_session_windows(api: _Win32API, session: _HudSession) -> None:
    """永久销毁会话全部窗口并退出 UI 消息循环（仅在 close() 时调用）。"""
    if session.closed:
        return
    session.closed = True
    session.surfaces_shown = False
    try:
        if session.pill_hwnd:
            api.user32.KillTimer(session.pill_hwnd, _TIMER_ID_IDLE)
    except Exception:
        pass

    hwnds = list(session.border_hwnds.keys())
    if session.pill_hwnd:
        hwnds.append(session.pill_hwnd)

    for h in hwnds:
        try:
            if api.user32.IsWindow(h):
                api.user32.DestroyWindow(h)
        except Exception:
            pass

    api.user32.PostQuitMessage(0)


def _border_wndproc_impl(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    api = _get_api()
    if api is None:
        return 0
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1
    return int(api.user32.DefWindowProcW(hwnd, msg, wparam, lparam))


def _sync_borders_surface(api: _Win32API, session: _HudSession, target_rect: Rect, scale: float) -> None:
    """当目标显示器或 DPI 变化时重绘 4 条四色极光柔雾边窗。"""
    if session.rendered_rect == target_rect and abs(session.rendered_scale - scale) < 1e-3:
        return
    if target_rect.width <= 0 or target_rect.height <= 0:
        return

    scaled_glow = compute_adaptive_glow_px(
        target_rect, scale=scale, base_glow_px=session.hud._glow_px
    )
    edges = compute_border_rects(target_rect, scaled_glow)
    for ihwnd, edge_name in list(session.border_hwnds.items()):
        ex, ey, ew, eh = edges[edge_name]
        if ew <= 0 or eh <= 0:
            continue
        glow_img = build_glow_strip_image(
            edge_name, ew, eh, max_alpha=session.hud._max_glow_alpha
        )
        try:
            _push_layered_image(api, ihwnd, ex, ey, glow_img, show=False)
        finally:
            try:
                glow_img.close()
            except Exception:
                pass

    session.monitor_rect = target_rect
    session.scale = scale
    session.rendered_rect = target_rect
    session.rendered_scale = scale
    session.rendered_text = ""  # 强制胶囊按新显示器重新排版定位


def _update_pill_surface(api: _Win32API, hwnd: int, session: _HudSession, text: str) -> None:
    if (
        session.rendered_text == text
        and session.rendered_rect == session.monitor_rect
        and session.surfaces_shown
    ):
        return
    max_w = max(220, session.monitor_rect.width - round(48 * session.scale))
    pill_img = build_pill_image(text, scale=session.scale, max_width=max_w)
    try:
        halo_pad = max(9, round(10 * session.scale))
        top_margin = round(14 * session.scale)
        px, py, _, _ = compute_pill_rect(
            session.monitor_rect,
            pill_img.width,
            pill_img.height,
            top_margin=top_margin,
            halo_pad=halo_pad,
        )
        _push_layered_image(api, hwnd, px, py, pill_img, show=False)
    finally:
        try:
            pill_img.close()
        except Exception:
            pass
    session.rendered_text = text


def _sync_and_show_session(api: _Win32API, session: _HudSession) -> None:
    """在 UI 线程同步最新状态、显示器与表面纹理，并按需显示或隐藏窗口。"""
    hud = session.hud
    with hud._lock:
        should_show = bool(hud._visible and not hud._suspended and not hud._closed)
        text = hud._status_text
        target_rect = hud._target_monitor_rect
        target_scale = hud._target_scale
        idle_sec = hud._idle_hide_sec

    if not should_show:
        _hide_session_windows(api, session)
        return

    if target_rect is None:
        mon = get_primary_monitor()
        target_rect = mon.physical_rect
        target_scale = max(1.0, mon.dpi_x / 96.0)
    elif target_scale is None:
        target_scale = session.scale or 1.0

    _sync_borders_surface(api, session, target_rect, target_scale)
    if session.pill_hwnd:
        _update_pill_surface(api, session.pill_hwnd, session, text)

    if not session.surfaces_shown:
        for ihwnd in session.border_hwnds:
            api.user32.ShowWindow(ihwnd, SW_SHOWNOACTIVATE)
        if session.pill_hwnd:
            api.user32.ShowWindow(session.pill_hwnd, SW_SHOWNOACTIVATE)
        session.surfaces_shown = True

    if session.pill_hwnd and idle_sec > 0:
        idle_ms = max(50, int(idle_sec * 1000))
        api.user32.SetTimer(session.pill_hwnd, _TIMER_ID_IDLE, idle_ms, None)


def _pill_wndproc_impl(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    api = _get_api()
    if api is None:
        return 0
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1

    with _REGISTRY_LOCK:
        session = _HWND_TO_SESSION.get(int(hwnd))

    if msg == WM_APP_UPDATE_STATUS:
        if session is not None and not session.closed:
            try:
                _sync_and_show_session(api, session)
            except Exception:
                pass
        return 0

    if msg == WM_APP_HIDE:
        if session is not None and not session.closed:
            try:
                _hide_session_windows(api, session)
            except Exception:
                pass
        return 0

    if msg == WM_APP_SUSPEND:
        if session is not None and not session.closed:
            try:
                _hide_session_windows(api, session)
            except Exception:
                pass
            session.hud._suspend_ack_event.set()
        return 0

    if msg == WM_TIMER and wparam == _TIMER_ID_IDLE:
        if session is not None and not session.closed:
            hud = session.hud
            should_hide = False
            remaining = 0.0
            with hud._lock:
                if not hud._visible or hud._suspended:
                    should_hide = True
                else:
                    remaining = hud._remaining_idle_sec()
                    if remaining <= 0.02:
                        hud._visible = False
                        should_hide = True
            if should_hide:
                _hide_session_windows(api, session)
            else:
                try:
                    api.user32.SetTimer(
                        hwnd, _TIMER_ID_IDLE, max(50, int(remaining * 1000)), None
                    )
                except Exception:
                    pass
        return 0

    if msg == WM_APP_CLOSE:
        if session is not None:
            _teardown_session_windows(api, session)
        else:
            api.user32.PostQuitMessage(0)
        return 0

    return int(api.user32.DefWindowProcW(hwnd, msg, wparam, lparam))


# 保持 WNDPROC 回调全局存活，避免 GC 回收导致 Win32 回调异常
_BORDER_WNDPROC_CB = WNDPROC(_border_wndproc_impl)
_PILL_WNDPROC_CB = WNDPROC(_pill_wndproc_impl)


def _ensure_window_classes(api: _Win32API) -> bool:
    global _CLASSES_REGISTERED
    if _CLASSES_REGISTERED:
        return True
    with _API_LOCK:
        if _CLASSES_REGISTERED:
            return True
        hinst = api.kernel32.GetModuleHandleW(None)
        for class_name, wndproc in (
            (_CLASS_BORDER, _BORDER_WNDPROC_CB),
            (_CLASS_PILL, _PILL_WNDPROC_CB),
        ):
            wc = _WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
            wc.lpfnWndProc = wndproc
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            atom = api.user32.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != 1410:
                return False
        _CLASSES_REGISTERED = True
        return True


def _apply_capture_exclusion(api: _Win32API, hwnd: int) -> bool:
    """将 HUD 窗口排除在截屏之外（Windows 10 2004+ 支持），返回是否成功生效。"""
    try:
        if hasattr(api.user32, "SetWindowDisplayAffinity"):
            return bool(api.user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        pass
    return False


class DesktopOverlayHUD:
    """桌面极简 Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃顶部 HUD。

    采用常驻单 Win32 UI 线程 + 空闲 `SW_HIDE` 隐藏复用：
    - `show()` / `update_status()` / `hide()` / `release()` 全部非阻塞异步投递；
    - 仅在 `close()` 或进程退出时销毁窗口并停止 UI 线程；
    - 支持多屏与混合 DPI 跟随，并校验 `WDA_EXCLUDEFROMCAPTURE` 返回值提供截屏防污染兜底。
    """

    def __init__(
        self,
        idle_hide_sec: float = 12.0,
        glow_px: int = DEFAULT_GLOW_PX,
        max_glow_alpha: int = DEFAULT_MAX_GLOW_ALPHA,
        border_px: int | None = None,
        exclude_from_capture: bool = True,
    ) -> None:
        self._idle_hide_sec = max(0.0, float(idle_hide_sec))
        raw_glow = border_px if border_px is not None else glow_px
        self._glow_px = max(60, min(180, int(raw_glow)))
        self._max_glow_alpha = max(40, min(140, int(max_glow_alpha)))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._lock = threading.RLock()
        self._status_text: str = DEFAULT_STATUS_TEXT
        self._last_activity: float = 0.0
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._session_id: int = 0
        self._pill_hwnd: int = 0
        self._ui_thread_id: int = 0
        self._thread: threading.Thread | None = None
        self._ready_event: threading.Event | None = None
        self._suspend_ack_event = threading.Event()
        self._target_monitor_rect: Rect | None = None
        self._target_scale: float | None = None
        self._capture_excluded: bool = False

    @property
    def status_text(self) -> str:
        with self._lock:
            return self._status_text

    def _remaining_idle_sec(self) -> float:
        with self._lock:
            if self._idle_hide_sec <= 0:
                return float("inf")
            return self._idle_hide_sec - (time.monotonic() - self._last_activity)

    def is_visible(self) -> bool:
        """返回覆盖层当前是否处于逻辑显示状态。"""
        with self._lock:
            return bool(
                self._visible
                and not self._suspended
                and not self._closed
                and self._thread is not None
                and self._thread.is_alive()
            )

    def is_capture_excluded(self) -> bool:
        """返回所有 HUD 窗口是否均已成功启用 WDA_EXCLUDEFROMCAPTURE。"""
        with self._lock:
            return bool(self._capture_excluded)

    def show(
        self,
        status_text: str = DEFAULT_STATUS_TEXT,
        *,
        monitor_rect: Rect | None = None,
        monitor: MonitorInfo | None = None,
    ) -> None:
        """非阻塞显示（或刷新）桌面四色极光柔雾与深空毛玻璃顶部 HUD（常驻复用、支持跨屏）。"""
        text = str(status_text or DEFAULT_STATUS_TEXT)
        api = _get_api()
        if api is None:
            return

        resolved_rect: Rect | None = None
        resolved_scale: float | None = None
        if monitor is not None:
            resolved_rect = monitor.physical_rect
            resolved_scale = max(1.0, float(getattr(monitor, "dpi_x", 96)) / 96.0)
        elif monitor_rect is not None:
            resolved_rect = monitor_rect

        pill_to_update = 0
        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            was_visible = self._visible
            self._status_text = text
            self._last_activity = time.monotonic()
            self._visible = True
            if resolved_rect is not None:
                self._target_monitor_rect = resolved_rect
                if resolved_scale is not None:
                    self._target_scale = resolved_scale
            if not was_visible:
                self._session_id += 1

            if self._thread is not None and self._thread.is_alive():
                pill_to_update = self._pill_hwnd
            else:
                if was_visible:
                    self._session_id += 1
                sid = self._session_id
                ready_event = threading.Event()
                self._ready_event = ready_event
                t = threading.Thread(
                    target=self._ui_thread_main,
                    args=(sid, ready_event),
                    name=f"AGYUseOverlayHUD-{sid}",
                    daemon=True,
                )
                self._thread = t
                t.start()

        if pill_to_update:
            try:
                api.user32.PostMessageW(pill_to_update, WM_APP_UPDATE_STATUS, 0, 0)
            except Exception:
                pass

    def update_status(self, status_text: str) -> None:
        """非阻塞更新顶部 HUD 文案并刷新空闲隐藏计时器（线程安全）。"""
        text = str(status_text or DEFAULT_STATUS_TEXT)
        api = _get_api()
        pill_hwnd = 0
        with self._lock:
            self._status_text = text
            self._last_activity = time.monotonic()
            if self._visible and not self._suspended and self._pill_hwnd:
                pill_hwnd = self._pill_hwnd

        if api is not None and pill_hwnd:
            try:
                api.user32.PostMessageW(pill_hwnd, WM_APP_UPDATE_STATUS, 0, 0)
            except Exception:
                pass

    def hide(self) -> None:
        """非阻塞隐藏覆盖层（SW_HIDE 常驻复用，绝不阻塞执行器或 Failsafe 线程）。"""
        api = _get_api()
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            pill_hwnd = self._pill_hwnd

        if api is not None and pill_hwnd:
            try:
                api.user32.PostMessageW(pill_hwnd, WM_APP_HIDE, 0, 0)
            except Exception:
                pass

    def release(self) -> None:
        """显式释放桌面控制视觉覆盖层（等同 hide()，保持常驻线程低开销复用）。"""
        self.hide()

    def suspend_for_capture(self) -> None:
        """截屏前兜底隐藏：若 WDA_EXCLUDEFROMCAPTURE 未生效且当前可见，临时 SW_HIDE 避免拍入截图。"""
        api = _get_api()
        with self._lock:
            if self._capture_excluded or not self._visible or self._suspended:
                return
            self._suspended = True
            self._suspended_was_visible = True
            pill_hwnd = self._pill_hwnd

        if api is not None and pill_hwnd:
            self._suspend_ack_event.clear()
            try:
                if api.user32.PostMessageW(pill_hwnd, WM_APP_SUSPEND, 0, 0):
                    self._suspend_ack_event.wait(timeout=0.08)
            except Exception:
                pass

    def resume_after_capture(self) -> None:
        """截屏后恢复：若先前因兜底策略被临时隐藏，则恢复显示。"""
        api = _get_api()
        pill_hwnd = 0
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            if restore:
                pill_hwnd = self._pill_hwnd

        if api is not None and pill_hwnd:
            try:
                api.user32.PostMessageW(pill_hwnd, WM_APP_UPDATE_STATUS, 0, 0)
            except Exception:
                pass

    def close(self) -> None:
        """永久销毁所有覆盖层窗口并停止常驻 UI 线程（用于服务退出或测试收尾）。"""
        api = _get_api()
        with self._lock:
            self._session_id += 1
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            pill_hwnd = self._pill_hwnd
            tid = self._ui_thread_id
            thread = self._thread
            self._pill_hwnd = 0
            self._ui_thread_id = 0
            self._thread = None
            self._ready_event = None
            self._capture_excluded = False

        if api is not None:
            try:
                if pill_hwnd:
                    api.user32.PostMessageW(pill_hwnd, WM_APP_CLOSE, 0, 0)
                elif tid:
                    api.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=1.5)

    def __enter__(self) -> DesktopOverlayHUD:
        self.show()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _ui_thread_main(self, session_id: int, ready_event: threading.Event) -> None:
        api = _get_api()
        if api is None:
            ready_event.set()
            return

        session: _HudSession | None = None
        registered_hwnds: list[int] = []

        try:
            enable_dpi_awareness()
            if not _ensure_window_classes(api):
                return

            with self._lock:
                init_rect = self._target_monitor_rect
                init_scale = self._target_scale

            if init_rect is None:
                mon = get_primary_monitor()
                rect = mon.physical_rect
                scale = max(1.0, mon.dpi_x / 96.0)
            else:
                rect = init_rect
                scale = init_scale if init_scale is not None else max(
                    1.0, get_primary_monitor().dpi_x / 96.0
                )

            if rect.width <= 0 or rect.height <= 0:
                return

            hinst = api.kernel32.GetModuleHandleW(None)
            session = _HudSession(
                hud=self,
                session_id=session_id,
                monitor_rect=rect,
                scale=scale,
            )

            all_excluded = bool(self._exclude_from_capture)

            # 1. 创建四周 4 条 Antigravity 四色极光柔雾窗口（初始保持隐藏）
            scaled_glow = compute_adaptive_glow_px(rect, scale=scale, base_glow_px=self._glow_px)
            edges = compute_border_rects(rect, scaled_glow)
            for edge_name, (ex, ey, ew, eh) in edges.items():
                if ew <= 0 or eh <= 0:
                    continue
                hwnd = api.user32.CreateWindowExW(
                    HUD_EX_STYLE,
                    _CLASS_BORDER,
                    "",
                    WS_POPUP,
                    ex,
                    ey,
                    ew,
                    eh,
                    None,
                    None,
                    hinst,
                    None,
                )
                if hwnd:
                    ihwnd = int(hwnd)
                    session.border_hwnds[ihwnd] = edge_name
                    registered_hwnds.append(ihwnd)
                    with _REGISTRY_LOCK:
                        _HWND_TO_SESSION[ihwnd] = session
                    if self._exclude_from_capture:
                        if not _apply_capture_exclusion(api, ihwnd):
                            all_excluded = False

            # 2. 创建顶部居中深空黑曜石毛玻璃 HUD 窗口（初始保持隐藏）
            pill_hwnd = api.user32.CreateWindowExW(
                HUD_EX_STYLE,
                _CLASS_PILL,
                "",
                WS_POPUP,
                rect.left,
                rect.top,
                round(260 * scale),
                round(54 * scale),
                None,
                None,
                hinst,
                None,
            )
            if not pill_hwnd:
                return

            ipill = int(pill_hwnd)
            session.pill_hwnd = ipill
            registered_hwnds.append(ipill)
            with _REGISTRY_LOCK:
                _HWND_TO_SESSION[ipill] = session

            if self._exclude_from_capture:
                if not _apply_capture_exclusion(api, ipill):
                    all_excluded = False

            with self._lock:
                if self._closed:
                    return
                self._pill_hwnd = ipill
                self._ui_thread_id = int(api.kernel32.GetCurrentThreadId())
                self._capture_excluded = all_excluded

            # 按当前最新状态同步纹理并决定是否立即显示
            _sync_and_show_session(api, session)
            ready_event.set()

            # 3. 常驻 Win32 消息循环（静止/隐藏时阻塞在 GetMessageW，0% CPU）
            msg = _MSG()
            while api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                api.user32.TranslateMessage(ctypes.byref(msg))
                api.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if session is not None:
                try:
                    if session.pill_hwnd:
                        api.user32.KillTimer(session.pill_hwnd, _TIMER_ID_IDLE)
                except Exception:
                    pass
                for h in registered_hwnds:
                    try:
                        if api.user32.IsWindow(h):
                            api.user32.DestroyWindow(h)
                    except Exception:
                        pass

            if registered_hwnds:
                with _REGISTRY_LOCK:
                    for h in registered_hwnds:
                        _HWND_TO_SESSION.pop(h, None)

            with self._lock:
                if self._pill_hwnd in registered_hwnds or self._thread is threading.current_thread():
                    self._visible = False
                    self._pill_hwnd = 0
                    self._ui_thread_id = 0
                    self._thread = None
                    self._ready_event = None
                    self._capture_excluded = False

            self._suspend_ack_event.set()
            ready_event.set()
