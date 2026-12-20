"""AGYUse macOS 原生穿透 HUD 与虚拟小鼠标覆盖层（基于 AppKit / Quartz + 无依赖安全降级）。

特性：
- 当运行在 ``sys.platform == "darwin"`` 且存在可用的 WindowServer GUI 会话及 ``AppKit`` / ``Quartz`` 时，
  使用无边框、全透明、100% 鼠标点击穿透（``setIgnoresMouseEvents_(True)``）的 ``NSWindow`` 渲染：
  - ``MacOSOverlayHUD``：复用 Pillow 绘制 Antigravity 四色极光柔雾边界与深空黑曜石毛玻璃状态胶囊；
  - ``MacOSAgentCursorOverlay``：复用 Pillow 绘制 Antigravity 蓝紫渐变虚拟小鼠标指针与点击脉冲波纹；
  - 原生启用 ``setSharingType_(NSWindowSharingNone)`` 对截屏隐身（``is_capture_excluded()`` 返回 ``True``），
    并提供 ``suspend_for_capture()`` / ``resume_after_capture()`` 兜底防自污染。
- 当运行在非 macOS 平台、缺少 PyObjC（``AppKit`` / ``Quartz``）或当前进程无 WindowServer GUI 会话时，
  自动静默降级为空操作（No-Op），绝不抛出异常影响 MCP Stdio 通信。
"""

from __future__ import annotations

import atexit
import importlib
import io
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any

from PIL import Image

from .annotation_overlay import (
    DEFAULT_ANNOTATION_DURATION_MS,
    AnnotationItem,
    _normalize_style,
    build_annotation_canvas_image,
    compute_annotation_canvas_bounds,
)
from .dpi import Rect
from .overlay_hud import (
    DEFAULT_GLOW_PX,
    DEFAULT_MAX_GLOW_ALPHA,
    DEFAULT_STATUS_TEXT,
    build_glow_strip_image,
    build_pill_image,
    compute_adaptive_glow_px,
    compute_border_rects,
    compute_pill_rect,
)
from .visual_indicator import (
    DEFAULT_CURSOR_IDLE_SEC,
    _composite_ripple_frame,
    build_agent_cursor_image,
)


@dataclass(frozen=True)
class _MacOSBackend:
    """封装动态加载的 macOS AppKit / Quartz / AppHelper 模块引用。"""

    appkit: Any
    quartz: Any
    apphelper: Any | None


def _has_windowserver_session(quartz: Any) -> bool:
    """检测当前进程是否连接到交互式 macOS WindowServer GUI 会话。"""
    try:
        fn = getattr(quartz, "CGSessionCopyCurrentDictionary", None)
        if callable(fn):
            session_dict = fn()
            if not session_dict:
                return False
            # 若存在 kCGSessionOnConsoleKey 且明确为假（如纯 SSH 无图形会话），则降级
            on_console = session_dict.get("kCGSessionOnConsoleKey", True)
            if not bool(on_console):
                return False
    except Exception:
        return False
    return True


def _get_macos_backend() -> _MacOSBackend | None:
    """仅在 macOS + 可用 AppKit/Quartz + 有 GUI 会话时返回后端，否则静默返回 None。"""
    if sys.platform != "darwin":
        return None
    try:
        appkit = importlib.import_module("AppKit")
        quartz = importlib.import_module("Quartz")
    except Exception:
        return None

    if not _has_windowserver_session(quartz):
        return None

    try:
        apphelper = importlib.import_module("PyObjCTools.AppHelper")
    except Exception:
        apphelper = None

    return _MacOSBackend(appkit=appkit, quartz=quartz, apphelper=apphelper)


def _dispatch_main(backend: _MacOSBackend, fn: Any, *args: Any) -> None:
    """在 macOS 主线程安全调度 UI 操作；若无 AppHelper.callAfter 则直接异常保护执行。"""
    try:
        call_after = getattr(backend.apphelper, "callAfter", None) if backend.apphelper else None
        if callable(call_after):
            call_after(fn, *args)
        else:
            fn(*args)
    except Exception:
        pass


