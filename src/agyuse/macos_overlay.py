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
import base64
import importlib
import io
import json
import os
import subprocess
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
    _CLICK_LIKE_KINDS,
    DEFAULT_CURSOR_IDLE_MS,
    DEFAULT_CURSOR_IDLE_SEC,
    _composite_ripple_frame,
    build_agent_cursor_image,
    compute_badge_quadrant,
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


_ORIGINAL_GET_MACOS_BACKEND = _get_macos_backend


def _get_backing_scale(appkit: Any) -> float:
    """获取 macOS 主屏 Retina backingScaleFactor（失败或未提供时安全回退 1.0）。"""
    try:
        main_screen = appkit.NSScreen.mainScreen()
        if main_screen is not None and hasattr(main_screen, "backingScaleFactor"):
            return max(1.0, float(main_screen.backingScaleFactor()))
    except Exception:
        pass
    return 1.0


def _is_main_cfrunloop_running(backend: _MacOSBackend) -> bool:
    """检测当前进程主线程 Cocoa NSApplication / CFRunLoop 是否处于运行态。"""
    try:
        # 优先检查全局 NSApp，避免在纯 CLI 主进程调用 NSApplication.sharedApplication() 触发 Dock 图标
        ns_app = getattr(backend.appkit, "NSApp", None)
        if ns_app is not None and hasattr(ns_app, "isRunning"):
            if bool(ns_app.isRunning()):
                return True
    except Exception:
        pass
    try:
        quartz = backend.quartz
        get_main = getattr(quartz, "CFRunLoopGetMain", None)
        is_waiting = getattr(quartz, "CFRunLoopIsWaiting", None)
        if callable(get_main) and callable(is_waiting):
            main_rl = get_main()
            if main_rl is not None and bool(is_waiting(main_rl)):
                return True
    except Exception:
        pass
    return False


def _should_use_macos_helper(
    *,
    custom_backend: bool,
    in_helper: bool,
    backend: _MacOSBackend | None,
) -> bool:
    """判断是否应将 GUI 渲染指令桥接到常驻无 Dock 图标 macOS Helper 子进程。"""
    if in_helper or custom_backend:
        return False
    if os.environ.get("AGYUSE_MACOS_HUD_HELPER") == "1":
        return False
    # pytest 环境下默认禁用后台 Helper 子进程，防止 macOS CI 管道未关或退出挂死；
    # 专门验证 Helper 路由的单测可显式设置 AGYUSE_ALLOW_HELPER_IN_PYTEST=1。
    if (
        os.environ.get("PYTEST_CURRENT_TEST")
        and os.environ.get("AGYUSE_ALLOW_HELPER_IN_PYTEST") != "1"
    ):
        return False
    if sys.platform != "darwin":
        return False
    if _get_macos_backend is not _ORIGINAL_GET_MACOS_BACKEND:
        return False
    if backend is None:
        return False
    # 单元测试注入的 types.ModuleType Mock 模块通常无 __file__，保留进程内调度以 100% 兼容既有单测
    if not getattr(backend.appkit, "__file__", None) or not getattr(backend.quartz, "__file__", None):
        return False
    if _is_main_cfrunloop_running(backend):
        return False
    return True


