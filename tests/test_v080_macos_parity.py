"""v0.8.0 macOS 菜单穿透、ScreenCaptureKit 截图与热感知对等专项单元测试（零桌面副作用）。"""

from __future__ import annotations

import sys
import threading
import time
from collections.abc import Mapping
from types import SimpleNamespace

import pytest
from PIL import Image

from agyuse import macos_ax, macos_quartz
from agyuse.dpi import Rect
from agyuse.hot_state import (
    EVENT_OBJECT_LOCATIONCHANGE,
    EVENT_SYSTEM_FOREGROUND,
    HotObservationCache,
    _MacOSWindowStateDriver,
)
from agyuse.uia import UiaNode

pytestmark = pytest.mark.unit


def _make_ax_elem(attrs: dict) -> SimpleNamespace:
    return SimpleNamespace(_attrs=attrs)


def _make_bgra_quartz_mock(
    *,
    fallback_rgb: tuple[int, int, int] = (30, 20, 10),
    sck_rgb: tuple[int, int, int] = (200, 100, 50),
) -> SimpleNamespace:
    """构造支持 CGImage 转换和 CGWindowListCreateImage 计数器的 Quartz Mock。"""
    fallback_bytes = bytes([fallback_rgb[2], fallback_rgb[1], fallback_rgb[0], 255] * 4)
    sck_bytes = bytes([sck_rgb[2], sck_rgb[1], sck_rgb[0], 255] * 4)
    calls = {"legacy": 0}

    def _legacy_create(_r, _o, wid, _io):
        calls["legacy"] += 1
        return "legacy-cgimg" if wid == 1001 else None

    return SimpleNamespace(
        _calls=calls,
        CGRectNull=((0, 0), (0, 0)),
        kCGWindowListOptionIncludingWindow=8,
        kCGWindowImageBoundsIgnoreFraming=1,
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        CGWindowListCreateImage=_legacy_create,
        CGImageGetWidth=lambda _img: 2,
        CGImageGetHeight=lambda _img: 2,
        CGImageGetBytesPerRow=lambda _img: 8,
        CGImageGetDataProvider=lambda img: f"prov:{img}",
        CGDataProviderCopyData=lambda prov: sck_bytes if prov == "prov:sck-cgimg" else fallback_bytes,
    )


def _make_sample_node(name: str = "保存") -> UiaNode:
    return UiaNode(
        ref_id="e1",
        role="Button",
        name=name,
        automation_id="btn_save",
        bbox=[10.0, 20.0, 110.0, 60.0],
        center=[60.0, 40.0],
        physical_rect=Rect(10, 20, 110, 60),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )


# ---------------------------------------------------------------------------
# 1. macOS 菜单穿透与同 PID 弹出层采集测试
# ---------------------------------------------------------------------------


