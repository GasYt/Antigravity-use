"""AGYUse macOS 常驻无 Dock 图标 GUI Helper 渲染子进程。

解决主进程 ``agyuse-mcp`` 运行在 Python ``asyncio`` Stdio 循环、未泵送 Cocoa ``NSApplication``
主线程 RunLoop 导致 ``AppHelper.callAfter`` 任务无法在真机 Mac 上执行的根因：
- 主线程初始化 ``NSApplication.sharedApplication()`` 并设置 ``NSApplicationActivationPolicyAccessory``，
  无 Dock 图标、不抢占菜单栏与前台焦点；
- 守护线程监听 ``sys.stdin`` UTF-8 JSON Lines 指令流，读到 EOF 或 ``shutdown`` 时立即通知主线程退出，
  100% 杜绝孤儿进程；
- 主线程通过轻量 ``NSApp.nextEventMatchingMask_untilDate_inMode_dequeue_`` 泵送 Cocoa 事件与命令队列，
  实时驱动进程内 ``MacOSOverlayHUD``、``MacOSAgentCursorOverlay``、``MacOSAnnotationOverlay``
  与 ``MacOSPiPOverlay`` 渲染透明穿透 ``NSWindow``。
"""

from __future__ import annotations

import base64
import contextlib
import importlib
import io
import json
import os
import queue
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

from PIL import Image

from .dpi import Rect
from .macos_overlay import (
    DEFAULT_ANNOTATION_DURATION_MS,
    DEFAULT_CURSOR_IDLE_SEC,
    DEFAULT_GLOW_PX,
    DEFAULT_MAX_GLOW_ALPHA,
    MacOSAgentCursorOverlay,
    MacOSAnnotationOverlay,
    MacOSOverlayHUD,
)
from .pip_overlay import (
    DEFAULT_IDLE_TIMEOUT_SEC,
    DEFAULT_PIP_HEIGHT,
    DEFAULT_PIP_MARGIN,
    DEFAULT_PIP_WIDTH,
    MacOSPiPOverlay,
)

try:
    import objc as _objc  # type: ignore[import-not-found]
except Exception:
    _objc = None  # type: ignore[assignment]

_WAKEUP_SUBTYPE = 0x4147  # "AG"，处于 signed short (-32768..32767) 范围内
_WAKEUP_DATA1 = 0x574B5550  # "WKUP"
DEFAULT_ACTIVE_POLL_SEC = 0.04
DEFAULT_IDLE_POLL_SEC = 0.15


