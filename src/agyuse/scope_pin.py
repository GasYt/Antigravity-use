"""会话级 @App 靶向围栏引擎（Scope Pinning）与跨进程状态持久化。"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agyuse import config as agyuse_config
from agyuse.config import normalize_process_name
from agyuse.policy import WindowInfo

_PIN_WRITE_LOCK = threading.Lock()
_GW_OWNER = 4


def _configure_win32_prototypes() -> None:
    """配置 Win32 GetWindow 64 位安全 ctypes 原型，避免高位 HWND 符号截断或溢出。"""
    if sys.platform != "win32":
        return
    try:
        windll = getattr(ctypes, "windll", None)
        u32 = getattr(windll, "user32", None) if windll is not None else None
        get_win = getattr(u32, "GetWindow", None)
        if get_win is not None:
            get_win.argtypes = [wintypes.HWND, wintypes.UINT]
            get_win.restype = wintypes.HWND
    except Exception:
        pass


_configure_win32_prototypes()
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


def _is_owned_by_target_hwnd(win_hwnd: int, target_hwnd: int) -> bool:
    """在 Windows 下检查候选窗口是否以 target_hwnd 作为直接或间接 Owner（如模态文件框/属性框）。"""
    if sys.platform != "win32" or win_hwnd <= 0 or target_hwnd <= 0:
        return False
    try:
        user32 = getattr(ctypes, "windll", None)
        u32 = getattr(user32, "user32", None) if user32 is not None else None
        get_win = getattr(u32, "GetWindow", None)
        if not callable(get_win):
            return False
        if getattr(get_win, "argtypes", None) is None:
            try:
                get_win.argtypes = [wintypes.HWND, wintypes.UINT]
                get_win.restype = wintypes.HWND
            except Exception:
                pass
        cur = int(win_hwnd)
        for _ in range(6):
            owner = int(get_win(cur, _GW_OWNER) or 0)
            if owner <= 0 or owner == cur:
                return False
            if owner == target_hwnd:
                return True
            cur = owner
    except Exception:
        return False
    return False


def _is_common_modal_dialog_title(title: str) -> bool:
    """判断非空窗口标题是否为同进程弹出的常见文件/系统模态子对话框标题。"""
    t = (title or "").strip().lower()
    if not t:
        return False
    return any(t == kw or t.startswith(f"{kw} ") or t.endswith(f" {kw}") for kw in _MODAL_DIALOG_TITLE_KEYWORDS)


def _resolve_plugin_data_dir(ensure_exists: bool = False) -> Path:
    """解析 AGYUse 数据目录，兼容 get_plugin_data_dir 与 get_data_dir。"""
    getter = getattr(agyuse_config, "get_plugin_data_dir", agyuse_config.get_data_dir)
    return getter(ensure_exists=ensure_exists)


def get_scope_pin_path(ensure_exists: bool = False) -> Path:
    """返回 @App 靶向围栏状态持久化文件路径（scope_pin.json）。"""
    return _resolve_plugin_data_dir(ensure_exists=ensure_exists) / "scope_pin.json"


def _atomic_replace_with_retry(src: str, dst: Path, retries: int = 6) -> None:
    """Windows 下 os.replace 遇跨进程短暂占用时退避重试。"""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.005 * (attempt + 1))


@dataclass
class PinState:
    """会话级 @App 靶向围栏持久化状态。"""

    pinned: bool = False
    target_hwnd: int = 0
    target_pid: int = 0
    target_process: str = ""
    target_title: str = ""
    pinned_at: str = ""

    def normalized(self) -> PinState:
        """规范化各字段类型、进程名大小写与空白字符。"""
        self.pinned = bool(self.pinned)
        try:
            self.target_hwnd = max(0, int(self.target_hwnd or 0))
        except (TypeError, ValueError):
            self.target_hwnd = 0
        try:
            self.target_pid = max(0, int(self.target_pid or 0))
        except (TypeError, ValueError):
            self.target_pid = 0
        self.target_process = normalize_process_name(str(self.target_process or ""))
        self.target_title = str(self.target_title or "").strip()
        self.pinned_at = str(self.pinned_at or "").strip()
        if not self.pinned:
            self.target_hwnd = 0
            self.target_pid = 0
            self.target_process = ""
            self.target_title = ""
            self.pinned_at = ""
        return self

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典。"""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PinState:
        """从字典安全反序列化为 PinState。"""
        return cls(
            pinned=bool(raw.get("pinned", False)),
            target_hwnd=raw.get("target_hwnd", 0),
            target_pid=raw.get("target_pid", 0),
            target_process=raw.get("target_process", ""),
            target_title=raw.get("target_title", ""),
            pinned_at=raw.get("pinned_at", ""),
        ).normalized()


def load_pin_state(path: Path | None = None) -> PinState:
    """从磁盘实时加载围栏状态（确保 PreToolUse Hook 与 MCP Server 进程强一致）。"""
    target = (path or get_scope_pin_path()).resolve()
    if not target.exists():
        return PinState()
    try:
        with _PIN_WRITE_LOCK:
            raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return PinState()
        return PinState.from_dict(raw)
    except Exception:
        return PinState()


