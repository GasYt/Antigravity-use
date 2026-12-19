"""macOS 真机无 Mock PyObjC 与 install.sh 烟雾测试。

仅在 ``sys.platform == "darwin"`` 时运行；在 Windows / Linux 上跳过且不在模块顶层导入
PyObjC 框架，确保跨平台测试收集阶段零报错。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

import pytest
from PIL import Image

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="仅在 macOS 真机环境运行")

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_real_pyobjc_imports_and_constants():
    """验证真实 PyObjC 框架导入及关键系统常量/函数导出。"""
    import AppKit
    import ApplicationServices
    import objc
    import Quartz

    from agyuse import macos_ax, macos_quartz

    assert getattr(objc, "__version__", None), "未能读取 PyObjC objc.__version__"
    assert macos_quartz._quartz() is not None, "macos_quartz._quartz() 返回 None"
    assert macos_quartz._appkit() is not None, "macos_quartz._appkit() 返回 None"
    assert macos_quartz._app_services() is not None, "macos_quartz._app_services() 返回 None"
    assert macos_ax._app_services() is not None, "macos_ax._app_services() 返回 None"

    quartz_attrs = [
        "kCGWindowListOptionOnScreenOnly",
        "kCGWindowListOptionAll",
        "kCGWindowListOptionIncludingWindow",
        "kCGWindowListExcludeDesktopElements",
        "kCGWindowImageBoundsIgnoreFraming",
        "kCGNullWindowID",
        "CGRectNull",
        "kCGWindowNumber",
        "kCGWindowOwnerPID",
        "kCGWindowOwnerName",
        "kCGWindowName",
        "kCGWindowBounds",
        "kCGWindowLayer",
        "kCGWindowIsOnscreen",
        "kCGHIDEventTap",
        "kCGEventSourceStateHIDSystemState",
        "kCGEventFlagMaskCommand",
        "kCGEventFlagMaskControl",
        "kCGEventFlagMaskAlternate",
        "kCGEventFlagMaskShift",
        "kCGScrollEventUnitLine",
        "kCGMouseEventClickState",
        "CGPreflightScreenCaptureAccess",
        "CGGetActiveDisplayList",
        "CGDisplayBounds",
        "CGDisplayCopyDisplayMode",
        "CGDisplayModeGetRefreshRate",
        "CGWindowListCopyWindowInfo",
        "CGEventSourceKeyState",
        "CGEventCreate",
        "CGEventGetLocation",
        "CGEventCreateKeyboardEvent",
        "CGEventKeyboardSetUnicodeString",
    ]
    missing_quartz = [name for name in quartz_attrs if not hasattr(Quartz, name)]
    assert not missing_quartz, f"Quartz 缺少关键导出 (objc={objc.__version__}): {missing_quartz}"

    appkit_attrs = [
        "NSScreen",
        "NSWorkspace",
        "NSRunningApplication",
        "NSPasteboard",
        "NSPasteboardTypeString",
        "NSWindow",
        "NSImage",
        "NSImageView",
        "NSData",
        "NSColor",
        "NSMakeRect",
        "NSWindowStyleMaskBorderless",
        "NSBackingStoreBuffered",
        "NSStatusWindowLevel",
        "NSWindowSharingNone",
        "NSWindowCollectionBehaviorCanJoinAllSpaces",
        "NSWindowCollectionBehaviorStationary",
        "NSWindowCollectionBehaviorIgnoresCycle",
        "NSApplicationActivateIgnoringOtherApps",
    ]
    missing_appkit = [name for name in appkit_attrs if not hasattr(AppKit, name)]
    assert not missing_appkit, f"AppKit 缺少关键导出 (objc={objc.__version__}): {missing_appkit}"

    ax_attrs = [
        "AXIsProcessTrustedWithOptions",
        "kAXTrustedCheckOptionPrompt",
        "AXUIElementCreateSystemWide",
        "AXUIElementCreateApplication",
        "AXUIElementCopyAttributeValue",
        "AXValueCreate",
        "AXValueGetValue",
        "kAXValueCGPointType",
        "kAXValueCGSizeType",
        "kAXRoleAttribute",
        "kAXTitleAttribute",
        "kAXDescriptionAttribute",
        "kAXLabelValueAttribute",
        "kAXIdentifierAttribute",
        "kAXEnabledAttribute",
        "kAXFocusedAttribute",
        "kAXValueAttribute",
        "kAXChildrenAttribute",
        "kAXPositionAttribute",
        "kAXSizeAttribute",
        "kAXWindowsAttribute",
        "kAXPressAction",
        "kAXRaiseAction",
    ]
    missing_ax = [name for name in ax_attrs if not hasattr(ApplicationServices, name)]
    assert not missing_ax, (
        f"ApplicationServices 缺少关键导出 (objc={objc.__version__}): {missing_ax}"
    )


def test_real_tcc_permissions_readonly():
    """验证 TCC 只读权限检测返回结构与类型（不弹授权框）。"""
    from agyuse import macos_quartz

    perms = macos_quartz.check_macos_permissions(prompt=False)
    assert isinstance(perms, dict), f"期望 dict，实际 {type(perms)!r}: {perms!r}"
    assert set(perms.keys()) == {"accessibility", "screen_recording"}
    assert isinstance(perms["accessibility"], bool)
    assert isinstance(perms["screen_recording"], bool)


def test_real_monitors_and_virtual_screen():
    """验证真实显示器枚举、虚拟桌面矩形与 NSScreen deviceDescription 类型。"""
    import AppKit
    import Quartz

    from agyuse import macos_quartz
    from agyuse.dpi import MonitorInfo, Rect

    raw = Quartz.CGGetActiveDisplayList(32, None, None)
    assert isinstance(raw, tuple) and len(raw) == 3, (
        f"CGGetActiveDisplayList 期望 3 元组，实际 {type(raw)!r}: {raw!r}"
    )
    err, displays, count = raw
    assert err == 0, f"CGGetActiveDisplayList 返回非零错误码: err={err}, raw={raw!r}"

    ids = macos_quartz._get_active_display_ids(Quartz)
    monitors = macos_quartz.list_monitors_macos()
    vrect = macos_quartz.get_virtual_screen_rect_macos()

    if count and int(count) > 0:
        assert displays is not None, f"count={count} 但 displays 为 None"
        assert len(ids) >= 1, f"期望至少 1 个活跃显示器 ID，实际 {ids!r}"
        assert len(monitors) >= 1, f"期望至少 1 个 MonitorInfo，实际 {monitors!r}"
        for mon in monitors:
            assert isinstance(mon, MonitorInfo)
            assert mon.physical_rect.width > 0 and mon.physical_rect.height > 0
            assert mon.work_area.width > 0 and mon.work_area.height > 0
            assert mon.dpi_x >= 96 and mon.dpi_y >= 96
            assert mon.refresh_hz >= 1
            assert mon.device_name.startswith("Display-")

            mode = Quartz.CGDisplayCopyDisplayMode(ids[0])
            if mode is not None:
                hz = Quartz.CGDisplayModeGetRefreshRate(mode)
                assert isinstance(hz, (int, float))

        assert isinstance(vrect, Rect)
        assert vrect.width > 0 and vrect.height > 0

        for screen in AppKit.NSScreen.screens() or []:
            desc = screen.deviceDescription()
            assert isinstance(desc, Mapping), (
                f"NSScreen.deviceDescription() 非 Mapping: {type(desc)!r}"
            )
            assert isinstance(desc, dict), (
                f"NSScreen.deviceDescription() 类型为 {type(desc)!r}，非 dict 子类，"
                "macos_quartz.py 中的 isinstance(desc, dict) 会导致 work_area 匹配失效！"
            )
    else:
        assert monitors == []
        assert vrect == Rect(0, 0, 0, 0)


def test_real_window_enumeration_and_nsdictionary_contract():
    """验证真实窗口枚举与 PyObjC NSDictionary / dict 兼容契约。"""
    import Quartz

    from agyuse import macos_quartz
    from agyuse.policy import WindowInfo

    options = (
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
    )
    raw_windows = Quartz.CGWindowListCopyWindowInfo(options, Quartz.kCGNullWindowID) or []

    visible_layer0_count = 0
    for entry in raw_windows:
        assert isinstance(entry, Mapping), f"窗口条目非 Mapping: {type(entry)!r}"
        assert isinstance(entry, dict), (
            f"CGWindowListCopyWindowInfo 返回条目类型为 {type(entry)!r}，非 dict 子类，"
            "macos_quartz.py 中的 isinstance(entry, dict) 会过滤掉全部窗口！"
        )
        bounds = entry.get(Quartz.kCGWindowBounds)
        if bounds is not None:
            assert isinstance(bounds, Mapping), f"kCGWindowBounds 非 Mapping: {type(bounds)!r}"
            assert isinstance(bounds, dict), (
                f"kCGWindowBounds 类型为 {type(bounds)!r}，非 dict 子类，"
                "_extract_rect_coords 中的 isinstance(rect_obj, dict) 会失效！"
            )
            layer = int(entry.get(Quartz.kCGWindowLayer, 0) or 0)
            w = float(bounds.get("Width", 0) or 0)
            h = float(bounds.get("Height", 0) or 0)
            if layer == 0 and w > 0 and h > 0:
                visible_layer0_count += 1

    wins_visible = macos_quartz.list_top_windows_macos(include_minimized=False)
    wins_all = macos_quartz.list_top_windows_macos(include_minimized=True)
    assert isinstance(wins_visible, list)
    assert isinstance(wins_all, list)

    if visible_layer0_count > 0:
        assert len(wins_visible) > 0, (
            f"原始 CGWindowListCopyWindowInfo 有 {visible_layer0_count} 个 layer=0 可见窗口，"
            "但 list_top_windows_macos() 返回空列表！"
        )

    for win in wins_all:
        assert isinstance(win, WindowInfo)
        assert win.hwnd > 0 and win.pid > 0
        assert win.rect.width > 0 and win.rect.height > 0
        assert isinstance(win.title, str)
        assert isinstance(win.process, str)
        assert isinstance(win.is_foreground, bool)
        assert isinstance(win.is_minimized, bool)
        assert isinstance(win.is_elevated, bool)

    fg = macos_quartz.get_foreground_window_info_macos()
    assert fg is None or isinstance(fg, WindowInfo)
    cx, cy = macos_quartz.get_cursor_pos_macos()
    assert isinstance(cx, int) and isinstance(cy, int)
    assert macos_quartz.get_window_info_macos(0) is None
    assert macos_quartz.get_window_info_macos(-1) is None
    pt_win = macos_quartz.get_window_at_point_macos(0, 0)
    assert pt_win is None or isinstance(pt_win, WindowInfo)


def test_real_hotkey_state_and_unicode_event_creation():
    """验证只读按键状态查询与无投递 Unicode 键盘事件构造。"""
    import Quartz

    from agyuse import macos_quartz

    assert isinstance(macos_quartz.is_hotkey_pressed_macos("esc"), bool)
    assert isinstance(macos_quartz.is_hotkey_pressed_macos("a"), bool)
    assert isinstance(macos_quartz.is_hotkey_pressed_macos(0x35), bool)

    # 仅构造事件验证 PyObjC 桥接，严禁调用 CGEventPost
    for sample in ("Hi你好", "🚀"):
        ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
        if ev is not None:
            utf16_units = len(sample.encode("utf-16-le")) // 2
            Quartz.CGEventKeyboardSetUnicodeString(ev, utf16_units, sample)


def test_real_window_capture_degradation():
    """验证后台单窗口截图在无效句柄与无 TCC 权限下的安全返回契约。"""
    from agyuse import macos_quartz

    assert macos_quartz.capture_window_quartz(0) is None
    assert macos_quartz.capture_window_quartz(-1) is None

    wins = macos_quartz.list_top_windows_macos(include_minimized=False)
    if wins:
        img = macos_quartz.capture_window_quartz(wins[0].hwnd)
        if img is not None:
            assert isinstance(img, Image.Image)
            assert img.mode == "RGB"
            assert img.width > 0 and img.height > 0


def test_real_ax_value_roundtrip_and_timeout_safety():
    """验证真实 AXValueCreate/AXValueGetValue 往返精度及无权限 AX 树超时保护。"""
    import ApplicationServices
    import Quartz

    from agyuse import macos_ax
    from agyuse.dpi import Rect
    from agyuse.uia import UiaNode

    pt_val = ApplicationServices.AXValueCreate(
        ApplicationServices.kAXValueCGPointType,
        Quartz.CGPoint(12.0, 34.0),
    )
    sz_val = ApplicationServices.AXValueCreate(
        ApplicationServices.kAXValueCGSizeType,
        Quartz.CGSize(120.0, 80.0),
    )
    assert pt_val is not None and sz_val is not None

    extracted_pt = macos_ax._extract_ax_point(ApplicationServices, pt_val)
    extracted_sz = macos_ax._extract_ax_size(ApplicationServices, sz_val)
    assert extracted_pt == (12, 34), f"_extract_ax_point 真实往返失败: {extracted_pt!r}"
    assert extracted_sz == (120, 80), f"_extract_ax_size 真实往返失败: {extracted_sz!r}"

    sys_wide = ApplicationServices.AXUIElementCreateSystemWide()
    _ = macos_ax._ax_copy_attr(ApplicationServices, sys_wide, "AXRole")

    t0 = time.monotonic()
    nodes = macos_ax.capture_ax_tree(
        Rect(0, 0, 800, 600),
        root_hwnd=None,
        max_nodes=10,
        max_depth=2,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"capture_ax_tree 耗时过长: {elapsed:.2f}s"
    assert isinstance(nodes, list)
    for node in nodes:
        assert isinstance(node, UiaNode)


def test_real_overlay_backend_probe_and_nsimage():
    """验证 macOS Overlay 会话探测、NSImage 转换及主线程安全生命周期。"""
    import AppKit
    import Quartz

    from agyuse import macos_overlay

    has_ws = macos_overlay._has_windowserver_session(Quartz)
    assert isinstance(has_ws, bool)

    ns_img = macos_overlay._pil_image_to_nsimage(
        AppKit,
        Image.new("RGBA", (16, 16), (255, 0, 0, 128)),
    )
    assert ns_img is not None, "_pil_image_to_nsimage 返回 None"

    hud = macos_overlay.MacOSOverlayHUD(idle_hide_sec=0.0)
    cursor = macos_overlay.MacOSAgentCursorOverlay(idle_hide_sec=0.5)
    try:
        hud.show("AGYUse Smoke Test")
        hud.update_status("AGYUse Smoke Updated")
        hud.suspend_for_capture()
        hud.resume_after_capture()
        hud.hide()

        cursor.move_to(100, 100, smooth=False, label="smoke")
        cursor.suspend_for_capture()
        cursor.resume_after_capture()
        cursor.hide()
    finally:
        hud.close()
        cursor.close()
        macos_overlay.close_agent_cursor_macos()


def test_real_install_sh_with_system_bash(tmp_path: Path):
    """使用 macOS 原生 /bin/bash (Bash 3.2) 验证 install.sh 语法、安装与卸载契约。"""
    install_sh = REPO_ROOT / "install.sh"

    ver_res = subprocess.run(
        ["/bin/bash", "--version"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ver_res.returncode == 0, ver_res.stderr

    syntax_res = subprocess.run(
        ["/bin/bash", "-n", str(install_sh)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax_res.returncode == 0, f"/bin/bash -n 失败:\n{syntax_res.stderr}"

    # 目标路径包含空格以验证引号转义安全
    target_dir = tmp_path / "agyuse plugin"

    install_res = subprocess.run(
        ["/bin/bash", str(install_sh), "--target", str(target_dir), "--skip-sync"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert install_res.returncode == 0, (
        f"install.sh 执行失败 (rc={install_res.returncode}):\n"
        f"STDOUT:\n{install_res.stdout}\nSTDERR:\n{install_res.stderr}"
    )

    for marker in (
        "macOS 系统权限配置引导",
        "辅助功能",
        "屏幕录制",
        "Accessibility",
        "Screen Recording",
    ):
        assert marker in install_res.stdout, f"输出缺少权限提示 {marker!r}:\n{install_res.stdout}"

    for rel in (
        "plugin.json",
        "mcp_config.json",
        "hooks.json",
        "pyproject.toml",
        "uv.lock",
        "src/agyuse",
        "hooks/pre_tool_use.py",
        "rules",
        "skills",
        "assets",
    ):
        assert (target_dir / rel).exists(), f"未复制到目标文件/目录: {rel}"

    assert not list(target_dir.rglob("__pycache__")), "目标目录不应残留 __pycache__"

    mcp_cfg = json.loads((target_dir / "mcp_config.json").read_text(encoding="utf-8"))
    server_cfg = mcp_cfg["mcpServers"]["agyuse_mcp"]
    assert server_cfg["command"] == str(target_dir / ".venv" / "bin" / "python")
    assert server_cfg["args"] == ["-m", "agyuse.server"]
    expected_tools = {
        "computer_observe",
        "computer_act",
        "computer_batch",
        "computer_windows",
        "computer_policy",
    }
    assert set(server_cfg["tools"].keys()) == expected_tools
    for tool_name in expected_tools:
        assert server_cfg["tools"][tool_name] == {"eager": True}

    hooks_cfg = json.loads((target_dir / "hooks.json").read_text(encoding="utf-8"))
    hook_cmd = hooks_cfg["hooks"]["agyuse-safety-guard"]["PreToolUse"][0]["command"]
    assert ".venv/bin/python" in hook_cmd
    assert "python3" in hook_cmd
    assert str(target_dir / "hooks" / "pre_tool_use.py") in hook_cmd

    sh_check = subprocess.run(
        ["/bin/sh", "-n", "-c", hook_cmd],
        capture_output=True,
        text=True,
        check=False,
    )
    assert sh_check.returncode == 0, f"hooks.json 命令语法非法 ({hook_cmd}):\n{sh_check.stderr}"

    uninstall_1 = subprocess.run(
        ["/bin/bash", str(install_sh), "--target", str(target_dir), "--uninstall"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert uninstall_1.returncode == 0, uninstall_1.stderr
    assert not target_dir.exists()

    uninstall_2 = subprocess.run(
        ["/bin/bash", str(install_sh), "--target", str(target_dir), "--uninstall"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert uninstall_2.returncode == 0, uninstall_2.stderr
    assert "未发现已安装的插件目录" in uninstall_2.stdout

    bad_arg = subprocess.run(
        ["/bin/bash", str(install_sh), "--target"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_arg.returncode != 0
