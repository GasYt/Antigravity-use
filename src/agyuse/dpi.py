"""高 DPI 感知初始化、多显示器物理拓扑枚举与 norm_1000 <-> SendInput 坐标映射引擎。"""

from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from . import win32_ctypes

# Win32 GetSystemMetrics 虚拟桌面常量
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# MonitorFromPoint / MonitorFromWindow / DPI / DisplaySettings 查询常量
MONITOR_DEFAULTTOPRIMARY = 1
MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
DWMWA_EXTENDED_FRAME_BOUNDS = 9
CCHDEVICENAME = 32
CCHFORMNAME = 32
ENUM_CURRENT_SETTINGS = 0xFFFFFFFF

_DPI_INITIALIZED = False


class RECT(ctypes.Structure):
    _fields_ = [
        ("left", wintypes.LONG),
        ("top", wintypes.LONG),
        ("right", wintypes.LONG),
        ("bottom", wintypes.LONG),
    ]


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", wintypes.DWORD),
        ("szDevice", wintypes.WCHAR * CCHDEVICENAME),
    ]


class _DEVMODEW_PRINTER(ctypes.Structure):
    _fields_ = [
        ("dmOrientation", ctypes.c_short),
        ("dmPaperSize", ctypes.c_short),
        ("dmPaperLength", ctypes.c_short),
        ("dmPaperWidth", ctypes.c_short),
        ("dmScale", ctypes.c_short),
        ("dmCopies", ctypes.c_short),
        ("dmDefaultSource", ctypes.c_short),
        ("dmPrintQuality", ctypes.c_short),
    ]


class _DEVMODEW_DISPLAY(ctypes.Structure):
    _fields_ = [
        ("dmPosition", POINT),
        ("dmDisplayOrientation", wintypes.DWORD),
        ("dmDisplayFixedOutput", wintypes.DWORD),
    ]


class _DEVMODEW_UNION(ctypes.Union):
    _anonymous_ = ("_display",)
    _fields_ = [
        ("_printer", _DEVMODEW_PRINTER),
        ("_display", _DEVMODEW_DISPLAY),
    ]


class _DEVMODEW_DISPLAYFLAGS(ctypes.Union):
    _fields_ = [
        ("dmDisplayFlags", wintypes.DWORD),
        ("dmNup", wintypes.DWORD),
    ]


class DEVMODEW(ctypes.Structure):
    _anonymous_ = ("_u1", "_u2")
    _fields_ = [
        ("dmDeviceName", wintypes.WCHAR * CCHDEVICENAME),
        ("dmSpecVersion", wintypes.WORD),
        ("dmDriverVersion", wintypes.WORD),
        ("dmSize", wintypes.WORD),
        ("dmDriverExtra", wintypes.WORD),
        ("dmFields", wintypes.DWORD),
        ("_u1", _DEVMODEW_UNION),
        ("dmColor", ctypes.c_short),
        ("dmDuplex", ctypes.c_short),
        ("dmYResolution", ctypes.c_short),
        ("dmTTOption", ctypes.c_short),
        ("dmCollate", ctypes.c_short),
        ("dmFormName", wintypes.WCHAR * CCHFORMNAME),
        ("dmLogPixels", wintypes.WORD),
        ("dmBitsPerPel", wintypes.DWORD),
        ("dmPelsWidth", wintypes.DWORD),
        ("dmPelsHeight", wintypes.DWORD),
        ("_u2", _DEVMODEW_DISPLAYFLAGS),
        ("dmDisplayFrequency", wintypes.DWORD),
        ("dmICMMethod", wintypes.DWORD),
        ("dmICMIntent", wintypes.DWORD),
        ("dmMediaType", wintypes.DWORD),
        ("dmDitherType", wintypes.DWORD),
        ("dmReserved1", wintypes.DWORD),
        ("dmReserved2", wintypes.DWORD),
        ("dmPanningWidth", wintypes.DWORD),
        ("dmPanningHeight", wintypes.DWORD),
    ]


MONITORENUMPROC = win32_ctypes.WINFUNCTYPE(
    wintypes.BOOL,
    wintypes.HMONITOR,
    wintypes.HDC,
    ctypes.POINTER(RECT),
    wintypes.LPARAM,
)