def save_pin_state(state: PinState, path: Path | None = None) -> Path:
    """通过同目录临时文件 + fsync + os.replace 原子写入围栏状态。"""
    target = (path or get_scope_pin_path()).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    state.normalized()
    payload = json.dumps(state.to_dict(), ensure_ascii=False, indent=2)

    with _PIN_WRITE_LOCK:
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f"{target.stem}_",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _atomic_replace_with_retry(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    return target


def clear_pin_state(path: Path | None = None) -> PinState:
    """解除并持久化清空 @App 靶向围栏状态。"""
    empty = PinState()
    save_pin_state(empty, path=path)
    return empty


class ScopePinManager:
    """会话级 @App 靶向围栏管理器。"""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return (self._path or get_scope_pin_path()).resolve()

    @property
    def state(self) -> PinState:
        return load_pin_state(self._path)

    def pin(
        self,
        *,
        hwnd: int = 0,
        pid: int = 0,
        process: str = "",
        title: str = "",
    ) -> PinState:
        """开启或更新 @App 靶向围栏，至少需提供一个有效目标条件。"""
        try:
            norm_hwnd = int(hwnd or 0)
            norm_pid = int(pid or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("hwnd 与 pid 必须为有效整数。") from exc

        if norm_hwnd < 0 or norm_pid < 0:
            raise ValueError("hwnd 与 pid 不能为负数。")

        norm_proc = normalize_process_name(process or "")
        norm_title = (title or "").strip()

        if not (norm_hwnd > 0 or norm_pid > 0 or norm_proc or norm_title):
            raise ValueError("至少需要提供一个有效的围栏锁定条件（hwnd、pid、process 或 title）。")

        new_state = PinState(
            pinned=True,
            target_hwnd=norm_hwnd,
            target_pid=norm_pid,
            target_process=norm_proc,
            target_title=norm_title,
            pinned_at=datetime.now(timezone.utc).isoformat(),
        ).normalized()
        save_pin_state(new_state, path=self._path)
        return new_state

    def unpin(self) -> PinState:
        """解除当前会话级 @App 靶向围栏。"""
        return clear_pin_state(path=self._path)

    def status(self) -> dict[str, Any]:
        """返回用于 MCP 工具与前端控制台渲染的围栏状态字典。"""
        st = self.state
        parts: list[str] = []
        if st.pinned:
            if st.target_process:
                parts.append(st.target_process)
            if st.target_hwnd > 0:
                parts.append(f"HWND={st.target_hwnd}")
            if st.target_pid > 0:
                parts.append(f"PID={st.target_pid}")
            if st.target_title:
                parts.append(f"title~={st.target_title!r}")
        data = st.to_dict()
        data["summary"] = " · ".join(parts) if st.pinned else "未锁定"
        return data

    def check_window_allowed(self, win: WindowInfo | None) -> tuple[bool, str]:
        """校验目标窗口是否位于当前 @App 靶向围栏允许范围内。"""
        st = self.state
        if not st.pinned:
            return True, "unpinned"
        if win is None:
            return False, "已开启 @App 靶向围栏，但未解析到目标窗口"

        win_proc = normalize_process_name(win.process)

        if st.target_hwnd > 0:
            hwnd_match = win.hwnd == st.target_hwnd
            same_pid = st.target_pid > 0 and win.pid == st.target_pid
            same_proc = bool(st.target_process and win_proc == st.target_process)
            is_owned_modal = _is_owned_by_target_hwnd(win.hwnd, st.target_hwnd)
            if not (hwnd_match or same_pid or same_proc or is_owned_modal):
                proc_hint = f" ({st.target_process})" if st.target_process else ""
                return (
                    False,
                    f"@App 靶向围栏已锁定窗口 HWND={st.target_hwnd}{proc_hint}，"
                    f"拒绝越界操作 {win.process or '<unknown>'} (HWND={win.hwnd})",
                )
        else:
            if st.target_pid > 0 and win.pid != st.target_pid:
                return (
                    False,
                    f"@App 靶向围栏已锁定 PID={st.target_pid}，"
                    f"拒绝越界操作 {win.process or '<unknown>'} (PID={win.pid})",
                )
            if st.target_process and win_proc != st.target_process:
                return (
                    False,
                    f"@App 靶向围栏已锁定应用 {st.target_process}，"
                    f"拒绝越界操作 {win.process or '<unknown>'}",
                )

        if st.target_title:
            win_title = (win.title or "").strip()
            has_anchor = st.target_hwnd > 0 or st.target_pid > 0 or bool(st.target_process)
            same_app = (st.target_pid > 0 and win.pid == st.target_pid) or bool(
                st.target_process and win_proc == st.target_process
            )
            if not win_title:
                # 同进程无标题 #32768 弹出菜单标题为空时豁免标题子串检查
                if not has_anchor:
                    return (
                        False,
                        f"@App 靶向围栏已锁定标题包含 '{st.target_title}' 的窗口，当前目标窗口标题为空",
                    )
            elif st.target_title.lower() not in win_title.lower():
                # 豁免目标窗口直接拥有的模态框或同 PID 常见文件保存/打开子对话框
                if not (
                    (st.target_hwnd > 0 and _is_owned_by_target_hwnd(win.hwnd, st.target_hwnd))
                    or (same_app and st.target_pid > 0 and win.pid == st.target_pid and _is_common_modal_dialog_title(win_title))
                ):
                    return (
                        False,
                        f"@App 靶向围栏已锁定标题包含 '{st.target_title}' 的窗口，"
                        f"当前窗口标题 '{win.title}' 不匹配",
                    )

        return True, "scope_pinned_match"
