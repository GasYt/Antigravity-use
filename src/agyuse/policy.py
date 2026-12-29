"""进程级安全策略引擎、Win32 窗口拓扑枚举、UAC/提权检测与 JSONL 审计日志。"""

from __future__ import annotations

import ctypes
import json
import os
import re
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agyuse.config import (
    HARD_BLOCK_PROCESSES,
    PolicyConfig,
    get_audit_log_path,
    load_policy_config,
    normalize_process_name,
)
from agyuse.dpi import POINT, RECT, Rect, enable_dpi_awareness

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
GA_ROOT = 2
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
DESKTOP_READOBJECTS = 0x0001
UOI_NAME = 2
SW_RESTORE = 9

_SENSITIVE_KEY_PATTERN = re.compile(
    r"(password|passwd|pwd|secret|token|api[_-]?key|apikey|credential|authorization|bearer|"
    r"otp|cvv|验证码|口令|密码|银行卡|sk-[a-z0-9]{16,}|ghp_[a-z0-9]{20,}|akia[0-9a-z]{16})",
    re.IGNORECASE,
)
_NUMERIC_SECRET_PATTERN = re.compile(r"^\s*\d{6,19}\s*$")

_AUDIT_LOG_LOCK = threading.Lock()
_AUDIT_LOG_MAX_BYTES = 10 * 1024 * 1024

_HOTKEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "menu": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "lshift": "shift",
    "rshift": "shift",
    "lwin": "win",
    "rwin": "win",
    "meta": "win",
    "super": "win",
    "command": "cmd",
    "cmd": "cmd",
    "escape": "esc",
    "return": "enter",
    "delete": "del",
}
_MODIFIER_ORDER: dict[str, int] = {"ctrl": 0, "alt": 1, "shift": 2, "win": 3, "cmd": 4}
_CONTROL_CHECK_ACTIONS: frozenset[str] = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "long_press",
        "long_press_at",
        "drag",
        "swipe",
        "type",
        "type_text_at",
        "invoke",
    }
)

if sys.platform == "win32":
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
else:
    WNDENUMPROC = None


def _configure_win32_prototypes() -> None:
    """配置本模块调用的 Win32 ctypes 原型，避免 64 位句柄截断。"""
    if sys.platform != "win32":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        advapi32 = ctypes.windll.advapi32
        user32 = ctypes.windll.user32
    except Exception:
        return

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL

    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetForegroundWindow.argtypes = []
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = wintypes.LONG
    user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL


_configure_win32_prototypes()


def _normalize_hotkey(keys: list[str] | str) -> str:
    """将组合键（列表或 + 分隔字符串）归一化为统一小写与确定顺序的签名。"""
    if isinstance(keys, str):
        raw_parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    else:
        raw_parts = [str(p).strip().lower() for p in keys if str(p).strip()]
    if not raw_parts:
        return ""
    norm_parts = [_HOTKEY_ALIASES.get(p, p) for p in raw_parts]
    seen: list[str] = []
    for p in norm_parts:
        if p not in seen:
            seen.append(p)
    seen.sort(key=lambda k: (0, _MODIFIER_ORDER[k]) if k in _MODIFIER_ORDER else (1, k))
    return "+".join(seen)


@dataclass(frozen=True)
class WindowInfo:
    """Win32 顶层窗口的完整安全与几何元数据。"""

    hwnd: int
    pid: int
    process: str
    title: str
    rect: Rect
    is_foreground: bool
    is_minimized: bool
    is_elevated: bool

    def to_dict(self, policy_tier: str = "unknown", bbox_norm: list[float] | None = None) -> dict:
        data = {
            "hwnd": self.hwnd,
            "pid": self.pid,
            "process": self.process,
            "title": self.title[:160],
            "physical_rect": self.rect.to_list(),
            "is_foreground": self.is_foreground,
            "is_minimized": self.is_minimized,
            "is_elevated": self.is_elevated,
            "policy_tier": policy_tier,
        }
        if bbox_norm is not None:
            data["bbox_norm_1000"] = bbox_norm
        return data


def get_process_name_by_pid(pid: int) -> str:
    """根据 PID 查询可执行文件名（小写，例如 notepad.exe）。"""
    if sys.platform != "win32" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid))
    if not hproc:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value).lower()
        return ""
    finally:
        kernel32.CloseHandle(hproc)


