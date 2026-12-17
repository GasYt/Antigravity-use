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
    import pytest
    from types import SimpleNamespace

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
