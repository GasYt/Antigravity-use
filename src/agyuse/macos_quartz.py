"""macOS (Darwin) Quartz/AppKit 底层显示器、窗口枚举、后台截图、输入注入与权限检测模块。

所有 PyObjC 导入均采用惰性/受保护方式，确保在 Windows/Linux 下导入本模块不报错，
并支持跨平台 Mock 单元测试。
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
import subprocess
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

from PIL import Image

from agyuse.dpi import MonitorInfo, Rect

logger = logging.getLogger(__name__)

# 受保护导入 PyObjC 框架，非 macOS 或未安装 PyObjC 时置为 None
try:
    import Quartz  # type: ignore[import-not-found]
except Exception:
    Quartz = None  # type: ignore[assignment]

try:
    import AppKit  # type: ignore[import-not-found]
except Exception:
    AppKit = None  # type: ignore[assignment]

try:
    import ApplicationServices  # type: ignore[import-not-found]
except Exception:
    ApplicationServices = None  # type: ignore[assignment]

try:
    import ScreenCaptureKit  # type: ignore[import-not-found]
except Exception:
    ScreenCaptureKit = None  # type: ignore[assignment]

_SCK_IMPORT_ATTEMPTED = False

# 延迟导入策略数据结构，避免循环依赖
from agyuse.policy import WindowInfo  # noqa: E402

_CLIPBOARD_LOCK = threading.Lock()

# _is_pid_root 线程安全 TTL 缓存：key 为 (pid, id(subprocess.check_output))，避免测试 monkeypatch 串台
_ORIG_CHECK_OUTPUT = subprocess.check_output
_PID_ROOT_CACHE_LOCK = threading.Lock()
_PID_ROOT_CACHE: dict[tuple[int, int], tuple[float, bool]] = {}
_PID_ROOT_CACHE_TTL_SEC = 60.0
_PID_ROOT_CACHE_MAX_SIZE = 512

# macOS 常见系统鉴权/高权限进程名（小写无 .app 后缀）
_ELEVATED_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "securityagent",
        "authorizationhost",
        "coreautha",
        "sudo",
    }
)

# macOS 虚拟键码映射表（CGKeyCode）
_MACOS_KEYCODES: dict[str, int] = {
    "a": 0x00,
    "s": 0x01,
    "d": 0x02,
    "f": 0x03,
    "h": 0x04,
    "g": 0x05,
    "z": 0x06,
    "x": 0x07,
    "c": 0x08,
    "v": 0x09,
    "b": 0x0B,
    "q": 0x0C,
    "w": 0x0D,
    "e": 0x0E,
    "r": 0x0F,
    "y": 0x10,
    "t": 0x11,
    "1": 0x12,
    "2": 0x13,
    "3": 0x14,
    "4": 0x15,
    "6": 0x16,
    "5": 0x17,
    "=": 0x18,
    "9": 0x19,
    "7": 0x1A,
    "-": 0x1B,
    "8": 0x1C,
    "0": 0x1D,
    "]": 0x1E,
    "o": 0x1F,
    "u": 0x20,
    "[": 0x21,
    "i": 0x22,
    "p": 0x23,
    "enter": 0x24,
    "return": 0x24,
    "l": 0x25,
    "j": 0x26,
    "'": 0x27,
    "k": 0x28,
    ";": 0x29,
    "\\": 0x2A,
    ",": 0x2B,
    "/": 0x2C,
    "n": 0x2D,
    "m": 0x2E,
    ".": 0x2F,
    "tab": 0x30,
    "space": 0x31,
    "`": 0x32,
    "backspace": 0x33,
    "esc": 0x35,
    "escape": 0x35,
    "cmd": 0x37,
    "command": 0x37,
    "win": 0x37,
    "lwin": 0x37,
    "rwin": 0x36,
    "meta": 0x37,
    "super": 0x37,
    "shift": 0x38,
    "lshift": 0x38,
    "rshift": 0x3C,
    "capslock": 0x39,
    "alt": 0x3A,
    "option": 0x3A,
    "menu": 0x3A,
    "lalt": 0x3A,
    "ralt": 0x3D,
    "ctrl": 0x3B,
    "control": 0x3B,
    "lctrl": 0x3B,
    "rctrl": 0x3E,
    "f17": 0x40,
    "f18": 0x4F,
    "f19": 0x50,
    "f20": 0x5A,
    "f5": 0x60,
    "f6": 0x61,
    "f7": 0x62,
    "f3": 0x63,
    "f8": 0x64,
    "f9": 0x65,
    "f11": 0x67,
    "f13": 0x69,
    "f16": 0x6A,
    "f14": 0x6B,
    "f10": 0x6D,
    "f12": 0x6F,
    "f15": 0x71,
    "help": 0x72,
    "home": 0x73,
    "pageup": 0x74,
    "delete": 0x75,
    "del": 0x75,
    "f4": 0x76,
    "end": 0x77,
    "f2": 0x78,
    "pagedown": 0x79,
    "f1": 0x7A,
    "left": 0x7B,
    "right": 0x7C,
    "down": 0x7D,
    "up": 0x7E,
}

# 修饰键左右双侧 CGKeyCode 分组（用于急停等热键轮询）
_MACOS_MODIFIER_KEYCODE_GROUPS: dict[str, tuple[int, ...]] = {
    "ctrl": (0x3B, 0x3E),
    "control": (0x3B, 0x3E),
    "alt": (0x3A, 0x3D),
    "option": (0x3A, 0x3D),
    "menu": (0x3A, 0x3D),
    "shift": (0x38, 0x3C),
    "cmd": (0x37, 0x36),
    "command": (0x37, 0x36),
    "win": (0x37, 0x36),
    "meta": (0x37, 0x36),
    "super": (0x37, 0x36),
}

# 需要附加 Shift 修饰键的常见 US ANSI 符号键 -> 基础键码映射
_MACOS_SHIFTED_SYMBOL_MAP: dict[str, int] = {
    "~": _MACOS_KEYCODES["`"],
    "!": _MACOS_KEYCODES["1"],
    "@": _MACOS_KEYCODES["2"],
    "#": _MACOS_KEYCODES["3"],
    "$": _MACOS_KEYCODES["4"],
    "%": _MACOS_KEYCODES["5"],
    "^": _MACOS_KEYCODES["6"],
    "&": _MACOS_KEYCODES["7"],
    "*": _MACOS_KEYCODES["8"],
    "(": _MACOS_KEYCODES["9"],
    ")": _MACOS_KEYCODES["0"],
    "_": _MACOS_KEYCODES["-"],
    "+": _MACOS_KEYCODES["="],
    "{": _MACOS_KEYCODES["["],
    "}": _MACOS_KEYCODES["]"],
    "|": _MACOS_KEYCODES["\\"],
    ":": _MACOS_KEYCODES[";"],
    '"': _MACOS_KEYCODES["'"],
    "<": _MACOS_KEYCODES[","],
    ">": _MACOS_KEYCODES["."],
    "?": _MACOS_KEYCODES["/"],
}

# macOS 纯文本粘贴板 UTI / PboardType（小写集合）
_MACOS_PLAIN_TEXT_TYPES: frozenset[str] = frozenset(
    {
        "public.utf8-plain-text",
        "public.utf16-plain-text",
        "public.plain-text",
        "nsstringpboardtype",
        "apple utf8-plain-text",
    }
)

# 三档物理动作调速参数内置回退表（与 config.SPEED_PROFILE_PARAMS 保持严格一致）
_DEFAULT_SPEED_PROFILE_PARAMS: dict[str, dict[str, float | int]] = {
    "deliberate": {
        "drag_steps": 18,
        "swipe_steps": 24,
        "step_sleep_sec": 0.008,
        "double_click_gap_sec": 0.030,
        "inter_step_sec": 0.140,
        "settle_scale": 1.5,
    },
    "balanced": {
        "drag_steps": 10,
        "swipe_steps": 16,
        "step_sleep_sec": 0.004,
        "double_click_gap_sec": 0.015,
        "inter_step_sec": 0.050,
        "settle_scale": 1.0,
    },
    "fast": {
        "drag_steps": 4,
        "swipe_steps": 8,
        "step_sleep_sec": 0.002,
        "double_click_gap_sec": 0.008,
        "inter_step_sec": 0.008,
        "settle_scale": 0.4,
    },
}


def _resolve_speed_profile_params(speed_profile: str | None) -> dict[str, float | int]:
    """优先从 config.get_speed_profile_params 读取调速参数，不可用时回退内置默认值。"""
    try:
        from agyuse import config as _config_mod

        getter = getattr(_config_mod, "get_speed_profile_params", None)
        if callable(getter):
            res = getter(speed_profile)
            if isinstance(res, dict) and res:
                return res
    except Exception:
        pass
    key = (speed_profile or "balanced").strip().lower()
    if key not in _DEFAULT_SPEED_PROFILE_PARAMS:
        key = "balanced"
    return dict(_DEFAULT_SPEED_PROFILE_PARAMS[key])


def _call_with_optional_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    failsafe: Any = None,
    speed_profile: str | None = None,
) -> Any:
    """仅当可选参数非空且目标函数签名支持时才透传，兼容测试极简 Mock。"""
    if failsafe is None and speed_profile is None:
        return fn(*args)
    extra: dict[str, Any] = {}
    try:
        params = inspect.signature(fn).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if failsafe is not None and ("failsafe" in params or has_var_kw):
            extra["failsafe"] = failsafe
        if speed_profile is not None and ("speed_profile" in params or has_var_kw):
            extra["speed_profile"] = speed_profile
    except (TypeError, ValueError):
        pass
    return fn(*args, **extra)


# 修饰键名称到 CGEventFlags 属性名与默认掩码的映射
_MODIFIER_FLAG_ATTRS: dict[str, tuple[str, int]] = {
    "cmd": ("kCGEventFlagMaskCommand", 0x00100000),
    "command": ("kCGEventFlagMaskCommand", 0x00100000),
    "win": ("kCGEventFlagMaskCommand", 0x00100000),
    "lwin": ("kCGEventFlagMaskCommand", 0x00100000),
    "rwin": ("kCGEventFlagMaskCommand", 0x00100000),
    "meta": ("kCGEventFlagMaskCommand", 0x00100000),
    "super": ("kCGEventFlagMaskCommand", 0x00100000),
    "ctrl": ("kCGEventFlagMaskControl", 0x00040000),
    "control": ("kCGEventFlagMaskControl", 0x00040000),
    "lctrl": ("kCGEventFlagMaskControl", 0x00040000),
    "rctrl": ("kCGEventFlagMaskControl", 0x00040000),
    "alt": ("kCGEventFlagMaskAlternate", 0x00080000),
    "option": ("kCGEventFlagMaskAlternate", 0x00080000),
    "menu": ("kCGEventFlagMaskAlternate", 0x00080000),
    "lalt": ("kCGEventFlagMaskAlternate", 0x00080000),
    "ralt": ("kCGEventFlagMaskAlternate", 0x00080000),
    "shift": ("kCGEventFlagMaskShift", 0x00020000),
    "lshift": ("kCGEventFlagMaskShift", 0x00020000),
    "rshift": ("kCGEventFlagMaskShift", 0x00020000),
}


def _quartz() -> Any | None:
    """获取 Quartz 模块（支持测试 monkeypatch 或惰性导入）。"""
    global Quartz
    if Quartz is not None:
        return Quartz
    try:
        import Quartz as q  # type: ignore[import-not-found]

        Quartz = q
        return q
    except Exception:
        return None


def _appkit() -> Any | None:
    """获取 AppKit 模块（支持测试 monkeypatch 或惰性导入）。"""
    global AppKit
    if AppKit is not None:
        return AppKit
    try:
        import AppKit as ak  # type: ignore[import-not-found]

        AppKit = ak
        return ak
    except Exception:
        return None


def _app_services() -> Any | None:
    """获取 ApplicationServices 模块（支持测试 monkeypatch 或惰性导入）。"""
    global ApplicationServices
    if ApplicationServices is not None:
        return ApplicationServices
    try:
        import ApplicationServices as aps  # type: ignore[import-not-found]

        ApplicationServices = aps
        return aps
    except Exception:
        return None


def _screencapturekit() -> Any | None:
    """获取 ScreenCaptureKit 模块（支持测试 monkeypatch 或零开销惰性探测）。"""
    global ScreenCaptureKit, _SCK_IMPORT_ATTEMPTED
    if ScreenCaptureKit is not None:
        return ScreenCaptureKit
    if _SCK_IMPORT_ATTEMPTED:
        return None
    _SCK_IMPORT_ATTEMPTED = True
    try:
        import ScreenCaptureKit as sck  # type: ignore[import-not-found]

        ScreenCaptureKit = sck
        return sck
    except Exception:
        return None


def _qconst(q: Any, name: str, default: Any = 0) -> Any:
    """安全读取 Quartz 常量，缺失时返回默认值。"""
    return getattr(q, name, default) if q is not None else default


def _normalize_macos_process_name(name: str) -> str:
    """将 macOS 应用名或路径归一化为小写应用名（移除 .app 后缀）。"""
    raw = (name or "").strip().replace("\\", "/")
    if not raw:
        return ""
    base = raw.rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".app"):
        base = base[:-4]
    return base


def _extract_rect_coords(rect_obj: Any) -> tuple[int, int, int, int]:
    """从 CGRect（对象或 dict）提取 (left, top, width, height)。"""
    if rect_obj is None:
        return 0, 0, 0, 0
    if isinstance(rect_obj, Mapping):
        x = int(round(float(rect_obj.get("X", rect_obj.get("x", 0)) or 0)))
        y = int(round(float(rect_obj.get("Y", rect_obj.get("y", 0)) or 0)))
        w = int(round(float(rect_obj.get("Width", rect_obj.get("width", 0)) or 0)))
        h = int(round(float(rect_obj.get("Height", rect_obj.get("height", 0)) or 0)))
        return x, y, w, h
    origin = getattr(rect_obj, "origin", None)
    size = getattr(rect_obj, "size", None)
    if origin is not None and size is not None:
        x = int(round(float(getattr(origin, "x", 0) or 0)))
        y = int(round(float(getattr(origin, "y", 0) or 0)))
        w = int(round(float(getattr(size, "width", 0) or 0)))
        h = int(round(float(getattr(size, "height", 0) or 0)))
        return x, y, w, h
    if isinstance(rect_obj, (tuple, list)) and len(rect_obj) == 2:
        ox, oy = rect_obj[0]
        sw, sh = rect_obj[1]
        return int(round(float(ox))), int(round(float(oy))), int(round(float(sw))), int(round(float(sh)))
    return 0, 0, 0, 0


def clear_pid_root_cache() -> None:
    """清空 _is_pid_root 线程安全缓存。"""
    with _PID_ROOT_CACHE_LOCK:
        _PID_ROOT_CACHE.clear()


def _is_pid_root(pid: int) -> bool:
    """检测指定 PID 是否以 root (UID == 0) 运行（带 60s TTL 线程安全缓存）。"""
    if pid <= 0:
        return False
    pid_int = int(pid)
    check_fn = subprocess.check_output
    if pid_int == os.getpid() and check_fn is _ORIG_CHECK_OUTPUT:
        return bool(hasattr(os, "geteuid") and os.geteuid() == 0)

    cache_key = (pid_int, id(check_fn))
    now = time.monotonic()
    with _PID_ROOT_CACHE_LOCK:
        cached = _PID_ROOT_CACHE.get(cache_key)
        if cached is not None and (now - cached[0]) < _PID_ROOT_CACHE_TTL_SEC:
            return cached[1]

    is_root = False
    try:
        out = check_fn(
            ["ps", "-o", "uid=", "-p", str(pid_int)],
            stderr=subprocess.DEVNULL,
            timeout=0.5,
            text=True,
        ).strip()
        if out and int(out) == 0:
            is_root = True
    except Exception:
        is_root = False

    now_done = time.monotonic()
    with _PID_ROOT_CACHE_LOCK:
        if len(_PID_ROOT_CACHE) >= _PID_ROOT_CACHE_MAX_SIZE:
            expired_keys = [
                k
                for k, (ts, _) in _PID_ROOT_CACHE.items()
                if (now_done - ts) >= _PID_ROOT_CACHE_TTL_SEC
            ]
            for k in expired_keys:
                _PID_ROOT_CACHE.pop(k, None)
            if len(_PID_ROOT_CACHE) >= _PID_ROOT_CACHE_MAX_SIZE:
                oldest_key = min(_PID_ROOT_CACHE, key=lambda k: _PID_ROOT_CACHE[k][0])
                _PID_ROOT_CACHE.pop(oldest_key, None)
        _PID_ROOT_CACHE[cache_key] = (now_done, is_root)
    return is_root


def check_macos_permissions(prompt: bool = False) -> dict[str, bool]:
    """检测 macOS TCC 权限（辅助功能 Accessibility 与屏幕录制 Screen Recording）。"""
    accessibility_ok = False
    screen_ok = False

    aps = _app_services()
    q = _quartz()

    # 1. 检测辅助功能权限
    ax_opts_fn = getattr(aps, "AXIsProcessTrustedWithOptions", None) or getattr(
        q, "AXIsProcessTrustedWithOptions", None
    )
    if callable(ax_opts_fn):
        try:
            prompt_key = (
                getattr(aps, "kAXTrustedCheckOptionPrompt", None)
                or getattr(q, "kAXTrustedCheckOptionPrompt", None)
                or "AXTrustedCheckOptionPrompt"
            )
            accessibility_ok = bool(ax_opts_fn({prompt_key: bool(prompt)}))
        except Exception:
            accessibility_ok = False
    else:
        ax_fn = getattr(aps, "AXIsProcessTrusted", None) or getattr(q, "AXIsProcessTrusted", None)
        if callable(ax_fn):
            try:
                accessibility_ok = bool(ax_fn())
            except Exception:
                accessibility_ok = False

    # 2. 检测屏幕录制权限
    preflight_fn = getattr(q, "CGPreflightScreenCaptureAccess", None)
    if callable(preflight_fn):
        try:
            screen_ok = bool(preflight_fn())
        except Exception:
            screen_ok = False
        if not screen_ok and prompt:
            req_fn = getattr(q, "CGRequestScreenCaptureAccess", None)
            if callable(req_fn):
                try:
                    screen_ok = bool(req_fn())
                except Exception:
                    screen_ok = False

    return {
        "accessibility": bool(accessibility_ok),
        "screen_recording": bool(screen_ok),
    }


def enable_dpi_awareness_macos() -> str:
    """macOS Quartz 天然使用全局逻辑点坐标系，返回平台标识。"""
    return "macos_quartz_points"


def _get_active_display_ids(q: Any) -> list[int]:
    """兼容 PyObjC 返回格式枚举活跃显示器 ID 列表。"""
    fn = getattr(q, "CGGetActiveDisplayList", None)
    if not callable(fn):
        return []
    try:
        res = fn(32, None, None)
    except TypeError:
        try:
            res = fn()
        except Exception:
            return []
    except Exception:
        return []

    if isinstance(res, tuple):
        # PyObjC 典型签名返回 (err, displays, count) 或 (displays, count)
        if len(res) == 3:
            err, displays, count = res
            if err not in (0, None):
                return []
            return [int(d) for d in list(displays)[: int(count)]]
        if len(res) == 2:
            displays, count = res
            return [int(d) for d in list(displays)[: int(count)]]
    if isinstance(res, (list, tuple)):
        return [int(d) for d in res]
    return []


def list_monitors_macos() -> list[MonitorInfo]:
    """枚举当前 macOS 所有活跃显示器及其逻辑矩形、刷新率与 Retina DPI。"""
    q = _quartz()
    if q is None:
        return []

    display_ids = _get_active_display_ids(q)
    if not display_ids:
        return []

    ak = _appkit()
    ns_screens: list[Any] = []
    if ak is not None:
        try:
            ns_screen_cls = getattr(ak, "NSScreen", None)
            if ns_screen_cls is not None and callable(getattr(ns_screen_cls, "screens", None)):
                ns_screens = list(ns_screen_cls.screens() or [])
        except Exception:
            ns_screens = []

    monitors: list[MonitorInfo] = []
    primary_height = 0
    raw_entries: list[dict[str, Any]] = []

    for idx, did in enumerate(display_ids):
        bounds_fn = getattr(q, "CGDisplayBounds", None)
        x, y, w, h = _extract_rect_coords(bounds_fn(did)) if callable(bounds_fn) else (0, 0, 0, 0)
        if w <= 0 or h <= 0:
            continue

        is_main_fn = getattr(q, "CGDisplayIsMain", None)
        is_primary = bool(is_main_fn(did)) if callable(is_main_fn) else (x == 0 and y == 0)
        if is_primary:
            primary_height = h

        pix_wide_fn = getattr(q, "CGDisplayPixelsWide", None)
        pix_w = int(pix_wide_fn(did)) if callable(pix_wide_fn) else w
        scale_factor = (float(pix_w) / float(w)) if (w > 0 and pix_w > 0) else 1.0
        dpi = max(96, int(round(96.0 * scale_factor)))

        refresh_hz = 60
        copy_mode_fn = getattr(q, "CGDisplayCopyDisplayMode", None)
        mode_hz_fn = getattr(q, "CGDisplayModeGetRefreshRate", None)
        if callable(copy_mode_fn) and callable(mode_hz_fn):
            try:
                mode = copy_mode_fn(did)
                if mode is not None:
                    hz = int(round(float(mode_hz_fn(mode) or 0)))
                    if hz > 1:
                        refresh_hz = hz
            except Exception:
                pass

        raw_entries.append(
            {
                "idx": idx,
                "did": did,
                "rect": Rect(x, y, x + w, y + h),
                "is_primary": is_primary,
                "dpi": dpi,
                "refresh_hz": refresh_hz,
            }
        )

    if not raw_entries:
        return []
    if primary_height <= 0:
        primary_height = raw_entries[0]["rect"].height

    # 匹配 NSScreen visibleFrame 以计算工作区（Cocoa 原点位于主屏左下角，需翻转 Y 轴）
    screen_work_map: dict[int, Rect] = {}
    for scr in ns_screens:
        try:
            desc = scr.deviceDescription() if callable(getattr(scr, "deviceDescription", None)) else {}
            scr_num = int(desc.get("NSScreenNumber", 0) or 0) if isinstance(desc, Mapping) else 0
            vf = scr.visibleFrame() if callable(getattr(scr, "visibleFrame", None)) else None
            if scr_num and vf is not None:
                vx, vy, vw, vh = _extract_rect_coords(vf)
                top = int(primary_height - (vy + vh))
                screen_work_map[scr_num] = Rect(vx, top, vx + vw, top + vh)
        except Exception:
            continue

    for idx, item in enumerate(raw_entries):
        did = item["did"]
        rect = item["rect"]
        work_area = screen_work_map.get(did, rect)
        dev_name = f"Display-{did}"
        monitors.append(
            MonitorInfo(
                id=idx,
                device=dev_name,
                is_primary=item["is_primary"],
                physical_rect=rect,
                work_area=work_area,
                dpi_x=item["dpi"],
                dpi_y=item["dpi"],
                refresh_hz=item["refresh_hz"],
                device_name=dev_name,
            )
        )
    return monitors


def get_virtual_screen_rect_macos() -> Rect:
    """获取跨所有 macOS 显示器的虚拟桌面逻辑点矩形。"""
    mons = list_monitors_macos()
    if not mons:
        return Rect(0, 0, 0, 0)
    left = min(m.physical_rect.left for m in mons)
    top = min(m.physical_rect.top for m in mons)
    right = max(m.physical_rect.right for m in mons)
    bottom = max(m.physical_rect.bottom for m in mons)
    return Rect(left, top, right, bottom)


def _point_to_rect_dist_sq(px: int, py: int, rect: Rect) -> int:
    max_x = max(rect.left, rect.right - 1)
    max_y = max(rect.top, rect.bottom - 1)
    dx = rect.left - px if px < rect.left else (px - max_x if px > max_x else 0)
    dy = rect.top - py if py < rect.top else (py - max_y if py > max_y else 0)
    return dx * dx + dy * dy


def get_monitor_for_window_macos(
    hwnd: int,
    monitors: list[MonitorInfo] | None = None,
) -> MonitorInfo:
    """根据窗口中心点定位所在 macOS 显示器（支持复用已枚举 monitors），未找到时返回主显示器。"""
    mons = list_monitors_macos() if monitors is None else list(monitors)
    if not mons:
        return MonitorInfo(0, "PRIMARY", True, Rect(0, 0, 0, 0), Rect(0, 0, 0, 0), 96, 96, 60, "PRIMARY")

    # 定位窗口矩形无需前台应用 PID；若 get_window_info_macos 未被单参 Mock 替换则传入 fg_hwnd=0 跳过系统查询
    if get_window_info_macos is _ORIG_GET_WINDOW_INFO_MACOS:
        win = get_window_info_macos(hwnd, fg_hwnd=0)
    else:
        win = get_window_info_macos(hwnd)
    if win is not None and win.rect.width > 0 and win.rect.height > 0:
        cx = (win.rect.left + win.rect.right) // 2
        cy = (win.rect.top + win.rect.bottom) // 2
        for m in mons:
            r = m.physical_rect
            if r.left <= cx < r.right and r.top <= cy < r.bottom:
                return m
        return min(mons, key=lambda m: _point_to_rect_dist_sq(cx, cy, m.physical_rect))

    for m in mons:
        if m.is_primary:
            return m
    return mons[0]


def get_cursor_pos_macos() -> tuple[int, int]:
    """获取当前鼠标全局逻辑点坐标。"""
    q = _quartz()
    if q is None:
        return 0, 0
    ev_create = getattr(q, "CGEventCreate", None)
    ev_loc = getattr(q, "CGEventGetLocation", None)
    if not callable(ev_create) or not callable(ev_loc):
        return 0, 0
    try:
        ev = ev_create(None)
        if ev is None:
            return 0, 0
        pt = ev_loc(ev)
        return int(round(float(getattr(pt, "x", 0) or 0))), int(round(float(getattr(pt, "y", 0) or 0)))
    except Exception:
        return 0, 0


def _get_frontmost_pid() -> int:
    """获取当前前台应用的 PID。"""
    ak = _appkit()
    if ak is None:
        return 0
    try:
        ws_cls = getattr(ak, "NSWorkspace", None)
        if ws_cls is None:
            return 0
        ws = ws_cls.sharedWorkspace()
        app = ws.frontmostApplication() if ws is not None else None
        if app is None:
            return 0
        return int(app.processIdentifier())
    except Exception:
        return 0


def _list_top_windows_macos_impl(
    include_minimized: bool = False,
    process_filter: str | None = None,
    *,
    resolve_fg: bool = True,
) -> list[WindowInfo]:
    """枚举当前 macOS 顶层窗口内部实现，支持按需跳过前台 PID 查询。"""
    q = _quartz()
    if q is None:
        return []

    copy_fn = getattr(q, "CGWindowListCopyWindowInfo", None)
    if not callable(copy_fn):
        return []

    opt_onscreen = _qconst(q, "kCGWindowListOptionOnScreenOnly", 1)
    opt_all = _qconst(q, "kCGWindowListOptionAll", 0)
    opt_excl_desktop = _qconst(q, "kCGWindowListExcludeDesktopElements", 16)
    null_wid = _qconst(q, "kCGNullWindowID", 0)

    options = (opt_all if include_minimized else opt_onscreen) | opt_excl_desktop
    try:
        raw_list = copy_fn(options, null_wid)
    except Exception:
        return []
    if not raw_list:
        return []

    k_num = _qconst(q, "kCGWindowNumber", "kCGWindowNumber")
    k_pid = _qconst(q, "kCGWindowOwnerPID", "kCGWindowOwnerPID")
    k_owner = _qconst(q, "kCGWindowOwnerName", "kCGWindowOwnerName")
    k_name = _qconst(q, "kCGWindowName", "kCGWindowName")
    k_bounds = _qconst(q, "kCGWindowBounds", "kCGWindowBounds")
    k_layer = _qconst(q, "kCGWindowLayer", "kCGWindowLayer")
    k_onscreen = _qconst(q, "kCGWindowIsOnscreen", "kCGWindowIsOnscreen")

    flt = (process_filter or "").strip().lower()
    fg_pid = _get_frontmost_pid() if resolve_fg else 0
    fg_assigned = False
    uid_cache: dict[int, bool] = {}
    results: list[WindowInfo] = []

    for entry in raw_list:
        if not isinstance(entry, Mapping):
            continue
        hwnd = int(entry.get(k_num, 0) or 0)
        pid = int(entry.get(k_pid, 0) or 0)
        if hwnd <= 0 or pid <= 0:
            continue

        owner_raw = str(entry.get(k_owner, "") or "")
        proc = _normalize_macos_process_name(owner_raw)
        if flt and flt not in proc:
            continue
        title = str(entry.get(k_name, "") or "")
        layer = int(entry.get(k_layer, 0) or 0)

        # 仅保留常规应用窗口 (layer == 0) 与系统鉴权窗口
        if layer != 0 and proc not in _ELEVATED_PROCESS_NAMES:
            continue

        is_onscreen = bool(entry.get(k_onscreen, True))
        is_minimized = not is_onscreen
        if not include_minimized and is_minimized:
            continue

        x, y, w, h = _extract_rect_coords(entry.get(k_bounds))
        if w <= 0 or h <= 0:
            continue

        if pid not in uid_cache:
            uid_cache[pid] = (proc in _ELEVATED_PROCESS_NAMES) or _is_pid_root(pid)
        is_elevated = uid_cache[pid]

        is_fg = False
        if fg_pid > 0 and pid == fg_pid and not fg_assigned and not is_minimized:
            is_fg = True
            fg_assigned = True

        results.append(
            WindowInfo(
                hwnd=hwnd,
                pid=pid,
                process=proc,
                title=title,
                rect=Rect(x, y, x + w, y + h),
                is_foreground=is_fg,
                is_minimized=is_minimized,
                is_elevated=is_elevated,
            )
        )
    return results


def list_top_windows_macos(
    include_minimized: bool = False,
    process_filter: str | None = None,
) -> list[WindowInfo]:
    """枚举当前 macOS 顶层窗口（使用 kCGWindowNumber 作为 hwnd）。"""
    return _list_top_windows_macos_impl(
        include_minimized=include_minimized,
        process_filter=process_filter,
        resolve_fg=True,
    )


_ORIG_LIST_TOP_WINDOWS_MACOS = list_top_windows_macos


def get_foreground_window_info_macos() -> WindowInfo | None:
    """获取当前前台窗口元数据。"""
    wins = list_top_windows_macos(include_minimized=False)
    for w in wins:
        if w.is_foreground:
            return w
    fg_pid = _get_frontmost_pid()
    if fg_pid > 0:
        for w in wins:
            if w.pid == fg_pid:
                return w
    return None


def get_window_info_macos(hwnd: int, fg_hwnd: int | None = None) -> WindowInfo | None:
    """根据 kCGWindowNumber 获取窗口元数据，支持复用已知前台窗口句柄避免重复系统查询。"""
    if not isinstance(hwnd, int) or hwnd <= 0:
        return None
    if fg_hwnd is not None and list_top_windows_macos is _ORIG_LIST_TOP_WINDOWS_MACOS:
        wins = _list_top_windows_macos_impl(include_minimized=True, resolve_fg=False)
    else:
        wins = list_top_windows_macos(include_minimized=True)
    for w in wins:
        if w.hwnd == hwnd:
            if fg_hwnd is not None:
                return replace(w, is_foreground=(w.hwnd == int(fg_hwnd) and not w.is_minimized))
            return w
    return None


_ORIG_GET_WINDOW_INFO_MACOS = get_window_info_macos


def get_window_at_point_macos(x: int, y: int) -> WindowInfo | None:
    """按全局逻辑点坐标从前到后命中顶层可见窗口。"""
    ix, iy = int(x), int(y)
    for w in list_top_windows_macos(include_minimized=False):
        r = w.rect
        if r.left <= ix < r.right and r.top <= iy < r.bottom:
            return w
    return None


def _cgimage_to_pil(cg_img: Any, q: Any | None = None) -> Image.Image | None:
    """将 Quartz CGImageRef 安全转换为 PIL RGB Image。"""
    if cg_img is None:
        return None
    if isinstance(cg_img, Image.Image):
        return cg_img.convert("RGB")
    q_mod = q if q is not None else _quartz()
    if q_mod is None:
        return None
    try:
        width = int(q_mod.CGImageGetWidth(cg_img))
        height = int(q_mod.CGImageGetHeight(cg_img))
        if width <= 0 or height <= 0:
            return None
        bytes_per_row = int(q_mod.CGImageGetBytesPerRow(cg_img))
        provider = q_mod.CGImageGetDataProvider(cg_img)
        if provider is None:
            return None
        data = q_mod.CGDataProviderCopyData(provider)
        if data is None:
            return None
        raw_bytes = bytes(data)
        rgba = Image.frombuffer("RGBA", (width, height), raw_bytes, "raw", "BGRA", bytes_per_row, 1)
        try:
            return rgba.convert("RGB")
        finally:
            try:
                rgba.close()
            except Exception:
                pass
    except Exception:
        return None


def _try_screencapturekit_window_image(window_id: int) -> Image.Image | None:
    """优先使用 macOS 14/15+ ScreenCaptureKit (SCScreenshotManager) 无感抓取单窗口图像。"""
    if not isinstance(window_id, int) or window_id <= 0:
        return None

    # 无屏幕录制 TCC 权限时 < 1ms 快速短路，避免 SCShareableContent 卡满 1.2s 超时或触发系统弹窗
    q = _quartz()
    preflight_fn = getattr(q, "CGPreflightScreenCaptureAccess", None)
    if callable(preflight_fn):
        try:
            if not bool(preflight_fn()):
                return None
        except Exception:
            return None

    sck = _screencapturekit()
    if sck is None:
        return None

    screenshot_mgr = getattr(sck, "SCScreenshotManager", None)
    shareable_cls = getattr(sck, "SCShareableContent", None)
    filter_cls = getattr(sck, "SCContentFilter", None)
    config_cls = getattr(sck, "SCStreamConfiguration", None)
    if screenshot_mgr is None or shareable_cls is None or filter_cls is None or config_cls is None:
        return None

    get_content_fn = getattr(
        shareable_cls,
        "getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_",
        None,
    )
    capture_fn = getattr(
        screenshot_mgr,
        "captureImageWithFilter_configuration_completionHandler_",
        None,
    )
    if not callable(get_content_fn) or not callable(capture_fn):
        return None

    content_box: dict[str, Any] = {"content": None, "error": None}
    img_box: dict[str, Any] = {"cg_image": None, "error": None}
    try:
        content_event = threading.Event()

        def _on_content(content: Any, error: Any) -> None:
            content_box["content"] = content
            content_box["error"] = error
            content_event.set()

        get_content_fn(True, False, _on_content)
        if not content_event.wait(timeout=1.2):
            return None
        if content_box["error"] is not None or content_box["content"] is None:
            return None

        content = content_box["content"]
        wins_attr = getattr(content, "windows", None)
        sc_windows = wins_attr() if callable(wins_attr) else wins_attr
        if not sc_windows:
            return None

        target_sc_win = None
        for sc_win in sc_windows:
            try:
                wid_attr = getattr(sc_win, "windowID", None)
                wid_val = wid_attr() if callable(wid_attr) else wid_attr
                if int(wid_val or 0) == int(window_id):
                    target_sc_win = sc_win
                    break
            except Exception:
                continue
        if target_sc_win is None:
            return None

        alloc_fn = getattr(filter_cls, "alloc", None)
        if callable(alloc_fn):
            content_filter = alloc_fn().initWithDesktopIndependentWindow_(target_sc_win)
        else:
            content_filter = filter_cls(target_sc_win)
        if content_filter is None:
            return None

        cfg_alloc = getattr(config_cls, "alloc", None)
        stream_cfg = cfg_alloc().init() if callable(cfg_alloc) else config_cls()
        if stream_cfg is None:
            return None

        set_shows_cursor = getattr(stream_cfg, "setShowsCursor_", None)
        if callable(set_shows_cursor):
            set_shows_cursor(False)
        set_captures_audio = getattr(stream_cfg, "setCapturesAudio_", None)
        if callable(set_captures_audio):
            set_captures_audio(False)

        frame_attr = getattr(target_sc_win, "frame", None)
        frame_obj = frame_attr() if callable(frame_attr) else frame_attr
        _, _, fw, fh = _extract_rect_coords(frame_obj)
        if fw > 0 and fh > 0:
            scale = 1.0
            pps_attr = getattr(target_sc_win, "pointPixelScale", None)
            if pps_attr is not None:
                try:
                    pps_val = pps_attr() if callable(pps_attr) else pps_attr
                    if pps_val is not None:
                        scale = float(pps_val)
                except Exception:
                    scale = 1.0
            else:
                try:
                    mon = get_monitor_for_window_macos(int(window_id))
                    if mon is not None and getattr(mon, "dpi_x", 96) > 0:
                        scale = float(mon.dpi_x) / 96.0
                except Exception:
                    scale = 1.0
            scale = max(1.0, min(3.0, float(scale)))
            set_w = getattr(stream_cfg, "setWidth_", None)
            set_h = getattr(stream_cfg, "setHeight_", None)
            if callable(set_w) and callable(set_h):
                set_w(int(round(fw * scale)))
                set_h(int(round(fh * scale)))

        img_event = threading.Event()

        def _on_image(cg_image: Any, error: Any) -> None:
            img_box["cg_image"] = cg_image
            img_box["error"] = error
            img_event.set()

        capture_fn(content_filter, stream_cfg, _on_image)
        if not img_event.wait(timeout=1.2):
            return None
        if img_box["error"] is not None or img_box["cg_image"] is None:
            return None

        return _cgimage_to_pil(img_box["cg_image"], _quartz())
    except Exception:
        return None
    finally:
        content_box.clear()
        img_box.clear()


def capture_window_quartz(hwnd: int) -> Image.Image | None:
    """抓取无遮挡后台单窗口图像（macOS 14+ 优先 ScreenCaptureKit，不可用时无缝回退 CGWindowListCreateImage）。"""
    if not isinstance(hwnd, int) or hwnd <= 0:
        return None

    sck_img = _try_screencapturekit_window_image(int(hwnd))
    if sck_img is not None:
        return sck_img

    q = _quartz()
    if q is None:
        return None

    create_img = getattr(q, "CGWindowListCreateImage", None)
    if not callable(create_img):
        return None

    cg_rect_null = _qconst(q, "CGRectNull", ((0, 0), (0, 0)))
    opt_incl = _qconst(q, "kCGWindowListOptionIncludingWindow", 8)
    img_opt = _qconst(q, "kCGWindowImageBoundsIgnoreFraming", 1)

    try:
        cg_img = create_img(cg_rect_null, opt_incl, int(hwnd), img_opt)
    except Exception:
        return None
    return _cgimage_to_pil(cg_img, q)


capture_window_macos = capture_window_quartz


def _check_failsafe(failsafe: Any, action_name: str) -> None:
    if failsafe is None:
        return
    raise_fn = getattr(failsafe, "raise_if_tripped", None)
    if callable(raise_fn):
        raise_fn()
    if callable(getattr(failsafe, "is_tripped", None)) and failsafe.is_tripped():
        raise RuntimeError(f"Failsafe 急停已激活，已中止 {action_name}。")


def _sleep_with_failsafe(duration_sec: float, failsafe: Any, action_name: str) -> None:
    if duration_sec <= 0.0:
        _check_failsafe(failsafe, action_name)
        return
    if failsafe is None:
        time.sleep(duration_sec)
        return
    sleep_fn = getattr(failsafe, "sleep_unless_tripped", None)
    if callable(sleep_fn):
        if not sleep_fn(duration_sec):
            raise RuntimeError(f"Failsafe 急停已激活，已中止 {action_name}。")
        return
    deadline = time.monotonic() + duration_sec
    while True:
        _check_failsafe(failsafe, action_name)
        left = deadline - time.monotonic()
        if left <= 0.0:
            return
        time.sleep(min(0.025, left))


def _post_mouse_event(q: Any, event_type: Any, x: int, y: int, button: Any, click_state: int = 1) -> None:
    ev = q.CGEventCreateMouseEvent(None, event_type, (float(x), float(y)), button)
    if ev is None:
        return
    if click_state > 1:
        set_field = getattr(q, "CGEventSetIntegerValueField", None)
        field_id = _qconst(q, "kCGMouseEventClickState", 1)
        if callable(set_field):
            set_field(ev, field_id, int(click_state))
    q.CGEventPost(_qconst(q, "kCGHIDEventTap", 0), ev)


def _mouse_constants(q: Any, button: str) -> tuple[Any, Any, Any, Any]:
    btn = (button or "left").strip().lower()
    if btn == "right":
        return (
            _qconst(q, "kCGMouseButtonRight", 1),
            _qconst(q, "kCGEventRightMouseDown", 3),
            _qconst(q, "kCGEventRightMouseUp", 4),
            _qconst(q, "kCGEventRightMouseDragged", 7),
        )
    if btn == "middle":
        return (
            _qconst(q, "kCGMouseButtonCenter", 2),
            _qconst(q, "kCGEventOtherMouseDown", 25),
            _qconst(q, "kCGEventOtherMouseUp", 26),
            _qconst(q, "kCGEventOtherMouseDragged", 27),
        )
    return (
        _qconst(q, "kCGMouseButtonLeft", 0),
        _qconst(q, "kCGEventLeftMouseDown", 1),
        _qconst(q, "kCGEventLeftMouseUp", 2),
        _qconst(q, "kCGEventLeftMouseDragged", 6),
    )


def move_physical_macos(x: int, y: int, speed_profile: str | None = None) -> None:
    """移动鼠标到全局逻辑点坐标（保持单事件瞬移语义，不阻塞睡眠）。"""
    _ = speed_profile
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 move_physical_macos。")
    _post_mouse_event(
        q,
        _qconst(q, "kCGEventMouseMoved", 5),
        int(x),
        int(y),
        _qconst(q, "kCGMouseButtonLeft", 0),
    )


def click_physical_macos(
    x: int,
    y: int,
    button: str = "left",
    double: bool = False,
    *,
    clicks: int | None = None,
    speed_profile: str | None = None,
) -> None:
    """在指定全局逻辑点坐标执行单击或双击（支持三档物理调速的双击间隔）。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 click_physical_macos。")
    if clicks is not None:
        double = bool(int(clicks) >= 2)
    cg_btn, ev_down, ev_up, _ = _mouse_constants(q, button)
    _post_mouse_event(q, _qconst(q, "kCGEventMouseMoved", 5), int(x), int(y), cg_btn)
    _post_mouse_event(q, ev_down, int(x), int(y), cg_btn, click_state=1)
    _post_mouse_event(q, ev_up, int(x), int(y), cg_btn, click_state=1)
    if double:
        gap_sec = float(_resolve_speed_profile_params(speed_profile).get("double_click_gap_sec", 0.015))
        time.sleep(gap_sec)
        _post_mouse_event(q, ev_down, int(x), int(y), cg_btn, click_state=2)
        _post_mouse_event(q, ev_up, int(x), int(y), cg_btn, click_state=2)


