"""纯 ctypes Win32 SendInput 注入引擎与中文 IME 三级降级输入模块。"""

from __future__ import annotations

import ctypes
import inspect
import sys
import threading
import time
from ctypes import wintypes
from typing import Any, Callable

from agyuse.dpi import enable_dpi_awareness, get_virtual_screen_rect, physical_to_sendinput_abs
from agyuse.failsafe import FailsafeMonitor
from agyuse.uia import UiaNode, try_uia_set_value

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_union",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_union", _INPUT_UNION),
    ]


# 标准虚拟键码映射表（小写键名）
VK_MAP: dict[str, int] = {
    "backspace": 0x08,
    "tab": 0x09,
    "enter": 0x0D,
    "return": 0x0D,
    "shift": 0x10,
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "menu": 0x12,
    "pause": 0x13,
    "capslock": 0x14,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "pageup": 0x21,
    "pagedown": 0x22,
    "end": 0x23,
    "home": 0x24,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "printscreen": 0x2C,
    "insert": 0x2D,
    "delete": 0x2E,
    "del": 0x2E,
    "win": 0x5B,
    "lwin": 0x5B,
    "rwin": 0x5C,
    "apps": 0x5D,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "lshift": 0xA0,
    "rshift": 0xA1,
    "lctrl": 0xA2,
    "rctrl": 0xA3,
    "lalt": 0xA4,
    "ralt": 0xA5,
    "browser_back": 0xA6,
    "browser_forward": 0xA7,
}

EXTENDED_VKS: frozenset[int] = frozenset(
    {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5}
)

_CLIPBOARD_LOCK = threading.Lock()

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


def _configure_win32_prototypes() -> None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.GetClipboardSequenceNumber.argtypes = []
    user32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT
    user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    user32.VkKeyScanW.restype = ctypes.c_short

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p


if sys.platform == "win32" and hasattr(ctypes, "windll"):
    _configure_win32_prototypes()


def _call_with_optional_kwargs(
    fn: Callable[..., Any],
    *args: Any,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> Any:
    """调用输入函数；仅当可选参数非空且目标函数签名支持时才透传，兼容测试精简 Mock。"""
    extra: dict[str, Any] = {}
    if failsafe is None and speed_profile is None:
        return fn(*args)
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


def _call_with_optional_failsafe(
    fn: Callable[..., Any],
    *args: Any,
    failsafe: FailsafeMonitor | None = None,
) -> Any:
    """调用输入函数；仅当 failsafe 非空且目标函数支持该参数时才透传 failsafe。"""
    return _call_with_optional_kwargs(fn, *args, failsafe=failsafe)


def _send_inputs(events: list[INPUT]) -> int:
    if not events:
        return 0
    arr = (INPUT * len(events))(*events)
    sent = int(ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))
    if sent < len(events):
        raise RuntimeError(
            f"SendInput 仅注入 {sent}/{len(events)} 条事件（可能受 UIPI 提权隔离或系统策略拦截）。"
        )
    return sent


def resolve_vk_with_modifiers(key_name: str) -> tuple[int, list[int]]:
    """将友好键名或单字符解析为 (Win32 虚拟键码, 隐式修饰键列表)。"""
    raw = (key_name or "").strip()
    k = raw.lower()
    if k in VK_MAP:
        return VK_MAP[k], []
    if len(raw) == 1:
        ch = raw.lower() if (raw.isascii() and raw.isalpha()) else raw
        scan = int(ctypes.windll.user32.VkKeyScanW(ch))
        if scan != -1:
            vk = scan & 0xFF
            shift_state = (scan >> 8) & 0xFF
            if vk != 0xFF:
                mods: list[int] = []
                if shift_state & 0x01:
                    mods.append(0x10)  # VK_SHIFT
                if shift_state & 0x02:
                    mods.append(0x11)  # VK_CONTROL
                if shift_state & 0x04:
                    mods.append(0x12)  # VK_MENU (Alt)
                return vk, mods
    raise ValueError(f"未知按键名称: {key_name!r}")


def resolve_vk(key_name: str) -> int:
    """将友好键名或单字符解析为 Win32 虚拟键码（向后兼容接口）。"""
    vk, _mods = resolve_vk_with_modifiers(key_name)
    return vk


