"""v0.8.2 双平台底层后端修复（BUG-06/08/09/10）与三档物理调速（O1）纯 Mock 单元测试。"""

from __future__ import annotations

import ctypes
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agyuse import background_win32 as bg
from agyuse import dpi, input_win32, macos_quartz
from agyuse.dpi import MonitorInfo, Rect
from agyuse.failsafe import FailsafeMonitor

pytestmark = pytest.mark.unit


# ---------------------------------------------------------------------------
# 辅助 Mock 构造器
# ---------------------------------------------------------------------------


def _make_fake_quartz_for_tests(*, down_keycodes: set[int] | None = None) -> SimpleNamespace:
    """构造可追踪事件与按键状态的 Quartz Mock（零系统副作用）。"""
    events: list[tuple[str, tuple]] = []
    pressed = set(down_keycodes or ())

    class FakeEvent:
        def __init__(self, kind: str, *args):
            self.kind = kind
            self.args = args
            self.flags = 0
            self.unicode_str = ""
            self.fields: dict[int, int] = {}

    def _cg_mouse_event(_src, ev_type, pos, btn):
        return FakeEvent("mouse", ev_type, pos, btn)

    def _cg_kb_event(_src, keycode, key_down):
        return FakeEvent("key", keycode, key_down)

    def _cg_set_flags(ev, flags):
        ev.flags = flags

    def _cg_set_field(ev, field_id, val):
        ev.fields[field_id] = val

    def _cg_set_unicode(ev, length, text):
        ev.unicode_str = text
        events.append(("unicode", (length, text)))

    def _cg_post(_tap, ev):
        events.append(("post", (ev.kind, ev.args, ev.flags, ev.unicode_str)))

    return SimpleNamespace(
        _events=events,
        _pressed=pressed,
        kCGHIDEventTap=0,
        kCGMouseButtonLeft=0,
        kCGMouseButtonRight=1,
        kCGMouseButtonCenter=2,
        kCGEventLeftMouseDown=1,
        kCGEventLeftMouseUp=2,
        kCGEventRightMouseDown=3,
        kCGEventRightMouseUp=4,
        kCGEventMouseMoved=5,
        kCGEventLeftMouseDragged=6,
        kCGEventRightMouseDragged=7,
        kCGEventOtherMouseDown=25,
        kCGEventOtherMouseUp=26,
        kCGEventOtherMouseDragged=27,
        kCGMouseEventClickState=1,
        kCGEventFlagMaskCommand=0x00100000,
        kCGEventFlagMaskControl=0x00040000,
        kCGEventFlagMaskAlternate=0x00080000,
        kCGEventFlagMaskShift=0x00020000,
        kCGEventSourceStateHIDSystemState=1,
        CGEventCreateMouseEvent=_cg_mouse_event,
        CGEventCreateKeyboardEvent=_cg_kb_event,
        CGEventSetFlags=_cg_set_flags,
        CGEventSetIntegerValueField=_cg_set_field,
        CGEventKeyboardSetUnicodeString=_cg_set_unicode,
        CGEventPost=_cg_post,
        CGEventSourceKeyState=lambda _state, kc: kc in pressed,
    )


def _make_win32_user32_mock(
    *,
    class_map: dict[int, str] | None = None,
    children_map: dict[int, list[int]] | None = None,
    hung: bool = False,
) -> MagicMock:
    """构造用于 background_key 测试的 user32 Mock。"""
    cmap = dict(class_map or {})
    ch_map = dict(children_map or {})

    user32 = MagicMock()
    user32.IsWindow.return_value = 1
    user32.IsWindowVisible.return_value = 1
    user32.IsHungAppWindow.return_value = 1 if hung else 0
    user32.MapVirtualKeyW.return_value = 0x1C
    user32.PostMessageW.return_value = 1

    def _get_class_name(hwnd, buf, _max_len):
        name = cmap.get(int(hwnd), "")
        buf.value = name
        return len(name)

    def _enum_children(hwnd, cb, lparam):
        for child in ch_map.get(int(hwnd), []):
            if not cb(child, lparam):
                break
        return 1

    user32.GetClassNameW.side_effect = _get_class_name
    user32.EnumChildWindows.side_effect = _enum_children
    return user32