def test_capture_ax_tree_penetrates_menubar_and_top_level_popups(monkeypatch: pytest.MonkeyPatch) -> None:
    """capture_ax_tree 应穿透已展开 AXMenuBar/AXExtrasMenuBar 子菜单与顶层右键菜单/Popover，同时跳过未展开菜单。"""
    # 屏幕虚拟范围 (0, 0, 1920, 1080)，目标主窗口在屏幕右下，故意不与顶部菜单栏相交
    monkeypatch.setattr(macos_quartz, "get_virtual_screen_rect_macos", lambda: Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=420, rect=Rect(500, 400, 1300, 900)),
    )

    main_btn = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "主窗口按钮",
            "AXPosition": (550, 450),
            "AXSize": (120, 36),
        }
    )
    main_win = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (500, 400),
            "AXSize": (800, 500),
            "AXChildren": [main_btn],
        }
    )

    # 顶部菜单栏：“文件”已展开（子 AXMenu 有非零可见尺寸）；“编辑”未展开（子 AXMenu 尺寸为 0x0）
    open_mi_new = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "新建标签页",
            "AXPosition": (60, 30),
            "AXSize": (160, 24),
        }
    )
    open_mi_hidden = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "隐藏菜单项",
            "AXPosition": (60, 56),
            "AXSize": (160, 24),
            "AXHidden": True,
        }
    )
    open_file_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (55, 25),
            "AXSize": (180, 90),
            "AXChildren": [open_mi_new, open_mi_hidden],
        }
    )
    mb_file = _make_ax_elem(
        {
            "AXRole": "AXMenuBarItem",
            "AXTitle": "文件",
            "AXPosition": (55, 0),
            "AXSize": (50, 24),
            "AXChildren": [open_file_menu],
        }
    )

    closed_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "不应出现_未展开编辑项",
            "AXPosition": (110, 30),
            "AXSize": (120, 22),
        }
    )
    closed_edit_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (110, 25),
            "AXSize": (0, 0),
            "AXChildren": [closed_mi],
        }
    )
    mb_edit = _make_ax_elem(
        {
            "AXRole": "AXMenuBarItem",
            "AXTitle": "编辑",
            "AXPosition": (110, 0),
            "AXSize": (50, 24),
            "AXChildren": [closed_edit_menu],
        }
    )
    menu_bar = _make_ax_elem({"AXRole": "AXMenuBar", "AXChildren": [mb_file, mb_edit]})

    # Extras 菜单栏已展开一项
    extras_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "状态栏同步",
            "AXPosition": (1600, 30),
            "AXSize": (140, 24),
        }
    )
    extras_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (1595, 25),
            "AXSize": (150, 40),
            "AXChildren": [extras_mi],
        }
    )
    extras_item = _make_ax_elem({"AXRole": "AXMenuBarItem", "AXChildren": [extras_menu]})
    extras_bar = _make_ax_elem({"AXRole": "AXMenuBar", "AXChildren": [extras_item]})

    # 顶层右键上下文菜单与 AXPopover（位于应用 AXChildren 下）
    ctx_item = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "复制链接地址",
            "AXPosition": (600, 500),
            "AXSize": (150, 24),
        }
    )
    ctx_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (595, 495),
            "AXSize": (160, 60),
            "AXChildren": [ctx_item],
        }
    )
    popover_btn = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "确认悬浮操作",
            "AXPosition": (820, 420),
            "AXSize": (100, 28),
        }
    )
    popover = _make_ax_elem(
        {
            "AXRole": "AXPopover",
            "AXPosition": (810, 410),
            "AXSize": (140, 60),
            "AXChildren": [popover_btn],
        }
    )

    app_elem = _make_ax_elem(
        {
            "AXWindows": [main_win],
            "AXMenuBar": menu_bar,
            "AXExtrasMenuBar": extras_bar,
            "AXChildren": [ctx_menu, popover],
        }
    )

    fake_aps = SimpleNamespace(
        _AXUIElementGetWindow=lambda elem, _out=None: (0, 1001 if elem is main_win else 0),
        AXUIElementCreateApplication=lambda _pid: app_elem,
        AXUIElementCopyAttributeValue=lambda elem, attr, _out=None: (0, elem._attrs.get(attr)),
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)

    nodes = macos_ax.capture_ax_tree_macos(
        Rect(500, 400, 1300, 900),
        root_hwnd=1001,
        max_nodes=50,
        max_depth=8,
    )
    names = {n.name for n in nodes}
    assert "主窗口按钮" in names
    assert "新建标签页" in names
    assert "状态栏同步" in names
    assert "复制链接地址" in names
    assert "确认悬浮操作" in names
    assert "隐藏菜单项" not in names
    assert "不应出现_未展开编辑项" not in names


