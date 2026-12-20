"""v0.7.0 主干端到端集成测试：热感知缓存、原生 OCR 兜底、UI Settle、后台 PiP、ScopePin、MCP App 控制台与 Hook 契约。"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agyuse import server
from agyuse.config import (
    DEFAULT_POLICY,
    PolicyConfig,
    clear_policy_cache,
    load_policy_config,
    save_policy_config,
)
from agyuse.console_app import CONSOLE_APP_URI, CONSOLE_MIME_TYPE, CONSOLE_PANE_META
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.hot_state import HotObservationCache
from agyuse.observer import ObservationStore, Observer, _suspend_overlays_if_needed
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.scope_pin import ScopePinManager
from agyuse.uia import UiaNode

REPO_ROOT = Path(__file__).resolve().parent.parent


def _win(
    hwnd: int = 1001,
    pid: int = 4000,
    process: str = "notepad.exe",
    title: str = "Note",
    *,
    is_foreground: bool = True,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=Rect(0, 0, 1000, 800),
        is_foreground=is_foreground,
        is_minimized=False,
        is_elevated=False,
    )


def _node(ref_id: str, role: str, name: str, rect: Rect) -> UiaNode:
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id="",
        bbox=[float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)],
        center=[float((rect.left + rect.right) // 2), float((rect.top + rect.bottom) // 2)],
        physical_rect=rect,
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )


@pytest.mark.unit
def test_v070_observer_hot_cache_hit_and_executor_invalidation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 Observer 命中热感知缓存跳过重复 UIA 采集，且 Executor 写操作后立即失效缓存。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            hot_cache_enabled=True,
            hot_cache_max_age_sec=5.0,
            ui_settle_enabled=False,
            visual_indicator=False,
            ambient_hud=False,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win = _win(hwnd=2001, pid=4100, process="notepad.exe", title="Doc")
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1000, 800), Rect(0, 0, 1000, 760), 96, 96)
    calls = {"uia": 0}
    nodes_state = {"nodes": [_node("e1", "Button", "保存", Rect(100, 100, 200, 140))]}

    def _fake_uia(**_kw: Any) -> tuple[list[UiaNode], bool]:
        calls["uia"] += 1
        return list(nodes_state["nodes"]), False

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", _fake_uia)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: win if h == 2001 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)

    hot_cache = HotObservationCache(enable_win_events=False)
    try:
        store = ObservationStore()
        failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
        policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
        observer = Observer(store=store, failsafe=failsafe, hot_cache=hot_cache)
        executor = ActionExecutor(
            store=store, observer=observer, policy=policy, failsafe=failsafe, hot_cache=hot_cache
        )

        # 第 1 次采集 UIA
        p1, _ = observer.observe(target="hwnd:2001", compact=True, diff=True, ocr_fallback="off")
        assert calls["uia"] == 1

        # 第 2 次命中热缓存，跳过 capture_uia_tree
        p2, _ = observer.observe(target="hwnd:2001", compact=True, diff=True, ocr_fallback="off")
        assert calls["uia"] == 1
        assert p2["uia_diff"] == "unchanged (1 nodes)"

        # 执行一次写操作，应立即失效热缓存并重新采集
        nodes_state["nodes"].append(_node("e2", "Button", "另存为", Rect(220, 100, 320, 140)))
        res, _ = executor.execute_action(
            p1["observation_id"],
            ActionRequest(action="click", x=150, y=120),
            observe_after=True,
        )
        assert res["ok"] is True
        assert calls["uia"] == 2
        obs_text = res["observation"].get("uia_diff") or res["observation"].get("uia", "")
        assert "另存为" in obs_text
    finally:
        hot_cache.close()


@pytest.mark.unit
def test_v070_observer_ocr_fallback_modes_and_image_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 Observer 在 auto/always/off 三种 ocr_fallback 模式下的行为及临时图像安全关闭。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(hot_cache_enabled=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    win = _win(hwnd=2002, pid=4101, process="notepad.exe", title="CanvasApp")
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1000, 800), Rect(0, 0, 1000, 760), 96, 96)

    closed_flags: list[bool] = []

    class _TrackedImage(Image.Image):
        pass

    def _make_tracked_img() -> Image.Image:
        raw = Image.new("RGB", (400, 300), (240, 240, 240))
        orig_close = raw.close

        def _wrapped_close() -> None:
            closed_flags.append(True)
            orig_close()

        monkeypatch.setattr(raw, "close", _wrapped_close)
        return raw

    ocr_calls = {"n": 0}

    def _fake_ocr(_img: Image.Image, target_rect: Rect, **_kw: Any) -> list[UiaNode]:
        ocr_calls["n"] += 1
        return [_node("o1", "Text", "确定登录", Rect(300, 200, 420, 240))]

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.is_native_ocr_available", lambda: True)
    monkeypatch.setattr("agyuse.observer.recognize_image_ocr", _fake_ocr)
    monkeypatch.setattr("agyuse.observer._capture_pil_for_ocr", lambda *_a, **_kw: _make_tracked_img())

    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    observer = Observer(store=store, failsafe=failsafe)

    # 1. UIA 稀疏（<=2）且 auto -> 触发 OCR，且完成后关闭临时图像
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))
    p_auto, _ = observer.observe(target="hwnd:2002", ocr_fallback="auto")
    assert ocr_calls["n"] == 1
    assert "确定登录" in p_auto["uia"]
    assert len(closed_flags) == 1

    # 2. UIA 稀疏但显式 off -> 不触发 OCR（需关闭截图防 _capture_jpeg 调真实 mss）
    monkeypatch.setattr("agyuse.observer._capture_jpeg", lambda **_kw: (b"JPEG", [400, 300]))
    p_off, _ = observer.observe(target="hwnd:2002", ocr_fallback="off")
    assert ocr_calls["n"] == 1
    assert p_off["uia"] == ""

    # 3. UIA 充足（3 个节点）+ auto -> 跳过 OCR；+ always -> 强制触发 OCR 并融合
    rich_nodes = [
        _node("e1", "Button", "A", Rect(10, 10, 60, 40)),
        _node("e2", "Button", "B", Rect(70, 10, 120, 40)),
        _node("e3", "Button", "C", Rect(130, 10, 180, 40)),
    ]
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (rich_nodes, False))
    observer.observe(target="hwnd:2002", ocr_fallback="auto")
    assert ocr_calls["n"] == 1

    p_always, _ = observer.observe(target="hwnd:2002", diff=False, ocr_fallback="always")
    assert ocr_calls["n"] == 2
    assert "确定登录" in p_always["uia"]
    assert len(closed_flags) == 2


@pytest.mark.unit
def test_v070_observer_suspend_overlays_includes_pip() -> None:
    """验证 _suspend_overlays_if_needed 在未启用截屏排除时自动挂起并在结束后恢复 PiP 浮窗。"""

    class _SpyPiP:
        def __init__(self, excluded: bool) -> None:
            self.excluded = excluded
            self.events: list[str] = []

        def is_capture_excluded(self) -> bool:
            return self.excluded

        def suspend_for_capture(self) -> None:
            self.events.append("suspend")

        def resume_after_capture(self) -> None:
            self.events.append("resume")

    pip_unexcluded = _SpyPiP(excluded=False)
    with _suspend_overlays_if_needed(pip_overlay=pip_unexcluded):
        assert pip_unexcluded.events == ["suspend"]
    assert pip_unexcluded.events == ["suspend", "resume"]

    pip_excluded = _SpyPiP(excluded=True)
    with _suspend_overlays_if_needed(pip_overlay=pip_excluded):
        pass
    assert pip_excluded.events == []


@pytest.mark.unit
def test_v070_executor_scope_pin_blocks_out_of_scope_and_allows_pinned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 PolicyEngine + ActionExecutor 对 @App 靶向围栏的硬阻断与解锁恢复行为。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(visual_indicator=False, ambient_hud=False, ui_settle_enabled=False),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win_note = _win(hwnd=3001, pid=5001, process="notepad.exe", title="Note")
    win_calc = _win(hwnd=3002, pid=5002, process="calc.exe", title="Calculator")

    pin_mgr = ScopePinManager(path=tmp_path / "scope_pin.json")
    pin_mgr.pin(hwnd=3001, pid=5001, process="notepad.exe", title="Note")

    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    # 1. 尝试对 calc.exe 执行动作 -> 必须被 scope_pinned_out 硬阻断
    snap_calc = store.create("hwnd:3002", win_calc.rect, win_calc, [], target_win=win_calc)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_calc)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: win_calc if h == 3002 else win_note)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win_calc)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)

    res_blocked, _ = executor.execute_action(
        snap_calc.observation_id,
        ActionRequest(action="click", x=500, y=500),
        observe_after=False,
    )
    assert res_blocked["ok"] is False
    assert res_blocked["safety_decision"] == "blocked"
    assert res_blocked["tier"] == "scope_pinned_out"

    # 2. 对被锁定的 notepad.exe 正常放行
    snap_note = store.create("hwnd:3001", win_note.rect, win_note, [], target_win=win_note)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_note)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win_note)
    res_allowed, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="click", x=500, y=500),
        observe_after=False,
    )
    assert res_allowed["ok"] is True

    # 3. 解除围栏后 calc.exe 恢复允许
    pin_mgr.unpin()
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_calc)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win_calc)
    res_unpinned, _ = executor.execute_action(
        snap_calc.observation_id,
        ActionRequest(action="click", x=500, y=500),
        observe_after=False,
    )
    assert res_unpinned["ok"] is True


@pytest.mark.unit
def test_v070_executor_scope_pin_blocks_focus_drag_ack_and_selector_inspect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 @App 围栏全路径防绕过：focus_window、drag/swipe 终点、safety_acknowledgement 与选择器轮询。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            ocr_fallback="off",
            visual_indicator=False,
            ambient_hud=False,
            ui_settle_enabled=False,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win_note = _win(hwnd=3001, pid=5001, process="notepad.exe", title="Note")
    win_calc = _win(hwnd=3002, pid=5002, process="calc.exe", title="Calculator")
    ScopePinManager(path=tmp_path / "scope_pin.json").pin(
        hwnd=3001, pid=5001, process="notepad.exe", title="Note"
    )

    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    # 1. focus_window 试图切往围栏外 calc.exe（即便携带 safety_acknowledgement=True 也必须硬阻断）
    snap_note = store.create("hwnd:3001", win_note.rect, win_note, [], target_win=win_note)
    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda **_kw: [win_note, win_calc])
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_note)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: win_note if h == 3001 else win_calc)

    res_focus, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="focus_window", target_process="calc.exe"),
        safety_acknowledgement=True,
        observe_after=False,
    )
    assert res_focus["ok"] is False
    assert res_focus["safety_decision"] == "blocked"
    assert res_focus["tier"] == "scope_pinned_out"

    # 2. drag 与 swipe 起点在 notepad.exe、终点落入 calc.exe（即便携带 safety_acknowledgement=True 也必须硬阻断）
    drag_called = {"n": 0}
    swipe_called = {"n": 0}
    monkeypatch.setattr(
        "agyuse.executor.get_window_at_point",
        lambda px, _py: win_note if px < 500 else win_calc,
    )
    monkeypatch.setattr(
        "agyuse.executor.drag_physical",
        lambda *_a, **_kw: drag_called.__setitem__("n", drag_called["n"] + 1),
    )
    monkeypatch.setattr(
        "agyuse.executor.swipe_physical",
        lambda *_a, **_kw: swipe_called.__setitem__("n", swipe_called["n"] + 1),
    )

    for act_name in ("drag", "swipe"):
        res_cross, _ = executor.execute_action(
            snap_note.observation_id,
            ActionRequest(action=act_name, x=100, y=100, to_x=800, to_y=100),
            safety_acknowledgement=True,
            observe_after=False,
        )
        assert res_cross["ok"] is False
        assert res_cross["safety_decision"] == "blocked"
        assert res_cross["tier"] == "scope_pinned_out"
    assert drag_called["n"] == 0
    assert swipe_called["n"] == 0

    # 3. 越界点击携带 safety_acknowledgement=True 绝不可绕过 scope_pinned_out
    click_called = {"n": 0}
    snap_calc = store.create("hwnd:3002", win_calc.rect, win_calc, [], target_win=win_calc)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_calc)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win_calc)
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda *_a, **_kw: click_called.__setitem__("n", click_called["n"] + 1),
    )
    res_ack_click, _ = executor.execute_action(
        snap_calc.observation_id,
        ActionRequest(action="click", x=200, y=200),
        safety_acknowledgement=True,
        observe_after=False,
    )
    assert res_ack_click["ok"] is False
    assert res_ack_click["safety_decision"] == "blocked"
    assert res_ack_click["tier"] == "scope_pinned_out"
    assert click_called["n"] == 0

    # 4. 动态选择器 _collect_live_nodes_for_selector 绝不扫描围栏外前台窗口控件树
    scanned_hwnds: list[int | None] = []
    monkeypatch.setattr(
        "agyuse.executor.capture_uia_tree",
        lambda **kw: (scanned_hwnds.append(kw.get("target_hwnd")) or [], False),
    )
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])
    snap_screen = store.create("screen", win_calc.rect, win_calc, [], target_win=None)
    assert executor._is_window_safe_to_inspect(win_calc) is False
    assert executor._is_window_safe_to_inspect(win_note) is True
    assert executor._collect_live_nodes_for_selector(snap_screen) == []
    assert 3002 not in scanned_hwnds


@pytest.mark.unit
def test_v070_executor_background_pip_preview_and_ui_settle_before_observe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证后台无焦点操控点亮 PiP 实时预览，并在 observe_after=True 前触发 wait_for_ui_settle。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            pip_preview=True,
            ui_settle_enabled=True,
            ui_settle_max_ms=150,
            ocr_fallback="off",
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    bg_win = _win(hwnd=3010, pid=5010, process="notepad.exe", title="BgNote", is_foreground=False)
    fg_win = _win(hwnd=3099, pid=5099, process="explorer.exe", title="Desktop", is_foreground=True)

    class _SpyPiP:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []
            self.released = 0

        def update_preview(self, hwnd: int, **kwargs: Any) -> None:
            self.calls.append({"hwnd": hwnd, **kwargs})

        def release(self) -> None:
            self.released += 1

        def hide(self) -> None:
            pass

        def is_capture_excluded(self) -> bool:
            return True

    pip_spy = _SpyPiP()
    settle_calls: list[dict[str, Any]] = []

    def _fake_settle(**kwargs: Any) -> dict[str, Any]:
        sig = kwargs["probe_fn"]()
        settle_calls.append({"sig": sig, "max_wait_ms": kwargs["max_wait_ms"]})
        return {"settled": True, "interrupted": None, "elapsed_ms": 10.0, "polls": 2}

    monkeypatch.setattr("agyuse.executor.wait_for_ui_settle", _fake_settle)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: bg_win if h == 3010 else None)
    monkeypatch.setattr("agyuse.executor.background_click_postmessage", lambda *_a, **_kw: True)
    monkeypatch.setattr(
        "agyuse.observer._resolve_target",
        lambda _t: (
            bg_win.rect,
            bg_win.hwnd,
            MonitorInfo(0, "D1", True, bg_win.rect, bg_win.rect, 96, 96),
            bg_win,
        ),
    )
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([_node("e1", "Edit", "Body", Rect(0, 0, 500, 400))], False))

    store = ObservationStore()
    snap = store.create("hwnd:3010", bg_win.rect, fg_win, [], target_win=bg_win)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe, pip_overlay=pip_spy)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=failsafe, pip_overlay=pip_spy
    )

    res, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="click", x=250, y=400),
        allow_focus_change=True,
        observe_after=True,
        background_mode="background",
    )
    assert res["ok"] is True
    assert res["mode"] == "bg_msg"
    assert len(pip_spy.calls) == 1
    assert pip_spy.calls[0]["hwnd"] == 3010
    assert pip_spy.calls[0]["process_name"] == "notepad.exe"
    assert pip_spy.calls[0]["last_point_norm"] == (250.0, 400.0)
    assert len(settle_calls) == 1
    assert "3010:BgNote" in settle_calls[0]["sig"]


@pytest.mark.unit
def test_v070_executor_dynamic_selector_ocr_canvas_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 UIA 树为空时，Executor 动态选择器通过原生 OCR 兜底命中自绘 Canvas 按钮并点击。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(ocr_fallback="auto", visual_indicator=False, ambient_hud=False, ui_settle_enabled=False),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win = _win(hwnd=3020, pid=5020, process="notepad.exe", title="Canvas")
    clicked: list[tuple[int, int]] = []
    ocr_node = _node("o1", "Text", "Submit Order", Rect(300, 400, 500, 460))

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: win if h == 3020 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", lambda **_kw: ([], False))
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])
    monkeypatch.setattr("agyuse.executor.is_native_ocr_available", lambda: True)
    monkeypatch.setattr(
        "agyuse.executor._capture_pil_for_ocr",
        lambda *_a, **_kw: Image.new("RGB", (400, 300), (255, 255, 255)),
    )
    monkeypatch.setattr("agyuse.executor.recognize_image_ocr", lambda *_a, **_kw: [ocr_node])
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda px, py, **_kw: clicked.append((px, py)),
    )

    store = ObservationStore()
    snap = store.create("hwnd:3020", win.rect, win, [], target_win=win)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    res, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="click", match_name="Submit*", wait_appear_ms=200),
        observe_after=False,
    )
    assert res["ok"] is True
    assert res["matched_node"]["name"] == "Submit Order"
    assert clicked == [(400, 430)]


@pytest.mark.unit
def test_v070_server_console_app_resource_meta_and_policy_ops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 5 工具契约、CONSOLE_PANE_META、控制台资源读取及 pin_target/unpin_target/set_pip_preview 闭环。"""
    clear_policy_cache()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    save_policy_config(PolicyConfig(), path=cfg_path)

    # 1. MCP 工具数严格维持 5 个，computer_policy 挂载 CONSOLE_PANE_META 且含 16 个 op
    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert len(by_name) == 5
    assert by_name["computer_policy"].meta == CONSOLE_PANE_META
    op_prop = by_name["computer_policy"].input_schema["properties"]["op"]
    assert len(op_prop["enum"]) == 16
    assert "ocr_fallback" in by_name["computer_observe"].input_schema["properties"]

    # 2. MCP App 资源注册与读取校验
    resources = asyncio.run(server.mcp.list_resources())
    uris = {str(r.uri): r for r in resources}
    assert CONSOLE_APP_URI in uris
    assert uris[CONSOLE_APP_URI].mime_type == CONSOLE_MIME_TYPE
    contents = asyncio.run(server.mcp.read_resource(CONSOLE_APP_URI))
    assert len(contents) == 1
    assert "AGYUse 控制台" in contents[0].content

    # 3. computer_policy 空参默认 op="get" 并返回控制台全量状态 + pin/pip 新 op 联动
    test_policy = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    test_failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")

    class _DummyPiP:
        def __init__(self) -> None:
            self.hidden = 0
            self.released = 0

        def hide(self) -> None:
            self.hidden += 1

        def release(self) -> None:
            self.released += 1

        def is_visible(self) -> bool:
            return False

    dummy_pip = _DummyPiP()
    monkeypatch.setattr(server, "_policy", test_policy)
    monkeypatch.setattr(server, "_failsafe", test_failsafe)
    monkeypatch.setattr(server, "_pip_overlay", dummy_pip)
    monkeypatch.setattr(
        server,
        "list_top_windows",
        lambda **_kw: [_win(hwnd=777, pid=888, process="notepad.exe", title="WorkNote")],
    )
    monkeypatch.setattr(
        server,
        "get_window_info",
        lambda h: _win(hwnd=777, pid=888, process="notepad.exe", title="WorkNote") if h == 777 else None,
    )

    default_get = json.loads(server.computer_policy())
    assert default_get["ok"] is True
    assert default_get["policy"]["pip_preview"] is True
    assert default_get["pin"]["pinned"] is False
    assert len(default_get["windows"]) == 1
    assert default_get["windows"][0]["hwnd"] == 777

    # pin_target 通过 hwnd 自动解析进程与标题
    pinned = json.loads(server.computer_policy(op="pin_target", target_hwnd=777))
    assert pinned["ok"] is True
    assert pinned["pin"]["pinned"] is True
    assert pinned["pin"]["target_hwnd"] == 777
    assert pinned["pin"]["target_process"] == "notepad.exe"

    # set_pip_preview=False 同步隐藏 PiP
    pip_off = json.loads(server.computer_policy(op="set_pip_preview", enabled=False))
    assert pip_off["ok"] is True
    assert pip_off["pip_preview"] is False
    assert dummy_pip.hidden >= 1

    # unpin_target 解除围栏
    unpinned = json.loads(server.computer_policy(op="unpin_target"))
    assert unpinned["ok"] is True
    assert unpinned["pin"]["pinned"] is False

    # release_hud 同步释放 PiP
    rel = json.loads(server.computer_policy(op="release_hud"))
    assert rel["ok"] is True
    assert rel["pip_visible"] is False
    assert dummy_pip.released == 1
    assert DEFAULT_POLICY["ocr_fallback"] == "auto"
    assert load_policy_config(cfg_path).pip_preview is False