# ---------------------------------------------------------------------------
# 1. BUG-06：background_win32.background_key 现代/挂起窗口拦截与子编辑控件下钻
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "modern_cls",
    [
        "Chrome_WidgetWin_1",
        "Chrome_RenderWidgetHostHWND",
        "ApplicationFrameWindow",
        "Windows.UI.Core.CoreWindow",
        "HwndWrapper[MyWpfApp.exe;;1234]",
    ],
)
def test_bug06_background_key_blocks_modern_non_postmessage_windows(modern_cls: str) -> None:
    """BUG-06：Chromium/Electron/UWP/WPF 现代窗口调用 background_key 必须返回 False 且不投递消息。"""
    user32 = _make_win32_user32_mock(class_map={1001: modern_cls})
    with patch("ctypes.windll", SimpleNamespace(user32=user32), create=True):
        assert bg.background_key(1001, 0x0D) is False
        assert bg.background_key(1001, 0xA6) is False
    user32.PostMessageW.assert_not_called()


def test_bug06_background_key_blocks_hung_window() -> None:
    """BUG-06：目标窗口已挂起（IsHungAppWindow != 0）时必须拒绝后台按键返回 False。"""
    user32 = _make_win32_user32_mock(class_map={1001: "Notepad"}, hung=True)
    with patch("ctypes.windll", SimpleNamespace(user32=user32), create=True):
        assert bg.background_key(1001, 0x0D) is False
    user32.PostMessageW.assert_not_called()


def test_bug06_background_key_resolves_classic_edit_child_and_keeps_nav_keys_on_parent() -> None:
    """BUG-06：经典容器窗口常规键优先下钻可编辑子控件，浏览器导航键 (0xA6/0xA7) 保持投递父窗口。"""
    user32 = _make_win32_user32_mock(
        class_map={1000: "Notepad", 1001: "Static", 1002: "Edit"},
        children_map={1000: [1001, 1002]},
    )
    with patch("ctypes.windll", SimpleNamespace(user32=user32), create=True):
        assert bg.background_key(1000, 0x0D) is True
        assert bg.background_key(1000, 0xA6) is True
        assert bg.background_key(1000, 0xA7) is True

    calls = [c.args for c in user32.PostMessageW.call_args_list]
    assert (1002, bg.WM_KEYDOWN, 0x0D) == calls[0][:3]
    assert (1002, bg.WM_KEYUP, 0x0D) == calls[1][:3]
    assert (1000, bg.WM_KEYDOWN, 0xA6) == calls[2][:3]
    assert (1000, bg.WM_KEYUP, 0xA6) == calls[3][:3]
    assert (1000, bg.WM_KEYDOWN, 0xA7) == calls[4][:3]
    assert (1000, bg.WM_KEYUP, 0xA7) == calls[5][:3]


def test_bug06_background_key_tolerates_minimal_mock_without_enum_child_windows() -> None:
    """BUG-06：在精简 Mock 未定义 EnumChildWindows 时，经典窗口仍应安全投递到自身句柄。"""
    minimal_user32 = SimpleNamespace(
        IsWindow=lambda _h: 1,
        IsHungAppWindow=lambda _h: 0,
        GetClassNameW=lambda _h, _b, _n: 0,
        MapVirtualKeyW=lambda _vk, _m: 0x1C,
        PostMessageW=MagicMock(return_value=1),
    )
    with patch("ctypes.windll", SimpleNamespace(user32=minimal_user32), create=True):
        assert bg.background_key(1000, 0x0D) is True
    assert minimal_user32.PostMessageW.call_count == 2


# ---------------------------------------------------------------------------
# 2. BUG-08：macOS 非文本剪贴板保护、FakePasteboard 兼容、Failsafe 与 Unicode 安全分块
# ---------------------------------------------------------------------------