def test_capture_same_pid_popup_nodes_macos_filters_and_collects_dialogs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """capture_same_pid_popup_nodes_macos 应采集可见菜单项与新弹出对话框/Sheet，并排除 exclude_hwnd 原主窗。"""
    monkeypatch.setattr(macos_quartz, "get_virtual_screen_rect_macos", lambda: Rect(0, 0, 1920, 1080))

    main_btn = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "原窗口普通按钮",
            "AXPosition": (120, 120),
            "AXSize": (100, 30),
        }
    )
    attached_sheet_btn = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "挂靠Sheet确定",
            "AXPosition": (200, 150),
            "AXSize": (80, 28),
        }
    )
    attached_sheet = _make_ax_elem(
        {
            "AXRole": "AXSheet",
            "AXPosition": (180, 130),
            "AXSize": (300, 160),
            "AXChildren": [attached_sheet_btn],
        }
    )
    main_win = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (100, 100),
            "AXSize": (800, 600),
            "AXChildren": [main_btn, attached_sheet],
        }
    )

    popup_dialog_btn = _make_ax_elem(
        {
            "AXRole": "AXButton",
            "AXTitle": "另存为按钮",
            "AXPosition": (350, 260),
            "AXSize": (90, 32),
        }
    )
    popup_dialog = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXSubrole": "AXDialog",
            "AXPosition": (300, 200),
            "AXSize": (400, 250),
            "AXChildren": [popup_dialog_btn],
        }
    )

    visible_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "导出 PDF",
            "AXPosition": (70, 30),
            "AXSize": (140, 22),
        }
    )
    offscreen_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "屏幕外菜单项",
            "AXPosition": (-500, -500),
            "AXSize": (140, 22),
        }
    )
    zero_size_mi = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "零尺寸菜单项",
            "AXPosition": (70, 55),
            "AXSize": (0, 22),
        }
    )
    open_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (65, 25),
            "AXSize": (150, 80),
            "AXChildren": [visible_mi, offscreen_mi, zero_size_mi],
        }
    )
    mb_item = _make_ax_elem({"AXRole": "AXMenuBarItem", "AXChildren": [open_menu]})
    menu_bar = _make_ax_elem({"AXRole": "AXMenuBar", "AXChildren": [mb_item]})

    app_elem = _make_ax_elem(
        {
            "AXWindows": [main_win, popup_dialog],
            "AXMenuBar": menu_bar,
            "AXChildren": [],
        }
    )

    def _get_wid(elem, _out=None):
        if elem is main_win:
            return (0, 1001)
        if elem is popup_dialog:
            return (0, 2002)
        return (0, 0)

    fake_aps = SimpleNamespace(
        _AXUIElementGetWindow=_get_wid,
        AXUIElementCreateApplication=lambda _pid: app_elem,
        AXUIElementCopyAttributeValue=lambda elem, attr, _out=None: (0, elem._attrs.get(attr)),
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)

    nodes = macos_ax.capture_same_pid_popup_nodes_macos(
        target_pid=420,
        exclude_hwnd=1001,
        max_nodes=80,
        time_budget_sec=0.35,
    )
    names = {n.name for n in nodes}
    assert "导出 PDF" in names
    assert "另存为按钮" in names
    assert "挂靠Sheet确定" in names
    assert "原窗口普通按钮" not in names
    assert "屏幕外菜单项" not in names
    assert "零尺寸菜单项" not in names


