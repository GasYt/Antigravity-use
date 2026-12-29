"""v0.6.0 三大核心升级单元测试与跨平台契约测试（柔性让权 + 极光圈注 + 动态选择器）。"""

from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from agyuse import annotation_overlay, macos_overlay, server
from agyuse.annotation_overlay import (
    AnnotationItem,
    AnnotationOverlay,
    build_annotation_canvas_image,
    compute_annotation_canvas_bounds,
    compute_label_placement,
)
from agyuse.config import (
    DEFAULT_POLICY,
    PolicyConfig,
    clear_policy_cache,
    load_policy_config,
    save_policy_config,
)
from agyuse.dpi import Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.macos_overlay import MacOSAnnotationOverlay
from agyuse.observer import ObservationStore, Observer, _suspend_overlays_if_needed
from agyuse.overlay_hud import premultiply_rgba_to_bgra
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.uia import UiaNode, find_matching_uia_node


def _win(hwnd: int = 1001, pid: int = 999, process: str = "notepad.exe", title: str = "Note") -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=Rect(0, 0, 1000, 800),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )


def _node(
    ref_id: str,
    role: str,
    name: str,
    rect: Rect,
    *,
    aid: str = "",
    enabled: bool = True,
) -> UiaNode:
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id=aid,
        bbox=[float(rect.left), float(rect.top), float(rect.right), float(rect.bottom)],
        center=[float((rect.left + rect.right) // 2), float((rect.top + rect.bottom) // 2)],
        physical_rect=rect,
        enabled=enabled,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )


# ---------------- 升级 1：Skydive 柔性让权 + 单/双击 Esc 分级控制 ----------------


@pytest.mark.unit
def test_v060_policy_config_defaults_and_persistence(tmp_path: Path) -> None:
    clear_policy_cache()
    assert DEFAULT_POLICY["human_yield_enabled"] is True
    assert DEFAULT_POLICY["human_yield_threshold_px"] == 150
    assert DEFAULT_POLICY["human_yield_grace_ms"] == 280
    assert DEFAULT_POLICY["human_yield_confirm_ms"] == 120
    assert DEFAULT_POLICY["failsafe_esc_mode"] == "double_lock"
    assert DEFAULT_POLICY["esc_double_tap_ms"] == 450

    cfg_path = tmp_path / "policy.json"
    cfg = PolicyConfig(
        human_yield_enabled=True,
        human_yield_threshold_px=48,
        human_yield_grace_ms=350,
        failsafe_esc_mode="single_lock",
        esc_double_tap_ms=600,
    )
    save_policy_config(cfg, path=cfg_path)
    loaded = load_policy_config(path=cfg_path)
    assert loaded.human_yield_enabled is True
    assert loaded.human_yield_threshold_px == 48
    assert loaded.human_yield_grace_ms == 350
    assert loaded.failsafe_esc_mode == "single_lock"
    assert loaded.esc_double_tap_ms == 600


@pytest.mark.unit
def test_human_yield_grace_period_and_soft_yield_no_lockfile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            human_yield_enabled=True,
            human_yield_threshold_px=32,
            human_yield_grace_ms=120,
            human_yield_confirm_ms=0,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    pos = {"xy": (500, 500)}
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: pos["xy"])

    lock_path = tmp_path / "failsafe.lock"
    fs = FailsafeMonitor(lock_path=lock_path)

    # 1. Agent 登记光标位置，进入 80ms 宽限期：即使鼠标瞬间偏移也不误判
    fs.record_agent_cursor(500, 500, grace_ms=80)
    pos["xy"] = (650, 500)
    assert fs.check_human_yield(load_policy_config(cfg_path)) is False
    assert fs.is_human_yielded() is False

    # 2. 宽限期过后且偏移 < 阈值 (20px < 32px)：不触发让权
    time.sleep(0.095)
    pos["xy"] = (520, 500)
    assert fs.check_human_yield(load_policy_config(cfg_path)) is False

    # 3. suppress_human_yield 期间再次延长宽限期
    with fs.suppress_human_yield(grace_ms=80):
        pos["xy"] = (700, 700)
        assert fs.check_human_yield(load_policy_config(cfg_path)) is False

    # 4. 宽限期结束且偏移 >= 32px：触发柔性让权，绝不写入 failsafe.lock
    time.sleep(0.095)
    pos["xy"] = (540, 500)  # dx = 40 >= 32
    assert fs.check_human_yield(load_policy_config(cfg_path)) is True
    assert fs.is_human_yielded() is True
    assert fs.is_tripped() is False
    assert not lock_path.exists()
    assert fs.status()["human_yielded"] is True

    fs.clear_human_yield()
    assert fs.is_human_yielded() is False


@pytest.mark.unit
def test_esc_single_soft_interrupt_and_double_tap_hard_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "failsafe.lock"
    fs = FailsafeMonitor(lock_path=lock_path)

    double_cfg = PolicyConfig(
        failsafe_hotkey="esc",
        failsafe_esc_mode="double_lock",
        esc_double_tap_ms=450,
    )

    # 第 1 次单击 Esc -> 仅软中断，不写磁盘锁
    fs._process_hotkey_rising_edge(double_cfg, now=10.0)
    assert fs.is_soft_interrupted() is True
    assert fs.is_tripped() is False
    assert not lock_path.exists()
    assert fs.consume_soft_interrupt() is not None
    assert fs.is_soft_interrupted() is False

    # 超过 450ms 后再次单击 -> 仍为软中断，不硬锁定
    fs._process_hotkey_rising_edge(double_cfg, now=10.6)
    assert fs.is_soft_interrupted() is True
    assert fs.is_tripped() is False
    assert not lock_path.exists()
    fs.clear_soft_interrupt()

    # 450ms 内双击 Esc -> 触发全局硬锁定并写 failsafe.lock
    fs._process_hotkey_rising_edge(double_cfg, now=10.85)
    assert fs.is_tripped() is True
    assert lock_path.exists()

    # single_lock 模式兼容：单次直接硬锁
    fs2 = FailsafeMonitor(lock_path=tmp_path / "failsafe2.lock")
    single_cfg = PolicyConfig(failsafe_hotkey="esc", failsafe_esc_mode="single_lock")
    fs2._process_hotkey_rising_edge(single_cfg, now=1.0)
    assert fs2.is_tripped() is True


