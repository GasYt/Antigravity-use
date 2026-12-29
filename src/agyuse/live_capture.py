"""模型无关 Live 实时流的屏幕高频采样与变化门控模块。"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import io
import math
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from PIL import Image

try:
    import mss  # type: ignore[import-not-found]
except Exception:  # pragma: no cover
    mss = None  # type: ignore[assignment]

from agyuse.frame_history import (
    FrameHistoryStore,
    compute_thumb_fingerprint,
    fingerprint_diff_ratio,
)

LiveFrameReason = Literal["initial", "motion", "forced", "crop"]
CaptureFn = Callable[[str], tuple[Image.Image, str]]

_RESAMPLING_BILINEAR = getattr(getattr(Image, "Resampling", Image), "BILINEAR")


@dataclass(frozen=True, slots=True)
class LiveFrame:
    """单帧 Live 实时流关键帧数据与 JPEG 编码载体。"""

    seq: int
    timestamp: float
    target: str
    jpeg_bytes: bytes
    width: int
    height: int
    diff_ratio: float
    reason: LiveFrameReason
    title: str = ""
    crop_box: tuple[int, int, int, int] | None = None

    @property
    def base64_jpeg(self) -> str:
        """返回 JPEG 字节流的 ASCII Base64 编码字符串。"""
        return base64.b64encode(self.jpeg_bytes).decode("ascii")


@dataclass(slots=True)
class LiveCaptureConfig:
    """屏幕高频采样与变化门控配置。"""

    target: str = "screen"
    monitor_fps: float = 8.0
    max_emit_fps: float = 2.0
    motion_threshold: float = 0.015
    heartbeat_sec: float = 4.0
    max_dim: int = 1280
    jpeg_quality: int = 75

    def __post_init__(self) -> None:
        """校验配置参数合法性并规范化数值类型。"""
        if not isinstance(self.target, str) or not self.target.strip():
            raise ValueError(f"target 必须为非空字符串，当前为: {self.target!r}")
        self.target = self.target.strip()

        if not math.isfinite(self.monitor_fps) or not (1.0 <= self.monitor_fps <= 30.0):
            raise ValueError(
                f"monitor_fps 必须在 [1.0, 30.0] 范围内，当前为: {self.monitor_fps}"
            )
        self.monitor_fps = float(self.monitor_fps)

        if not math.isfinite(self.max_emit_fps) or not (0.2 <= self.max_emit_fps <= 15.0):
            raise ValueError(
                f"max_emit_fps 必须在 [0.2, 15.0] 范围内，当前为: {self.max_emit_fps}"
            )
        self.max_emit_fps = float(self.max_emit_fps)

        if not math.isfinite(self.motion_threshold) or not (0.0 <= self.motion_threshold <= 1.0):
            raise ValueError(
                f"motion_threshold 必须在 [0.0, 1.0] 范围内，当前为: {self.motion_threshold}"
            )
        self.motion_threshold = float(self.motion_threshold)

        if not math.isfinite(self.heartbeat_sec) or self.heartbeat_sec < 0.0:
            raise ValueError(
                f"heartbeat_sec 必须为非负有限数值，当前为: {self.heartbeat_sec}"
            )
        self.heartbeat_sec = float(self.heartbeat_sec)

        if self.max_dim < 1:
            raise ValueError(f"max_dim 必须 >= 1，当前为: {self.max_dim}")
        self.max_dim = int(self.max_dim)

        if not (1 <= self.jpeg_quality <= 100):
            raise ValueError(
                f"jpeg_quality 必须在 [1, 100] 范围内，当前为: {self.jpeg_quality}"
            )
        self.jpeg_quality = int(self.jpeg_quality)


def _encode_jpeg(
    image: Image.Image,
    *,
    max_dim: int | None,
    jpeg_quality: int,
) -> tuple[bytes, int, int]:
    """在纯内存中按需等比缩放图像并编码为 JPEG 字节流。"""
    work_img = image
    owns_work_img = False
    try:
        width, height = work_img.size
        if max_dim is not None and max(width, height) > max_dim:
            scale = max_dim / float(max(width, height))
            new_width = max(1, int(round(width * scale)))
            new_height = max(1, int(round(height * scale)))
            work_img = work_img.resize((new_width, new_height), _RESAMPLING_BILINEAR)
            owns_work_img = True
            width, height = work_img.size

        if work_img.mode not in ("RGB", "L"):
            converted = work_img.convert("RGB")
            if owns_work_img:
                work_img.close()
            work_img = converted
            owns_work_img = True

        buf = io.BytesIO()
        try:
            work_img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
            return buf.getvalue(), width, height
        finally:
            buf.close()
    finally:
        if owns_work_img:
            work_img.close()


def _safe_close_image(image: Image.Image | None) -> None:
    """安全释放临时 PIL Image 对象内存。"""
    if image is None:
        return
    close_fn = getattr(image, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _normalize_crop_box(
    crop_box: tuple[int, int, int, int],
) -> tuple[int, int, int, int]:
    """校验并规范化 norm_1000 坐标系局部裁剪框 [x1, y1, x2, y2]。"""
    if len(crop_box) != 4:
        raise ValueError(f"crop_box 必须包含 4 个元素 [x1, y1, x2, y2]，当前为: {crop_box!r}")

    coords: list[int] = []
    for val in crop_box:
        num = float(val)
        if not math.isfinite(num):
            raise ValueError(f"crop_box 坐标必须为有限数值，当前为: {crop_box!r}")
        coords.append(max(0, min(1000, int(round(num)))))

    x1, y1, x2, y2 = coords
    if x2 <= x1 or y2 <= y1:
        raise ValueError(f"crop_box 必须满足 x2 > x1 且 y2 > y1，当前为: {crop_box!r}")
    return (x1, y1, x2, y2)


def _crop_norm_image(
    image: Image.Image,
    crop_box: tuple[int, int, int, int],
) -> Image.Image:
    """按 norm_1000 坐标系裁剪出原始分辨率局部图像。"""
    w, h = image.size
    if w <= 0 or h <= 0:
        raise ValueError(f"源图像尺寸无效，无法裁剪: {image.size!r}")

    x1, y1, x2, y2 = crop_box
    px1 = max(0, min(w - 1, int(round((x1 / 1000.0) * w))))
    py1 = max(0, min(h - 1, int(round((y1 / 1000.0) * h))))
    px2 = max(px1 + 1, min(w, int(round((x2 / 1000.0) * w))))
    py2 = max(py1 + 1, min(h, int(round((y2 / 1000.0) * h))))
    return image.crop((px1, py1, px2, py2))


def _get_win32_window_title(hwnd: int, fallback: str) -> str:
    """在 Windows 平台安全读取窗口标题，失败时返回回退文本。"""
    if sys.platform != "win32":
        return fallback
    try:
        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return fallback
        buf = ctypes.create_unicode_buffer(length + 1)
        copied = int(user32.GetWindowTextW(hwnd, buf, length + 1))
        title = buf.value[:copied].strip() if copied > 0 else ""
        return title or fallback
    except Exception:
        return fallback


def _parse_hwnd_target(target: str) -> int | None:
    """从 `hwnd:<id>` 目标字符串中解析窗口句柄。"""
    if not target.lower().startswith("hwnd:"):
        return None
    raw = target.split(":", 1)[1].strip()
    if not raw:
        return None
    try:
        hwnd = int(raw, 0)
    except ValueError:
        return None
    return hwnd if hwnd > 0 else None


_MSS_TLS = threading.local()


def _close_tls_mss() -> None:
    """安全关闭并清理当前线程缓存的 mss.MSS 实例。"""
    sct = getattr(_MSS_TLS, "sct", None)
    _MSS_TLS.sct = None
    _MSS_TLS.mss_cls = None
    if sct is None:
        return
    close_fn = getattr(sct, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass
        return
    exit_fn = getattr(sct, "__exit__", None)
    if callable(exit_fn):
        try:
            exit_fn(None, None, None)
        except Exception:
            pass


def _get_tls_mss() -> Any:
    """获取或初始化当前线程复用的 mss.MSS 实例。"""
    if mss is None:
        raise RuntimeError("未安装 mss 且无法使用 Win32 窗口抓图，请传入自定义 capture_fn")
    mss_cls = mss.MSS
    sct = getattr(_MSS_TLS, "sct", None)
    cached_cls = getattr(_MSS_TLS, "mss_cls", None)
    if sct is None or cached_cls is not mss_cls:
        _close_tls_mss()
        sct = mss_cls()
        _MSS_TLS.sct = sct
        _MSS_TLS.mss_cls = mss_cls
    return sct


def _grab_once_from_mss(sct: Any, target: str) -> tuple[Image.Image, str]:
    """使用给定的 mss.MSS 实例抓取目标显示器图像。"""
    monitors = getattr(sct, "monitors", None) or []
    if not monitors:
        raise RuntimeError("mss 未检测到可用显示器")
    if target.strip().lower() in ("all", "virtual"):
        monitor = monitors[0]
    else:
        monitor = monitors[1] if len(monitors) > 1 else monitors[0]
    shot = sct.grab(monitor)
    img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    return img, target


def _grab_with_tls_mss(target: str) -> tuple[Image.Image, str]:
    """复用线程局部 mss.MSS 实例抓屏；发生异常时销毁重建并重试一次。"""
    sct = _get_tls_mss()
    try:
        return _grab_once_from_mss(sct, target)
    except Exception:
        _close_tls_mss()
        sct = _get_tls_mss()
        return _grab_once_from_mss(sct, target)


def _resolve_target_hwnd(target: str) -> tuple[int | None, str | None]:
    """解析目标字符串为 (hwnd, 窗口标题)；不适用或解析失败时返回 (None, None)。"""
    norm = target.strip()
    lower = norm.lower()

    hwnd = _parse_hwnd_target(norm)
    if hwnd is not None:
        return hwnd, None

    if lower == "active_window":
        try:
            from agyuse.policy import get_foreground_window_info

            info = get_foreground_window_info()
            if info is not None:
                fg_hwnd = int(getattr(info, "hwnd", 0) or 0)
                if fg_hwnd > 0:
                    title = (getattr(info, "title", "") or "").strip() or None
                    return fg_hwnd, title
        except Exception:
            return None, None
        return None, None

    if lower.startswith("process:"):
        proc_name = norm.split(":", 1)[1].strip()
        if not proc_name:
            return None, None
        try:
            from agyuse.policy import list_top_windows

            windows = list_top_windows(process_filter=proc_name)
            for win in windows:
                win_hwnd = int(getattr(win, "hwnd", 0) or 0)
                if win_hwnd > 0:
                    title = (getattr(win, "title", "") or "").strip() or None
                    return win_hwnd, title
        except Exception:
            return None, None
        return None, None

    return None, None


def _default_capture(target: str) -> tuple[Image.Image, str]:
    """默认屏幕抓取函数：Win32 窗口目标优先无焦点抓图，其余或失败时回退复用 mss。"""
    if sys.platform == "win32":
        hwnd, resolved_title = _resolve_target_hwnd(target)
        if hwnd is not None:
            try:
                from agyuse.background_win32 import capture_window_image

                win_img = capture_window_image(hwnd)
                if win_img is not None:
                    title = resolved_title or _get_win32_window_title(hwnd, target)
                    return win_img, title
            except Exception:
                pass

    return _grab_with_tls_mss(target)


def _wake_waiter(fut: asyncio.Future[None]) -> None:
    """在目标事件循环线程中安全唤醒异步等待 Future。"""
    if not fut.done():
        fut.set_result(None)


class LiveScreenStream:
    """线程安全的屏幕高频采样与亮度指纹变化门控流。"""

    def __init__(
        self,
        config: LiveCaptureConfig | None = None,
        *,
        capture_fn: CaptureFn | None = None,
        history_store: FrameHistoryStore | None = None,
    ) -> None:
        """初始化 Live 采样流配置、抓屏器与异步等待队列。"""
        self._config = config if config is not None else LiveCaptureConfig()
        self._owns_captured_image = (capture_fn is None) or (capture_fn is _default_capture)
        self._capture_fn: CaptureFn = capture_fn if capture_fn is not None else _default_capture
        self._history_store = history_store

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._running = False
        self._stop_epoch = 0

        self._seq = 0
        self._sampled_frames = 0
        self._emitted_frames = 0
        self._skipped_frames = 0
        self._last_diff_ratio = 0.0

        self._last_emitted_fp: bytes | None = None
        self._last_emit_mono: float | None = None
        self._force_next = False

        self._latest_frame: LiveFrame | None = None
        self._unread_frame: LiveFrame | None = None
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Future[None]]] = []

    def start(self) -> None:
        """启动后台守护线程，按 monitor_fps 执行高频采样与变化门控。"""
        with self._lock:
            if self._running and self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._running = True
            self._thread = threading.Thread(
                target=self._sample_loop,
                name="agyuse-live-capture",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """停止后台采样线程并唤醒阻塞等待中的异步消费者。"""
        with self._lock:
            was_running = self._running or (self._thread is not None)
            self._running = False
            self._stop_event.set()
            thread = self._thread
            self._thread = None
            if was_running:
                self._stop_epoch += 1
            self._notify_waiters_locked()

        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def __enter__(self) -> LiveScreenStream:
        """支持上下文管理器协议自动启动采样流。"""
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        """退出上下文管理器时自动停止采样流。"""
        self.stop()

    def request_force_frame(self) -> None:
        """标记下一次采样立即推送，不受静止变化阈值阻挡。"""
        with self._lock:
            self._force_next = True

    def get_latest_frame(self) -> LiveFrame | None:
        """返回最近一次生成的 LiveFrame；若尚未生成任何帧则返回 None。"""
        with self._lock:
            return self._latest_frame

    def stats(self) -> dict[str, Any]:
        """返回当前采样流运行状态与帧门控统计指标。"""
        with self._lock:
            sampled = self._sampled_frames
            skipped = self._skipped_frames
            skip_ratio = (skipped / sampled) if sampled > 0 else 0.0
            return {
                "running": self._running,
                "sampled_frames": sampled,
                "emitted_frames": self._emitted_frames,
                "skipped_frames": skipped,
                "skip_ratio": skip_ratio,
                "last_diff_ratio": float(self._last_diff_ratio),
                "monitor_fps": self._config.monitor_fps,
                "max_emit_fps": self._config.max_emit_fps,
            }

    def capture_once(
        self,
        reason: LiveFrameReason = "forced",
        crop_box: tuple[int, int, int, int] | None = None,
    ) -> LiveFrame:
        """立即抓取一帧并编码返回；传入 crop_box 时按 norm_1000 裁剪出局部高清原图。"""
        norm_crop = _normalize_crop_box(crop_box) if crop_box is not None else None
        image, title = self._capture_fn(self._config.target)
        try:
            now_wall = time.time()
            now_mono = time.monotonic()

            if norm_crop is not None:
                cropped = _crop_norm_image(image, norm_crop)
                try:
                    jpeg_bytes, width, height = _encode_jpeg(
                        cropped,
                        max_dim=None,
                        jpeg_quality=self._config.jpeg_quality,
                    )
                finally:
                    cropped.close()

                with self._lock:
                    self._sampled_frames += 1
                    self._emitted_frames += 1
                    self._seq += 1
                    self._last_diff_ratio = 1.0
                    frame = LiveFrame(
                        seq=self._seq,
                        timestamp=now_wall,
                        target=self._config.target,
                        jpeg_bytes=jpeg_bytes,
                        width=width,
                        height=height,
                        diff_ratio=1.0,
                        reason=reason,
                        title=title,
                        crop_box=norm_crop,
                    )
                    self._publish_frame_locked(frame)
                return frame

            fp = compute_thumb_fingerprint(image)
            jpeg_bytes, width, height = _encode_jpeg(
                image,
                max_dim=self._config.max_dim,
                jpeg_quality=self._config.jpeg_quality,
            )

            with self._lock:
                self._sampled_frames += 1
                diff_ratio = (
                    1.0
                    if self._last_emitted_fp is None
                    else fingerprint_diff_ratio(self._last_emitted_fp, fp)
                )
                self._last_diff_ratio = float(diff_ratio)
                self._last_emitted_fp = fp
                self._last_emit_mono = now_mono
                self._force_next = False
                self._emitted_frames += 1
                self._seq += 1
                frame = LiveFrame(
                    seq=self._seq,
                    timestamp=now_wall,
                    target=self._config.target,
                    jpeg_bytes=jpeg_bytes,
                    width=width,
                    height=height,
                    diff_ratio=diff_ratio,
                    reason=reason,
                    title=title,
                    crop_box=None,
                )
                self._publish_frame_locked(frame)

            if self._history_store is not None:
                self._history_store.record(
                    image,
                    title=title,
                    target=self._config.target,
                    now=now_mono,
                )

            return frame
        finally:
            if self._owns_captured_image:
                _safe_close_image(image)

    async def next_frame(self, timeout: float | None = None) -> LiveFrame | None:
        """异步等待下一帧关键帧；超时或在等待期间流被停止则返回 None。"""
        loop = asyncio.get_running_loop()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))

        with self._lock:
            start_stop_epoch = self._stop_epoch

        while True:
            with self._lock:
                if self._unread_frame is not None:
                    frame = self._unread_frame
                    self._unread_frame = None
                    return frame

                if self._stop_epoch != start_stop_epoch and not self._running:
                    return None

                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.0:
                        return None
                else:
                    remaining = None

                fut = loop.create_future()
                waiter = (loop, fut)
                self._waiters.append(waiter)

            try:
                if remaining is None:
                    await fut
                else:
                    await asyncio.wait_for(fut, timeout=remaining)
            except TimeoutError:
                self._remove_waiter(waiter)
                # 兜底检查超时瞬间是否已有新帧入槽
                with self._lock:
                    if self._unread_frame is not None:
                        frame = self._unread_frame
                        self._unread_frame = None
                        return frame
                return None
            except BaseException:
                self._remove_waiter(waiter)
                raise

    def _remove_waiter(
        self,
        waiter: tuple[asyncio.AbstractEventLoop, asyncio.Future[None]],
    ) -> None:
        """从等待队列中安全移除已结束或已取消的等待句柄。"""
        with self._lock:
            if waiter in self._waiters:
                self._waiters.remove(waiter)

    def _notify_waiters_locked(self) -> None:
        """通知所有已注册的异步等待者（调用方需持有 _lock）。"""
        if not self._waiters:
            return
        pending = self._waiters
        self._waiters = []
        for loop, fut in pending:
            if fut.done():
                continue
            try:
                loop.call_soon_threadsafe(_wake_waiter, fut)
            except RuntimeError:
                # 事件循环已关闭时安全忽略
                continue

    def _publish_frame_locked(self, frame: LiveFrame) -> None:
        """更新最新帧槽与有界未读缓冲（仅保留最新一帧）并唤醒等待者（需持有 _lock）。"""
        self._latest_frame = frame
        self._unread_frame = frame
        self._notify_waiters_locked()

    def _sample_loop(self) -> None:
        """后台高频采样与变化门控循环。"""
        sample_interval = 1.0 / self._config.monitor_fps
        min_emit_interval = 1.0 / self._config.max_emit_fps

        try:
            while not self._stop_event.is_set():
                cycle_start = time.monotonic()
                try:
                    self._step_once(cycle_start, min_emit_interval)
                except Exception:
                    # 单次采样异常不应终止守护线程
                    pass

                elapsed = time.monotonic() - cycle_start
                wait_sec = max(0.0, sample_interval - elapsed)
                if self._stop_event.wait(wait_sec):
                    break
        finally:
            _close_tls_mss()

    def _step_once(self, now_mono: float, min_emit_interval: float) -> None:
        """执行单次采样、指纹变化门控、推送限流及历史存档。"""
        image, title = self._capture_fn(self._config.target)
        try:
            now_wall = time.time()
            fp = compute_thumb_fingerprint(image)

            with self._lock:
                self._sampled_frames += 1

                is_initial = self._last_emitted_fp is None
                diff_ratio = (
                    1.0
                    if is_initial
                    else fingerprint_diff_ratio(self._last_emitted_fp, fp)  # type: ignore[arg-type]
                )
                self._last_diff_ratio = float(diff_ratio)

                heartbeat_due = (
                    not is_initial
                    and self._config.heartbeat_sec > 0.0
                    and self._last_emit_mono is not None
                    and (now_mono - self._last_emit_mono) >= self._config.heartbeat_sec
                )
                has_motion = (not is_initial) and (diff_ratio >= self._config.motion_threshold)
                forced = self._force_next

                should_trigger = is_initial or forced or has_motion or heartbeat_due
                rate_allowed = (
                    is_initial
                    or self._last_emit_mono is None
                    or (now_mono - self._last_emit_mono) >= min_emit_interval
                )

                if not (should_trigger and rate_allowed):
                    self._skipped_frames += 1
                    return

                if is_initial:
                    reason: LiveFrameReason = "initial"
                elif forced or (heartbeat_due and not has_motion):
                    reason = "forced"
                else:
                    reason = "motion"

            # 在锁外执行 JPEG 编码，避免持锁阻塞 get_latest_frame / stats / next_frame
            jpeg_bytes, width, height = _encode_jpeg(
                image,
                max_dim=self._config.max_dim,
                jpeg_quality=self._config.jpeg_quality,
            )

            with self._lock:
                self._last_emitted_fp = fp
                self._last_emit_mono = now_mono
                self._force_next = False
                self._emitted_frames += 1
                self._seq += 1
                frame = LiveFrame(
                    seq=self._seq,
                    timestamp=now_wall,
                    target=self._config.target,
                    jpeg_bytes=jpeg_bytes,
                    width=width,
                    height=height,
                    diff_ratio=diff_ratio,
                    reason=reason,
                    title=title,
                    crop_box=None,
                )
                self._publish_frame_locked(frame)

            if self._history_store is not None:
                self._history_store.record(
                    image,
                    title=title,
                    target=self._config.target,
                    now=now_mono,
                )
        finally:
            if self._owns_captured_image:
                _safe_close_image(image)