def _parse_rect(raw: Any) -> Rect | None:
    """将序列化后的 4 元组矩形还原为 Rect。"""
    if isinstance(raw, Rect):
        return raw
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return Rect(int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        except Exception:
            return None
    return None


def _decode_png_b64(frame_b64: Any) -> Image.Image | None:
    """将 Base64 PNG 字符串安全解码为独立的 Pillow RGBA 图像副本。"""
    if not isinstance(frame_b64, str) or not frame_b64:
        return None
    try:
        raw = base64.b64decode(frame_b64)
        with Image.open(io.BytesIO(raw)) as img:
            return img.convert("RGBA")
    except Exception:
        return None


class HelperRuntime:
    """Helper 进程内四类 macOS 原生覆盖层的生命周期与指令分发器。"""

    def __init__(
        self,
        *,
        hud: Any = None,
        cursor: Any = None,
        ann: Any = None,
        pip: Any = None,
    ) -> None:
        self.hud = hud
        self.cursor = cursor
        self.ann = ann
        self.pip = pip
        self._hud_cfg: tuple[float, int, int, bool] | None = None
        self._cursor_cfg: bool | None = None
        self._ann_cfg: bool | None = None
        self._pip_cfg: tuple[str, int, int, int, bool] | None = None

    def _ensure_hud(self, payload: dict[str, Any]) -> Any:
        idle = float(payload.get("idle_hide_sec", 12.0))
        glow_px = int(payload.get("glow_px", DEFAULT_GLOW_PX))
        max_alpha = int(payload.get("max_glow_alpha", DEFAULT_MAX_GLOW_ALPHA))
        exclude = bool(payload.get("exclude_from_capture", True))
        cfg = (idle, glow_px, max_alpha, exclude)
        if self.hud is None:
            self.hud = MacOSOverlayHUD(
                idle_hide_sec=idle,
                glow_px=glow_px,
                max_glow_alpha=max_alpha,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._hud_cfg = cfg
        elif self._hud_cfg is not None and self._hud_cfg != cfg:
            try:
                self.hud.close()
            except Exception:
                pass
            self.hud = MacOSOverlayHUD(
                idle_hide_sec=idle,
                glow_px=glow_px,
                max_glow_alpha=max_alpha,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._hud_cfg = cfg
        return self.hud

    def _ensure_cursor(self, payload: dict[str, Any]) -> Any:
        exclude = bool(payload.get("exclude_from_capture", True))
        if self.cursor is None:
            self.cursor = MacOSAgentCursorOverlay(
                idle_hide_sec=DEFAULT_CURSOR_IDLE_SEC,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._cursor_cfg = exclude
        elif self._cursor_cfg is not None and self._cursor_cfg != exclude:
            try:
                self.cursor.close()
            except Exception:
                pass
            self.cursor = MacOSAgentCursorOverlay(
                idle_hide_sec=DEFAULT_CURSOR_IDLE_SEC,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._cursor_cfg = exclude
        return self.cursor

    def _ensure_ann(self, payload: dict[str, Any]) -> Any:
        exclude = bool(payload.get("exclude_from_capture", True))
        if self.ann is None:
            self.ann = MacOSAnnotationOverlay(
                default_duration_ms=DEFAULT_ANNOTATION_DURATION_MS,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._ann_cfg = exclude
        elif self._ann_cfg is not None and self._ann_cfg != exclude:
            try:
                self.ann.close()
            except Exception:
                pass
            self.ann = MacOSAnnotationOverlay(
                default_duration_ms=DEFAULT_ANNOTATION_DURATION_MS,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._ann_cfg = exclude
        return self.ann

    def _ensure_pip(self, payload: dict[str, Any]) -> Any:
        corner = str(payload.get("corner") or "bottom_right")
        margin = int(payload.get("margin", DEFAULT_PIP_MARGIN))
        card_w = int(payload.get("card_width", DEFAULT_PIP_WIDTH))
        card_h = int(payload.get("card_height", DEFAULT_PIP_HEIGHT))
        exclude = bool(payload.get("exclude_from_capture", True))
        cfg = (corner, margin, card_w, card_h, exclude)
        if self.pip is None:
            self.pip = MacOSPiPOverlay(
                idle_timeout_sec=float(payload.get("idle_timeout_sec", DEFAULT_IDLE_TIMEOUT_SEC)),
                corner=corner,  # type: ignore[arg-type]
                margin=margin,
                card_width=card_w,
                card_height=card_h,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._pip_cfg = cfg
        elif self._pip_cfg is not None and self._pip_cfg != cfg:
            try:
                self.pip.close()
            except Exception:
                pass
            self.pip = MacOSPiPOverlay(
                idle_timeout_sec=float(payload.get("idle_timeout_sec", DEFAULT_IDLE_TIMEOUT_SEC)),
                corner=corner,  # type: ignore[arg-type]
                margin=margin,
                card_width=card_w,
                card_height=card_h,
                exclude_from_capture=exclude,
                _in_helper=True,
            )
            self._pip_cfg = cfg
        return self.pip

    def handle_command(self, payload: dict[str, Any]) -> bool:
        """执行单条 JSON 指令；收到 shutdown 时返回 False 通知主循环退出。"""
        cmd = str(payload.get("cmd") or "").strip()
        if not cmd:
            return True
        if cmd == "shutdown":
            return False

        # --- HUD ---
        if cmd == "hud_show":
            hud = self._ensure_hud(payload)
            hud.show(
                status_text=str(payload.get("status_text") or ""),
                target_rect=_parse_rect(payload.get("target_rect")),
            )
        elif cmd == "hud_update":
            if self.hud is not None:
                self.hud.update_status(str(payload.get("status_text") or ""))
        elif cmd == "hud_hide":
            if self.hud is not None:
                self.hud.hide()
        elif cmd == "hud_suspend":
            if self.hud is not None:
                self.hud.suspend_for_capture()
        elif cmd == "hud_resume":
            if self.hud is not None:
                self.hud.resume_after_capture()
        elif cmd == "hud_close":
            if self.hud is not None:
                self.hud.close()

        # --- Cursor ---
        elif cmd == "cursor_move":
            cursor = self._ensure_cursor(payload)
            raw_lbl = (
                payload.get("action_label")
                if payload.get("action_label") is not None
                else payload.get("label")
            )
            cursor_kwargs: dict[str, Any] = {
                "smooth": bool(payload.get("smooth", True)),
                "idle_sec": float(payload.get("idle_sec", 2.0)),
                "label": str(raw_lbl or ""),
                "action_kind": str(payload.get("action_kind") or "move"),
                "pulse": payload.get("pulse"),
            }
            if payload.get("idle_ms") is not None:
                cursor_kwargs["idle_ms"] = int(payload["idle_ms"])
            cursor.move_to(
                int(payload.get("x", 0)),
                int(payload.get("y", 0)),
                **cursor_kwargs,
            )
        elif cmd == "cursor_hide":
            if self.cursor is not None:
                self.cursor.hide()
        elif cmd == "cursor_suspend":
            if self.cursor is not None:
                self.cursor.suspend_for_capture()
        elif cmd == "cursor_resume":
            if self.cursor is not None:
                self.cursor.resume_after_capture()
        elif cmd == "cursor_close":
            if self.cursor is not None:
                self.cursor.close()

        # --- Annotation ---
        elif cmd == "ann_show":
            rect = _parse_rect(payload.get("rect"))
            if rect is not None:
                ann = self._ensure_ann(payload)
                mon_rect = _parse_rect(payload.get("monitor_rect"))
                monitor = SimpleNamespace(physical_rect=mon_rect) if mon_rect is not None else None
                ann.show(
                    rect,
                    style=str(payload.get("style") or "aurora"),
                    label=str(payload.get("label") or ""),
                    step=payload.get("step"),
                    duration_ms=payload.get("duration_ms"),
                    monitor=monitor,
                )
        elif cmd == "ann_clear":
            if self.ann is not None:
                self.ann.clear()
        elif cmd == "ann_suspend":
            if self.ann is not None:
                self.ann.suspend_for_capture()
        elif cmd == "ann_resume":
            if self.ann is not None:
                self.ann.resume_after_capture()
        elif cmd == "ann_close":
            if self.ann is not None:
                self.ann.close()

        # --- PiP ---
        elif cmd == "pip_update":
            pip = self._ensure_pip(payload)
            raw_pt = payload.get("last_point_norm")
            pt_norm: tuple[float, float] | None = None
            if isinstance(raw_pt, (list, tuple)) and len(raw_pt) == 2:
                try:
                    pt_norm = (float(raw_pt[0]), float(raw_pt[1]))
                except Exception:
                    pt_norm = None
            frame = _decode_png_b64(payload.get("frame_b64"))
            try:
                pip.update_preview(
                    0,
                    process_name=str(payload.get("process_name") or ""),
                    action_status=str(payload.get("action_status") or ""),
                    last_point_norm=pt_norm,
                    frame=frame,
                    idle_timeout_sec=payload.get("idle_timeout_sec"),
                    work_rect=_parse_rect(payload.get("work_rect")),
                )
            finally:
                if frame is not None:
                    try:
                        frame.close()
                    except Exception:
                        pass
        elif cmd == "pip_hide":
            if self.pip is not None:
                self.pip.hide()
        elif cmd == "pip_suspend":
            if self.pip is not None:
                self.pip.suspend_for_capture(force=bool(payload.get("force", False)))
        elif cmd == "pip_resume":
            if self.pip is not None:
                self.pip.resume_after_capture()
        elif cmd == "pip_close":
            if self.pip is not None:
                self.pip.close()

        return True

    def has_visible_overlays(self) -> bool:
        """返回当前是否仍有任一原生覆盖层处于逻辑可见状态。"""
        for overlay in (self.hud, self.cursor, self.ann, self.pip):
            if overlay is None:
                continue
            is_vis = getattr(overlay, "is_visible", None)
            if callable(is_vis):
                try:
                    if bool(is_vis()):
                        return True
                except Exception:
                    continue
        return False

    def check_idle_timeouts(self, now: float | None = None) -> None:
        """在主线程检查所有活跃覆盖层的空闲超时并安全触发自动隐藏。"""
        cur = time.monotonic() if now is None else float(now)
        for overlay in (self.hud, self.cursor, self.ann, self.pip):
            if overlay is None:
                continue
            check_fn = getattr(overlay, "check_idle_timeout", None)
            if callable(check_fn):
                try:
                    check_fn(cur)
                except Exception:
                    pass

    def close_all(self) -> None:
        """关闭并清理全部已创建的覆盖层窗口资源。"""
        for overlay in (self.hud, self.cursor, self.ann, self.pip):
            if overlay is not None:
                try:
                    overlay.close()
                except Exception:
                    pass


def _autorelease_pool() -> Any:
    """在 PyObjC 可用时提供每轮事件循环的 Objective-C autorelease pool。"""
    pool_fn = getattr(_objc, "autorelease_pool", None) if _objc is not None else None
    if callable(pool_fn):
        try:
            return pool_fn()
        except Exception:
            pass
    return contextlib.nullcontext()


def _post_wakeup_event(app: Any, appkit: Any) -> None:
    """从 stdin 读取线程安全投递自定义 Cocoa 哑事件，立即唤醒主线程事件泵。"""
    if app is None or appkit is None:
        return
    post_fn = getattr(app, "postEvent_atStart_", None)
    ev_cls = getattr(appkit, "NSEvent", None)
    make_ev = (
        getattr(
            ev_cls,
            "otherEventWithType_location_modifierFlags_timestamp_windowNumber_context_subtype_data1_data2_",
            None,
        )
        if ev_cls is not None
        else None
    )
    if not callable(post_fn) or not callable(make_ev):
        return
    app_defined = getattr(
        appkit,
        "NSEventTypeApplicationDefined",
        getattr(appkit, "NSApplicationDefined", 15),
    )
    make_pt = getattr(appkit, "NSMakePoint", None)
    location = make_pt(0.0, 0.0) if callable(make_pt) else (0.0, 0.0)
    with _autorelease_pool():
        try:
            ev = make_ev(app_defined, location, 0, 0.0, 0, None, _WAKEUP_SUBTYPE, _WAKEUP_DATA1, 0)
            if ev is not None:
                post_fn(ev, True)
        except Exception:
            pass


def _is_wakeup_event(appkit: Any, event: Any) -> bool:
    """判断 Cocoa 事件是否为本模块投递的唤醒哑事件。"""
    app_defined = getattr(
        appkit,
        "NSEventTypeApplicationDefined",
        getattr(appkit, "NSApplicationDefined", 15),
    )
    try:
        ev_type = getattr(event, "type", None)
        ev_subtype = getattr(event, "subtype", None)
        ev_data1 = getattr(event, "data1", None)
        if not (callable(ev_type) and callable(ev_subtype) and callable(ev_data1)):
            return False
        return (
            ev_type() == app_defined
            and ev_subtype() == _WAKEUP_SUBTYPE
            and ev_data1() == _WAKEUP_DATA1
        )
    except Exception:
        return False


def _stdin_reader_loop(
    stdin_stream: Any,
    cmd_queue: queue.Queue[dict[str, Any] | None],
    stop_event: threading.Event,
    app: Any = None,
    appkit: Any = None,
) -> None:
    """守护线程：持续读取 UTF-8 JSON Lines，遇到 EOF 或 shutdown 立即触发停止。"""
    try:
        while not stop_event.is_set():
            line = stdin_stream.readline()
            if line == "":
                # 父进程退出或管道关闭 -> 立即通知主线程退出，避免孤儿进程
                cmd_queue.put(None)
                stop_event.set()
                _post_wakeup_event(app, appkit)
                return
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            cmd_queue.put(obj)
            if obj.get("cmd") == "shutdown":
                stop_event.set()
                _post_wakeup_event(app, appkit)
                return
            _post_wakeup_event(app, appkit)
    except Exception:
        cmd_queue.put(None)
        stop_event.set()
        _post_wakeup_event(app, appkit)


def _pump_cocoa_events(app: Any, appkit: Any, wait_sec: float = DEFAULT_ACTIVE_POLL_SEC) -> None:
    """泵送一轮 Cocoa NSApplication 主线程事件（含窗口刷新与 Timer 回调）。"""
    mask = getattr(appkit, "NSEventMaskAny", 0xFFFFFFFFFFFFFFFF)
    mode = getattr(appkit, "NSDefaultRunLoopMode", "kCFRunLoopDefaultMode")
    until_date = appkit.NSDate.dateWithTimeIntervalSinceNow_(float(wait_sec))
    while True:
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            mask, until_date, mode, True
        )
        if event is None:
            break
        if not _is_wakeup_event(appkit, event):
            app.sendEvent_(event)
        until_date = appkit.NSDate.distantPast()


_COALESCIBLE_CMDS = frozenset({"cursor_move", "pip_update"})


def _coalesce_commands(
    batch: list[dict[str, Any] | None],
) -> list[dict[str, Any] | None]:
    """合并批量队列中连续的同类高频指令，避免积压阻塞。

    - 连续多条 ``cursor_move`` 仅保留最后一条；
    - 连续多条 ``pip_update`` 仅保留最后一条（若新指令未携带 ``frame_b64`` 则继承上一条的有效帧）。
    """
    coalesced: list[dict[str, Any] | None] = []
    for item in batch:
        if item is None:
            coalesced.append(None)
            continue
        cmd = str(item.get("cmd") or "").strip()
        if (
            coalesced
            and coalesced[-1] is not None
            and cmd in _COALESCIBLE_CMDS
            and str(coalesced[-1].get("cmd") or "").strip() == cmd
        ):
            if cmd == "pip_update" and not item.get("frame_b64") and coalesced[-1].get("frame_b64"):
                merged = dict(item)
                merged["frame_b64"] = coalesced[-1]["frame_b64"]
                coalesced[-1] = merged
            else:
                coalesced[-1] = item
            continue
        coalesced.append(item)
    return coalesced


def run_helper(
    *,
    stdin_stream: Any = None,
    appkit: Any = None,
    runtime: HelperRuntime | None = None,
    poll_interval_sec: float = DEFAULT_ACTIVE_POLL_SEC,
    idle_poll_interval_sec: float = DEFAULT_IDLE_POLL_SEC,
) -> int:
    """启动常驻无 Dock 图标 macOS GUI Helper 主事件循环。"""
    os.environ["AGYUSE_MACOS_HUD_HELPER"] = "1"

    if appkit is None:
        try:
            appkit = importlib.import_module("AppKit")
        except Exception:
            return 1

    if stdin_stream is None:
        if hasattr(sys.stdin, "buffer"):
            stdin_stream = io.TextIOWrapper(sys.stdin.buffer, encoding="utf-8", errors="replace")
        else:
            stdin_stream = sys.stdin

    app = appkit.NSApplication.sharedApplication()
    # NSApplicationActivationPolicyAccessory = 1：无 Dock 图标、不抢占菜单栏与前台焦点
    accessory_policy = getattr(appkit, "NSApplicationActivationPolicyAccessory", 1)
    if hasattr(app, "setActivationPolicy_"):
        app.setActivationPolicy_(accessory_policy)
    if hasattr(app, "finishLaunching"):
        app.finishLaunching()

    cmd_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
    stop_event = threading.Event()
    rt = runtime if runtime is not None else HelperRuntime()
    active_wait = max(0.005, float(poll_interval_sec))
    idle_wait = max(active_wait, float(idle_poll_interval_sec))

    reader = threading.Thread(
        target=_stdin_reader_loop,
        args=(stdin_stream, cmd_queue, stop_event, app, appkit),
        name="agyuse-macos-helper-stdin",
        daemon=True,
    )
    reader.start()

    try:
        while True:
            with _autorelease_pool():
                should_exit = False
                batch: list[dict[str, Any] | None] = []
                while True:
                    try:
                        item = cmd_queue.get_nowait()
                    except queue.Empty:
                        break
                    batch.append(item)
                    if item is None:
                        break

                for item in _coalesce_commands(batch):
                    if item is None:
                        should_exit = True
                        break
                    try:
                        if not rt.handle_command(item):
                            should_exit = True
                            break
                    except Exception:
                        pass

                if should_exit or stop_event.is_set():
                    break

                rt.check_idle_timeouts()

                # 队列空闲且全部覆盖层均隐藏时拉长等待超时，保证空闲时近似 0% CPU
                wait_sec = active_wait if rt.has_visible_overlays() else idle_wait
                try:
                    _pump_cocoa_events(app, appkit, wait_sec=wait_sec)
                except Exception:
                    stop_event.wait(timeout=wait_sec)
                rt.check_idle_timeouts()
    finally:
        stop_event.set()
        rt.close_all()

    return 0


def main() -> int:
    """CLI 入口：``python -m agyuse.macos_hud_helper``。"""
    return run_helper()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