def drag_physical_macos(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    button: str = "left",
    duration_ms: int = 220,
    failsafe: Any = None,
    on_step: Callable[[int, int], None] | None = None,
    speed_profile: str | None = None,
) -> None:
    """从起点平滑拖拽到终点（支持 Failsafe 急停中止并释放鼠标，以及三档物理调速）。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 drag_physical_macos。")
    params = _resolve_speed_profile_params(speed_profile)
    settle_scale = float(params.get("settle_scale", 1.0))
    cg_btn, ev_down, ev_up, ev_drag = _mouse_constants(q, button)
    n_steps = max(2, int(params.get("drag_steps", 10)))
    scaled_ms = max(20, int(round(max(40, int(duration_ms)) * settle_scale)))
    step_delay = max(0.001, (scaled_ms / 1000.0) / n_steps)

    _check_failsafe(failsafe, "drag")
    _post_mouse_event(q, _qconst(q, "kCGEventMouseMoved", 5), int(sx), int(sy), cg_btn)
    _sleep_with_failsafe(0.005 * settle_scale, failsafe, "drag")
    _check_failsafe(failsafe, "drag")
    _post_mouse_event(q, ev_down, int(sx), int(sy), cg_btn)
    try:
        for i in range(1, n_steps + 1):
            _check_failsafe(failsafe, "drag")
            ix = round(sx + (ex - sx) * (i / n_steps))
            iy = round(sy + (ey - sy) * (i / n_steps))
            _post_mouse_event(q, ev_drag, ix, iy, cg_btn)
            if callable(on_step):
                try:
                    on_step(int(ix), int(iy))
                except Exception:
                    pass
            _sleep_with_failsafe(step_delay, failsafe, "drag")
    finally:
        _post_mouse_event(q, ev_up, int(ex), int(ey), cg_btn)


def long_press_physical_macos(
    x: int,
    y: int,
    duration_ms: int = 650,
    failsafe: Any = None,
) -> None:
    """在指定坐标执行长按。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 long_press_physical_macos。")
    ms = max(150, min(5000, int(duration_ms)))
    cg_btn, ev_down, ev_up, _ = _mouse_constants(q, "left")

    _check_failsafe(failsafe, "long_press")
    _post_mouse_event(q, _qconst(q, "kCGEventMouseMoved", 5), int(x), int(y), cg_btn)
    _sleep_with_failsafe(0.015, failsafe, "long_press")
    _check_failsafe(failsafe, "long_press")
    _post_mouse_event(q, ev_down, int(x), int(y), cg_btn)
    try:
        _sleep_with_failsafe(ms / 1000.0, failsafe, "long_press")
    finally:
        _post_mouse_event(q, ev_up, int(x), int(y), cg_btn)


