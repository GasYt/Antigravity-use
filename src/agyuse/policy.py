"""进程级安全策略引擎、Win32 窗口拓扑枚举、UAC/提权检测与 JSONL 审计日志。"""

from __future__ import annotations

import ctypes
import json
import os
import re
from ctypes import wintypes
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from agyuse.config import (
    HARD_BLOCK_PROCESSES,
    PolicyConfig,
    get_audit_log_path,
    load_policy_config,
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
    r"(password|passwd|secret|token|api[_-]?key|credential|authorization)", re.IGNORECASE
)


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
    if pid <= 0:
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
    """检测目标进程（默认当前进程）是否以管理员 UAC 提权运行。"""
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
    """检测当前活动输入桌面是否为普通用户桌面（排除锁屏 Winlogon / 屏保）。"""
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
    """获取指定 HWND 的窗口元数据。"""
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

    return WindowInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        process=get_process_name_by_pid(int(pid.value)),
        title=title,
        rect=Rect(rect_c.left, rect_c.top, rect_c.right, rect_c.bottom),
        is_foreground=(int(hwnd) == int(fg_hwnd)),
        is_minimized=bool(user32.IsIconic(hwnd)),
        is_elevated=is_process_elevated(int(pid.value)),
    )


def get_foreground_window_info() -> WindowInfo | None:
    """获取当前系统前台窗口元数据。"""
    enable_dpi_awareness()
    fg = int(ctypes.windll.user32.GetForegroundWindow())
    return get_window_info(fg, fg_hwnd=fg)


def get_window_at_point(px: int, py: int) -> WindowInfo | None:
    """根据物理坐标获取实际命中的顶层窗口（防透明/遮挡穿窗误操作）。"""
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
    enable_dpi_awareness()
    user32 = ctypes.windll.user32
    fg_hwnd = int(user32.GetForegroundWindow())
    flt = process_filter.strip().lower() if process_filter else None
    results: list[WindowInfo] = []

    EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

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
        if flt and flt not in info.process:
            return True
        results.append(info)
        return True

    cb = EnumProc(_cb)
    user32.EnumWindows(cb, 0)
    return results


def focus_window_by_hwnd(hwnd: int) -> bool:
    """将指定窗口恢复并激活到前台。"""
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return False
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    return bool(user32.SetForegroundWindow(hwnd))


def redact_sensitive_text(text: str | None) -> str:
    """对审计日志中的敏感字符串或超长文本进行脱敏。"""
    if not text:
        return ""
    if _SENSITIVE_KEY_PATTERN.search(text):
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
        proc = (process_name or "").strip().lower()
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
        if tier == "unlisted":
            return (
                False,
                tier,
                f"进程 {window.process or '<unknown>'} 不在白名单中，默认拒绝执行 {action_desc}。"
                "可通过 computer_policy(op='allow_process', process_name=...) 申请授权。",
            )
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
        """写入脱敏 JSONL 安全审计日志。"""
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
            with path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception:
            pass