def _serialize_rect(rect: Any) -> list[int] | None:
    """将 Rect 或 4 元组序列序列化为 [left, top, right, bottom]。"""
    if isinstance(rect, Rect):
        return [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    if isinstance(rect, (tuple, list)) and len(rect) == 4:
        return [int(v) for v in rect]
    return None


def _encode_pil_png_b64(img: Image.Image | None) -> str | None:
    """将 Pillow 图像编码为 UTF-8 Base64 PNG 字符串。"""
    if img is None:
        return None
    rgba: Image.Image | None = None
    try:
        buf = io.BytesIO()
        rgba = img.convert("RGBA") if img.mode != "RGBA" else img
        rgba.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None
    finally:
        if rgba is not None and rgba is not img:
            try:
                rgba.close()
            except Exception:
                pass


class _MacOSHudHelperClient:
    """常驻 macOS GUI Helper 渲染子进程单例客户端桥接器。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._closed = False

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def _spawn_locked(self) -> subprocess.Popen[bytes] | None:
        if self._closed:
            return None
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        try:
            env = os.environ.copy()
            env["AGYUSE_MACOS_HUD_HELPER"] = "1"
            self._proc = subprocess.Popen(
                [sys.executable, "-m", "agyuse.macos_hud_helper"],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                close_fds=True,
                start_new_session=False,
            )
            return self._proc
        except Exception:
            self._proc = None
            return None

    def _write_line_locked(self, proc: subprocess.Popen[bytes], line: bytes) -> bool:
        stdin = getattr(proc, "stdin", None)
        if stdin is None:
            return False
        try:
            stdin.write(line)
            stdin.flush()
            return True
        except Exception:
            return False

    def send(self, payload: dict[str, Any]) -> bool:
        """懒启动 Helper 子进程并发送单条 UTF-8 JSON Line 指令（不阻塞主业务）。"""
        try:
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:
            return False

        with self._lock:
            if self._closed:
                return False
            proc = self._spawn_locked()
            if proc is None:
                return False
            if self._write_line_locked(proc, line):
                return True
            # 若管道已断开则清理句柄并重拉一次
            self._cleanup_proc_locked()
            proc = self._spawn_locked()
            if proc is None:
                return False
            if self._write_line_locked(proc, line):
                return True
            self._cleanup_proc_locked()
            return False

    def send_if_running(self, payload: dict[str, Any]) -> bool:
        """仅当 Helper 子进程已在运行时发送指令（避免仅为 hide/close 触发进程启动）。"""
        try:
            line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        except Exception:
            return False

        with self._lock:
            if self._closed or self._proc is None or self._proc.poll() is not None:
                return False
            if self._write_line_locked(self._proc, line):
                return True
            self._cleanup_proc_locked()
            return False

    def _cleanup_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=0.2)
                except Exception:
                    if proc.poll() is None:
                        proc.kill()
        except Exception:
            pass

    def shutdown(self) -> None:
        """发送 shutdown 指令并回收 Helper 子进程，杜绝孤儿进程残留。"""
        with self._lock:
            self._closed = True
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        stdin = proc.stdin
        if stdin is not None:
            try:
                if proc.poll() is None:
                    stdin.write(b'{"cmd":"shutdown"}\n')
                    stdin.flush()
            except Exception:
                pass
            finally:
                try:
                    stdin.close()
                except Exception:
                    pass
        try:
            if proc.poll() is None:
                proc.wait(timeout=0.5)
        except Exception:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=0.3)
            except Exception:
                try:
                    if proc.poll() is None:
                        proc.kill()
                except Exception:
                    pass


_HUD_HELPER_CLIENT_LOCK = threading.Lock()
_HUD_HELPER_CLIENT: _MacOSHudHelperClient | None = None


def _get_hud_helper_client() -> _MacOSHudHelperClient:
    """获取进程级单例 _MacOSHudHelperClient。"""
    global _HUD_HELPER_CLIENT
    if _HUD_HELPER_CLIENT is None:
        with _HUD_HELPER_CLIENT_LOCK:
            if _HUD_HELPER_CLIENT is None:
                _HUD_HELPER_CLIENT = _MacOSHudHelperClient()
    return _HUD_HELPER_CLIENT


def _shutdown_hud_helper_client() -> None:
    """退出清理钩子：关闭常驻 macOS GUI Helper 子进程。"""
    global _HUD_HELPER_CLIENT
    with _HUD_HELPER_CLIENT_LOCK:
        client = _HUD_HELPER_CLIENT
        _HUD_HELPER_CLIENT = None
    if client is not None:
        client.shutdown()


atexit.register(_shutdown_hud_helper_client)


def _dispatch_main(backend: _MacOSBackend, fn: Any, *args: Any) -> None:
    """在 macOS 主线程安全调度 UI 操作；Helper 主线程直接执行，否则经 AppHelper.callAfter 派发。"""
    try:
        if (
            os.environ.get("AGYUSE_MACOS_HUD_HELPER") == "1"
            and threading.current_thread() is threading.main_thread()
        ):
            fn(*args)
            return
        call_after = getattr(backend.apphelper, "callAfter", None) if backend.apphelper else None
        if callable(call_after):
            call_after(fn, *args)
        else:
            fn(*args)
    except Exception:
        pass


def _pil_image_to_nsimage(
    appkit: Any,
    img: Image.Image,
    logical_size: tuple[float, float] | None = None,
) -> Any:
    """将 Pillow RGBA 图像转换为 AppKit NSImage，并在需要时设置 Retina 1x 逻辑点尺寸。"""
    rgba: Image.Image | None = None
    try:
        buf = io.BytesIO()
        rgba = img.convert("RGBA") if img.mode != "RGBA" else img
        rgba.save(buf, format="PNG")
        raw_bytes = buf.getvalue()
        ns_data = appkit.NSData.dataWithBytes_length_(raw_bytes, len(raw_bytes))
        ns_img = appkit.NSImage.alloc().initWithData_(ns_data)
        if (
            ns_img is not None
            and logical_size is not None
            and hasattr(ns_img, "setSize_")
            and hasattr(appkit, "NSMakeSize")
        ):
            lw, lh = logical_size
            ns_img.setSize_(appkit.NSMakeSize(max(1.0, float(lw)), max(1.0, float(lh))))
        return ns_img
    except Exception:
        return None
    finally:
        if rgba is not None and rgba is not img:
            try:
                rgba.close()
            except Exception:
                pass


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
    if hasattr(image_view, "setImageScaling_"):
        try:
            scale_prop = getattr(appkit, "NSImageScaleProportionallyUpOrDown", 3)
            image_view.setImageScaling_(scale_prop)
        except Exception:
            pass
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
            ns_screen = getattr(backend.appkit, "NSScreen", None)
            target_screen = None
            if ns_screen is not None:
                screens_fn = getattr(ns_screen, "screens", None)
                if callable(screens_fn):
                    screens = screens_fn()
                    if screens and len(screens) > 0:
                        target_screen = screens[0]
                if target_screen is None and callable(getattr(ns_screen, "mainScreen", None)):
                    target_screen = ns_screen.mainScreen()
            if target_screen is not None:
                frame = target_screen.frame()
                scale = 1.0
                if hasattr(target_screen, "backingScaleFactor"):
                    scale = max(1.0, float(target_screen.backingScaleFactor()))
                w = max(1, int(round(frame.size.width)))
                h = max(1, int(round(frame.size.height)))
                x = int(round(frame.origin.x))
                primary_h = _screen_height_for_flip(
                    backend.appkit, Rect(left=x, top=0, right=x + w, bottom=h)
                )
                top = int(round(primary_h - (float(frame.origin.y) + float(frame.size.height))))
                return Rect(left=x, top=top, right=x + w, bottom=top + h), scale
        except Exception:
            pass

    return Rect(left=0, top=0, right=1440, bottom=900), 1.0


def _screen_height_for_flip(appkit: Any, fallback_rect: Rect) -> float:
    """获取主屏（NSScreen.screens()[0]）高度，用于将左上角原点坐标转换为 macOS Cocoa 左下角原点坐标。"""
    try:
        ns_screen = getattr(appkit, "NSScreen", None)
        if ns_screen is not None:
            screens_fn = getattr(ns_screen, "screens", None)
            if callable(screens_fn):
                screens = screens_fn()
                if screens and len(screens) > 0:
                    return float(screens[0].frame().size.height)
            main_fn = getattr(ns_screen, "mainScreen", None)
            if callable(main_fn):
                main_screen = main_fn()
                if main_screen is not None:
                    return float(main_screen.frame().size.height)
    except Exception:
        pass
    return float(max(1, fallback_rect.height))


def _resolve_screen_for_point(appkit: Any, x: int, y: int) -> tuple[Rect, float]:
    """根据全局左上角逻辑坐标 (x, y) 匹配所在 macOS 屏幕的 Rect 与 backingScaleFactor。"""
    try:
        ns_screen = getattr(appkit, "NSScreen", None)
        screens: list[Any] = []
        if ns_screen is not None:
            screens_fn = getattr(ns_screen, "screens", None)
            if callable(screens_fn):
                screens = list(screens_fn() or [])
            if not screens and callable(getattr(ns_screen, "mainScreen", None)):
                ms = ns_screen.mainScreen()
                if ms is not None:
                    screens = [ms]
        if screens:
            primary_h = float(screens[0].frame().size.height)
            parsed: list[tuple[Rect, float]] = []
            for scr in screens:
                fr = scr.frame()
                sw = max(1, int(round(fr.size.width)))
                sh = max(1, int(round(fr.size.height)))
                sx = int(round(fr.origin.x))
                sy = int(round(primary_h - (float(fr.origin.y) + float(fr.size.height))))
                sc = (
                    max(1.0, float(scr.backingScaleFactor()))
                    if hasattr(scr, "backingScaleFactor")
                    else 1.0
                )
                r = Rect(left=sx, top=sy, right=sx + sw, bottom=sy + sh)
                if r.left <= x < r.right and r.top <= y < r.bottom:
                    return r, sc
                parsed.append((r, sc))
            if parsed:
                return min(
                    parsed,
                    key=lambda item: (
                        max(0, item[0].left - x, x - (item[0].right - 1)) ** 2
                        + max(0, item[0].top - y, y - (item[0].bottom - 1)) ** 2
                    ),
                )
    except Exception:
        pass
    return Rect(left=0, top=0, right=1440, bottom=900), _get_backing_scale(appkit)


def _to_cocoa_y(top_y: float, height: float, screen_h: float) -> float:
    """将桌面左上角坐标系的 (top_y, height) 转换为 Cocoa 左下角坐标系的 origin.y。"""
    return float(screen_h) - float(top_y) - float(height)


def _scale_rect(rect: Rect, factor: float) -> Rect:
    """将逻辑点 Rect 按 Retina 缩放倍率转换为渲染像素 Rect。"""
    if factor == 1.0:
        return rect
    return Rect(
        left=int(round(rect.left * factor)),
        top=int(round(rect.top * factor)),
        right=int(round(rect.right * factor)),
        bottom=int(round(rect.bottom * factor)),
    )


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
        *,
        _backend: Any = None,
        _in_helper: bool = False,
    ) -> None:
        self._idle_hide_sec = max(0.0, float(idle_hide_sec))
        self._glow_px = max(60, min(180, int(glow_px)))
        self._max_glow_alpha = max(40, min(140, int(max_glow_alpha)))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._backend = _backend
        self._custom_backend = _backend is not None
        self._in_helper = bool(_in_helper)
        self._lock = threading.RLock()

        self._status_text: str = DEFAULT_STATUS_TEXT
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._target_rect: Any = None
        self._idle_timer: threading.Timer | None = None
        self._idle_deadline: float | None = None

        # macOS 原生窗口句柄（仅在主线程创建/操作）
        self._border_windows: dict[str, tuple[Any, Any]] = {}
        self._pill_window: tuple[Any, Any] | None = None

    def _resolve_backend(self) -> _MacOSBackend | None:
        if self._custom_backend:
            return self._backend
        return _get_macos_backend()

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
        self._idle_deadline = None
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
        self._idle_deadline = time.monotonic() + self._idle_hide_sec
        # Helper 模式下由主线程事件循环轮询 _idle_deadline，禁止跨线程 Timer 直调 NSWindow
        if self._in_helper:
            return
        timer = threading.Timer(self._idle_hide_sec, self.hide)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def check_idle_timeout(self, now: float | None = None) -> bool:
        """在主线程检查空闲超时并自动隐藏 HUD（用于 Helper 主循环安全调度）。"""
        cur = time.monotonic() if now is None else float(now)
        with self._lock:
            if (
                self._closed
                or not self._visible
                or self._suspended
                or self._idle_deadline is None
                or cur < self._idle_deadline
            ):
                return False
        self.hide()
        return True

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
            current_target = self._target_rect

        backend = self._resolve_backend()
        if backend is None:
            return

        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            with self._lock:
                self._capture_excluded = bool(
                    self._exclude_from_capture and hasattr(backend.appkit, "NSWindowSharingNone")
                )
            _get_hud_helper_client().send(
                {
                    "cmd": "hud_show",
                    "status_text": text,
                    "target_rect": _serialize_rect(current_target),
                    "idle_hide_sec": self._idle_hide_sec,
                    "glow_px": self._glow_px,
                    "max_glow_alpha": self._max_glow_alpha,
                    "exclude_from_capture": self._exclude_from_capture,
                }
            )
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send({"cmd": "hud_update", "status_text": text})
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def hide(self) -> None:
        """非阻塞隐藏 HUD 窗口（常驻复用，不销毁窗口实例）。"""
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._cancel_idle_timer_locked()

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "hud_hide"})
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "hud_suspend"})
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send({"cmd": "hud_resume"})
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

        backend = self._resolve_backend()
        if backend is None:
            with self._lock:
                self._border_windows.clear()
                self._pill_window = None
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "hud_close"})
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

            rect, _ = _resolve_rect(raw_target, backend)
            if rect.width <= 0 or rect.height <= 0:
                return

            appkit = backend.appkit
            backing_scale = _get_backing_scale(appkit)
            screen_h = _screen_height_for_flip(appkit, rect)
            all_excluded = bool(self._exclude_from_capture)

            # 1. 创建或更新四周极光柔雾边界窗口（NSWindow 严格保持 1x 逻辑点，纹理按 backing_scale 渲染高清位图）
            scaled_glow = compute_adaptive_glow_px(rect, scale=1.0, base_glow_px=self._glow_px)
            edges = compute_border_rects(rect, scaled_glow)
            for edge_name, (ex, ey, ew, eh) in edges.items():
                if ew <= 0 or eh <= 0:
                    continue
                cocoa_y = _to_cocoa_y(ey, eh, screen_h)
                pair = self._border_windows.get(edge_name)
                if pair is None:
                    win, iv, excluded = _create_transparent_nswindow(appkit, ex, cocoa_y, ew, eh)
                    if not self._exclude_from_capture and hasattr(win, "setSharingType_"):
                        try:
                            win.setSharingType_(getattr(appkit, "NSWindowSharingReadOnly", 1))
                            excluded = False
                        except Exception:
                            pass
                    if not excluded:
                        all_excluded = False
                    self._border_windows[edge_name] = (win, iv)
                else:
                    win, iv = pair
                    win.setFrame_display_(
                        appkit.NSMakeRect(float(ex), float(cocoa_y), float(ew), float(eh)), True
                    )
                    iv.setFrame_(appkit.NSMakeRect(0.0, 0.0, float(ew), float(eh)))

                tex_w = max(1, int(round(ew * backing_scale)))
                tex_h = max(1, int(round(eh * backing_scale)))
                glow_img = build_glow_strip_image(
                    edge_name, tex_w, tex_h, max_alpha=self._max_glow_alpha
                )
                try:
                    ns_img = _pil_image_to_nsimage(appkit, glow_img, logical_size=(ew, eh))
                finally:
                    try:
                        glow_img.close()
                    except Exception:
                        pass
                if ns_img is not None:
                    iv.setImage_(ns_img)
                win.orderFrontRegardless()

            # 2. 创建或更新顶部深空黑曜石毛玻璃状态胶囊（Retina 2x 纹理 + 1x 逻辑窗口）
            max_w_1x = max(220, rect.width - 48)
            max_w_px = max(220, int(round(max_w_1x * backing_scale)))
            pill_img = build_pill_image(text, scale=backing_scale, max_width=max_w_px)
            pill_lw = max(1, int(round(pill_img.width / backing_scale)))
            pill_lh = max(1, int(round(pill_img.height / backing_scale)))
            halo_pad = max(9, round(10 * 1.0))
            top_margin = round(14 * 1.0)
            px, py, pw, ph = compute_pill_rect(
                rect,
                pill_lw,
                pill_lh,
                top_margin=top_margin,
                halo_pad=halo_pad,
            )
            cocoa_py = _to_cocoa_y(py, ph, screen_h)

            if self._pill_window is None:
                pwin, piv, pexcluded = _create_transparent_nswindow(
                    appkit, px, cocoa_py, pw, ph
                )
                if not self._exclude_from_capture and hasattr(pwin, "setSharingType_"):
                    try:
                        pwin.setSharingType_(getattr(appkit, "NSWindowSharingReadOnly", 1))
                        pexcluded = False
                    except Exception:
                        pass
                if not pexcluded:
                    all_excluded = False
                self._pill_window = (pwin, piv)
            else:
                pwin, piv = self._pill_window
                pwin.setFrame_display_(
                    appkit.NSMakeRect(float(px), float(cocoa_py), float(pw), float(ph)), True
                )
                piv.setFrame_(appkit.NSMakeRect(0.0, 0.0, float(pw), float(ph)))

            p_ns_img = _pil_image_to_nsimage(appkit, pill_img, logical_size=(pw, ph))
            try:
                pill_img.close()
            except Exception:
                pass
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
        *,
        _backend: Any = None,
        _in_helper: bool = False,
    ) -> None:
        self._default_idle_sec = max(0.05, float(idle_hide_sec))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._backend = _backend
        self._custom_backend = _backend is not None
        self._in_helper = bool(_in_helper)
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
        self._idle_deadline: float | None = None

        self._cursor_window: tuple[Any, Any] | None = None

    def _resolve_backend(self) -> _MacOSBackend | None:
        if self._custom_backend:
            return self._backend
        return _get_macos_backend()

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
        self._idle_deadline = None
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
        self._idle_deadline = time.monotonic() + sec
        # Helper 模式下由主线程事件循环轮询 _idle_deadline，禁止跨线程 Timer 直调 NSWindow
        if self._in_helper:
            return
        timer = threading.Timer(sec, self.hide)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def check_idle_timeout(self, now: float | None = None) -> bool:
        """在主线程检查空闲超时并自动隐藏虚拟小鼠标（用于 Helper 主循环安全调度）。"""
        cur = time.monotonic() if now is None else float(now)
        with self._lock:
            if (
                self._closed
                or not self._visible
                or self._suspended
                or self._idle_deadline is None
                or cur < self._idle_deadline
            ):
                return False
        self.hide()
        return True

    def move_to(
        self,
        x: int,
        y: int,
        smooth: bool = True,
        idle_sec: float = 2.0,
        label: str = "",
        *,
        action_label: str | None = None,
        action_kind: str = "move",
        pulse: bool | None = None,
        idle_ms: int | None = None,
    ) -> None:
        """非阻塞移动虚拟小鼠标至 (x, y) 并更新动作微标签。"""
        _ = smooth  # 保留参数签名与 Windows 版对称
        raw_label = action_label if action_label is not None else label
        clean_label = str(raw_label or "").strip()
        kind = str(action_kind or "move").strip().lower()
        effective_pulse = bool(pulse) if pulse is not None else (kind in _CLICK_LIKE_KINDS)
        if idle_ms is not None:
            resolved_idle = max(0.1, float(idle_ms) / 1000.0)
        elif idle_sec is not None:
            resolved_idle = max(0.05, float(idle_sec))
        else:
            resolved_idle = self._default_idle_sec

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            self._x = int(x)
            self._y = int(y)
            self._label = clean_label
            self._visible = True
            self._arm_idle_timer_locked(resolved_idle)

        backend = self._resolve_backend()
        if backend is None:
            return

        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            with self._lock:
                self._capture_excluded = bool(
                    self._exclude_from_capture and hasattr(backend.appkit, "NSWindowSharingNone")
                )
            _get_hud_helper_client().send(
                {
                    "cmd": "cursor_move",
                    "x": int(x),
                    "y": int(y),
                    "smooth": bool(smooth),
                    "idle_sec": resolved_idle,
                    "label": clean_label,
                    "action_label": clean_label,
                    "action_kind": kind,
                    "pulse": effective_pulse,
                    "exclude_from_capture": self._exclude_from_capture,
                }
            )
            return

        _dispatch_main(
            backend,
            self._ui_render_cursor,
            backend,
            int(x),
            int(y),
            clean_label,
            effective_pulse,
            kind,
        )

    def move_immediate(
        self,
        x: int,
        y: int,
        *,
        action_label: str | None = None,
        label: str = "",
        action_kind: str = "drag",
        idle_ms: int | None = None,
        idle_sec: float = 2.0,
    ) -> None:
        """非阻塞即时定位虚拟小鼠标（无平滑插值，适用于拖拽/滑屏实时跟随）。"""
        self.move_to(
            x,
            y,
            smooth=False,
            idle_sec=idle_sec,
            label=label,
            action_label=action_label,
            action_kind=action_kind,
            pulse=False,
            idle_ms=idle_ms,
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "cursor_hide"})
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "cursor_suspend"})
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send({"cmd": "cursor_resume"})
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

        backend = self._resolve_backend()
        if backend is None:
            with self._lock:
                self._cursor_window = None
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "cursor_close"})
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
            mon_rect, backing_scale = _resolve_screen_for_point(appkit, int(x), int(y))
            screen_h = _screen_height_for_flip(appkit, mon_rect)
            quadrant = compute_badge_quadrant(int(x), int(y), mon_rect, scale=1.0)

            base_img, (tip_x_px, tip_y_px) = build_agent_cursor_image(
                label, scale=backing_scale, pulse=pulse, quadrant=quadrant
            )
            frame_img = base_img
            try:
                if pulse:
                    frame_img = _composite_ripple_frame(
                        base_img, tip_x_px, tip_y_px, backing_scale, action_kind, progress=0.35
                    )

                tip_x = tip_x_px / backing_scale
                tip_y = tip_y_px / backing_scale
                lw = max(1.0, frame_img.width / backing_scale)
                lh = max(1.0, frame_img.height / backing_scale)
                win_x = float(x) - tip_x
                win_y = _to_cocoa_y(float(y) - tip_y, lh, screen_h)

                if self._cursor_window is None:
                    cwin, civ, excluded = _create_transparent_nswindow(appkit, win_x, win_y, lw, lh)
                    if not self._exclude_from_capture and hasattr(cwin, "setSharingType_"):
                        try:
                            cwin.setSharingType_(getattr(appkit, "NSWindowSharingReadOnly", 1))
                            excluded = False
                        except Exception:
                            pass
                    self._cursor_window = (cwin, civ)
                    with self._lock:
                        self._capture_excluded = excluded
                else:
                    cwin, civ = self._cursor_window
                    cwin.setFrame_display_(appkit.NSMakeRect(win_x, win_y, lw, lh), True)
                    civ.setFrame_(appkit.NSMakeRect(0.0, 0.0, lw, lh))

                ns_img = _pil_image_to_nsimage(appkit, frame_img, logical_size=(lw, lh))
            finally:
                if frame_img is not base_img:
                    try:
                        frame_img.close()
                    except Exception:
                        pass
                try:
                    base_img.close()
                except Exception:
                    pass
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


def show_agent_cursor_macos(
    px: int,
    py: int,
    action_label: str = "",
    duration_ms: int | None = None,
    *,
    action_kind: str = "move",
    pulse: bool | None = None,
    smooth: bool = True,
    idle_ms: int | None = None,
) -> None:
    """便捷接口：将全局复用的 macOS 虚拟小鼠标移动至 (px, py) 并显示动作微标签与波纹。"""
    resolved_idle_ms = (
        idle_ms
        if idle_ms is not None
        else (duration_ms if duration_ms is not None else DEFAULT_CURSOR_IDLE_MS)
    )
    resolved_kind = str(action_kind or "move").strip().lower()
    if pulse is None and resolved_kind == "move" and action_label:
        lbl = str(action_label)
        if any(k in lbl for k in ("点击", "双击", "右键", "中键", "长按")):
            pulse = True
            if "双击" in lbl:
                resolved_kind = "double_click"
            elif "右键" in lbl:
                resolved_kind = "right_click"
            elif "中键" in lbl:
                resolved_kind = "middle_click"
            elif "长按" in lbl:
                resolved_kind = "long_press"
            else:
                resolved_kind = "click"

    _get_default_macos_cursor_overlay().move_to(
        px,
        py,
        smooth=smooth,
        action_label=action_label,
        action_kind=resolved_kind,
        pulse=pulse,
        idle_ms=resolved_idle_ms,
    )


def move_agent_cursor_immediate_macos(
    px: int,
    py: int,
    action_label: str = "",
    *,
    action_kind: str = "drag",
    pulse: bool | None = None,
    idle_ms: int | None = None,
) -> None:
    """便捷接口：即时定位全局复用的 macOS 虚拟小鼠标（适用于拖拽/滑屏实时跟随）。"""
    resolved_idle_ms = idle_ms if idle_ms is not None else DEFAULT_CURSOR_IDLE_MS
    overlay = _get_default_macos_cursor_overlay()
    if pulse:
        overlay.move_to(
            px,
            py,
            smooth=False,
            action_label=action_label,
            action_kind=action_kind,
            pulse=True,
            idle_ms=resolved_idle_ms,
        )
    else:
        overlay.move_immediate(
            px,
            py,
            action_label=action_label,
            action_kind=action_kind,
            idle_ms=resolved_idle_ms,
        )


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
        *,
        _backend: Any = None,
        _in_helper: bool = False,
    ) -> None:
        self._default_duration_ms = max(200, int(default_duration_ms))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._backend = _backend
        self._custom_backend = _backend is not None
        self._in_helper = bool(_in_helper)
        self._lock = threading.RLock()

        self._items: list[AnnotationItem] = []
        self._target_rect: Any = None
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._idle_timer: threading.Timer | None = None
        self._idle_deadline: float | None = None
        self._ann_window: tuple[Any, Any] | None = None

    def _resolve_backend(self) -> _MacOSBackend | None:
        if self._custom_backend:
            return self._backend
        return _get_macos_backend()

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
        self._idle_deadline = None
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
        self._idle_deadline = time.monotonic() + sec
        # Helper 模式下由主线程事件循环轮询 _idle_deadline，禁止跨线程 Timer 直调 NSWindow
        if self._in_helper:
            return
        timer = threading.Timer(sec, self.clear)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def check_idle_timeout(self, now: float | None = None) -> bool:
        """在主线程检查展示超时并自动清空圈注（用于 Helper 主循环安全调度）。"""
        cur = time.monotonic() if now is None else float(now)
        with self._lock:
            if (
                self._closed
                or not self._visible
                or self._suspended
                or self._idle_deadline is None
                or cur < self._idle_deadline
            ):
                return False
        self.clear()
        return True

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
            current_target = self._target_rect

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            with self._lock:
                self._capture_excluded = bool(
                    self._exclude_from_capture and hasattr(backend.appkit, "NSWindowSharingNone")
                )
            _get_hud_helper_client().send(
                {
                    "cmd": "ann_show",
                    "rect": _serialize_rect(rect),
                    "style": norm_style,
                    "label": clean_label,
                    "step": step,
                    "duration_ms": dur_ms,
                    "monitor_rect": _serialize_rect(current_target),
                    "exclude_from_capture": self._exclude_from_capture,
                }
            )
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "ann_clear"})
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

        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "ann_suspend"})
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
        backend = self._resolve_backend()
        if backend is None:
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send({"cmd": "ann_resume"})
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

        backend = self._resolve_backend()
        if backend is None:
            with self._lock:
                self._ann_window = None
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "ann_close"})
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
            mon_rect, _ = _resolve_rect(raw_target, backend)
            backing_scale = _get_backing_scale(appkit)
            screen_h = _screen_height_for_flip(appkit, mon_rect)
            # 窗口几何坐标严格保持 1x logical points；内部按 backing_scale 渲染 Retina 2x 高清位图
            canvas_rect = compute_annotation_canvas_bounds(items, mon_rect, scale=1.0)
            if backing_scale > 1.0:
                render_canvas_rect = _scale_rect(canvas_rect, backing_scale)
                render_mon_rect = _scale_rect(mon_rect, backing_scale)
                render_items = [
                    AnnotationItem(
                        rect=_scale_rect(it.rect, backing_scale),
                        style=it.style,
                        label=it.label,
                        step=it.step,
                    )
                    for it in items
                ]
                img = build_annotation_canvas_image(
                    render_items,
                    canvas_rect=render_canvas_rect,
                    scale=backing_scale,
                    monitor_rect=render_mon_rect,
                )
            else:
                img = build_annotation_canvas_image(
                    items, canvas_rect=canvas_rect, scale=1.0, monitor_rect=mon_rect
                )

            win_x = float(canvas_rect.left)
            win_y = _to_cocoa_y(canvas_rect.top, canvas_rect.height, screen_h)
            w = float(canvas_rect.width)
            h = float(canvas_rect.height)

            if self._ann_window is None:
                awin, aiv, excluded = _create_transparent_nswindow(appkit, win_x, win_y, w, h)
                if not self._exclude_from_capture and hasattr(awin, "setSharingType_"):
                    try:
                        awin.setSharingType_(getattr(appkit, "NSWindowSharingReadOnly", 1))
                        excluded = False
                    except Exception:
                        pass
                self._ann_window = (awin, aiv)
                with self._lock:
                    self._capture_excluded = excluded
            else:
                awin, aiv = self._ann_window
                awin.setFrame_display_(appkit.NSMakeRect(win_x, win_y, w, h), True)
                aiv.setFrame_(appkit.NSMakeRect(0.0, 0.0, w, h))

            try:
                ns_img = _pil_image_to_nsimage(appkit, img, logical_size=(w, h))
            finally:
                try:
                    img.close()
                except Exception:
                    pass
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