def test_capture_same_pid_popup_nodes_macos_timeout_and_error_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超时熔断与异常场景下应安全静默返回空列表。"""
    assert macos_ax.capture_same_pid_popup_nodes_macos(0) == []

    release_evt = threading.Event()
    fake_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: "app-elem",
        AXUIElementCopyAttributeValue=lambda *_a: (release_evt.wait(timeout=1.5), [])[1],
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)
    t0 = time.monotonic()
    res = macos_ax.capture_same_pid_popup_nodes_macos(888, time_budget_sec=0.06)
    elapsed = time.monotonic() - t0
    release_evt.set()
    assert res == []
    assert elapsed < 0.6

    bad_aps = SimpleNamespace(
        AXUIElementCreateApplication=lambda _pid: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", bad_aps)
    assert macos_ax.capture_same_pid_popup_nodes_macos(888) == []


# ---------------------------------------------------------------------------
# 2. ScreenCaptureKit 优先窗口截图与回退测试
# ---------------------------------------------------------------------------


def test_screencapturekit_priority_capture_and_no_legacy_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """macOS 14+ ScreenCaptureKit 可用并命中目标窗口时应优先使用，不触发旧版 CGWindowListCreateImage。"""
    fake_q = _make_bgra_quartz_mock(fallback_rgb=(30, 20, 10), sck_rgb=(210, 120, 40))

    class FakeFilter:
        def initWithDesktopIndependentWindow_(self, win):
            self.win = win
            return self

    class FakeConfig:
        def __init__(self) -> None:
            self.width = 0
            self.height = 0
            self.shows_cursor = True

        def init(self):
            return self

        def setShowsCursor_(self, v: bool) -> None:
            self.shows_cursor = v

        def setCapturesAudio_(self, _v: bool) -> None:
            pass

        def setWidth_(self, w: int) -> None:
            self.width = w

        def setHeight_(self, h: int) -> None:
            self.height = h

    fake_sc_win = SimpleNamespace(
        windowID=lambda: 1001,
        frame=lambda: {"X": 0, "Y": 0, "Width": 800, "Height": 600},
    )
    fake_content = SimpleNamespace(windows=lambda: [fake_sc_win])
    fake_sck = SimpleNamespace(
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=lambda _ex, _on, cb: cb(
                fake_content, None
            )
        ),
        SCContentFilter=SimpleNamespace(alloc=lambda: FakeFilter()),
        SCStreamConfiguration=SimpleNamespace(alloc=lambda: FakeConfig()),
        SCScreenshotManager=SimpleNamespace(
            captureImageWithFilter_configuration_completionHandler_=lambda _flt, _cfg, cb: cb(
                "sck-cgimg", None
            )
        ),
    )

    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "ScreenCaptureKit", fake_sck)

    img = macos_quartz.capture_window_macos(1001)
    assert isinstance(img, Image.Image)
    assert img.mode == "RGB"
    assert img.getpixel((0, 0)) == (210, 120, 40)
    assert fake_q._calls["legacy"] == 0


def test_screencapturekit_missing_or_failure_falls_back_to_cgwindowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ScreenCaptureKit 缺失、无 SCScreenshotManager、未命中或回调报错时应无缝回退到 CGWindowListCreateImage。"""
    fake_q = _make_bgra_quartz_mock(fallback_rgb=(30, 20, 10))
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)

    # 场景 A：ScreenCaptureKit 未安装（或低于 macOS 14 无 SCScreenshotManager）
    monkeypatch.setattr(macos_quartz, "ScreenCaptureKit", SimpleNamespace(SCShareableContent=object()))
    assert macos_quartz._try_screencapturekit_window_image(1001) is None
    img_a = macos_quartz.capture_window_quartz(1001)
    assert img_a is not None and img_a.getpixel((0, 0)) == (30, 20, 10)
    assert fake_q._calls["legacy"] == 1

    # 场景 B：SCScreenshotManager 回调返回错误
    fake_sc_win = SimpleNamespace(windowID=lambda: 1001, frame=lambda: None)
    fake_sck_err = SimpleNamespace(
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=lambda _ex, _on, cb: cb(
                SimpleNamespace(windows=lambda: [fake_sc_win]), None
            )
        ),
        SCContentFilter=SimpleNamespace(
            alloc=lambda: SimpleNamespace(initWithDesktopIndependentWindow_=lambda w: w)
        ),
        SCStreamConfiguration=SimpleNamespace(alloc=lambda: SimpleNamespace(init=lambda: SimpleNamespace())),
        SCScreenshotManager=SimpleNamespace(
            captureImageWithFilter_configuration_completionHandler_=lambda _flt, _cfg, cb: cb(
                None, RuntimeError("capture denied")
            )
        ),
    )
    monkeypatch.setattr(macos_quartz, "ScreenCaptureKit", fake_sck_err)
    img_b = macos_quartz.capture_window_quartz(1001)
    assert img_b is not None and img_b.getpixel((0, 0)) == (30, 20, 10)
    assert fake_q._calls["legacy"] == 2

    # 场景 C：目标窗口 ID 不在 SCShareableContent 中
    assert macos_quartz._try_screencapturekit_window_image(9999) is None


# ---------------------------------------------------------------------------
# 3. _MacOSWindowStateDriver 热感知脏检测测试
# ---------------------------------------------------------------------------