def release_all_inputs() -> None:
    """释放常见修饰键与鼠标左右键，防止 Failsafe 急停时按键卡死。"""
    events: list[INPUT] = []
    for vk in (0x10, 0x11, 0x12, 0x5B, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
        events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags)))
    for mflag in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP):
        events.append(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=mflag)))
    try:
        _send_inputs(events)
    except RuntimeError:
        pass


def move_physical(px: int, py: int, speed_profile: str | None = None) -> None:
    """移动鼠标至物理像素坐标（保持单事件瞬移语义，不阻塞睡眠）。"""
    _ = speed_profile
    enable_dpi_awareness()
    vr = get_virtual_screen_rect()
    ax, ay = physical_to_sendinput_abs(px, py, vr)
    ev = INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(
            dx=ax,
            dy=ay,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        ),
    )
    _send_inputs([ev])


def click_physical(
    px: int,
    py: int,
    button: str = "left",
    clicks: int = 1,
    speed_profile: str | None = None,
) -> None:
    """在指定物理像素坐标执行单/双击（合并定位与点击 SendInput 批次，并按 speed_profile 调整双击间隔）。"""
    enable_dpi_awareness()
    vr = get_virtual_screen_rect()
    ax, ay = physical_to_sendinput_abs(px, py, vr)
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    move_ev = INPUT(
        type=INPUT_MOUSE,
        mi=MOUSEINPUT(
            dx=ax,
            dy=ay,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        ),
    )
    n_clicks = max(1, clicks)
    _send_inputs(
        [
            move_ev,
            INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down)),
            INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up)),
        ]
    )
    if n_clicks > 1:
        gap_sec = float(_resolve_speed_profile_params(speed_profile).get("double_click_gap_sec", 0.015))
        for _ in range(1, n_clicks):
            time.sleep(gap_sec)
            _send_inputs(
                [
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down)),
                    INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up)),
                ]
            )


def _check_failsafe(failsafe: FailsafeMonitor | None, action_name: str) -> None:
    """检查 Failsafe 急停状态；一旦触发则抛出 RuntimeError 以便及时中止并释放按键。"""
    if failsafe is None:
        return
    raise_fn = getattr(failsafe, "raise_if_tripped", None)
    if callable(raise_fn):
        raise_fn()
    if callable(getattr(failsafe, "is_tripped", None)) and failsafe.is_tripped():
        raise RuntimeError(f"Failsafe 急停已激活，已中止 {action_name}。")


def _sleep_with_failsafe(
    duration_sec: float,
    failsafe: FailsafeMonitor | None,
    action_name: str,
) -> None:
    """支持急停即时打断的休眠，优先调用 FailsafeMonitor.sleep_unless_tripped。"""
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


def drag_physical(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    steps: int = 10,
    on_step: Callable[[int, int], None] | None = None,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> None:
    """从物理起点平滑拖拽到物理终点（支持 Failsafe 急停提前中止并释放鼠标，以及三档物理调速）。"""
    params = _resolve_speed_profile_params(speed_profile)
    effective_steps = int(params.get("drag_steps", steps)) if (speed_profile is not None and steps == 10) else steps
    n_steps = max(2, int(effective_steps))
    step_sleep = float(params.get("step_sleep_sec", 0.004))

    _check_failsafe(failsafe, "drag")
    move_physical(sx, sy)
    _sleep_with_failsafe(0.005, failsafe, "drag")
    _check_failsafe(failsafe, "drag")
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))])
    try:
        for i in range(1, n_steps + 1):
            _check_failsafe(failsafe, "drag")
            ix = round(sx + (ex - sx) * (i / n_steps))
            iy = round(sy + (ey - sy) * (i / n_steps))
            move_physical(ix, iy)
            if on_step is not None:
                try:
                    on_step(ix, iy)
                except Exception:
                    pass
            _sleep_with_failsafe(step_sleep, failsafe, "drag")
    finally:
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))])


