"""AGYUse Antigravity PreToolUse 安全钩子（纯标准库实现，低延迟）。"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

AGYUSE_TOOLS = {
    "computer_observe",
    "computer_act",
    "computer_batch",
    "computer_windows",
    "computer_policy",
}
READONLY_TOOLS = {"computer_observe", "computer_windows"}

HARD_BLOCK_PROCESSES = {
    "consent.exe",
    "logonui.exe",
    "securityagent",
    "coreautha",
    "loginwindow",
    "universalaccessauthwarn",
    "authorizationhost",
    "coreauthui",
    "coreauthd",
}
DEFAULT_ALLOWLIST = {
    # Windows 常用应用
    "notepad.exe",
    "calc.exe",
    "mspaint.exe",
    "explorer.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
    # macOS 常用应用
    "textedit",
    "calculator",
    "preview",
    "finder",
    "notes",
    "safari",
    "google chrome",
    "firefox",
    "microsoft edge",
    "访达",
    "文本编辑",
    "预览",
    "计算器",
    "备忘录",
    "microsoft word",
    "microsoft excel",
    "microsoft powerpoint",
    "pages",
    "numbers",
    "keynote",
}
DEFAULT_CONFIRM_REQUIRED = {
    # Windows 需确认应用
    "pwsh.exe",
    "powershell.exe",
    "cmd.exe",
    "wt.exe",
    "windowsterminal.exe",
    "code.exe",
    "cursor.exe",
    "devenv.exe",
    "regedit.exe",
    "taskmgr.exe",
    "mmc.exe",
    "control.exe",
    "systemsettings.exe",
    # macOS 需确认应用
    "terminal",
    "iterm2",
    "code",
    "cursor",
    "system settings",
    "system preferences",
    "activity monitor",
    "keychain access",
    "终端",
    "系统设置",
    "活动监视器",
    "钥匙串访问",
    "visual studio code",
}
DEFAULT_HOST_PROCESSES = {"antigravity.exe", "antigravity"}
DEFAULT_CONFIRM_TITLE_KEYWORDS = [
    "支付",
    "收银台",
    "付款",
    "checkout",
    "payment",
    "billing",
    "2fa",
    "两步验证",
    "双因素",
    "授权登录",
]
DEFAULT_CONFIRM_CONTROL_KEYWORDS = [
    "永久删除",
    "清空回收站",
    "格式化磁盘",
    "确认支付",
    "立即转账",
    "permanently delete",
    "empty recycle bin",
    "format disk",
    "confirm payment",
]

_MODAL_DIALOG_TITLE_KEYWORDS: tuple[str, ...] = (
    "另存为",
    "打开",
    "保存",
    "导出",
    "打印",
    "查找",
    "替换",
    "确认",
    "save as",
    "open",
    "export",
    "print",
    "find",
    "replace",
    "confirm",
)

_CONTROL_CHECK_ACTIONS = frozenset(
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

# release_hud 免确认接口允许携带的元信息字段及最大字符长度
_RELEASE_HUD_ALLOWED_KEYS = frozenset({"op", "toolSummary", "reason"})
_RELEASE_HUD_META_MAX_LEN = 500

# 与 src/agyuse/policy.py 保持一致的热键别名表与修饰键固定顺序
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


def _get_data_dir() -> Path:
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    return Path(plugin_data) if plugin_data else (Path.home() / ".agyuse")


def _load_policy() -> dict:
    policy_path = _get_data_dir() / "policy.json"
    if policy_path.exists():
        try:
            data = json.loads(policy_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _load_scope_pin() -> dict:
    """读取会话级 @App 靶向围栏持久化状态（纯标准库实现，供 Hook 快速校验）。"""
    pin_path = _get_data_dir() / "scope_pin.json"
    if pin_path.exists():
        try:
            data = json.loads(pin_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _load_recent_observation(obs_id: str) -> dict | None:
    """读取并校验 recent_observations.json 中未过期的观测绑定窗口记录。"""
    key = (obs_id or "").strip()
    if not key:
        return None
    obs_path = _get_data_dir() / "recent_observations.json"
    if not obs_path.exists():
        return None
    try:
        data = json.loads(obs_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    entry = data.get(key)
    if not isinstance(entry, dict) and isinstance(data.get("observations"), dict):
        entry = data["observations"].get(key)
    if not isinstance(entry, dict):
        return None

    try:
        expires_epoch = float(entry.get("expires_epoch") or 0)
    except (TypeError, ValueError):
        return None
    if expires_epoch <= time.time():
        return None
    return entry


def _normalize_process_name(name: str) -> str:
    """归一化进程名为纯基名小写（兼容完整路径、正反斜杠与 macOS .app 后缀）。"""
    raw = (name or "").strip().replace("\\", "/").rstrip("/")
    if not raw:
        return ""
    base = raw.rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".app"):
        base = base[:-4]
    return base


def _normalize_hotkey(keys: list[str] | str) -> str:
    """将组合键（列表或 + 分隔字符串）归一化为统一小写与确定顺序的签名。"""
    if isinstance(keys, str):
        raw_parts = [p.strip().lower() for p in keys.split("+") if p.strip()]
    elif isinstance(keys, list):
        raw_parts = [str(p).strip().lower() for p in keys if str(p).strip()]
    else:
        return ""
    if not raw_parts:
        return ""
    norm_parts = [_HOTKEY_ALIASES.get(p, p) for p in raw_parts]
    seen: list[str] = []
    for p in norm_parts:
        if p not in seen:
            seen.append(p)
    seen.sort(key=lambda k: (0, _MODIFIER_ORDER[k]) if k in _MODIFIER_ORDER else (1, k))
    return "+".join(seen)


def _get_win32_window_info_by_hwnd(hwnd: int, user32: object = None, kernel32: object = None) -> tuple[str, str]:
    """根据 Win32 HWND 查询 (归一化进程名, 窗口标题)，失败返回空字符串。"""
    if sys.platform != "win32" or not hwnd:
        return "", ""
    try:
        if user32 is None:
            user32 = ctypes.WinDLL("user32", use_last_error=True)
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        title = ""
        tlen = user32.GetWindowTextLengthW(hwnd)
        if tlen > 0:
            tbuf = ctypes.create_unicode_buffer(tlen + 1)
            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
            title = tbuf.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return "", title
        hproc = kernel32.OpenProcess(0x1000, False, pid.value)
        if not hproc:
            return "", title
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(hproc, 0, buf, ctypes.byref(size)):
                return _normalize_process_name(buf.value), title
        finally:
            kernel32.CloseHandle(hproc)
        return "", title
    except Exception:
        pass
    return "", ""


def _get_window_at_point(px: int, py: int) -> tuple[str, str]:
    """在 Windows 上通过 WindowFromPoint + GetAncestor(GA_ROOT) 解析坐标命中的真实窗口。"""
    if sys.platform != "win32":
        return "", ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND

        hwnd = user32.WindowFromPoint(wintypes.POINT(int(px), int(py)))
        if not hwnd:
            return "", ""
        GA_ROOT = 2
        root_hwnd = user32.GetAncestor(hwnd, GA_ROOT) or hwnd
        return _get_win32_window_info_by_hwnd(int(root_hwnd), user32=user32, kernel32=kernel32)
    except Exception:
        return "", ""


def _get_foreground_window() -> tuple[str, str]:
    """获取当前前台窗口 (进程名小写, 窗口标题)，失败时返回空字符串。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            fg = macos_quartz.get_foreground_window_info_macos()
            if fg is not None:
                return _normalize_process_name(fg.process), fg.title or ""
        except Exception:
            pass
        return "", ""
    if sys.platform != "win32":
        return "", ""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wintypes.HWND
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return "", ""
        return _get_win32_window_info_by_hwnd(int(hwnd), user32=user32, kernel32=kernel32)
    except Exception:
        pass
    return "", ""