@pytest.mark.unit
def test_executor_batch_yields_gracefully_and_soft_interrupts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            ambient_hud=True,
            visual_indicator=False,
            human_yield_enabled=True,
            human_yield_threshold_px=32,
            human_yield_grace_ms=40,
            failsafe_esc_mode="double_lock",
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    class _SpyHUD:
        def __init__(self) -> None:
            self.messages: list[str] = []
            self.released = 0
            self.visible = False

        def show(self, text: str = "", monitor=None) -> None:
            self.visible = True
            self.messages.append(text)

        def update_status(self, text: str) -> None:
            self.visible = True
            self.messages.append(text)

        def is_visible(self) -> bool:
            return self.visible

        def hide(self) -> None:
            self.visible = False

        def release(self) -> None:
            self.released += 1
            self.visible = False

    hud = _SpyHUD()
    store = ObservationStore()
    win = _win()
    snap = store.create("hwnd:1001", win.rect, win, [], target_win=win)

    pos = {"xy": (500, 400)}
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: pos["xy"])
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.move_physical", lambda x, y: pos.__setitem__("xy", (x, y)))

    lock_path = tmp_path / "failsafe.lock"
    fs = FailsafeMonitor(lock_path=lock_path)
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=fs, hud=hud)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=fs, hud=hud
    )

    # 1. 第 1 步移动鼠标后，第 2 步 wait 期间物理鼠标被用户移动 -> 柔性让权
    def _move_mouse_later() -> None:
        pos["xy"] = (820, 400)

    timer = threading.Timer(0.08, _move_mouse_later)
    timer.start()
    try:
        res_yield, _ = executor.execute_batch(
            snap.observation_id,
            [
                ActionRequest(action="move", x=500, y=500),
                ActionRequest(action="wait", wait_ms=600),
                ActionRequest(action="move", x=200, y=200),
            ],
            observe_after=False,
        )
    finally:
        timer.cancel()

    assert res_yield["ok"] is False
    assert res_yield["status"] == "yielded_to_user"
    assert res_yield["yielded"] is True
    assert res_yield["completed_steps"] == 1
    assert not lock_path.exists()
    assert fs.is_tripped() is False
    assert "检测到手动接管 · 已自动让出鼠标" in hud.messages

    # 2. 无需解锁即可立刻继续下一批；期间单击 Esc 软中断优雅退出
    hud.messages.clear()
    pos["xy"] = (500, 400)
    soft_timer = threading.Timer(0.05, lambda: fs.soft_interrupt("Single Esc"))
    soft_timer.start()
    try:
        res_soft, _ = executor.execute_batch(
            snap.observation_id,
            [ActionRequest(action="wait", wait_ms=600)],
            observe_after=False,
        )
    finally:
        soft_timer.cancel()

    assert res_soft["ok"] is False
    assert res_soft["status"] == "soft_interrupted"
    assert not lock_path.exists()
    assert "已暂停当前操作 · 双击 Esc 全局锁定" in hud.messages


# ---------------- 升级 2：屏幕极光圈注高亮层 + 高危点击琥珀预确认 ----------------


@pytest.mark.unit
def test_annotation_canvas_four_styles_and_edge_flip() -> None:
    mon_rect = Rect(0, 0, 1280, 800)

    # 1. 边界自适应翻转校验
    lx_top, ly_top, side_top = compute_label_placement(
        Rect(100, 8, 220, 48), 140, 26, Rect(0, 0, 600, 300), scale=1.0, prefer="top"
    )
    assert side_top == "bottom" and ly_top > 48 and lx_top >= 0

    _, ly_bot, side_bot = compute_label_placement(
        Rect(100, 250, 220, 294), 140, 26, Rect(0, 0, 600, 300), scale=1.0, prefer="bottom"
    )
    assert side_bot == "top" and ly_bot < 250

    # 2. 四种风格独立渲染 + Premultiplied BGRA 严格校验
    for style, label in (
        ("aurora", "保存按钮"),
        ("confirm", ""),
        ("laser_ring", "锁定目标"),
    ):
        item = AnnotationItem(rect=Rect(200, 180, 340, 230), style=style, label=label)  # type: ignore[arg-type]
        c_rect = compute_annotation_canvas_bounds([item], mon_rect, scale=1.0)
        img = build_annotation_canvas_image([item], canvas_rect=c_rect, scale=1.0, monitor_rect=mon_rect)
        assert img.mode == "RGBA"
        assert img.size == (c_rect.width, c_rect.height)
        bgra = premultiply_rgba_to_bgra(img)
        assert len(bgra) == img.width * img.height * 4
        for off in range(0, len(bgra), 64):
            b, g, r, a = bgra[off], bgra[off + 1], bgra[off + 2], bgra[off + 3]
            assert b <= a and g <= a and r <= a

    # confirm 风格中心边框像素应呈暖琥珀色 (R > G > B)
    confirm_item = AnnotationItem(rect=Rect(200, 180, 340, 230), style="confirm", label="")
    c_rect = compute_annotation_canvas_bounds([confirm_item], mon_rect, scale=1.0)
    c_img = build_annotation_canvas_image([confirm_item], canvas_rect=c_rect, scale=1.0)
    edge_px = c_img.getpixel((270 - c_rect.left, 180 - c_rect.top))
    assert edge_px[3] > 180
    assert edge_px[0] > 200 and edge_px[1] > 120 and edge_px[2] < 90

    # 3. step 多步导览：在同一画布累积 3 个步骤框 + 连线 + 序号徽章
    steps = [
        AnnotationItem(rect=Rect(100, 120, 200, 160), style="step", label="打开菜单", step=1),
        AnnotationItem(rect=Rect(320, 220, 440, 260), style="step", label="选择设置", step=2),
        AnnotationItem(rect=Rect(540, 340, 680, 380), style="step", label="确认保存", step=3),
    ]
    step_rect = compute_annotation_canvas_bounds(steps, mon_rect, scale=1.0)
    step_img = build_annotation_canvas_image(steps, canvas_rect=step_rect, scale=1.0)
    assert step_img.width > 500 and step_img.height > 260
    # 步骤 1 与步骤 2 中点应存在连接虚线或抗锯齿图形像素
    mid_has_ink = any(
        step_img.getpixel((x - step_rect.left, 190 - step_rect.top))[3] > 20
        for x in range(250, 280)
    )
    assert mid_has_ink is True