def test_bug08_minimal_fake_pasteboard_backward_compatibility(monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-08：精简 FakePasteboard（仅含 stringForType_/clearContents/setString_forType_）必须 100% 兼容。"""
    fake_q = _make_fake_quartz_for_tests()
    clipboard_state = {"text": "keep-me"}

    class MinimalFakePasteboard:
        def stringForType_(self, _t):
            return clipboard_state["text"]

        def clearContents(self):
            clipboard_state["text"] = ""

        def setString_forType_(self, val, _t):
            clipboard_state["text"] = val
            return True

    fake_ak = SimpleNamespace(
        NSPasteboardTypeString="public.utf8-plain-text",
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: MinimalFakePasteboard()),
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    assert macos_quartz._clipboard_has_non_text_only_macos() is False
    assert macos_quartz.type_text_macos("pasted", method="paste") == "paste"
    assert clipboard_state["text"] == "keep-me"


def test_bug08_non_text_clipboard_png_is_never_cleared_in_auto_or_paste(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-08：原剪贴板含 public.png 非文本且无纯文本时，auto 与 paste 均不得调用 clearContents 销毁原图。"""
    fake_q = _make_fake_quartz_for_tests()
    pb_state = {"types": ["public.png"], "cleared": 0, "text": None}

    class ImagePasteboard:
        def types(self):
            return list(pb_state["types"])

        def stringForType_(self, _t):
            return pb_state["text"]

        def clearContents(self):
            pb_state["cleared"] += 1
            pb_state["types"] = []
            pb_state["text"] = ""

        def setString_forType_(self, val, _t):
            pb_state["types"] = ["public.utf8-plain-text"]
            pb_state["text"] = val
            return True

    fake_ak = SimpleNamespace(
        NSPasteboardTypeString="public.utf8-plain-text",
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: ImagePasteboard()),
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    assert macos_quartz._clipboard_has_non_text_only_macos() is True

    # 1. auto 模式含中文长文本（>300 字）也必须跳过剪贴板走安全的 Unicode 直输
    long_zh = "中文保护测试" * 70
    used_auto = macos_quartz.type_text_macos(long_zh, method="auto")
    assert used_auto == "unicode"
    assert pb_state["cleared"] == 0
    assert pb_state["types"] == ["public.png"]

    # 2. 即使显式传 method="paste"，无法无损备份时也应保护原图不被清空为 ""
    used_paste = macos_quartz.type_text_macos("保护图片", method="paste")
    assert used_paste == "unicode"
    assert pb_state["cleared"] == 0
    assert pb_state["types"] == ["public.png"]

    # 3. 直接调用 _paste_text_with_restore_macos 同样拒绝破坏并保留原非文本数据
    with pytest.raises(RuntimeError, match="非文本"):
        macos_quartz._paste_text_with_restore_macos("temp")
    assert pb_state["cleared"] == 0
    assert pb_state["types"] == ["public.png"]


def test_bug08_multi_type_pasteboard_backup_restore_and_changecount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-08：支持 pasteboardItems/dataForType_ 时应完整备份恢复非文本项，且在外部修改 changeCount 时不覆盖新内容。"""
    fake_q = _make_fake_quartz_for_tests()
    pb_state: dict[str, object] = {
        "items": [{"public.png": b"\x89PNG_RAW", "public.utf8-plain-text": b"caption"}],
        "text": "caption",
        "change_count": 10,
        "external_bump": False,
    }

    class FakeItem:
        def __init__(self, data_map: dict[str, bytes] | None = None) -> None:
            self._data = dict(data_map or {})

        def types(self):
            return list(self._data.keys())

        def dataForType_(self, t):
            return self._data.get(str(t))

        def setData_forType_(self, data, t):
            self._data[str(t)] = data
            return True

    class RichPasteboard:
        def types(self):
            merged: list[str] = []
            for it in pb_state["items"]:  # type: ignore[attr-defined]
                for k in it:
                    if k not in merged:
                        merged.append(k)
            return merged

        def pasteboardItems(self):
            return [FakeItem(d) for d in pb_state["items"]]  # type: ignore[attr-defined]

        def stringForType_(self, _t):
            return pb_state["text"]

        def clearContents(self):
            pb_state["items"] = []
            pb_state["text"] = ""
            pb_state["change_count"] = int(pb_state["change_count"]) + 1  # type: ignore[arg-type]

        def setString_forType_(self, val, t):
            pb_state["items"] = [{str(t): val.encode("utf-8")}]
            pb_state["text"] = val
            return True

        def writeObjects_(self, objs):
            pb_state["items"] = [dict(o._data) for o in objs]
            pb_state["text"] = (
                pb_state["items"][0].get("public.utf8-plain-text", b"").decode("utf-8", errors="ignore")
                if pb_state["items"]
                else None
            )
            return True

        def changeCount(self):
            return int(pb_state["change_count"])  # type: ignore[arg-type]

    fake_ak = SimpleNamespace(
        NSPasteboardTypeString="public.utf8-plain-text",
        NSPasteboardItem=FakeItem,
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: RichPasteboard()),
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    assert macos_quartz.type_text_macos("hello", method="paste") == "paste"
    assert pb_state["items"] == [{"public.png": b"\x89PNG_RAW", "public.utf8-plain-text": b"caption"}]

    # 若粘贴等待期间外部进程改写了剪贴板（changeCount 递增），则不应用旧备份覆盖外部新剪贴板
    orig_send_hotkey = macos_quartz.send_hotkey_macos

    def _external_overwrite_on_paste(keys, failsafe=None):
        orig_send_hotkey(keys, failsafe=failsafe)
        pb_state["items"] = [{"public.utf8-plain-text": b"user-copied-newer"}]
        pb_state["text"] = "user-copied-newer"
        pb_state["change_count"] = int(pb_state["change_count"]) + 1  # type: ignore[arg-type]

    monkeypatch.setattr(macos_quartz, "send_hotkey_macos", _external_overwrite_on_paste)
    assert macos_quartz.type_text_macos("hello", method="paste") == "paste"
    assert pb_state["text"] == "user-copied-newer"


def test_bug08_type_text_macos_respects_failsafe_and_grapheme_safe_chunks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """BUG-08：type_text_macos 响应 Failsafe 急停抛 RuntimeError，且 Unicode 分块不截断组合字符与 ZWJ 序列。"""
    fake_q = _make_fake_quartz_for_tests()
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)

    # 1. 验证真实 FailsafeMonitor 已触发时立即中止
    fs = FailsafeMonitor(lock_path=tmp_path / "mac_fs.lock")
    fs.trip("esc")
    with pytest.raises(RuntimeError, match="Failsafe"):
        macos_quartz.type_text_macos("abc", method="unicode", failsafe=fs)
    assert fake_q._events == []

    # 2. 验证带 raise_if_tripped() 的自定义替身在分块循环中途触发时立即中止
    class MidTripFailsafe:
        def __init__(self) -> None:
            self.calls = 0

        def raise_if_tripped(self) -> None:
            self.calls += 1
            if self.calls >= 3:
                raise RuntimeError("Failsafe mid-chunk tripped")

    with pytest.raises(RuntimeError, match="Failsafe"):
        macos_quartz.type_text_macos("A" * 50, method="unicode", failsafe=MidTripFailsafe())

    # 3. 验证组合字符、国旗对与 ZWJ 序列不被拆断在两个 chunk 之间
    zwj_family = "👨\u200D👩\u200D👧"
    combining_e = "e\u0301"
    flag_cn = "🇨🇳"
    sample = ("x" * 19) + zwj_family + combining_e + flag_cn
    chunks = macos_quartz._split_unicode_chunks(sample, max_chars=20)
    assert "".join(chunks) == sample
    assert any(zwj_family in c for c in chunks)
    assert any(combining_e in c for c in chunks)
    assert any(flag_cn in c for c in chunks)


# ---------------------------------------------------------------------------
# 3. BUG-09：macOS Shift 符号键映射 & 左右双侧修饰键急停检测
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sym", list('~!@#$%^&*()_+{}|:"<>?'))
def test_bug09_macos_shifted_symbols_resolve_and_send_with_shift_flag(
    monkeypatch: pytest.MonkeyPatch,
    sym: str,
) -> None:
    """BUG-09：所有 21 个 Shift 符号键均可解析并通过 send_hotkey_macos 附加 Shift 掩码发送，不再抛 ValueError。"""
    fake_q = _make_fake_quartz_for_tests()
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)

    macos_quartz.send_hotkey_macos(["cmd", sym])
    posted = [ev for ev in fake_q._events if ev[0] == "post"]
    assert posted
    expected_flags = fake_q.kCGEventFlagMaskCommand | fake_q.kCGEventFlagMaskShift
    assert all(item[1][2] == expected_flags for item in posted)
    base_kc = macos_quartz._MACOS_SHIFTED_SYMBOL_MAP[sym]
    assert any(item[1][1] == (base_kc, True) for item in posted)


def test_bug09_is_hotkey_pressed_macos_supports_left_and_right_modifiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-09：is_hotkey_pressed_macos 必须同时支持左侧与右侧修饰键组合（如右 Ctrl + 右 Option + Esc）。"""
    # 右 Control (0x3E) + 右 Option (0x3D) + Esc (0x35)
    fake_q_right = _make_fake_quartz_for_tests(down_keycodes={0x3E, 0x3D, 0x35})
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q_right)
    assert macos_quartz.is_hotkey_pressed_macos("ctrl+alt+esc") is True
    assert macos_quartz.is_hotkey_pressed_macos("lctrl+lalt+esc") is False

    # 左 Shift (0x38) + 右 Cmd (0x36) + '+' (0x18)
    fake_q_mixed = _make_fake_quartz_for_tests(down_keycodes={0x38, 0x36, 0x18})
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q_mixed)
    assert macos_quartz.is_hotkey_pressed_macos("cmd++") is True
    assert macos_quartz.is_hotkey_pressed_macos("+") is True

    # 缺少 Esc 时返回 False
    fake_q_missing = _make_fake_quartz_for_tests(down_keycodes={0x3E, 0x3D})
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q_missing)
    assert macos_quartz.is_hotkey_pressed_macos("ctrl+alt+esc") is False