def swipe_physical_macos(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    duration_ms: int = 280,
    failsafe: Any = None,
    on_step: Callable[[int, int], None] | None = None,
    speed_profile: str | None = None,
) -> None:
    """执行平滑缓动滑屏手势（支持 Failsafe 急停与三档物理调速）。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 swipe_physical_macos。")
    params = _resolve_speed_profile_params(speed_profile)
    settle_scale = float(params.get("settle_scale", 1.0))
    min_ms = 40 if speed_profile is not None else 80
    ms = max(min_ms, min(3000, int(round(int(duration_ms) * settle_scale))))
    n_steps = max(6, min(40, int(params.get("swipe_steps", 16))))
    step_delay = (ms / 1000.0) / n_steps
    cg_btn, ev_down, ev_up, ev_drag = _mouse_constants(q, "left")

    _check_failsafe(failsafe, "swipe")
    _post_mouse_event(q, _qconst(q, "kCGEventMouseMoved", 5), int(sx), int(sy), cg_btn)
    _sleep_with_failsafe(0.015 * settle_scale, failsafe, "swipe")
    _check_failsafe(failsafe, "swipe")
    _post_mouse_event(q, ev_down, int(sx), int(sy), cg_btn)
    try:
        for i in range(1, n_steps + 1):
            _check_failsafe(failsafe, "swipe")
            t = i / n_steps
            ease = 3.0 * t * t - 2.0 * t * t * t
            ix = round(sx + (ex - sx) * ease)
            iy = round(sy + (ey - sy) * ease)
            _post_mouse_event(q, ev_drag, ix, iy, cg_btn)
            if callable(on_step):
                try:
                    on_step(int(ix), int(iy))
                except Exception:
                    pass
            _sleep_with_failsafe(step_delay, failsafe, "swipe")
    finally:
        _post_mouse_event(q, ev_up, int(ex), int(ey), cg_btn)


def scroll_physical_macos(x: int, y: int, dy: int = 0, dx: int = 0) -> None:
    """在指定坐标执行垂直/水平滚轮滚动。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 scroll_physical_macos。")
    move_physical_macos(x, y)
    if dy == 0 and dx == 0:
        return
    unit = _qconst(q, "kCGScrollEventUnitLine", 1)
    ev = q.CGEventCreateScrollWheelEvent(None, unit, 2, int(dy), int(dx))
    if ev is not None:
        q.CGEventPost(_qconst(q, "kCGHIDEventTap", 0), ev)


