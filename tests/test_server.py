"""AGYUse MCP Server 5 大工具、参数边界、策略校验与覆盖层联动单元测试。"""

from __future__ import annotations

import json

from mcp.server.mcpserver import Image as McpImage

from agyuse import server
from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import MonitorInfo, Rect
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import PolicyEngine, WindowInfo


def test_computer_observe_clamps_image_max_dim_and_formats_jpeg(monkeypatch):
    captured = {}

    def _fake_observe(**kw):
        captured.update(kw)
        return {"ok": True, "observation_id": "obs_1"}, b"\xff\xd8\xff\xe0FAKEJPEG"

    monkeypatch.setattr(server._observer, "observe", _fake_observe)

    out_low = server.computer_observe(target="screen", include_screenshot=True, image_max_dim=50)
    assert captured["image_max_dim"] == 240
    assert isinstance(out_low, list) and len(out_low) == 2
    assert json.loads(out_low[0])["observation_id"] == "obs_1"
    assert isinstance(out_low[1], McpImage)

    out_high = server.computer_observe(target="screen", include_screenshot=False, image_max_dim=9999)
    assert captured["image_max_dim"] == 1920
    assert isinstance(out_high, list)


def test_computer_act_and_computer_batch_limit(monkeypatch):
    act_calls = []

    def _fake_execute_action(**kw):
        act_calls.append(kw)
        return {"ok": True, "action": kw["req"].action}, None

    monkeypatch.setattr(server._executor, "execute_action", _fake_execute_action)
    res_str = server.computer_act(observation_id="obs_1", action="click", x=500, y=500)
    assert json.loads(res_str) == {"ok": True, "action": "click"}
    assert act_calls[0]["req"].x == 500

    # computer_batch 超过 12 步直接拒绝（走真实 ActionExecutor.execute_batch 边界校验）
    steps = [server.BatchStepModel(action="wait", wait_ms=10) for _ in range(13)]
    batch_res = json.loads(server.computer_batch(observation_id="obs_1", steps=steps))
    assert batch_res["ok"] is False
    assert "12" in batch_res["error"]


def test_computer_windows_includes_monitor_id_and_per_monitor_norm(monkeypatch):
    left_mon = MonitorInfo(
        1, "\\\\.\\DISPLAY2", False, Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), 96, 96, 60, "\\\\.\\DISPLAY2"
    )
    primary_mon = MonitorInfo(
        0, "\\\\.\\DISPLAY1", True, Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 144, 144, 165, "\\\\.\\DISPLAY1"
    )
    win_left = WindowInfo(101, 10, "notepad.exe", "Left Note", Rect(-1920, 0, -960, 540), False, False, False)

    monkeypatch.setattr(server, "list_monitors", lambda: [primary_mon, left_mon])
    monkeypatch.setattr(server, "list_top_windows", lambda **kw: [win_left])
    monkeypatch.setattr(server, "get_monitor_for_hwnd", lambda hwnd, mons: left_mon)

    payload = json.loads(server.computer_windows())
    assert len(payload["monitors"]) == 2
    assert len(payload["windows"]) == 1
    w = payload["windows"][0]
    assert w["monitor_id"] == 1
    assert w["bbox_norm_1000"][0] == 0.0
    assert abs(w["bbox_norm_1000"][2] - 500.0) <= 1.0


