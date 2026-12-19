"""macOS 原生穿透视觉覆盖层与 Unix 一键安装脚本 (install.sh) 单元测试。"""

from __future__ import annotations

import inspect
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agyuse import macos_overlay
from agyuse.dpi import Rect
from agyuse.macos_overlay import (
    MacOSAgentCursorOverlay,
    MacOSOverlayHUD,
    hide_agent_cursor_macos,
    is_cursor_capture_excluded_macos,
    resume_cursor_after_capture_macos,
    suspend_cursor_for_capture_macos,
)
from agyuse.overlay_hud import DesktopOverlayHUD
from agyuse.visual_indicator import AgentCursorOverlay

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.unit
def test_macos_overlay_hud_noop_lifecycle_without_appkit(monkeypatch: pytest.MonkeyPatch) -> None:
    """无 AppKit / 非 darwin 环境下 MacOSOverlayHUD 全生命周期应零异常降级。"""
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: None)

    hud = MacOSOverlayHUD(idle_hide_sec=5.0)
    assert hud.is_visible() is False
    assert hud.is_capture_excluded() is False

    hud.show("正在执行测试", target_rect=Rect(0, 0, 1920, 1080))
    assert hud.status_text == "正在执行测试"
    assert hud.is_visible() is True

    hud.update_status("状态已更新")
    assert hud.status_text == "状态已更新"

    hud.suspend_for_capture()
    assert hud.is_visible() is False
    hud.resume_after_capture()
    assert hud.is_visible() is True

    hud.hide()
    assert hud.is_visible() is False

    with MacOSOverlayHUD(idle_hide_sec=0.0) as ctx_hud:
        assert ctx_hud.is_visible() is True
    assert ctx_hud.is_visible() is False

    hud.close()
    assert hud.is_visible() is False


@pytest.mark.unit
def test_macos_cursor_overlay_noop_lifecycle_and_module_helpers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """无 AppKit 环境下 MacOSAgentCursorOverlay 与模块便捷函数应零异常降级。"""
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: None)

    cursor = MacOSAgentCursorOverlay(idle_hide_sec=2.0)
    assert cursor.is_visible() is False
    assert cursor.is_capture_excluded() is False

    cursor.move_to(320, 480, smooth=True, idle_sec=1.5, label="移动中")
    assert cursor.state == (320, 480, "移动中")
    assert cursor.is_visible() is True

    cursor.click_pulse(640, 360, label="左键点击")
    assert cursor.state == (640, 360, "左键点击")
    assert cursor.is_visible() is True

    cursor.suspend_for_capture()
    assert cursor.is_visible() is False
    cursor.resume_after_capture()
    assert cursor.is_visible() is True

    cursor.hide()
    assert cursor.is_visible() is False
    cursor.close()
    assert cursor.is_visible() is False

    # 模块级便捷函数也应零异常
    assert is_cursor_capture_excluded_macos() is True
    suspend_cursor_for_capture_macos()
    resume_cursor_after_capture_macos()
    hide_agent_cursor_macos()


@pytest.mark.unit
def test_macos_and_windows_overlay_interface_symmetry() -> None:
    """校验 macOS 覆盖层类与 Windows 版类在核心方法与签名上的对称性。"""
    hud_methods = (
        "show",
        "update_status",
        "hide",
        "release",
        "close",
        "is_visible",
        "is_capture_excluded",
        "suspend_for_capture",
        "resume_after_capture",
    )
    for name in hud_methods:
        assert hasattr(DesktopOverlayHUD, name)
        assert hasattr(MacOSOverlayHUD, name)

    hud_init_params = list(inspect.signature(MacOSOverlayHUD.__init__).parameters)
    assert "idle_hide_sec" in hud_init_params

    hud_show_params = list(inspect.signature(MacOSOverlayHUD.show).parameters)
    assert "status_text" in hud_show_params
    assert "target_rect" in hud_show_params

    cursor_methods = (
        "move_to",
        "hide",
        "release",
        "close",
        "is_visible",
        "is_capture_excluded",
        "suspend_for_capture",
        "resume_after_capture",
    )
    for name in cursor_methods:
        assert hasattr(AgentCursorOverlay, name)
        assert hasattr(MacOSAgentCursorOverlay, name)

    assert hasattr(MacOSAgentCursorOverlay, "click_pulse")

    move_params = list(inspect.signature(MacOSAgentCursorOverlay.move_to).parameters)
    for expected in ("x", "y", "smooth", "idle_sec", "label"):
        assert expected in move_params