def _resolve_macos_keycode_with_modifiers(key_name: str) -> tuple[int, list[str]]:
    """解析 macOS 按键名或 Shift 符号键，返回 (基础键码, 隐式修饰键列表)。"""
    raw = (key_name or "").strip()
    k = raw.lower()
    if k in _MACOS_KEYCODES:
        return _MACOS_KEYCODES[k], []
    if raw in _MACOS_SHIFTED_SYMBOL_MAP:
        return _MACOS_SHIFTED_SYMBOL_MAP[raw], ["shift"]
    raise ValueError(f"未知 macOS 按键名称: {key_name!r}")


def _resolve_macos_keycode(key_name: str) -> int:
    """解析 macOS 按键名称或符号为 CGKeyCode（向后兼容接口）。"""
    kc, _mods = _resolve_macos_keycode_with_modifiers(key_name)
    return kc


def send_hotkey_macos(keys: list[str], failsafe: Any = None) -> None:
    """按顺序按下并逆序释放 macOS 组合键（支持 cmd/ctrl/alt/shift、Shift 符号键及 Esc 急停自抑制）。"""
    q = _quartz()
    if q is None:
        raise RuntimeError("Quartz 不可用，无法执行 send_hotkey_macos。")

    cleaned = [(k or "").strip().lower() for k in keys if (k or "").strip()]
    if not cleaned:
        return

    flags = 0
    keycodes: list[int] = []
    for k in cleaned:
        kc, implicit_mods = _resolve_macos_keycode_with_modifiers(k)
        for mod_name in implicit_mods:
            attr_name, default_mask = _MODIFIER_FLAG_ATTRS[mod_name]
            flags |= int(_qconst(q, attr_name, default_mask))
            mod_kc = _MACOS_KEYCODES[mod_name]
            if mod_kc not in keycodes and 0x3C not in keycodes:
                keycodes.append(mod_kc)
        if k in _MODIFIER_FLAG_ATTRS:
            attr_name, default_mask = _MODIFIER_FLAG_ATTRS[k]
            flags |= int(_qconst(q, attr_name, default_mask))
        if kc not in keycodes:
            keycodes.append(kc)

    tap = _qconst(q, "kCGHIDEventTap", 0)
    set_flags = getattr(q, "CGEventSetFlags", None)
    has_esc = any(k in ("esc", "escape") for k in cleaned)
    suppress_fn = getattr(failsafe, "suppress_self_escape", None) if failsafe is not None else None
    ctx = suppress_fn() if (has_esc and callable(suppress_fn)) else contextlib.nullcontext()

    with ctx:
        for kc in keycodes:
            ev = q.CGEventCreateKeyboardEvent(None, kc, True)
            if ev is not None:
                if flags and callable(set_flags):
                    set_flags(ev, flags)
                q.CGEventPost(tap, ev)

        time.sleep(0.005)

        for kc in reversed(keycodes):
            ev = q.CGEventCreateKeyboardEvent(None, kc, False)
            if ev is not None:
                if flags and callable(set_flags):
                    set_flags(ev, flags)
                q.CGEventPost(tap, ev)