@pytest.mark.unit
def test_annotation_overlay_cross_platform_lifecycle_and_capture_suspend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(annotation_overlay, "_get_api", lambda: None)
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: None)

    # 1. Windows AnnotationOverlay 在无 Win32 API 时安全降级并维护 step 累积状态
    ov = AnnotationOverlay(default_duration_ms=3200)
    ov.show(Rect(10, 10, 100, 50), style="step", label="第1步")
    ov.show(Rect(120, 10, 220, 50), style="step", label="第2步")
    assert len(ov.items) == 2
    assert [it.step for it in ov.items] == [1, 2]
    ov.show(Rect(50, 50, 150, 90), style="aurora", label="单步聚焦")
    assert len(ov.items) == 1 and ov.items[0].style == "aurora"
    ov.clear()
    assert ov.items == []
    ov.close()

    # 2. MacOSAnnotationOverlay 无 AppKit 时安全降级
    mov = MacOSAnnotationOverlay(default_duration_ms=3200)
    assert mov.is_visible() is False
    mov.show(Rect(10, 10, 100, 50), style="step", label="Step 1")
    mov.show(Rect(120, 60, 220, 100), style="step", label="Step 2")
    assert mov.is_visible() is True
    assert len(mov.items) == 2
    mov.suspend_for_capture()
    assert mov.is_visible() is False
    mov.resume_after_capture()
    assert mov.is_visible() is True
    mov.clear()
    assert mov.is_visible() is False
    mov.close()

    # 3. _suspend_overlays_if_needed 同步管理 annotation_overlay
    events: list[tuple[str, str]] = []

    class _AnnStub:
        def __init__(self, excluded: bool) -> None:
            self._ex = excluded

        def is_capture_excluded(self) -> bool:
            return self._ex

        def suspend_for_capture(self) -> None:
            events.append(("ann", "suspend"))

        def resume_after_capture(self) -> None:
            events.append(("ann", "resume"))

    with _suspend_overlays_if_needed(annotation_overlay=_AnnStub(True)):
        events.append(("cap", "excluded"))
    assert events == [("cap", "excluded")]

    events.clear()
    with _suspend_overlays_if_needed(annotation_overlay=_AnnStub(False)):
        events.append(("cap", "fallback"))
    assert events == [("ann", "suspend"), ("cap", "fallback"), ("ann", "resume")]


@pytest.mark.unit
def test_executor_annotate_actions_and_require_confirmation_amber_linkage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(confirm_mode="balanced", auto_approve_confirm_tier=False, ambient_hud=True),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    class _SpyAnn:
        def __init__(self) -> None:
            self.calls: list[dict] = []
            self.cleared = 0
            self.released = 0
            self.visible = False

        def show(self, rect: Rect, **kw) -> None:
            self.visible = True
            self.calls.append({"rect": rect, **kw})

        def clear(self) -> None:
            self.cleared += 1
            self.visible = False

        def release(self) -> None:
            self.released += 1
            self.visible = False

        def is_visible(self) -> bool:
            return self.visible

    class _SpyHUD:
        def __init__(self) -> None:
            self.texts: list[str] = []
            self.visible = False

        def show(self, text: str = "", monitor=None) -> None:
            self.visible = True
            self.texts.append(text)

        def update_status(self, text: str) -> None:
            self.visible = True
            self.texts.append(text)

        def is_visible(self) -> bool:
            return self.visible

        def hide(self) -> None:
            self.visible = False

        def release(self) -> None:
            self.visible = False

    ann = _SpyAnn()
    hud = _SpyHUD()
    store = ObservationStore()
    btn_node = _node("e1", "Button", "提交订单", Rect(300, 200, 420, 240))
    pwsh_win = _win(hwnd=2001, pid=888, process="pwsh.exe", title="PowerShell")
    snap = store.create("hwnd:2001", pwsh_win.rect, pwsh_win, [btn_node], target_win=pwsh_win)

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: pwsh_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: pwsh_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: pwsh_win)

    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=fs, hud=hud, annotation_overlay=ann)
    executor = ActionExecutor(
        store=store,
        observer=observer,
        policy=policy,
        failsafe=fs,
        hud=hud,
        annotation_overlay=ann,
    )

    # 1. annotate 支持 annotate_box 与 ref_id + clear_annotations
    r_ann, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="annotate",
            annotate_box=[100, 100, 300, 200],
            annotate_style="step",
            annotate_label="第 1 步",
            annotate_step=1,
        ),
    )
    assert r_ann["ok"] is True
    assert r_ann["style"] == "step"
    assert ann.calls[-1]["style"] == "step"
    assert ann.calls[-1]["label"] == "第 1 步"

    r_clr, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="clear_annotations")
    )
    assert r_clr["ok"] is True and ann.cleared == 1

    # 2. 高危动作触发 require_confirmation 时自动渲染琥珀 confirm 高亮框 + HUD 等待确认提示
    ann.calls.clear()
    hud.texts.clear()
    r_confirm, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="click", ref_id="e1"),
    )
    assert r_confirm["ok"] is False
    assert r_confirm["safety_decision"] == "require_confirmation"
    assert len(ann.calls) == 1
    assert ann.calls[0]["style"] == "confirm"
    assert ann.calls[0]["rect"] == btn_node.physical_rect
    assert hud.visible is True
    assert "AGYUse 等待安全确认 · Esc 退出" in hud.texts

    # 3. release_hud 同步释放 annotation_overlay
    monkeypatch.setattr(server, "_annotation_overlay", ann)
    rel = json.loads(server.computer_policy(op="release_hud"))
    assert rel["ok"] is True
    assert rel["annotation_visible"] is False
    assert ann.released >= 1


