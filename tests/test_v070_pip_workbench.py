"""AGYUse 后台专属工作台与画中画（PiP）实时预览浮窗单元测试。"""

from __future__ import annotations

import ctypes
import sys
import time

import pytest
from PIL import Image, ImageChops

from agyuse import pip_overlay
from agyuse.dpi import Rect
from agyuse.overlay_hud import HUD_EX_STYLE
from agyuse.pip_overlay import (
    DEFAULT_PIP_HEIGHT,
    DEFAULT_PIP_WIDTH,
    DesktopPiPOverlay,
    MacOSPiPOverlay,
    _NoopPiPOverlay,
    build_pip_card_image,
    compute_pip_bounds,
    compute_pip_window_Origin,
    compute_pip_window_origin,
    create_platform_pip_overlay,
)

GWL_EXSTYLE = -20


def _wait_until(predicate, timeout: float = 2.5, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_build_pip_card_image_aspect_ratio_letterbox_centering():
    """验证 build_pip_card_image 对非卡片比例画面执行无变形 Letterbox 居中缩放。"""
    # 构造 100x400 窄长竖屏亮青色画面，嵌入 312x204 卡片视口时应左右保留深色 Letterbox 内衬
    tall_frame = Image.new("RGB", (100, 400), (32, 210, 235))
    img = build_pip_card_image(
        tall_frame,
        title="PiP · tall_app.exe",
        action_status="点击 [500,500]",
        card_width=312,
        card_height=204,
        scale=1.0,
    )
    assert img.mode == "RGBA"
    assert img.size == (312, 204)

    # 视口中心像素应为亮青色，而同水平线左右内衬应为深色
    mid_y = 116
    center_px = img.getpixel((156, mid_y))
    left_letterbox_px = img.getpixel((28, mid_y))
    right_letterbox_px = img.getpixel((284, mid_y))

    assert center_px[1] > 180 and center_px[2] > 200
    assert max(left_letterbox_px[:3]) < 35
    assert max(right_letterbox_px[:3]) < 35

    # 宽屏 800x100 亮橙色画面，上下应保留深色 Letterbox 内衬
    wide_frame = Image.new("RGB", (800, 100), (245, 130, 32))
    wide_img = build_pip_card_image(wide_frame, title="PiP · wide.exe")
    top_letterbox_px = wide_img.getpixel((156, 48))
    mid_wide_px = wide_img.getpixel((156, 116))
    bottom_letterbox_px = wide_img.getpixel((156, 184))

    assert mid_wide_px[0] > 200 and mid_wide_px[1] > 100
    assert max(top_letterbox_px[:3]) < 35
    assert max(bottom_letterbox_px[:3]) < 35


def test_build_pip_card_image_placeholder_obsidian_and_aurora_border():
    """验证 frame=None 占位渲染、深空黑曜石底板 Alpha 及四色极光描边特征。"""
    img = build_pip_card_image(
        None,
        title="PiP · 超长进程名称测试_very_long_process_name_for_truncation.exe",
        action_status="输入文本内容超长截断测试",
    )
    assert img.mode == "RGBA"
    assert img.size == (DEFAULT_PIP_WIDTH, DEFAULT_PIP_HEIGHT)

    # 四角最外侧存在柔和渐隐透明边缘，主体头栏深空黑曜石底板 Alpha 约 232
    assert img.getpixel((0, 0))[3] < 30
    header_bg = img.getpixel((156, 18))
    assert 215 <= header_bg[3] <= 245
    assert max(header_bg[:3]) < 45

    # 验证描边左右两侧呈不同极光色相（左侧偏 Google 蓝，右侧偏绿/金，绝非单色边框）
    left_border = img.getpixel((6, 102))
    right_border = img.getpixel((305, 102))
    assert left_border[2] > left_border[0]  # 蓝 > 红
    assert right_border[1] > 80 or right_border[0] > 80

    # 无帧占位视口内应有非零灰白文案像素（与全纯黑视口不同）
    viewport_crop = img.crop((80, 75, 232, 155))
    extrema = viewport_crop.getextrema()
    assert extrema[0][1] > 100  # 存在灰白占位文字高光像素


def test_build_pip_card_image_aurora_reticle_at_norm_point():
    """验证传入 last_point_norm 时在缩略图对应位置绘制极光蓝紫准星与中心高光。"""
    base_frame = Image.new("RGB", (300, 160), (24, 30, 42))
    without_reticle = build_pip_card_image(base_frame, last_point_norm=None)
    with_reticle = build_pip_card_image(base_frame, last_point_norm=(750.0, 250.0))

    diff = ImageChops.difference(without_reticle.convert("RGB"), with_reticle.convert("RGB"))
    bbox = diff.getbbox()
    assert bbox is not None

    # 准星位于右半区、上半视口，且最远变化点应在右半区 (x > 156)
    cx = (bbox[0] + bbox[2]) / 2.0
    cy = (bbox[1] + bbox[3]) / 2.0
    assert 190 <= cx <= 270
    assert 55 <= cy <= 115
    # 左下空白区域像素完全一致，证明准星仅局部绘制
    assert ImageChops.difference(
        without_reticle.crop((20, 140, 110, 190)).convert("RGB"),
        with_reticle.crop((20, 140, 110, 190)).convert("RGB"),
    ).getbbox() is None


def test_high_dpi_scaling_consistency():
    """验证高 DPI 下 build_pip_card_image 与 compute_pip_bounds 的尺寸按比例缩放一致。"""
    work = Rect(0, 0, 3840, 2080)
    frame = Image.new("RGB", (640, 360), (48, 64, 96))

    for scale in (1.0, 1.5, 2.0):
        img = build_pip_card_image(frame, scale=scale)
        x, y, w, h = compute_pip_bounds(work, scale=scale)
        assert img.size == (w, h)
        assert w == int(round(DEFAULT_PIP_WIDTH * scale))
        assert h == int(round(DEFAULT_PIP_HEIGHT * scale))
        assert x + w == work.right - int(round(18 * scale))
        assert y + h == work.bottom - int(round(18 * scale))


def test_compute_pip_bounds_four_corners_and_aliases():
    """验证 compute_pip_bounds 与 compute_pip_window_origin 四角工作区停靠与边界钳制。"""
    # 模拟 1920x1080 屏幕扣除底部 40px 任务栏后的工作区
    work = Rect(left=0, top=0, right=1920, bottom=1040)

    br = compute_pip_bounds(work, card_width=312, card_height=204, margin=18, corner="bottom_right")
    bl = compute_pip_bounds(work, card_width=312, card_height=204, margin=18, corner="bottom_left")
    tr = compute_pip_bounds(work, card_width=312, card_height=204, margin=18, corner="top_right")
    tl = compute_pip_bounds(work, card_width=312, card_height=204, margin=18, corner="top_left")

    assert br == (1920 - 18 - 312, 1040 - 18 - 204, 312, 204)
    assert bl == (18, 1040 - 18 - 204, 312, 204)
    assert tr == (1920 - 18 - 312, 18, 312, 204)
    assert tl == (18, 18, 312, 204)

    # 兼容别名与大小写命名一致性
    assert compute_pip_window_Origin is compute_pip_window_origin
    assert compute_pip_window_origin((100, 50, 1100, 850), 300, 200, margin=18, corner="bottom_right") == (
        1100 - 18 - 300,
        850 - 18 - 200,
    )

    with pytest.raises(ValueError):
        compute_pip_bounds(work, corner="center")  # type: ignore[arg-type]


def test_cross_platform_factory_and_noop_lifecycle(monkeypatch: pytest.MonkeyPatch):
    """验证 create_platform_pip_overlay 跨平台分发及无 GUI 会话安全降级生命周期。"""
    monkeypatch.setattr(pip_overlay.sys, "platform", "linux")
    linux_overlay = create_platform_pip_overlay(idle_timeout_sec=5.0)
    assert isinstance(linux_overlay, _NoopPiPOverlay)
    assert not linux_overlay.is_visible()
    assert not linux_overlay.is_capture_excluded()
    linux_overlay.update_preview(123, process_name="vim", action_status="输入", last_point_norm=(100, 200))
    linux_overlay.suspend_for_capture()
    linux_overlay.resume_after_capture()
    linux_overlay.release()
    linux_overlay.close()

    monkeypatch.setattr(pip_overlay.sys, "platform", "darwin")
    mac_overlay = create_platform_pip_overlay(idle_timeout_sec=0.5)
    assert isinstance(mac_overlay, MacOSPiPOverlay)
    # 在 Windows / 无 WindowServer 环境下调用 MacOSPiPOverlay 应安全无副作用降级
    mac_overlay.update_preview(
        0,
        process_name="Notes",
        action_status="点击 [320,480]",
        last_point_norm=(320, 480),
        frame=Image.new("RGB", (200, 120), (40, 80, 120)),
    )
    assert mac_overlay.is_visible()
    mac_overlay.suspend_for_capture()
    assert not mac_overlay.is_visible()
    mac_overlay.resume_after_capture()
    assert mac_overlay.is_visible()
    mac_overlay.release()
    assert not mac_overlay.is_visible()
    mac_overlay.close()
    assert not mac_overlay.is_visible()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows layered window test requires win32")
def test_windows_pip_overlay_styles_capture_exclusion_and_lifecycle():
    """验证 Windows 下 DesktopPiPOverlay 的分层无焦点样式、防截屏套娃与常驻复用生命周期。"""
    user32 = ctypes.windll.user32
    fg_before = user32.GetForegroundWindow()

    overlay = DesktopPiPOverlay(idle_timeout_sec=5.0, refresh_fps=2.0, exclude_from_capture=True)
    try:
        frame = Image.new("RGB", (320, 200), (66, 133, 244))
        overlay.update_preview(
            0,
            process_name="notepad.exe",
            action_status="点击 [420,510]",
            last_point_norm=(420.0, 510.0),
            frame=frame,
        )
        assert _wait_until(lambda: overlay.is_visible() and overlay._pip_hwnd != 0, timeout=2.5)
        pip_hwnd = overlay._pip_hwnd
        assert pip_hwnd != 0

        # 验证 WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        ex_style = user32.GetWindowLongW(pip_hwnd, GWL_EXSTYLE)
        assert (ex_style & HUD_EX_STYLE) == HUD_EX_STYLE
        # 不抢占前台焦点
        assert user32.GetForegroundWindow() == fg_before
        # 验证 WDA_EXCLUDEFROMCAPTURE 截屏防套娃属性
        assert overlay.is_capture_excluded() is True

        # 验证强制截屏兜底隐藏与恢复
        overlay.suspend_for_capture(force=True)
        assert not overlay.is_visible()
        overlay.resume_after_capture()
        assert overlay.is_visible()

        # release() 仅隐藏，常驻窗口句柄保持复用
        overlay.release()
        assert not overlay.is_visible()
        assert overlay._pip_hwnd == pip_hwnd
    finally:
        overlay.close()

    assert not overlay.is_visible()
    assert overlay._pip_hwnd == 0
    assert overlay._ui_thread is None
    assert overlay._capture_thread is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows background capture worker test requires win32")
def test_windows_pip_overlay_background_capture_and_idle_auto_hide(monkeypatch: pytest.MonkeyPatch):
    """验证后台抓屏线程安全调用 capture_window_image 刷新预览，以及空闲超时自动隐藏。"""
    capture_calls: list[int] = []

    def _fake_capture(hwnd: int) -> Image.Image | None:
        capture_calls.append(hwnd)
        return Image.new("RGB", (240, 160), (52, 168, 83))

    monkeypatch.setattr(pip_overlay, "capture_window_image", _fake_capture)

    overlay = DesktopPiPOverlay(
        idle_timeout_sec=0.45,
        refresh_fps=5.0,
        exclude_from_capture=False,
    )
    try:
        overlay.update_preview(
            hwnd=987654,
            process_name="calc.exe",
            action_status="观察中",
            last_point_norm=(500.0, 500.0),
        )
        assert _wait_until(lambda: overlay.is_visible() and len(capture_calls) >= 1, timeout=2.5)
        assert capture_calls[0] == 987654
        assert overlay.is_capture_excluded() is False

        # exclude_from_capture=False 时，suspend_for_capture 无需 force 即生效
        overlay.suspend_for_capture()
        assert not overlay.is_visible()
        overlay.resume_after_capture()
        assert overlay.is_visible()

        # 空闲超时后应自动隐藏（后台保鲜抓图不重置用户活跃计时器）
        assert _wait_until(lambda: not overlay.is_visible(), timeout=2.0)
    finally:
        overlay.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows graceful degradation test requires win32")
def test_windows_pip_overlay_degrades_gracefully_without_api(monkeypatch: pytest.MonkeyPatch):
    """验证 Win32 API 不可用时 DesktopPiPOverlay 安全空操作降级。"""
    monkeypatch.setattr(pip_overlay, "_get_api", lambda: None)
    overlay = DesktopPiPOverlay()
    overlay.update_preview(100, process_name="app.exe", action_status="点击")
    assert not overlay.is_visible()
    overlay.suspend_for_capture()
    overlay.resume_after_capture()
    overlay.release()
    overlay.close()


def test_macos_pip_overlay_retina_logical_scale_alignment(monkeypatch: pytest.MonkeyPatch):
    """验证 MacOSPiPOverlay 在 Retina 2x 屏下按 logical_scale=1.0 绘制，窗口与图像逻辑尺寸无 2x 膨胀。"""
    from types import SimpleNamespace

    from agyuse import macos_overlay

    recorded: dict = {}

    class _FakeNSImage:
        def __init__(self, size: tuple[int, int]) -> None:
            self.raw_size = size
            self.logical_size = None

        def setSize_(self, sz) -> None:
            self.logical_size = sz

    class _FakeWindow:
        def setFrame_display_(self, rect, _display: bool) -> None:
            recorded["win_frame"] = rect

        def orderFrontRegardless(self) -> None:
            recorded["shown"] = True

        def orderOut_(self, _sender) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeImageView:
        def setFrame_(self, rect) -> None:
            recorded["view_frame"] = rect

        def setImage_(self, img) -> None:
            recorded["ns_img"] = img

    fake_screen = SimpleNamespace(
        frame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=0.0),
            size=SimpleNamespace(width=1440.0, height=900.0),
        ),
        visibleFrame=lambda: SimpleNamespace(
            origin=SimpleNamespace(x=0.0, y=40.0),
            size=SimpleNamespace(width=1440.0, height=835.0),
        ),
        backingScaleFactor=lambda: 2.0,
    )
    fake_appkit = SimpleNamespace(
        NSScreen=SimpleNamespace(mainScreen=lambda: fake_screen),
        NSMakeRect=lambda x, y, w, h: (x, y, w, h),
        NSMakeSize=lambda w, h: (w, h),
    )
    fake_backend = SimpleNamespace(appkit=fake_appkit, quartz=None, apphelper=None)

    orig_build = pip_overlay.build_pip_card_image

    def _spy_build(*args, **kwargs):
        recorded["build_scale"] = kwargs.get("scale")
        img = orig_build(*args, **kwargs)
        recorded["card_size"] = img.size
        return img

    monkeypatch.setattr(pip_overlay, "build_pip_card_image", _spy_build)
    monkeypatch.setattr(
        macos_overlay,
        "_create_transparent_nswindow",
        lambda _appkit, _x, _y, _w, _h: (_FakeWindow(), _FakeImageView(), True),
    )
    monkeypatch.setattr(
        macos_overlay,
        "_pil_image_to_nsimage",
        lambda _appkit, img: _FakeNSImage(img.size),
    )

    overlay = MacOSPiPOverlay(card_width=312, card_height=204, margin=18, corner="bottom_right")
    try:
        overlay._visible = True
        overlay._process_name = "Safari"
        overlay._ui_sync_and_show(fake_backend)

        assert recorded["build_scale"] == 1.0
        assert recorded["card_size"] == (312, 204)
        assert recorded["win_frame"] == (1440.0 - 18.0 - 312.0, 40.0 + 18.0, 312.0, 204.0)
        assert recorded["view_frame"] == (0.0, 0.0, 312.0, 204.0)
        assert recorded["ns_img"].logical_size == (312.0, 204.0)
        assert recorded["shown"] is True
    finally:
        overlay.close()


def test_desktop_pip_overlay_close_falls_back_to_post_thread_quit(
    monkeypatch: pytest.MonkeyPatch,
):
    """当 PostMessageW(WM_APP_PIP_CLOSE) 失败时，close() 应回退到 PostThreadMessageW(WM_QUIT)。"""
    from types import SimpleNamespace

    calls: list[tuple[str, tuple]] = []
    fake_api = SimpleNamespace(
        user32=SimpleNamespace(
            PostMessageW=lambda *args: calls.append(("post_msg", args)) or 0,
            PostThreadMessageW=lambda *args: calls.append(("post_thread", args)) or 1,
        )
    )
    monkeypatch.setattr(pip_overlay, "_get_api", lambda: fake_api)

    overlay = DesktopPiPOverlay()
    overlay._pip_hwnd = 12345
    overlay._ui_thread_id = 67890
    overlay.close()

    assert calls == [
        ("post_msg", (12345, pip_overlay.WM_APP_PIP_CLOSE, 0, 0)),
        ("post_thread", (67890, pip_overlay.WM_QUIT, 0, 0)),
    ]