@pytest.mark.unit
def test_macos_overlay_with_mocked_appkit_and_quartz(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mock AppKit/Quartz/AppHelper 验证原生 NSWindow 透明穿透与截屏隐身配置。"""
    created_windows: list[Any] = []

    class _FakeNSWindow:
        def __init__(self, rect: Any, style_mask: int, backing: int, defer: bool) -> None:
            self.rect = rect
            self.style_mask = style_mask
            self.backing = backing
            self.defer = defer
            self.opaque: bool | None = None
            self.ignores_mouse: bool | None = None
            self.level: int | None = None
            self.sharing_type: int | None = None
            self.collection_behavior: int | None = None
            self.content_view: Any = None
            self.ordered_front = False
            self.ordered_out = False
            self.closed = False
            created_windows.append(self)

        def setOpaque_(self, val: bool) -> None:
            self.opaque = val

        def setBackgroundColor_(self, _color: Any) -> None:
            pass

        def setHasShadow_(self, _val: bool) -> None:
            pass

        def setIgnoresMouseEvents_(self, val: bool) -> None:
            self.ignores_mouse = val

        def setLevel_(self, level: int) -> None:
            self.level = level

        def setCollectionBehavior_(self, behavior: int) -> None:
            self.collection_behavior = behavior

        def setSharingType_(self, sharing_type: int) -> None:
            self.sharing_type = sharing_type

        def setContentView_(self, view: Any) -> None:
            self.content_view = view

        def setFrame_display_(self, rect: Any, _display: bool) -> None:
            self.rect = rect

        def orderFrontRegardless(self) -> None:
            self.ordered_front = True

        def orderOut_(self, _sender: Any) -> None:
            self.ordered_out = True

        def close(self) -> None:
            self.closed = True

    class _FakeNSWindowFactory:
        @staticmethod
        def alloc() -> Any:
            return SimpleNamespace(
                initWithContentRect_styleMask_backing_defer_=lambda r, s, b, d: _FakeNSWindow(
                    r, s, b, d
                )
            )

    class _FakeNSImageView:
        def __init__(self, frame: Any) -> None:
            self.frame = frame
            self.image: Any = None

        def setFrame_(self, frame: Any) -> None:
            self.frame = frame

        def setImage_(self, img: Any) -> None:
            self.image = img

    class _FakeNSImageViewFactory:
        @staticmethod
        def alloc() -> Any:
            return SimpleNamespace(initWithFrame_=lambda f: _FakeNSImageView(f))

    class _FakeScreen:
        @staticmethod
        def frame() -> Any:
            return SimpleNamespace(
                origin=SimpleNamespace(x=0.0, y=0.0),
                size=SimpleNamespace(width=1440.0, height=900.0),
            )

        @staticmethod
        def backingScaleFactor() -> float:
            return 2.0

    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.NSWindowStyleMaskBorderless = 0
    fake_appkit.NSBackingStoreBuffered = 2
    fake_appkit.NSStatusWindowLevel = 25
    fake_appkit.NSWindowSharingNone = 0
    fake_appkit.NSWindowCollectionBehaviorCanJoinAllSpaces = 1
    fake_appkit.NSWindowCollectionBehaviorStationary = 16
    fake_appkit.NSWindowCollectionBehaviorIgnoresCycle = 64
    fake_appkit.NSMakeRect = lambda x, y, w, h: SimpleNamespace(
        origin=SimpleNamespace(x=x, y=y),
        size=SimpleNamespace(width=w, height=h),
    )
    fake_appkit.NSColor = SimpleNamespace(clearColor=lambda: "clear")
    fake_appkit.NSWindow = _FakeNSWindowFactory
    fake_appkit.NSImageView = _FakeNSImageViewFactory
    fake_appkit.NSData = SimpleNamespace(dataWithBytes_length_=lambda b, _n: b)
    fake_appkit.NSImage = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithData_=lambda d: ("NSImage", len(d)))
    )
    fake_appkit.NSScreen = SimpleNamespace(mainScreen=lambda: _FakeScreen())

    fake_quartz = types.ModuleType("Quartz")
    fake_quartz.CGSessionCopyCurrentDictionary = lambda: {"kCGSessionOnConsoleKey": True}

    fake_apphelper = types.ModuleType("PyObjCTools.AppHelper")
    fake_apphelper.callAfter = lambda fn, *args: fn(*args)

    fake_pyobjc = types.ModuleType("PyObjCTools")
    fake_pyobjc.AppHelper = fake_apphelper

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "AppKit", fake_appkit)
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz)
    monkeypatch.setitem(sys.modules, "PyObjCTools", fake_pyobjc)
    monkeypatch.setitem(sys.modules, "PyObjCTools.AppHelper", fake_apphelper)

    hud = MacOSOverlayHUD(idle_hide_sec=0.0)
    hud.show("AGYUse 正在控制")
    assert hud.is_capture_excluded() is True
    # 4 条极光边框 + 1 个顶部状态胶囊 = 5 个 NSWindow
    assert len(created_windows) == 5
    for win in created_windows:
        assert win.style_mask == 0
        assert win.opaque is False
        assert win.ignores_mouse is True
        assert win.level == 25
        assert win.sharing_type == 0
        assert win.ordered_front is True

    hud.hide()
    assert all(w.ordered_out for w in created_windows)
    hud.close()
    assert all(w.closed for w in created_windows)

    created_windows.clear()
    cursor = MacOSAgentCursorOverlay(idle_hide_sec=1.0)
    cursor.click_pulse(500, 300, label="点击测试")
    assert cursor.is_capture_excluded() is True
    assert len(created_windows) == 1
    cwin = created_windows[0]
    assert cwin.opaque is False
    assert cwin.ignores_mouse is True
    assert cwin.sharing_type == 0
    cursor.close()
    assert cwin.closed is True


@pytest.mark.contract
def test_install_sh_contract_and_lf_line_endings() -> None:
    """静态契约测试：校验 install.sh 使用 LF 换行符且包含完整的安装/卸载与权限引导逻辑。"""
    install_sh = REPO_ROOT / "install.sh"
    assert install_sh.exists(), "缺少根目录 install.sh"

    raw = install_sh.read_bytes()
    assert b"\r\n" not in raw, "install.sh 不得包含 CRLF (\\r\\n) 换行符"

    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")

    # 卸载开关与 uv 提示
    assert "--uninstall" in text
    assert "-u|" in text or "-u)" in text
    assert "https://astral.sh/uv/install.sh" in text

    # Python 3.12 + uv sync + 绝对路径 .venv/bin/python + hooks.json 修正
    assert "sync --python 3.12 --no-dev" in text
    assert ".venv/bin/python" in text
    assert "python3" in text
    assert "mcp_config.json" in text
    assert "hooks.json" in text

    # 5 个核心 eager 工具保留
    for tool_name in (
        "computer_observe",
        "computer_act",
        "computer_batch",
        "computer_windows",
        "computer_policy",
    ):
        assert tool_name in text

    # macOS Darwin 检测与 TCC 权限引导
    assert "Darwin" in text
    assert "Accessibility" in text
    assert "Screen Recording" in text
    assert "辅助功能" in text
    assert "屏幕录制" in text