# ---------------- 升级 3：computer_batch 动态语义选择器与自动等待 ----------------


@pytest.mark.unit
def test_find_matching_uia_node_priority_and_wildcards() -> None:
    n_disabled = _node("e1", "MenuItem", "另存为(A)...", Rect(10, 10, 100, 30), enabled=False)
    n_contains = _node("e2", "MenuItem", "批量另存为副本", Rect(10, 40, 140, 60), aid="menu_batch_save")
    n_exact = _node("e3", "MenuItem", "另存为", Rect(10, 70, 100, 90), aid="menu_save_as")
    n_btn = _node("e4", "Button", "另存为", Rect(200, 70, 260, 90), aid="btn_save_as")

    # 精确匹配优先于包含匹配，且忽略 disabled 节点
    m1 = find_matching_uia_node(
        [n_disabled, n_contains, n_exact, n_btn],
        match_name="另存为",
        match_role="MenuItem",
    )
    assert m1 is n_exact

    # 通配符匹配（忽略大小写）
    m2 = find_matching_uia_node(
        [n_disabled, n_contains],
        match_name="*另存为*",
        match_role="menuitem",
    )
    assert m2 is n_contains

    # AutomationId 精确/通配符匹配
    m3 = find_matching_uia_node(
        [n_contains, n_exact, n_btn],
        match_automation_id="btn_*",
    )
    assert m3 is n_btn


@pytest.mark.unit
def test_batch_dynamic_selector_polls_popup_menu_and_aborts_on_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(visual_indicator=False, ambient_hud=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    main_win = _win(hwnd=3001, pid=444, process="notepad.exe", title="Untitled - Notepad")
    popup_win = WindowInfo(
        hwnd=3002,
        pid=444,
        process="notepad.exe",
        title="",
        rect=Rect(20, 45, 220, 260),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )
    file_menu_btn = _node("e1", "MenuItem", "文件(F)", Rect(20, 20, 60, 44))
    save_as_item = _node("e10", "MenuItem", "另存为(A)...", Rect(30, 110, 190, 140), aid="mi_save_as")

    store = ObservationStore()
    snap = store.create("hwnd:3001", main_win.rect, main_win, [file_menu_btn], target_win=main_win)

    state = {"menu_open": False, "poll_count": 0, "clicks": []}

    def _fake_fg():
        return popup_win if state["menu_open"] else main_win

    def _fake_click(px: int, py: int, **_kw) -> None:
        state["clicks"].append((px, py))
        if px == 40 and py == 32:
            state["menu_open"] = True

    def _fake_capture_uia_tree(target_hwnd=None, target_rect=None, **_kw):
        if target_hwnd == 3002:
            state["poll_count"] += 1
            # 模拟第 2 次本地轮询时弹出菜单项就绪
            if state["poll_count"] >= 2:
                return [save_as_item], False
            return [], False
        return [file_menu_btn], False

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", _fake_fg)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: main_win if h == 3001 else popup_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: main_win)
    monkeypatch.setattr("agyuse.executor.click_physical", _fake_click)
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", _fake_capture_uia_tree)
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_k: [])

    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=fs)

    # 1. 第 1 步 ref_id 点击“文件(F)”，第 2 步动态选择器等待并命中“另存为(A)...”
    res_ok, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="click", ref_id="e1"),
            ActionRequest(
                action="click",
                match_name="另存为*",
                match_role="MenuItem",
                wait_appear_ms=800,
            ),
        ],
        observe_after=False,
    )
    assert res_ok["ok"] is True
    assert res_ok["done"] == 2
    assert state["clicks"] == [(40, 32), (110, 125)]
    assert res_ok["matched_nodes"][0]["matched_node"]["name"] == "另存为(A)..."
    assert res_ok["matched_nodes"][0]["matched_node"]["role"] == "MenuItem"

    # 2. 超时未找到控件时立即中止并返回 selector_not_found
    res_miss, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(
                action="click",
                match_name="不存在的菜单项",
                match_role="MenuItem",
                wait_appear_ms=90,
            ),
            ActionRequest(action="wait", wait_ms=50),
        ],
        observe_after=False,
    )
    assert res_miss["ok"] is False
    assert res_miss["done"] == 0
    assert res_miss["halted_at_index"] == 0
    assert res_miss["error"] == "selector_not_found"
    assert res_miss["failed_step"]["error"] == "selector_not_found"


