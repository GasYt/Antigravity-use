"""macOS (Darwin) 底层 Quartz/AXUIElement 引擎的跨平台 Mock 单元测试。"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from agyuse import macos_ax, macos_quartz
from agyuse.dpi import Rect
from agyuse.uia import UiaNode


def _make_fake_quartz() -> SimpleNamespace:
    """构造可记录事件的 Quartz Mock 对象。"""
    events: list[tuple[str, tuple]] = []

    class FakeEvent:
        def __init__(self, kind: str, *args):
            self.kind = kind
            self.args = args
            self.flags = 0
            self.unicode_str = ""
            self.fields: dict[int, int] = {}

    def _cg_event_create(_src):
        return FakeEvent("null")

    def _cg_event_get_location(_ev):
        return SimpleNamespace(x=320.4, y=180.6)

    def _cg_mouse_event(_src, ev_type, pos, btn):
        ev = FakeEvent("mouse", ev_type, pos, btn)
        return ev

    def _cg_kb_event(_src, keycode, key_down):
        return FakeEvent("key", keycode, key_down)

    def _cg_scroll_event(_src, unit, wheel_count, dy, dx):
        return FakeEvent("scroll", unit, wheel_count, dy, dx)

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
        kAXTrustedCheckOptionPrompt="AXTrustedCheckOptionPrompt",
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListOptionAll=0,
        kCGWindowListOptionIncludingWindow=8,
        kCGWindowListExcludeDesktopElements=16,
        kCGWindowImageBoundsIgnoreFraming=1,
        kCGNullWindowID=0,
        CGRectNull=((0, 0), (0, 0)),
        kCGWindowNumber="kCGWindowNumber",
        kCGWindowOwnerPID="kCGWindowOwnerPID",
        kCGWindowOwnerName="kCGWindowOwnerName",
        kCGWindowName="kCGWindowName",
        kCGWindowBounds="kCGWindowBounds",
        kCGWindowLayer="kCGWindowLayer",
        kCGWindowIsOnscreen="kCGWindowIsOnscreen",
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
        kCGScrollEventUnitLine=1,
        kCGEventFlagMaskCommand=0x00100000,
        kCGEventFlagMaskControl=0x00040000,
        kCGEventFlagMaskAlternate=0x00080000,
        kCGEventFlagMaskShift=0x00020000,
        kCGEventSourceStateHIDSystemState=1,
        CGEventCreate=_cg_event_create,
        CGEventGetLocation=_cg_event_get_location,
        CGEventCreateMouseEvent=_cg_mouse_event,
        CGEventCreateKeyboardEvent=_cg_kb_event,
        CGEventCreateScrollWheelEvent=_cg_scroll_event,
        CGEventSetFlags=_cg_set_flags,
        CGEventSetIntegerValueField=_cg_set_field,
        CGEventKeyboardSetUnicodeString=_cg_set_unicode,
        CGEventPost=_cg_post,
        CGEventSourceKeyState=lambda _state, kc: kc == 0x35,
    )


@pytest.mark.unit
def test_check_macos_permissions(monkeypatch):
    """验证 TCC 权限检测返回值及 prompt 触发行为。"""
    prompt_calls: list[dict] = []
    req_calls: list[bool] = []

    fake_aps = SimpleNamespace(
        kAXTrustedCheckOptionPrompt="AXTrustedCheckOptionPrompt",
        AXIsProcessTrustedWithOptions=lambda opts: prompt_calls.append(dict(opts)) or True,
    )
    fake_q = SimpleNamespace(
        CGPreflightScreenCaptureAccess=lambda: False,
        CGRequestScreenCaptureAccess=lambda: req_calls.append(True) or True,
    )
    monkeypatch.setattr(macos_quartz, "ApplicationServices", fake_aps)
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)

    res_no_prompt = macos_quartz.check_macos_permissions(prompt=False)
    assert res_no_prompt == {"accessibility": True, "screen_recording": False}
    assert prompt_calls[-1] == {"AXTrustedCheckOptionPrompt": False}
    assert req_calls == []

    res_prompt = macos_quartz.check_macos_permissions(prompt=True)
    assert res_prompt == {"accessibility": True, "screen_recording": True}
    assert prompt_calls[-1] == {"AXTrustedCheckOptionPrompt": True}
    assert req_calls == [True]


@pytest.mark.unit
def test_monitors_retina_2x_and_virtual_rect(monkeypatch):
    """验证 Retina 2x 显示器 DPI=192、scale=2.0、多屏虚拟矩形与光标坐标。"""
    assert macos_quartz.enable_dpi_awareness_macos() == "macos_quartz_points"

    fake_q = _make_fake_quartz()
    fake_q.CGGetActiveDisplayList = lambda _m, _d, _c: (0, [101, 102], 2)
    fake_q.CGDisplayBounds = lambda did: (
        SimpleNamespace(origin=SimpleNamespace(x=0, y=0), size=SimpleNamespace(width=1512, height=982))
        if did == 101
        else SimpleNamespace(
            origin=SimpleNamespace(x=1512, y=0), size=SimpleNamespace(width=1920, height=1080)
        )
    )
    fake_q.CGDisplayIsMain = lambda did: did == 101
    fake_q.CGDisplayPixelsWide = lambda did: 3024 if did == 101 else 1920
    fake_q.CGDisplayCopyDisplayMode = lambda did: f"mode-{did}"
    fake_q.CGDisplayModeGetRefreshRate = lambda mode: 120.0 if mode == "mode-101" else 60.0

    fake_screens = [
        SimpleNamespace(
            deviceDescription=lambda: {"NSScreenNumber": 101},
            visibleFrame=lambda: SimpleNamespace(
                origin=SimpleNamespace(x=0, y=60), size=SimpleNamespace(width=1512, height=897)
            ),
        )
    ]
    fake_ak = SimpleNamespace(NSScreen=SimpleNamespace(screens=lambda: fake_screens))

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    mons = macos_quartz.list_monitors_macos()
    assert len(mons) == 2
    assert mons[0].is_primary is True
    assert mons[0].dpi_x == 192
    assert mons[0].dpi_y == 192
    assert mons[0].scale == 2.0
    assert mons[0].refresh_hz == 120
    assert mons[0].work_area == Rect(0, 25, 1512, 922)

    assert mons[1].is_primary is False
    assert mons[1].dpi_x == 96
    assert mons[1].scale == 1.0

    vrect = macos_quartz.get_virtual_screen_rect_macos()
    assert vrect == Rect(0, 0, 3432, 1080)
    assert macos_quartz.get_cursor_pos_macos() == (320, 181)


@pytest.mark.unit
def test_windows_mapping_elevated_and_capture(monkeypatch):
    """验证 CGWindowList 映射、SecurityAgent/root 提权标记及单窗口后台截图。"""
    fake_q = _make_fake_quartz()
    raw_windows = [
        {
            "kCGWindowNumber": 1001,
            "kCGWindowOwnerPID": 200,
            "kCGWindowOwnerName": "Safari.app",
            "kCGWindowName": "Apple",
            "kCGWindowBounds": {"X": 100, "Y": 50, "Width": 1200, "Height": 800},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        },
        {
            "kCGWindowNumber": 1002,
            "kCGWindowOwnerPID": 300,
            "kCGWindowOwnerName": "SecurityAgent",
            "kCGWindowName": "Authentication",
            "kCGWindowBounds": {"X": 400, "Y": 300, "Width": 420, "Height": 220},
            "kCGWindowLayer": 100,
            "kCGWindowIsOnscreen": True,
        },
        {
            "kCGWindowNumber": 1003,
            "kCGWindowOwnerPID": 400,
            "kCGWindowOwnerName": "TextEdit",
            "kCGWindowName": "Untitled",
            "kCGWindowBounds": {"X": 1600, "Y": 100, "Width": 600, "Height": 500},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": False,
        },
    ]
    fake_q.CGWindowListCopyWindowInfo = lambda _opts, _wid: raw_windows
    fake_q.CGGetActiveDisplayList = lambda _m, _d, _c: (0, [1], 1)
    fake_q.CGDisplayBounds = lambda _did: SimpleNamespace(
        origin=SimpleNamespace(x=0, y=0), size=SimpleNamespace(width=2560, height=1440)
    )
    fake_q.CGDisplayIsMain = lambda _did: True
    fake_q.CGDisplayPixelsWide = lambda _did: 2560

    # 2x2 BGRA 图像数据
    bgra_bytes = bytes([10, 20, 30, 255] * 4)
    fake_q.CGWindowListCreateImage = lambda _r, _o, wid, _io: "img" if wid == 1001 else None
    fake_q.CGImageGetWidth = lambda _img: 2
    fake_q.CGImageGetHeight = lambda _img: 2
    fake_q.CGImageGetBytesPerRow = lambda _img: 8
    fake_q.CGImageGetDataProvider = lambda _img: "prov"
    fake_q.CGDataProviderCopyData = lambda _prov: bgra_bytes

    fake_ak = SimpleNamespace(
        NSWorkspace=SimpleNamespace(
            sharedWorkspace=lambda: SimpleNamespace(
                frontmostApplication=lambda: SimpleNamespace(processIdentifier=lambda: 200)
            )
        )
    )

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)
    monkeypatch.setattr(macos_quartz, "_is_pid_root", lambda pid: pid == 400)

    wins_visible = macos_quartz.list_top_windows_macos(include_minimized=False)
    assert [w.hwnd for w in wins_visible] == [1001, 1002]
    assert wins_visible[0].process == "safari"
    assert wins_visible[0].is_foreground is True
    assert wins_visible[0].is_elevated is False
    assert wins_visible[1].process == "securityagent"
    assert wins_visible[1].is_elevated is True

    wins_all = macos_quartz.list_top_windows_macos(include_minimized=True)
    assert len(wins_all) == 3
    assert wins_all[2].process == "textedit"
    assert wins_all[2].is_minimized is True
    assert wins_all[2].is_elevated is True

    fg = macos_quartz.get_foreground_window_info_macos()
    assert fg is not None and fg.hwnd == 1001

    hit = macos_quartz.get_window_at_point_macos(450, 350)
    assert hit is not None and hit.hwnd == 1001

    mon = macos_quartz.get_monitor_for_window_macos(1001)
    assert mon.is_primary is True

    img = macos_quartz.capture_window_quartz(1001)
    assert isinstance(img, Image.Image)
    assert img.mode == "RGB"
    assert img.size == (2, 2)
    assert img.getpixel((0, 0)) == (30, 20, 10)


@pytest.mark.unit
def test_ax_tree_roles_password_redaction_and_norm1000(monkeypatch):
    """验证 AXRole 转换、AXSecureTextField 密码脱敏与 norm_1000 坐标映射。"""

    def make_elem(attrs: dict):
        return SimpleNamespace(_attrs=attrs)

    btn = make_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "Sign In",
            "AXIdentifier": "btn-login",
            "AXPosition": (100, 100),
            "AXSize": (200, 50),
            "AXEnabled": True,
            "AXFocused": False,
        }
    )
    pwd = make_elem(
        {
            "AXRole": "AXSecureTextField",
            "AXTitle": "Password",
            "AXIdentifier": "pwd-input",
            "AXPosition": (100, 200),
            "AXSize": (300, 40),
            "AXEnabled": True,
            "AXFocused": True,
            "AXValue": "SuperSecret123",
        }
    )
    link = make_elem(
        {
            "AXRole": "AXLink",
            "AXTitle": "Forgot?",
            "AXPosition": (100, 260),
            "AXSize": (100, 20),
        }
    )
    txt = make_elem(
        {
            "AXRole": "AXStaticText",
            "AXTitle": "Welcome",
            "AXPosition": (100, 40),
            "AXSize": (120, 20),
            "AXValue": "Welcome",
        }
    )
    root_win = make_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (1000, 1000),
            "AXChildren": [btn, pwd, link, txt],
        }
    )

    fake_aps = SimpleNamespace(
        kAXWindowsAttribute="AXWindows",
        kAXChildrenAttribute="AXChildren",
        kAXRoleAttribute="AXRole",
        kAXTitleAttribute="AXTitle",
        kAXDescriptionAttribute="AXDescription",
        kAXLabelValueAttribute="AXLabelValue",
        kAXIdentifierAttribute="AXIdentifier",
        kAXPositionAttribute="AXPosition",
        kAXSizeAttribute="AXSize",
        kAXEnabledAttribute="AXEnabled",
        kAXFocusedAttribute="AXFocused",
        kAXValueAttribute="AXValue",
        AXUIElementCreateApplication=lambda _pid: "app-elem",
        AXUIElementCopyAttributeValue=lambda elem, attr, _out=None: (
            (0, [root_win])
            if elem == "app-elem" and attr == "AXWindows"
            else (0, elem._attrs.get(attr))
        ),
    )

    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=888, rect=Rect(0, 0, 1000, 1000)),
    )

    nodes = macos_ax.capture_ax_tree(Rect(0, 0, 1000, 1000), root_hwnd=1001, max_nodes=50, max_depth=8)
    assert len(nodes) == 4
    roles = {n.role for n in nodes}
    assert {"Button", "Edit", "Hyperlink", "Text"} <= roles

    pwd_nodes = [n for n in nodes if n.is_password]
    assert len(pwd_nodes) == 1
    assert pwd_nodes[0].role == "Edit"
    assert pwd_nodes[0].value == "[REDACTED_PASSWORD]"
    assert pwd_nodes[0].readonly is True

    btn_node = [n for n in nodes if n.role == "Button"][0]
    assert len(btn_node.center) == 2
    assert 100.0 <= btn_node.bbox[0] <= 101.0
    assert 299.0 <= btn_node.bbox[2] <= 300.0


@pytest.mark.unit
def test_ax_tree_timeout_circuit_breaker(monkeypatch):
    """验证 AX 遍历阻塞时 1.5s 超时熔断保护，绝不阻塞主线程。"""
    monkeypatch.setattr(macos_ax, "_AX_TIMEOUT_SEC", 0.1)

    release_evt = threading.Event()

    def slow_copy(_elem, _attr, _out=None):
        release_evt.wait(timeout=2.0)
        return (0, [])

    fake_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: "app-elem",
        AXUIElementCopyAttributeValue=slow_copy,
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=777, rect=Rect(0, 0, 800, 600)),
    )

    t0 = time.monotonic()
    nodes = macos_ax.capture_ax_tree(Rect(0, 0, 800, 600), root_hwnd=1001)
    elapsed = time.monotonic() - t0
    release_evt.set()

    assert nodes == []
    assert elapsed < 0.8


@pytest.mark.unit
def test_type_text_no_overwrite_and_unicode_fallback(monkeypatch):
    """验证 clear_before_typing=False 时非空输入框禁止 AXValue 覆盖并回退到 Unicode 直输。"""
    set_calls: list[str] = []
    edit_elem = SimpleNamespace(
        _attrs={
            "AXRole": "AXTextField",
            "AXTitle": "Search",
            "AXIdentifier": "search-box",
            "AXPosition": (10, 10),
            "AXSize": (200, 30),
            "AXValue": "existing text",
        }
    )
    win_elem = SimpleNamespace(
        _attrs={
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXChildren": [edit_elem],
        }
    )

    def fake_set(_elem, _attr, val):
        set_calls.append(val)
        return 0

    fake_aps = SimpleNamespace(
        kAXWindowsAttribute="AXWindows",
        kAXChildrenAttribute="AXChildren",
        kAXRoleAttribute="AXRole",
        kAXTitleAttribute="AXTitle",
        kAXIdentifierAttribute="AXIdentifier",
        kAXPositionAttribute="AXPosition",
        kAXSizeAttribute="AXSize",
        kAXValueAttribute="AXValue",
        AXUIElementCreateApplication=lambda _pid: "app-elem",
        AXUIElementCopyAttributeValue=lambda elem, attr, _out=None: (
            (0, [win_elem])
            if elem == "app-elem" and attr == "AXWindows"
            else (0, elem._attrs.get(attr))
        ),
        AXUIElementSetAttributeValue=fake_set,
    )
    fake_q = _make_fake_quartz()

    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=500, rect=Rect(0, 0, 800, 600)),
    )

    node_non_empty = UiaNode(
        ref_id="e1",
        role="Edit",
        name="Search",
        automation_id="search-box",
        bbox=[12.5, 16.7, 262.5, 66.7],
        center=[137.5, 41.7],
        physical_rect=Rect(10, 10, 210, 40),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="existing text",
    )

    # 非空输入框且 clear_before_typing=False 时禁止覆盖，回退到 unicode
    used = macos_quartz.type_text_macos(
        "hello",
        method="auto",
        ref_node=node_non_empty,
        target_hwnd=1001,
        clear_before_typing=False,
    )
    assert used == "unicode"
    assert set_calls == []
    assert any(ev[0] == "unicode" and ev[1][1] == "hello" for ev in fake_q._events)

    # clear_before_typing=True 时允许 AXValue 覆盖
    used_clear = macos_quartz.type_text_macos(
        "replaced",
        method="auto",
        ref_node=node_non_empty,
        target_hwnd=1001,
        clear_before_typing=True,
    )
    assert used_clear == "ax"
    assert set_calls == ["replaced"]


@pytest.mark.unit
def test_cmd_hotkey_and_clipboard_restore(monkeypatch):
    """验证 cmd 修饰键映射与剪贴板备份粘贴恢复。"""
    fake_q = _make_fake_quartz()
    clipboard_state = {"text": "original-clipboard"}

    class FakePasteboard:
        def stringForType_(self, _t):
            return clipboard_state["text"]

        def clearContents(self):
            clipboard_state["text"] = ""

        def setString_forType_(self, val, _t):
            clipboard_state["text"] = val
            return True

    fake_ak = SimpleNamespace(
        NSPasteboardTypeString="public.utf8-plain-text",
        NSPasteboard=SimpleNamespace(generalPasteboard=lambda: FakePasteboard()),
    )

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    # 1. 验证 cmd+a 修饰键映射
    macos_quartz.send_hotkey_macos(["cmd", "a"])
    posted = [ev for ev in fake_q._events if ev[0] == "post"]
    assert len(posted) == 4
    # 每个事件均应带有 kCGEventFlagMaskCommand (0x00100000)
    assert all(item[1][2] == 0x00100000 for item in posted)

    fake_q._events.clear()

    # 2. 验证 paste 模式发送 cmd+v 并恢复原剪贴板内容
    used = macos_quartz.type_text_macos("new pasted text", method="paste")
    assert used == "paste"
    assert clipboard_state["text"] == "original-clipboard"
    posted_paste = [ev for ev in fake_q._events if ev[0] == "post"]
    assert any(item[1][1] == (0x09, True) and item[1][2] == 0x00100000 for item in posted_paste)


@pytest.mark.unit
def test_background_click_ax_and_focus_window(monkeypatch):
    """验证 AX 后台无焦点点击、窗口置顶、急停键检测与全部输入释放。"""
    performed: list[str] = []
    btn_elem = SimpleNamespace(
        _attrs={
            "AXRole": "AXButton",
            "AXTitle": "OK",
            "AXIdentifier": "ok-btn",
            "AXPosition": (50, 50),
            "AXSize": (80, 30),
        }
    )
    win_elem = SimpleNamespace(
        _attrs={
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXChildren": [btn_elem],
        }
    )
    fake_aps = SimpleNamespace(
        kAXWindowsAttribute="AXWindows",
        kAXChildrenAttribute="AXChildren",
        kAXRoleAttribute="AXRole",
        kAXTitleAttribute="AXTitle",
        kAXIdentifierAttribute="AXIdentifier",
        kAXPositionAttribute="AXPosition",
        kAXSizeAttribute="AXSize",
        kAXPressAction="AXPress",
        kAXRaiseAction="AXRaise",
        AXUIElementCreateApplication=lambda _pid: "app-elem",
        AXUIElementCopyAttributeValue=lambda elem, attr, _out=None: (
            (0, [win_elem])
            if elem == "app-elem" and attr == "AXWindows"
            else (0, elem._attrs.get(attr))
        ),
        AXUIElementPerformAction=lambda _elem, act: performed.append(act) or 0,
    )
    fake_q = _make_fake_quartz()
    activated_opts: list[int] = []
    fake_ak = SimpleNamespace(
        NSApplicationActivateIgnoringOtherApps=2,
        NSRunningApplication=SimpleNamespace(
            runningApplicationWithProcessIdentifier_=lambda _pid: SimpleNamespace(
                activateWithOptions_=lambda opt: activated_opts.append(opt) or True
            )
        ),
    )

    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=900, rect=Rect(0, 0, 800, 600)),
    )

    ok, reason = macos_ax.background_click_ax(1001, None, 60, 60)
    assert ok is True
    assert reason == "ax_press"
    assert "AXPress" in performed

    focused = macos_quartz.focus_window_macos(1001)
    assert focused is True
    assert activated_opts == [2]
    assert "AXRaise" in performed

    assert macos_quartz.is_hotkey_pressed_macos("esc") is True
    assert macos_quartz.is_hotkey_pressed_macos("a") is False

    macos_quartz.release_all_inputs_macos()
    assert any(ev[0] == "post" for ev in fake_q._events)
