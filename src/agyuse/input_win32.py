"""纯 ctypes Win32 SendInput 注入引擎与中文 IME 三级降级输入模块。"""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes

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
}

EXTENDED_VKS: frozenset[int] = frozenset(
    {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D, 0xA3, 0xA5}
)

_CLIPBOARD_LOCK = threading.Lock()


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

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p


_configure_win32_prototypes()


def _send_inputs(events: list[INPUT]) -> int:
    if not events:
        return 0
    arr = (INPUT * len(events))(*events)
    return int(ctypes.windll.user32.SendInput(len(events), arr, ctypes.sizeof(INPUT)))


def resolve_vk(key_name: str) -> int:
    """将友好键名或单字符解析为 Win32 虚拟键码。"""
    k = (key_name or "").strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        vk = ctypes.windll.user32.VkKeyScanW(ord(k)) & 0xFF
        if vk != 0xFF:
            return vk
    raise ValueError(f"未知按键名称: {key_name!r}")


def release_all_inputs() -> None:
    """释放常见修饰键与鼠标左右键，防止 Failsafe 急停时按键卡死。"""
    events: list[INPUT] = []
    for vk in (0x10, 0x11, 0x12, 0x5B, 0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
        flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_VKS else 0)
        events.append(INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=vk, dwFlags=flags)))
    for mflag in (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP):
        events.append(INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=mflag)))
    _send_inputs(events)


def move_physical(px: int, py: int) -> None:
    """移动鼠标至物理像素坐标。"""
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


def click_physical(px: int, py: int, button: str = "left", clicks: int = 1) -> None:
    """在指定物理像素坐标执行单/双击。"""
    move_physical(px, py)
    time.sleep(0.015)
    if button == "right":
        down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
    elif button == "middle":
        down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
    else:
        down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

    for idx in range(max(1, clicks)):
        _send_inputs(
            [
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=down)),
                INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=up)),
            ]
        )
        if idx + 1 < clicks:
            time.sleep(0.04)


def drag_physical(sx: int, sy: int, ex: int, ey: int, steps: int = 10) -> None:
    """从物理起点平滑拖拽到物理终点。"""
    move_physical(sx, sy)
    time.sleep(0.02)
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTDOWN))])
    for i in range(1, max(2, steps) + 1):
        ix = round(sx + (ex - sx) * (i / steps))
        iy = round(sy + (ey - sy) * (i / steps))
        move_physical(ix, iy)
        time.sleep(0.01)
    _send_inputs([INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dwFlags=MOUSEEVENTF_LEFTUP))])


def scroll_physical(px: int, py: int, dy: int = 0, dx: int = 0) -> None:
    """在指定物理坐标位置执行垂直/水平滚轮滚动（单位：notch 刻度，正数向上/向右）。"""
    move_physical(px, py)
    time.sleep(0.01)
    events: list[INPUT] = []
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
    """按顺序按下并逆序释放组合键（支持单键或快捷键）。"""
    vks = [resolve_vk(k) for k in keys if k and k.strip()]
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
        time.sleep(0.02)
        _send_inputs(ups)

    if 0x1B in vks and failsafe is not None:
        with failsafe.suppress_self_escape():
            _emit()
    else:
        _emit()


def send_unicode_text(text: str) -> None:
    """Tier 2：通过 KEYEVENTF_UNICODE 逐 UTF-16 code unit 注入文本，完全绕过中文 IME。"""
    if not text:
        return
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
    # 分批注入避免长文本单次队列溢出
    chunk = 64
    total = len(events)
    for offset in range(0, total, chunk):
        _send_inputs(events[offset : offset + chunk])
        if offset + chunk < total:
            time.sleep(0.005)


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


def _clipboard_has_non_text_data() -> bool:
    """检测剪贴板是否包含图片或文件等非纯文本格式，防止长文本粘贴覆盖用户数据。"""
    user32 = ctypes.windll.user32
    has_text = bool(user32.IsClipboardFormatAvailable(CF_UNICODETEXT))
    # CF_BITMAP=2, CF_DIB=8, CF_HDROP=15
    has_non_text = any(
        bool(user32.IsClipboardFormatAvailable(fmt)) for fmt in (2, 8, 15)
    )
    return has_non_text and not has_text


def paste_text_with_restore(text: str) -> bool:
    """Tier 3：互斥锁保护下备份剪贴板、写入 CF_UNICODETEXT、Ctrl+V 并恢复原剪贴板。"""
    with _CLIPBOARD_LOCK:
        backup = _get_clipboard_text()
        if not _set_clipboard_text(text):
            return False
        try:
            release_all_inputs()
            time.sleep(0.015)
            send_hotkey(["ctrl", "v"])
            time.sleep(0.09)
            return True
        finally:
            if backup is not None:
                _set_clipboard_text(backup)


def type_text(
    text: str,
    method: str = "auto",
    target_hwnd: int = 0,
    ref_node: UiaNode | None = None,
) -> str:
    """中文 IME 三级降级输入：UIA ValuePattern -> KEYEVENTF_UNICODE -> Clipboard Paste。"""
    m = (method or "auto").strip().lower()
    if m == "uia":
        if try_uia_set_value(target_hwnd, ref_node, text):
            return "uia"
        raise RuntimeError("UIA ValuePattern 输入不可用或校验未通过。")

    if m == "paste":
        if paste_text_with_restore(text):
            return "paste"
        raise RuntimeError("剪贴板中转输入失败。")

    if m == "unicode":
        send_unicode_text(text)
        return "unicode"

    # auto 三级降级：优先 UIA（若明确命中可写标准控件且文本无换行），其次 KEYEVENTF_UNICODE，超长文本走剪贴板
    if ref_node is not None and "\n" not in text and len(text) <= 200:
        if try_uia_set_value(target_hwnd, ref_node, text):
            return "uia"

    if len(text) <= 300 or _clipboard_has_non_text_data():
        send_unicode_text(text)
        return "unicode"

    if paste_text_with_restore(text):
        return "paste"
    send_unicode_text(text)
    return "unicode"