@pytest.mark.contract
def test_v060_mcp_schemas_preserve_5_tools_and_13_policy_ops() -> None:
    import asyncio

    tools = asyncio.run(server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert len(by_name) == 5

    act_props = by_name["computer_act"].input_schema["properties"]
    for key in (
        "annotate_style",
        "annotate_label",
        "annotate_step",
        "annotate_box",
        "match_name",
        "match_role",
        "match_automation_id",
        "wait_appear_ms",
    ):
        assert key in act_props, f"computer_act 缺少 v0.6.0 参数 {key}"

    policy_props = by_name["computer_policy"].input_schema["properties"]
    assert len(policy_props["op"]["enum"]) == 15


@pytest.mark.unit
def test_executor_single_action_annotate_and_type_with_dynamic_selector(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(visual_indicator=False, ambient_hud=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win = _win(hwnd=4001, pid=555, process="notepad.exe", title="Note")
    edit_node = _node("e5", "Edit", "文件名", Rect(120, 300, 420, 336), aid="file_name_edit")
    store = ObservationStore()
    snap = store.create("hwnd:4001", win.rect, win, [], target_win=win)

    typed_events: list[tuple[str, int, int]] = []
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", lambda **_kw: ([edit_node], False))
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_k: [])
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda px, py, **_kw: typed_events.append(("click", px, py)),
    )
    monkeypatch.setattr(
        "agyuse.executor.type_text",
        lambda **kw: (typed_events.append(("type", kw["text"], 0)), "unicode")[1],
    )

    ann_calls: list[dict] = []
    ann_stub = SimpleNamespace(
        show=lambda rect, **kw: ann_calls.append({"rect": rect, **kw}),
        clear=lambda: None,
        release=lambda: None,
        is_visible=lambda: False,
    )
    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=fs, annotation_overlay=ann_stub
    )

    # 1. annotate 通过动态选择器命中控件并渲染 laser_ring
    r_ann, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="annotate",
            match_name="文件名",
            match_role="Edit",
            annotate_style="laser_ring",
            annotate_label="输入文件名",
        ),
    )
    assert r_ann["ok"] is True
    assert r_ann["style"] == "laser_ring"
    assert r_ann["matched_node"]["name"] == "文件名"
    assert ann_calls[-1]["rect"] == edit_node.physical_rect

    # 2. type 通过动态选择器自动定位并点击输入
    r_type, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="type",
            match_automation_id="file_name_edit",
            text="report.txt",
        ),
    )
    assert r_type["ok"] is True
    assert r_type["matched_node"]["role"] == "Edit"
    assert ("click", 270, 318) in typed_events
    assert ("type", "report.txt", 0) in typed_events


@pytest.mark.unit
def test_macos_annotation_overlay_with_mocked_appkit(monkeypatch: pytest.MonkeyPatch) -> None:
    created_windows: list[object] = []

    class _FakeNSWindow:
        def __init__(self, rect, style_mask, backing, defer) -> None:
            self.rect = rect
            self.opaque = None
            self.ignores_mouse = None
            self.sharing_type = None
            self.ordered_front = False
            self.ordered_out = False
            self.closed = False
            created_windows.append(self)

        def setOpaque_(self, val: bool) -> None:
            self.opaque = val

        def setBackgroundColor_(self, _c) -> None:
            pass

        def setHasShadow_(self, _v: bool) -> None:
            pass

        def setIgnoresMouseEvents_(self, val: bool) -> None:
            self.ignores_mouse = val

        def setLevel_(self, _lvl: int) -> None:
            pass

        def setCollectionBehavior_(self, _b: int) -> None:
            pass

        def setSharingType_(self, st: int) -> None:
            self.sharing_type = st

        def setContentView_(self, _v) -> None:
            pass

        def setFrame_display_(self, rect, _d: bool) -> None:
            self.rect = rect

        def orderFrontRegardless(self) -> None:
            self.ordered_front = True

        def orderOut_(self, _s) -> None:
            self.ordered_out = True

        def close(self) -> None:
            self.closed = True

    class _FakeNSImageView:
        def __init__(self, frame) -> None:
            self.frame = frame
            self.image = None

        def setFrame_(self, frame) -> None:
            self.frame = frame

        def setImage_(self, img) -> None:
            self.image = img

    class _FakeScreen:
        @staticmethod
        def frame():
            return SimpleNamespace(
                origin=SimpleNamespace(x=0.0, y=0.0),
                size=SimpleNamespace(width=1440.0, height=900.0),
            )

        @staticmethod
        def backingScaleFactor() -> float:
            return 2.0

    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.NSWindowStyleMaskBorderless = 0
    fake_appkit.NSBackingStoreBuffered = 2
    fake_appkit.NSStatusWindowLevel = 25
    fake_appkit.NSWindowSharingNone = 0
    fake_appkit.NSWindowCollectionBehaviorCanJoinAllSpaces = 1
    fake_appkit.NSWindowCollectionBehaviorStationary = 16
    fake_appkit.NSWindowCollectionBehaviorIgnoresCycle = 64
    fake_appkit.NSMakeRect = lambda x, y, w, h: SimpleNamespace(
        origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=w, height=h)
    )
    fake_appkit.NSColor = SimpleNamespace(clearColor=lambda: "clear")
    fake_appkit.NSWindow = SimpleNamespace(
        alloc=lambda: SimpleNamespace(
            initWithContentRect_styleMask_backing_defer_=lambda r, s, b, d: _FakeNSWindow(r, s, b, d)
        )
    )
    fake_appkit.NSImageView = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithFrame_=lambda f: _FakeNSImageView(f))
    )
    fake_appkit.NSData = SimpleNamespace(dataWithBytes_length_=lambda b, _n: b)
    fake_appkit.NSImage = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithData_=lambda d: ("NSImage", len(d)))
    )
    fake_appkit.NSScreen = SimpleNamespace(mainScreen=lambda: _FakeScreen())

    fake_quartz = types.ModuleType("Quartz")
    fake_quartz.CGSessionCopyCurrentDictionary = lambda: {"kCGSessionOnConsoleKey": True}
    fake_apphelper = types.ModuleType("PyObjCTools.AppHelper")
    fake_apphelper.callAfter = lambda fn, *args: fn(*args)
    fake_pyobjc = types.ModuleType("PyObjCTools")
    fake_pyobjc.AppHelper = fake_apphelper

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    monkeypatch.setitem(sys.modules, "PyObjCTools", fake_pyobjc)
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", fake_apphelper)

    mov = MacOSAnnotationOverlay(default_duration_ms=2000)
    mov.show(Rect(100, 120, 260, 170), style="aurora", label="Mac 极光圈注")
    assert mov.is_visible() is True
    assert mov.is_capture_excluded() is True
    assert len(created_windows) == 1
    win = created_windows[0]
    assert getattr(win, "ignores_mouse") is True
    assert getattr(win, "sharing_type") == 0
    assert getattr(win, "ordered_front") is True
    # Retina 2x 下仍应按 logical points 1.0 计算画布尺寸（而非膨胀两倍）
    assert win.rect.size.width == (260 + 260) - (100 - 42)
    assert win.rect.size.height == (170 + 64) - (120 - 64)
    mov.clear()
    assert getattr(win, "ordered_out") is True
    mov.close()
    assert getattr(win, "closed") is True


