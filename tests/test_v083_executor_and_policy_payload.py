"""v0.8.3 执行器租约死锁解除、置前坐标重校准与 computer_policy 精简载荷单元测试。"""

from __future__ import annotations

import json
import time

import pytest

from agyuse import server
from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, WindowInfo


def _setup_executor(monkeypatch, tmp_path, *, auto_focus_target: bool = True):
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(auto_focus_target=auto_focus_target, visual_indicator=False, ambient_hud=False),
        path=cfg_path,
    )
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    store = ObservationStore(max_entries=5, default_ttl_sec=0.05)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)
    return store, failsafe, policy, executor


@pytest.mark.unit
def test_expired_and_evicted_observation_allows_explicit_focus_window(monkeypatch, tmp_path):
    store, failsafe, _, executor = _setup_executor(monkeypatch, tmp_path, auto_focus_target=False)

    win_a = WindowInfo(101, 10, "notepad.exe", "Note A", Rect(0, 0, 800, 600), True, False, False)
    win_b = WindowInfo(202, 20, "notepad.exe", "Note B", Rect(100, 100, 900, 700), False, True, False)

    snap = store.create("hwnd:101", win_a.rect, win_a, [], target_win=win_a, ttl_sec=0.05)
    time.sleep(0.08)
    assert snap.is_expired()

    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda include_minimized=True: [win_a, win_b])
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_a)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: win_b if hwnd == 202 else win_a)
    focused: list[int] = []
    monkeypatch.setattr(executor, "_focus_window", lambda hwnd: focused.append(hwnd) or True)

    # 1. 普通 click 仍应因租约过期被拒绝
    res_click, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
    )
    assert res_click["ok"] is False
    assert "30 秒租约有效期" in res_click["error"]

    # 2. 过期 observation_id 调用显式 target_hwnd 的 focus_window 应豁免并成功置前
    res_focus, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="focus_window", target_hwnd=202),
    )
    assert res_focus["ok"] is True
    assert res_focus["action"] == "focus_window"
    assert focused == [202]

    # 3. 过期 observation_id 调用 wait / clear_annotations 也应豁免
    res_wait, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="wait", wait_ms=5),
    )
    assert res_wait["ok"] is True and res_wait["action"] == "wait"

    res_clear, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="clear_annotations"),
    )
    assert res_clear["ok"] is True and res_clear["action"] == "clear_annotations"

    # 4. 已被淘汰的 observation_id 调用 focus_window(target_hwnd=202) 构造兜底快照放行
    res_evicted, _ = executor.execute_action(
        observation_id="obs_evicted_999",
        req=ActionRequest(action="focus_window", target_hwnd=202),
    )
    assert res_evicted["ok"] is True
    assert focused == [202, 202]

    # 5. Failsafe 触发时即使豁免动作也必须阻断
    failsafe.trip("test emergency")
    res_tripped, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="focus_window", target_hwnd=202),
    )
    assert res_tripped["ok"] is False
    assert "Failsafe" in res_tripped["error"]


@pytest.mark.unit
def test_expired_observation_batch_with_leading_focus_window_succeeds(monkeypatch, tmp_path):
    store, _, _, executor = _setup_executor(monkeypatch, tmp_path, auto_focus_target=True)

    win_bg = WindowInfo(202, 20, "notepad.exe", "Note B", Rect(100, 100, 900, 700), False, False, False)
    win_fg = WindowInfo(101, 10, "notepad.exe", "Note A", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("hwnd:101", win_fg.rect, win_fg, [], target_win=win_fg, ttl_sec=0.05)
    time.sleep(0.08)

    state = {"fg": win_fg}
    clicked: list[tuple[int, int]] = []

    def _fake_focus(hwnd: int) -> bool:
        if hwnd == 202:
            state["fg"] = WindowInfo(
                202, 20, "notepad.exe", "Note B", Rect(100, 100, 900, 700), True, False, False
            )
            return True
        return False

    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda include_minimized=True: [win_fg, win_bg])
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: state["fg"])
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: state["fg"] if hwnd == 202 else win_fg)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: state["fg"])
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **kw: clicked.append((x, y)))
    monkeypatch.setattr(executor, "_focus_window", _fake_focus)

    batch_res, _ = executor.execute_batch(
        observation_id=snap.observation_id,
        steps=[
            ActionRequest(action="focus_window", target_hwnd=202),
            ActionRequest(action="click", x=500, y=500),
        ],
        observe_after=False,
    )
    assert batch_res["ok"] is True
    assert batch_res["done"] == 2
    # 新窗口矩形 Rect(100, 100, 900, 700) 的中心 (500, 500) norm_1000 映射结果约为 (500, 400)
    assert len(clicked) == 1
    assert abs(clicked[0][0] - 500) <= 2
    assert abs(clicked[0][1] - 400) <= 2


