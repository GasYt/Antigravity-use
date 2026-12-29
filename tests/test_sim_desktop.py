"""tests/sim_desktop.py 离线确定性桌面仿真框架单元测试。"""

from __future__ import annotations

import json

import pytest
from PIL import Image, ImageChops
from sim_desktop import (
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    SimAutoTransition,
    SimDesktop,
    SimRect,
    SimRule,
    SimState,
    build_standard_scenarios,
)


def _images_differ(img_a: Image.Image, img_b: Image.Image) -> bool:
    """判断两张仿真画面在像素层面是否存在差异。"""
    diff = ImageChops.difference(img_a, img_b)
    return diff.getbbox() is not None


@pytest.mark.unit
def test_sim_rect_contains_and_validation() -> None:
    rect = SimRect(10, 20, 100, 200)
    assert rect.contains(10, 20) is True
    assert rect.contains(99, 199) is True
    assert rect.contains(100, 199) is False
    assert rect.contains(99, 200) is False
    assert rect.contains(9, 20) is False

    with pytest.raises(ValueError):
        SimRect(100, 20, 10, 200)


@pytest.mark.unit
def test_notepad_workflow_and_regex_matching() -> None:
    scenarios = build_standard_scenarios()
    sim = scenarios["notepad_workflow"]

    assert sim.current_state.name == "desktop"
    assert sim.state_history == ["desktop"]
    img_desktop = sim.render()
    assert img_desktop.size == (DEFAULT_WIDTH, DEFAULT_HEIGHT)
    assert sim.render() is img_desktop

    # 点击记事本图标打开记事本
    out_open = sim.dispatch("click", x=120, y=150)
    assert out_open.ok is True
    assert out_open.error is None
    assert out_open.state == "notepad_open"

    # 纯空白输入不满足 r"\S+" 正则规则，应被拒绝
    out_blank = sim.dispatch("type_text_at", x=300, y=300, text="   \t  ")
    assert out_blank.ok is False
    assert out_blank.error == "no_matching_rule"
    assert sim.current_state.name == "notepad_open"

    # 坐标落在编辑区外同样不匹配
    out_outside = sim.dispatch("type_text_at", x=50, y=50, text="hello")
    assert out_outside.ok is False
    assert out_outside.error == "no_matching_rule"

    # 合法非空文本命中正则并切换至已编辑状态
    out_type = sim.dispatch("type_text_at", x=300, y=300, text="hello AGYUse")
    assert out_type.ok is True
    assert out_type.state == "notepad_edited"

    # 点击保存按钮进入已保存状态
    out_save = sim.dispatch("click", x=250, y=100)
    assert out_save.ok is True
    assert out_save.state == "notepad_saved"
    assert sim.state_history == [
        "desktop",
        "notepad_open",
        "notepad_edited",
        "notepad_saved",
    ]

    # 不同状态渲染结果应具有清晰像素差异
    img_saved = sim.render()
    assert _images_differ(img_desktop, img_saved)


@pytest.mark.unit
def test_popup_drift_scenario_virtual_clock() -> None:
    # 情况 A：弹窗弹出前点击购买，直接成功下单
    sim_fast = build_standard_scenarios()["popup_drift_scenario"]
    img_product = sim_fast.render()
    sim_fast.advance_ms(200)
    assert sim_fast.current_state.name == "product_page"
    out_buy = sim_fast.dispatch("click", x=600, y=450)
    assert out_buy.ok is True
    assert out_buy.state == "checkout"

    # 情况 B：推进虚拟时钟超过 300ms，触发 auto_then 弹窗遮挡漂移
    sim_drift = build_standard_scenarios()["popup_drift_scenario"]
    entered = sim_drift.advance_ms(300)
    assert entered == ["popup_overlay"]
    assert sim_drift.now_ms == 300
    assert sim_drift.current_state.name == "popup_overlay"
    assert _images_differ(img_product, sim_drift.render())

    # 点击原购买按钮坐标被弹窗遮挡，无法命中原规则
    out_blocked_buy = sim_drift.dispatch("click", x=600, y=450)
    assert out_blocked_buy.ok is False
    assert out_blocked_buy.error == "no_matching_rule"
    assert sim_drift.current_state.name == "popup_overlay"

    # 点击弹窗右上角关闭按钮后，重新点击购买按钮成功进入结算页
    out_close = sim_drift.dispatch("click", x=880, y=230)
    assert out_close.ok is True
    assert out_close.state == "product_page_dismissed"
    out_retry_buy = sim_drift.dispatch("click", x=600, y=450)
    assert out_retry_buy.ok is True
    assert out_retry_buy.state == "checkout"


