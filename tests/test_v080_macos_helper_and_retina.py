"""v0.8.0 macOS 常驻无 Dock 图标 GUI Helper 子进程与 Retina 2x 锐度单元测试。"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import threading
import time
import types
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from agyuse import macos_hud_helper, macos_overlay
from agyuse.dpi import Rect
from agyuse.macos_hud_helper import HelperRuntime, run_helper
from agyuse.macos_overlay import (
    MacOSAgentCursorOverlay,
    MacOSAnnotationOverlay,
    MacOSOverlayHUD,
    _MacOSBackend,
    _MacOSHudHelperClient,
    _pil_image_to_nsimage,
    _should_use_macos_helper,
)
from agyuse.pip_overlay import MacOSPiPOverlay


def _build_retina_fake_appkit_env() -> tuple[Any, Any, list[Any]]:
    """构建支持 Retina 2x backingScaleFactor、PNG 解码校验与 setImageScaling_ 的 Mock AppKit 环境。"""
    created_windows: list[Any] = []

    class _FakeNSImage:
        def __init__(self, raw_bytes: bytes) -> None:
            self.raw_bytes = raw_bytes
            with Image.open(io.BytesIO(raw_bytes)) as im:
                self.pixel_size = im.size
            self.logical_size: tuple[float, float] | None = None

        def setSize_(self, sz: Any) -> None:
            self.logical_size = (float(sz.width), float(sz.height))

    class _FakeNSImageView:
        def __init__(self, frame: Any) -> None:
            self.frame = frame
            self.image: Any = None
            self.image_scaling: int | None = None

        def setFrame_(self, frame: Any) -> None:
            self.frame = frame

        def setImage_(self, img: Any) -> None:
            self.image = img

        def setImageScaling_(self, mode: int) -> None:
            self.image_scaling = int(mode)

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

        def setCollectionBehavior_(self, _behavior: int) -> None:
            pass

        def setSharingType_(self, st: int) -> None:
            self.sharing_type = st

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

    class _FakeScreen:
        @staticmethod
        def frame() -> Any:
            return SimpleNamespace(
                origin=SimpleNamespace(x=0.0, y=0.0),
                size=SimpleNamespace(width=1440.0, height=900.0),
            )

        @staticmethod
        def visibleFrame() -> Any:
            return SimpleNamespace(
                origin=SimpleNamespace(x=0.0, y=40.0),
                size=SimpleNamespace(width=1440.0, height=835.0),
            )

        @staticmethod
        def backingScaleFactor() -> float:
            return 2.0

    fake_appkit = types.ModuleType("AppKit")
    fake_appkit.NSWindowStyleMaskBorderless = 0
    fake_appkit.NSBackingStoreBuffered = 2
    fake_appkit.NSStatusWindowLevel = 25
    fake_appkit.NSWindowSharingNone = 0
    fake_appkit.NSWindowSharingReadOnly = 1
    fake_appkit.NSImageScaleProportionallyUpOrDown = 3
    fake_appkit.NSWindowCollectionBehaviorCanJoinAllSpaces = 1
    fake_appkit.NSWindowCollectionBehaviorStationary = 16
    fake_appkit.NSWindowCollectionBehaviorIgnoresCycle = 64
    fake_appkit.NSMakeRect = lambda x, y, w, h: SimpleNamespace(
        origin=SimpleNamespace(x=float(x), y=float(y)),
        size=SimpleNamespace(width=float(w), height=float(h)),
    )
    fake_appkit.NSMakeSize = lambda w, h: SimpleNamespace(width=float(w), height=float(h))
    fake_appkit.NSColor = SimpleNamespace(clearColor=lambda: "clear")
    fake_appkit.NSWindow = SimpleNamespace(
        alloc=lambda: SimpleNamespace(
            initWithContentRect_styleMask_backing_defer_=lambda r, s, b, d: _FakeNSWindow(r, s, b, d)
        )
    )
    fake_appkit.NSImageView = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithFrame_=lambda f: _FakeNSImageView(f))
    )
    fake_appkit.NSData = SimpleNamespace(dataWithBytes_length_=lambda b, _n: bytes(b))
    fake_appkit.NSImage = SimpleNamespace(
        alloc=lambda: SimpleNamespace(initWithData_=lambda d: _FakeNSImage(d))
    )
    fake_appkit.NSScreen = SimpleNamespace(mainScreen=lambda: _FakeScreen())

    fake_quartz = types.ModuleType("Quartz")
    fake_quartz.CGSessionCopyCurrentDictionary = lambda: {"kCGSessionOnConsoleKey": True}

    backend = _MacOSBackend(appkit=fake_appkit, quartz=fake_quartz, apphelper=None)
    return fake_appkit, backend, created_windows


@pytest.mark.unit
def test_pil_image_to_nsimage_sets_retina_logical_size() -> None:
    """验证 _pil_image_to_nsimage 在传入 logical_size 时正确调用 setSize_ 且保留 2x 原始位图。"""
    fake_appkit, _, _ = _build_retina_fake_appkit_env()
    img_2x = Image.new("RGBA", (624, 408), (66, 133, 244, 220))

    ns_with_logical = _pil_image_to_nsimage(fake_appkit, img_2x, logical_size=(312.0, 204.0))
    assert ns_with_logical is not None
    assert ns_with_logical.pixel_size == (624, 408)
    assert ns_with_logical.logical_size == (312.0, 204.0)

    ns_without_logical = _pil_image_to_nsimage(fake_appkit, img_2x)
    assert ns_without_logical is not None
    assert ns_without_logical.pixel_size == (624, 408)
    assert ns_without_logical.logical_size is None


@pytest.mark.unit
def test_all_four_macos_overlays_render_2x_retina_textures_on_1x_logical_windows() -> None:
    """验证四大 macOS 覆盖层在 2x Retina 下窗口保持 1x 逻辑坐标，内部渲染 2x 高清位图。"""
    _, backend, created_windows = _build_retina_fake_appkit_env()

    # 1. MacOSOverlayHUD：4 边框 + 1 胶囊
    hud = MacOSOverlayHUD(idle_hide_sec=0.0, _backend=backend)
    hud.show("Retina 2x HUD 清晰度校验")
    assert len(created_windows) == 5
    for win in created_windows:
        lw = win.rect.size.width
        lh = win.rect.size.height
        ns_img = win.content_view.image
        assert ns_img is not None
        assert win.content_view.image_scaling == 3
        assert ns_img.logical_size == (lw, lh)
        assert abs(ns_img.pixel_size[0] - lw * 2) <= 1
        assert abs(ns_img.pixel_size[1] - lh * 2) <= 1
    # 顶部边框宽度严格等于 1x 逻辑屏幕宽度 1440，绝不膨胀成 2880
    assert any(w.rect.size.width == 1440.0 and w.rect.size.height < 200.0 for w in created_windows)
    hud.close()

    # 2. MacOSAgentCursorOverlay：1x 逻辑窗口与热点定位 + 2x 高清纹理
    created_windows.clear()
    cursor = MacOSAgentCursorOverlay(idle_hide_sec=0.0, _backend=backend)
    cursor.click_pulse(500, 300, label="点击 Retina")
    assert len(created_windows) == 1
    cwin = created_windows[0]
    clw, clh = cwin.rect.size.width, cwin.rect.size.height
    c_img = cwin.content_view.image
    assert c_img.logical_size == (clw, clh)
    assert c_img.pixel_size == (int(round(clw * 2)), int(round(clh * 2)))
    assert clw < 260.0 and clh < 140.0
    assert cwin.rect.origin.x < 500.0 < cwin.rect.origin.x + 50.0
    cursor.close()

    # 3. MacOSAnnotationOverlay：1x 逻辑画布尺寸 + 2x 高清圈注纹理
    created_windows.clear()
    ann = MacOSAnnotationOverlay(default_duration_ms=2000, _backend=backend)
    ann.show(Rect(100, 120, 260, 170), style="aurora", label="Mac 极光 Retina")
    assert len(created_windows) == 1
    awin = created_windows[0]
    alw, alh = awin.rect.size.width, awin.rect.size.height
    assert alw == float((260 + 260) - (100 - 42))
    assert alh == float((170 + 64) - (120 - 64))
    a_img = awin.content_view.image
    assert a_img.logical_size == (alw, alh)
    assert a_img.pixel_size == (int(round(alw * 2)), int(round(alh * 2)))
    ann.close()

    # 4. MacOSPiPOverlay：1x 逻辑卡片窗口 (312x204) + 2x 高清像素纹理 (624x408)
    created_windows.clear()
    pip = MacOSPiPOverlay(
        idle_timeout_sec=0.0,
        card_width=312,
        card_height=204,
        margin=18,
        corner="bottom_right",
        _backend=backend,
    )
    pip.update_preview(
        0,
        process_name="Safari",
        action_status="点击 [500,400]",
        last_point_norm=(500.0, 400.0),
        frame=Image.new("RGB", (320, 200), (52, 168, 83)),
    )
    assert len(created_windows) == 1
    pwin = created_windows[0]
    assert (pwin.rect.origin.x, pwin.rect.origin.y, pwin.rect.size.width, pwin.rect.size.height) == (
        1440.0 - 18.0 - 312.0,
        40.0 + 18.0,
        312.0,
        204.0,
    )
    p_img = pwin.content_view.image
    assert p_img.logical_size == (312.0, 204.0)
    assert p_img.pixel_size == (624, 408)
    assert pwin.content_view.image_scaling == 3
    pip.close()


@pytest.mark.unit
def test_should_use_macos_helper_decision_matrix(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 _should_use_macos_helper 在真机异步环境与测试 Mock 环境下的精确分流条件。"""
    appkit, backend, _ = _build_retina_fake_appkit_env()

    # Mock 模块无 __file__ -> 保留进程内调度（兼容现有 Mock 单测）
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("AGYUSE_MACOS_HUD_HELPER", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_fake.py::test_case (call)")
    monkeypatch.delenv("AGYUSE_ALLOW_HELPER_IN_PYTEST", raising=False)
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is False

    # 为模块赋予真实文件路径且未运行 Cocoa RunLoop：
    # 1) 在 PYTEST_CURRENT_TEST 下且未显式放行时仍返回 False（防 macos-latest CI 泄漏子进程）
    appkit.__file__ = "/System/Library/Frameworks/AppKit.framework/AppKit.py"
    backend.quartz.__file__ = "/System/Library/Frameworks/Quartz.framework/Quartz.py"
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is False

    # 2) 显式设置 AGYUSE_ALLOW_HELPER_IN_PYTEST=1（或非 pytest 环境）-> 应启用 Helper 子进程
    monkeypatch.setenv("AGYUSE_ALLOW_HELPER_IN_PYTEST", "1")
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is True
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AGYUSE_ALLOW_HELPER_IN_PYTEST", raising=False)
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is True

    # custom_backend / in_helper / env=1 / 非 darwin / 正在运行的 NSApp -> 均不启用 Helper
    assert _should_use_macos_helper(custom_backend=True, in_helper=False, backend=backend) is False
    assert _should_use_macos_helper(custom_backend=False, in_helper=True, backend=backend) is False

    monkeypatch.setenv("AGYUSE_MACOS_HUD_HELPER", "1")
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is False
    monkeypatch.delenv("AGYUSE_MACOS_HUD_HELPER", raising=False)

    appkit.NSApp = SimpleNamespace(isRunning=lambda: True)
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is False
    appkit.NSApp = SimpleNamespace(isRunning=lambda: False)
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is True

    # 若外部 monkeypatch 了 _get_macos_backend -> 必须保留进程内调度
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", lambda: backend)
    assert _should_use_macos_helper(custom_backend=False, in_helper=False, backend=backend) is False


@pytest.mark.unit
def test_helper_client_lazy_spawn_broken_pipe_retry_and_overlay_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 _MacOSHudHelperClient 懒启动、管道断线重拉、send_if_running 语义及四大覆盖层路由。"""
    spawned_procs: list[Any] = []

    class _FakeStdin:
        def __init__(self, fail_first_write: bool = False) -> None:
            self.fail_first_write = fail_first_write
            self.lines: list[dict[str, Any]] = []
            self.closed = False

        def write(self, data: bytes) -> int:
            if self.fail_first_write:
                self.fail_first_write = False
                raise BrokenPipeError("helper pipe closed")
            self.lines.append(json.loads(data.decode("utf-8")))
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            self.closed = True

    class _FakePopen:
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            self.args = args
            self.kwargs = kwargs
            self.stdin = _FakeStdin(fail_first_write=(len(spawned_procs) == 0))
            self._alive = True
            self.terminated = False
            spawned_procs.append(self)

        def poll(self) -> int | None:
            return None if self._alive else 0

        def terminate(self) -> None:
            self.terminated = True
            self._alive = False

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            self._alive = False
            return 0

    monkeypatch.setattr(macos_overlay.subprocess, "Popen", _FakePopen)

    client = _MacOSHudHelperClient()
    # send_if_running 在尚未启动时不触发懒启动
    assert client.send_if_running({"cmd": "hud_hide"}) is False
    assert len(spawned_procs) == 0

    # 首次 send 遇到 BrokenPipeError 时自动清理并重拉第 2 个子进程成功写入
    assert client.send({"cmd": "hud_show", "status_text": "Hello"}) is True
    assert len(spawned_procs) == 2
    assert spawned_procs[1].args == [sys.executable, "-m", "agyuse.macos_hud_helper"]
    assert spawned_procs[1].kwargs["stdin"] == subprocess.PIPE
    assert spawned_procs[1].kwargs["stdout"] == subprocess.DEVNULL
    assert spawned_procs[1].kwargs["stderr"] == subprocess.DEVNULL
    assert spawned_procs[1].kwargs["close_fds"] is True
    assert spawned_procs[1].kwargs["start_new_session"] is False
    assert spawned_procs[1].kwargs["env"]["AGYUSE_MACOS_HUD_HELPER"] == "1"
    assert spawned_procs[1].stdin.lines[-1]["cmd"] == "hud_show"

    # 验证四大覆盖层在 Helper 激活条件下自动桥接指令（含 PiP frame_b64 编码）
    sent_payloads: list[dict[str, Any]] = []
    spy_client = SimpleNamespace(
        send=lambda payload: sent_payloads.append(payload) or True,
        send_if_running=lambda payload: sent_payloads.append(payload) or True,
    )
    appkit, backend, _ = _build_retina_fake_appkit_env()
    appkit.__file__ = "/real/AppKit.py"
    backend.quartz.__file__ = "/real/Quartz.py"
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("AGYUSE_MACOS_HUD_HELPER", raising=False)
    monkeypatch.setenv("AGYUSE_ALLOW_HELPER_IN_PYTEST", "1")
    monkeypatch.setattr(macos_overlay, "_ORIGINAL_GET_MACOS_BACKEND", lambda: backend)
    monkeypatch.setattr(macos_overlay, "_get_macos_backend", macos_overlay._ORIGINAL_GET_MACOS_BACKEND)
    monkeypatch.setattr(macos_overlay, "_get_hud_helper_client", lambda: spy_client)

    hud = MacOSOverlayHUD(idle_hide_sec=0.0)
    hud.show("Helper HUD", target_rect=Rect(0, 0, 1440, 900))
    assert hud.is_capture_excluded() is True
    hud.update_status("Helper HUD 2")
    hud.hide()
    hud.close()

    cursor = MacOSAgentCursorOverlay(idle_hide_sec=0.0)
    cursor.click_pulse(120, 240, label="Helper Click")
    cursor.hide()
    cursor.close()

    ann = MacOSAnnotationOverlay()
    ann.show(Rect(10, 20, 110, 80), style="confirm", label="确认")
    ann.clear()
    ann.close()

    pip = MacOSPiPOverlay(idle_timeout_sec=0.0, corner="top_left")
    pip.update_preview(
        0,
        process_name="Terminal",
        action_status="输入命令",
        last_point_norm=(250.0, 750.0),
        frame=Image.new("RGB", (64, 48), (12, 180, 240)),
    )
    pip.suspend_for_capture(force=True)
    pip.resume_after_capture()
    pip.hide()
    pip.close()

    cmds = [p["cmd"] for p in sent_payloads]
    assert cmds == [
        "hud_show",
        "hud_update",
        "hud_hide",
        "hud_close",
        "cursor_move",
        "cursor_hide",
        "cursor_close",
        "ann_show",
        "ann_clear",
        "ann_close",
        "pip_update",
        "pip_suspend",
        "pip_resume",
        "pip_hide",
        "pip_close",
    ]
    pip_payload = next(p for p in sent_payloads if p["cmd"] == "pip_update")
    assert pip_payload["corner"] == "top_left"
    assert isinstance(pip_payload["frame_b64"], str)
    # Helper 路由下主进程侧冗余 _frame 应已释放
    assert pip._frame is None
    decoded_raw = base64.b64decode(pip_payload["frame_b64"])
    with Image.open(io.BytesIO(decoded_raw)) as dec_img:
        assert dec_img.size == (64, 48)

    client.shutdown()
    assert spawned_procs[1].stdin.lines[-1] == {"cmd": "shutdown"}
    assert spawned_procs[1].stdin.closed is True


@pytest.mark.unit
def test_helper_runtime_all_18_commands_and_eof_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 macos_hud_helper 全 18 条指令调度、RunLoop 泵送与 stdin EOF 零孤儿自动退出。"""
    calls: list[tuple[str, Any]] = []

    class _SpyOverlay:
        def __init__(self, prefix: str) -> None:
            self.prefix = prefix

        def show(self, *args: Any, **kwargs: Any) -> None:
            calls.append((f"{self.prefix}_show", args, kwargs))

        def update_status(self, text: str) -> None:
            calls.append((f"{self.prefix}_update", text))

        def move_to(self, *args: Any, **kwargs: Any) -> None:
            calls.append((f"{self.prefix}_move", args, kwargs))

        def update_preview(self, *args: Any, **kwargs: Any) -> None:
            frame = kwargs.get("frame")
            px = frame.getpixel((0, 0)) if frame is not None else None
            calls.append((f"{self.prefix}_update", kwargs.get("process_name"), px))

        def hide(self) -> None:
            calls.append((f"{self.prefix}_hide",))

        def clear(self) -> None:
            calls.append((f"{self.prefix}_clear",))

        def suspend_for_capture(self, **kwargs: Any) -> None:
            calls.append((f"{self.prefix}_suspend", kwargs))

        def resume_after_capture(self) -> None:
            calls.append((f"{self.prefix}_resume",))

        def close(self) -> None:
            calls.append((f"{self.prefix}_close",))

    rt = HelperRuntime(
        hud=_SpyOverlay("hud"),
        cursor=_SpyOverlay("cursor"),
        ann=_SpyOverlay("ann"),
        pip=_SpyOverlay("pip"),
    )

    buf = io.BytesIO()
    Image.new("RGB", (20, 16), (255, 128, 0)).save(buf, format="PNG")
    frame_b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    commands = [
        {"cmd": "hud_show", "status_text": "运行中", "target_rect": [0, 0, 1440, 900]},
        {"cmd": "hud_update", "status_text": "步骤 2"},
        {"cmd": "hud_suspend"},
        {"cmd": "hud_resume"},
        {"cmd": "hud_hide"},
        {"cmd": "cursor_move", "x": 300, "y": 400, "label": "移动", "pulse": True},
        {"cmd": "cursor_suspend"},
        {"cmd": "cursor_resume"},
        {"cmd": "cursor_hide"},
        {"cmd": "ann_show", "rect": [10, 20, 120, 60], "style": "step", "label": "第1步", "step": 1},
        {"cmd": "ann_suspend"},
        {"cmd": "ann_resume"},
        {"cmd": "ann_clear"},
        {
            "cmd": "pip_update",
            "process_name": "Finder",
            "action_status": "观察中",
            "last_point_norm": [500, 500],
            "frame_b64": frame_b64,
            "work_rect": [0, 25, 1440, 860],
        },
        {"cmd": "pip_suspend", "force": True},
        {"cmd": "pip_resume"},
        {"cmd": "pip_hide"},
    ]

    # 使用手动可控的流模拟父进程分批写指令后突然崩溃关闭管道（EOF，无 shutdown 指令）
    class _PipeStream:
        def __init__(self) -> None:
            self._lines: list[str] = [
                "\n",
                "{bad json\n",
                *(json.dumps(c) + "\n" for c in commands),
            ]
            self._idx = 0
            self._eof = threading.Event()

        def close_eof(self) -> None:
            self._eof.set()

        def readline(self) -> str:
            if self._idx < len(self._lines):
                line = self._lines[self._idx]
                self._idx += 1
                if self._idx == len(self._lines):
                    # 所有指令发完后立即触发 EOF，模拟父进程崩溃关闭 stdin
                    self._eof.set()
                return line
            self._eof.wait(timeout=1.0)
            return ""

    app_events: list[str] = []

    class _FakeNSApp:
        def setActivationPolicy_(self, policy: int) -> None:
            app_events.append(f"policy:{policy}")

        def finishLaunching(self) -> None:
            app_events.append("finishLaunching")

        def nextEventMatchingMask_untilDate_inMode_dequeue_(
            self, _mask: int, _date: Any, _mode: Any, _deq: bool
        ) -> Any:
            if "event_sent" not in app_events:
                return "fake_event"
            time.sleep(0.002)
            return None

        def sendEvent_(self, _ev: Any) -> None:
            app_events.append("event_sent")

    fake_ns_app = _FakeNSApp()
    fake_appkit = SimpleNamespace(
        NSApplication=SimpleNamespace(sharedApplication=lambda: fake_ns_app),
        NSApplicationActivationPolicyAccessory=1,
        NSEventMaskAny=0xFFFF,
        NSDefaultRunLoopMode="NSDefaultRunLoopMode",
        NSDate=SimpleNamespace(
            dateWithTimeIntervalSinceNow_=lambda _s: 0.01,
            distantPast=lambda: 0.0,
        ),
    )

    monkeypatch.delenv("AGYUSE_MACOS_HUD_HELPER", raising=False)
    exit_code = run_helper(
        stdin_stream=_PipeStream(),
        appkit=fake_appkit,
        runtime=rt,
        poll_interval_sec=0.005,
    )
    assert exit_code == 0
    assert macos_hud_helper.os.environ.get("AGYUSE_MACOS_HUD_HELPER") == "1"
    assert "policy:1" in app_events
    assert "finishLaunching" in app_events

    seen_ops = [c[0] for c in calls]
    for expected_op in (
        "hud_show",
        "hud_update",
        "hud_suspend",
        "hud_resume",
        "hud_hide",
        "cursor_move",
        "cursor_suspend",
        "cursor_resume",
        "cursor_hide",
        "ann_show",
        "ann_suspend",
        "ann_resume",
        "ann_clear",
        "pip_update",
        "pip_suspend",
        "pip_resume",
        "pip_hide",
        "hud_close",
        "cursor_close",
        "ann_close",
        "pip_close",
    ):
        assert expected_op in seen_ops

    pip_call = next(c for c in calls if c[0] == "pip_update")
    assert pip_call[1] == "Finder"
    assert pip_call[2] == (255, 128, 0, 255)

    # 显式 shutdown 指令应返回 False 通知主循环终止
    assert rt.handle_command({"cmd": "shutdown"}) is False


@pytest.mark.unit
def test_helper_idle_poll_backoff_wakeup_and_pip_frame_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 Helper 空闲降频(0.15s)、活跃响应(0.04s)、stdin 唤醒事件跳过与 pip 解码图像关闭。"""
    recorded_waits: list[float] = []
    sent_events: list[Any] = []
    posted_events: list[tuple[Any, bool]] = []
    closed_flags: list[bool] = []
    is_visible_state = {"visible": False}
    cmd_event = threading.Event()
    phase_gate = threading.Event()

    class _FakeOverlay:
        def is_visible(self) -> bool:
            return is_visible_state["visible"]

        def show(self, **_kwargs: Any) -> None:
            is_visible_state["visible"] = True

        def hide(self) -> None:
            is_visible_state["visible"] = False

        def close(self) -> None:
            is_visible_state["visible"] = False

    class _FakeEvent:
        def __init__(self, ev_type: int, subtype: int, data1: int) -> None:
            self._type = ev_type
            self._subtype = subtype
            self._data1 = data1

        def type(self) -> int:
            return self._type

        def subtype(self) -> int:
            return self._subtype

        def data1(self) -> int:
            return self._data1

    event_queue: list[Any] = []

    class _FakeNSApp:
        def setActivationPolicy_(self, _policy: int) -> None:
            pass

        def finishLaunching(self) -> None:
            pass

        def postEvent_atStart_(self, ev: Any, at_start: bool) -> None:
            posted_events.append((ev, at_start))
            event_queue.append(ev)

        def nextEventMatchingMask_untilDate_inMode_dequeue_(
            self, _mask: int, until_date: Any, _mode: Any, _deq: bool
        ) -> Any:
            if until_date > 0.0:
                recorded_waits.append(float(until_date))
                if len(recorded_waits) == 1:
                    # 首次空闲等待返回后，释放 reader 发送 hud_show
                    cmd_event.set()
                elif len(recorded_waits) == 2:
                    phase_gate.set()
            if event_queue:
                return event_queue.pop(0)
            time.sleep(0.002)
            return None

        def sendEvent_(self, ev: Any) -> None:
            sent_events.append(ev)

    class _ControlledStream:
        def __init__(self) -> None:
            self._step = 0

        def readline(self) -> str:
            if self._step == 0:
                self._step = 1
                cmd_event.wait(timeout=1.0)
                return json.dumps({"cmd": "hud_show", "status_text": "Active"}) + "\n"
            if self._step == 1:
                self._step = 2
                phase_gate.wait(timeout=1.0)
                return json.dumps({"cmd": "shutdown"}) + "\n"
            return ""

    fake_appkit = SimpleNamespace(
        NSApplication=SimpleNamespace(sharedApplication=lambda: _FakeNSApp()),
        NSApplicationActivationPolicyAccessory=1,
        NSEventTypeApplicationDefined=15,
        NSEventMaskAny=0xFFFF,
        NSDefaultRunLoopMode="NSDefaultRunLoopMode",
        NSMakePoint=lambda x, y: (x, y),
        NSEvent=SimpleNamespace(
            otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_=lambda t, _loc, _mod, _ts, _wn, _ctx, st, d1, _d2: _FakeEvent(
                t, st, d1
            )
        ),
        NSDate=SimpleNamespace(
            dateWithTimeIntervalSinceNow_=lambda sec: float(sec),
            distantPast=lambda: 0.0,
        ),
    )

    rt = HelperRuntime(hud=_FakeOverlay())
    exit_code = run_helper(
        stdin_stream=_ControlledStream(),
        appkit=fake_appkit,
        runtime=rt,
    )
    assert exit_code == 0
    assert macos_hud_helper.DEFAULT_ACTIVE_POLL_SEC == 0.04
    assert macos_hud_helper.DEFAULT_IDLE_POLL_SEC == 0.15
    assert recorded_waits[0] == pytest.approx(0.15)
    assert any(abs(w - 0.04) < 1e-6 for w in recorded_waits[1:])
    assert len(posted_events) >= 1
    assert all(at_start is True for _, at_start in posted_events)
    # 唤醒哑事件不得被误送入 sendEvent_
    assert sent_events == []

    # 验证 pip_update 解码生成的临时 Pillow Image 在 finally 中关闭
    class _TrackImage:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            self.closed = True
            closed_flags.append(True)

    tracked = _TrackImage()
    monkeypatch.setattr(macos_hud_helper, "_decode_png_b64", lambda _b64: tracked)

    class _FakePiP:
        def update_preview(self, *_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("simulated render failure")

        def close(self) -> None:
            pass

    rt_pip = HelperRuntime(pip=_FakePiP())
    with pytest.raises(RuntimeError, match="simulated render failure"):
        rt_pip.handle_command({"cmd": "pip_update", "frame_b64": "dummy"})
    assert tracked.closed is True
    assert closed_flags == [True]
