"""64 位 Win32 ctypes 安全封装、句柄宽度校验与 GDI 资源上下文管理。"""

from __future__ import annotations

import ctypes
import sys
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any, Iterator

IS_WINDOWS: bool = sys.platform == "win32"
POINTER_SIZE_BYTES = ctypes.sizeof(ctypes.c_void_p)
HANDLE_SIZE_BYTES = ctypes.sizeof(wintypes.HANDLE)

# 跨平台回调工厂别名：非 Windows 环境无 ctypes.WINFUNCTYPE，安全回退为 CFUNCTYPE
WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)

# 常用 Win32 错误与 HRESULT
ERROR_ACCESS_DENIED = 5
ERROR_INVALID_HANDLE = 6


def is_windows() -> bool:
    """判断当前运行平台是否为 Windows。"""
    return sys.platform == "win32"


def load_windll(name: str) -> ctypes.WinDLL:
    """使用 use_last_error=True 加载 Win32 DLL，避免裸 ctypes.windll 的线程错误码污染。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("DLL 名称不能为空")
    windll_cls = getattr(ctypes, "WinDLL", None)
    if windll_cls is None:
        raise OSError(f"当前平台 ({sys.platform}) 不支持加载 Win32 DLL: {name}")
    return windll_cls(name, use_last_error=True)


def try_load_windll(name: str) -> ctypes.WinDLL | None:
    """安全加载 Win32 DLL（use_last_error=True），非 Windows 或加载失败时返回 None。"""
    windll_cls = getattr(ctypes, "WinDLL", None)
    if sys.platform != "win32" and windll_cls is None:
        return None
    try:
        return load_windll(name)
    except Exception:
        return None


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