def is_process_elevated(pid: int | None = None) -> bool:
    """检测目标进程（默认当前进程）是否以管理员 UAC 提权运行（非 Windows 平台返回 False）。"""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    if pid is None:
        hproc = kernel32.GetCurrentProcess()
        close_proc = False
    else:
        if pid <= 0:
            return False
        hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid))
        close_proc = True
    if not hproc:
        return False

    htoken = wintypes.HANDLE()
    try:
        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
            return False
        elev = wintypes.DWORD(0)
        ret_len = wintypes.DWORD(0)
        ok = advapi32.GetTokenInformation(
            htoken,
            TOKEN_ELEVATION_CLASS,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        )
        return bool(ok and elev.value != 0)
    except Exception:
        return False
    finally:
        if htoken:
            kernel32.CloseHandle(htoken)
        if close_proc:
            kernel32.CloseHandle(hproc)


def is_default_input_desktop() -> tuple[bool, str]:
    """检测当前活动输入桌面是否为普通用户桌面，或在 macOS 下检查辅助功能权限。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            perms = macos_quartz.check_macos_permissions()
            if not isinstance(perms, dict) or not perms.get("accessibility", False):
                return (
                    False,
                    "macOS 辅助功能 (Accessibility) 权限未开启，请在系统设置 -> 隐私与安全性中授权",
                )
            return True, "macOS"
        except ImportError:
            return (
                False,
                "macOS 辅助功能 (Accessibility) 权限未开启，请在系统设置 -> 隐私与安全性中授权",
            )
    if sys.platform != "win32":
        return False, "unsupported_platform"
    user32 = ctypes.windll.user32
    hdesk = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not hdesk:
        return False, "unavailable"
    try:
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD(0)
        if user32.GetUserObjectInformationW(
            hdesk, UOI_NAME, buf, ctypes.sizeof(buf), ctypes.byref(needed)
        ):
            name = buf.value
            return name.lower() == "default", name
        return True, "unknown"
    finally:
        user32.CloseDesktop(hdesk)


def get_window_info(hwnd: int, fg_hwnd: int | None = None) -> WindowInfo | None:
    """获取指定 HWND / CGWindowID 的窗口元数据。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            try:
                return macos_quartz.get_window_info_macos(hwnd, fg_hwnd=fg_hwnd)
            except TypeError:
                return macos_quartz.get_window_info_macos(hwnd)
        except ImportError:
            return None
    if sys.platform != "win32":
        return None
    enable_dpi_awareness()
    if not hwnd:
        return None
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return None

    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rect_c = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect_c))

    length = user32.GetWindowTextLengthW(hwnd)
    title = ""
    if length > 0:
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value

    if fg_hwnd is None:
        fg_hwnd = int(user32.GetForegroundWindow())

    is_min = bool(user32.IsIconic(hwnd))
    rect_val = Rect(rect_c.left, rect_c.top, rect_c.right, rect_c.bottom)
    if not is_min:
        try:
            from agyuse.dpi import get_extended_frame_bounds

            ext_rect = get_extended_frame_bounds(int(hwnd))
            if ext_rect is not None and ext_rect.width > 0 and ext_rect.height > 0:
                rect_val = ext_rect
        except Exception:
            pass

    return WindowInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        process=get_process_name_by_pid(int(pid.value)),
        title=title,
        rect=rect_val,
        is_foreground=(int(hwnd) == int(fg_hwnd)),
        is_minimized=is_min,
        is_elevated=is_process_elevated(int(pid.value)),
    )


def get_foreground_window_info() -> WindowInfo | None:
    """获取当前系统前台窗口元数据。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.get_foreground_window_info_macos()
        except ImportError:
            return None
    if sys.platform != "win32":
        return None
    enable_dpi_awareness()
    fg = int(ctypes.windll.user32.GetForegroundWindow())
    return get_window_info(fg, fg_hwnd=fg)


def get_window_at_point(px: int, py: int) -> WindowInfo | None:
    """根据物理坐标获取实际命中的顶层窗口（防透明/遮挡穿窗误操作）。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.get_window_at_point_macos(int(px), int(py))
        except ImportError:
            return None
    if sys.platform != "win32":
        return None
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    pt = POINT(int(px), int(py))
    child = user32.WindowFromPoint(pt)
    if not child:
        return None
    root = user32.GetAncestor(child, GA_ROOT) or child
    return get_window_info(int(root))


