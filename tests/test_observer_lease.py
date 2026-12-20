"""observation_id 感知租约、紧凑输出瘦身、后台无焦点操控与 HUD 联动测试。"""

import json
import time

from agyuse.config import PolicyConfig, save_policy_config
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.uia import UiaNode


def test_observation_ttl_expiry(tmp_path):
    store = ObservationStore(max_entries=5, default_ttl_sec=0.05)
    fg = WindowInfo(101, 10, "notepad.exe", "Untitled", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("screen", Rect(0, 0, 2560, 1600), fg, [], ttl_sec=0.05)
    assert not snap.is_expired()
    time.sleep(0.07)
    assert snap.is_expired()


def test_foreground_window_drift_blocks_when_auto_focus_disabled(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(auto_focus_target=False), path=cfg_path)

    store = ObservationStore(max_entries=5, default_ttl_sec=30.0)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    orig_fg = WindowInfo(101, 10, "notepad.exe", "Note", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("screen", Rect(0, 0, 2560, 1600), orig_fg, [])

    drifted_fg = WindowInfo(202, 20, "pwsh.exe", "Terminal", Rect(0, 0, 800, 600), True, False, False)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: drifted_fg)

    res, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        allow_focus_change=False,
    )
    assert res["ok"] is False
    assert "漂移" in res["error"]


def test_background_auto_mode_avoids_drift_and_notifies_hud(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(auto_focus_target=True, ambient_hud=True), path=cfg_path)
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    class _FakeHUD:
        def __init__(self):
            self.shown = []
            self.hidden = 0

        def show(self, text=""):
            self.shown.append(text)

        def hide(self):
            self.hidden += 1

    hud = _FakeHUD()
    store = ObservationStore(max_entries=5, default_ttl_sec=30.0)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=failsafe, hud=hud
    )

    bg_win = WindowInfo(101, 10, "notepad.exe", "Note", Rect(0, 0, 800, 600), False, False, False)
    antigravity_fg = WindowInfo(
        202, 20, "antigravity.exe", "Antigravity", Rect(0, 0, 1200, 900), True, False, False
    )
    snap = store.create("hwnd:101", Rect(0, 0, 800, 600), antigravity_fg, [], target_win=bg_win)

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: antigravity_fg)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: bg_win if hwnd == 101 else None)
    monkeypatch.setattr("agyuse.executor.background_click_postmessage", lambda hwnd, x, y, button="left": True)

    res, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        allow_focus_change=False,
    )
    assert res["ok"] is True
    assert res["mode"] == "bg_msg"
    assert len(hud.shown) == 1
    assert "notepad.exe" in hud.shown[0]


def test_background_unauthorized_target_still_blocked(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(auto_focus_target=True), path=cfg_path)
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    store = ObservationStore(max_entries=5, default_ttl_sec=30.0)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    host_win = WindowInfo(
        303, 30, "antigravity.exe", "Antigravity", Rect(0, 0, 1200, 900), False, False, False
    )
    other_fg = WindowInfo(101, 10, "notepad.exe", "Note", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("hwnd:303", Rect(0, 0, 1200, 900), other_fg, [], target_win=host_win)

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: other_fg)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: host_win if hwnd == 303 else None)

    res, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
    )
    assert res["ok"] is False
    assert "宿主保护" in res["error"]