@pytest.mark.unit
@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 验证 Win32 分层窗口句柄与样式")
def test_win32_annotation_overlay_layered_window_and_zero_leak() -> None:
    from agyuse.overlay_hud import HUD_EX_STYLE

    user32 = ctypes.windll.user32
    fg_before = user32.GetForegroundWindow()

    ov = AnnotationOverlay(default_duration_ms=1500)
    try:
        ov.show(Rect(200, 200, 340, 250), style="step", label="步骤1", step=1)
        ov.show(Rect(400, 280, 540, 330), style="step", label="步骤2", step=2)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not (ov.is_visible() and ov._hwnd != 0):
            time.sleep(0.02)
        assert ov.is_visible() is True
        assert ov._hwnd != 0
        ex_style = user32.GetWindowLongW(ov._hwnd, -20)
        assert (ex_style & HUD_EX_STYLE) == HUD_EX_STYLE
        assert user32.GetForegroundWindow() == fg_before

        ov.clear()
        assert ov.is_visible() is False
    finally:
        ov.close()

    assert ov._hwnd == 0
    assert len(annotation_overlay._ANN_HWND_TO_OVERLAY) == 0


# ---------------- v0.6.0 终审回归测试（竞态 / 安全防线 / 弹窗路由 / 越界韧性） ----------------


@pytest.mark.unit
def test_human_yield_no_cross_call_leak_background_safe_and_epoch_race(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            ambient_hud=False,
            visual_indicator=False,
            human_yield_enabled=True,
            human_yield_threshold_px=32,
            human_yield_grace_ms=30,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    fg_win = _win(hwnd=5001, pid=700, process="notepad.exe", title="Note")
    bg_win = WindowInfo(
        hwnd=5002,
        pid=701,
        process="notepad.exe",
        title="BG Note",
        rect=Rect(0, 0, 800, 600),
        is_foreground=False,
        is_minimized=False,
        is_elevated=False,
    )
    btn = _node("e1", "Button", "确定", Rect(100, 100, 200, 140))

    store = ObservationStore()
    snap_fg = store.create("hwnd:5001", fg_win.rect, fg_win, [btn], target_win=fg_win)
    snap_bg = store.create("hwnd:5002", bg_win.rect, fg_win, [btn], target_win=bg_win)

    pos = {"xy": (500, 500)}
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: pos["xy"])
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: fg_win if h == 5001 else bg_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: fg_win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda px, py, **_kw: pos.__setitem__("xy", (px, py)))
    monkeypatch.setattr("agyuse.executor.move_physical", lambda px, py: pos.__setitem__("xy", (px, py)))
    monkeypatch.setattr("agyuse.executor.background_click_uia", lambda _h, _n: True)

    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=fs)

    # 1. 第 1 次点击完成后，用户自由移动物理鼠标去别处打字；第 2 次批处理绝不能误报 yielded_to_user
    r1, _ = executor.execute_action(
        snap_fg.observation_id, ActionRequest(action="click", x=500, y=500)
    )
    assert r1["ok"] is True
    assert fs._agent_cursor_pos is None
    pos["xy"] = (920, 720)
    time.sleep(0.05)

    r2, _ = executor.execute_batch(
        snap_fg.observation_id,
        [ActionRequest(action="wait", wait_ms=60), ActionRequest(action="move", x=200, y=200)],
        observe_after=False,
    )
    assert r2["ok"] is True
    assert r2["done"] == 2
    assert fs.is_human_yielded() is False

    # 2. 后台无焦点点击（未移动物理鼠标）后 wait，绝不误触发 human_yield
    pos["xy"] = (1280, 900)
    r_bg, _ = executor.execute_batch(
        snap_bg.observation_id,
        [ActionRequest(action="click", ref_id="e1"), ActionRequest(action="wait", wait_ms=60)],
        background_mode="background",
        observe_after=False,
    )
    assert r_bg["ok"] is True
    assert r_bg["done"] == 2
    assert fs.is_human_yielded() is False

    # 3. TOCTOU epoch 竞态防护：get_cursor_pos 采样期间若 clear_agent_cursor() 已发生，绝不误置 yielded
    fs.record_agent_cursor(500, 500, grace_ms=0)

    def _stale_cursor_pos() -> tuple[int, int]:
        # 模拟主线程刚退出 execute_action 调用了 clear_agent_cursor()
        fs.clear_agent_cursor()
        return (980, 820)

    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", _stale_cursor_pos)
    assert fs.check_human_yield(load_policy_config(cfg_path)) is False
    assert fs.is_human_yielded() is False