def _pil_image_to_nsimage(appkit: Any, img: Image.Image) -> Any:
    """将 Pillow RGBA 图像转换为 AppKit NSImage（失败时返回 None）。"""
    try:
        buf = io.BytesIO()
        rgba = img.convert("RGBA") if img.mode != "RGBA" else img
        rgba.save(buf, format="PNG")
        raw_bytes = buf.getvalue()
        ns_data = appkit.NSData.dataWithBytes_length_(raw_bytes, len(raw_bytes))
        return appkit.NSImage.alloc().initWithData_(ns_data)
    except Exception:
        return None


def _create_transparent_nswindow(
    appkit: Any, x: float, y: float, w: float, h: float
) -> tuple[Any, Any, bool]:
    """创建无边框、透明、鼠标点击穿透且对截屏隐身的 NSWindow。"""
    style_mask = getattr(appkit, "NSWindowStyleMaskBorderless", 0)
    backing = getattr(appkit, "NSBackingStoreBuffered", 2)
    rect = appkit.NSMakeRect(float(x), float(y), max(1.0, float(w)), max(1.0, float(h)))

    win = appkit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        rect, style_mask, backing, False
    )
    win.setOpaque_(False)
    win.setBackgroundColor_(appkit.NSColor.clearColor())
    if hasattr(win, "setHasShadow_"):
        win.setHasShadow_(False)
    win.setIgnoresMouseEvents_(True)

    status_level = getattr(appkit, "NSStatusWindowLevel", 25)
    win.setLevel_(status_level)

    if hasattr(win, "setCollectionBehavior_"):
        can_join = getattr(appkit, "NSWindowCollectionBehaviorCanJoinAllSpaces", 1 << 0)
        stationary = getattr(appkit, "NSWindowCollectionBehaviorStationary", 1 << 4)
        ignores_cycle = getattr(appkit, "NSWindowCollectionBehaviorIgnoresCycle", 1 << 6)
        win.setCollectionBehavior_(can_join | stationary | ignores_cycle)

    capture_excluded = False
    sharing_none = getattr(appkit, "NSWindowSharingNone", 0)
    if hasattr(win, "setSharingType_"):
        try:
            win.setSharingType_(sharing_none)
            capture_excluded = True
        except Exception:
            capture_excluded = False

    image_view = appkit.NSImageView.alloc().initWithFrame_(
        appkit.NSMakeRect(0.0, 0.0, max(1.0, float(w)), max(1.0, float(h)))
    )
    win.setContentView_(image_view)
    return win, image_view, capture_excluded


def _resolve_rect(target_rect: Any, backend: _MacOSBackend | None = None) -> tuple[Rect, float]:
    """将外部传入的 Rect / 4 元组 / None 解析为 (Rect, scale)。"""
    if isinstance(target_rect, Rect):
        return target_rect, 1.0
    if isinstance(target_rect, (tuple, list)) and len(target_rect) == 4:
        left, top, right, bottom = (int(v) for v in target_rect)
        return Rect(left=left, top=top, right=right, bottom=bottom), 1.0

    if backend is not None:
        try:
            main_screen = backend.appkit.NSScreen.mainScreen()
            if main_screen is not None:
                frame = main_screen.frame()
                scale = 1.0
                if hasattr(main_screen, "backingScaleFactor"):
                    scale = max(1.0, float(main_screen.backingScaleFactor()))
                w = max(1, int(round(frame.size.width)))
                h = max(1, int(round(frame.size.height)))
                x = int(round(frame.origin.x))
                y = int(round(frame.origin.y))
                return Rect(left=x, top=y, right=x + w, bottom=y + h), scale
        except Exception:
            pass

    return Rect(left=0, top=0, right=1440, bottom=900), 1.0


