"""64 位 Win32 ctypes 安全封装、句柄宽度校验与 GDI 资源上下文管理。"""

from __future__ import annotations

import ctypes
import sys
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any, Iterator

POINTER_SIZE_BYTES = ctypes.sizeof(ctypes.c_void_p)
HANDLE_SIZE_BYTES = ctypes.sizeof(wintypes.HANDLE)

# 常用 Win32 错误与 HRESULT
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6


def load_windll(name: str) -> ctypes.WinDLL:
    """使用 use_last_error=True 加载 Win32 DLL，避免裸 ctypes.windll 的线程错误码污染。"""
    return ctypes.WinDLL(name, use_last_error=True)


def get_last_error() -> int:
    """安全获取当前线程由 use_last_error=True 捕获的 Win32 LastError。"""
    if sys.platform != "win32":
        return 0
    return int(ctypes.get_last_error())


@contextmanager
def gdi_compatible_dc(user32: Any, gdi32: Any, hwnd: int = 0) -> Iterator[tuple[int, int]]:
    """托管 GetDC + CreateCompatibleDC，确保任何异常路径都成对 ReleaseDC/DeleteDC。"""
    hdc_screen = user32.GetDC(hwnd)
    if not hdc_screen:
        yield 0, 0
        return
    mem_dc = 0
    try:
        mem_dc = gdi32.CreateCompatibleDC(hdc_screen)
        yield hdc_screen, mem_dc
    finally:
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(hwnd, hdc_screen)


@contextmanager
def gdi_selected_bitmap(gdi32: Any, mem_dc: int, hbmp: int) -> Iterator[int]:
    """托管 SelectObject/DeleteObject，确保恢复旧位图后再释放新建位图。"""
    old_bmp = gdi32.SelectObject(mem_dc, hbmp) if (mem_dc and hbmp) else 0
    try:
        yield old_bmp
    finally:
        if mem_dc and old_bmp:
            gdi32.SelectObject(mem_dc, old_bmp)
        if hbmp:
            gdi32.DeleteObject(hbmp)