# 记录模块导入时的原生 ctypes 对象，用于在缓存本模块 DLL 的同时兼容测试 monkeypatch
_ORIG_WINDLL = getattr(ctypes, "windll", None)
_ORIG_WINDLL_CLS = getattr(ctypes, "WinDLL", None)
_ORIG_LOAD_WINDLL = win32_ctypes.load_windll
_DLL_LOCK = threading.Lock()
_DLL_CACHE: dict[str, Any] = {}


def _bind_user32_prototypes(user32: Any) -> None:
    """绑定 user32 64 位安全原型，避免句柄与指针截断。"""
    try:
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    except AttributeError:
        pass
    try:
        user32.SetProcessDPIAware.argtypes = []
        user32.SetProcessDPIAware.restype = wintypes.BOOL
    except AttributeError:
        pass

    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.EnumDisplaySettingsW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(DEVMODEW),
    ]
    user32.EnumDisplaySettingsW.restype = wintypes.BOOL
    user32.MonitorFromPoint.argtypes = [POINT, wintypes.DWORD]
    user32.MonitorFromPoint.restype = wintypes.HMONITOR
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL


def _bind_shcore_prototypes(shcore: Any) -> None:
    """绑定 shcore DPI 查询与设置函数原型。"""
    shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
    shcore.SetProcessDpiAwareness.restype = ctypes.c_long
    shcore.GetDpiForMonitor.argtypes = [
        wintypes.HMONITOR,
        ctypes.c_int,
        ctypes.POINTER(wintypes.UINT),
        ctypes.POINTER(wintypes.UINT),
    ]
    shcore.GetDpiForMonitor.restype = ctypes.c_long


def _bind_dwmapi_prototypes(dwmapi: Any) -> None:
    """绑定 dwmapi 扩展边框查询函数原型。"""
    dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long


def _bind_dll_prototypes(name: str, dll: Any) -> None:
    """按 DLL 名称安全绑定对应的 Win32 ctypes 原型。"""
    try:
        if name == "user32":
            _bind_user32_prototypes(dll)
        elif name == "shcore":
            _bind_shcore_prototypes(dll)
        elif name == "dwmapi":
            _bind_dwmapi_prototypes(dll)
    except Exception:
        pass


def _get_dll(name: str) -> Any | None:
    """获取本模块缓存的 Win32 DLL（优先 use_last_error=True），并完整兼容测试 monkeypatch。"""
    # 1. 若测试替身直接 patch 了 ctypes.WinDLL 或 win32_ctypes.load_windll，则直通调用避免命中旧缓存
    windll_cls_patched = getattr(ctypes, "WinDLL", None) is not _ORIG_WINDLL_CLS
    loader_patched = win32_ctypes.load_windll is not _ORIG_LOAD_WINDLL
    if windll_cls_patched or loader_patched:
        try:
            dll = win32_ctypes.load_windll(name)
        except Exception:
            return None
        _bind_dll_prototypes(name, dll)
        return dll

    # 2. 兼容现有测试对 ctypes.windll 或 ctypes.windll.<name> 的 monkeypatch
    cur_windll = getattr(ctypes, "windll", None)
    if cur_windll is not _ORIG_WINDLL:
        return getattr(cur_windll, name, None) if cur_windll is not None else None
    if cur_windll is not None:
        windll_dict = getattr(cur_windll, "__dict__", None)
        if isinstance(windll_dict, dict) and name in windll_dict:
            candidate = windll_dict[name]
            if _ORIG_WINDLL_CLS is None or not isinstance(candidate, _ORIG_WINDLL_CLS):
                return candidate

    # 3. 非 Windows 环境安全早退，避免访问不存在的 Win32 DLL
    if sys.platform != "win32":
        return None

    # 4. 正常 Windows 环境：使用 win32_ctypes.load_windll(use_last_error=True) 加载并缓存本模块实例
    cached = _DLL_CACHE.get(name)
    if cached is not None:
        return cached
    with _DLL_LOCK:
        cached = _DLL_CACHE.get(name)
        if cached is not None:
            return cached
        try:
            dll = win32_ctypes.load_windll(name)
        except Exception:
            return None
        _bind_dll_prototypes(name, dll)
        _DLL_CACHE[name] = dll
        return dll


def _configure_win32_prototypes() -> None:
    """配置本模块调用的 Win32 ctypes 原型，避免 64 位句柄截断；非 Windows 下安全跳过。"""
    if sys.platform != "win32":
        return
    _get_dll("user32")
    _get_dll("shcore")


