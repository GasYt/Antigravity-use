"""点击前邻域像素防漂移校验、动作后视觉反应检测与重复点击计数提醒模块。"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass

from PIL import Image

_RESAMPLING_BILINEAR = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
_FULLSCREEN_MAX_SAMPLE_DIM = 240
_MAX_DRIFT_GUARD_KEYS = 512


@dataclass(frozen=True, slots=True)
class PatchDiffResult:
    """局部邻域或全图采样像素差分结果。"""

    changed: bool
    diff_ratio: float
    changed_pixels: int
    total_pixels: int


@dataclass(frozen=True, slots=True)
class DriftCheckResult:
    """点击前防漂移校验结果。"""

    allow: bool
    stale: bool
    insisted: bool
    diff: PatchDiffResult
    reason: str


@dataclass(frozen=True, slots=True)
class RepeatClickHint:
    """重复点击无反应统计与提示结果。"""

    same_spot_count: int
    no_effect_streak: int
    warning: str | None


@dataclass(frozen=True, slots=True)
class _ClickRecord:
    """单次点击历史记录。"""

    target_key: str
    cx: int
    cy: int
    visual_changed: bool
    ts: float


def _empty_rgb_image() -> Image.Image:
    """返回空的 RGB 图像占位，避免空裁剪导致异常。"""
    return Image.new("RGB", (0, 0))


def _is_empty_image(image: Image.Image | None) -> bool:
    """判断图像对象是否为空或零尺寸。"""
    return image is None or image.width <= 0 or image.height <= 0


def _coerce_coord(value: int | float) -> int | None:
    """将坐标安全转换为整数；若非有限数字则返回 None。"""
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(num):
        return None
    return int(round(num))


def extract_patch(
    image: Image.Image,
    cx: int,
    cy: int,
    half_w: int = 60,
    half_h: int = 40,
) -> Image.Image:
    """以 (cx, cy) 为中心裁剪最大 (2*half_w, 2*half_h) 邻域，并安全 clamp 到图像边界。"""
    if _is_empty_image(image):
        return _empty_rgb_image()

    cx_i = _coerce_coord(cx)
    cy_i = _coerce_coord(cy)
    hw_i = _coerce_coord(half_w)
    hh_i = _coerce_coord(half_h)
    if cx_i is None or cy_i is None or hw_i is None or hh_i is None:
        return _empty_rgb_image()
    if hw_i <= 0 or hh_i <= 0:
        return _empty_rgb_image()

    width, height = image.size
    left = max(0, min(width, cx_i - hw_i))
    top = max(0, min(height, cy_i - hh_i))
    right = max(0, min(width, cx_i + hw_i))
    bottom = max(0, min(height, cy_i + hh_i))

    if right <= left or bottom <= top:
        return _empty_rgb_image()
    return image.crop((left, top, right, bottom))


def compare_patches(
    before: Image.Image,
    after: Image.Image,
    channel_delta: int = 20,
    min_changed_pixels: int = 24,
    change_ratio_threshold: float = 0.05,
    step: int = 2,
) -> PatchDiffResult:
    """按采样步长比对两幅图像 RGB 最大通道差，过滤细微光标闪烁噪点。"""
    before_empty = _is_empty_image(before)
    after_empty = _is_empty_image(after)

    if before_empty and after_empty:
        return PatchDiffResult(changed=False, diff_ratio=0.0, changed_pixels=0, total_pixels=0)
    if before_empty != after_empty:
        non_empty = after if before_empty else before
        area = max(1, non_empty.width * non_empty.height)
        return PatchDiffResult(changed=True, diff_ratio=1.0, changed_pixels=area, total_pixels=area)

    before_rgb = before if before.mode == "RGB" else before.convert("RGB")
    after_rgb = after if after.mode == "RGB" else after.convert("RGB")
    if after_rgb.size != before_rgb.size:
        after_rgb = after_rgb.resize(before_rgb.size, _RESAMPLING_BILINEAR)

    width, height = before_rgb.size
    step_val = max(1, int(step))
    delta_threshold = max(0, int(channel_delta))

    b_bytes = before_rgb.tobytes()
    a_bytes = after_rgb.tobytes()
    row_stride = width * 3

    changed_pixels = 0
    total_pixels = 0
    for y in range(0, height, step_val):
        row_offset = y * row_stride
        for x in range(0, width, step_val):
            idx = row_offset + x * 3
            dr = abs(b_bytes[idx] - a_bytes[idx])
            dg = abs(b_bytes[idx + 1] - a_bytes[idx + 1])
            db = abs(b_bytes[idx + 2] - a_bytes[idx + 2])
            total_pixels += 1
            if dr > delta_threshold or dg > delta_threshold or db > delta_threshold:
                changed_pixels += 1

    diff_ratio = (changed_pixels / total_pixels) if total_pixels > 0 else 0.0
    changed = (changed_pixels >= min_changed_pixels) and (diff_ratio >= change_ratio_threshold)
    return PatchDiffResult(
        changed=changed,
        diff_ratio=diff_ratio,
        changed_pixels=changed_pixels,
        total_pixels=total_pixels,
    )


def detect_visual_reaction(
    before: Image.Image,
    after: Image.Image,
    cx: int | None = None,
    cy: int | None = None,
    half_w: int = 80,
    half_h: int = 60,
    *,
    channel_delta: int = 20,
    min_changed_pixels: int = 24,
    change_ratio_threshold: float = 0.05,
    step: int = 2,
) -> PatchDiffResult:
    """动作执行后检测目标周围邻域（或全图缩放采样）是否产生真实画面变化。"""
    if cx is not None and cy is not None:
        before_patch = extract_patch(before, cx, cy, half_w=half_w, half_h=half_h)
        after_patch = extract_patch(after, cx, cy, half_w=half_w, half_h=half_h)
        return compare_patches(
            before_patch,
            after_patch,
            channel_delta=channel_delta,
            min_changed_pixels=min_changed_pixels,
            change_ratio_threshold=change_ratio_threshold,
            step=step,
        )

    if _is_empty_image(before) or _is_empty_image(after):
        return compare_patches(
            before,
            after,
            channel_delta=channel_delta,
            min_changed_pixels=min_changed_pixels,
            change_ratio_threshold=change_ratio_threshold,
            step=step,
        )

    max_dim = max(before.width, before.height)
    if max_dim > _FULLSCREEN_MAX_SAMPLE_DIM:
        scale = _FULLSCREEN_MAX_SAMPLE_DIM / float(max_dim)
        sample_size = (
            max(1, int(round(before.width * scale))),
            max(1, int(round(before.height * scale))),
        )
        before_sample = before.resize(sample_size, _RESAMPLING_BILINEAR)
        after_sample = after.resize(sample_size, _RESAMPLING_BILINEAR)
    else:
        before_sample = before
        after_sample = after

    return compare_patches(
        before_sample,
        after_sample,
        channel_delta=channel_delta,
        min_changed_pixels=min_changed_pixels,
        change_ratio_threshold=change_ratio_threshold,
        step=step,
    )


class PreClickDriftGuard:
    """点击前邻域像素防漂移守卫，支持 insist 短窗放行以防止动态界面死循环。"""

    def __init__(
        self,
        *,
        channel_delta: int = 20,
        min_changed_pixels: int = 24,
        change_ratio_threshold: float = 0.05,
        step: int = 2,
    ) -> None:
        self._channel_delta = channel_delta
        self._min_changed_pixels = min_changed_pixels
        self._change_ratio_threshold = change_ratio_threshold
        self._step = step
        self._lock = threading.Lock()
        self._rejected_at: dict[str, float] = {}

    def check(
        self,
        target_key: str,
        before_image: Image.Image,
        current_image: Image.Image,
        cx: int,
        cy: int,
        half_w: int = 60,
        half_h: int = 40,
        insist_window_sec: float = 8.0,
        now: float | None = None,
    ) -> DriftCheckResult:
        """校验目标点邻域是否发生实质漂移；同一目标短窗内再次请求时触发 insist 放行。"""
        before_patch = extract_patch(before_image, cx, cy, half_w=half_w, half_h=half_h)
        current_patch = extract_patch(current_image, cx, cy, half_w=half_w, half_h=half_h)
        diff = compare_patches(
            before_patch,
            current_patch,
            channel_delta=self._channel_delta,
            min_changed_pixels=self._min_changed_pixels,
            change_ratio_threshold=self._change_ratio_threshold,
            step=self._step,
        )

        ts = time.monotonic() if now is None else float(now)
        window = max(0.0, float(insist_window_sec))

        with self._lock:
            if not diff.changed:
                self._rejected_at.pop(target_key, None)
                return DriftCheckResult(
                    allow=True,
                    stale=False,
                    insisted=False,
                    diff=diff,
                    reason="ok",
                )

            prev_ts = self._rejected_at.get(target_key)
            if prev_ts is not None and 0.0 <= (ts - prev_ts) <= window:
                self._rejected_at.pop(target_key, None)
                return DriftCheckResult(
                    allow=True,
                    stale=True,
                    insisted=True,
                    diff=diff,
                    reason="insisted_after_drift",
                )

            self._rejected_at[target_key] = ts
            if len(self._rejected_at) > _MAX_DRIFT_GUARD_KEYS:
                oldest_key = next(iter(self._rejected_at))
                if oldest_key != target_key:
                    self._rejected_at.pop(oldest_key, None)

            return DriftCheckResult(
                allow=False,
                stale=True,
                insisted=False,
                diff=diff,
                reason="target_area_changed",
            )

    def reset(self, target_key: str | None = None) -> None:
        """清除指定目标或全部目标的退回记录。"""
        with self._lock:
            if target_key is None:
                self._rejected_at.clear()
            else:
                self._rejected_at.pop(target_key, None)


class RepeatClickTracker:
    """线程安全的重复点击统计器，连续无视觉变化时给出中文换路提醒。"""

    def __init__(self, *, max_records_per_target: int = 128) -> None:
        self._max_records_per_target = max(1, int(max_records_per_target))
        self._lock = threading.Lock()
        self._history: dict[str, list[_ClickRecord]] = {}

    def record_click(
        self,
        target_key: str,
        cx: int,
        cy: int,
        visual_changed: bool,
        radius_px: int = 24,
        window_sec: float = 15.0,
        now: float | None = None,
    ) -> RepeatClickHint:
        """记录一次点击动作，并返回同区域点击次数、连续无效次数及纠偏提示。"""
        ts = time.monotonic() if now is None else float(now)
        window = max(0.0, float(window_sec))
        radius = max(0, int(radius_px))
        radius_sq = radius * radius
        cx_i = _coerce_coord(cx)
        cy_i = _coerce_coord(cy)
        if cx_i is None:
            cx_i = 0
        if cy_i is None:
            cy_i = 0

        changed_flag = bool(visual_changed)
        entry = _ClickRecord(
            target_key=target_key,
            cx=cx_i,
            cy=cy_i,
            visual_changed=changed_flag,
            ts=ts,
        )

        with self._lock:
            records = self._history.get(target_key, [])
            records = [rec for rec in records if 0.0 <= (ts - rec.ts) <= window]
            records.append(entry)
            if len(records) > self._max_records_per_target:
                records = records[-self._max_records_per_target :]
            self._history[target_key] = records

            nearby = [
                rec
                for rec in records
                if (rec.cx - cx_i) * (rec.cx - cx_i) + (rec.cy - cy_i) * (rec.cy - cy_i) <= radius_sq
            ]

        same_spot_count = len(nearby)
        if changed_flag:
            no_effect_streak = 0
            warning = None
        else:
            no_effect_streak = 0
            for rec in reversed(nearby):
                if rec.visual_changed:
                    break
                no_effect_streak += 1
            warning = (
                f"同一区域已连续点击 {no_effect_streak} 次且画面无明显变化，建议改用快捷键、菜单或其他入口"
                if no_effect_streak >= 2
                else None
            )

        return RepeatClickHint(
            same_spot_count=same_spot_count,
            no_effect_streak=no_effect_streak,
            warning=warning,
        )

    def reset(self, target_key: str | None = None) -> None:
        """清除指定目标或全部目标的点击历史。"""
        with self._lock:
            if target_key is None:
                self._history.clear()
            else:
                self._history.pop(target_key, None)


__all__ = [
    "DriftCheckResult",
    "PatchDiffResult",
    "PreClickDriftGuard",
    "RepeatClickHint",
    "RepeatClickTracker",
    "compare_patches",
    "detect_visual_reaction",
    "extract_patch",
]
