"""v0.8.1 macOS 跨模块签名对齐、性能缓存、中文字体、副屏坐标与 Helper 加固专项测试。"""

from __future__ import annotations

import base64
import io
import json
import os
import sys
import threading
import time
import types
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from agyuse import macos_ax, macos_hud_helper, macos_overlay, macos_quartz, overlay_hud, pip_overlay
from agyuse.dpi import Rect
from agyuse.macos_hud_helper import HelperRuntime, _coalesce_commands, run_helper
from agyuse.macos_overlay import (
    MacOSAgentCursorOverlay,
    MacOSAnnotationOverlay,
    MacOSOverlayHUD,
    _MacOSBackend,
    _screen_height_for_flip,
    close_agent_cursor_macos,
    hide_agent_cursor_macos,
    move_agent_cursor_immediate_macos,
    show_agent_cursor_macos,
)
from agyuse.pip_overlay import MacOSPiPOverlay
from agyuse.uia import UiaNode

pytestmark = pytest.mark.unit


def _make_ax_elem(attrs: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(_attrs=attrs)


def _make_quartz_mock() -> SimpleNamespace:
    events: list[tuple[str, tuple[Any, ...]]] = []

    class FakeEvent:
        def __init__(self, kind: str, *args: Any) -> None:
            self.kind = kind
            self.args = args
            self.flags = 0
            self.fields: dict[int, int] = {}

    return SimpleNamespace(
        _events=events,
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
        CGEventCreateMouseEvent=lambda _s, et, pos, btn: FakeEvent("mouse", et, pos, btn),
        CGEventCreateKeyboardEvent=lambda _s, kc, kd: FakeEvent("key", kc, kd),
        CGEventCreateScrollWheelEvent=lambda _s, u, wc, dy, dx: FakeEvent("scroll", u, wc, dy, dx),
        CGEventSetFlags=lambda ev, f: setattr(ev, "flags", f),
        CGEventSetIntegerValueField=lambda ev, fid, val: ev.fields.__setitem__(fid, val),
        CGEventPost=lambda _tap, ev: events.append((ev.kind, (ev.args, ev.flags, dict(ev.fields)))),
    )


# ---------------------------------------------------------------------------
# 1. macOS 跨模块签名对齐与向后兼容
# ---------------------------------------------------------------------------


def test_list_top_windows_process_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_top_windows_macos 应支持 process_filter 子串过滤，未传时返回全部。"""
    raw_windows = [
        {
            "kCGWindowNumber": 101,
            "kCGWindowOwnerPID": 11,
            "kCGWindowOwnerName": "Google Chrome.app",
            "kCGWindowName": "Docs",
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 800, "Height": 600},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        },
        {
            "kCGWindowNumber": 102,
            "kCGWindowOwnerPID": 12,
            "kCGWindowOwnerName": "Safari.app",
            "kCGWindowName": "Home",
            "kCGWindowBounds": {"X": 50, "Y": 50, "Width": 800, "Height": 600},
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        },
    ]
    fake_q = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGWindowListOptionAll=0,
        kCGWindowListExcludeDesktopElements=16,
        kCGNullWindowID=0,
        kCGWindowNumber="kCGWindowNumber",
        kCGWindowOwnerPID="kCGWindowOwnerPID",
        kCGWindowOwnerName="kCGWindowOwnerName",
        kCGWindowName="kCGWindowName",
        kCGWindowBounds="kCGWindowBounds",
        kCGWindowLayer="kCGWindowLayer",
        kCGWindowIsOnscreen="kCGWindowIsOnscreen",
        CGWindowListCopyWindowInfo=lambda _opt, _wid: raw_windows,
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "_get_frontmost_pid", lambda: 11)
    monkeypatch.setattr(macos_quartz, "_is_pid_root", lambda _pid: False)

    all_wins = macos_quartz.list_top_windows_macos()
    assert [w.hwnd for w in all_wins] == [101, 102]

    chrome_wins = macos_quartz.list_top_windows_macos(process_filter="  CHROME ")
    assert [w.hwnd for w in chrome_wins] == [101]
    assert chrome_wins[0].process == "google chrome"


def test_capture_ax_tree_with_truncation_tracks_limits_and_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """capture_ax_tree_with_truncation 应精确报告是否因 max_nodes 或超时截断。"""
    buttons = [
        _make_ax_elem(
            {
                "AXRole": "AXButton",
                "AXTitle": f"Btn{i}",
                "AXPosition": (10, 10 + i * 30),
                "AXSize": (100, 24),
            }
        )
        for i in range(6)
    ]
    win = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXChildren": buttons,
        }
    )
    app = _make_ax_elem({"AXWindows": [win]})
    fake_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: app,
        AXUIElementCopyAttributeValue=lambda el, attr, _out=None: (0, el._attrs.get(attr)),
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=501, rect=Rect(0, 0, 800, 600)),
    )
    monkeypatch.setattr(macos_quartz, "get_virtual_screen_rect_macos", lambda: Rect(0, 0, 1920, 1080))

    nodes_full, trunc_full = macos_ax.capture_ax_tree_with_truncation(
        Rect(0, 0, 800, 600), root_hwnd=1001, max_nodes=10
    )
    assert len(nodes_full) == 6
    assert trunc_full is False

    nodes_cap, trunc_cap = macos_ax.capture_ax_tree_with_truncation(
        Rect(0, 0, 800, 600), root_hwnd=1001, max_nodes=3
    )
    assert len(nodes_cap) == 3
    assert trunc_cap is True

    # 保持旧 capture_ax_tree 返回 list[UiaNode] 兼容
    legacy = macos_ax.capture_ax_tree(Rect(0, 0, 800, 600), root_hwnd=1001, max_nodes=3)
    assert isinstance(legacy, list)
    assert len(legacy) == 3

    # 超时熔断应返回 ([], True)
    release = threading.Event()
    slow_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: "app",
        AXUIElementCopyAttributeValue=lambda *_a: (release.wait(timeout=1.5), [])[1],
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", slow_aps)
    nodes_to, trunc_to = macos_ax.capture_ax_tree_with_truncation(
        Rect(0, 0, 800, 600), root_hwnd=1001, time_budget_sec=0.05
    )
    release.set()
    assert nodes_to == []
    assert trunc_to is True


def test_try_ax_set_value_and_background_click_and_popup_pid_compat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 try_ax_set_value 双向位置参数、background_click_ax 默认坐标及 pid= 关键字兼容。"""
    set_calls: list[Any] = []
    press_calls: list[Any] = []

    edit_elem = _make_ax_elem(
        {
            "AXRole": "AXTextField",
            "AXTitle": "输入框",
            "AXIdentifier": "inp_1",
            "AXPosition": (20, 20),
            "AXSize": (200, 32),
            "AXValue": "",
        }
    )
    btn_elem = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "提交",
            "AXIdentifier": "btn_submit",
            "AXPosition": (50, 80),
            "AXSize": (100, 36),
        }
    )
    win_elem = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXChildren": [edit_elem, btn_elem],
        }
    )
    app_elem = _make_ax_elem({"AXWindows": [win_elem], "AXChildren": []})

    fake_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: app_elem,
        AXUIElementCopyAttributeValue=lambda el, attr, _out=None: (0, el._attrs.get(attr)),
        AXUIElementSetAttributeValue=lambda _el, _attr, val: set_calls.append(val) or 0,
        AXUIElementPerformAction=lambda _el, act: press_calls.append(act) or 0,
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=301, rect=Rect(0, 0, 800, 600)),
    )
    monkeypatch.setattr(macos_quartz, "get_virtual_screen_rect_macos", lambda: Rect(0, 0, 1920, 1080))

    edit_node = UiaNode(
        ref_id="e1",
        role="Edit",
        name="输入框",
        automation_id="inp_1",
        bbox=[25.0, 33.3, 275.0, 86.7],
        center=[150.0, 60.0],
        physical_rect=Rect(20, 20, 220, 52),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )
    btn_node = UiaNode(
        ref_id="e2",
        role="Button",
        name="提交",
        automation_id="btn_submit",
        bbox=[62.5, 133.3, 187.5, 193.3],
        center=[125.0, 163.3],
        physical_rect=Rect(50, 80, 150, 116),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )

    # 旧顺序: (text, ref_node, target_hwnd, clear_before_typing)
    assert macos_ax.try_ax_set_value("old-order", edit_node, 1001, False) is True
    # 新上层顺序: (target_hwnd, ref_node, text, clear_before_typing)
    assert macos_ax.try_ax_set_value(1001, edit_node, "new-order", True) is True
    assert set_calls == ["old-order", "new-order"]

    # background_click_ax 未传 phys_x/phys_y 时自动从 ref_node.physical_rect 取中心点
    ok, reason = macos_ax.background_click_ax(1001, btn_node)
    assert ok is True
    assert reason == "ax_press"
    assert press_calls == ["AXPress"]

    # capture_same_pid_popup_nodes_macos 支持 pid= 关键字
    popup_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "弹出菜单项",
            "AXPosition": (60, 40),
            "AXSize": (120, 24),
        }
    )
    popup_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (55, 35),
            "AXSize": (140, 50),
            "AXChildren": [popup_mi],
        }
    )
    app_elem._attrs["AXChildren"] = [popup_menu]
    popup_nodes = macos_ax.capture_same_pid_popup_nodes_macos(pid=301, exclude_hwnd=1001)
    assert any(n.name == "弹出菜单项" for n in popup_nodes)


