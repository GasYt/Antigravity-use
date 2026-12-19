"""独立后台线程 Failsafe 急停哨兵：监听物理 Esc（或配置热键）与屏幕角落热区。"""

from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from agyuse.config import get_failsafe_lock_path, load_policy_config
from agyuse.dpi import get_cursor_pos, get_virtual_screen_rect

VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_MENU = 0x12

try:
    ctypes.windll.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    ctypes.windll.user32.GetAsyncKeyState.restype = ctypes.c_short
except Exception:  # pragma: no cover
    pass


class FailsafeMonitor:
    """独立守护线程急停监控器，防止 Agent 失控时无法中止。"""

    def __init__(
        self,
        lock_path: Path | None = None,
        on_trip_release_inputs: Callable[[], None] | None = None,
        poll_interval_sec: float = 0.025,
    ) -> None:
        self._lock_path = lock_path or get_failsafe_lock_path()
        self._on_trip = on_trip_release_inputs
        self._poll_interval = poll_interval_sec
        self._state_lock = threading.Lock()
        self._tripped = threading.Event()
        self._stop_thread = threading.Event()
        self._thread: threading.Thread | None = None
        self._trip_reason: str = ""
        self._trip_time: str = ""
        # 避免 AGYUse 自身注入 VK_ESCAPE 时误触发 Failsafe
        self._self_escape_until: float = 0.0
        self._prev_hotkey_down: bool = False
        self._corner_armed: bool = False
        # 缓存虚拟桌面物理矩形（每 5 秒刷新一次，避免 25ms 轮询频繁查询）
        self._cached_virtual_rect = None
        self._virtual_rect_expires_at: float = 0.0

        self._restore_from_disk()

    def _restore_from_disk(self) -> None:
        if self._lock_path.exists():
            try:
                data = json.loads(self._lock_path.read_text(encoding="utf-8"))
                self._trip_reason = str(data.get("reason", "persisted failsafe lock"))
                self._trip_time = str(data.get("tripped_at", ""))
            except Exception:
                self._trip_reason = "persisted failsafe lock"
            self._tripped.set()

    @staticmethod
    def _drain_escape_latch() -> None:
        """读取一次 GetAsyncKeyState(VK_ESCAPE) 清零 0x0001 历史按下标志位（仅 Windows）。"""
        if sys.platform != "win32":
            return
        try:
            ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE)
        except Exception:
            pass

    def start(self) -> None:
        """启动后台哨兵线程（幂等）。"""
        if self._thread is not None and self._thread.is_alive():
            return
        self._drain_escape_latch()
        self._stop_thread.clear()
        self._thread = threading.Thread(
            target=self._watch_loop, name="AGYUseFailsafeMonitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """停止后台哨兵线程。"""
        self._stop_thread.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)

    @contextmanager
    def suppress_self_escape(self, grace_ms: int = 150):
        """在程序自身发送 Esc 按键期间暂时屏蔽 Esc 急停检测。"""
        with self._state_lock:
            self._self_escape_until = max(
                self._self_escape_until, time.monotonic() + (grace_ms / 1000.0)
            )
        try:
            yield
        finally:
            self._drain_escape_latch()
            with self._state_lock:
                self._self_escape_until = max(
                    self._self_escape_until, time.monotonic() + (grace_ms / 1000.0)
                )

    def _is_hotkey_pressed(self, mode: str) -> bool:
        if mode == "none":
            return False
        if sys.platform == "darwin":
            if mode == "esc":
                with self._state_lock:
                    if time.monotonic() <= self._self_escape_until:
                        return False
            try:
                from agyuse import macos_quartz

                return bool(macos_quartz.is_hotkey_pressed_macos(mode))
            except ImportError:
                return False
        if sys.platform != "win32":
            return False
        user32 = ctypes.windll.user32
        esc_state = int(user32.GetAsyncKeyState(VK_ESCAPE))
        esc_hit = bool(esc_state & 0x8001)
        if mode == "esc":
            with self._state_lock:
                if time.monotonic() <= self._self_escape_until:
                    return False
            return esc_hit
        if mode == "ctrl+alt+esc":
            ctrl_down = bool(user32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
            alt_down = bool(user32.GetAsyncKeyState(VK_MENU) & 0x8000)
            return esc_hit and ctrl_down and alt_down
        return False

    def _is_in_corner(self) -> bool:
        now = time.monotonic()
        if self._cached_virtual_rect is None or now >= self._virtual_rect_expires_at:
            self._cached_virtual_rect = get_virtual_screen_rect()
            self._virtual_rect_expires_at = now + 5.0
        rect = self._cached_virtual_rect
        x, y = get_cursor_pos()
        in_corner = (x <= rect.left + 4) and (y <= rect.top + 4)
        # 仅当鼠标先离开过虚拟桌面最左上外角后再进入时触发，防止多屏跨主屏 (0,0) 误触或启动即锁死
        if not in_corner:
            self._corner_armed = True
            return False
        return self._corner_armed

    def _watch_loop(self) -> None:
        while not self._stop_thread.is_set():
            try:
                if not self._tripped.is_set():
                    cfg = load_policy_config()
                    hotkey_now = self._is_hotkey_pressed(cfg.failsafe_hotkey)
                    if hotkey_now and not self._prev_hotkey_down:
                        self.trip(f"Failsafe hotkey triggered ({cfg.failsafe_hotkey})")
                    self._prev_hotkey_down = hotkey_now

                    if cfg.failsafe_corner and not self._tripped.is_set():
                        if self._is_in_corner():
                            self.trip("Failsafe top-left screen corner triggered")
            except Exception:
                pass
            self._stop_thread.wait(self._poll_interval)

    def trip(self, reason: str) -> None:
        """触发急停，写入锁文件并释放潜在卡住的按键。"""
        with self._state_lock:
            if self._tripped.is_set():
                return
            self._trip_reason = reason
            self._trip_time = datetime.now(timezone.utc).isoformat()
            self._tripped.set()
            try:
                self._lock_path.parent.mkdir(parents=True, exist_ok=True)
                self._lock_path.write_text(
                    json.dumps(
                        {"tripped": True, "reason": reason, "tripped_at": self._trip_time},
                        ensure_ascii=False,
                        indent=2,
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass

        if self._on_trip is not None:
            try:
                self._on_trip()
            except Exception:
                pass

    def reset(self, reason: str = "manual reset") -> dict:
        """人工确认后解除急停锁定。"""
        with self._state_lock:
            prev_reason = self._trip_reason
            self._tripped.clear()
            self._trip_reason = ""
            self._trip_time = ""
            self._prev_hotkey_down = False
            self._corner_armed = False
            if self._lock_path.exists():
                try:
                    self._lock_path.unlink()
                except Exception:
                    pass
        return {"reset": True, "previous_reason": prev_reason, "reset_reason": reason}

    def is_tripped(self) -> bool:
        """检查是否处于急停锁定状态（含磁盘锁同步）。"""
        if self._tripped.is_set():
            return True
        if self._lock_path.exists():
            self._restore_from_disk()
            return True
        return False

    def sleep_unless_tripped(self, duration_sec: float, slice_sec: float = 0.025) -> bool:
        """按小时间片结合 _tripped 事件休眠；若期间或此前触发急停则立即返回 False。"""
        if self.is_tripped():
            return False
        remaining = max(0.0, float(duration_sec))
        if remaining <= 0.0:
            return True
        step = max(0.005, float(slice_sec))
        deadline = time.monotonic() + remaining
        while True:
            if self.is_tripped():
                return False
            left = deadline - time.monotonic()
            if left <= 0.0:
                return True
            if self._tripped.wait(timeout=min(step, left)):
                return False

    def status(self) -> dict:
        """返回当前 Failsafe 状态快照。"""
        tripped = self.is_tripped()
        return {
            "tripped": tripped,
            "reason": self._trip_reason if tripped else "",
            "tripped_at": self._trip_time if tripped else "",
            "lock_path": str(self._lock_path),
        }