def _screen_height_for_flip(appkit: Any, fallback_rect: Rect) -> float:
    """获取主屏高度，用于将左上角原点坐标转换为 macOS Cocoa 左下角原点坐标。"""
    try:
        main_screen = appkit.NSScreen.mainScreen()
        if main_screen is not None:
            return float(main_screen.frame().size.height)
    except Exception:
        pass
    return float(max(1, fallback_rect.height))


def _to_cocoa_y(top_y: float, height: float, screen_h: float) -> float:
    """将桌面左上角坐标系的 (top_y, height) 转换为 Cocoa 左下角坐标系的 origin.y。"""
    return float(screen_h) - float(top_y) - float(height)


class MacOSOverlayHUD:
    """macOS 原生穿透 HUD 覆盖层（对齐 Windows ``DesktopOverlayHUD`` 方法契约）。

    在非 macOS 或无 WindowServer GUI 会话环境下自动静默降级为空操作（No-Op）。
    """

    def __init__(
        self,
        idle_hide_sec: float = 12.0,
        glow_px: int = DEFAULT_GLOW_PX,
        max_glow_alpha: int = DEFAULT_MAX_GLOW_ALPHA,
        exclude_from_capture: bool = True,
    ) -> None:
        self._idle_hide_sec = max(0.0, float(idle_hide_sec))
        self._glow_px = max(60, min(180, int(glow_px)))
        self._max_glow_alpha = max(40, min(140, int(max_glow_alpha)))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._lock = threading.RLock()

        self._status_text: str = DEFAULT_STATUS_TEXT
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._target_rect: Any = None
        self._idle_timer: threading.Timer | None = None

        # macOS 原生窗口句柄（仅在主线程创建/操作）
        self._border_windows: dict[str, tuple[Any, Any]] = {}
        self._pill_window: tuple[Any, Any] | None = None

    @property
    def status_text(self) -> str:
        with self._lock:
            return self._status_text

    def is_visible(self) -> bool:
        with self._lock:
            return bool(self._visible and not self._suspended and not self._closed)

    def is_capture_excluded(self) -> bool:
        """返回原生 HUD 窗口是否已启用 NSWindowSharingNone 截屏隐身。"""
        with self._lock:
            return bool(self._capture_excluded)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self._idle_hide_sec <= 0 or self._closed:
            return
        timer = threading.Timer(self._idle_hide_sec, self.hide)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def show(
        self,
        status_text: str = DEFAULT_STATUS_TEXT,
        target_rect: Any = None,
        *,
        monitor_rect: Any = None,
        monitor: Any = None,
    ) -> None:
        """非阻塞显示或刷新 macOS 原生四色极光柔雾与深空黑曜石状态胶囊 HUD。"""
        text = str(status_text or DEFAULT_STATUS_TEXT)
        resolved_target = target_rect
        if resolved_target is None and monitor is not None:
            resolved_target = getattr(monitor, "physical_rect", None)
        if resolved_target is None and monitor_rect is not None:
            resolved_target = monitor_rect

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            self._status_text = text
            if resolved_target is not None:
                self._target_rect = resolved_target
            self._visible = True
            self._arm_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return

        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def update_status(self, status_text: str) -> None:
        """非阻塞更新顶部 HUD 状态文案并刷新空闲隐藏定时器。"""
        text = str(status_text or DEFAULT_STATUS_TEXT)
        with self._lock:
            self._status_text = text
            if self._closed:
                return
            should_sync = self._visible and not self._suspended
            if should_sync:
                self._arm_idle_timer_locked()

        if not should_sync:
            return

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def hide(self) -> None:
        """非阻塞隐藏 HUD 窗口（常驻复用，不销毁窗口实例）。"""
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_windows)

    def release(self) -> None:
        """显式释放桌面控制视觉覆盖层（等同 hide()）。"""
        self.hide()

    def suspend_for_capture(self) -> None:
        """截屏前兜底隐藏：若原生截屏隐身未生效且当前可见，则临时隐藏避免拍入截图。"""
        with self._lock:
            if self._capture_excluded or not self._visible or self._suspended or self._closed:
                return
            self._suspended = True
            self._suspended_was_visible = True
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_windows)

    def resume_after_capture(self) -> None:
        """截屏后恢复显示（若先前因兜底策略被临时隐藏）。"""
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            if restore:
                self._arm_idle_timer_locked()

        if not restore:
            return

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def close(self) -> None:
        """永久关闭并销毁所有 macOS HUD 窗口资源。"""
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            self._capture_excluded = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            with self._lock:
                self._border_windows.clear()
                self._pill_window = None
            return
        _dispatch_main(backend, self._ui_close_windows)

    def __enter__(self) -> MacOSOverlayHUD:
        self.show()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ui_sync_and_show(self, backend: _MacOSBackend) -> None:
        try:
            with self._lock:
                if self._closed or not self._visible or self._suspended:
                    self._ui_hide_windows()
                    return
                text = self._status_text
                raw_target = self._target_rect

            rect, scale = _resolve_rect(raw_target, backend)
            if rect.width <= 0 or rect.height <= 0:
                return

            appkit = backend.appkit
            screen_h = _screen_height_for_flip(appkit, rect)
            all_excluded = bool(self._exclude_from_capture)

            # 1. 创建或更新四周极光柔雾边界窗口
            scaled_glow = compute_adaptive_glow_px(rect, scale=scale, base_glow_px=self._glow_px)
            edges = compute_border_rects(rect, scaled_glow)
            for edge_name, (ex, ey, ew, eh) in edges.items():
                if ew <= 0 or eh <= 0:
                    continue
                cocoa_y = _to_cocoa_y(ey, eh, screen_h)
                pair = self._border_windows.get(edge_name)
                if pair is None:
                    win, iv, excluded = _create_transparent_nswindow(appkit, ex, cocoa_y, ew, eh)
                    if not excluded:
                        all_excluded = False
                    self._border_windows[edge_name] = (win, iv)
                else:
                    win, iv = pair
                    win.setFrame_display_(
                        appkit.NSMakeRect(float(ex), float(cocoa_y), float(ew), float(eh)), True
                    )
                    iv.setFrame_(appkit.NSMakeRect(0.0, 0.0, float(ew), float(eh)))

                glow_img = build_glow_strip_image(edge_name, ew, eh, max_alpha=self._max_glow_alpha)
                ns_img = _pil_image_to_nsimage(appkit, glow_img)
                if ns_img is not None:
                    iv.setImage_(ns_img)
                win.orderFrontRegardless()

            # 2. 创建或更新顶部深空黑曜石毛玻璃状态胶囊
            max_w = max(220, rect.width - round(48 * scale))
            pill_img = build_pill_image(text, scale=scale, max_width=max_w)
            halo_pad = max(9, round(10 * scale))
            top_margin = round(14 * scale)
            px, py, pw, ph = compute_pill_rect(
                rect,
                pill_img.width,
                pill_img.height,
                top_margin=top_margin,
                halo_pad=halo_pad,
            )
            cocoa_py = _to_cocoa_y(py, ph, screen_h)

            if self._pill_window is None:
                pwin, piv, pexcluded = _create_transparent_nswindow(
                    appkit, px, cocoa_py, pw, ph
                )
                if not pexcluded:
                    all_excluded = False
                self._pill_window = (pwin, piv)
            else:
                pwin, piv = self._pill_window
                pwin.setFrame_display_(
                    appkit.NSMakeRect(float(px), float(cocoa_py), float(pw), float(ph)), True
                )
                piv.setFrame_(appkit.NSMakeRect(0.0, 0.0, float(pw), float(ph)))

            p_ns_img = _pil_image_to_nsimage(appkit, pill_img)
            if p_ns_img is not None:
                piv.setImage_(p_ns_img)
            pwin.orderFrontRegardless()

            with self._lock:
                self._capture_excluded = all_excluded
        except Exception:
            pass

    def _ui_hide_windows(self) -> None:
        try:
            for win, _ in list(self._border_windows.values()):
                try:
                    win.orderOut_(None)
                except Exception:
                    pass
            if self._pill_window is not None:
                try:
                    self._pill_window[0].orderOut_(None)
                except Exception:
                    pass
        except Exception:
            pass

    def _ui_close_windows(self) -> None:
        try:
            for win, _ in list(self._border_windows.values()):
                try:
                    win.orderOut_(None)
                    win.close()
                except Exception:
                    pass
            self._border_windows.clear()
            if self._pill_window is not None:
                try:
                    self._pill_window[0].orderOut_(None)
                    self._pill_window[0].close()
                except Exception:
                    pass
                self._pill_window = None
        except Exception:
            pass