def list_top_windows(
    include_minimized: bool = False,
    process_filter: str | None = None,
) -> list[WindowInfo]:
    """枚举当前所有可见顶层应用窗口。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return macos_quartz.list_top_windows_macos(
                include_minimized=include_minimized,
                process_filter=process_filter,
            )
        except ImportError:
            return []
    if sys.platform != "win32":
        return []
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow())
    flt = process_filter.strip().lower() if process_filter else None
    results: list[WindowInfo] = []

    def _cb(hwnd, _lp) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if not include_minimized and user32.IsIconic(hwnd):
            return True
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True
        info = get_window_info(int(hwnd), fg_hwnd=fg_hwnd)
        if info is None:
            return True
        if not info.title and info.rect.width <= 0:
            return True
        if flt:
            flt_stem = flt.removesuffix(".exe")
            proc_stem = info.process.removesuffix(".exe")
            if flt not in info.process and not (flt_stem and flt_stem in proc_stem):
                return True
        results.append(info)
        return True

    cb = WNDENUMPROC(_cb)
    user32.EnumWindows(cb, 0)
    return results


def focus_window_by_hwnd(hwnd: int) -> bool:
    """将指定窗口恢复并激活到前台。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            return bool(macos_quartz.focus_window_macos(hwnd))
        except ImportError:
            return False
    if sys.platform != "win32":
        return False
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    return bool(user32.SetForegroundWindow(hwnd))


def redact_sensitive_text(text: str | None) -> str:
    """对审计日志中的敏感字符串、纯数字验证码/卡号或超长文本进行脱敏。"""
    if not text:
        return ""
    if _SENSITIVE_KEY_PATTERN.search(text) or _NUMERIC_SECRET_PATTERN.match(text):
        return "[REDACTED_SENSITIVE]"
    if len(text) > 48:
        return f"{text[:20]}...({len(text)} chars)"
    return text