def test_macos_window_state_driver_foreground_bounds_and_popup_dirty_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 _MacOSWindowStateDriver 检测前台切换、窗口尺寸/标题变化、弹出层增删与租约休眠。"""
    state = {
        "fg_pid": 100,
        "windows": [
            {
                "kCGWindowNumber": 1001,
                "kCGWindowOwnerPID": 100,
                "kCGWindowName": "文档A",
                "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 800, "Height": 600},
                "kCGWindowLayer": 0,
                "kCGWindowIsOnscreen": True,
            },
            {
                "kCGWindowNumber": 1002,
                "kCGWindowOwnerPID": 200,
                "kCGWindowName": "终端",
                "kCGWindowBounds": {"X": 100, "Y": 100, "Width": 600, "Height": 400},
                "kCGWindowLayer": 0,
                "kCGWindowIsOnscreen": True,
            },
        ],
    }

    fake_q = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        kCGWindowNumber="kCGWindowNumber",
        kCGWindowOwnerPID="kCGWindowOwnerPID",
        kCGWindowName="kCGWindowName",
        kCGWindowBounds="kCGWindowBounds",
        kCGWindowLayer="kCGWindowLayer",
        kCGWindowIsOnscreen="kCGWindowIsOnscreen",
        CGWindowListCopyWindowInfo=lambda _opts, _wid: [dict(w) for w in state["windows"]],
    )
    fake_ak = SimpleNamespace(
        NSWorkspace=SimpleNamespace(
            sharedWorkspace=lambda: SimpleNamespace(
                frontmostApplication=lambda: SimpleNamespace(
                    processIdentifier=lambda: state["fg_pid"]
                )
            )
        )
    )

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    driver = _MacOSWindowStateDriver(poll_interval_sec=0.015)
    cache = HotObservationCache(enable_win_events=True, hook_driver=driver)
    try:
        r1 = Rect(0, 0, 800, 600)
        r2 = Rect(100, 100, 700, 500)
        cache.put("hwnd:1001", hwnd=1001, target_rect=r1, nodes=[_make_sample_node("A")])
        cache.put("hwnd:1002", hwnd=1002, target_rect=r2, nodes=[_make_sample_node("B")])

        cache.touch_lease(lease_sec=2.0)
        assert cache.is_listener_active is True

        # 1. 弹出菜单层窗口出现（kCGWindowLayer != 0）：递增 dirty_generation
        prev_dirty = cache.dirty_generation
        state["windows"].insert(
            0,
            {
                "kCGWindowNumber": 9001,
                "kCGWindowOwnerPID": 100,
                "kCGWindowName": "PopupMenu",
                "kCGWindowBounds": {"X": 50, "Y": 25, "Width": 180, "Height": 120},
                "kCGWindowLayer": 101,
                "kCGWindowIsOnscreen": True,
            },
        )
        deadline = time.monotonic() + 0.6
        while cache.dirty_generation == prev_dirty and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cache.dirty_generation > prev_dirty
        assert cache.get_hwnd_generation(9001) >= 1

        # 弹出菜单层消失也应触发脏事件
        prev_dirty = cache.dirty_generation
        state["windows"].pop(0)
        deadline = time.monotonic() + 0.6
        while cache.dirty_generation == prev_dirty and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cache.dirty_generation > prev_dirty

        # 2. 窗口 1001 标题变化：仅使 hwnd=1001 缓存失效，不影响 hwnd=1002
        prev_dirty = cache.dirty_generation
        state["windows"][0]["kCGWindowName"] = "文档A - 已修改"
        deadline = time.monotonic() + 0.6
        while cache.dirty_generation == prev_dirty and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cache.get_if_fresh("hwnd:1001", hwnd=1001, target_rect=r1) is None
        assert cache.get_if_fresh("hwnd:1002", hwnd=1002, target_rect=r2) is not None

        # 3. 切换最前活跃窗口到 PID=200 (wid=1002)：递增 foreground_generation 并使全部缓存失效
        prev_fg = cache.foreground_generation
        state["fg_pid"] = 200
        state["windows"] = [state["windows"][1], state["windows"][0]]
        deadline = time.monotonic() + 0.6
        while cache.foreground_generation == prev_fg and time.monotonic() < deadline:
            time.sleep(0.01)
        assert cache.foreground_generation > prev_fg
        assert cache.get_if_fresh("hwnd:1002", hwnd=1002, target_rect=r2) is None

        cache.close()
        assert cache.is_listener_active is False
    finally:
        cache.close()


def test_macos_hot_cache_default_wiring_and_no_gui_degradation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """darwin 平台默认自动装配 _MacOSWindowStateDriver，无 GUI 会话时安全静默退化。"""
    fake_q = SimpleNamespace(
        CGWindowListCopyWindowInfo=lambda _opts, _wid: None,
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)

    # enable_win_events=False 显式禁用时不装配驱动
    disabled_cache = HotObservationCache(enable_win_events=False)
    try:
        disabled_cache.touch_lease(lease_sec=1.0)
        assert disabled_cache.is_listener_active is False
    finally:
        disabled_cache.close()

    # 默认启用时应装配 _MacOSWindowStateDriver，但 CGWindowListCopyWindowInfo 返回 None 时静默退化不抛异常
    cache = HotObservationCache()
    try:
        assert isinstance(cache._driver, _MacOSWindowStateDriver)
        cache.touch_lease(lease_sec=1.0)
        assert cache.is_listener_active is False
    finally:
        cache.close()


def test_macos_hot_cache_events_constants_used() -> None:
    """确认事件常量在测试模块契合预期值。"""
    assert EVENT_SYSTEM_FOREGROUND == 0x0003
    assert EVENT_OBJECT_LOCATIONCHANGE == 0x800B


def test_macos_ax_cycle_protection_in_menu_walk_and_find(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AXMenuBar / AXMenu 环引用与 _find_ax_element_in_window 环引用必须立即拦截不死循环。"""
    monkeypatch.setattr(macos_quartz, "get_virtual_screen_rect_macos", lambda: Rect(0, 0, 1920, 1080))
    monkeypatch.setattr(
        macos_quartz,
        "get_window_info_macos",
        lambda hwnd: SimpleNamespace(hwnd=hwnd, pid=420, rect=Rect(0, 0, 800, 600)),
    )

    menu_item = _make_ax_elem(
        {
            "AXRole": "AXMenuItem",
            "AXTitle": "环形菜单项",
            "AXPosition": (50, 30),
            "AXSize": (120, 24),
        }
    )
    open_menu = _make_ax_elem(
        {
            "AXRole": "AXMenu",
            "AXPosition": (40, 24),
            "AXSize": (160, 80),
            "AXChildren": [menu_item],
        }
    )
    mb_item = _make_ax_elem(
        {
            "AXRole": "AXMenuBarItem",
            "AXTitle": "文件",
            "AXPosition": (40, 0),
            "AXSize": (50, 24),
            "AXChildren": [open_menu],
        }
    )
    menu_bar = _make_ax_elem({"AXRole": "AXMenuBar", "AXChildren": [mb_item]})
    # 制造环引用：menu_item -> open_menu -> mb_item -> menu_bar，且 extras 指向同一 menu_bar
    menu_item._attrs["AXChildren"] = [open_menu, mb_item]
    open_menu._attrs["AXChildren"].append(menu_bar)
    main_win = _make_ax_elem(
        {
            "AXRole": "AXWindow",
            "AXPosition": (0, 0),
            "AXSize": (800, 600),
            "AXChildren": [menu_item],
        }
    )
    app_elem = _make_ax_elem(
        {
            "AXWindows": [main_win],
            "AXMenuBar": menu_bar,
            "AXExtrasMenuBar": menu_bar,
            "AXChildren": [open_menu],
        }
    )

    copy_calls = {"count": 0}

    def _copy_attr(elem, attr, _out=None):
        copy_calls["count"] += 1
        return (0, elem._attrs.get(attr))

    fake_aps = SimpleNamespace(
        _AXUIElementGetWindow=lambda elem, _out=None: (0, 1001 if elem is main_win else 0),
        AXUIElementCreateApplication=lambda _pid: app_elem,
        AXUIElementCopyAttributeValue=_copy_attr,
    )
    monkeypatch.setattr(macos_ax, "ApplicationServices", fake_aps)

    nodes = macos_ax.capture_ax_tree_macos(Rect(0, 0, 800, 600), root_hwnd=1001, max_nodes=30)
    assert any(n.name == "环形菜单项" for n in nodes)
    # 若无 visited 防环，会打满 hard_visit_limit(500+) 产生上千次属性查询
    assert copy_calls["count"] < 200

    # 验证 _find_ax_element_in_window 遇到自环时快速终止返回 None
    copy_calls["count"] = 0
    cyc_node = _make_ax_elem({"AXRole": "AXGroup", "AXTitle": "loop"})
    cyc_node._attrs["AXChildren"] = [cyc_node]
    cyc_app = _make_ax_elem({"AXWindows": [cyc_node]})
    fake_aps.AXUIElementCreateApplication = lambda _pid: cyc_app
    found = macos_ax._find_ax_element_in_window(
        fake_aps,
        pid=420,
        hwnd=1001,
        ref_node=_make_sample_node("不存在按钮"),
    )
    assert found is None
    assert copy_calls["count"] < 20


