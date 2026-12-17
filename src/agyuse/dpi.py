"""高 DPI 感知初始化、多显示器物理拓扑枚举与 norm_1000 <-> SendInput 坐标映射引擎。"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass

# Win32 GetSystemMetrics 虚拟桌面常量
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# MonitorFromPoint / DPI 查询常量
MONITOR_DEFAULTTOPRIMARY = 1
MDT_EFFECTIVE_DPI = 0
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)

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
        ("szDevice", wintypes.WCHAR * 32),
    ]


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
    """单个物理显示器的元数据与 DPI 信息。"""

    id: int
    device: str
    is_primary: bool
    physical_rect: Rect
    work_area: Rect
    dpi_x: int
    dpi_y: int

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
        }


def enable_dpi_awareness() -> str:
    """在进程最早期启用 Per-Monitor V2 DPI 感知（幂等）。"""
    global _DPI_INITIALIZED
    if _DPI_INITIALIZED:
        return "already_initialized"

    user32 = ctypes.windll.user32
    try:
        if user32.SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
            _DPI_INITIALIZED = True
            return "per_monitor_v2"
    except Exception:
        pass

    try:
        shcore = ctypes.windll.shcore
        if shcore.SetProcessDpiAwareness(2) == 0:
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
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    vx = int(user32.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(user32.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = int(user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    vh = int(user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    return Rect(vx, vy, vx + vw, vy + vh)


def list_monitors() -> list[MonitorInfo]:
    """枚举当前系统所有显示器及其物理分辨率与有效 DPI。"""
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    try:
        shcore = ctypes.windll.shcore
    except Exception:
        shcore = None

    monitors: list[MonitorInfo] = []
    MonitorEnumProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )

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

        idx = len(monitors)
        monitors.append(
            MonitorInfo(
                id=idx,
                device=info.szDevice,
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
            )
        )
        return True

    cb = MonitorEnumProc(_callback)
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
    return MonitorInfo(0, "PRIMARY", True, vr, vr, 96, 96)


def get_cursor_pos() -> tuple[int, int]:
    """获取当前物理像素鼠标坐标。"""
    enable_dpi_awareness()
    pt = POINT()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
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