@pytest.mark.contract
def test_pretooluse_hook_annotations_and_dynamic_selector_safety(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import importlib.util

    hook_path = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"
    spec = importlib.util.spec_from_file_location("pre_tool_use_v060", hook_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    # 1. confirm_required 进程（pwsh.exe）纯视觉圈注导览与清除放行
    for payload in (
        {"toolCall": {"name": "mcp_agyuse_computer_act", "args": {"action": "annotate", "match_name": "运行"}}},
        {"toolCall": {"name": "mcp_agyuse_computer_act", "args": {"action": "clear_annotations"}}},
        {
            "toolCall": {
                "name": "mcp_agyuse_computer_batch",
                "args": {
                    "steps": [
                        {"action": "annotate", "annotate_box": [10, 10, 200, 80], "annotate_style": "step"},
                        {"action": "clear_annotations"},
                    ]
                },
            }
        },
    ):
        assert mod.evaluate(payload, fg_process="pwsh.exe", fg_title="PowerShell")["decision"] == "allow"

    # 2. 混合 annotate + click 或仅传 match_name 的 click 在 pwsh.exe 上依然强制 ask 且不抛异常
    mixed = {
        "toolCall": {
            "name": "mcp_agyuse_computer_batch",
            "args": {
                "steps": [
                    {"action": "annotate", "annotate_box": [10, 10, 100, 50]},
                    {"action": "click", "match_name": "执行脚本"},
                ]
            },
        }
    }
    assert mod.evaluate(mixed, fg_process="pwsh.exe", fg_title="PowerShell")["decision"] == "ask"

    dyn_click = {
        "toolCall": {
            "name": "mcp_agyuse_computer_act",
            "args": {"action": "click", "match_name": "执行脚本"},
        }
    }
    assert mod.evaluate(dyn_click, fg_process="pwsh.exe", fg_title="PowerShell")["decision"] == "ask"

    # 3. hard_block / 宿主 foreground / failsafe.lock 下纯视觉圈注依然 deny
    assert (
        mod.evaluate(
            {"toolCall": {"name": "mcp_agyuse_computer_act", "args": {"action": "annotate", "x": 100, "y": 100}}},
            fg_process="consent.exe",
            fg_title="UAC",
        )["decision"]
        == "deny"
    )
    assert (
        mod.evaluate(
            {
                "toolCall": {
                    "name": "mcp_agyuse_computer_act",
                    "args": {"action": "annotate", "x": 100, "y": 100, "background_mode": "foreground"},
                }
            },
            fg_process="antigravity.exe",
            fg_title="Antigravity",
        )["decision"]
        == "deny"
    )
    (tmp_path / "failsafe.lock").write_text(json.dumps({"tripped": True}), encoding="utf-8")
    assert (
        mod.evaluate(
            {"toolCall": {"name": "mcp_agyuse_computer_act", "args": {"action": "clear_annotations"}}},
            fg_process="notepad.exe",
            fg_title="Note",
        )["decision"]
        == "deny"
    )


@pytest.mark.unit
def test_dynamic_selector_precheck_blocks_leak_and_routes_popup_to_foreground(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            visual_indicator=False,
            ambient_hud=False,
            protect_host_app=True,
            auto_approve_confirm_tier=False,
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    audit_path = tmp_path / "audit.jsonl"
    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    observer = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=fs)

    uia_calls = {"count": 0}

    def _spy_capture_uia(**_kw):
        uia_calls["count"] += 1
        return [], False

    monkeypatch.setattr("agyuse.executor.capture_uia_tree", _spy_capture_uia)
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_k: [])

    # 1. 宿主保护窗口 / 未授权进程：在调用 capture_uia_tree 之前必须立即预检阻断且写审计日志
    for proc, title, hwnd, expected_tier in (
        ("antigravity.exe", "Google Antigravity", 6001, "host_protected"),
        ("unknown_secret.exe", "Secret App", 6002, "unlisted"),
        ("consent.exe", "UAC", 6003, "hard_block"),
    ):
        w = _win(hwnd=hwnd, pid=800 + hwnd, process=proc, title=title)
        snap = store.create(f"hwnd:{hwnd}", w.rect, w, [], target_win=w)
        monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda w=w: w)
        monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h, w=w: w)
        res, _ = executor.execute_action(
            snap.observation_id,
            ActionRequest(action="click", match_name="密码输入框", wait_appear_ms=200),
        )
        assert res["ok"] is False
        assert res["safety_decision"] == "blocked"
        assert res["tier"] == expected_tier
        assert uia_calls["count"] == 0, f"{proc} 不应触发 UIA 树轮询"
    assert audit_path.exists()

    # 2. 真实同进程弹出菜单：bound_win.is_foreground=False，popup_win.is_foreground=True
    # 动态选择器命中菜单项后必须直接前台点击 popup_win，绝不调后台点击或强行置前主窗关掉菜单
    main_bg = WindowInfo(
        hwnd=7001,
        pid=900,
        process="notepad.exe",
        title="Note",
        rect=Rect(0, 0, 1000, 800),
        is_foreground=False,
        is_minimized=False,
        is_elevated=False,
    )
    popup_fg = WindowInfo(
        hwnd=7002,
        pid=900,
        process="notepad.exe",
        title="",
        rect=Rect(20, 45, 220, 260),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )
    save_as = _node("e10", "MenuItem", "另存为(A)...", Rect(30, 110, 190, 140))
    snap_main = store.create("hwnd:7001", main_bg.rect, main_bg, [], target_win=main_bg)

    calls: list[tuple[str, int]] = []
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: popup_fg)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: main_bg if h == 7001 else popup_fg)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: popup_fg)
    monkeypatch.setattr(
        "agyuse.executor.capture_uia_tree",
        lambda target_hwnd=None, **_kw: ([save_as], False) if target_hwnd == 7002 else ([], False),
    )
    monkeypatch.setattr(
        "agyuse.executor.background_click_uia",
        lambda h, _n: (calls.append(("bg_uia", h)), True)[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.background_click_postmessage",
        lambda h, _x, _y, **_k: (calls.append(("bg_msg", h)), True)[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda px, py, **_k: calls.append(("fg_click", px * 10000 + py)),
    )
    monkeypatch.setattr(
        "agyuse.executor.focus_window_smooth",
        lambda h: (calls.append(("focus", h)), True)[1],
    )

    res_pop, _ = executor.execute_action(
        snap_main.observation_id,
        ActionRequest(action="click", match_name="另存为*", match_role="MenuItem", wait_appear_ms=200),
    )
    assert res_pop["ok"] is True
    assert res_pop["mode"] == "fg"
    assert calls == [("fg_click", 110 * 10000 + 125)]


@pytest.mark.unit
def test_annotation_box_validation_out_of_bounds_and_multi_monitor_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(visual_indicator=False, ambient_hud=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    monkeypatch.setattr(annotation_overlay, "_get_api", lambda: None)

    # 1. 非法 annotate_box（长度不为 4 或含 NaN/Inf）显式报错
    win = _win(hwnd=8001, pid=950, process="notepad.exe", title="Note")
    store = ObservationStore()
    snap = store.create("hwnd:8001", win.rect, win, [], target_win=win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    executor = ActionExecutor(store=store, observer=Observer(store, fs), policy=policy, failsafe=fs)

    for bad_box in ([10, 20], [0, 0, float("nan"), 100], [0, 0, float("inf"), 100]):
        r_bad, _ = executor.execute_action(
            snap.observation_id, ActionRequest(action="annotate", annotate_box=bad_box)
        )
        assert r_bad["ok"] is False

    # 2. 越界矩形 + 负坐标副屏换算 + 4 种风格零崩溃出图
    neg_mon = Rect(-1920, 0, 0, 1080)
    from agyuse.dpi import norm_to_physical

    p1 = norm_to_physical(250, 250, neg_mon)
    p2 = norm_to_physical(500, 500, neg_mon)
    assert p1[0] < 0 and p2[0] < 0 and p2[0] > p1[0]
    neg_item = AnnotationItem(rect=Rect(p1[0], p1[1], p2[0], p2[1]), style="confirm", label="副屏确认")
    neg_canvas = compute_annotation_canvas_bounds([neg_item], neg_mon, scale=1.5)
    assert neg_canvas.left < 0 and neg_canvas.right <= 0
    neg_img = build_annotation_canvas_image([neg_item], canvas_rect=neg_canvas, scale=1.5)
    assert neg_img.size == (neg_canvas.width, neg_canvas.height)

    small_canvas = Rect(0, 0, 200, 160)
    for style in ("aurora", "step", "confirm", "laser_ring"):
        for far_rect in (Rect(5000, 5000, 5100, 5100), Rect(-5000, -5000, -4900, -4900)):
            img = build_annotation_canvas_image(
                [AnnotationItem(rect=far_rect, style=style, label="越界测试")],  # type: ignore[arg-type]
                canvas_rect=small_canvas,
                scale=1.0,
            )
            assert img.size == (200, 160)

    # 3. 切换非 step 圈注未传 monitor 时必须重置旧 _target_monitor 缓存
    from agyuse.dpi import MonitorInfo

    mon1 = MonitorInfo(0, "M1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)
    ov = AnnotationOverlay()
    ov.show(Rect(100, 100, 200, 150), style="aurora", monitor=mon1)
    assert ov._target_monitor is mon1
    ov.show(Rect(-500, 100, -300, 150), style="confirm")
    assert ov._target_monitor is None

    # 4. session_id 隔离：模拟旧线程 CreateWindowExW 失败 (ihwnd=0) 退出时绝不清空新会话状态
    fake_api = SimpleNamespace(
        user32=SimpleNamespace(
            CreateWindowExW=lambda *_a: 0,
            KillTimer=lambda *_a: None,
            IsWindow=lambda *_a: False,
            DestroyWindow=lambda *_a: None,
        ),
        kernel32=SimpleNamespace(GetModuleHandleW=lambda *_a: 1),
    )
    monkeypatch.setattr(annotation_overlay, "_get_api", lambda: fake_api)
    monkeypatch.setattr(annotation_overlay, "enable_dpi_awareness", lambda: "ok")
    monkeypatch.setattr(annotation_overlay, "_ensure_ann_window_class", lambda _api: True)

    ov2 = AnnotationOverlay()
    ov2._session_id = 2
    ov2._visible = True
    ov2._hwnd = 0
    ov2._ui_shown = True
    ov2._ui_thread_main(session_id=1)  # 旧代会话退出
    assert ov2._visible is True
    assert ov2._ui_shown is True