def _split_unicode_chunks(text: str, max_chars: int = 20) -> list[str]:
    """按字素簇边界安全切分 Unicode 文本，避免截断组合字符、变体选择符与 ZWJ 序列。"""
    if not text:
        return []
    clusters: list[str] = []
    cur = ""
    prev_was_zwj = False
    cur_regional_count = 0

    for ch in text:
        code = ord(ch)
        is_zwj = code == 0x200D
        is_regional = 0x1F1E6 <= code <= 0x1F1FF
        is_combining = (
            unicodedata.combining(ch) != 0
            or unicodedata.category(ch) in ("Mn", "Mc", "Me")
            or (0xFE00 <= code <= 0xFE0F)
            or (0xE0100 <= code <= 0xE01EF)
            or (0x1F3FB <= code <= 0x1F3FF)
        )
        if not cur:
            cur = ch
            prev_was_zwj = is_zwj
            cur_regional_count = 1 if is_regional else 0
            continue

        if prev_was_zwj or is_zwj or is_combining or (is_regional and cur_regional_count == 1):
            cur += ch
            prev_was_zwj = is_zwj
            cur_regional_count = (cur_regional_count + 1) if is_regional else 0
        else:
            clusters.append(cur)
            cur = ch
            prev_was_zwj = is_zwj
            cur_regional_count = 1 if is_regional else 0

    if cur:
        clusters.append(cur)

    chunks: list[str] = []
    buf = ""
    for cl in clusters:
        if buf and len(buf) + len(cl) > max_chars:
            chunks.append(buf)
            buf = cl
        else:
            buf += cl
    if buf:
        chunks.append(buf)
    return chunks