class MacOSAgentCursorOverlay:
    """macOS 原生虚拟小鼠标指针与点击脉冲波纹覆盖层（对齐 ``AgentCursorOverlay`` 契约）。

    在非 macOS 或无 WindowServer GUI 会话环境下自动静默降级为空操作（No-Op）。
    """

    def __init__(
        self,
        idle_hide_sec: float = DEFAULT_CURSOR_IDLE_SEC,
        exclude_from_capture: bool = True,
    ) -> None:
        self._default_idle_sec = max(0.05, float(idle_hide_sec))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._lock = threading.RLock()

        self._x: int = 0
        self._y: int = 0
        self._label: str = ""
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._idle_timer: threading.Timer | None = None

        self._cursor_window: tuple[Any, Any] | None = None

    @property
    def state(self) -> tuple[int, int, str]:
        with self._lock:
            return (self._x, self._y, self._label)

    def is_visible(self) -> bool:
        with self._lock:
            return bool(self._visible and not self._suspended and not self._closed)

    def is_capture_excluded(self) -> bool:
        """返回虚拟小鼠标窗口是否已启用 NSWindowSharingNone 截屏隐身。"""
        with self._lock:
            return bool(self._capture_excluded)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _arm_idle_timer_locked(self, idle_sec: float) -> None:
        self._cancel_idle_timer_locked()
        sec = max(0.05, float(idle_sec))
        if self._closed:
            return
        timer = threading.Timer(sec, self.hide)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def move_to(
        self,
        x: int,
        y: int,
        smooth: bool = True,
        idle_sec: float = 2.0,
        label: str = "",
        *,
        action_kind: str = "move",
        pulse: bool | None = None,
    ) -> None:
        """非阻塞移动虚拟小鼠标至 (x, y) 并更新动作微标签。"""
        _ = smooth  # 保留参数签名与 Windows 版对称
        clean_label = str(label or "").strip()
        effective_pulse = bool(pulse) if pulse is not None else False
        resolved_idle = max(0.05, float(idle_sec)) if idle_sec is not None else self._default_idle_sec

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            self._x = int(x)
            self._y = int(y)
            self._label = clean_label
            self._visible = True
            self._arm_idle_timer_locked(resolved_idle)

        backend = _get_macos_backend()
        if backend is None:
            return

        _dispatch_main(
            backend,
            self._ui_render_cursor,
            backend,
            int(x),
            int(y),
            clean_label,
            effective_pulse,
            action_kind,
        )

    def click_pulse(
        self,
        x: int,
        y: int,
        label: str = "",
        *,
        action_kind: str = "click",
        idle_sec: float = 2.0,
    ) -> None:
        """在 (x, y) 处触发一次带点击波纹脉冲的虚拟小鼠标显示。"""
        self.move_to(
            x,
            y,
            smooth=False,
            idle_sec=idle_sec,
            label=label,
            action_kind=action_kind,
            pulse=True,
        )

    def hide(self) -> None:
        """非阻塞隐藏虚拟小鼠标窗口（常驻复用）。"""
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_window)

    def release(self) -> None:
        """显式隐藏虚拟小鼠标（等同 hide()）。"""
        self.hide()

    def suspend_for_capture(self) -> None:
        """截屏前兜底隐藏：若原生截屏隐身未生效且当前可见，则临时隐藏。"""
        with self._lock:
            if self._capture_excluded or not self._visible or self._suspended or self._closed:
                return
            self._suspended = True
            self._suspended_was_visible = True
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_window)

    def resume_after_capture(self) -> None:
        """截屏后恢复显示（若先前因兜底策略被临时隐藏）。"""
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            rx, ry, rlabel = self._x, self._y, self._label
            if restore:
                self._arm_idle_timer_locked(self._default_idle_sec)

        if not restore:
            return

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_render_cursor, backend, rx, ry, rlabel, False, "move")

    def close(self) -> None:
        """永久关闭并销毁虚拟小鼠标原生窗口。"""
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            self._capture_excluded = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            with self._lock:
                self._cursor_window = None
            return
        _dispatch_main(backend, self._ui_close_window)

    def _ui_render_cursor(
        self,
        backend: _MacOSBackend,
        x: int,
        y: int,
        label: str,
        pulse: bool,
        action_kind: str,
    ) -> None:
        try:
            with self._lock:
                if self._closed or not self._visible or self._suspended:
                    self._ui_hide_window()
                    return

            appkit = backend.appkit
            rect, scale = _resolve_rect(None, backend)
            screen_h = _screen_height_for_flip(appkit, rect)

            base_img, (tip_x, tip_y) = build_agent_cursor_image(
                label, scale=scale, pulse=pulse, quadrant="br"
            )
            if pulse:
                frame_img = _composite_ripple_frame(
                    base_img, tip_x, tip_y, scale, action_kind, progress=0.35
                )
            else:
                frame_img = base_img

            win_x = float(x - tip_x)
            win_y = _to_cocoa_y(y - tip_y, frame_img.height, screen_h)
            w = float(frame_img.width)
            h = float(frame_img.height)

            if self._cursor_window is None:
                cwin, civ, excluded = _create_transparent_nswindow(appkit, win_x, win_y, w, h)
                self._cursor_window = (cwin, civ)
                with self._lock:
                    self._capture_excluded = excluded
            else:
                cwin, civ = self._cursor_window
                cwin.setFrame_display_(appkit.NSMakeRect(win_x, win_y, w, h), True)
                civ.setFrame_(appkit.NSMakeRect(0.0, 0.0, w, h))

            ns_img = _pil_image_to_nsimage(appkit, frame_img)
            if ns_img is not None:
                civ.setImage_(ns_img)
            cwin.orderFrontRegardless()
            _ = time.monotonic()
        except Exception:
            pass

    def _ui_hide_window(self) -> None:
        try:
            if self._cursor_window is not None:
                self._cursor_window[0].orderOut_(None)
        except Exception:
            pass

    def _ui_close_window(self) -> None:
        try:
            if self._cursor_window is not None:
                try:
                    self._cursor_window[0].orderOut_(None)
                    self._cursor_window[0].close()
                except Exception:
                    pass
                self._cursor_window = None
        except Exception:
            pass