def test_quartz_clicks_on_step_and_suppress_self_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 click_physical_macos(clicks=)、drag/swipe on_step 回调与 Esc 自抑制上下文。"""
    fake_q = _make_quartz_mock()
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz.time, "sleep", lambda _s: None)

    # 1. clicks=2 应触发双击 click_state=2
    macos_quartz.click_physical_macos(100, 200, clicks=2)
    click_states = [ev[1][2].get(1) for ev in fake_q._events if ev[0] == "mouse"]
    assert 2 in click_states

    # 2. drag_physical_macos 与 swipe_physical_macos on_step（即使抛异常也应继续并松开鼠标）
    drag_steps: list[tuple[int, int]] = []

    def _drag_cb(ix: int, iy: int) -> None:
        drag_steps.append((ix, iy))
        if len(drag_steps) == 3:
            raise RuntimeError("ignore cb error")

    fake_q._events.clear()
    macos_quartz.drag_physical_macos(0, 0, 100, 50, duration_ms=50, on_step=_drag_cb)
    assert len(drag_steps) == 10
    assert drag_steps[-1] == (100, 50)
    assert fake_q._events[-1][1][0][0] == fake_q.kCGEventLeftMouseUp

    swipe_steps: list[tuple[int, int]] = []
    fake_q._events.clear()
    macos_quartz.swipe_physical_macos(10, 10, 210, 110, duration_ms=90, on_step=lambda x, y: swipe_steps.append((x, y)))
    assert len(swipe_steps) == 16
    assert swipe_steps[-1] == (210, 110)
    assert fake_q._events[-1][1][0][0] == fake_q.kCGEventLeftMouseUp

    # 3. send_hotkey_macos 含 esc 时自动包裹 suppress_self_escape
    suppress_log: list[str] = []

    class _FakeFailsafe:
        @contextmanager
        def suppress_self_escape(self):
            suppress_log.append("enter")
            try:
                yield
            finally:
                suppress_log.append("exit")

    fs = _FakeFailsafe()
    macos_quartz.send_hotkey_macos(["cmd", "a"], failsafe=fs)
    assert suppress_log == []

    macos_quartz.send_hotkey_macos(["esc"], failsafe=fs)
    assert suppress_log == ["enter", "exit"]


# ---------------------------------------------------------------------------
# 2. 性能缓存、Retina SCK、组合热键与最小化恢复
# ---------------------------------------------------------------------------


def test_is_pid_root_cache_and_monkeypatch_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    """_is_pid_root 应命中缓存、避免重复子进程，并在不同 check_output mock 间完全隔离。"""
    macos_quartz.clear_pid_root_cache()

    calls_a: list[list[str]] = []

    def _mock_a(cmd: list[str], **_kwargs: Any) -> str:
        calls_a.append(cmd)
        return "0\n" if cmd[-1] == "9001" else "501\n"

    monkeypatch.setattr(macos_quartz.subprocess, "check_output", _mock_a)
    assert macos_quartz._is_pid_root(9001) is True
    assert macos_quartz._is_pid_root(9001) is True
    assert macos_quartz._is_pid_root(9002) is False
    assert len(calls_a) == 2

    # 更换 check_output mock 后绝不误命中旧缓存
    calls_b: list[list[str]] = []

    def _mock_b(cmd: list[str], **_kwargs: Any) -> str:
        calls_b.append(cmd)
        return "501\n"

    monkeypatch.setattr(macos_quartz.subprocess, "check_output", _mock_b)
    assert macos_quartz._is_pid_root(9001) is False
    assert len(calls_b) == 1

    # 自身 PID 在未 monkeypatch check_output 时直接通过 os.geteuid 判断，零子进程
    monkeypatch.undo()
    macos_quartz.clear_pid_root_cache()
    orig_fn = macos_quartz.subprocess.check_output
    assert macos_quartz._ORIG_CHECK_OUTPUT is orig_fn
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    assert macos_quartz._is_pid_root(os.getpid()) is True
    monkeypatch.setattr(os, "geteuid", lambda: 501, raising=False)
    assert macos_quartz._is_pid_root(os.getpid()) is False


def test_screencapturekit_retina_2x_and_hotkey_combo_and_minimized_restore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 ScreenCaptureKit Retina 2x 尺寸、组合热键按下检测及最小化窗口恢复。"""
    # 1. ScreenCaptureKit Retina 2x
    recorded_cfg: dict[str, int] = {}

    class _Cfg:
        def init(self) -> _Cfg:
            return self

        def setShowsCursor_(self, _v: bool) -> None:
            pass

        def setCapturesAudio_(self, _v: bool) -> None:
            pass

        def setWidth_(self, w: int) -> None:
            recorded_cfg["w"] = w

        def setHeight_(self, h: int) -> None:
            recorded_cfg["h"] = h

    sc_win = SimpleNamespace(
        windowID=lambda: 777,
        frame=lambda: {"X": 0, "Y": 0, "Width": 500, "Height": 300},
        pointPixelScale=lambda: 2.0,
    )
    sck = SimpleNamespace(
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=lambda _a, _b, cb: cb(
                SimpleNamespace(windows=lambda: [sc_win]), None
            )
        ),
        SCContentFilter=SimpleNamespace(
            alloc=lambda: SimpleNamespace(initWithDesktopIndependentWindow_=lambda w: w)
        ),
        SCStreamConfiguration=SimpleNamespace(alloc=lambda: _Cfg()),
        SCScreenshotManager=SimpleNamespace(
            captureImageWithFilter_configuration_completionHandler_=lambda _f, _c, cb: cb("img", None)
        ),
    )
    bgra = bytes([10, 20, 30, 255] * 4)
    fake_q = _make_quartz_mock()
    fake_q.CGPreflightScreenCaptureAccess = lambda: True
    fake_q.CGImageGetWidth = lambda _i: 2
    fake_q.CGImageGetHeight = lambda _i: 2
    fake_q.CGImageGetBytesPerRow = lambda _i: 8
    fake_q.CGImageGetDataProvider = lambda _i: "p"
    fake_q.CGDataProviderCopyData = lambda _p: bgra

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "ScreenCaptureKit", sck)
    img = macos_quartz._try_screencapturekit_window_image(777)
    assert img is not None
    assert recorded_cfg == {"w": 1000, "h": 600}

    # 2. 组合热键检测
    pressed_codes = {0x3B, 0x3A, 0x35}  # ctrl + alt + esc
    fake_q.CGEventSourceKeyState = lambda _state, kc: kc in pressed_codes
    assert macos_quartz.is_hotkey_pressed_macos("ctrl+alt+esc") is True
    assert macos_quartz.is_hotkey_pressed_macos("cmd+alt+esc") is False

    # 3. 最小化窗口恢复（AXMinimized=True -> False -> AXRaise）
    ops: list[tuple[str, Any]] = []
    min_win = _make_ax_elem({"AXRole": "AXWindow", "AXMinimized": True})
    app_elem = _make_ax_elem({"AXWindows": [min_win]})
    fake_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: app_elem,
        AXUIElementCopyAttributeValue=lambda el, attr, _out=None: (0, el._attrs.get(attr)),
        AXUIElementSetAttributeValue=lambda _el, attr, val: ops.append(("set", (attr, val))) or 0,
        AXUIElementPerformAction=lambda _el, act: ops.append(("act", act)) or 0,
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    assert macos_ax.raise_ax_window(420, 1001) is True
    assert ops == [("set", ("AXMinimized", False)), ("act", "AXRaise")]