def _send_unicode_text_macos(
    text: str,
    failsafe: Any = None,
    speed_profile: str | None = None,
) -> bool:
    """通过 CGEventKeyboardSetUnicodeString 分块直接注入 Unicode 文本（支持 Failsafe 与字素簇安全切分）。"""
    _check_failsafe(failsafe, "type_text")
    if not text:
        return True
    q = _quartz()
    if q is None:
        return False
    set_unicode = getattr(q, "CGEventKeyboardSetUnicodeString", None)
    create_kb = getattr(q, "CGEventCreateKeyboardEvent", None)
    post_ev = getattr(q, "CGEventPost", None)
    if not (callable(set_unicode) and callable(create_kb) and callable(post_ev)):
        return False

    settle_scale = float(_resolve_speed_profile_params(speed_profile).get("settle_scale", 1.0))
    batch_sleep = 0.002 * settle_scale
    tap = _qconst(q, "kCGHIDEventTap", 0)
    chunks = _split_unicode_chunks(text, max_chars=20)
    total_chunks = len(chunks)
    for idx, chunk in enumerate(chunks):
        _check_failsafe(failsafe, "type_text")
        utf16_len = len(chunk.encode("utf-16-le")) // 2
        ev_down = create_kb(None, 0, True)
        if ev_down is None:
            return False
        set_unicode(ev_down, utf16_len, chunk)
        post_ev(tap, ev_down)

        ev_up = create_kb(None, 0, False)
        if ev_up is not None:
            set_unicode(ev_up, utf16_len, chunk)
            post_ev(tap, ev_up)
        _check_failsafe(failsafe, "type_text")
        if idx + 1 < total_chunks:
            _sleep_with_failsafe(batch_sleep, failsafe, "type_text")
    return True