_DEFAULT_MACOS_CURSOR_LOCK = threading.Lock()
_DEFAULT_MACOS_CURSOR_OVERLAY: MacOSAgentCursorOverlay | None = None


def _get_default_macos_cursor_overlay() -> MacOSAgentCursorOverlay:
    global _DEFAULT_MACOS_CURSOR_OVERLAY
    if _DEFAULT_MACOS_CURSOR_OVERLAY is None:
        with _DEFAULT_MACOS_CURSOR_LOCK:
            if _DEFAULT_MACOS_CURSOR_OVERLAY is None:
                _DEFAULT_MACOS_CURSOR_OVERLAY = MacOSAgentCursorOverlay(
                    idle_hide_sec=DEFAULT_CURSOR_IDLE_SEC
                )
    return _DEFAULT_MACOS_CURSOR_OVERLAY


def hide_agent_cursor_macos() -> None:
    """便捷接口：立即隐藏全局复用的 macOS 虚拟小鼠标。"""
    with _DEFAULT_MACOS_CURSOR_LOCK:
        overlay = _DEFAULT_MACOS_CURSOR_OVERLAY
    if overlay is not None:
        overlay.hide()


def close_agent_cursor_macos() -> None:
    """便捷接口：永久关闭并销毁全局 macOS 虚拟小鼠标。"""
    global _DEFAULT_MACOS_CURSOR_OVERLAY
    with _DEFAULT_MACOS_CURSOR_LOCK:
        overlay = _DEFAULT_MACOS_CURSOR_OVERLAY
        _DEFAULT_MACOS_CURSOR_OVERLAY = None
    if overlay is not None:
        overlay.close()