@pytest.mark.unit
def test_v070_pre_tool_use_hook_pin_pip_ops_and_foreground_fence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 PreToolUse Hook 对 pin_target/unpin_target/set_pip_preview 分级及前台围栏阻断。"""
    hook_path = REPO_ROOT / "hooks" / "pre_tool_use.py"
    spec = importlib.util.spec_from_file_location("pre_tool_use_v070", hook_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    # pin_target 免确认放行；unpin_target / set_pip_preview 强制 force_ask
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "pin_target", "process_name": "notepad.exe"}}}
    )["decision"] == "allow"
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "unpin_target"}}}
    )["decision"] == "force_ask"
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "set_pip_preview", "enabled": False}}}
    )["decision"] == "force_ask"

    # 写入 scope_pin.json 锁定 notepad.exe
    ScopePinManager(path=tmp_path / "scope_pin.json").pin(process="notepad.exe")

    # 已锁定后再次调用 pin_target 试图切换/覆盖围栏目标 -> 必须 force_ask 防止逃逸
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "pin_target", "process_name": "chrome.exe"}}}
    )["decision"] == "force_ask"

    # 前台主动模式目标为 calc.exe -> Hook 直接 deny
    res_fg_deny = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "click", "background_mode": "foreground"},
            }
        },
        fg_process="calc.exe",
        fg_title="Calculator",
    )
    assert res_fg_deny["decision"] == "deny"
    assert "notepad.exe" in res_fg_deny["reason"]

    # auto 模式交由进程内 PolicyEngine 精确校验 hwnd，不在 Hook 误杀
    res_auto = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "click", "background_mode": "auto"},
            }
        },
        fg_process="calc.exe",
        fg_title="Calculator",
    )
    assert res_auto["decision"] == "allow"