def test_observe_compact_reduces_payload_over_75_percent(monkeypatch, tmp_path):
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    observer = Observer(store=store, failsafe=failsafe)

    fg = WindowInfo(101, 10, "eclipse.exe", "Java Labs 456", Rect(0, 0, 2560, 1600), True, False, False)
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 144, 144)
    fake_nodes = [
        UiaNode(
            ref_id=f"e{i}",
            role="Button" if i % 2 else "MenuItem",
            name=f"Action Button {i}",
            automation_id="",
            bbox=[10.0 * i, 20.0, 10.0 * i + 40.0, 50.0],
            center=[10.0 * i + 20.0, 35.0],
            physical_rect=Rect(10 * i, 20, 10 * i + 40, 50),
            enabled=True,
            focused=(i == 1),
            readonly=False,
            is_password=False,
            value="",
        )
        for i in range(1, 33)
    ]

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda t: (fg.rect, fg.hwnd, mon, fg))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: fg)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **kw: (fake_nodes, False))

    compact_payload, shot_compact = observer.observe(target="active_window", compact=True)
    full_payload, shot_full = observer.observe(target="active_window", compact=False)

    assert shot_compact is None
    assert shot_full is None
    compact_bytes = len(json.dumps(compact_payload, ensure_ascii=False).encode("utf-8"))
    full_bytes = len(json.dumps(full_payload, ensure_ascii=False).encode("utf-8"))
    reduction = 1.0 - (compact_bytes / full_bytes)
    assert reduction >= 0.75, f"Expected >=75% reduction, got {reduction:.1%} ({compact_bytes} vs {full_bytes})"


def test_crop_box_mapping_and_hd_cropped_capture(monkeypatch, tmp_path):
    import io

    from PIL import Image

    from agyuse.observer import _capture_jpeg, _resolve_crop_rect

    target_rect = Rect(100, 200, 1100, 1000)  # 1000x800
    crop_rect = _resolve_crop_rect(target_rect, [250, 250, 750, 750])
    assert crop_rect == Rect(350, 400, 850, 800)  # 500x400

    # Mock PrintWindow returning a native 1000x800 image and verify crop_box yields 500x400
    native_img = Image.new("RGB", (1000, 800), (40, 120, 200))
    buf = io.BytesIO()
    native_img.save(buf, format="JPEG", quality=90)
    native_bytes = buf.getvalue()
    native_img.close()
    buf.close()

    monkeypatch.setattr(
        "agyuse.observer.capture_window_printwindow",
        lambda hwnd, max_dim=960, quality=72: (native_bytes, [1000, 800]),
    )
    jpeg_bytes, size = _capture_jpeg(
        rect=target_rect,
        max_dim=960,
        nodes=[],
        annotate_uia=False,
        target_hwnd=12345,
        crop_box=[250, 250, 750, 750],
    )
    assert size == [500, 400]
    assert len(jpeg_bytes) > 100


def test_release_hud_policy_and_executor_error_releases_hud(monkeypatch, tmp_path):
    from agyuse import server

    called = {"released": 0}

    class _MockHUD:
        def show(self, text=""):
            pass

        def hide(self):
            called["released"] += 1

        def release(self):
            called["released"] += 1

        def is_visible(self):
            return False

    mock_hud = _MockHUD()
    monkeypatch.setattr(server, "_hud", mock_hud)
    out = json.loads(server.computer_policy(op="release_hud"))
    assert out["ok"] is True
    assert out["op"] == "release_hud"
    assert out["hud_visible"] is False
    assert called["released"] == 1

    # Verify executor releases HUD on blocked action
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(auto_focus_target=True), path=cfg_path)
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=failsafe, hud=mock_hud
    )

    host_win = WindowInfo(303, 30, "antigravity.exe", "Antigravity", Rect(0, 0, 1200, 900), True, False, False)
    snap = store.create("hwnd:303", Rect(0, 0, 1200, 900), host_win, [], target_win=host_win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: host_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: host_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: host_win)

    res, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
    )
    assert res["ok"] is False
    assert res["safety_decision"] == "blocked"
    assert called["released"] == 2