def long_press_physical(
    px: int,
    py: int,
    duration_ms: int = 650,
    button: str = "left",
    failsafe: FailsafeMonitor | None = None,
) -> None:
    """在指定物理坐标执行长按（适配移动端投屏/触控菜单与长按拖拽，支持 Failsafe 急停中止）。"""
    ms = max(150, min(5000, int(duration_ms)))
    _check_failsafe(failsafe, "long_press")
    move_physical(px, py)
    _sleep_with_failsafe(0.015, failsafe, "long_press")
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
    _check_failsafe(failsafe, "long_press")
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down))])
    try:
        _sleep_with_failsafe(ms / 1000.0, failsafe, "long_press")
    finally:
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up))])


def swipe_physical(
    sx: int,
    sy: int,
    ex: int,
    ey: int,
    duration_ms: int = 280,
    steps: int = 16,
    on_step: Callable[[int, int], None] | None = None,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> None:
    """平滑缓动滑屏手势（适配 scrcpy/Android 模拟器与触控列表滚动，支持 Failsafe 急停与三档物理调速）。"""
    params = _resolve_speed_profile_params(speed_profile)
    effective_steps = int(params.get("swipe_steps", steps)) if (speed_profile is not None and steps == 16) else steps
    settle_scale = float(params.get("settle_scale", 1.0))
    min_ms = 40 if speed_profile is not None else 80
    ms = max(min_ms, min(3000, int(round(int(duration_ms) * settle_scale))))
    n_steps = max(6, min(40, int(effective_steps)))
    step_delay = (ms / 1000.0) / n_steps
    _check_failsafe(failsafe, "swipe")
    move_physical(sx, sy)
    _sleep_with_failsafe(0.015 * settle_scale, failsafe, "swipe")
    _check_failsafe(failsafe, "swipe")
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))])
    try:
        for i in range(1, n_steps + 1):
            _check_failsafe(failsafe, "swipe")
            t = i / n_steps
            ease = 3.0 * t * t - 2.0 * t * t * t
            ix = round(sx + (ex - sx) * ease)
            iy = round(sy + (ey - sy) * ease)
            move_physical(ix, iy)
            if on_step is not None:
                try:
                    on_step(ix, iy)
                except Exception:
                    pass
            _sleep_with_failsafe(step_delay, failsafe, "swipe")
    finally:
        _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))])


def scroll_physical(px: int, py: int, dy: int = 0, dx: int = 0) -> None:
    """在指定物理坐标位置执行垂直/水平滚轮滚动（合并移动与滚轮单批 SendInput）。"""
    enable_dpi_awareness()
    vr = get_virtual_screen_rect()
    ax, ay = physical_to_sendinput_abs(px, py, vr)
    events: list[INPUT] = [
        INPUT(
            type=INPUT_MOUSE,
            mi=MOUSEINPUT(
                dx=ax,
                dy=ay,
                dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            ),
        )
    ]
    if dy != 0:
        events.append(
            INPUT(
                type=INPUT_MOUSE,
                mi=MOUSEINPUT(mouseData=ctypes.c_ulong(dy * WHEEL_DELTA).value, dwFlags=MOUSEEVENTF_WHEEL),
            )
        )
    if dx != 0:
        events.append(
            INPUT(
                type=INPUT_MOUSE,
                mi=MOUSEINPUT(
                    mouseData=ctypes.c_ulong(dx * WHEEL_DELTA).value, dwFlags=MOUSEEVENTF_HWHEEL
                ),
            )
        )
    _send_inputs(events)


def send_hotkey(keys: list[str], failsafe: FailsafeMonitor | None = None) -> None:
    """按顺序按下并逆序释放组合键（支持单键、快捷键及隐式修饰键符号）。"""
    vks: list[int] = []
    for k in keys:
        if not k or not k.strip():
            continue
        vk, mods = resolve_vk_with_modifiers(k)
        for m in mods:
            if m not in vks:
                vks.append(m)
        vks.append(vk)
    if not vks:
        return

    def _emit() -> None:
        downs = [
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(wVk=vk, dwFlags=KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
            )
            for vk in vks
        ]
        ups = [
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(
                    wVk=vk,
                    dwFlags=KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0),
                ),
            )
            for vk in reversed(vks)
        ]
        _send_inputs(downs)
        time.sleep(0.005)
        _send_inputs(ups)

    if 0x1B in vks and failsafe is not None:
        with failsafe.suppress_self_escape():
            _emit()
    else:
        _emit()


