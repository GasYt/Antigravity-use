"""中文 IME 三级降级输入、UTF-16 代理对编码与剪贴板恢复 Mock 测试。"""

from agyuse import input_win32
from agyuse.dpi import Rect
from agyuse.uia import UiaNode


def test_send_unicode_text_handles_chinese_and_emoji(monkeypatch):
    captured = []
    monkeypatch.setattr(input_win32, "_send_inputs", lambda evs: captured.extend(evs) or len(evs))

    text = "中文测试✅"
    input_win32.send_unicode_text(text)

    # 每个 UTF-16 code unit 产生 down + up 两个事件
    expected_units = len(text.encode("utf-16-le")) // 2
    assert len(captured) == expected_units * 2
    assert all(ev.ki.dwFlags & input_win32.KEYEVENTF_UNICODE for ev in captured)


def test_type_text_auto_fallback_chain(monkeypatch):
    calls = []
    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: False)
    monkeypatch.setattr(input_win32, "try_uia_set_value", lambda *_a, **_k: calls.append("uia") or False)
    monkeypatch.setattr(input_win32, "send_unicode_text", lambda _t: calls.append("unicode"))
    monkeypatch.setattr(input_win32, "paste_text_with_restore", lambda _t: calls.append("paste") or True)

    node = UiaNode(
        ref_id="e1",
        role="Edit",
        name="Input",
        automation_id="edit1",
        bbox=[0, 0, 100, 50],
        center=[50, 25],
        physical_rect=Rect(0, 0, 100, 50),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="",
    )

    used = input_win32.type_text("你好世界", method="auto", target_hwnd=1, ref_node=node)
    assert used == "unicode"
    assert calls == ["uia", "unicode"]

    calls.clear()
    used_long = input_win32.type_text("长文本" * 120, method="auto", target_hwnd=1, ref_node=None)
    assert used_long == "paste"
    assert calls == ["paste"]


def test_paste_text_restores_clipboard(monkeypatch):
    state = {"clip": "ORIGINAL_CLIPBOARD"}
    monkeypatch.setattr(input_win32, "_get_clipboard_text", lambda: state["clip"])
    monkeypatch.setattr(
        input_win32, "_set_clipboard_text", lambda v: state.__setitem__("clip", v) or True
    )
    monkeypatch.setattr(input_win32, "release_all_inputs", lambda: None)
    monkeypatch.setattr(input_win32, "send_hotkey", lambda _keys: None)

    assert input_win32.paste_text_with_restore("TEMP_INJECT") is True
    assert state["clip"] == "ORIGINAL_CLIPBOARD"


def test_open_clipboard_with_retry_recovers_after_transient_busy(monkeypatch):
    attempts = {"n": 0}

    class _FakeUser32:
        @staticmethod
        def OpenClipboard(_hwnd):
            attempts["n"] += 1
            return 1 if attempts["n"] >= 3 else 0

    monkeypatch.setattr(input_win32.ctypes.windll, "user32", _FakeUser32())
    assert input_win32._open_clipboard_with_retry(retries=5, delay_sec=0.001) is True
    assert attempts["n"] == 3


def test_long_text_skips_clipboard_when_non_text_present(monkeypatch):
    calls = []
    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: True)
    monkeypatch.setattr(input_win32, "send_unicode_text", lambda _t: calls.append("unicode"))
    monkeypatch.setattr(input_win32, "paste_text_with_restore", lambda _t: calls.append("paste") or True)

    used = input_win32.type_text("A" * 400, method="auto")
    assert used == "unicode"
    assert calls == ["unicode"]


def test_clipboard_has_non_text_data_detects_mixed_unicode_and_html_or_dib(monkeypatch):
    from types import SimpleNamespace

    # 同时含 CF_UNICODETEXT 与 HTML Format / CF_DIB 时必须返回 True（保护不覆盖）
    html_fmt = 49300
    fake_user32 = SimpleNamespace(
        RegisterClipboardFormatW=lambda name: html_fmt if name == "HTML Format" else 0,
        IsClipboardFormatAvailable=lambda fmt: 1 if fmt in (13, html_fmt) else 0,
    )
    monkeypatch.setattr(input_win32.ctypes.windll, "user32", fake_user32)
    assert input_win32._clipboard_has_non_text_data() is True

    fake_user32_dib = SimpleNamespace(
        RegisterClipboardFormatW=lambda _name: 0,
        IsClipboardFormatAvailable=lambda fmt: 1 if fmt in (13, 8) else 0,  # 8 = CF_DIB
    )
    monkeypatch.setattr(input_win32.ctypes.windll, "user32", fake_user32_dib)
    assert input_win32._clipboard_has_non_text_data() is True


