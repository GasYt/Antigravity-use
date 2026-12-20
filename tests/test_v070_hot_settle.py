"""v0.7.0 热感知事件缓存与自适应画面稳态等待器单元测试（零桌面副作用）。"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from typing import Any, Callable

import pytest
from PIL import Image, ImageDraw

from agyuse.dpi import Rect
from agyuse.hot_state import (
    EVENT_OBJECT_LOCATIONCHANGE,
    EVENT_OBJECT_NAMECHANGE,
    EVENT_OBJECT_VALUECHANGE,
    EVENT_SYSTEM_FOREGROUND,
    HotObservationCache,
    compute_frame_luma_grid,
    mean_grid_diff,
    wait_for_ui_settle,
)
from agyuse.uia import UiaNode

pytestmark = pytest.mark.unit


def _make_node(ref_id: str = "e1", name: str = "确定") -> UiaNode:
    return UiaNode(
        ref_id=ref_id,
        role="Button",
        name=name,
        automation_id="btn_ok",
        bbox=[10.0, 20.0, 110.0, 60.0],
        center=[60.0, 40.0],
        physical_rect=Rect(10, 20, 110, 60),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )


class _FakeHookDriver:
    """无桌面副作用的伪 WinEvent 驱动，用于验证租约启动、事件派发与到期 Unhook 休眠。"""

    def __init__(self) -> None:
        self.hook_installed_count = 0
        self.unhook_count = 0
        self.wake_calls = 0
        self._wake_event = threading.Event()
        self._on_event: Callable[[int, int, int], None] | None = None

    def emit(self, event: int, hwnd: int, root_hwnd: int = 0) -> None:
        cb = self._on_event
        if cb is not None:
            cb(event, hwnd, root_hwnd)

    def wake(self) -> None:
        self.wake_calls += 1
        self._wake_event.set()

    def run_loop(
        self,
        *,
        on_event: Callable[[int, int, int], None],
        is_stopped: Callable[[], bool],
        get_lease_until: Callable[[], float],
        on_ready: Callable[[], None],
    ) -> None:
        self._wake_event.clear()
        self._on_event = on_event
        self.hook_installed_count += 1
        on_ready()
        try:
            while not is_stopped():
                remaining = get_lease_until() - time.monotonic()
                if remaining <= 0.0:
                    break
                if self._wake_event.wait(timeout=min(remaining, 0.02)):
                    break
        finally:
            self._on_event = None
            self.unhook_count += 1


class _FakeFailsafe:
    """可编程 Failsafe 替身，模拟 sleep_with_interrupts 中断返回。"""

    def __init__(self, interrupt_on_call: int | None = None, state: str = "tripped") -> None:
        self.interrupt_on_call = interrupt_on_call
        self.state = state
        self.sleep_calls = 0
        self._current_state: str | None = None

    def is_tripped(self) -> bool:
        return self._current_state == "tripped"

    def check_human_yield(self) -> bool:
        return self._current_state == "yielded"

    def is_soft_interrupted(self) -> bool:
        return self._current_state == "soft_interrupted"

    def sleep_with_interrupts(self, duration_sec: float) -> str:
        self.sleep_calls += 1
        if self.interrupt_on_call is not None and self.sleep_calls >= self.interrupt_on_call:
            self._current_state = self.state
            return self.state
        time.sleep(min(duration_sec, 0.005))
        return "ok"


def test_hot_cache_hit_and_safe_deepcopy() -> None:
    """缓存命中应返回安全深拷贝，且外部修改返回值不应污染缓存。"""
    cache = HotObservationCache(enable_win_events=False)
    try:
        rect = Rect(0, 0, 800, 600)
        src_nodes = [_make_node("e1", "保存")]
        cache.put("hwnd:101", hwnd=101, target_rect=rect, nodes=src_nodes, truncated=True)

        # 写入后修改源列表与嵌套可变字段
        src_nodes[0].bbox[0] = 999.0
        src_nodes.append(_make_node("e2", "取消"))

        hit = cache.get_if_fresh("hwnd:101", hwnd=101, target_rect=rect, max_age_sec=2.0)
        assert hit is not None
        nodes_out, truncated = hit
        assert truncated is True
        assert len(nodes_out) == 1
        assert nodes_out[0].name == "保存"
        assert nodes_out[0].bbox[0] == 10.0

        # 修改返回副本也不得污染下次命中
        nodes_out[0].center[0] = -1.0
        hit2 = cache.get_if_fresh("hwnd:101", hwnd=101, target_rect=rect, max_age_sec=2.0)
        assert hit2 is not None
        assert hit2[0][0].center[0] == 60.0
    finally:
        cache.close()


def test_hot_cache_dirty_event_generation_and_foreground_invalidation() -> None:
    """目标窗口脏事件与全局前台切换事件使对应缓存失效，无关后台窗口事件不影响命中。"""
    cache = HotObservationCache(enable_win_events=False)
    try:
        r1 = Rect(0, 0, 800, 600)
        r2 = Rect(100, 100, 900, 700)
        cache.put("hwnd:100", hwnd=100, target_rect=r1, nodes=[_make_node("e1", "A")])
        cache.put("hwnd:200", hwnd=200, target_rect=r2, nodes=[_make_node("e1", "B")])
        cache.put("screen", hwnd=None, target_rect=Rect(0, 0, 1920, 1080), nodes=[_make_node("e1", "S")])

        # 1. 无关窗口 999 的局部脏事件仅失效全局 screen 缓存，不影响 hwnd=100/200
        cache.record_dirty_event(EVENT_OBJECT_VALUECHANGE, hwnd=999)
        assert cache.dirty_generation == 1
        assert cache.last_event_mono > 0.0
        assert cache.get_if_fresh("screen", hwnd=None, target_rect=Rect(0, 0, 1920, 1080)) is None
        assert cache.get_if_fresh("hwnd:100", hwnd=100, target_rect=r1) is not None
        assert cache.get_if_fresh("hwnd:200", hwnd=200, target_rect=r2) is not None

        # 2. hwnd=100 的子控件（root_hwnd=100）收到脏事件，仅失效 hwnd=100
        cache.record_dirty_event(EVENT_OBJECT_NAMECHANGE, hwnd=1001, root_hwnd=100)
        assert cache.get_if_fresh("hwnd:100", hwnd=100, target_rect=r1) is None
        assert cache.get_if_fresh("hwnd:200", hwnd=200, target_rect=r2) is not None

        # 3. 全局前台切换 EVENT_SYSTEM_FOREGROUND 失效所有剩余缓存
        cache.record_dirty_event(EVENT_SYSTEM_FOREGROUND, hwnd=300)
        assert cache.foreground_generation == 1
        assert cache.get_if_fresh("hwnd:200", hwnd=200, target_rect=r2) is None
    finally:
        cache.close()


def test_hot_cache_target_rect_change_invalidation() -> None:
    """target_rect 发生任何尺寸或位置变化时必须判定失效并返回 None。"""
    cache = HotObservationCache(enable_win_events=False)
    try:
        cache.put("hwnd:55", hwnd=55, target_rect=Rect(10, 10, 500, 400), nodes=[_make_node()])
        assert cache.get_if_fresh("hwnd:55", hwnd=55, target_rect=Rect(10, 10, 500, 400)) is not None
        assert cache.get_if_fresh("hwnd:55", hwnd=55, target_rect=Rect(12, 10, 500, 400)) is None
        assert cache.get_if_fresh("hwnd:55", hwnd=55, target_rect=Rect(10, 10, 501, 400)) is None
    finally:
        cache.close()


def test_hot_cache_max_age_expiration(monkeypatch: pytest.MonkeyPatch) -> None:
    """超过 max_age_sec 的缓存条目必须自动过期失效。"""
    now_box = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: now_box[0])

    cache = HotObservationCache(enable_win_events=False)
    try:
        rect = Rect(0, 0, 640, 480)
        cache.put("hwnd:77", hwnd=77, target_rect=rect, nodes=[_make_node()])

        now_box[0] = 101.5
        assert cache.get_if_fresh("hwnd:77", hwnd=77, target_rect=rect, max_age_sec=2.0) is not None

        now_box[0] = 102.05
        assert cache.get_if_fresh("hwnd:77", hwnd=77, target_rect=rect, max_age_sec=2.0) is None
    finally:
        cache.close()


def test_hot_cache_explicit_invalidate() -> None:
    """invalidate(hwnd) 主动失效指定窗口及全局缓存，invalidate(None) 清空全部缓存。"""
    cache = HotObservationCache(enable_win_events=False)
    try:
        r1 = Rect(0, 0, 400, 300)
        r2 = Rect(0, 0, 500, 400)
        r_all = Rect(0, 0, 1920, 1080)
        cache.put("hwnd:1", hwnd=1, target_rect=r1, nodes=[_make_node("e1", "One")])
        cache.put("hwnd:2", hwnd=2, target_rect=r2, nodes=[_make_node("e1", "Two")])
        cache.put("screen", hwnd=None, target_rect=r_all, nodes=[_make_node("e1", "All")])

        cache.invalidate(hwnd=1)
        assert cache.get_if_fresh("hwnd:1", hwnd=1, target_rect=r1) is None
        assert cache.get_if_fresh("screen", hwnd=None, target_rect=r_all) is None
        assert cache.get_if_fresh("hwnd:2", hwnd=2, target_rect=r2) is not None

        cache.invalidate(None)
        assert cache.get_if_fresh("hwnd:2", hwnd=2, target_rect=r2) is None
    finally:
        cache.close()


def test_hot_cache_lease_auto_sleep_and_close_lifecycle() -> None:
    """touch_lease 按需启动后台监听并接收脏事件，租约超时后自动 Unhook 休眠释放线程。"""
    driver = _FakeHookDriver()
    cache = HotObservationCache(enable_win_events=True, hook_driver=driver)
    try:
        assert cache.is_listener_active is False

        cache.touch_lease(lease_sec=0.08)
        assert driver.hook_installed_count == 1
        assert cache.is_listener_active is True

        # 监听线程就绪后派发事件，确认代数递增与时间戳刷新
        driver.emit(EVENT_OBJECT_LOCATIONCHANGE, hwnd=888)
        assert cache.dirty_generation == 1
        assert cache.get_hwnd_generation(888) == 1
        assert cache.last_event_mono > 0.0

        # 等待租约到期，线程应自动 Unhook 并退出（0% CPU）
        deadline = time.monotonic() + 1.0
        while cache.is_listener_active and time.monotonic() < deadline:
            time.sleep(0.01)

        assert cache.is_listener_active is False
        assert driver.unhook_count == 1

        # 再次 touch_lease 可重新按需拉起，close() 应立即安全唤醒并清理
        cache.touch_lease(lease_sec=5.0)
        assert driver.hook_installed_count == 2
        assert cache.is_listener_active is True
        cache.close()
        assert cache.is_listener_active is False
        assert driver.unhook_count == 2
        assert driver.wake_calls >= 1
    finally:
        cache.close()


def test_hot_cache_non_windows_safe_degradation(monkeypatch: pytest.MonkeyPatch) -> None:
    """非 Windows 平台下不得触发 ctypes.windll / WINFUNCTYPE 异常，缓存逻辑保持可用。"""
    monkeypatch.delattr(ctypes, "windll", raising=False)
    monkeypatch.delattr(ctypes, "WINFUNCTYPE", raising=False)

    # Linux 无原生事件驱动时监听器保持休眠降级
    monkeypatch.setattr(sys, "platform", "linux")
    cache = HotObservationCache()
    try:
        cache.touch_lease(lease_sec=10.0)
        assert cache.is_listener_active is False
        rect = Rect(0, 0, 1280, 720)
        cache.put("screen", hwnd=None, target_rect=rect, nodes=[_make_node()])
        hit = cache.get_if_fresh("screen", hwnd=None, target_rect=rect)
        assert hit is not None
        assert len(hit[0]) == 1
    finally:
        cache.close()

    # macOS 下若存在真实 Quartz 会话则启用 _MacOSWindowStateDriver，无 Quartz 则静默降级
    monkeypatch.setattr(sys, "platform", "darwin")
    mac_cache = HotObservationCache()
    try:
        mac_cache.touch_lease(lease_sec=5.0)
        assert isinstance(mac_cache.is_listener_active, bool)
    finally:
        mac_cache.close()
        assert mac_cache.is_listener_active is False


def _solid_image(luma: int, size: tuple[int, int] = (160, 90)) -> Image.Image:
    return Image.new("RGB", size, color=(luma, luma, luma))


def _step_image(step: int) -> Image.Image:
    img = Image.new("RGB", (160, 90), color=(20, 20, 20))
    draw = ImageDraw.Draw(img)
    x0 = (step * 25) % 120
    draw.rectangle([x0, 10, x0 + 35, 80], fill=(240, 240, 240))
    return img


def test_luma_grid_and_mean_diff_pure_functions() -> None:
    """compute_frame_luma_grid 与 mean_grid_diff 应准确计算 32x18 网格与亮度差。"""
    black = _solid_image(0)
    white = _solid_image(255)
    g_black = compute_frame_luma_grid(black)
    g_white = compute_frame_luma_grid(white)

    assert len(g_black) == 32 * 18
    assert len(g_white) == 32 * 18
    assert mean_grid_diff(g_black, g_black) == 0.0
    assert mean_grid_diff(g_black, g_white) == pytest.approx(255.0, abs=0.01)


def test_wait_for_ui_settle_early_return_after_animation_stops() -> None:
    """动画前几帧变化、随后连续稳定 stable_streak 帧时应提前返回 settled=True。"""
    frames = [
        _solid_image(10),
        _solid_image(120),
        _solid_image(200),
        _solid_image(200),
        _solid_image(200),
        _solid_image(200),
    ]
    idx = 0

    def probe() -> Image.Image:
        nonlocal idx
        frame = frames[min(idx, len(frames) - 1)]
        idx += 1
        return frame

    res = wait_for_ui_settle(
        probe_fn=probe,
        min_wait_ms=1,
        max_wait_ms=500,
        poll_interval_ms=5,
        stable_streak=2,
        luma_threshold=1.8,
    )
    assert res["settled"] is True
    assert res["interrupted"] is None
    assert res["polls"] == 5
    assert res["elapsed_ms"] < 400


def test_wait_for_ui_settle_supports_string_signatures() -> None:
    """probe_fn 返回轻量状态签名字符串时应按字符串相等判稳。"""
    sigs = ["loading", "ready", "ready", "ready"]
    idx = 0

    def probe() -> str:
        nonlocal idx
        val = sigs[min(idx, len(sigs) - 1)]
        idx += 1
        return val

    res = wait_for_ui_settle(
        probe_fn=probe,
        min_wait_ms=1,
        max_wait_ms=300,
        poll_interval_ms=5,
        stable_streak=2,
    )
    assert res["settled"] is True
    assert res["interrupted"] is None
    assert res["polls"] == 4


def test_wait_for_ui_settle_timeout_when_constantly_changing() -> None:
    """画面持续变化直到 max_wait_ms 超时时应返回 settled=False, interrupted=None。"""
    step = 0

    def probe() -> Image.Image:
        nonlocal step
        step += 1
        return _step_image(step)

    res = wait_for_ui_settle(
        probe_fn=probe,
        min_wait_ms=5,
        max_wait_ms=45,
        poll_interval_ms=10,
        stable_streak=2,
        luma_threshold=1.8,
    )
    assert res["settled"] is False
    assert res["interrupted"] is None
    assert res["polls"] >= 2
    assert res["elapsed_ms"] >= 35


@pytest.mark.parametrize("interrupt_state", ["tripped", "yielded", "soft_interrupted"])
def test_wait_for_ui_settle_failsafe_interrupt_early_exit(interrupt_state: str) -> None:
    """failsafe 触发任意中断状态时应立即提前退出并透传 interrupted 状态。"""
    fs = _FakeFailsafe(interrupt_on_call=2, state=interrupt_state)
    polls_seen = 0

    def probe() -> str:
        nonlocal polls_seen
        polls_seen += 1
        return f"tick-{polls_seen}"

    res: dict[str, Any] = wait_for_ui_settle(
        probe_fn=probe,
        failsafe=fs,
        min_wait_ms=5,
        max_wait_ms=500,
        poll_interval_ms=15,
        stable_streak=2,
    )
    assert res["settled"] is False
    assert res["interrupted"] == interrupt_state
    assert polls_seen == 1
    assert fs.sleep_calls == 2


def test_win32_event_hook_driver_64bit_prototypes_and_fail_closed() -> None:
    """验证 _Win32EventHookDriver 全部关键 Win32 API 显式声明 64 位安全原型，缺失任一即 fail-closed。"""
    from ctypes import wintypes
    from types import SimpleNamespace

    from agyuse.hot_state import _Win32EventHookDriver

    def _fn() -> SimpleNamespace:
        return SimpleNamespace(argtypes=None, restype=None)

    user32 = SimpleNamespace(
        SetWinEventHook=_fn(),
        UnhookWinEvent=_fn(),
        PeekMessageW=_fn(),
        TranslateMessage=_fn(),
        DispatchMessageW=_fn(),
        MsgWaitForMultipleObjects=_fn(),
        PostThreadMessageW=_fn(),
        GetAncestor=_fn(),
    )
    kernel32 = SimpleNamespace(
        CreateEventW=_fn(),
        SetEvent=_fn(),
        CloseHandle=_fn(),
        GetCurrentThreadId=_fn(),
    )

    assert _Win32EventHookDriver._bind_prototypes(user32, kernel32) is True
    assert user32.SetWinEventHook.restype is wintypes.HANDLE
    assert user32.SetWinEventHook.argtypes[2] is wintypes.HMODULE
    assert user32.UnhookWinEvent.argtypes == [wintypes.HANDLE]
    assert user32.GetAncestor.argtypes == [wintypes.HWND, wintypes.UINT]
    assert user32.GetAncestor.restype is wintypes.HWND
    assert user32.DispatchMessageW.restype is ctypes.c_ssize_t
    assert user32.MsgWaitForMultipleObjects.argtypes[1]._type_ is wintypes.HANDLE
    assert kernel32.CreateEventW.restype is wintypes.HANDLE
    assert kernel32.SetEvent.argtypes == [wintypes.HANDLE]
    assert kernel32.CloseHandle.argtypes == [wintypes.HANDLE]

    # 缺少关键 API 时必须 fail-closed 返回 False，避免回退为 32 位默认 c_int
    incomplete_user32 = SimpleNamespace(
        SetWinEventHook=_fn(),
        UnhookWinEvent=_fn(),
    )
    assert _Win32EventHookDriver._bind_prototypes(incomplete_user32, kernel32) is False


def test_win32_event_hook_driver_callback_ref_retained_until_after_unhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 WINEVENTPROC 回调强引用在整个 Hook 生命周期保留，直至 UnhookWinEvent 完成后释放。"""
    from types import SimpleNamespace

    from agyuse.hot_state import _Win32EventHookDriver

    driver = _Win32EventHookDriver()
    events: list[tuple[str, int]] = []
    high_hook_1 = 0x0000_0100_0000_0001
    high_hook_2 = 0x0000_0100_0000_0002
    hook_seq = iter([high_hook_1, high_hook_2])

    def _set_hook(*_args: Any) -> int:
        assert len(driver._active_callbacks) == 1
        return next(hook_seq)

    def _unhook(h: Any) -> int:
        # Unhook 期间回调仍须处于强引用集合中
        assert len(driver._active_callbacks) == 1
        events.append(("unhook", int(h.value if hasattr(h, "value") else h)))
        return 1

    fake_user32 = SimpleNamespace(
        SetWinEventHook=_set_hook,
        UnhookWinEvent=_unhook,
        PeekMessageW=lambda *_a: 0,
        TranslateMessage=lambda *_a: 0,
        DispatchMessageW=lambda *_a: 0,
        MsgWaitForMultipleObjects=lambda *_a: 0,
        PostThreadMessageW=lambda *_a: 1,
        GetAncestor=lambda *_a: 0,
    )
    fake_kernel32 = SimpleNamespace(
        CreateEventW=lambda *_a: 0x0000_0200_0000_0099,
        SetEvent=lambda *_a: 1,
        CloseHandle=lambda h: events.append(("close", int(h.value if hasattr(h, "value") else h))) or 1,
        GetCurrentThreadId=lambda: 12345,
    )

    monkeypatch.setattr(driver, "_ensure_dlls", lambda: (fake_user32, fake_kernel32))
    driver.run_loop(
        on_event=lambda *_a: None,
        is_stopped=lambda: True,
        get_lease_until=lambda: time.monotonic() + 5.0,
        on_ready=lambda: None,
    )

    assert events == [
        ("unhook", high_hook_1),
        ("unhook", high_hook_2),
        ("close", 0x0000_0200_0000_0099),
    ]
    assert len(driver._active_callbacks) == 0