def test_v04_atomic_type_mobile_gestures_and_safety_decision(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(confirm_mode="strict", auto_approve_confirm_tier=False, visual_indicator=False),
        path=cfg_path,
    )
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    # 1. Test safety_decision = require_confirmation in strict mode + safety_acknowledgement
    pwsh_win = WindowInfo(501, 50, "pwsh.exe", "PowerShell", Rect(0, 0, 1000, 800), True, False, False)
    snap_pwsh = store.create("hwnd:501", Rect(0, 0, 1000, 800), pwsh_win, [], target_win=pwsh_win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: pwsh_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: pwsh_win if hwnd == 501 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: pwsh_win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *a, **kw: None)

    res_req, _ = executor.execute_action(
        observation_id=snap_pwsh.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
    )
    assert res_req["ok"] is False
    assert res_req["safety_decision"] == "require_confirmation"

    res_ack, _ = executor.execute_action(
        observation_id=snap_pwsh.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        safety_acknowledgement=True,
    )
    assert res_ack["ok"] is True

    # 2. Test safety_acknowledgement NEVER bypasses blocked (e.g. consent.exe)
    uac_win = WindowInfo(502, 51, "consent.exe", "UAC", Rect(0, 0, 1000, 800), True, False, True)
    snap_uac = store.create("hwnd:502", Rect(0, 0, 1000, 800), uac_win, [], target_win=uac_win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: uac_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: uac_win if hwnd == 502 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: uac_win)
    res_uac, _ = executor.execute_action(
        observation_id=snap_uac.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        safety_acknowledgement=True,
    )
    assert res_uac["ok"] is False
    assert res_uac["safety_decision"] == "blocked"

    # 3. Test atomic type_text_at, long_press_at, swipe (direction), scroll (direction), go_back
    note_win = WindowInfo(503, 52, "notepad.exe", "Note", Rect(0, 0, 1000, 800), True, False, False)
    snap_note = store.create("hwnd:503", Rect(0, 0, 1000, 800), note_win, [], target_win=note_win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: note_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: note_win if hwnd == 503 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: note_win)

    events = []
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **kw: events.append(("click", x, y)))
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda keys, **kw: events.append(("hotkey", list(keys))))
    monkeypatch.setattr("agyuse.executor.type_text", lambda **kw: (events.append(("type", kw["text"])), "unicode")[1])
    monkeypatch.setattr("agyuse.executor.long_press_physical", lambda x, y, duration_ms=650: events.append(("long_press", x, y, duration_ms)))
    monkeypatch.setattr("agyuse.executor.swipe_physical", lambda sx, sy, ex, ey, duration_ms=280, **kw: events.append(("swipe", sx, sy, ex, ey, duration_ms)))
    monkeypatch.setattr("agyuse.executor.scroll_physical", lambda x, y, dy=0, dx=0: events.append(("scroll", x, y, dy, dx)))

    r_type, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="type_text_at", x=500, y=500, text="hello", clear_before_typing=True, press_enter=True),
        safety_acknowledgement=True,
    )
    assert r_type["ok"] is True
    assert ("hotkey", ["ctrl", "a"]) in events
    assert ("hotkey", ["backspace"]) in events
    assert ("type", "hello") in events
    assert ("hotkey", ["enter"]) in events

    r_lp, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="long_press_at", x=200, y=300, duration_ms=800),
        safety_acknowledgement=True,
    )
    assert r_lp["ok"] is True
    assert ("long_press", 200, 240, 800) in events

    r_sw, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="swipe", x=500, y=700, direction="up", magnitude=400, duration_ms=300),
        safety_acknowledgement=True,
    )
    assert r_sw["ok"] is True
    assert any(e[0] == "swipe" and e[4] < e[2] and e[5] == 300 for e in events)

    r_sc, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="scroll", x=500, y=500, direction="left", magnitude=400),
        safety_acknowledgement=True,
    )
    assert r_sc["ok"] is True
    assert any(e[0] == "scroll" and e[3] == 0 and e[4] == -4 for e in events)

    r_bk, _ = executor.execute_action(
        snap_note.observation_id,
        ActionRequest(action="go_back"),
        safety_acknowledgement=True,
    )
    assert r_bk["ok"] is True
    assert ("hotkey", ["alt", "left"]) in events