def test_screencapturekit_short_circuits_without_tcc_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无屏幕录制 TCC 权限时 ScreenCaptureKit 必须 < 1ms 立即短路，严禁触发异步等待。"""
    sck_calls = {"count": 0}
    fake_q = _make_bgra_quartz_mock(fallback_rgb=(11, 22, 33))
    fake_q.CGPreflightScreenCaptureAccess = lambda: False

    fake_sck = SimpleNamespace(
        SCShareableContent=SimpleNamespace(
            getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_=lambda *_a: (
                sck_calls.__setitem__("count", sck_calls["count"] + 1)
            )
        ),
        SCContentFilter=object(),
        SCStreamConfiguration=object(),
        SCScreenshotManager=object(),
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "ScreenCaptureKit", fake_sck)

    t0 = time.monotonic()
    res = macos_quartz._try_screencapturekit_window_image(1001)
    elapsed = time.monotonic() - t0
    assert res is None
    assert sck_calls["count"] == 0
    assert elapsed < 0.05


def test_macos_window_state_driver_accepts_non_dict_mapping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PyObjC NSDictionary 不是 dict 子类；_MacOSWindowStateDriver 必须基于 Mapping 兼容读取。"""

    class _FakeNSDictionary(Mapping):
        def __init__(self, data: dict) -> None:
            self._data = data

        def __getitem__(self, key):
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self) -> int:
            return len(self._data)

    raw_entry = _FakeNSDictionary(
        {
            "kCGWindowNumber": 3003,
            "kCGWindowOwnerPID": 777,
            "kCGWindowName": "Safari",
            "kCGWindowBounds": _FakeNSDictionary({"X": 10, "Y": 20, "Width": 640, "Height": 480}),
            "kCGWindowLayer": 0,
            "kCGWindowIsOnscreen": True,
        }
    )
    assert not isinstance(raw_entry, dict)
    assert isinstance(raw_entry, Mapping)

    fake_q = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        kCGWindowNumber="kCGWindowNumber",
        kCGWindowOwnerPID="kCGWindowOwnerPID",
        kCGWindowName="kCGWindowName",
        kCGWindowBounds="kCGWindowBounds",
        kCGWindowLayer="kCGWindowLayer",
        kCGWindowIsOnscreen="kCGWindowIsOnscreen",
        CGWindowListCopyWindowInfo=lambda _opts, _wid: [raw_entry],
    )
    fake_ak = SimpleNamespace(
        NSWorkspace=SimpleNamespace(
            sharedWorkspace=lambda: SimpleNamespace(
                frontmostApplication=lambda: SimpleNamespace(processIdentifier=lambda: 777)
            )
        )
    )
    monkeypatch.setattr(macos_quartz, "Quartz", fake_q)
    monkeypatch.setattr(macos_quartz, "AppKit", fake_ak)

    driver = _MacOSWindowStateDriver(poll_interval_sec=0.05)
    snap = driver._snapshot_windows()
    assert snap is not None
    fg_pair, win_sigs = snap
    assert fg_pair == (777, 3003)
    assert 3003 in win_sigs