def test_computer_policy_all_ops_and_validation(monkeypatch, tmp_path):
    clear_policy_cache()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    lock_path = tmp_path / "failsafe.lock"
    save_policy_config(PolicyConfig(), path=cfg_path)

    test_policy = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    test_failsafe = FailsafeMonitor(lock_path=lock_path)

    class _DummyOverlay:
        def __init__(self):
            self.hidden = 0
            self.released = 0

        def hide(self):
            self.hidden += 1

        def release(self):
            self.released += 1

        def is_visible(self):
            return False

    dummy_hud = _DummyOverlay()
    dummy_cursor = _DummyOverlay()
    monkeypatch.setattr(server, "_policy", test_policy)
    monkeypatch.setattr(server, "_failsafe", test_failsafe)
    monkeypatch.setattr(server, "_hud", dummy_hud)
    monkeypatch.setattr(server, "_cursor_overlay", dummy_cursor)

    # 1. get
    g = json.loads(server.computer_policy(op="get"))
    assert g["ok"] is True
    assert "notepad.exe" in g["allowlist"]

    # 2. allow_process 校验：拒绝空白、HARD_BLOCK_PROCESSES、host_processes；接受合法进程
    assert json.loads(server.computer_policy(op="allow_process", process_name="   "))["ok"] is False
    assert json.loads(server.computer_policy(op="allow_process", process_name="consent.exe"))["ok"] is False
    assert json.loads(server.computer_policy(op="allow_process", process_name="logonui.exe"))["ok"] is False
    assert json.loads(server.computer_policy(op="allow_process", process_name="antigravity.exe"))["ok"] is False

    ok_allow = json.loads(server.computer_policy(op="allow_process", process_name="WeChat.exe"))
    assert ok_allow["ok"] is True
    assert "wechat.exe" in ok_allow["allowlist"]

    # 3. remove_process（支持完整路径归一化移除）
    assert json.loads(server.computer_policy(op="remove_process", process_name="  "))["ok"] is False
    ok_rm = json.loads(server.computer_policy(op="remove_process", process_name="wechat.exe"))
    assert ok_rm["ok"] is True and "wechat.exe" not in ok_rm["allowlist"]

    ok_allow_path = json.loads(server.computer_policy(op="allow_process", process_name=r"C:\Apps\WeChat\WeChat.exe"))
    assert ok_allow_path["ok"] is True and "wechat.exe" in ok_allow_path["allowlist"]
    ok_rm_path = json.loads(server.computer_policy(op="remove_process", process_name=r"C:\Apps\WeChat\WeChat.exe"))
    assert ok_rm_path["ok"] is True and "wechat.exe" not in ok_rm_path["allowlist"]

    # 4. 各类开关与缺参错误路径
    assert json.loads(server.computer_policy(op="set_confirm_mode", confirm_mode="strict"))["confirm_mode"] == "strict"
    assert json.loads(server.computer_policy(op="set_confirm_mode", confirm_mode="invalid"))["ok"] is False
    assert json.loads(server.computer_policy(op="set_protect_host_app", enabled=False))["protect_host_app"] is False
    assert json.loads(server.computer_policy(op="set_auto_approve_confirm_tier", enabled=True))["auto_approve_confirm_tier"] is True
    assert json.loads(server.computer_policy(op="set_visual_indicator", enabled=False))["visual_indicator"] is False
    assert dummy_cursor.hidden >= 1
    assert json.loads(server.computer_policy(op="set_ambient_hud", enabled=False))["ambient_hud"] is False
    assert dummy_hud.hidden >= 1
    assert json.loads(server.computer_policy(op="set_auto_focus_target", enabled=False))["auto_focus_target"] is False
    assert json.loads(server.computer_policy(op="set_confirm_title_keywords", keywords=["支付", "OTP"]))["confirm_title_keywords"] == ["支付", "otp"]
    assert json.loads(server.computer_policy(op="set_confirm_title_keywords", keywords=None))["ok"] is False
    assert json.loads(server.computer_policy(op="set_failsafe_hotkey", failsafe_hotkey="ctrl+alt+esc"))["failsafe_hotkey"] == "ctrl+alt+esc"
    assert json.loads(server.computer_policy(op="set_failsafe_hotkey", failsafe_hotkey="bad"))["ok"] is False
    assert json.loads(server.computer_policy(op="set_visual_indicator", enabled=None))["ok"] is False

    # 校验所有失败分支均记录了 tier=policy_invalid_arg 审计日志
    audit_entries = [
        json.loads(line)
        for line in audit_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    invalid_entries = [e for e in audit_entries if e["tier"] == "policy_invalid_arg"]
    invalid_ops = {e["action"] for e in invalid_entries}
    assert all(e["tool"] == "computer_policy" and e["allowed"] is False for e in invalid_entries)
    assert {
        "allow_process",
        "remove_process",
        "set_confirm_mode",
        "set_confirm_title_keywords",
        "set_failsafe_hotkey",
        "set_visual_indicator",
    }.issubset(invalid_ops)
    assert len(invalid_entries) == 9

    # 5. release_hud 返回 cursor_visible
    rel = json.loads(server.computer_policy(op="release_hud"))
    assert rel["ok"] is True
    assert rel["hud_visible"] is False
    assert rel["cursor_visible"] is False
    assert dummy_hud.released == 1 and dummy_cursor.released == 1

    # 6. reset_failsafe
    test_failsafe.trip("test")
    assert test_failsafe.is_tripped() is True
    rst = json.loads(server.computer_policy(op="reset_failsafe", reason="unit test"))
    assert rst["ok"] is True and rst["failsafe"]["tripped"] is False