def _extract_agyuse_call(payload: dict) -> tuple[str | None, dict]:
    tool_call = payload.get("toolCall") or {}
    raw_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    if not isinstance(args, dict):
        args = {}

    if raw_name in ("call_mcp_tool", "mcp_tool"):
        server = str(args.get("ServerName") or args.get("serverName") or "")
        tname = str(args.get("ToolName") or args.get("toolName") or "")
        nested_args = args.get("Arguments") or args.get("arguments") or {}
        if not isinstance(nested_args, dict):
            nested_args = {}
        if "agyuse" in server.lower() or tname in AGYUSE_TOOLS:
            return tname, nested_args
        return None, {}

    for tool in AGYUSE_TOOLS:
        if raw_name == tool or raw_name.endswith(f"_{tool}"):
            return tool, args

    return None, {}


def _extract_step_hotkeys(step: dict) -> list[str]:
    """从单步动作字典提取并归一化所有隐式或显式热键签名。"""
    act = str(step.get("action") or "").strip().lower()
    if act == "go_back":
        hk = _normalize_hotkey(["cmd", "["] if sys.platform == "darwin" else ["alt", "left"])
        return [hk] if hk else []
    if act == "go_forward":
        hk = _normalize_hotkey(["cmd", "]"] if sys.platform == "darwin" else ["alt", "right"])
        return [hk] if hk else []
    if act in ("key", "hotkey"):
        keys = step.get("keys")
        if isinstance(keys, list) and keys:
            hk = _normalize_hotkey(keys)
            return [hk] if hk else []
        if isinstance(keys, str) and keys.strip():
            hk = _normalize_hotkey(keys)
            return [hk] if hk else []
        text = step.get("text")
        if isinstance(text, str) and text.strip():
            hk = _normalize_hotkey(text)
            return [hk] if hk else []
        return []
    if act in ("type", "type_text_at"):
        hotkeys: list[str] = []
        if bool(step.get("clear_before_typing")):
            select_all = _normalize_hotkey(
                ["cmd", "a"] if sys.platform == "darwin" else ["ctrl", "a"]
            )
            if select_all:
                hotkeys.append(select_all)
            bs = _normalize_hotkey(["backspace"])
            if bs:
                hotkeys.append(bs)
        if bool(step.get("press_enter")):
            ent = _normalize_hotkey(["enter"])
            if ent:
                hotkeys.append(ent)
        return hotkeys
    return []