_configure_win32_prototypes()


@dataclass(frozen=True)
class Rect:
    """物理像素矩形区域（左闭右开语义下 width = right - left）。"""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    def to_list(self) -> list[int]:
        return [self.left, self.top, self.right, self.bottom]


@dataclass(frozen=True)
class MonitorInfo:
    """单个物理显示器的元数据、刷新率与 DPI 信息。"""

    id: int
    device: str
    is_primary: bool
    physical_rect: Rect
    work_area: Rect
    dpi_x: int
    dpi_y: int
    refresh_hz: int = 60
    device_name: str = ""

    @property
    def scale(self) -> float:
        return round(self.dpi_x / 96.0, 2)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "device": self.device,
            "is_primary": self.is_primary,
            "physical_rect": self.physical_rect.to_list(),
            "work_area": self.work_area.to_list(),
            "resolution": [self.physical_rect.width, self.physical_rect.height],
            "dpi": [self.dpi_x, self.dpi_y],
            "scale": self.scale,
            "refresh_hz": self.refresh_hz,
        }


def enable_dpi_awareness() -> str:
    """在进程最早期启用 Per-Monitor V2 DPI 感知（幂等；非 Windows 环境安全早退或路由至 macOS）。"""
    global _DPI_INITIALIZED
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return str(macos_quartz.enable_dpi_awareness_macos())
        except ImportError:
            return "darwin_fallback"
    if sys.platform != "win32":
        return "unsupported_platform"
    if _DPI_INITIALIZED:
        return "already_initialized"

    user32 = _get_dll("user32")
    if user32 is None:
        return "unsupported_platform"

    try:
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            _DPI_INITIALIZED = True
            return "per_monitor_v2"
    except Exception:
        pass

    try:
        shcore = _get_dll("shcore")
        if shcore is not None and shcore.SetProcessDpiAwareness(2) == 0:
            _DPI_INITIALIZED = True
            return "per_monitor"
    except Exception:
        pass

    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass
    _DPI_INITIALIZED = True
    return "system_aware"


def get_virtual_screen_rect() -> Rect:
    """获取跨所有显示器的虚拟桌面物理像素矩形。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.get_virtual_screen_rect_macos()
        except ImportError:
            return Rect(0, 0, 0, 0)
    enable_dpi_awareness()
    user32 = _get_dll("user32")
    if user32 is None:
        return Rect(0, 0, 0, 0)
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return Rect(vx, vy, vx + vw, vy + vh)


def _query_refresh_hz(device_name: str) -> int:
    """读取指定显示器当前刷新率（Hz），异常或 <=1 时回退 60。"""
    if not device_name:
        return 60
    user32 = _get_dll("user32")
    if user32 is None:
        return 60
    try:
        devmode = DEVMODEW()
        devmode.dmSize = ctypes.sizeof(DEVMODEW)
        if user32.EnumDisplaySettingsW(
            device_name, ENUM_CURRENT_SETTINGS, ctypes.byref(devmode)
        ):
            hz = int(devmode.dmDisplayFrequency)
            if hz > 1:
                return hz
    except Exception:
        pass
    return 60


def list_monitors() -> list[MonitorInfo]:
    """枚举当前系统所有显示器及其物理分辨率、刷新率与有效 DPI。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.list_monitors_macos()
        except ImportError:
            return []
    enable_dpi_awareness()
    user32 = _get_dll("user32")
    if user32 is None:
        return []
    shcore = _get_dll("shcore")

    monitors: list[MonitorInfo] = []

    def _callback(hmon, _hdc, _lprc, _lparam) -> bool:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            return True

        dpi_x = wintypes.UINT(96)
        dpi_y = wintypes.UINT(96)
        if shcore is not None:
            try:
                res = shcore.GetDpiForMonitor(
                    hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
                )
                if res != 0:
                    dpi_x.value = 96
                    dpi_y.value = 96
            except Exception:
                pass

        dev_name = str(info.szDevice or "")
        refresh_hz = _query_refresh_hz(dev_name)
        idx = len(monitors)
        monitors.append(
            MonitorInfo(
                id=idx,
                device=dev_name,
                is_primary=bool(info.dwFlags & 1),
                physical_rect=Rect(
                    info.rcMonitor.left,
                    info.rcMonitor.top,
                    info.rcMonitor.right,
                    info.rcMonitor.bottom,
                ),
                work_area=Rect(
                    info.rcWork.left,
                    info.rcWork.top,
                    info.rcWork.right,
                    info.rcWork.bottom,
                ),
                dpi_x=int(dpi_x.value),
                dpi_y=int(dpi_y.value),
                refresh_hz=refresh_hz,
                device_name=dev_name,
            )
        )
        return True

    cb = MONITORENUMPROC(_callback)
    user32.EnumDisplayMonitors(None, None, cb, 0)
    return monitors


