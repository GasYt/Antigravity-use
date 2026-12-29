"""独立后台线程 Failsafe 急停哨兵：监听物理 Esc（或配置热键）与屏幕角落热区。"""

from __future__ import annotations

import ctypes
import json
import math
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from agyuse.config import get_failsafe_lock_path, load_policy_config
from agyuse.dpi import get_cursor_pos, get_virtual_screen_rect, list_monitors

VK_ESCAPE = 0x1B
VK_CONTROL = 0x11
VK_MENU = 0x12

# 物理键盘接管探测覆盖的打字、编辑与导航键虚拟键码表（显式排除 VK_ESCAPE 与鼠标键）
_TYPING_KEY_NAMES: dict[int, str] = {
    0x08: "Backspace",
    0x09: "Tab",
    0x0D: "Enter",
    0x20: "Space",
    0x21: "PageUp",
    0x22: "PageDown",
    0x23: "End",
    0x24: "Home",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
    0x2D: "Insert",
    0x2E: "Delete",
    **{vk: chr(vk) for vk in range(0x30, 0x3A)},
    **{vk: chr(vk) for vk in range(0x41, 0x5B)},
    **{vk: f"Num{vk - 0x60}" for vk in range(0x60, 0x6A)},
    0xBA: ";",
    0xBB: "=",
    0xBC: ",",
    0xBD: "-",
    0xBE: ".",
    0xBF: "/",
    0xC0: "`",
    0xDB: "[",
    0xDC: "\\",
    0xDD: "]",
    0xDE: "'",
}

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
        require_active_session: bool = False,
        stale_lock_ttl_sec: float = 0.0,
    ) -> None:
        self._lock_path = lock_path or get_failsafe_lock_path()
        self._on_trip = on_trip_release_inputs
        self._poll_interval = poll_interval_sec
        self._require_active_session = bool(require_active_session)
        self._stale_lock_ttl_sec = float(stale_lock_ttl_sec)
        self._state_lock = threading.Lock()
        self._active_session_depth: int = 0
        self._active_session_until: float = 0.0
        self._tripped = threading.Event()
        self._stop_thread = threading.Event()
        self._thread: threading.Thread | None = None
        self._running: bool = False
        self._trip_reason: str = ""
        self._trip_time: str = ""
        # 避免 AGYUse 自身注入 VK_ESCAPE 时误触发 Failsafe
        self._self_escape_until: float = 0.0
        self._prev_hotkey_down: bool = False
        self._corner_armed: bool = False
        # 单/双击 Esc 分级控制与软中断状态（不写磁盘锁）
        self._soft_interrupted = threading.Event()
        self._soft_interrupt_reason: str = ""
        self._last_esc_tap_ts: float = 0.0
        # 人机共驾柔性让权（Soft Yield）状态（绝不写 failsafe.lock）
        self._agent_cursor_pos: tuple[int, int] | None = None
        self._agent_cursor_recorded_at: float = 0.0
        self._agent_cursor_grace_until: float = 0.0
        self._agent_key_grace_until: float = 0.0
        self._baseline_keys_down: set[int] = set()
        # 递增代数令牌：防止后台哨兵线程在 get_cursor_pos() 期间遭遇 clear/重新登记的 TOCTOU 竞态误报
        self._agent_cursor_epoch: int = 0
        # 防误触持续确认窗口：避免单次瞬时抖动或短暂误触立即中止批处理
        self._mouse_yield_candidate_since: float = 0.0
        self._mouse_yield_candidate_epoch: int = 0
        self._human_yielded = threading.Event()
        self._yield_reason: str = ""
        self._yield_time: str = ""
        self._yield_pos: tuple[int, int] | None = None
        # 缓存虚拟桌面物理矩形与显示器列表（每 5 秒刷新一次，避免 25ms 轮询频繁查询）
        self._cached_virtual_rect = None
        self._virtual_rect_expires_at: float = 0.0
        self._cached_monitors: list[Any] = []
        self._monitors_expires_at: float = 0.0

        self._restore_from_disk()

    def _is_lock_stale(self, tripped_at: str) -> bool:
        """判断磁盘急停锁是否已超过陈旧自愈 TTL。"""
        if self._stale_lock_ttl_sec <= 0.0:
            return False
        age_sec: float | None = None
        raw_ts = (tripped_at or "").strip()
        if raw_ts:
            try:
                dt = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                age_sec = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
            except Exception:
                age_sec = None
        if age_sec is None and self._lock_path.exists():
            try:
                age_sec = time.time() - self._lock_path.stat().st_mtime
            except Exception:
                age_sec = None
        if age_sec is None:
            return False
        return age_sec > self._stale_lock_ttl_sec

    def _clear_stale_lock_locked(self) -> None:
        """在持有 _state_lock 时删除陈旧锁文件并清理急停状态。"""
        self._tripped.clear()
        self._trip_reason = ""
        self._trip_time = ""
        if self._lock_path.exists():
            try:
                self._lock_path.unlink()
            except Exception:
                pass

    def _restore_from_disk(self) -> None:
        with self._state_lock:
            if self._lock_path.exists():
                reason = "persisted failsafe lock"
                tripped_at = ""
                try:
                    data = json.loads(self._lock_path.read_text(encoding="utf-8"))
                    reason = str(data.get("reason", "persisted failsafe lock"))
                    tripped_at = str(data.get("tripped_at", ""))
                except Exception:
                    reason = "persisted failsafe lock"
                    tripped_at = ""
                if self._is_lock_stale(tripped_at):
                    self._clear_stale_lock_locked()
                    return
                self._trip_reason = reason
                self._trip_time = tripped_at
                self._tripped.set()

    def _is_session_active(self) -> bool:
        """返回当前是否处于需要哨兵监控的活跃操控会话窗口内。"""
        if not self._require_active_session:
            return True
        with self._state_lock:
            return (
                self._active_session_depth > 0
                or time.monotonic() <= self._active_session_until
            )

    @contextmanager
    def execution_session(self, grace_sec: float = 2.5):
        """标记动作执行会话活跃期，进入前清零历史残留并在退出后保留短宽限期。"""
        with self._state_lock:
            self._active_session_depth += 1
            self._corner_armed = False
        self._drain_escape_latch()
        try:
            yield
        finally:
            with self._state_lock:
                self._active_session_depth = max(0, self._active_session_depth - 1)
                self._active_session_until = max(
                    self._active_session_until,
                    time.monotonic() + max(0.0, float(grace_sec)),
                )

    def deactivate_session(self) -> None:
        """立即结束活跃操控会话并清理哨兵边沿/角落状态。"""
        with self._state_lock:
            self._active_session_depth = 0
            self._active_session_until = 0.0
            self._corner_armed = False
            self._prev_hotkey_down = False
            self._last_esc_tap_ts = 0.0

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
            self._running = True
            return
        self._drain_escape_latch()
        self._stop_thread.clear()
        self._running = True
        self._thread = threading.Thread(
            target=self._watch_loop, name="AGYUseFailsafeMonitor", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """停止后台哨兵线程。"""
        self._running = False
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

    @staticmethod
    def _sample_down_keys() -> set[int]:
        """采样物理键盘实时按下状态（严格仅检测 0x8000 位，严禁读取 0x0001 历史锁存位）。"""
        if sys.platform != "win32":
            return set()
        try:
            windll = getattr(ctypes, "windll", None)
            user32 = getattr(windll, "user32", None) if windll is not None else None
            get_async = getattr(user32, "GetAsyncKeyState", None)
            if not callable(get_async):
                return set()
            down: set[int] = set()
            for vk in _TYPING_KEY_NAMES:
                if int(get_async(vk)) & 0x8000:
                    down.add(vk)
            return down
        except Exception:
            return set()

    def mark_agent_key_activity(self, grace_ms: int = 350) -> None:
        """登记 Agent 按键活动抑制窗口并刷新按下键基线，避免自注入热键/文本误触发让权。"""
        baseline = self._sample_down_keys()
        now = time.monotonic()
        with self._state_lock:
            self._agent_key_grace_until = max(
                self._agent_key_grace_until, now + max(0, int(grace_ms)) / 1000.0
            )
            self._baseline_keys_down = baseline

    def _probe_physical_keyboard_typing(self) -> str:
        """探测前台物理操控期内的物理键盘新按压上升沿（0x8000 False -> True）。"""
        if not self._running:
            return ""
        if self._thread is not None and not self._thread.is_alive():
            return ""

        now = time.monotonic()
        with self._state_lock:
            if self._agent_cursor_pos is None:
                return ""
            if self._agent_cursor_recorded_at <= 0.0 or (now - self._agent_cursor_recorded_at) > 2.5:
                return ""
            if now < self._agent_cursor_grace_until or now < self._agent_key_grace_until:
                return ""
            captured_epoch = self._agent_cursor_epoch
            baseline = set(self._baseline_keys_down)

        current_down = self._sample_down_keys()
        new_keys = current_down - baseline
        with self._state_lock:
            if self._agent_cursor_epoch == captured_epoch and self._agent_cursor_pos is not None:
                self._baseline_keys_down = current_down
        if not new_keys:
            return ""
        first_vk = min(new_keys)
        return _TYPING_KEY_NAMES.get(first_vk, f"VK_{first_vk:02X}")

    def record_agent_cursor(self, x: int, y: int, grace_ms: int | None = None) -> None:
        """登记 Agent 预期光标物理落点与移动宽限期，用于物理键鼠柔性让权比对。"""
        if grace_ms is None:
            cfg = load_policy_config()
            resolved_grace_ms = int(getattr(cfg, "human_yield_grace_ms", 280))
        else:
            resolved_grace_ms = int(grace_ms)
        baseline = self._sample_down_keys()
        now = time.monotonic()
        with self._state_lock:
            self._agent_cursor_epoch += 1
            self._agent_cursor_pos = (int(x), int(y))
            self._agent_cursor_recorded_at = now
            self._agent_cursor_grace_until = max(
                self._agent_cursor_grace_until, now + max(0, resolved_grace_ms) / 1000.0
            )
            self._baseline_keys_down = baseline
            self._mouse_yield_candidate_since = 0.0
            self._mouse_yield_candidate_epoch = self._agent_cursor_epoch

    def clear_agent_cursor(self) -> None:
        """清除当前活跃 Agent 光标登记（单步/批处理结束后调用，避免空闲态误触发）。"""
        with self._state_lock:
            self._agent_cursor_epoch += 1
            self._agent_cursor_pos = None
            self._agent_cursor_recorded_at = 0.0
            self._agent_cursor_grace_until = 0.0
            self._agent_key_grace_until = 0.0
            self._baseline_keys_down = set()
            self._mouse_yield_candidate_since = 0.0
            self._mouse_yield_candidate_epoch = self._agent_cursor_epoch

    @contextmanager
    def suppress_human_yield(self, grace_ms: int = 300):
        """在 Agent 连续平滑移动/拖拽期间暂时抑制柔性让权，并在退出后刷新宽限期。"""
        ms = max(0, int(grace_ms))
        now = time.monotonic()
        with self._state_lock:
            self._agent_cursor_grace_until = max(
                self._agent_cursor_grace_until, now + ms / 1000.0
            )
            self._mouse_yield_candidate_since = 0.0
        try:
            yield
        finally:
            end_now = time.monotonic()
            with self._state_lock:
                self._agent_cursor_grace_until = max(
                    self._agent_cursor_grace_until, end_now + ms / 1000.0
                )
                self._mouse_yield_candidate_since = 0.0

    def check_human_yield(self, cfg: Any = None) -> bool:
        """检查用户是否主动移动物理鼠标或敲击物理键盘接管控制权；触发时仅记录柔性让权状态，绝不写磁盘死锁文件。"""
        if self._human_yielded.is_set():
            return True
        resolved_cfg = cfg if cfg is not None else load_policy_config()
        if not bool(getattr(resolved_cfg, "human_yield_enabled", True)):
            return False

        now = time.monotonic()
        with self._state_lock:
            if self._agent_cursor_pos is None:
                return False
            # 超过 15 秒未更新的陈旧登记视为已脱离执行窗口
            if self._agent_cursor_recorded_at > 0.0 and (now - self._agent_cursor_recorded_at) > 15.0:
                return False
            if now < self._agent_cursor_grace_until:
                return False
            ax, ay = self._agent_cursor_pos
            captured_epoch = self._agent_cursor_epoch
            threshold = max(8, int(getattr(resolved_cfg, "human_yield_threshold_px", 150)))
            confirm_ms = max(0, int(getattr(resolved_cfg, "human_yield_confirm_ms", 120)))
            kbd_window_ok = (
                bool(getattr(resolved_cfg, "human_keyboard_yield_enabled", True))
                and self._agent_cursor_recorded_at > 0.0
                and (now - self._agent_cursor_recorded_at) <= 2.5
                and now >= self._agent_key_grace_until
            )

        cx_cy: tuple[int, int] | None = None
        try:
            cx, cy = get_cursor_pos()
            cx_cy = (int(cx), int(cy))
        except Exception:
            cx_cy = None

        if cx_cy is not None:
            dist = math.hypot(cx_cy[0] - ax, cx_cy[1] - ay)
            if dist >= float(threshold):
                check_now = time.monotonic()
                with self._state_lock:
                    # 复核代数令牌、活跃状态与宽限期，杜绝释放锁期间 clear_agent_cursor 造成的跨调用误报
                    if (
                        self._agent_cursor_epoch != captured_epoch
                        or self._agent_cursor_pos is None
                        or check_now < self._agent_cursor_grace_until
                    ):
                        return False
                    if confirm_ms > 0:
                        if (
                            self._mouse_yield_candidate_epoch != captured_epoch
                            or self._mouse_yield_candidate_since <= 0.0
                        ):
                            self._mouse_yield_candidate_epoch = captured_epoch
                            self._mouse_yield_candidate_since = check_now
                            return False
                        if (check_now - self._mouse_yield_candidate_since) < (confirm_ms / 1000.0):
                            return False
                    if not self._human_yielded.is_set():
                        self._yield_reason = (
                            f"检测到物理鼠标移动 ({cx_cy[0]},{cx_cy[1]}) 偏离 Agent 目标 ({ax},{ay}) 达到阈值 {threshold}px"
                        )
                        self._yield_time = datetime.now(timezone.utc).isoformat()
                        self._yield_pos = cx_cy
                        self._human_yielded.set()
                return True
            with self._state_lock:
                if self._agent_cursor_epoch == captured_epoch:
                    self._mouse_yield_candidate_since = 0.0

        if kbd_window_ok:
            key_hit = self._probe_physical_keyboard_typing()
            if key_hit:
                check_now = time.monotonic()
                with self._state_lock:
                    if (
                        self._agent_cursor_epoch != captured_epoch
                        or self._agent_cursor_pos is None
                        or check_now < self._agent_cursor_grace_until
                        or check_now < self._agent_key_grace_until
                    ):
                        return False
                    if not self._human_yielded.is_set():
                        self._yield_reason = (
                            f"检测到物理键盘输入 ({key_hit}) [keyboard]，AGYUse 已柔性让出控制权"
                        )
                        self._yield_time = datetime.now(timezone.utc).isoformat()
                        self._yield_pos = cx_cy
                        self._human_yielded.set()
                return True

        return False

    def is_human_yielded(self) -> bool:
        """返回是否已触发人机共驾柔性让权。"""
        return self._human_yielded.is_set()

    def clear_human_yield(self, clear_cursor: bool = False) -> None:
        """清除柔性让权状态（可由下一轮操作自动恢复，无需解锁死锁文件）。"""
        with self._state_lock:
            self._human_yielded.clear()
            self._yield_reason = ""
            self._yield_time = ""
            self._yield_pos = None
            self._mouse_yield_candidate_since = 0.0
            if clear_cursor:
                self._agent_cursor_epoch += 1
                self._agent_cursor_pos = None
                self._agent_cursor_recorded_at = 0.0
                self._agent_cursor_grace_until = 0.0
                self._agent_key_grace_until = 0.0
                self._baseline_keys_down = set()
                self._mouse_yield_candidate_epoch = self._agent_cursor_epoch

    def soft_interrupt(self, reason: str = "Single Esc pressed: soft interrupt") -> None:
        """触发单击 Esc 软中断（仅取消当前批次/等待，不写 failsafe.lock 全局锁死）。"""
        with self._state_lock:
            self._soft_interrupt_reason = reason
            self._soft_interrupted.set()

    def is_soft_interrupted(self) -> bool:
        """检查是否处于软中断状态。"""
        return self._soft_interrupted.is_set()

    def consume_soft_interrupt(self) -> str | None:
        """读取并清除软中断状态；若未触发返回 None。"""
        with self._state_lock:
            if not self._soft_interrupted.is_set():
                return None
            reason = self._soft_interrupt_reason or "Single Esc pressed: soft interrupt"
            self._soft_interrupted.clear()
            self._soft_interrupt_reason = ""
            return reason

    def clear_soft_interrupt(self) -> None:
        """清空软中断标志（保留双击时间戳窗口以继续判定连击）。"""
        with self._state_lock:
            self._soft_interrupted.clear()
            self._soft_interrupt_reason = ""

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

    @staticmethod
    def _point_in_rect(px: int, py: int, r: Any) -> bool:
        """判定点是否落在显示器物理矩形内（左闭右开）。"""
        return r.left <= px < r.right and r.top <= py < r.bottom

    def _is_in_corner(self) -> bool:
        now = time.monotonic()
        if self._cached_virtual_rect is None or now >= self._virtual_rect_expires_at:
            self._cached_virtual_rect = get_virtual_screen_rect()
            self._virtual_rect_expires_at = now + 5.0
        if now >= self._monitors_expires_at:
            try:
                self._cached_monitors = list_monitors() or []
            except Exception:
                self._cached_monitors = []
            self._monitors_expires_at = now + 5.0

        rect = self._cached_virtual_rect
        monitors = self._cached_monitors
        x, y = get_cursor_pos()

        # 若虚拟桌面与显示器联合外包矩形一致，则逐一检验每个显示器未被邻屏覆盖的真实左上外角（兼容阶梯多屏）
        use_monitors = False
        if monitors:
            try:
                m_left = min(m.physical_rect.left for m in monitors)
                m_top = min(m.physical_rect.top for m in monitors)
                m_right = max(m.physical_rect.right for m in monitors)
                m_bottom = max(m.physical_rect.bottom for m in monitors)
                if (
                    m_left == rect.left
                    and m_top == rect.top
                    and m_right == rect.right
                    and m_bottom == rect.bottom
                ):
                    use_monitors = True
            except Exception:
                use_monitors = False

        in_corner = False
        if use_monitors:
            for m in monitors:
                mr = m.physical_rect
                if mr.left <= x <= mr.left + 4 and mr.top <= y <= mr.top + 4:
                    left_covered = any(
                        other is not m
                        and self._point_in_rect(mr.left - 2, mr.top + 2, other.physical_rect)
                        for other in monitors
                    )
                    top_covered = any(
                        other is not m
                        and self._point_in_rect(mr.left + 2, mr.top - 2, other.physical_rect)
                        for other in monitors
                    )
                    if not left_covered and not top_covered:
                        in_corner = True
                        break
        else:
            in_corner = (x <= rect.left + 4) and (y <= rect.top + 4)

        # 仅当鼠标先离开过有效左上外角后再进入时触发，防止多屏跨主屏 (0,0) 误触或启动即锁死
        if not in_corner:
            self._corner_armed = True
            return False
        return self._corner_armed

    def _is_hotkey_method_patched(self) -> bool:
        """检测 _is_hotkey_pressed 是否被单元测试 monkeypatch，以保持测试兼容。"""
        return (
            "_is_hotkey_pressed" in self.__dict__
            or type(self)._is_hotkey_pressed is not FailsafeMonitor._is_hotkey_pressed
        )

    def _poll_win32_esc_edge(self, cfg: Any) -> None:
        """区分 Windows GetAsyncKeyState 实时按下位 (0x8000) 与瞬时脉冲位 (0x0001)，避免快击吞键。"""
        with self._state_lock:
            if time.monotonic() <= self._self_escape_until:
                self._prev_hotkey_down = False
                return
        user32 = ctypes.windll.user32
        esc_state = int(user32.GetAsyncKeyState(VK_ESCAPE))
        is_down = bool(esc_state & 0x8000)
        was_pressed = bool(esc_state & 0x0001)
        rising = (is_down and not self._prev_hotkey_down) or (not is_down and was_pressed)
        self._prev_hotkey_down = is_down
        if rising:
            self._process_hotkey_rising_edge(cfg)

    def _process_hotkey_rising_edge(self, cfg: Any, now: float | None = None) -> None:
        """处理热键上升沿事件：支持 single_lock 直接硬锁与 double_lock 单击软中断/双击硬锁。"""
        hk = getattr(cfg, "failsafe_hotkey", "esc")
        esc_mode = getattr(cfg, "failsafe_esc_mode", "double_lock")
        if hk == "esc" and esc_mode == "double_lock":
            ts = time.monotonic() if now is None else float(now)
            tap_window = max(150, int(getattr(cfg, "esc_double_tap_ms", 450))) / 1000.0
            with self._state_lock:
                prev_ts = self._last_esc_tap_ts
                is_double = prev_ts > 0.0 and (ts - prev_ts) <= tap_window
                if is_double:
                    self._last_esc_tap_ts = 0.0
                else:
                    self._last_esc_tap_ts = ts
            if is_double:
                self.trip("Failsafe double-tap Esc triggered")
            else:
                self.soft_interrupt("Single Esc pressed: soft interrupt")
            return

        self.trip(f"Failsafe hotkey triggered ({hk})")

    def _watch_loop(self) -> None:
        try:
            while not self._stop_thread.is_set():
                try:
                    if not self._tripped.is_set():
                        if not self._is_session_active():
                            with self._state_lock:
                                self._corner_armed = False
                                self._prev_hotkey_down = False
                        else:
                            cfg = load_policy_config()
                            if (
                                sys.platform == "win32"
                                and getattr(cfg, "failsafe_hotkey", "esc") == "esc"
                                and not self._is_hotkey_method_patched()
                            ):
                                self._poll_win32_esc_edge(cfg)
                            else:
                                hotkey_now = self._is_hotkey_pressed(cfg.failsafe_hotkey)
                                if hotkey_now and not self._prev_hotkey_down:
                                    self._process_hotkey_rising_edge(cfg)
                                self._prev_hotkey_down = hotkey_now

                            if cfg.failsafe_corner and not self._tripped.is_set():
                                if self._is_in_corner():
                                    self.trip("Failsafe top-left screen corner triggered")

                            if not self._tripped.is_set():
                                self.check_human_yield(cfg)
                except Exception:
                    pass
                self._stop_thread.wait(self._poll_interval)
        finally:
            self._running = False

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
        """人工确认后解除急停锁定，并清理软中断与柔性让权状态。"""
        with self._state_lock:
            prev_reason = self._trip_reason
            self._tripped.clear()
            self._trip_reason = ""
            self._trip_time = ""
            self._prev_hotkey_down = False
            self._corner_armed = False
            self._soft_interrupted.clear()
            self._soft_interrupt_reason = ""
            self._last_esc_tap_ts = 0.0
            self._human_yielded.clear()
            self._yield_reason = ""
            self._yield_time = ""
            self._yield_pos = None
            self._agent_cursor_epoch += 1
            self._agent_cursor_pos = None
            self._agent_cursor_recorded_at = 0.0
            self._agent_cursor_grace_until = 0.0
            self._agent_key_grace_until = 0.0
            self._baseline_keys_down = set()
            self._mouse_yield_candidate_since = 0.0
            self._mouse_yield_candidate_epoch = self._agent_cursor_epoch
            if self._lock_path.exists():
                try:
                    self._lock_path.unlink()
                except Exception:
                    pass
        return {"reset": True, "previous_reason": prev_reason, "reset_reason": reason}

    def is_tripped(self) -> bool:
        """检查是否处于急停锁定状态（含磁盘锁同步与陈旧锁自动清理）。"""
        if self._tripped.is_set():
            if self._stale_lock_ttl_sec > 0.0 and self._is_lock_stale(self._trip_time):
                with self._state_lock:
                    if self._tripped.is_set() and self._is_lock_stale(self._trip_time):
                        self._clear_stale_lock_locked()
            return self._tripped.is_set()
        if self._lock_path.exists():
            self._restore_from_disk()
            return self._tripped.is_set()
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

    def sleep_with_interrupts(
        self,
        duration_sec: float,
        slice_sec: float = 0.025,
        *,
        check_yield: bool = True,
        check_soft_interrupt: bool = True,
    ) -> str:
        """支持急停、柔性让权与单击 Esc 软中断的细粒度休眠。

        返回: "ok" | "tripped" | "yielded" | "soft_interrupted"
        """
        if self.is_tripped():
            return "tripped"
        if check_yield and self.check_human_yield():
            return "yielded"
        if check_soft_interrupt and self.is_soft_interrupted():
            return "soft_interrupted"

        remaining = max(0.0, float(duration_sec))
        if remaining <= 0.0:
            return "ok"

        step = max(0.005, float(slice_sec))
        deadline = time.monotonic() + remaining
        while True:
            if self.is_tripped():
                return "tripped"
            if check_yield and self.check_human_yield():
                return "yielded"
            if check_soft_interrupt and self.is_soft_interrupted():
                return "soft_interrupted"
            left = deadline - time.monotonic()
            if left <= 0.0:
                return "ok"
            if self._tripped.wait(timeout=min(step, left)):
                return "tripped"

    def status(self) -> dict:
        """返回当前 Failsafe、软中断与柔性让权状态快照。"""
        tripped = self.is_tripped()
        soft_int = self.is_soft_interrupted()
        yielded = self.is_human_yielded()
        return {
            "tripped": tripped,
            "reason": self._trip_reason if tripped else "",
            "tripped_at": self._trip_time if tripped else "",
            "lock_path": str(self._lock_path),
            "soft_interrupted": soft_int,
            "human_yielded": yielded,
            "yield_reason": self._yield_reason if yielded else "",
        }
