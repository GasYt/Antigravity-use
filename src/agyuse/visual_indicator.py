"""可选点击落点视觉指示器：在物理坐标短暂显示无焦点透明极光圆环（默认关闭）。"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000
LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002
SW_SHOWNOACTIVATE = 4
PS_SOLID = 0
NULL_BRUSH = 5

# 背景透明色键 (RGB(1, 2, 3) -> 0x00030201)
_TRANSPARENT_COLORKEY = 0x00030201
# 极光青蓝圆环颜色 (RGB(56, 189, 248) -> COLORREF 0x00F8BD38)
_RING_COLOR = 0x00F8BD38


def _show_ring_worker(px: int, py: int, radius: int, duration_ms: int) -> None:
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        kernel32 = ctypes.windll.kernel32

        size = radius * 2 + 8
        left = int(px - size // 2)
        top = int(py - size // 2)

        ex_style = (
            WS_EX_LAYERED
            | WS_EX_TRANSPARENT
            | WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
        )
        hinst = kernel32.GetModuleHandleW(None)
        hwnd = user32.CreateWindowExW(
            ex_style,
            "Static",
            "",
            WS_POPUP,
            left,
            top,
            size,
            size,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            return
        try:
            user32.SetLayeredWindowAttributes(
                hwnd, _TRANSPARENT_COLORKEY, 220, LWA_COLORKEY | LWA_ALPHA
            )
            user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)

            hdc = user32.GetDC(hwnd)
            if hdc:
                try:
                    bg_brush = gdi32.CreateSolidBrush(_TRANSPARENT_COLORKEY)
                    rect = (wintypes.LONG * 4)(0, 0, size, size)
                    user32.FillRect(hdc, rect, bg_brush)
                    gdi32.DeleteObject(bg_brush)

                    pen = gdi32.CreatePen(PS_SOLID, 4, _RING_COLOR)
                    old_pen = gdi32.SelectObject(hdc, pen)
                    old_brush = gdi32.SelectObject(hdc, gdi32.GetStockObject(NULL_BRUSH))
                    gdi32.Ellipse(hdc, 4, 4, size - 4, size - 4)
                    gdi32.SelectObject(hdc, old_pen)
                    gdi32.SelectObject(hdc, old_brush)
                    gdi32.DeleteObject(pen)
                finally:
                    user32.ReleaseDC(hwnd, hdc)

            time.sleep(max(40, duration_ms) / 1000.0)
        finally:
            user32.DestroyWindow(hwnd)
    except Exception:
        pass


def flash_click_indicator(px: int, py: int, radius: int = 20, duration_ms: int = 180) -> None:
    """在指定物理坐标异步闪烁一次不抢焦点的半透明圆环指示器。"""
    t = threading.Thread(
        target=_show_ring_worker,
        args=(px, py, radius, duration_ms),
        name="AGYUseClickIndicator",
        daemon=True,
    )
    t.start()