def test_send_inputs_short_write_raises_runtime_error(monkeypatch):
    from types import SimpleNamespace

    import pytest

    fake_user32 = SimpleNamespace(SendInput=lambda n, arr, sz: 0)
    monkeypatch.setattr(input_win32.ctypes.windll, "user32", fake_user32)
    ev = input_win32.INPUT()
    ev.type = input_win32.INPUT_KEYBOARD
    with pytest.raises(RuntimeError, match="SendInput"):
        input_win32._send_inputs([ev])


def test_resolve_vk_with_modifiers_extracts_shift_and_basic_keys(monkeypatch):
    from types import SimpleNamespace

    # 模拟 VkKeyScanW('!') 返回高字节 1 (Shift) + 低字节 0x31 ('1')
    fake_user32 = SimpleNamespace(VkKeyScanW=lambda ch: (1 << 8) | 0x31 if ch == "!" else -1)
    monkeypatch.setattr(input_win32.ctypes.windll, "user32", fake_user32)

    vk, mods = input_win32.resolve_vk_with_modifiers("!")
    assert vk == 0x31
    assert 0x10 in mods  # VK_SHIFT

    vk_enter, mods_enter = input_win32.resolve_vk_with_modifiers("enter")
    assert vk_enter == 0x0D and mods_enter == []


def test_type_text_auto_skips_uia_when_node_has_value_and_no_clear(monkeypatch):
    calls = []
    received_clear = []
    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: False)
    monkeypatch.setattr(
        input_win32,
        "try_uia_set_value",
        lambda _h, _n, _t, clear_before_typing=False: (
            calls.append("uia"),
            received_clear.append(clear_before_typing),
            True,
        )[2],
    )
    monkeypatch.setattr(input_win32, "send_unicode_text", lambda _t: calls.append("unicode"))

    node = UiaNode(
        ref_id="e1",
        role="Edit",
        name="Input",
        automation_id="edit1",
        bbox=[0, 0, 100, 50],
        center=[50, 25],
        physical_rect=Rect(0, 0, 100, 50),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="已有内容",
    )

    # clear_before_typing=False 时必须跳过 UIA SetValue，防止误覆盖旧文本
    used_append = input_win32.type_text(
        "追加内容",
        method="auto",
        target_hwnd=1,
        ref_node=node,
        clear_before_typing=False,
    )
    assert used_append == "unicode"
    assert calls == ["unicode"]

    # clear_before_typing=True 时允许走 UIA SetValue 并透传参数
    calls.clear()
    used_replace = input_win32.type_text(
        "新内容",
        method="auto",
        target_hwnd=1,
        ref_node=node,
        clear_before_typing=True,
    )
    assert used_replace == "uia"
    assert calls == ["uia"]
    assert received_clear == [True]


def test_type_text_uia_respects_clear_before_typing(monkeypatch):
    import pytest

    seen = []

    def _fake_try(_h, _n, _t, clear_before_typing=False):
        seen.append(clear_before_typing)
        return clear_before_typing

    monkeypatch.setattr(input_win32, "try_uia_set_value", _fake_try)
    node = UiaNode(
        ref_id="e1",
        role="Edit",
        name="Input",
        automation_id="edit1",
        bbox=[0, 0, 100, 50],
        center=[50, 25],
        physical_rect=Rect(0, 0, 100, 50),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="旧文本",
    )

    with pytest.raises(RuntimeError, match="UIA ValuePattern"):
        input_win32.type_text("新文本", method="uia", target_hwnd=1, ref_node=node)
    assert input_win32.type_text(
        "新文本",
        method="uia",
        target_hwnd=1,
        ref_node=node,
        clear_before_typing=True,
    ) == "uia"
    assert seen == [False, True]


def test_failsafe_sleep_unless_tripped(tmp_path):
    import threading
    import time

    from agyuse.failsafe import FailsafeMonitor

    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    assert fs.sleep_unless_tripped(0.02) is True

    t0 = time.monotonic()
    timer = threading.Timer(0.05, lambda: fs.trip("esc"))
    timer.start()
    try:
        assert fs.sleep_unless_tripped(3.0) is False
    finally:
        timer.cancel()
    assert (time.monotonic() - t0) < 0.8
    assert fs.sleep_unless_tripped(0.5) is False