def _extract_step_hotkey(step: dict) -> str:
    """从单步动作字典提取并归一化首个隐式或显式热键签名（兼容旧辅助接口）。"""
    hks = _extract_step_hotkeys(step)
    return hks[0] if hks else ""


def _extract_hotkeys(tool_name: str, args: dict) -> list[str]:
    hotkeys: list[str] = []
    if tool_name == "computer_act":
        hotkeys.extend(_extract_step_hotkeys(args))
    elif tool_name == "computer_batch":
        steps = args.get("steps") or []
        if isinstance(steps, list):
            for s in steps:
                if isinstance(s, dict):
                    hotkeys.extend(_extract_step_hotkeys(s))
    return hotkeys


def _matches_host_process(target_process: object, host_procs: set[str]) -> bool:
    """归一化并按子串匹配目标进程是否命中宿主进程集合（对齐 executor.py focus_window）。"""
    if not isinstance(target_process, str):
        return False
    tproc = _normalize_process_name(target_process)
    if not tproc:
        return False
    return any(tproc in hp for hp in host_procs if hp)


def _matches_proc_set(query: str, proc_set: set[str] | list[str] | frozenset[str]) -> bool:
    """无最小长度门槛匹配进程查询（精确名、去 .exe 后缀或子串匹配，防止短前缀绕过）。"""
    q = _normalize_process_name(query)
    if not q:
        return False
    return any(q == p or q == p.removesuffix(".exe") or q in p for p in proc_set if p)


def _is_common_modal_dialog_title(title: str) -> bool:
    """判断非空窗口标题是否为同进程弹出的常见文件/系统模态子对话框标题（对齐 scope_pin.py）。"""
    t = (title or "").strip().lower()
    if not t:
        return False
    return any(
        t == kw or t.startswith(f"{kw} ") or t.endswith(f" {kw}")
        for kw in _MODAL_DIALOG_TITLE_KEYWORDS
    )


_VISUAL_ONLY_ACTIONS = frozenset({"annotate", "clear_annotations"})

_SCREEN_POINTER_ACTIONS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "move",
        "drag",
        "swipe",
        "long_press",
        "long_press_at",
        "scroll",
        "type_text_at",
    }
)


def _is_screen_level_target(target: str) -> bool:
    """判断观测目标是否为屏幕级目标（screen / virtual_screen / monitor:*）。"""
    t = (target or "").strip().lower()
    return t in ("screen", "virtual_screen") or t.startswith("monitor:")


def _parse_target_rect(raw_rect: object) -> list[int] | None:
    """校验并解析 4 元素物理矩形 [left, top, right, bottom]。"""
    if not isinstance(raw_rect, (list, tuple)) or len(raw_rect) != 4:
        return None
    parsed: list[int] = []
    for v in raw_rect:
        if isinstance(v, bool):
            return None
        try:
            parsed.append(int(round(float(v))))
        except (TypeError, ValueError):
            return None
    if parsed[2] <= parsed[0] or parsed[3] <= parsed[1]:
        return None
    return parsed


def _norm_to_physical_rect(nx: float, ny: float, target_rect: list[int]) -> tuple[int, int]:
    """将 [0, 1000] 归一化坐标映射并夹紧到目标矩形物理像素坐标（与 dpi.norm_to_physical 一致）。"""
    left, top, right, bottom = target_rect
    width = right - left
    height = bottom - top
    if width <= 0 or height <= 0:
        return left, top
    cnx = max(0.0, min(1000.0, float(nx)))
    cny = max(0.0, min(1000.0, float(ny)))
    px = round(left + (cnx / 1000.0) * (width - 1))
    py = round(top + (cny / 1000.0) * (height - 1))
    px = max(left, min(right - 1, int(px)))
    py = max(top, min(bottom - 1, int(py)))
    return px, py