# ---------------------------------------------------------------------------
# 4. BUG-10：get_monitor_for_window_macos / get_window_info_macos 可选参数复用
# ---------------------------------------------------------------------------


def test_bug10_macos_monitor_and_window_info_reuse_passed_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BUG-10：传入 monitors 与 fg_hwnd 时零重复枚举系统列表与前台 PID，且不触发 TypeError。"""
    m0 = MonitorInfo(0, "Display-1", True, Rect(0, 0, 1440, 900), Rect(0, 25, 1440, 900), 192, 192, 60, "Display-1")
    m1 = MonitorInfo(1, "Display-2", False, Rect(1440, 0, 3360, 1080), Rect(1440, 0, 3360, 1080), 96, 96, 60, "Display-2")

    raw_windows = [
        {
            "kCGWindowNumber": 101,
            "kCGWindowOwnerPID": 501,
            "kCGWindowOwnerName": "Notes",
            "kCGWindowName": "Note 1",
            "kCGWindowBounds": {"X": 1600, "Y": 100, "Width": 600, "Height": 400},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        },
        {
            "kCGWindowNumber": 102,
            "kCGWindowOwnerPID": 502,
            "kCGWindowOwnerName": "Terminal",
            "kCGWindowName": "zsh",
            "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 600, "Height": 400},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        },
    ]
    fake_q = _make_fake_quartz_for_tests()
    fake_q.kCGWindowListOptionOnScreenOnly = 1
    fake_q.kCGWindowListOptionAll = 0
    fake_q.kCGWindowListExcludeDesktopElements = 16
    fake_q.kCGNullWindowID = 0
    fake_q.kCGWindowNumber = "kCGWindowNumber"
    fake_q.kCGWindowOwnerPID = "kCGWindowOwnerPID"
    fake_q.kCGWindowOwnerName = "kCGWindowOwnerName"
    fake_q.kCGWindowName = "kCGWindowName"
    fake_q.kCGWindowBounds = "kCGWindowBounds"
    fake_q.kCGWindowLayer = "kCGWindowLayer"
    fake_q.kCGWindowIsOnscreen = "kCGWindowIsOnscreen"
    fake_q.CGWindowListCopyWindowInfo = lambda _opts, _wid: raw_windows

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "_is_pid_root", lambda _pid: False)
    monkeypatch.setattr(
        macos_quartz,
        "list_monitors_macos",
        lambda: (_ for _ in ()).throw(AssertionError("不应重复调用 list_monitors_macos")),
    )
    monkeypatch.setattr(
        macos_quartz,
        "_get_frontmost_pid",
        lambda: (_ for _ in ()).throw(AssertionError("传入 fg_hwnd 时不应重复调用 _get_frontmost_pid")),
    )

    # 1. get_window_info_macos(..., fg_hwnd=...)
    w101 = macos_quartz.get_window_info_macos(101, fg_hwnd=102)
    assert w101 is not None and w101.hwnd == 101 and w101.is_foreground is False
    w102 = macos_quartz.get_window_info_macos(102, fg_hwnd=102)
    assert w102 is not None and w102.hwnd == 102 and w102.is_foreground is True

    # 2. get_monitor_for_window_macos(hwnd, monitors)
    mon_101 = macos_quartz.get_monitor_for_window_macos(101, [m0, m1])
    assert mon_101.id == 1

    # 3. dpi.get_monitor_for_hwnd 在 darwin 下直接命中双参调用
    monkeypatch.setattr(sys, "platform", "darwin")
    assert dpi.get_monitor_for_hwnd(101, [m0, m1]).id == 1


# ---------------------------------------------------------------------------
# 5. O1：Windows / macOS 双平台三档物理动作调速支持
# ---------------------------------------------------------------------------


def test_o1_win32_physical_speed_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """O1 (Win32)：验证 click/drag/swipe/type_text 三档调速参数与 move_physical 单事件瞬移不变量。"""
    sent_batches: list[list] = []
    sleeps: list[float] = []

    monkeypatch.setattr(input_win32, "enable_dpi_awareness", lambda: "ok")
    monkeypatch.setattr(input_win32, "get_virtual_screen_rect", lambda: Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(input_win32, "_send_inputs", lambda evs: sent_batches.append(list(evs)) or len(evs))
    monkeypatch.setattr(input_win32.time, "sleep", lambda sec: sleeps.append(float(sec)))
    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: False)

    # 1. move_physical 保持单事件瞬移不变（0 sleep、1 event）
    input_win32.move_physical(500, 400, speed_profile="deliberate")
    assert len(sent_batches) == 1 and len(sent_batches[0]) == 1
    assert sleeps == []

    # 2. click_physical 双击间隔：deliberate(0.030) > balanced(0.015) > fast(0.008)
    for prof, expected_gap in [("deliberate", 0.030), ("balanced", 0.015), ("fast", 0.008)]:
        sleeps.clear()
        input_win32.click_physical(100, 100, clicks=2, speed_profile=prof)
        assert sleeps == [pytest.approx(expected_gap)]

    # 3. drag_physical 步数：18 / 10 / 4
    for prof, expected_steps in [("deliberate", 18), ("balanced", 10), ("fast", 4)]:
        seen: list[tuple[int, int]] = []
        sleeps.clear()
        input_win32.drag_physical(0, 0, 100, 100, on_step=lambda x, y: seen.append((x, y)), speed_profile=prof)
        assert len(seen) == expected_steps
        assert seen[-1] == (100, 100)

    # 4. swipe_physical 步数：24 / 16 / 8
    for prof, expected_steps in [("deliberate", 24), ("balanced", 16), ("fast", 8)]:
        seen_sw: list[tuple[int, int]] = []
        sleeps.clear()
        input_win32.swipe_physical(0, 0, 200, 200, on_step=lambda x, y: seen_sw.append((x, y)), speed_profile=prof)
        assert len(seen_sw) == expected_steps
        assert seen_sw[-1] == (200, 200)

    # 5. type_text 接受 speed_profile 并正确走 unicode 通道，未知档位回退 balanced
    assert input_win32.type_text("Hi", method="unicode", speed_profile="fast") == "unicode"
    assert input_win32.type_text("Hi", method="unicode", speed_profile="unknown_tier") == "unicode"
    with patch.object(ctypes, "windll", SimpleNamespace(user32=MagicMock()), create=True):
        pass


def test_o1_macos_physical_speed_profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    """O1 (macOS)：验证 click/drag/swipe/type_text_macos 三档调速参数与 move_physical_macos 单事件瞬移不变量。"""
    fake_q = _make_fake_quartz_for_tests()
    sleeps: list[float] = []

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz.time, "sleep", lambda sec: sleeps.append(float(sec)))

    # 1. move_physical_macos 保持单事件瞬移不变
    macos_quartz.move_physical_macos(300, 200, speed_profile="deliberate")
    assert len(fake_q._events) == 1
    assert sleeps == []

    # 2. click_physical_macos 双击间隔：0.030 / 0.015 / 0.008
    for prof, expected_gap in [("deliberate", 0.030), ("balanced", 0.015), ("fast", 0.008)]:
        sleeps.clear()
        macos_quartz.click_physical_macos(100, 100, double=True, speed_profile=prof)
        assert sleeps == [pytest.approx(expected_gap)]

    # 3. drag_physical_macos 步数：18 / 10 / 4
    for prof, expected_steps in [("deliberate", 18), ("balanced", 10), ("fast", 4)]:
        seen: list[tuple[int, int]] = []
        sleeps.clear()
        macos_quartz.drag_physical_macos(0, 0, 100, 100, on_step=lambda x, y: seen.append((x, y)), speed_profile=prof)
        assert len(seen) == expected_steps
        assert seen[-1] == (100, 100)

    # 4. swipe_physical_macos 步数：24 / 16 / 8
    for prof, expected_steps in [("deliberate", 24), ("balanced", 16), ("fast", 8)]:
        seen_sw: list[tuple[int, int]] = []
        sleeps.clear()
        macos_quartz.swipe_physical_macos(0, 0, 200, 200, on_step=lambda x, y: seen_sw.append((x, y)), speed_profile=prof)
        assert len(seen_sw) == expected_steps
        assert seen_sw[-1] == (200, 200)

    # 5. type_text_macos 支持 speed_profile 且未知档位安全回退 balanced
    assert macos_quartz.type_text_macos("Hi", method="unicode", speed_profile="fast") == "unicode"
    assert macos_quartz.type_text_macos("Hi", method="unicode", speed_profile="invalid") == "unicode"