def is_cursor_capture_excluded_macos() -> bool:
    """返回全局 macOS 虚拟小鼠标窗口是否已启用截屏隐身（未创建时默认返回 True）。"""
    with _DEFAULT_MACOS_CURSOR_LOCK:
        overlay = _DEFAULT_MACOS_CURSOR_OVERLAY
    if overlay is None:
        return True
    return overlay.is_capture_excluded()


def suspend_cursor_for_capture_macos() -> None:
    """截屏前兜底隐藏全局 macOS 虚拟小鼠标。"""
    with _DEFAULT_MACOS_CURSOR_LOCK:
        overlay = _DEFAULT_MACOS_CURSOR_OVERLAY
    if overlay is not None:
        overlay.suspend_for_capture()


def resume_cursor_after_capture_macos() -> None:
    """截屏后恢复全局 macOS 虚拟小鼠标显示。"""
    with _DEFAULT_MACOS_CURSOR_LOCK:
        overlay = _DEFAULT_MACOS_CURSOR_OVERLAY
    if overlay is not None:
        overlay.resume_after_capture()


atexit.register(close_agent_cursor_macos)


class MacOSAnnotationOverlay:
    """macOS 原生穿透屏幕极光圈注高亮层（对齐 Windows ``AnnotationOverlay`` 契约）。

    在非 macOS 或无 WindowServer GUI 会话环境下自动静默降级为空操作（No-Op）。
    """

    def __init__(
        self,
        default_duration_ms: int = DEFAULT_ANNOTATION_DURATION_MS,
        exclude_from_capture: bool = True,
    ) -> None:
        self._default_duration_ms = max(200, int(default_duration_ms))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._lock = threading.RLock()

        self._items: list[AnnotationItem] = []
        self._target_rect: Any = None
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._idle_timer: threading.Timer | None = None
        self._ann_window: tuple[Any, Any] | None = None

    @property
    def items(self) -> list[AnnotationItem]:
        with self._lock:
            return list(self._items)

    def is_visible(self) -> bool:
        with self._lock:
            return bool(self._visible and not self._suspended and not self._closed)

    def is_capture_excluded(self) -> bool:
        with self._lock:
            return bool(self._capture_excluded)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            try:
                self._idle_timer.cancel()
            except Exception:
                pass
            self._idle_timer = None

    def _arm_idle_timer_locked(self, duration_ms: int) -> None:
        self._cancel_idle_timer_locked()
        sec = max(0.2, duration_ms / 1000.0)
        if self._closed:
            return
        timer = threading.Timer(sec, self.clear)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def show(
        self,
        rect: Rect,
        *,
        style: str = "aurora",
        label: str = "",
        step: int | None = None,
        duration_ms: int | None = None,
        monitor: Any = None,
    ) -> None:
        """非阻塞显示或更新 macOS 极光圈注高亮框。"""
        norm_style = _normalize_style(style)
        dur_ms = max(200, min(60000, int(duration_ms or self._default_duration_ms)))
        clean_label = str(label or "").strip()
        resolved_target = getattr(monitor, "physical_rect", None) if monitor is not None else None

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            if norm_style == "step":
                existing = [it for it in self._items if it.style == "step"]
                step_no = int(step) if step is not None else (len(existing) + 1)
                new_item = AnnotationItem(rect=rect, style="step", label=clean_label, step=step_no)
                updated = [it for it in existing if it.step != step_no]
                updated.append(new_item)
                updated.sort(key=lambda it: it.step or 0)
                self._items = updated
            else:
                self._items = [
                    AnnotationItem(rect=rect, style=norm_style, label=clean_label, step=step)
                ]
            if resolved_target is not None:
                self._target_rect = resolved_target
            elif norm_style != "step":
                self._target_rect = None
            self._visible = True
            self._arm_idle_timer_locked(dur_ms)

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def clear(self) -> None:
        """清空圈注条目并隐藏原生窗口。"""
        with self._lock:
            self._items.clear()
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_window)

    def hide(self) -> None:
        self.clear()

    def release(self) -> None:
        self.clear()

    def suspend_for_capture(self) -> None:
        with self._lock:
            if self._capture_excluded or not self._visible or self._suspended or self._closed:
                return
            self._suspended = True
            self._suspended_was_visible = True
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_hide_window)

    def resume_after_capture(self) -> None:
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            if restore:
                self._arm_idle_timer_locked(self._default_duration_ms)

        if not restore:
            return
        backend = _get_macos_backend()
        if backend is None:
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def close(self) -> None:
        with self._lock:
            self._items.clear()
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            self._capture_excluded = False
            self._cancel_idle_timer_locked()

        backend = _get_macos_backend()
        if backend is None:
            with self._lock:
                self._ann_window = None
            return
        _dispatch_main(backend, self._ui_close_window)

    def _ui_sync_and_show(self, backend: _MacOSBackend) -> None:
        try:
            with self._lock:
                if self._closed or not self._visible or self._suspended or not self._items:
                    self._ui_hide_window()
                    return
                items = list(self._items)
                raw_target = self._target_rect

            appkit = backend.appkit
            mon_rect, _backing_scale = _resolve_rect(raw_target, backend)
            screen_h = _screen_height_for_flip(appkit, mon_rect)
            # macOS 窗口与 Quartz 均使用 logical points 坐标系，按 1.0 绘制避免 2x Retina 屏上边距与字号膨胀两倍
            logical_scale = 1.0
            canvas_rect = compute_annotation_canvas_bounds(items, mon_rect, scale=logical_scale)
            img = build_annotation_canvas_image(
                items, canvas_rect=canvas_rect, scale=logical_scale, monitor_rect=mon_rect
            )

            win_x = float(canvas_rect.left)
            win_y = _to_cocoa_y(canvas_rect.top, canvas_rect.height, screen_h)
            w = float(canvas_rect.width)
            h = float(canvas_rect.height)

            if self._ann_window is None:
                awin, aiv, excluded = _create_transparent_nswindow(appkit, win_x, win_y, w, h)
                self._ann_window = (awin, aiv)
                with self._lock:
                    self._capture_excluded = excluded
            else:
                awin, aiv = self._ann_window
                awin.setFrame_display_(appkit.NSMakeRect(win_x, win_y, w, h), True)
                aiv.setFrame_(appkit.NSMakeRect(0.0, 0.0, w, h))

            ns_img = _pil_image_to_nsimage(appkit, img)
            if ns_img is not None:
                aiv.setImage_(ns_img)
            awin.orderFrontRegardless()
        except Exception:
            pass

    def _ui_hide_window(self) -> None:
        try:
            if self._ann_window is not None:
                self._ann_window[0].orderOut_(None)
        except Exception:
            pass

    def _ui_close_window(self) -> None:
        try:
            if self._ann_window is not None:
                try:
                    self._ann_window[0].orderOut_(None)
                    self._ann_window[0].close()
                except Exception:
                    pass
                self._ann_window = None
        except Exception:
            pass