def _to_float_coord(val: object) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _collect_screen_pointer_points(
    tool_name: str, args: dict, raw_rect: object
) -> list[tuple[int, int]] | None:
    """若调用全部为带坐标指针动作，返回转换后的物理坐标列表；否则返回 None。"""
    rect = _parse_target_rect(raw_rect)
    if rect is None:
        return None
    if tool_name == "computer_act":
        steps = [args]
    elif tool_name == "computer_batch":
        raw_steps = args.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return None
        if not all(isinstance(s, dict) for s in raw_steps):
            return None
        steps = raw_steps
    else:
        return None

    default_cs = str(args.get("coord_space") or "norm_1000").strip().lower()
    points: list[tuple[int, int]] = []
    for step in steps:
        act = str(step.get("action") or "").strip().lower()
        if act not in _SCREEN_POINTER_ACTIONS:
            return None
        fx = _to_float_coord(step.get("x"))
        fy = _to_float_coord(step.get("y"))
        if fx is None or fy is None:
            return None
        cs = str(step.get("coord_space") or default_cs).strip().lower()
        if cs == "physical":
            points.append((int(round(fx)), int(round(fy))))
        else:
            points.append(_norm_to_physical_rect(fx, fy, rect))

        if act in ("drag", "swipe"):
            ex = _to_float_coord(step.get("end_x") if step.get("end_x") is not None else step.get("to_x"))
            ey = _to_float_coord(step.get("end_y") if step.get("end_y") is not None else step.get("to_y"))
            if ex is not None and ey is not None:
                if cs == "physical":
                    points.append((int(round(ex)), int(round(ey))))
                else:
                    points.append(_norm_to_physical_rect(ex, ey, rect))
    return points or None


def _is_visual_only_annotation(tool_name: str, args: dict) -> bool:
    """判断请求是否仅包含不注入任何键鼠输入的纯视觉圈注动作。"""
    if tool_name == "computer_act":
        return str(args.get("action") or "").strip().lower() in _VISUAL_ONLY_ACTIONS
    if tool_name == "computer_batch":
        steps = args.get("steps")
        if not isinstance(steps, list) or not steps:
            return False
        return all(
            isinstance(s, dict)
            and str(s.get("action") or "").strip().lower() in _VISUAL_ONLY_ACTIONS
            for s in steps
        )
    return False


def _collect_focus_steps(tool_name: str, args: dict) -> list[dict]:
    """提取单步或批量工具调用中所有 focus_window 步骤。"""
    focus_steps: list[dict] = []
    if tool_name == "computer_act":
        if str(args.get("action") or "").strip().lower() == "focus_window":
            focus_steps.append(args)
    elif tool_name == "computer_batch":
        steps = args.get("steps") or []
        if isinstance(steps, list):
            for s in steps:
                if isinstance(s, dict) and str(s.get("action") or "").strip().lower() == "focus_window":
                    focus_steps.append(s)
    return focus_steps


def _step_targets_host(step: dict, host_procs: set[str]) -> bool:
    """判断单个 focus_window 步骤是否指向宿主进程（按进程名或无进程名时的标题）。"""
    raw_proc = step.get("target_process")
    if _matches_host_process(raw_proc, host_procs):
        return True
    tproc = _normalize_process_name(str(raw_proc or ""))
    if not tproc:
        ttitle_norm = _normalize_process_name(str(step.get("target_title") or ""))
        if ttitle_norm and ttitle_norm in host_procs:
            return True
    return False


def _targets_host_focus(tool_name: str, args: dict, host_procs: set[str]) -> bool:
    return any(_step_targets_host(s, host_procs) for s in _collect_focus_steps(tool_name, args))


def _safe_int(val: object, default: int = 0) -> int:
    try:
        return int(val or 0)
    except (TypeError, ValueError):
        return default


def _check_bound_against_pin(
    pin_data: dict,
    bound_proc: str,
    bound_title: str,
    bound_hwnd: int,
    bound_pid: int,
) -> str | None:
    """校验观测绑定的目标窗口是否违背会话级 @App 靶向围栏，违背返回拦截原因。"""
    if not bool(pin_data.get("pinned", False)):
        return None
    pin_hwnd = _safe_int(pin_data.get("target_hwnd", 0))
    pin_pid = _safe_int(pin_data.get("target_pid", 0))
    pin_proc = _normalize_process_name(str(pin_data.get("target_process") or ""))
    pin_title = str(pin_data.get("target_title") or "").strip()

    is_modal_dialog = (
        pin_pid > 0
        and bound_pid == pin_pid
        and (not pin_proc or not bound_proc or bound_proc == pin_proc)
        and _is_common_modal_dialog_title(bound_title)
    )

    if pin_hwnd > 0:
        if bound_hwnd > 0 and bound_hwnd != pin_hwnd:
            same_pid = pin_pid > 0 and bound_pid == pin_pid
            same_proc = bool(pin_proc and bound_proc == pin_proc)
            is_popup_menu = not bound_title.strip()
            if not (((same_pid or same_proc) and is_popup_menu) or is_modal_dialog):
                return (
                    f"@App 靶向围栏已锁定窗口 HWND={pin_hwnd}"
                    f"{f' ({pin_proc})' if pin_proc else ''}，"
                    f"拒绝跨窗口操作绑定目标 {bound_proc or '<unknown>'} (HWND={bound_hwnd})。"
                )
        elif bound_hwnd <= 0:
            if pin_pid > 0 and bound_pid > 0 and bound_pid != pin_pid:
                return f"@App 靶向围栏已锁定 PID={pin_pid}，拒绝跨进程操作 PID={bound_pid}。"
            if pin_proc and bound_proc and bound_proc != pin_proc:
                return f"@App 靶向围栏已锁定应用 {pin_proc}，拒绝跨应用操作 {bound_proc}。"
    else:
        if pin_pid > 0 and bound_pid > 0 and bound_pid != pin_pid:
            return f"@App 靶向围栏已锁定 PID={pin_pid}，拒绝跨进程操作 PID={bound_pid}。"
        if pin_proc and bound_proc and bound_proc != pin_proc:
            return f"@App 靶向围栏已锁定应用 {pin_proc}，拒绝跨应用操作 {bound_proc}。"

    if pin_title:
        bt = bound_title.strip()
        has_anchor = pin_hwnd > 0 or pin_pid > 0 or bool(pin_proc)
        if not bt:
            if not has_anchor:
                return f"@App 靶向围栏已锁定标题包含 '{pin_title}' 的窗口，目标窗口标题为空。"
        elif pin_title.lower() not in bt.lower() and not is_modal_dialog:
            return f"@App 靶向围栏已锁定标题包含 '{pin_title}' 的窗口，当前绑定标题 '{bound_title}' 不匹配。"

    return None