@pytest.mark.unit
def test_recalibrate_norm_point_after_auto_focus_for_click_and_type_text_at(monkeypatch, tmp_path):
    store, _, _, executor = _setup_executor(monkeypatch, tmp_path, auto_focus_target=True)

    # 初始观测时窗口在 (0, 0, 400, 400) 且处于后台
    old_win = WindowInfo(303, 30, "notepad.exe", "Note", Rect(0, 0, 400, 400), False, False, False)
    # 置前/恢复后窗口变成 (1000, 200, 1800, 1000)
    new_win = WindowInfo(303, 30, "notepad.exe", "Note", Rect(1000, 200, 1800, 1000), True, False, False)
    other_fg = WindowInfo(101, 10, "pwsh.exe", "Terminal", Rect(0, 0, 800, 600), True, False, False)

    snap = store.create("hwnd:303", old_win.rect, other_fg, [], target_win=old_win, ttl_sec=30.0)
    win_state = {"cur": old_win, "fg": other_fg}
    clicked: list[tuple[int, int]] = []
    typed: list[str] = []

    def _fake_focus(hwnd: int) -> bool:
        win_state["cur"] = new_win
        win_state["fg"] = new_win
        return True

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_state["fg"])
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: win_state["cur"] if hwnd == 303 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: win_state["fg"])
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **kw: clicked.append((x, y)))
    monkeypatch.setattr("agyuse.executor.type_text", lambda **kw: typed.append(kw["text"]) or "unicode")
    monkeypatch.setattr("agyuse.dpi.clamp_point_to_monitors", lambda x, y: (x, y))
    monkeypatch.setattr(executor, "_focus_window", _fake_focus)

    # 1. click 使用 foreground 模式触发 _try_auto_focus + 坐标重校准
    res_click, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        background_mode="foreground",
    )
    assert res_click["ok"] is True
    assert len(clicked) == 1
    assert abs(clicked[0][0] - 1400) <= 2
    assert abs(clicked[0][1] - 600) <= 2

    # 2. 重置回后台旧矩形，验证 type_text_at 置前后同样重校准 click_pt
    win_state["cur"] = old_win
    win_state["fg"] = other_fg
    res_type, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="type_text_at", x=500, y=500, text="hello"),
        background_mode="foreground",
    )
    assert res_type["ok"] is True
    assert typed == ["hello"]
    assert len(clicked) == 2
    assert abs(clicked[1][0] - 1400) <= 2
    assert abs(clicked[1][1] - 600) <= 2


@pytest.mark.unit
def test_computer_policy_compact_payload_for_allow_remove_reset_and_full_for_get(monkeypatch, tmp_path):
    clear_policy_cache()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    lock_path = tmp_path / "failsafe.lock"
    save_policy_config(PolicyConfig(), path=cfg_path)

    test_policy = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    test_failsafe = FailsafeMonitor(lock_path=lock_path)
    monkeypatch.setattr(server, "_policy", test_policy)
    monkeypatch.setattr(server, "_failsafe", test_failsafe)

    # allow_process 返回精简载荷
    raw_allow = server.computer_policy(op="allow_process", process_name="WeChat.exe")
    assert len(raw_allow.encode("utf-8")) < 1024
    allow_obj = json.loads(raw_allow)
    assert allow_obj["ok"] is True
    assert allow_obj["op"] == "allow_process"
    assert allow_obj["process_name"] == "wechat.exe"
    assert "wechat.exe" in allow_obj["allowlist"]
    assert "failsafe" in allow_obj
    for bloated_key in ("windows", "audit_entries", "recent_audit", "telemetry", "policy"):
        assert bloated_key not in allow_obj

    # remove_process 返回精简载荷
    raw_rm = server.computer_policy(op="remove_process", process_name="WeChat.exe")
    assert len(raw_rm.encode("utf-8")) < 1024
    rm_obj = json.loads(raw_rm)
    assert rm_obj["ok"] is True
    assert rm_obj["op"] == "remove_process"
    assert "wechat.exe" not in rm_obj["allowlist"]
    for bloated_key in ("windows", "audit_entries", "recent_audit", "telemetry", "policy"):
        assert bloated_key not in rm_obj

    # reset_failsafe 返回精简载荷
    test_failsafe.trip("test")
    raw_reset = server.computer_policy(op="reset_failsafe", reason="unit")
    assert len(raw_reset.encode("utf-8")) < 1024
    reset_obj = json.loads(raw_reset)
    assert reset_obj["ok"] is True
    assert reset_obj["op"] == "reset_failsafe"
    assert reset_obj["failsafe"]["tripped"] is False
    for bloated_key in ("windows", "audit_entries", "recent_audit", "telemetry", "policy"):
        assert bloated_key not in reset_obj

    # get 仍返回完整控制台状态
    raw_get = server.computer_policy(op="get")
    get_obj = json.loads(raw_get)
    assert get_obj["ok"] is True
    for full_key in ("windows", "audit_entries", "telemetry", "policy", "pin", "failsafe"):
        assert full_key in get_obj
    assert len(raw_allow.encode("utf-8")) < len(raw_get.encode("utf-8")) * 0.5


@pytest.mark.unit
def test_mcp_instructions_and_tool_docstrings_updated():
    instructions = server.mcp.instructions or ""
    assert "computer_windows(include_minimized=True)" in instructions
    assert "computer_batch(speed_profile='fast', observe_after=True, include_screenshot=True)" in instructions
    assert "ocr_fallback='always'" in instructions
    assert "computer_policy(op='release_hud')" in instructions

    assert "[首选主力工具]" in (server.computer_batch.__doc__ or "")
    assert "[单步微调工具]" in (server.computer_act.__doc__ or "")
    assert "ocr_fallback='always'" in (server.computer_observe.__doc__ or "")
