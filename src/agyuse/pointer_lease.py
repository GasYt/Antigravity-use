"""非独占鼠标指针短暂借用与位移补偿状态机模块。

借鉴 SayHand `pointer_lease.rs` 设计，用于在 Agent 执行短暂指针操作时记录用户原位、
在借用窗口内拦截用户误触并累加用户真实物理位移，以及在悬停展开菜单时保持指针静止，
最终安全无感地将光标归位至补偿后的用户坐标。仅依赖 Python 标准库，线程安全。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from typing import Any


class LeaseState(str, Enum):
    """鼠标指针借用状态枚举。"""

    FREE = "FREE"
    BORROWED = "BORROWED"
    PARKED = "PARKED"


@dataclass(frozen=True, slots=True)
class LeaseVerdict:
    """底层鼠标钩子事件裁决结果。

    Attributes:
        hide: 是否屏蔽本次底层物理输入事件向系统/应用透传。
        warp_to: 若不为 ``None``，钩子应立即将系统光标瞬移归位至该坐标。
    """

    hide: bool = False
    warp_to: tuple[int, int] | None = None


def _resolve_now(now: float | None) -> float:
    """解析单调时钟时间戳，未传入时读取 ``time.monotonic()``。"""
    return time.monotonic() if now is None else float(now)


class PointerLease:
    """线程安全的非独占鼠标指针借用与位移补偿管理器。"""

    def __init__(self) -> None:
        """初始化指针借用状态机，初始状态为空闲（``FREE``）。"""
        self._lock = threading.Lock()
        self._state: LeaseState = LeaseState.FREE
        self._home: tuple[int, int] | None = None
        self._until: float = 0.0
        self._last_user_move: float | None = None
        self._keys_held: bool = False

    @property
    def state(self) -> LeaseState:
        """返回当前的指针借用状态。"""
        with self._lock:
            return self._state

    def in_use(self, gap_sec: float, now: float | None = None) -> bool:
        """判断用户物理鼠标在最近 ``gap_sec`` 秒内是否有移动。

        Args:
            gap_sec: 活跃判定时间窗口（秒）。小于等于 0 时固定返回 ``False``。
            now: 可选的注入单调时间戳（秒），用于确定性测试。

        Returns:
            若最近 ``gap_sec`` 秒内记录过用户物理移动则返回 ``True``，否则返回 ``False``。
        """
        current_now = _resolve_now(now)
        with self._lock:
            if self._last_user_move is None or gap_sec <= 0:
                return False
            return (current_now - self._last_user_move) < gap_sec

    def begin(
        self,
        get_cursor: Callable[[], tuple[int, int]],
        max_duration_sec: float = 0.8,
        now: float | None = None,
    ) -> tuple[int, int]:
        """开始一次指针借用并设定租约截止时间。

        若当前处于 ``PARKED`` 悬停保持态，则保留原有 ``home`` 坐标（避免将菜单悬停点
        误记录为用户原位）；否则调用 ``get_cursor()`` 获取当前物理光标位置作为 ``home``。

        Args:
            get_cursor: 获取当前鼠标坐标 ``(x, y)`` 的回调。
            max_duration_sec: 最大借用持续时间（秒），默认 0.8 秒。
            now: 可选的注入单调时间戳（秒）。

        Returns:
            当前记录的原位坐标 ``(x, y)``。
        """
        current_now = _resolve_now(now)
        with self._lock:
            if self._state != LeaseState.PARKED or self._home is None:
                x, y = get_cursor()
                self._home = (int(x), int(y))
            self._state = LeaseState.BORROWED
            self._until = current_now + float(max_duration_sec)
            return self._home

    def extend(self, max_duration_sec: float, now: float | None = None) -> None:
        """延长当前借用截止时间，适用于拖拽等长耗时操作。

        仅在 ``BORROWED`` 状态下生效；``FREE`` 或 ``PARKED`` 状态下调用无副作用。

        Args:
            max_duration_sec: 从当前时刻起算的新增借用窗口（秒）。
            now: 可选的注入单调时间戳（秒）。
        """
        current_now = _resolve_now(now)
        with self._lock:
            if self._state == LeaseState.BORROWED:
                new_until = current_now + float(max_duration_sec)
                if new_until > self._until:
                    self._until = new_until

    def park(self) -> None:
        """将非 ``FREE`` 状态切换为 ``PARKED`` 悬停保持态。

        用于 hover 展开菜单后保持指针不动，直到用户再次移动鼠标或显式结束借用。
        """
        with self._lock:
            if self._state != LeaseState.FREE:
                self._state = LeaseState.PARKED
                self._until = 0.0

    def home(self) -> tuple[int, int] | None:
        """返回当前应归位坐标（已包含借用期间用户移动位移补偿）。

        Returns:
            处于 ``BORROWED`` 或 ``PARKED`` 状态时返回 ``(x, y)``，``FREE`` 状态返回 ``None``。
        """
        with self._lock:
            if self._state == LeaseState.FREE:
                return None
            return self._home

    def end(self) -> tuple[int, int] | None:
        """结束借用并重置状态机为 ``FREE``，返回应归位的补偿后坐标。

        Returns:
            若结束前处于 ``BORROWED`` 或 ``PARKED`` 状态，返回原位坐标；否则返回 ``None``。
        """
        with self._lock:
            if self._state == LeaseState.FREE:
                return None
            target = self._home
            self._state = LeaseState.FREE
            self._home = None
            self._until = 0.0
            return target

    def set_keys_held(self, down: bool) -> None:
        """记录 Agent 当前是否按住修饰键或按键。"""
        with self._lock:
            self._keys_held = bool(down)

    def keys_held(self) -> bool:
        """返回 Agent 当前是否处于按住修饰键或按键状态。"""
        with self._lock:
            return self._keys_held

    def on_user_move(
        self,
        dx: int,
        dy: int,
        now: float | None = None,
    ) -> LeaseVerdict:
        """底层鼠标钩子移动事件回调。

        记录用户最后移动时间戳；若处于未超时的 ``BORROWED`` 状态，将位移 ``(dx, dy)``
        累加至 ``home`` 并拦截本次光标移动；若已超时或处于 ``PARKED``，则释放为 ``FREE``
        并指示立即归位。

        Args:
            dx: 用户物理鼠标相对 X 位移。
            dy: 用户物理鼠标相对 Y 位移。
            now: 可选的注入单调时间戳（秒）。

        Returns:
            用于指导底层钩子是否屏蔽事件及是否瞬移归位的 ``LeaseVerdict``。
        """
        current_now = _resolve_now(now)
        with self._lock:
            self._last_user_move = current_now
            if self._state == LeaseState.FREE:
                return LeaseVerdict()
            if self._state == LeaseState.BORROWED and current_now < self._until:
                hx, hy = self._home if self._home is not None else (0, 0)
                self._home = (hx + int(dx), hy + int(dy))
                return LeaseVerdict(hide=True, warp_to=None)
            return self._release_locked()

    def on_user_press(self, now: float | None = None) -> LeaseVerdict:
        """底层鼠标钩子按下/点击事件回调。

        ``FREE`` 态直接放行；未超时的 ``BORROWED`` 态屏蔽点击以防误点 Agent 目标；
        超时或 ``PARKED`` 态释放为 ``FREE`` 并立即归位。

        Args:
            now: 可选的注入单调时间戳（秒）。

        Returns:
            用于指导底层钩子处理该点击事件的 ``LeaseVerdict``。
        """
        current_now = _resolve_now(now)
        with self._lock:
            if self._state == LeaseState.FREE:
                return LeaseVerdict()
            if self._state == LeaseState.BORROWED and current_now < self._until:
                return LeaseVerdict(hide=True, warp_to=None)
            return self._release_locked()

    def _release_locked(self) -> LeaseVerdict:
        """在持有锁的情况下释放非 ``FREE`` 状态并返回归位裁决。"""
        target = self._home
        self._state = LeaseState.FREE
        self._home = None
        self._until = 0.0
        return LeaseVerdict(hide=True, warp_to=target)

    @contextmanager
    def borrow(
        self,
        get_cursor: Callable[[], tuple[int, int]],
        set_cursor: Callable[[int, int], Any],
        max_duration_sec: float = 0.8,
        restore_on_exit: bool = True,
    ) -> Iterator[tuple[int, int]]:
        """上下文管理器：进入时借用指针，退出时按需自动归位。

        Args:
            get_cursor: 获取当前鼠标坐标 ``(x, y)`` 的回调。
            set_cursor: 将鼠标移动至 ``(x, y)`` 的归位回调。
            max_duration_sec: 最大借用持续时间（秒），默认 0.8 秒。
            restore_on_exit: 退出上下文时是否结束借用并自动归位。

        Yields:
            借用开始时记录的原位坐标 ``(x, y)``。
        """
        origin = self.begin(get_cursor, max_duration_sec=max_duration_sec)
        try:
            yield origin
        finally:
            if restore_on_exit:
                target = self.end()
                if target is not None:
                    set_cursor(target[0], target[1])


__all__ = ["LeaseState", "LeaseVerdict", "PointerLease"]