def _get_general_pasteboard_macos() -> tuple[Any, str] | tuple[None, str]:
    """安全获取 NSPasteboard.generalPasteboard() 及纯文本类型标识。"""
    ak = _appkit()
    if ak is None:
        return None, "public.utf8-plain-text"
    pb_cls = getattr(ak, "NSPasteboard", None)
    pb_type = str(getattr(ak, "NSPasteboardTypeString", "public.utf8-plain-text"))
    if pb_cls is None or not callable(getattr(pb_cls, "generalPasteboard", None)):
        return None, pb_type
    try:
        pb = pb_cls.generalPasteboard()
        return pb, pb_type
    except Exception:
        return None, pb_type


def _is_macos_plain_text_type(type_name: str, pb_type_str: str) -> bool:
    tl = (type_name or "").strip().lower()
    if not tl:
        return False
    return tl in _MACOS_PLAIN_TEXT_TYPES or tl == pb_type_str.strip().lower()


def _get_pasteboard_types_macos(pb: Any) -> list[str] | None:
    """防御性读取 NSPasteboard 类型列表；精简 FakePasteboard 不支持 types/pasteboardItems 时返回 None。"""
    if pb is None:
        return None
    types_fn = getattr(pb, "types", None)
    if callable(types_fn):
        try:
            raw = types_fn()
            return [str(t) for t in (raw or [])]
        except Exception:
            pass
    items_fn = getattr(pb, "pasteboardItems", None)
    if callable(items_fn):
        try:
            items = items_fn() or []
            collected: list[str] = []
            for item in items:
                it_types_fn = getattr(item, "types", None)
                if callable(it_types_fn):
                    collected.extend(str(t) for t in (it_types_fn() or []))
            return collected
        except Exception:
            pass
    return None


def _clipboard_has_non_text_data_macos() -> bool:
    """检测 macOS 剪贴板是否包含非纯文本类型（图片/文件 URL/富文本等）。"""
    pb, pb_type = _get_general_pasteboard_macos()
    if pb is None:
        return False
    types = _get_pasteboard_types_macos(pb)
    if types is None:
        return False
    return any(not _is_macos_plain_text_type(t, pb_type) for t in types)


def _clipboard_has_non_text_only_macos() -> bool:
    """检测 macOS 剪贴板是否仅含非文本数据（含非文本类型且无纯文本内容）。"""
    pb, pb_type = _get_general_pasteboard_macos()
    if pb is None:
        return False
    types = _get_pasteboard_types_macos(pb)
    if types is None:
        return False
    has_non_text = any(not _is_macos_plain_text_type(t, pb_type) for t in types)
    if not has_non_text:
        return False
    str_fn = getattr(pb, "stringForType_", None)
    text_val = None
    if callable(str_fn):
        try:
            text_val = str_fn(pb_type)
        except Exception:
            text_val = None
    return text_val is None or str(text_val) == ""


def _backup_pasteboard_items_macos(pb: Any) -> list[dict[str, Any]] | None:
    """尝试备份剪贴板多类型项原始二进制数据；不支持完整读取时返回 None。"""
    if pb is None:
        return None
    items_fn = getattr(pb, "pasteboardItems", None)
    if not callable(items_fn):
        return None
    try:
        items = list(items_fn() or [])
        if not items:
            return None
        backed_up: list[dict[str, Any]] = []
        for item in items:
            it_types_fn = getattr(item, "types", None)
            data_fn = getattr(item, "dataForType_", None)
            if not (callable(it_types_fn) and callable(data_fn)):
                return None
            item_map: dict[str, Any] = {}
            for t in it_types_fn() or []:
                t_str = str(t)
                raw = data_fn(t)
                if raw is not None:
                    item_map[t_str] = raw
            if not item_map:
                return None
            backed_up.append(item_map)
        return backed_up if backed_up else None
    except Exception:
        return None


def _restore_pasteboard_items_macos(pb: Any, items_backup: list[dict[str, Any]]) -> bool:
    """将多类型项备份写回 macOS NSPasteboard。"""
    if pb is None or not items_backup:
        return False
    clear_fn = getattr(pb, "clearContents", None)
    if not callable(clear_fn):
        return False
    ak = _appkit()
    item_cls = getattr(ak, "NSPasteboardItem", None) if ak is not None else None
    write_objs_fn = getattr(pb, "writeObjects_", None)
    if item_cls is not None and callable(write_objs_fn):
        try:
            new_items: list[Any] = []
            for entry in items_backup:
                alloc_fn = getattr(item_cls, "alloc", None)
                item_obj = alloc_fn().init() if callable(alloc_fn) else item_cls()
                set_data_fn = getattr(item_obj, "setData_forType_", None)
                if not callable(set_data_fn):
                    raise TypeError("NSPasteboardItem lacks setData_forType_")
                for t_str, raw_data in entry.items():
                    set_data_fn(raw_data, t_str)
                new_items.append(item_obj)
            clear_fn()
            return bool(write_objs_fn(new_items))
        except Exception:
            pass

    set_pb_data_fn = getattr(pb, "setData_forType_", None)
    if callable(set_pb_data_fn) and len(items_backup) == 1:
        try:
            clear_fn()
            ok_any = False
            for t_str, raw_data in items_backup[0].items():
                if set_pb_data_fn(raw_data, t_str):
                    ok_any = True
            return ok_any
        except Exception:
            return False
    return False


def _get_clipboard_text_macos() -> str | None:
    pb, pb_type = _get_general_pasteboard_macos()
    if pb is not None:
        try:
            str_fn = getattr(pb, "stringForType_", None)
            if callable(str_fn):
                val = str_fn(pb_type)
                return str(val) if val is not None else None
        except Exception:
            pass
    try:
        return subprocess.check_output(["pbpaste"], stderr=subprocess.DEVNULL, timeout=1.0, text=True)
    except Exception:
        return None


def _set_clipboard_text_macos(text: str) -> bool:
    pb, pb_type = _get_general_pasteboard_macos()
    if pb is not None:
        try:
            clear_fn = getattr(pb, "clearContents", None)
            set_fn = getattr(pb, "setString_forType_", None)
            if callable(clear_fn) and callable(set_fn):
                clear_fn()
                return bool(set_fn(text, pb_type))
        except Exception:
            pass
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=1.0)
        return True
    except Exception:
        return False