def get_primary_monitor() -> MonitorInfo:
    """获取主显示器，若未标记主屏则回退第 0 块显示器。"""
    mons = list_monitors()
    for m in mons:
        if m.is_primary:
            return m
    if mons:
        return mons[0]
    vr = get_virtual_screen_rect()
    return MonitorInfo(0, "PRIMARY", True, vr, vr, 96, 96, 60, "PRIMARY")


def _point_to_rect_dist_sq(px: int, py: int, rect: Rect) -> int:
    max_x = max(rect.left, rect.right - 1)
    max_y = max(rect.top, rect.bottom - 1)
    dx = rect.left - px if px < rect.left else (px - max_x if px > max_x else 0)
    dy = rect.top - py if py < rect.top else (py - max_y if py > max_y else 0)
    return dx * dx + dy * dy


def get_monitor_for_point(
    px: int,
    py: int,
    monitors: list[MonitorInfo] | None = None,
) -> MonitorInfo:
    """按物理坐标返回所在显示器（支持负坐标多屏）；越界时返回距离最近的显示器。"""
    mons = list_monitors() if monitors is None else list(monitors)
    if not mons:
        return get_primary_monitor()

    ipx, ipy = int(px), int(py)
    for m in mons:
        r = m.physical_rect
        if r.left <= ipx < r.right and r.top <= ipy < r.bottom:
            return m

    return min(mons, key=lambda m: _point_to_rect_dist_sq(ipx, ipy, m.physical_rect))


def clamp_point_to_monitors(
    px: int,
    py: int,
    monitors: list[MonitorInfo] | None = None,
) -> tuple[int, int]:
    """将物理坐标钳制到有效显示器矩形内：已命中则原样返回，落在多屏死区则吸附至最近显示器边界。"""
    ipx, ipy = int(px), int(py)
    mons = list_monitors() if monitors is None else list(monitors)
    if not mons:
        return ipx, ipy

    valid_mons: list[MonitorInfo] = []
    for m in mons:
        r = m.physical_rect
        if r.width > 0 and r.height > 0:
            valid_mons.append(m)
            if r.left <= ipx < r.right and r.top <= ipy < r.bottom:
                return ipx, ipy

    if not valid_mons:
        return ipx, ipy

    nearest = min(valid_mons, key=lambda m: _point_to_rect_dist_sq(ipx, ipy, m.physical_rect))
    nr = nearest.physical_rect
    return (
        max(nr.left, min(nr.right - 1, ipx)),
        max(nr.top, min(nr.bottom - 1, ipy)),
    )


def get_monitor_for_hwnd(
    hwnd: int,
    monitors: list[MonitorInfo] | None = None,
) -> MonitorInfo:
    """按窗口矩形中心点（或 MonitorFromWindow）返回目标窗口所在显示器。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            try:
                res = macos_quartz.get_monitor_for_window_macos(hwnd, monitors)
            except TypeError:
                res = macos_quartz.get_monitor_for_window_macos(hwnd)
            if res is not None:
                return res
        except ImportError:
            pass
        mons = list_monitors() if monitors is None else list(monitors)
        if mons:
            return next((m for m in mons if m.is_primary), mons[0])
        return get_primary_monitor()
    enable_dpi_awareness()
    mons = list_monitors() if monitors is None else list(monitors)
    if not mons:
        return get_primary_monitor()

    if isinstance(hwnd, int) and hwnd > 0:
        user32 = _get_dll("user32")
        if user32 is not None:
            try:
                if user32.IsWindow(hwnd):
                    rc = RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        w = int(rc.right - rc.left)
                        h = int(rc.bottom - rc.top)
                        if w > 0 and h > 0 and rc.left > -30000 and rc.top > -30000:
                            cx = (int(rc.left) + int(rc.right)) // 2
                            cy = (int(rc.top) + int(rc.bottom)) // 2
                            return get_monitor_for_point(cx, cy, mons)

                    hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
                    if hmon:
                        minfo = MONITORINFOEXW()
                        minfo.cbSize = ctypes.sizeof(MONITORINFOEXW)
                        if user32.GetMonitorInfoW(hmon, ctypes.byref(minfo)):
                            dev_name = str(minfo.szDevice or "")
                            for m in mons:
                                if dev_name and (m.device_name == dev_name or m.device == dev_name):
                                    return m
                            cx = (int(minfo.rcMonitor.left) + int(minfo.rcMonitor.right)) // 2
                            cy = (int(minfo.rcMonitor.top) + int(minfo.rcMonitor.bottom)) // 2
                            return get_monitor_for_point(cx, cy, mons)
            except Exception:
                pass

    for m in mons:
        if m.is_primary:
            return m
    return mons[0]


def get_cursor_pos() -> tuple[int, int]:
    """获取当前物理像素鼠标坐标。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.get_cursor_pos_macos()
        except ImportError:
            return 0, 0
    enable_dpi_awareness()
    user32 = _get_dll("user32")
    if user32 is None:
        return 0, 0
    pt = POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _clamp_float(val: float, low: float, high: float) -> float:
    return max(low, min(high, val))