def test_v05_incremental_uia_diff_and_compact_batch_receipt(monkeypatch, tmp_path):
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    observer = Observer(store=store, failsafe=failsafe)

    fg = WindowInfo(701, 70, "eclipse.exe", "Java Labs", Rect(0, 0, 2560, 1600), True, False, False)
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 144, 144)

    def _make_nodes(focused_idx: int = 1, extra: bool = False) -> list[UiaNode]:
        items = [
            UiaNode(
                ref_id=f"e{i}",
                role="Button" if i % 2 else "MenuItem",
                name=f"Action {i}",
                automation_id="",
                bbox=[10.0 * i, 20.0, 10.0 * i + 40.0, 50.0],
                center=[10.0 * i + 20.0, 35.0],
                physical_rect=Rect(10 * i, 20, 10 * i + 40, 50),
                enabled=True,
                focused=(i == focused_idx),
                readonly=False,
                is_password=False,
                value="",
            )
            for i in range(1, 33)
        ]
        if extra:
            items.append(
                UiaNode(
                    ref_id="e33",
                    role="Button",
                    name="Run",
                    automation_id="",
                    bbox=[800.0, 100.0, 860.0, 130.0],
                    center=[830.0, 115.0],
                    physical_rect=Rect(800, 100, 860, 130),
                    enabled=True,
                    focused=False,
                    readonly=False,
                    is_password=False,
                    value="",
                )
            )
        return items

    state = {"nodes": _make_nodes(1, False)}
    monkeypatch.setattr("agyuse.observer._resolve_target", lambda t: (fg.rect, fg.hwnd, mon, fg))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: fg)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **kw: (state["nodes"], False))

    # Round 1: full compact UIA
    p1, _ = observer.observe(target="hwnd:701", compact=True, diff=True)
    assert "uia" in p1 and "uia_diff" not in p1
    b1 = len(json.dumps(p1, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    # Round 2: unchanged -> ultra-short uia_diff
    p2, _ = observer.observe(target="hwnd:701", compact=True, diff=True)
    assert p2.get("uia_diff") == "unchanged (32 nodes)"
    assert "uia" not in p2
    b2 = len(json.dumps(p2, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert b2 < b1 * 0.15

    # Round 3: 1 focus change + 1 added node -> concise +/~ diff（模拟 WinEvent 脏事件失效热缓存）
    state["nodes"] = _make_nodes(2, True)
    observer._hot_cache.invalidate(701)
    p3, _ = observer.observe(target="hwnd:701", compact=True, diff=True)
    assert "uia_diff" in p3
    assert "+ e33 Button" in p3["uia_diff"]
    assert "~ e2 MenuItem" in p3["uia_diff"]
    b3 = len(json.dumps(p3, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    assert b3 < b1 * 0.30

    # Round 4 & 5: unchanged again -> cumulative 5-round savings >= 70% vs non-diff compact
    p4, _ = observer.observe(target="hwnd:701", compact=True, diff=True)
    p5, _ = observer.observe(target="hwnd:701", compact=True, diff=True)
    b4 = len(json.dumps(p4, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    b5 = len(json.dumps(p5, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    total_diff = b1 + b2 + b3 + b4 + b5
    total_nodiff = b1 * 5
    assert (1.0 - total_diff / total_nodiff) >= 0.70

    # Compact batch receipt < 120 chars and fast execution
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(visual_indicator=False), path=cfg_path)
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    note_win = WindowInfo(702, 71, "notepad.exe", "Note", Rect(0, 0, 1000, 800), True, False, False)
    snap = store.create("hwnd:702", Rect(0, 0, 1000, 800), note_win, [], target_win=note_win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: note_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: note_win if hwnd == 702 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: note_win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *a, **kw: None)
    monkeypatch.setattr("agyuse.executor.type_text", lambda **kw: "unicode")
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda *a, **kw: None)

    t0 = time.monotonic()
    batch_res, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="click", x=500, y=500),
            ActionRequest(action="type", text="fast"),
            ActionRequest(action="key", keys=["enter"]),
        ],
        observe_after=False,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    receipt_json = json.dumps(batch_res, ensure_ascii=False, separators=(",", ":"))
    assert batch_res["ok"] is True
    assert batch_res["done"] == 3
    assert len(receipt_json) < 120
    assert elapsed_ms < 80.0


def test_agent_cursor_overlay_wired_in_executor_and_server(monkeypatch, tmp_path):
    from agyuse import server

    shown = []
    hidden = {"n": 0}
    monkeypatch.setattr(
        "agyuse.executor.show_agent_cursor",
        lambda px, py, action_label="", duration_ms=900, **kw: shown.append(
            (px, py, action_label, bool(kw.get("pulse", False)))
        ),
    )
    monkeypatch.setattr(
        "agyuse.executor.hide_agent_cursor",
        lambda: hidden.__setitem__("n", hidden["n"] + 1),
    )
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *a, **kw: None)
    monkeypatch.setattr("agyuse.executor.move_physical", lambda *a, **kw: None)
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    class _MockCursor:
        def __init__(self):
            self.released = 0

        def release(self):
            self.released += 1
            hidden["n"] += 1

        def is_visible(self):
            return False

    mock_cursor = _MockCursor()
    monkeypatch.setattr(server, "_cursor_overlay", mock_cursor)

    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(visual_indicator=True), path=cfg_path)
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    win = WindowInfo(801, 80, "notepad.exe", "Note", Rect(0, 0, 1000, 800), True, False, False)
    snap = store.create("hwnd:801", Rect(0, 0, 1000, 800), win, [], target_win=win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: win if hwnd == 801 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: win)

    r1, _ = executor.execute_action(snap.observation_id, ActionRequest(action="move", x=200, y=250))
    r2, _ = executor.execute_action(snap.observation_id, ActionRequest(action="click", x=500, y=500))
    assert r1["ok"] is True and r2["ok"] is True
    assert (200, 200, "移动", False) in shown
    assert (500, 400, "点击", True) in shown

    out = json.loads(server.computer_policy(op="release_hud"))
    assert out["ok"] is True
    assert out["cursor_visible"] is False
    assert mock_cursor.released == 1
    assert hidden["n"] >= 1


def test_observer_suspend_overlays_when_capture_exclusion_fails(monkeypatch):
    from agyuse.observer import _suspend_overlays_if_needed

    events = []

    class _OverlayStub:
        def __init__(self, name: str, excluded: bool):
            self._name = name
            self._excluded = excluded

        def is_capture_excluded(self):
            return self._excluded

        def suspend_for_capture(self):
            events.append((self._name, "suspend"))

        def resume_after_capture(self):
            events.append((self._name, "resume"))

    # 1. WDA_EXCLUDEFROMCAPTURE 生效时，不触发临时挂起
    hud_ok = _OverlayStub("hud", True)
    cur_ok = _OverlayStub("cursor", True)
    with _suspend_overlays_if_needed(hud_ok, cur_ok):
        events.append(("capture", "ok"))
    assert events == [("capture", "ok")]

    # 2. WDA_EXCLUDEFROMCAPTURE 失败时，截屏前挂起、截屏后（含异常场景）必恢复
    events.clear()
    hud_fail = _OverlayStub("hud", False)
    cur_fail = _OverlayStub("cursor", False)
    try:
        with _suspend_overlays_if_needed(hud_fail, cur_fail):
            events.append(("capture", "boom"))
            raise RuntimeError("capture failed")
    except RuntimeError:
        pass
    assert events == [
        ("hud", "suspend"),
        ("cursor", "suspend"),
        ("capture", "boom"),
        ("cursor", "resume"),
        ("hud", "resume"),
    ]


def test_executor_phase_a_cursor_and_hud_full_action_wiring(monkeypatch, tmp_path):
    class _SpyHUD:
        def __init__(self):
            self.shown = []

        def show(self, text="", monitor=None):
            self.shown.append((text, monitor))

        def hide(self):
            pass

    class _SpyCursor:
        def __init__(self):
            self.moves = []
            self.immediates = []

        def move_to(self, px, py, action_label="", **kw):
            self.moves.append((px, py, action_label, kw.get("action_kind"), kw.get("pulse"), kw.get("smooth")))

        def move_immediate(self, px, py, action_label="", **kw):
            self.immediates.append((px, py, action_label, kw.get("action_kind")))

        def hide(self):
            pass

    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(visual_indicator=True, ambient_hud=True, failsafe_hotkey="ctrl+alt+esc"),
        path=cfg_path,
    )
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    hud = _SpyHUD()
    cursor = _SpyCursor()
    store = ObservationStore()
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe, hud=hud, cursor_overlay=cursor)
    executor = ActionExecutor(
        store=store, observer=observer, policy=policy, failsafe=failsafe, hud=hud, cursor_overlay=cursor
    )

    pwd_node = UiaNode(
        ref_id="e_pwd",
        role="Edit",
        name="Password",
        automation_id="pwd",
        bbox=[100.0, 100.0, 300.0, 140.0],
        center=[200.0, 120.0],
        physical_rect=Rect(100, 80, 300, 112),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=True,
        value="[REDACTED_PASSWORD]",
    )
    win = WindowInfo(901, 90, "notepad.exe", "Note", Rect(0, 0, 1000, 800), True, False, False)
    snap = store.create("hwnd:901", Rect(0, 0, 1000, 800), win, [pwd_node], target_win=win)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda hwnd: win if hwnd == 901 else None)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda x, y: win)
    monkeypatch.setattr("agyuse.executor.scroll_physical", lambda *a, **kw: None)
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda *a, **kw: None)
    monkeypatch.setattr("agyuse.executor.type_text", lambda **kw: "unicode")

    def _fake_drag(sx, sy, ex, ey, duration_ms=180, on_step=None):
        if on_step:
            on_step((sx + ex) // 2, (sy + ey) // 2)
            on_step(ex, ey)

    def _fake_swipe(sx, sy, ex, ey, duration_ms=280, on_step=None):
        if on_step:
            on_step(ex, ey)

    monkeypatch.setattr("agyuse.executor.drag_physical", _fake_drag)
    monkeypatch.setattr("agyuse.executor.swipe_physical", _fake_swipe)

    # 1. drag & swipe 触发 on_step 实时跟随
    r_drag, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="drag", x=100, y=100, to_x=500, to_y=500)
    )
    assert r_drag["ok"] is True
    assert any(im[0] == 300 and im[1] == 240 and im[3] == "drag" for im in cursor.immediates)
    assert any(im[0] == 500 and im[1] == 400 and im[3] == "drag" for im in cursor.immediates)

    before_swipe = len(cursor.immediates)
    r_swipe, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="swipe", x=500, y=700, direction="up", magnitude=300)
    )
    assert r_swipe["ok"] is True
    assert len(cursor.immediates) > before_swipe

    # 2. scroll 方向文案
    r_sc, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="scroll", x=500, y=500, direction="down", magnitude=200)
    )
    assert r_sc["ok"] is True
    assert any(m[2] == "向下滚动" and m[3] == "scroll" for m in cursor.moves)

    # 3. key & hotkey 微标签
    r_key, _ = executor.execute_action(snap.observation_id, ActionRequest(action="key", keys=["enter"]))
    r_hk, _ = executor.execute_action(snap.observation_id, ActionRequest(action="hotkey", keys=["ctrl", "s"]))
    assert r_key["ok"] is True and r_hk["ok"] is True
    assert any("Enter" in m[2] and m[3] == "key" for m in cursor.moves)
    assert any("Ctrl+S" in m[2] and m[3] == "hotkey" for m in cursor.moves)

    # 4. 密码框脱敏（绝不泄露明文密码）
    r_pwd, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="type", ref_id="e_pwd", text="SuperSecret123")
    )
    assert r_pwd["ok"] is True
    assert any(m[2] == "输入密码" and m[3] == "type" for m in cursor.moves)
    assert not any("SuperSecret123" in m[2] for m in cursor.moves)

    # 5. 动态 HUD 急停热键文案（ctrl+alt+esc -> none）
    assert any("Ctrl+Alt+Esc" in text for text, _ in hud.shown)
    save_policy_config(
        PolicyConfig(visual_indicator=True, ambient_hud=True, failsafe_hotkey="none"),
        path=cfg_path,
    )
    hud.shown.clear()
    executor.execute_action(snap.observation_id, ActionRequest(action="key", keys=["enter"]))
    assert hud.shown and "Esc" not in hud.shown[-1][0]