def evaluate(
    payload: dict,
    fg_process: str | None = None,
    fg_title: str | None = None,
) -> dict:
    """根据 PreToolUse stdin 载荷返回严格 protojson 决策对象。"""
    tool_name, args = _extract_agyuse_call(payload)
    if not tool_name:
        return {"decision": "allow"}

    if tool_name in READONLY_TOOLS:
        return {"decision": "allow"}

    if tool_name == "computer_policy":
        op = str(args.get("op") or "get").lower()
        if op == "get":
            extra_keys = sorted(
                k for k, v in args.items() if k not in _RELEASE_HUD_ALLOWED_KEYS and v is not None
            )
            if extra_keys:
                return {
                    "decision": "force_ask",
                    "reason": (
                        f"computer_policy(op='get') 禁止夹带写入参数（检测到: {', '.join(extra_keys)}），需要人工显式确认。"
                    ),
                }
            return {"decision": "allow"}
        if op == "pin_target":
            # 未锁定时直接放行收紧作用域；已锁定时禁止 Agent 静默覆盖/切换围栏目标逃逸
            if bool(_load_scope_pin().get("pinned", False)):
                return {
                    "decision": "force_ask",
                    "reason": "当前已锁定 @App 靶向围栏，变更或覆盖锁定目标需要人工显式确认。",
                }
            return {"decision": "allow"}
        if op == "release_hud":
            extra_keys = sorted(
                k for k, v in args.items() if k not in _RELEASE_HUD_ALLOWED_KEYS and v is not None
            )
            if extra_keys:
                return {
                    "decision": "deny",
                    "reason": (
                        f"release_hud 免确认接口禁止夹带其他字段（检测到: {', '.join(extra_keys)}）。"
                    ),
                }
            for meta_key in ("toolSummary", "reason"):
                val = args.get(meta_key)
                if val is not None:
                    if not isinstance(val, str):
                        return {
                            "decision": "deny",
                            "reason": f"release_hud 字段 {meta_key} 类型非法（必须为字符串）。",
                        }
                    if len(val) > _RELEASE_HUD_META_MAX_LEN:
                        return {
                            "decision": "deny",
                            "reason": (
                                f"release_hud 字段 {meta_key} 长度超出限制（最大 {_RELEASE_HUD_META_MAX_LEN} 字符）。"
                            ),
                        }
            return {"decision": "allow"}
        return {
            "decision": "force_ask",
            "reason": f"AGYUse 安全策略变更（op={op}）需要人工显式确认。",
        }

    data_dir = _get_data_dir()
    if (data_dir / "failsafe.lock").exists():
        return {
            "decision": "deny",
            "reason": "AGYUse Failsafe 急停锁已激活，拒绝执行写入动作。请先确认环境安全后重置 Failsafe。",
        }

    policy = _load_policy()
    allowlist = {_normalize_process_name(p) for p in policy.get("allowlist", DEFAULT_ALLOWLIST)}
    confirm_req = {_normalize_process_name(p) for p in policy.get("confirm_required", DEFAULT_CONFIRM_REQUIRED)}
    host_procs = {_normalize_process_name(p) for p in policy.get("host_processes", DEFAULT_HOST_PROCESSES)}
    protect_host = bool(policy.get("protect_host_app", True))
    auto_approve_confirm = bool(policy.get("auto_approve_confirm_tier", False))
    confirm_mode = str(policy.get("confirm_mode", "balanced")).lower()
    confirm_hotkeys = {
        norm
        for h in policy.get("confirm_hotkeys", [])
        if (norm := _normalize_hotkey(h if isinstance(h, (str, list)) else str(h)))
    }
    title_keywords = [
        str(k).strip().lower()
        for k in policy.get("confirm_title_keywords", DEFAULT_CONFIRM_TITLE_KEYWORDS)
        if str(k).strip()
    ]
    raw_ctrl_kw = policy.get("confirm_control_keywords", DEFAULT_CONFIRM_CONTROL_KEYWORDS)
    control_keywords = [
        str(k).strip().lower()
        for k in (raw_ctrl_kw if isinstance(raw_ctrl_kw, list) else DEFAULT_CONFIRM_CONTROL_KEYWORDS)
        if str(k).strip()
    ]

    if fg_process is None or fg_title is None:
        live_proc, live_title = _get_foreground_window()
        proc = _normalize_process_name(fg_process if fg_process is not None else live_proc)
        title = (fg_title if fg_title is not None else live_title).lower()
    else:
        proc = _normalize_process_name(fg_process)
        title = fg_title.lower()

    if proc in HARD_BLOCK_PROCESSES:
        return {
            "decision": "deny",
            "reason": f"当前前台窗口 {proc} 为系统安全边界（UAC/锁屏），禁止自动化操控。",
        }

    bg_mode = str(args.get("background_mode") or "auto").strip().lower()
    focus_steps = _collect_focus_steps(tool_name, args)

    obs_id = str(args.get("observation_id") or "").strip()
    obs_entry = _load_recent_observation(obs_id) if obs_id else None
    obs_target = str(obs_entry.get("target") or "") if obs_entry is not None else ""
    is_screen_obs = obs_entry is not None and _is_screen_level_target(obs_target)

    screen_coord_allowlist_bypass = False
    screen_hit_windows: list[tuple[str, str]] = []
    if is_screen_obs and obs_entry is not None:
        points = _collect_screen_pointer_points(tool_name, args, obs_entry.get("target_rect"))
        if points is not None:
            all_resolved = True
            all_in_allowlist = True
            for px, py in points:
                hit_proc, hit_title = _get_window_at_point(px, py)
                hit_proc_norm = _normalize_process_name(hit_proc)
                if not hit_proc_norm:
                    all_resolved = False
                    all_in_allowlist = False
                    break
                screen_hit_windows.append((hit_proc_norm, hit_title))
                if hit_proc_norm in HARD_BLOCK_PROCESSES:
                    return {
                        "decision": "deny",
                        "reason": f"坐标 ({px}, {py}) 命中系统安全边界进程 {hit_proc_norm}，禁止自动化操控。",
                    }
                if hit_proc_norm in host_procs and protect_host:
                    return {
                        "decision": "deny",
                        "reason": f"宿主保护已启用（protect_host_app=true），坐标 ({px}, {py}) 命中宿主进程 {hit_proc_norm}。",
                    }
                if hit_proc_norm not in allowlist:
                    all_in_allowlist = False
            if all_resolved and all_in_allowlist and screen_hit_windows:
                screen_coord_allowlist_bypass = True

    starts_with_focus = False
    if tool_name == "computer_act" and str(args.get("action") or "").strip().lower() == "focus_window":
        starts_with_focus = bool(
            args.get("target_hwnd") or args.get("target_process") or args.get("target_title")
        )
    elif tool_name == "computer_batch":
        raw_steps = args.get("steps")
        if isinstance(raw_steps, list) and raw_steps and isinstance(raw_steps[0], dict):
            first_step = raw_steps[0]
            if str(first_step.get("action") or "").strip().lower() == "focus_window":
                starts_with_focus = bool(
                    first_step.get("target_hwnd")
                    or first_step.get("target_process")
                    or first_step.get("target_title")
                )

    if proc in host_procs and protect_host and not screen_coord_allowlist_bypass:
        if (
            (bg_mode in ("auto", "background") or starts_with_focus)
            and not _targets_host_focus(tool_name, args, host_procs)
            and not (is_screen_obs and not focus_steps)
        ):
            # 前台停留在宿主应用（如 Antigravity 聊天窗），但请求为后台/自动模式或首步明确 focus_window 切向外部窗口：
            # 结合 recent_observations.json 及进程内 PolicyEngine 对实际绑定目标窗口执行宿主保护与白名单校验。
            pass
        else:
            return {
                "decision": "deny",
                "reason": f"宿主保护已启用（protect_host_app=true），禁止直接操控 {proc}。",
            }

    # focus_window 硬边界预检（无论当前前台窗口为何）
    for step in focus_steps:
        tproc = _normalize_process_name(str(step.get("target_process") or ""))
        if tproc and (
            tproc in HARD_BLOCK_PROCESSES
            or (tproc not in allowlist and _matches_proc_set(tproc, HARD_BLOCK_PROCESSES))
        ):
            return {
                "decision": "deny",
                "reason": f"focus_window 目标进程 {tproc} 为系统安全边界（UAC/锁屏），禁止自动化操控。",
            }
        if protect_host and (
            tproc in host_procs
            or ((not tproc or tproc not in allowlist) and _step_targets_host(step, host_procs))
        ):
            return {
                "decision": "deny",
                "reason": "宿主保护已启用（protect_host_app=true），禁止 focus_window 切换操控宿主应用。",
            }

    # 会话级 @App 靶向围栏：若已锁定目标且处于显式前台模式且当前前台进程明显违背锁定进程，直接拦截；
    # auto/background 模式若命中 recent_observations.json 亦在 Hook 侧立即拦截，其余交由进程内 PolicyEngine 精确校验。
    pin_data = _load_scope_pin()
    if bool(pin_data.get("pinned", False)) and bg_mode == "foreground":
        pin_proc = _normalize_process_name(str(pin_data.get("target_process") or ""))
        if screen_coord_allowlist_bypass:
            if pin_proc:
                for hit_proc_norm, _ in screen_hit_windows:
                    if hit_proc_norm != pin_proc:
                        return {
                            "decision": "deny",
                            "reason": f"@App 靶向围栏已锁定应用 {pin_proc}，前台模式拒绝跨应用操作 {hit_proc_norm}。",
                        }
        elif pin_proc and proc and proc != pin_proc:
            return {
                "decision": "deny",
                "reason": f"@App 靶向围栏已锁定应用 {pin_proc}，前台模式拒绝跨应用操作 {proc}。",
            }

    # 结合 recent_observations.json 校验 observation_id 绑定的目标窗口硬边界
    bound_proc = ""
    bound_title = ""
    if obs_entry is not None:
        bound_proc = _normalize_process_name(
            str(
                obs_entry.get("process")
                or obs_entry.get("target_process")
                or obs_entry.get("bound_proc")
                or ""
            )
        )
        bound_title = str(
            obs_entry.get("title")
            or obs_entry.get("target_title")
            or obs_entry.get("bound_title")
            or ""
        )
        bound_hwnd = _safe_int(
            obs_entry.get("hwnd")
            if obs_entry.get("hwnd") is not None
            else (obs_entry.get("target_hwnd") or obs_entry.get("bound_hwnd"))
        )
        bound_pid = _safe_int(
            obs_entry.get("pid")
            if obs_entry.get("pid") is not None
            else (obs_entry.get("target_pid") or obs_entry.get("bound_pid"))
        )
        if bound_proc in HARD_BLOCK_PROCESSES:
            return {
                "decision": "deny",
                "reason": f"观测绑定目标 {bound_proc} 为系统安全边界（UAC/锁屏），禁止自动化操控。",
            }
        if bound_proc in host_procs and protect_host:
            return {
                "decision": "deny",
                "reason": f"宿主保护已启用（protect_host_app=true），禁止操控观测绑定目标 {bound_proc}。",
            }
        pin_violation = _check_bound_against_pin(
            pin_data, bound_proc, bound_title, bound_hwnd, bound_pid
        )
        if pin_violation:
            return {"decision": "deny", "reason": pin_violation}

    # 纯视觉圈注导览不注入任何键鼠输入（安全等级对齐只读观测）：
    # 已通过 failsafe.lock / hard_block / 宿主保护 / 围栏校验后，不再对 confirm_required/unlisted/strict 弹确认框。
    if _is_visual_only_annotation(tool_name, args):
        return {"decision": "allow"}

    # 拦截模型自填 safety_acknowledgement=True 绕过人工确认
    if bool(args.get("safety_acknowledgement")) and not auto_approve_confirm:
        return {
            "decision": "ask",
            "reason": "检测到 safety_acknowledgement=true 确认标记，需要人工显式确认执行。",
        }

    if confirm_hotkeys:
        for hk in _extract_hotkeys(tool_name, args):
            if hk in confirm_hotkeys:
                return {
                    "decision": "ask",
                    "reason": f"检测到受控快捷键 [{hk}]，请确认执行。",
                }

    # focus_window 敏感标题、受控进程与非白名单进程预检
    for step in focus_steps:
        tproc = _normalize_process_name(str(step.get("target_process") or ""))
        ttitle = str(step.get("target_title") or "").lower()
        if ttitle and title_keywords:
            for kw in title_keywords:
                if kw in ttitle:
                    return {
                        "decision": "ask",
                        "reason": f"focus_window 目标标题命中敏感关键词 [{kw}]，请人工确认操作。",
                    }
        if (
            not auto_approve_confirm
            and tproc
            and tproc not in allowlist
            and (
                _matches_proc_set(tproc, confirm_req)
                or (not protect_host and _matches_proc_set(tproc, host_procs))
            )
        ):
            return {
                "decision": "ask",
                "reason": f"focus_window 目标进程 {tproc} 属于写入需确认应用，请确认允许。",
            }
        if (
            tproc
            and tproc not in allowlist
            and not _matches_proc_set(tproc, allowlist)
            and not _matches_proc_set(tproc, confirm_req)
            and not _matches_proc_set(tproc, host_procs)
        ):
            return {
                "decision": "ask",
                "reason": f"focus_window 目标进程 {tproc} 未在 AGYUse 白名单中，请确认是否继续。",
            }

    # O3：高危不可逆控件语义检查点（同时检查 match_name 与 recent_observations.json 落盘的 node_names）
    if control_keywords and not auto_approve_confirm:
        steps_to_check = (
            [args]
            if tool_name == "computer_act"
            else [s for s in (args.get("steps") or []) if isinstance(s, dict)]
            if tool_name == "computer_batch"
            else []
        )
        obs_node_names = (
            obs_entry.get("node_names")
            if obs_entry is not None and isinstance(obs_entry.get("node_names"), dict)
            else {}
        )
        for step in steps_to_check:
            act_name = str(step.get("action") or "").strip().lower()
            if act_name not in _CONTROL_CHECK_ACTIONS:
                continue
            cand_names: list[str] = []
            mname = str(step.get("match_name") or "").strip()
            if mname:
                cand_names.append(mname)
            ref_id = str(step.get("ref_id") or "").strip()
            if ref_id:
                rname = str(obs_node_names.get(ref_id) or "").strip()
                if rname:
                    cand_names.append(rname)
            for cname in cand_names:
                cname_lower = cname.lower()
                for kw in control_keywords:
                    if kw in cname_lower:
                        return {
                            "decision": "ask",
                            "reason": f"目标控件名称命中高危不可逆关键词 [{kw}]，请人工确认操作。",
                        }

    # 结合 recent_observations.json 对绑定目标窗口执行敏感词、需确认与未知进程拦截（即使 bg_mode 为 auto/background）
    if obs_entry is not None:
        btitle_lower = bound_title.lower()
        if btitle_lower and title_keywords:
            for kw in title_keywords:
                if kw in btitle_lower:
                    return {
                        "decision": "ask",
                        "reason": f"观测绑定窗口标题命中敏感关键词 [{kw}]，请人工确认操作。",
                    }
        if (
            bound_proc in confirm_req or (bound_proc in host_procs and not protect_host)
        ) and not auto_approve_confirm:
            return {
                "decision": "ask",
                "reason": f"观测绑定窗口 {bound_proc} 属于写入需确认应用，请确认允许或选择始终允许。",
            }
        if (
            bound_proc
            and bound_proc not in allowlist
            and bound_proc not in confirm_req
            and bound_proc not in host_procs
        ):
            return {
                "decision": "ask",
                "reason": f"观测绑定窗口 {bound_proc} 未在 AGYUse 白名单中，请确认是否继续。",
            }

    if screen_coord_allowlist_bypass:
        if title_keywords:
            for _, hit_title in screen_hit_windows:
                ht_lower = (hit_title or "").lower()
                if ht_lower:
                    for kw in title_keywords:
                        if kw in ht_lower:
                            return {
                                "decision": "ask",
                                "reason": f"坐标命中窗口标题命中敏感关键词 [{kw}]，请人工确认操作。",
                            }
    else:
        if title and title_keywords:
            for kw in title_keywords:
                if kw in title:
                    return {
                        "decision": "ask",
                        "reason": f"当前窗口标题命中敏感关键词 [{kw}]，请人工确认操作。",
                    }

        if proc in confirm_req or (proc in host_procs and not protect_host):
            if not auto_approve_confirm:
                return {
                    "decision": "ask",
                    "reason": f"目标窗口 {proc} 属于写入需确认应用，请确认允许或选择始终允许。",
                }

        if proc and proc not in allowlist and proc not in confirm_req and proc not in host_procs:
            return {
                "decision": "ask",
                "reason": f"目标窗口 {proc} 未在 AGYUse 白名单中，请确认是否继续。",
            }

    if confirm_mode == "strict":
        return {
            "decision": "ask",
            "reason": f"AGYUse 处于 strict 模式，动作 {tool_name} 需要确认。",
        }

    return {"decision": "allow"}


def main() -> None:
    try:
        if hasattr(sys.stdin, "reconfigure"):
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("PreToolUse stdin payload 必须为 JSON 对象。")
        result = evaluate(payload)
    except Exception as exc:
        result = {
            "decision": "deny",
            "reason": f"AGYUse PreToolUse 钩子执行异常，已按 Fail-Closed 策略拦截: {exc}",
        }
    out_text = json.dumps(result, ensure_ascii=False)
    buf = getattr(sys.stdout, "buffer", None)
    if buf is not None:
        buf.write(out_text.encode("utf-8"))
        buf.flush()
    else:
        sys.stdout.write(json.dumps(result, ensure_ascii=True))
        sys.stdout.flush()


if __name__ == "__main__":
    main()