# ---------------------------------------------------------------------------
# 3. 中文字体、副屏坐标、光标象限翻转、macOS PiP 与 Helper 防阻塞
# ---------------------------------------------------------------------------


def test_load_ui_font_prefers_macos_cjk_fonts(monkeypatch: pytest.MonkeyPatch) -> None:
    """darwin 平台应优先加载 PingFang 等内置中文字体路径。"""
    overlay_hud._load_ui_font.cache_clear()
    probed: list[str] = []

    def _fake_exists(p: str) -> bool:
        probed.append(p)
        return p == "/System/Library/Fonts/PingFang.ttc"

    monkeypatch.setattr(overlay_hud.sys, "platform", "darwin")
    monkeypatch.setattr(overlay_hud.os.path, "exists", _fake_exists)
    monkeypatch.setattr(
        overlay_hud.ImageFont,
        "truetype",
        lambda path, size, index=0: ("mock_font", path, size, index),
    )

    font = overlay_hud._load_ui_font(24)
    assert font == ("mock_font", "/System/Library/Fonts/PingFang.ttc", 24, 0)
    assert probed == ["/System/Library/Fonts/PingFang.ttc"]
    overlay_hud._load_ui_font.cache_clear()


def test_secondary_monitor_y_flip_and_cursor_quadrant_and_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证副屏 Y 轴按主屏 screens()[0] 翻转、光标边缘象限自动翻转及便捷函数单例共享。"""
    created_windows: list[Any] = []

    class _FakeWin:
        def __init__(self, rect: Any, *_a: Any) -> None:
            self.rect = rect

        def setOpaque_(self, _v: bool) -> None:
            pass

        def setBackgroundColor_(self, _c: Any) -> None:
            pass

        def setHasShadow_(self, _v: bool) -> None:
            pass

        def setIgnoresMouseEvents_(self, _v: bool) -> None:
            pass

        def setLevel_(self, _l: int) -> None:
            pass

        def setCollectionBehavior_(self, _b: int) -> None:
            pass

        def setSharingType_(self, _s: int) -> None:
            pass

        def setContentView_(self, _v: Any) -> None:
            pass

        def setFrame_display_(self, rect: Any, _d: bool) -> None:
            self.rect = rect

        def orderFrontRegardless(self) -> None:
            pass

        def orderOut_(self, _s: Any) -> None:
            pass

        def close(self) -> None:
            pass

    def _make_win(r: Any, *_a: Any) -> _FakeWin:
        w = _FakeWin(r)
        created_windows.append(w)
        return w

    # 主屏 (0,0)-(1512,982)，副屏在右侧高度 1080（Cocoa origin=(1512, -98) => 全局左上角 top=0）
    primary_scr = SimpleNamespace(
        frame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=0.0),
            size=SimpleNamespace(width=1512.0, height=982.0),
        ),
        visibleFrame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=60.0),
            size=SimpleNamespace(width=1512.0, height=897.0),
        ),
        backingScaleFactor=lambda: 2.0,
    )
    secondary_scr = SimpleNamespace(
        frame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=1512.0, y=-98.0),
            size=SimpleNamespace(width=1920.0, height=1080.0),
        ),
        visibleFrame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=1512.0, y=-98.0),
            size=SimpleNamespace(width=1920.0, height=1080.0),
        ),
        backingScaleFactor=lambda: 1.0,
    )

    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.NSWindowStyleMaskBorderless = 0
    fake_appkit.NSBackingStoreBuffered = 2
    fake_appkit.NSStatusWindowLevel = 25
    fake_appkit.NSWindowSharingNone = 0
    fake_appkit.NSMakeRect = lambda x, y, w, h: SimpleNamespace(
        origin=SimpleNamespace(x=float(x), y=float(y)),
        size=SimpleNamespace(width=float(w), height=float(h)),
    )
    fake_appkit.NSMakeSize = lambda w, h: (w, h)
    fake_appkit.NSColor = SimpleNamespace(clearColor=lambda: "clear")
    fake_appkit.NSWindow = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithContentRect_styleMask_backing_defer_=_make_win)
    )
    fake_appkit.NSImageView = SimpleNamespace(
        alloc=lambda: SimpleNamespace(
            initWithFrame_=lambda f: SimpleNamespace(
                setFrame_=lambda _f: None, setImage_=lambda _i: None, setImageScaling_=lambda _m: None
            )
        )
    )
    fake_appkit.NSData = SimpleNamespace(dataWithBytes_length_=lambda b, _n: b)
    fake_appkit.NSImage = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithData_=lambda _d: SimpleNamespace(setSize_=lambda _s: None))
    )
    # 模拟当前焦点屏为副屏 secondary_scr，但 Cocoa 原点依然位于 screens()[0] (height=982)
    fake_appkit.NSScreen = SimpleNamespace(
        screens=lambda: [primary_scr, secondary_scr],
        mainScreen=lambda: secondary_scr,
    )
    fake_quartz = types.ModuleType("Quartz")
    fake_quartz.CGSessionCopyCurrentDictionary = lambda: {"kCGSessionOnConsoleKey": True}
    backend = _MacOSBackend(appkit=fake_appkit, quartz=fake_quartz, apphelper=None)

    assert _screen_height_for_flip(fake_appkit, Rect(1512, 0, 3432, 1080)) == 982.0

    # 记录 build_agent_cursor_image 收到的 quadrant 参数
    seen_quadrants: list[str] = []
    orig_build = macos_overlay.build_agent_cursor_image

    def _spy_build(label: str = "", **kwargs: Any):
        seen_quadrants.append(kwargs.get("quadrant", "br"))
        return orig_build(label, **kwargs)

    monkeypatch.setattr(macos_overlay, "build_agent_cursor_image", _spy_build)

    cursor = MacOSAgentCursorOverlay(idle_hide_sec=0.0, _backend=backend)
    # 贴近副屏右下角 (3410, 1060)，应自动翻转到 tl 象限，且 Cocoa Y 基于主屏 982 翻转
    cursor.move_immediate(3410, 1060, action_label="右下边缘", idle_ms=500)
    assert seen_quadrants[-1] == "tl"
    assert cursor.state == (3410, 1060, "右下边缘")
    # 验证全局左下角坐标系转换结果: cocoa_y = 982 - (top + h)
    cwin = created_windows[0]
    assert cwin.rect.origin.y < 0.0  # 副屏底部低于主屏底边，Cocoa Y 应为负值
    cursor.close()

    # 验证顶层便捷函数与单例共享
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: None)
    close_agent_cursor_macos()
    show_agent_cursor_macos(120, 220, "左键点击", idle_ms=800)
    ov = macos_overlay._DEFAULT_MACOS_CURSOR_OVERLAY
    assert ov is not None and ov.state == (120, 220, "左键点击")
    move_agent_cursor_immediate_macos(300, 400, "拖拽中")
    assert ov.state == (300, 400, "拖拽中")
    hide_agent_cursor_macos()
    assert ov.is_visible() is False
    close_agent_cursor_macos()


def test_macos_pip_captures_hwnd_and_downscales_for_helper_ipc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MacOSPiPOverlay 在 frame=None 且 hwnd>0 时应抓屏并缩放超大画面后发送 Helper IPC。"""
    cap_calls: list[int] = []

    def _fake_capture(hwnd: int) -> Image.Image:
        cap_calls.append(hwnd)
        return Image.new("RGB", (2560, 1600), (20, 160, 240))

    monkeypatch.setattr(macos_quartz, "capture_window_quartz", _fake_capture)

    sent_payloads: list[dict[str, Any]] = []
    spy_client = SimpleNamespace(
        send=lambda payload: sent_payloads.append(payload) or True,
        send_if_running=lambda payload: sent_payloads.append(payload) or True,
    )
    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.__file__ = "/real/AppKit.py"
    fake_appkit.NSWindowSharingNone = 0
    fake_quartz = types.ModuleType("Quartz")
    fake_quartz.__file__ = "/real/Quartz.py"
    fake_backend = _MacOSBackend(appkit=fake_appkit, quartz=fake_quartz, apphelper=None)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("AGYUSE_MACOS_HUD_HELPER", raising=False)
    monkeypatch.setenv("AGYUSE_ALLOW_HELPER_IN_PYTEST", "1")
    monkeypatch.setattr(macos_overlay, "_ORIGINAL_GET_MACOS_BACKEND", lambda: fake_backend)
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", macos_overlay._ORIGINAL_GET_MACOS_BACKEND)
    monkeypatch.setattr(macos_overlay, "_get_hud_helper_client", lambda: spy_client)

    pip = MacOSPiPOverlay(idle_timeout_sec=0.0, card_width=312, card_height=204)
    pip.update_preview(1001, process_name="Safari", action_status="观察中")

    assert cap_calls == [1001]
    assert len(sent_payloads) == 1
    payload = sent_payloads[0]
    assert payload["cmd"] == "pip_update"
    raw = base64.b64decode(payload["frame_b64"])
    with Image.open(io.BytesIO(raw)) as dec:
        # 2560x1600 等比缩小到 max(312*2, 640) = 640x400
        assert dec.size == (640, 400)