def norm_to_physical(nx: float, ny: float, target: Rect) -> tuple[int, int]:
    """将 [0, 1000] 归一化坐标精确映射并夹紧到目标矩形物理像素坐标。"""
    if target.width <= 0 or target.height <= 0:
        return target.left, target.top
    cnx = _clamp_float(float(nx), 0.0, 1000.0)
    cny = _clamp_float(float(ny), 0.0, 1000.0)
    px = round(target.left + (cnx / 1000.0) * (target.width - 1))
    py = round(target.top + (cny / 1000.0) * (target.height - 1))
    px = max(target.left, min(target.right - 1, int(px)))
    py = max(target.top, min(target.bottom - 1, int(py)))
    return px, py


def physical_to_norm(px: float, py: float, target: Rect) -> tuple[float, float]:
    """将物理像素坐标转换回 [0, 1000] 归一化坐标（保留 1 位小数）。"""
    if target.width <= 1 or target.height <= 1:
        return 0.0, 0.0
    nx = ((float(px) - target.left) / (target.width - 1)) * 1000.0
    ny = ((float(py) - target.top) / (target.height - 1)) * 1000.0
    return round(_clamp_float(nx, 0.0, 1000.0), 1), round(_clamp_float(ny, 0.0, 1000.0), 1)


def rect_to_norm(box: Rect, target: Rect) -> list[float]:
    """将物理像素包围盒转换为归一化 [x1, y1, x2, y2]。"""
    x1, y1 = physical_to_norm(box.left, box.top, target)
    x2, y2 = physical_to_norm(max(box.left, box.right - 1), max(box.top, box.bottom - 1), target)
    return [x1, y1, x2, y2]


def physical_to_sendinput_abs(px: int, py: int, virtual: Rect) -> tuple[int, int]:
    """将物理像素坐标映射为 Win32 SendInput 虚拟桌面绝对坐标 (0..65535)。"""
    vw = max(1, virtual.width - 1)
    vh = max(1, virtual.height - 1)
    cpx = max(virtual.left, min(virtual.right - 1, int(px)))
    cpy = max(virtual.top, min(virtual.bottom - 1, int(py)))
    abs_x = round(((cpx - virtual.left) / vw) * 65535.0)
    abs_y = round(((cpy - virtual.top) / vh) * 65535.0)
    return max(0, min(65535, int(abs_x))), max(0, min(65535, int(abs_y)))


def get_extended_frame_bounds(hwnd: int) -> Rect | None:
    """优先使用 DWMWA_EXTENDED_FRAME_BOUNDS 获取可见窗口边框（消除 7-8px 隐形阴影偏移），失败回退 GetWindowRect。"""
    if not hwnd:
        return None
    dwmapi = _get_dll("dwmapi")
    if dwmapi is not None:
        try:
            rect = RECT()
            hr = dwmapi.DwmGetWindowAttribute(
                hwnd,
                DWMWA_EXTENDED_FRAME_BOUNDS,
                ctypes.byref(rect),
                ctypes.sizeof(rect),
            )
            if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
                return Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass

    user32 = _get_dll("user32")
    if user32 is not None:
        try:
            rect = RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
        except Exception:
            pass
    return None