def _paste_text_with_restore_macos(
    text: str,
    failsafe: Any = None,
    speed_profile: str | None = None,
) -> bool:
    """备份剪贴板（含非文本保护）、写入目标文本、发送 Cmd+V 并安全恢复原剪贴板。"""
    _check_failsafe(failsafe, "paste")
    settle_scale = float(_resolve_speed_profile_params(speed_profile).get("settle_scale", 1.0))
    with _CLIPBOARD_LOCK:
        pb, _ = _get_general_pasteboard_macos()
        had_non_text = _clipboard_has_non_text_data_macos()
        items_backup = _backup_pasteboard_items_macos(pb) if had_non_text else None
        if had_non_text and items_backup is None:
            raise RuntimeError("macOS 剪贴板包含非文本数据（图片/文件等），拒绝覆盖以免破坏。")

        backup = _get_clipboard_text_macos()
        if not _set_clipboard_text_macos(text):
            return False

        change_fn = getattr(pb, "changeCount", None) if pb is not None else None
        change_after_set: int | None = None
        if callable(change_fn):
            try:
                change_after_set = int(change_fn())
            except Exception:
                change_after_set = None

        try:
            _check_failsafe(failsafe, "paste")
            send_hotkey_macos(["cmd", "v"], failsafe=failsafe)
            _sleep_with_failsafe(0.1 * settle_scale, failsafe, "paste")
            return True
        finally:
            should_restore = True
            if change_after_set is not None and callable(change_fn):
                try:
                    should_restore = int(change_fn()) == change_after_set
                except Exception:
                    should_restore = True
            if should_restore:
                if items_backup is not None and pb is not None:
                    _restore_pasteboard_items_macos(pb, items_backup)
                elif backup is not None:
                    _set_clipboard_text_macos(backup)
                elif not had_non_text and not _clipboard_has_non_text_data_macos():
                    # 仅当原剪贴板本就为空且无非文本数据时才安全清空，绝不盲目销毁用户图片/文件
                    clear_fn = getattr(pb, "clearContents", None) if pb is not None else None
                    if callable(clear_fn):
                        try:
                            clear_fn()
                        except Exception:
                            _set_clipboard_text_macos("")
                    else:
                        _set_clipboard_text_macos("")


def type_text_macos(
    text: str,
    method: str = "auto",
    ref_node: Any = None,
    target_hwnd: int | None = None,
    clear_before_typing: bool = False,
    failsafe: Any = None,
    speed_profile: str | None = None,
) -> str:
    """macOS 三段式回退输入：AXValue -> CGEventKeyboardSetUnicodeString -> 剪贴板 Cmd+V 粘贴。"""
    from agyuse import macos_ax

    _check_failsafe(failsafe, "type_text")
    m = (method or "auto").strip().lower()
    if m in ("ax", "uia"):
        if macos_ax.try_ax_set_value(
            text=text,
            ref_node=ref_node,
            target_hwnd=target_hwnd,
            clear_before_typing=clear_before_typing,
        ):
            return "ax"
        raise RuntimeError("AXValue 注入不可用或被防覆盖策略拒绝。")

    if m == "unicode":
        if _call_with_optional_kwargs(
            _send_unicode_text_macos, text, failsafe=failsafe, speed_profile=speed_profile
        ):
            return "unicode"
        raise RuntimeError("CGEventKeyboardSetUnicodeString 文本注入失败。")

    if m == "paste":
        if _clipboard_has_non_text_only_macos() or _clipboard_has_non_text_data_macos():
            try:
                if _call_with_optional_kwargs(
                    _paste_text_with_restore_macos,
                    text,
                    failsafe=failsafe,
                    speed_profile=speed_profile,
                ):
                    return "paste"
            except RuntimeError as exc:
                # 若触发 Failsafe 急停则立即向上传播；仅当触发非文本保护拦截时安全降级至 Unicode 直输
                _check_failsafe(failsafe, "type_text")
                if _call_with_optional_kwargs(
                    _send_unicode_text_macos, text, failsafe=failsafe, speed_profile=speed_profile
                ):
                    return "unicode"
                raise exc
        if _call_with_optional_kwargs(
            _paste_text_with_restore_macos, text, failsafe=failsafe, speed_profile=speed_profile
        ):
            return "paste"
        raise RuntimeError("macOS 剪贴板粘贴输入失败。")

    # auto 模式三段式回退
    if ref_node is not None and "\n" not in text and len(text) <= 200:
        if clear_before_typing or not getattr(ref_node, "value", ""):
            if macos_ax.try_ax_set_value(
                text=text,
                ref_node=ref_node,
                target_hwnd=target_hwnd,
                clear_before_typing=clear_before_typing,
            ):
                return "ax"

    if len(text) <= 300 or _clipboard_has_non_text_only_macos() or _clipboard_has_non_text_data_macos():
        if _call_with_optional_kwargs(
            _send_unicode_text_macos, text, failsafe=failsafe, speed_profile=speed_profile
        ):
            return "unicode"

    try:
        if _call_with_optional_kwargs(
            _paste_text_with_restore_macos, text, failsafe=failsafe, speed_profile=speed_profile
        ):
            return "paste"
    except RuntimeError:
        _check_failsafe(failsafe, "type_text")

    if _call_with_optional_kwargs(
        _send_unicode_text_macos, text, failsafe=failsafe, speed_profile=speed_profile
    ):
        return "unicode"

    raise RuntimeError("macOS 文本输入所有通道均失败。")


def focus_window_macos(hwnd: int) -> bool:
    """激活目标进程并将指定窗口置顶（NSRunningApplication + AX kAXRaiseAction）。"""
    win = get_window_info_macos(hwnd)
    if win is None:
        return False

    activated = False
    ak = _appkit()
    if ak is not None:
        try:
            running_cls = getattr(ak, "NSRunningApplication", None)
            if running_cls is not None:
                app = running_cls.runningApplicationWithProcessIdentifier_(win.pid)
                if app is not None:
                    flag = getattr(ak, "NSApplicationActivateIgnoringOtherApps", 1 << 1)
                    activated = bool(app.activateWithOptions_(flag))
        except Exception:
            activated = False

    from agyuse import macos_ax

    raised = macos_ax.raise_ax_window(win.pid, hwnd, target_rect=win.rect)
    return bool(activated or raised)


def release_all_inputs_macos() -> None:
    """释放常见修饰键与鼠标按键，防止 Failsafe 急停时按键卡死。"""
    q = _quartz()
    if q is None:
        return
    tap = _qconst(q, "kCGHIDEventTap", 0)
    for kc in (0x37, 0x36, 0x38, 0x3C, 0x3A, 0x3D, 0x3B, 0x3E):
        try:
            ev = q.CGEventCreateKeyboardEvent(None, kc, False)
            if ev is not None:
                q.CGEventPost(tap, ev)
        except Exception:
            pass
    cx, cy = get_cursor_pos_macos()
    for btn in ("left", "right", "middle"):
        try:
            cg_btn, _, ev_up, _ = _mouse_constants(q, btn)
            _post_mouse_event(q, ev_up, cx, cy, cg_btn)
        except Exception:
            pass


def is_hotkey_pressed_macos(vk_or_name: str | int) -> bool:
    """轮询物理按键或组合热键（如 'ctrl+alt+esc'）是否同时处于按下状态，修饰键支持左右双侧键码。"""
    q = _quartz()
    if q is None:
        return False
    key_state_fn = getattr(q, "CGEventSourceKeyState", None)
    if not callable(key_state_fn):
        return False

    try:
        state_id = _qconst(q, "kCGEventSourceStateHIDSystemState", 1)
        if isinstance(vk_or_name, int):
            return bool(key_state_fn(state_id, vk_or_name))
        raw = str(vk_or_name).strip().lower()
        if not raw:
            return False
        if raw == "+":
            parts = ["+"]
        elif "+" in raw:
            if raw.endswith("++"):
                head = raw[:-2]
                parts = [p.strip() for p in head.split("+") if p.strip()] + ["+"]
            else:
                parts = [p.strip() for p in raw.split("+") if p.strip()]
        else:
            parts = [raw]
        if not parts:
            return False

        for part in parts:
            if part in _MACOS_MODIFIER_KEYCODE_GROUPS:
                if not any(bool(key_state_fn(state_id, kc)) for kc in _MACOS_MODIFIER_KEYCODE_GROUPS[part]):
                    return False
                continue
            if part.isdigit() or part.startswith("0x"):
                kc = int(part, 0)
                if not bool(key_state_fn(state_id, kc)):
                    return False
                continue
            kc, implicit_mods = _resolve_macos_keycode_with_modifiers(part)
            for mod_name in implicit_mods:
                group = _MACOS_MODIFIER_KEYCODE_GROUPS.get(mod_name, (_MACOS_KEYCODES[mod_name],))
                if not any(bool(key_state_fn(state_id, mkc)) for mkc in group):
                    return False
            if not bool(key_state_fn(state_id, kc)):
                return False
        return True
    except Exception:
        return False