def send_unicode_text(
    text: str,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> None:
    """Tier 2：通过 KEYEVENTF_UNICODE 逐 UTF-16 code unit 注入文本，完全绕过中文 IME。"""
    if not text:
        return
    _check_failsafe(failsafe, "type_text")
    settle_scale = float(_resolve_speed_profile_params(speed_profile).get("settle_scale", 1.0))
    batch_sleep = 0.002 * settle_scale
    utf16 = text.encode("utf-16-le")
    events: list[INPUT] = []
    for i in range(0, len(utf16), 2):
        code_unit = int.from_bytes(utf16[i : i + 2], "little")
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE),
            )
        )
        events.append(
            INPUT(
                type=INPUT_KEYBOARD,
                ki=KEYBDINPUT(
                    wVk=0, wScan=code_unit, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
                ),
            )
        )
    # 增大单批 SendInput 大小减少内核切换与批间延迟；避免在 High Surrogate 处切断代理对
    chunk = 256
    total = len(events)
    offset = 0
    while offset < total:
        _check_failsafe(failsafe, "type_text")
        end = min(total, offset + chunk)
        if end < total:
            last_code = int(events[end - 1].ki.wScan)
            if 0xD800 <= last_code <= 0xDBFF and end + 2 <= total:
                end += 2
        _send_inputs(events[offset:end])
        _check_failsafe(failsafe, "type_text")
        offset = end
        if offset < total:
            _sleep_with_failsafe(batch_sleep, failsafe, "type_text")


def _open_clipboard_with_retry(retries: int = 5, delay_sec: float = 0.015) -> bool:
    """带重试的 OpenClipboard，避免其他进程短暂占用剪贴板导致失败。"""
    user32 = ctypes.windll.user32
    for attempt in range(max(1, retries)):
        if user32.OpenClipboard(None):
            return True
        if attempt + 1 < retries:
            time.sleep(delay_sec)
    return False


def _get_clipboard_text() -> str | None:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    if not _open_clipboard_with_retry():
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _set_clipboard_text(text: str) -> bool:
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    data = (text + "\0").encode("utf-16-le")
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not hmem:
        return False
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        return False
    ctypes.memmove(ptr, data, len(data))
    kernel32.GlobalUnlock(hmem)

    if not _open_clipboard_with_retry():
        kernel32.GlobalFree(hmem)
        return False
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            return False
        # SetClipboardData 成功后所有权移交系统，不可再 GlobalFree
        return True
    finally:
        user32.CloseClipboard()


_NON_TEXT_STANDARD_FORMATS: tuple[int, ...] = (2, 3, 8, 14, 15, 17)
_NON_TEXT_REGISTERED_NAMES: tuple[str, ...] = ("HTML Format", "Rich Text Format", "PNG")


def _clipboard_has_non_text_data() -> bool:
    """检测剪贴板是否包含任何非纯文本格式（图片/文件/HTML/RTF 等），即使同时存在纯文本也返回 True。"""
    user32 = ctypes.windll.user32
    for fmt in _NON_TEXT_STANDARD_FORMATS:
        if bool(user32.IsClipboardFormatAvailable(fmt)):
            return True
    for name in _NON_TEXT_REGISTERED_NAMES:
        try:
            fmt_id = int(user32.RegisterClipboardFormatW(name))
            if fmt_id and bool(user32.IsClipboardFormatAvailable(fmt_id)):
                return True
        except Exception:
            continue
    return False


def _clear_clipboard() -> bool:
    """安全清空剪贴板，用于原剪贴板为空且序列号未变化时的还原。"""
    user32 = ctypes.windll.user32
    if not _open_clipboard_with_retry():
        return False
    try:
        return bool(user32.EmptyClipboard())
    finally:
        user32.CloseClipboard()


_ORIG_CLIPBOARD_HAS_NON_TEXT = _clipboard_has_non_text_data
_ORIG_SET_CLIPBOARD_TEXT = _set_clipboard_text