def test_long_press_drag_swipe_abort_on_failsafe_and_release_button(monkeypatch, tmp_path):
    import threading
    import time

    import pytest

    from agyuse.failsafe import FailsafeMonitor

    mouse_flags = []
    monkeypatch.setattr(input_win32, "move_physical", lambda _x, _y: None)
    monkeypatch.setattr(
        input_win32,
        "_send_inputs",
        lambda evs: mouse_flags.extend(ev.mi.dwFlags for ev in evs) or len(evs),
    )

    # 1. long_press 在 3000ms 中途被急停立即中止并释放左键
    fs_lp = FailsafeMonitor(lock_path=tmp_path / "fs_lp.lock")
    timer = threading.Timer(0.06, lambda: fs_lp.trip("esc"))
    timer.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="Failsafe"):
            input_win32.long_press_physical(100, 100, duration_ms=3000, failsafe=fs_lp)
    finally:
        timer.cancel()
    assert (time.monotonic() - t0) < 1.0
    assert input_win32.MOUSEEVENTF_LEFTDOWN in mouse_flags
    assert input_win32.MOUSEEVENTF_LEFTUP in mouse_flags

    # 2. drag 在中途触发急停立即中止并释放左键
    mouse_flags.clear()
    fs_drag = FailsafeMonitor(lock_path=tmp_path / "fs_drag.lock")
    step_count = {"n": 0}

    def _trip_on_second_step(_x, _y):
        step_count["n"] += 1
        if step_count["n"] == 2:
            fs_drag.trip("esc")

    with pytest.raises(RuntimeError, match="Failsafe"):
        input_win32.drag_physical(
            0, 0, 200, 200, steps=10, on_step=_trip_on_second_step, failsafe=fs_drag
        )
    assert step_count["n"] == 2
    assert mouse_flags[-1] == input_win32.MOUSEEVENTF_LEFTUP

    # 3. swipe 在 2500ms 中途被急停立即中止并释放左键
    mouse_flags.clear()
    fs_swipe = FailsafeMonitor(lock_path=tmp_path / "fs_swipe.lock")
    swipe_steps = {"n": 0}

    def _trip_swipe(_x, _y):
        swipe_steps["n"] += 1
        if swipe_steps["n"] == 1:
            fs_swipe.trip("esc")

    t1 = time.monotonic()
    with pytest.raises(RuntimeError, match="Failsafe"):
        input_win32.swipe_physical(
            0, 0, 200, 200, duration_ms=2500, steps=20, on_step=_trip_swipe, failsafe=fs_swipe
        )
    assert (time.monotonic() - t1) < 1.0
    assert swipe_steps["n"] == 1
    assert mouse_flags[-1] == input_win32.MOUSEEVENTF_LEFTUP


def test_executor_wait_aborts_on_failsafe_and_serializes_actions(monkeypatch, tmp_path):
    import threading
    import time
    from types import SimpleNamespace

    from agyuse.executor import ActionExecutor, ActionRequest
    from agyuse.failsafe import FailsafeMonitor
    from agyuse.observer import ObservationStore
    from agyuse.policy import WindowInfo

    store = ObservationStore()
    win = WindowInfo(101, 10, "notepad.exe", "Note", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("hwnd:101", Rect(0, 0, 800, 600), win, [], target_win=win)

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)

    # 使用不包含 requires_confirmation 方法的极简 mock policy，同时验证死分支清理后的兼容性
    minimal_policy = SimpleNamespace(
        config=SimpleNamespace(
            auto_focus_target=True,
            ambient_hud=False,
            visual_indicator=False,
            confirm_mode="strict",
            auto_approve_confirm_tier=False,
            confirm_title_keywords=[],
            failsafe_hotkey="esc",
        ),
        check_write_permission=lambda *_a, **_k: (True, "confirm_required", "allowed"),
        write_audit_log=lambda **_k: None,
        classify_process=lambda *_a, **_k: "allow",
    )
    observer = SimpleNamespace(observe=lambda **_k: ({}, None))
    fs = FailsafeMonitor(lock_path=tmp_path / "exec_fs.lock")
    executor = ActionExecutor(store=store, observer=observer, policy=minimal_policy, failsafe=fs)

    # 1. 验证并发 execute_action 被 RLock 严格串行化
    active = 0
    max_active = 0
    state_lock = threading.Lock()

    def _fake_step(_req, _snap, **_kw):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return {"ok": True, "action": "click", "mode": "fg"}

    monkeypatch.setattr(executor, "_execute_single_step", _fake_step)
    t1 = threading.Thread(
        target=executor.execute_action,
        args=(snap.observation_id, ActionRequest(action="click", x=10, y=10)),
    )
    t2 = threading.Thread(
        target=executor.execute_action,
        args=(snap.observation_id, ActionRequest(action="click", x=20, y=20)),
    )
    t1.start()
    t2.start()
    t1.join(timeout=2.0)
    t2.join(timeout=2.0)
    assert max_active == 1

    # 恢复 _execute_single_step 验证 wait 动作在急停后毫秒级中止，且无 requires_confirmation 的 policy 正常放行
    monkeypatch.undo()
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    executor._check_window_and_audit(win, "click", "computer_act")

    timer = threading.Timer(0.06, lambda: fs.trip("esc"))
    timer.start()
    t0 = time.monotonic()
    try:
        res, _ = executor.execute_action(
            snap.observation_id, ActionRequest(action="wait", wait_ms=5000)
        )
    finally:
        timer.cancel()
    assert (time.monotonic() - t0) < 1.0
    assert res["ok"] is False
    assert res["safety_decision"] == "blocked"
    assert res["tier"] == "failsafe"