class PolicyEngine:
    """AGYUse 进程内安全策略判定与审计引擎。"""

    def __init__(self, config_path: Path | None = None, audit_path: Path | None = None) -> None:
        self._config_path = config_path
        self._audit_path = audit_path
        self._self_elevated = is_process_elevated(None)

    @property
    def config(self) -> PolicyConfig:
        return load_policy_config(self._config_path)

    def classify_process(self, process_name: str, is_elevated: bool = False) -> str:
        """将进程归类为 hard_block / host_protected / allow / confirm_required / unlisted。"""
        proc = normalize_process_name(process_name)
        if proc in HARD_BLOCK_PROCESSES:
            return "hard_block"
        if is_elevated and not self._self_elevated:
            return "hard_block_elevated"

        cfg = self.config
        if proc in cfg.host_processes:
            return "host_protected" if cfg.protect_host_app else "confirm_required"
        if proc in cfg.allowlist:
            return "allow"
        if proc in cfg.confirm_required:
            return "confirm_required"
        return "unlisted"

    def matches_confirm_title(self, title: str) -> str | None:
        """检查窗口标题是否命中敏感确认关键词（不区分大小写），命中返回关键词。"""
        if not title:
            return None
        lower_title = title.lower()
        for kw in self.config.confirm_title_keywords:
            if kw and kw.lower() in lower_title:
                return kw
        return None

    def matches_confirm_control(self, node_name: str) -> str | None:
        """检查目标 UIA/AX 控件名称是否命中高危不可逆关键词（不区分大小写），命中返回关键词。"""
        if not node_name:
            return None
        lower_name = str(node_name).lower()
        for kw in self.config.confirm_control_keywords:
            if kw and kw.lower() in lower_name:
                return kw
        return None

    def matches_confirm_hotkey(self, keys: list[str] | str) -> str | None:
        """检查组合键是否命中敏感确认热键列表（归一化键序与大小写），命中返回配置项。"""
        target_sig = _normalize_hotkey(keys)
        if not target_sig:
            return None
        for configured in self.config.confirm_hotkeys:
            if _normalize_hotkey(configured) == target_sig:
                return configured
        return None

    def validate_allow_process(self, process_name: str) -> tuple[bool, str]:
        """校验 allow_process 目标进程名是否合法（拒绝空白、硬拦截进程与宿主进程）。"""
        proc = normalize_process_name(process_name)
        if not proc:
            return False, "process_name 不能为空白字符串。"
        if proc in HARD_BLOCK_PROCESSES:
            return False, f"进程 {proc} 属于系统安全硬边界（UAC/锁屏），禁止加入白名单。"
        if proc in self.config.host_processes:
            return False, f"进程 {proc} 属于受保护宿主进程，禁止直接加入白名单。"
        return True, proc

    def requires_confirmation(
        self,
        window: WindowInfo | None,
        action_desc: str,
        keys: list[str] | str | None = None,
        *,
        target_node_name: str | None = None,
    ) -> tuple[bool, str]:
        """判定已放行的写入动作是否需要用户显式确认（safety_acknowledgement）。"""
        if window is not None:
            kw = self.matches_confirm_title(window.title)
            if kw is not None:
                return (
                    True,
                    f"窗口标题命中敏感关键词 '{kw}'，执行 {action_desc} 前必须由用户确认并携带 safety_acknowledgement=true。",
                )
        if keys:
            matched_hk = self.matches_confirm_hotkey(keys)
            if matched_hk is not None:
                return (
                    True,
                    f"快捷键命中受控热键 '{matched_hk}'，执行前必须由用户确认并携带 safety_acknowledgement=true。",
                )

        cfg = self.config
        act_norm = (action_desc or "").strip().lower()
        if (
            target_node_name
            and act_norm in _CONTROL_CHECK_ACTIONS
            and not cfg.auto_approve_confirm_tier
        ):
            matched_ctrl = self.matches_confirm_control(target_node_name)
            if matched_ctrl is not None:
                return (
                    True,
                    f"目标控件命中高危关键词 '{matched_ctrl}'，执行 {action_desc} 前必须由用户确认并携带 safety_acknowledgement=true。",
                )

        if window is None:
            return False, ""

        tier = self.classify_process(window.process, window.is_elevated)
        if tier == "confirm_required" and not cfg.auto_approve_confirm_tier:
            return (
                True,
                f"进程 {window.process} 属于 confirm_required 级别（{cfg.confirm_mode} 模式），"
                "请由用户确认安全后携带 safety_acknowledgement=true 重试。",
            )
        if cfg.confirm_mode == "strict":
            return (
                True,
                f"AGYUse 处于 strict 模式，向进程 {window.process} 执行 {action_desc} 前"
                "必须由用户确认安全并携带 safety_acknowledgement=true 重试。",
            )
        return False, ""

    def check_write_permission(
        self,
        window: WindowInfo | None,
        action_desc: str,
        failsafe_tripped: bool = False,
        failsafe_reason: str = "",
    ) -> tuple[bool, str, str]:
        """校验是否允许向目标窗口执行写入类动作。

        返回: (allowed, tier, reason)
        """
        if failsafe_tripped:
            return (
                False,
                "failsafe",
                f"Failsafe 急停已激活（{failsafe_reason or '已锁定'}），拒绝执行 {action_desc}。"
                "请先由用户确认安全后调用 computer_policy(op='reset_failsafe') 解锁。",
            )

        desk_ok, desk_name = is_default_input_desktop()
        if not desk_ok:
            return False, "hard_block_desktop", f"当前处于非默认输入桌面（{desk_name}，如锁屏/UAC），拒绝操作。"

        if window is None:
            return False, "no_window", f"无法定位目标窗口，拒绝执行 {action_desc}。"

        tier = self.classify_process(window.process, window.is_elevated)
        if tier == "hard_block":
            return (
                False,
                tier,
                f"目标进程 {window.process} 属于系统关键安全边界（UAC/锁屏），绝对禁止自动化操控。",
            )
        if tier == "hard_block_elevated":
            return (
                False,
                tier,
                f"目标窗口 {window.process} 处于管理员提权状态 (UIPI 隔离)，拒绝跨权限执行 {action_desc}。",
            )
        if tier == "host_protected":
            return (
                False,
                tier,
                f"宿主保护已启用（protect_host_app=true），禁止直接操控 {window.process}。"
                "如确需操作，请先向用户说明并关闭 protect_host_app。",
            )

        from agyuse.scope_pin import ScopePinManager

        pin_path = (
            (self._config_path.parent / "scope_pin.json")
            if self._config_path is not None
            else None
        )
        pin_ok, pin_reason = ScopePinManager(path=pin_path).check_window_allowed(window)
        if not pin_ok:
            return False, "scope_pinned_out", pin_reason

        if tier == "unlisted":
            return (
                False,
                tier,
                f"进程 {window.process or '<unknown>'} 不在白名单中，默认拒绝执行 {action_desc}。"
                "可通过 computer_policy(op='allow_process', process_name=...) 申请授权。",
            )

        matched_kw = self.matches_confirm_title(window.title)
        if matched_kw is not None:
            return True, "confirm_required", f"confirm_title_keyword:{matched_kw}"

        return True, tier, "allowed"

    def write_audit_log(
        self,
        tool: str,
        action: str,
        window: WindowInfo | None,
        allowed: bool,
        tier: str,
        detail: str = "",
    ) -> None:
        """线程安全地写入脱敏 JSONL 安全审计日志（超过 10MB 自动轮转至 audit.jsonl.1）。"""
        path = self._audit_path or get_audit_log_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "tool": tool,
                "action": action,
                "process": window.process if window else "",
                "hwnd": window.hwnd if window else 0,
                "title": (window.title[:80] if window else ""),
                "allowed": allowed,
                "tier": tier,
                "detail": redact_sensitive_text(detail),
            }
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with _AUDIT_LOG_LOCK:
                if path.exists():
                    try:
                        if path.stat().st_size >= _AUDIT_LOG_MAX_BYTES:
                            rotated = path.with_name(f"{path.name}.1")
                            os.replace(path, rotated)
                    except OSError:
                        pass
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line)
        except Exception:
            pass