def test_helper_frame_coalescing_and_main_thread_idle_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 Helper 连续帧合并（丢弃中间旧帧）及 _in_helper 主线程空闲超时安全隐藏。"""
    # 1. 纯函数合并语义测试
    batch = [
        {"cmd": "cursor_move", "x": 10, "y": 10},
        {"cmd": "cursor_move", "x": 20, "y": 20},
        {"cmd": "cursor_move", "x": 30, "y": 30},
        {"cmd": "pip_update", "process_name": "A", "frame_b64": "OLD_FRAME"},
        {"cmd": "pip_update", "process_name": "A", "frame_b64": "NEW_FRAME"},
        {"cmd": "pip_update", "process_name": "A", "action_status": "step2", "frame_b64": None},
        {"cmd": "hud_show", "status_text": "hi"},
        {"cmd": "cursor_move", "x": 40, "y": 40},
    ]
    coalesced = _coalesce_commands(batch)
    assert [c["cmd"] for c in coalesced if c is not None] == [
        "cursor_move",
        "pip_update",
        "hud_show",
        "cursor_move",
    ]
    assert coalesced[0]["x"] == 30
    assert coalesced[1]["action_status"] == "step2"
    assert coalesced[1]["frame_b64"] == "NEW_FRAME"
    assert coalesced[3]["x"] == 40

    # 2. run_helper 端到端验证：不解码被合并的旧 pip 帧，并在主线程完成 _in_helper 自动隐藏
    decoded_frames: list[str] = []
    monkeypatch.setattr(
        macos_hud_helper,
        "_decode_png_b64",
        lambda b64: decoded_frames.append(str(b64)) or Image.new("RGBA", (16, 16), (0, 255, 0, 255)),
    )

    lines = [
        json.dumps({"cmd": "cursor_move", "x": 1, "y": 1, "idle_sec": 0.08}) + "\n",
        json.dumps({"cmd": "cursor_move", "x": 2, "y": 2, "idle_sec": 0.08}) + "\n",
        json.dumps({"cmd": "pip_update", "process_name": "App", "frame_b64": "FRAME_1"}) + "\n",
        json.dumps({"cmd": "pip_update", "process_name": "App", "frame_b64": "FRAME_2"}) + "\n",
    ]

    class _Stream:
        def __init__(self) -> None:
            self._idx = 0
            self._gate = threading.Event()

        def readline(self) -> str:
            if self._idx < len(lines):
                val = lines[self._idx]
                self._idx += 1
                return val
            # 等待 0.22s 让主循环完成空闲超时检查后发送 shutdown
            self._gate.wait(timeout=0.22)
            return json.dumps({"cmd": "shutdown"}) + "\n"

    # 禁止 _in_helper 模式创建后台 Timer
    timer_calls: list[Any] = []
    monkeypatch.setattr(macos_overlay.threading, "Timer", lambda *a, **kw: timer_calls.append(a))
    monkeypatch.setattr(pip_overlay.threading, "Timer", lambda *a, **kw: timer_calls.append(a))
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: None)

    fake_appkit = SimpleNamespace(
        NSApplication=SimpleNamespace(
            sharedApplication=lambda: SimpleNamespace(
                setActivationPolicy_=lambda _p: None,
                finishLaunching=lambda: None,
                nextEventMatchingMask_untilDate_inMode_dequeue_=lambda *_a: (
                    time.sleep(0.02),
                    None,
                )[1],
                sendEvent_=lambda _e: None,
            )
        ),
        NSApplicationActivationPolicyAccessory=1,
        NSEventMaskAny=0xFFFF,
        NSDefaultRunLoopMode="NSDefaultRunLoopMode",
        NSDate=SimpleNamespace(dateWithTimeIntervalSinceNow_=lambda s: s, distantPast=lambda: 0.0),
    )

    rt = HelperRuntime()
    # 先验证 _in_helper 实例的超时检查在主线程安全触发
    hud_in_helper = MacOSOverlayHUD(idle_hide_sec=0.05, _in_helper=True)
    hud_in_helper.show("helper hud")
    assert hud_in_helper.is_visible() is True
    time.sleep(0.08)
    assert hud_in_helper.check_idle_timeout() is True
    assert hud_in_helper.is_visible() is False

    ann_in_helper = MacOSAnnotationOverlay(default_duration_ms=200, _in_helper=True)
    ann_in_helper.show(Rect(10, 10, 50, 50), duration_ms=200)
    assert ann_in_helper.is_visible() is True
    assert ann_in_helper.check_idle_timeout(now=time.monotonic() + 1.0) is True
    assert ann_in_helper.is_visible() is False

    pip_in_helper = MacOSPiPOverlay(idle_timeout_sec=0.05, _in_helper=True)
    pip_in_helper.update_preview(0, process_name="Notes")
    assert pip_in_helper.is_visible() is True
    assert pip_in_helper.check_idle_timeout(now=time.monotonic() + 1.0) is True
    assert pip_in_helper.is_visible() is False

    exit_code = run_helper(
        stdin_stream=_Stream(),
        appkit=fake_appkit,
        runtime=rt,
        poll_interval_sec=0.02,
    )
    assert exit_code == 0
    assert timer_calls == []
    assert rt.cursor is not None
    assert rt.cursor.is_visible() is False
    # run_helper 批量队列中 FRAME_1 若与 FRAME_2 同批到达则仅解码 FRAME_2；最多只包含最后帧
    assert "FRAME_2" in decoded_frames
    assert len(decoded_frames) <= 2