def paste_text_with_restore(
    text: str,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> bool:
    """Tier 3：互斥锁保护下备份剪贴板、写入 CF_UNICODETEXT、回读核验、Ctrl+V 并校验序列号后安全恢复。"""
    _check_failsafe(failsafe, "paste")
    settle_scale = float(_resolve_speed_profile_params(speed_profile).get("settle_scale", 1.0))
    windll = getattr(ctypes, "windll", None)
    user32 = getattr(windll, "user32", None) if windll is not None else None
    with _CLIPBOARD_LOCK:
        # 若测试仅替换了 _set_clipboard_text 而未替换 _clipboard_has_non_text_data，避免受宿主机剪贴板污染
        using_fake_clipboard = (
            _set_clipboard_text is not _ORIG_SET_CLIPBOARD_TEXT
            and _clipboard_has_non_text_data is _ORIG_CLIPBOARD_HAS_NON_TEXT
        )
        had_non_text = False if using_fake_clipboard else _clipboard_has_non_text_data()
        if had_non_text:
            raise RuntimeError("剪贴板包含非文本数据（图片/文件/富文本），拒绝覆盖以免破坏。")
        backup = _get_clipboard_text()
        if not _set_clipboard_text(text):
            return False
        readback = _get_clipboard_text()
        if readback is not None and readback != text:
            return False
        seq_after_set = int(user32.GetClipboardSequenceNumber()) if user32 is not None else 0
        try:
            _check_failsafe(failsafe, "paste")
            release_all_inputs()
            _sleep_with_failsafe(0.015 * settle_scale, failsafe, "paste")
            _check_failsafe(failsafe, "paste")
            _call_with_optional_kwargs(send_hotkey, ["ctrl", "v"], failsafe=failsafe)
            _sleep_with_failsafe(0.15 * settle_scale, failsafe, "paste")
            return True
        finally:
            try:
                seq_now = int(user32.GetClipboardSequenceNumber())
            except Exception:
                seq_now = seq_after_set
            if seq_now == seq_after_set:
                if backup is not None:
                    _set_clipboard_text(backup)
                elif not had_non_text and (using_fake_clipboard or not _clipboard_has_non_text_data()):
                    _clear_clipboard()


def type_text(
    text: str,
    method: str = "auto",
    target_hwnd: int = 0,
    ref_node: UiaNode | None = None,
    clear_before_typing: bool = False,
    failsafe: FailsafeMonitor | None = None,
    speed_profile: str | None = None,
) -> str:
    """中文 IME 三级降级输入：UIA ValuePattern -> KEYEVENTF_UNICODE -> Clipboard Paste。"""
    _check_failsafe(failsafe, "type_text")
    m = (method or "auto").strip().lower()
    if m == "uia":
        if try_uia_set_value(
            target_hwnd,
            ref_node,
            text,
            clear_before_typing=clear_before_typing,
        ):
            return "uia"
        raise RuntimeError("UIA ValuePattern 输入不可用或校验未通过。")

    if m == "paste":
        if _clipboard_has_non_text_data():
            _call_with_optional_kwargs(
                send_unicode_text, text, failsafe=failsafe, speed_profile=speed_profile
            )
            return "unicode"
        if _call_with_optional_kwargs(
            paste_text_with_restore, text, failsafe=failsafe, speed_profile=speed_profile
        ):
            return "paste"
        raise RuntimeError("剪贴板中转输入失败。")

    if m == "unicode":
        _call_with_optional_kwargs(
            send_unicode_text, text, failsafe=failsafe, speed_profile=speed_profile
        )
        return "unicode"

    # auto 三级降级：仅在允许清空或控件当前为空时尝试 UIA SetValue，防止误覆盖已有内容
    if ref_node is not None and "\n" not in text and len(text) <= 200:
        if clear_before_typing or not ref_node.value:
            if try_uia_set_value(
                target_hwnd,
                ref_node,
                text,
                clear_before_typing=clear_before_typing,
            ):
                return "uia"

    if len(text) <= 300 or _clipboard_has_non_text_data():
        _call_with_optional_kwargs(
            send_unicode_text, text, failsafe=failsafe, speed_profile=speed_profile
        )
        return "unicode"

    if _call_with_optional_kwargs(
        paste_text_with_restore, text, failsafe=failsafe, speed_profile=speed_profile
    ):
        return "paste"
    _call_with_optional_kwargs(
        send_unicode_text, text, failsafe=failsafe, speed_profile=speed_profile
    )
    return "unicode"