@pytest.mark.unit
def test_admin_uipi_scenario_blocking_and_taskbar() -> None:
    sim = build_standard_scenarios()["admin_uipi_scenario"]
    assert sim.current_state.name == "desktop_with_taskmgr"

    # 点击管理员权限任务管理器窗口区域，被 UIPI 拦截
    out_admin = sim.dispatch("click", x=500, y=300)
    assert out_admin.ok is False
    assert out_admin.error == "uipi_admin_blocked"
    assert out_admin.state == "desktop_with_taskmgr"
    assert sim.state_history == ["desktop_with_taskmgr"]

    # 点击普通任务栏区域，正常响应状态切换
    out_taskbar = sim.dispatch("click", x=80, y=690)
    assert out_taskbar.ok is True
    assert out_taskbar.error is None
    assert out_taskbar.state == "taskbar_active"
    assert sim.state_history == ["desktop_with_taskmgr", "taskbar_active"]


@pytest.mark.unit
def test_delayed_rule_transition_and_cascading_clock() -> None:
    states = [
        SimState(
            name="idle",
            title="Idle",
            process_name="app.exe",
            blocks=[(SimRect(100, 100, 300, 200), (60, 120, 200))],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="loading",
                    box=SimRect(100, 100, 300, 200),
                    delay_ms=250,
                )
            ],
        ),
        SimState(
            name="loading",
            title="Loading",
            process_name="app.exe",
            blocks=[(SimRect(100, 100, 300, 200), (240, 180, 50))],
            rules=[],
            auto_then=SimAutoTransition(to_state="ready", after_ms=400),
        ),
        SimState(
            name="ready",
            title="Ready",
            process_name="app.exe",
            blocks=[(SimRect(100, 100, 300, 200), (50, 200, 100))],
            rules=[],
        ),
    ]
    sim = SimDesktop(states=states, initial_state="idle")

    out = sim.dispatch("click", x=150, y=150)
    assert out.ok is True
    assert out.state == "idle"
    assert out.pending_to_state == "loading"
    assert out.delay_ms == 250

    # 推进不足 250ms 时尚未切换
    assert sim.advance_ms(200) == []
    assert sim.current_state.name == "idle"
    assert sim.now_ms == 200

    # 再推进 500ms（累计到 700ms），在 250ms 切到 loading，再过 400ms（即 650ms）级联切到 ready
    entered = sim.advance_ms(500)
    assert entered == ["loading", "ready"]
    assert sim.now_ms == 700
    assert sim.current_state.name == "ready"
    assert sim.state_history == ["idle", "loading", "ready"]


@pytest.mark.unit
def test_dict_and_json_roundtrip_loading() -> None:
    original = build_standard_scenarios()["popup_drift_scenario"]
    json_payload = original.to_json()
    parsed = json.loads(json_payload)
    assert parsed["width"] == DEFAULT_WIDTH
    assert parsed["height"] == DEFAULT_HEIGHT
    assert parsed["initial_state"] == "product_page"

    reloaded = SimDesktop.from_json(json_payload)
    assert reloaded.current_state.name == original.current_state.name
    assert reloaded.render().tobytes() == original.render().tobytes()

    # 验证反序列化后的场景能按预期执行虚拟时钟漂移与交互
    reloaded.advance_ms(300)
    assert reloaded.current_state.name == "popup_overlay"
    assert reloaded.dispatch("click", x=880, y=230).state == "product_page_dismissed"
    assert reloaded.dispatch("click", x=600, y=450).state == "checkout"


@pytest.mark.unit
def test_admin_box_takes_precedence_over_matching_rule() -> None:
    admin_rect = SimRect(100, 100, 400, 400)
    sim = SimDesktop(
        states=[
            SimState(
                name="elevated",
                title="Admin Dialog",
                process_name="setup.exe",
                blocks=[(admin_rect, (180, 40, 40))],
                rules=[
                    SimRule(
                        actions=("click",),
                        to_state="done",
                        box=admin_rect,
                    )
                ],
                admin_box=admin_rect,
            ),
            SimState(
                name="done",
                title="Done",
                process_name="setup.exe",
                blocks=[],
                rules=[],
            ),
        ],
        initial_state="elevated",
    )

    outcome = sim.dispatch("click", x=200, y=200)
    assert outcome.ok is False
    assert outcome.error == "uipi_admin_blocked"
    assert outcome.state == "elevated"
    assert sim.current_state.name == "elevated"


@pytest.mark.unit
def test_auto_transition_cancels_slower_pending_rule() -> None:
    sim = SimDesktop(
        states=[
            SimState(
                name="page",
                title="Page",
                process_name="browser.exe",
                blocks=[(SimRect(100, 100, 300, 200), (80, 160, 240))],
                rules=[
                    SimRule(
                        actions=("click",),
                        to_state="submitted",
                        box=SimRect(100, 100, 300, 200),
                        delay_ms=500,
                    )
                ],
                auto_then=SimAutoTransition(to_state="popup", after_ms=200),
            ),
            SimState(
                name="popup",
                title="Popup",
                process_name="browser.exe",
                blocks=[(SimRect(100, 100, 400, 300), (220, 60, 60))],
                rules=[],
            ),
            SimState(
                name="submitted",
                title="Submitted",
                process_name="browser.exe",
                blocks=[(SimRect(100, 100, 300, 200), (60, 200, 100))],
                rules=[],
            ),
        ],
        initial_state="page",
    )

    out = sim.dispatch("click", x=150, y=150)
    assert out.ok is True
    assert out.pending_to_state == "submitted"

    # auto_then 在 200ms 提前切到 popup 后，原 500ms 延迟迁态应失效
    entered = sim.advance_ms(600)
    assert entered == ["popup"]
    assert sim.current_state.name == "popup"
    assert sim.state_history == ["page", "popup"]


@pytest.mark.unit
def test_validation_errors_and_dict_mapping_loading() -> None:
    with pytest.raises(ValueError):
        SimRule(actions=(), to_state="next")
    with pytest.raises(ValueError):
        SimRule(actions=("click",), to_state="next", delay_ms=-1)
    with pytest.raises(ValueError):
        SimAutoTransition(to_state="next", after_ms=-10)

    sim = build_standard_scenarios()["admin_uipi_scenario"]
    with pytest.raises(ValueError):
        sim.advance_ms(-1)

    # 支持字典形式 states 映射加载（含列表简写矩形）
    loaded = SimDesktop.from_dict(
        {
            "initial_state": "s1",
            "states": {
                "s1": {
                    "name": "s1",
                    "title": "S1",
                    "process_name": "app.exe",
                    "blocks": [[[0, 0, 100, 50], [10, 20, 30]]],
                    "rules": [
                        {
                            "actions": ["type"],
                            "to_state": "s2",
                            "text_pattern": r"^ok-\d+$",
                        }
                    ],
                },
                "s2": {
                    "name": "s2",
                    "title": "S2",
                    "process_name": "app.exe",
                    "blocks": [],
                    "rules": [],
                },
            },
        }
    )
    assert loaded.dispatch("type", text="bad").ok is False
    assert loaded.dispatch("type", text="ok-42").state == "s2"
