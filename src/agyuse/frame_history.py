"""纯内存、低开销的屏幕历史页面亮度网格指纹存档与回看模块。"""

from __future__ import annotations

import io
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from PIL import Image

_RESAMPLING_BILINEAR = getattr(getattr(Image, "Resampling", Image), "BILINEAR")

DEFAULT_FINGERPRINT_GRID: tuple[int, int] = (48, 27)
DEFAULT_LUMA_DELTA: int = 6


def compute_thumb_fingerprint(
    image: Image.Image,
    grid: tuple[int, int] = DEFAULT_FINGERPRINT_GRID,
) -> bytes:
    """将图像转为灰度图并缩放至指定网格尺寸，返回亮度字节序列指纹。"""
    width, height = grid
    if width <= 0 or height <= 0:
        raise ValueError(f"指纹网格尺寸必须为正整数，当前为: {grid!r}")

    gray = image if image.mode == "L" else image.convert("L")
    thumb = gray.resize((width, height), _RESAMPLING_BILINEAR)
    return thumb.tobytes()


def fingerprint_diff_ratio(
    a: bytes,
    b: bytes,
    luma_delta: int = DEFAULT_LUMA_DELTA,
) -> float:
    """计算两组亮度网格指纹中亮度差值超过阈值的像素比例（0.0..1.0）。"""
    if len(a) != len(b):
        return 1.0
    total = len(a)
    if total == 0:
        return 0.0

    diff_count = sum(1 for pa, pb in zip(a, b) if abs(pa - pb) > luma_delta)
    return diff_count / total


def _encode_memory_jpeg(
    image: Image.Image,
    *,
    max_dim: int,
    jpeg_quality: int,
) -> tuple[bytes, int, int]:
    """在纯内存中将图像等比缩限至 max_dim 并编码为 JPEG 字节流。"""
    work_img = image
    width, height = work_img.size
    long_side = max(width, height)
    if long_side > max_dim:
        scale = max_dim / float(long_side)
        new_width = max(1, int(round(width * scale)))
        new_height = max(1, int(round(height * scale)))
        work_img = work_img.resize((new_width, new_height), _RESAMPLING_BILINEAR)
        width, height = work_img.size

    if work_img.mode not in ("RGB", "L"):
        work_img = work_img.convert("RGB")

    buf = io.BytesIO()
    work_img.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    return buf.getvalue(), width, height


def _sanitize_single_line(text: str, max_len: int = 80) -> str:
    """清理标题中的换行与多余空白，确保摘要条目保持单行紧凑格式。"""
    collapsed = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    if not collapsed:
        return "(untitled)"
    if len(collapsed) <= max_len:
        return collapsed
    return collapsed[: max_len - 3] + "..."


@dataclass(slots=True)
class HistoryPage:
    """单页屏幕历史指纹与纯内存 JPEG 快照元数据。"""

    page_id: int
    title: str
    target: str
    first_seen: float
    last_seen: float
    fingerprint: bytes
    jpeg_bytes: bytes
    width: int
    height: int


class FrameHistoryStore:
    """线程安全的纯内存屏幕历史页面库，支持同页微调去重、TTL 过期清理与容量淘汰。"""

    def __init__(
        self,
        max_pages: int = 24,
        ttl_sec: float = 1800.0,
        same_page_threshold: float = 0.03,
        jpeg_quality: int = 80,
        max_dim: int = 1600,
        *,
        grid: tuple[int, int] = DEFAULT_FINGERPRINT_GRID,
        luma_delta: int = DEFAULT_LUMA_DELTA,
    ) -> None:
        """初始化纯内存历史页面库参数与同步锁。"""
        if max_pages < 1:
            raise ValueError(f"max_pages 必须 >= 1，当前为: {max_pages}")
        if ttl_sec < 0:
            raise ValueError(f"ttl_sec 不能为负数，当前为: {ttl_sec}")
        if not 0.0 <= same_page_threshold <= 1.0:
            raise ValueError(
                f"same_page_threshold 必须在 [0.0, 1.0] 范围内，当前为: {same_page_threshold}"
            )
        if not 1 <= jpeg_quality <= 100:
            raise ValueError(f"jpeg_quality 必须在 [1, 100] 范围内，当前为: {jpeg_quality}")
        if max_dim < 1:
            raise ValueError(f"max_dim 必须 >= 1，当前为: {max_dim}")
        if grid[0] <= 0 or grid[1] <= 0:
            raise ValueError(f"grid 尺寸必须为正整数，当前为: {grid!r}")

        self._max_pages = max_pages
        self._ttl_sec = float(ttl_sec)
        self._same_page_threshold = float(same_page_threshold)
        self._jpeg_quality = int(jpeg_quality)
        self._max_dim = int(max_dim)
        self._grid = grid
        self._luma_delta = int(luma_delta)

        self._lock = threading.Lock()
        self._pages: OrderedDict[int, HistoryPage] = OrderedDict()
        self._next_page_id = 1
        # 记录最近写入是否使用调用方显式传入的虚拟时间戳，避免 stats() 无参调用时误用 monotonic 时钟淘汰
        self._uses_explicit_now = False

    def _resolve_now(self, now: float | None) -> float:
        """解析当前时间戳；未显式传入时使用单调时钟。"""
        if now is not None:
            return float(now)
        return time.monotonic()

    def _prune_expired_locked(self, ts: float) -> None:
        """清理所有超过 ttl_sec 未更新的过期页面（调用方需持有 _lock）。"""
        expired_ids = [
            page_id
            for page_id, page in self._pages.items()
            if (ts - page.last_seen) > self._ttl_sec
        ]
        for page_id in expired_ids:
            del self._pages[page_id]

    def _find_matching_page_locked(self, fingerprint: bytes, target: str) -> HistoryPage | None:
        """在同 target 页面中寻找与当前指纹最接近且满足同页阈值的页面（需持有 _lock）。"""
        best_page: HistoryPage | None = None
        best_diff = self._same_page_threshold + 1.0
        for page in reversed(self._pages.values()):
            if page.target != target:
                continue
            diff = fingerprint_diff_ratio(page.fingerprint, fingerprint, luma_delta=self._luma_delta)
            if diff <= self._same_page_threshold and diff < best_diff:
                best_diff = diff
                best_page = page
                if diff == 0.0:
                    break
        return best_page

    def record(
        self,
        image: Image.Image,
        title: str,
        target: str = "screen",
        now: float | None = None,
    ) -> int:
        """记录或原地合并一帧屏幕画面，返回其稳定的 page_id。"""
        fingerprint = compute_thumb_fingerprint(image, grid=self._grid)
        jpeg_bytes, width, height = _encode_memory_jpeg(
            image,
            max_dim=self._max_dim,
            jpeg_quality=self._jpeg_quality,
        )
        ts = self._resolve_now(now)

        with self._lock:
            self._uses_explicit_now = now is not None
            self._prune_expired_locked(ts)

            matched = self._find_matching_page_locked(fingerprint, target)
            if matched is not None:
                matched.title = title
                matched.last_seen = ts
                matched.fingerprint = fingerprint
                matched.jpeg_bytes = jpeg_bytes
                matched.width = width
                matched.height = height
                self._pages.move_to_end(matched.page_id, last=True)
                return matched.page_id

            page_id = self._next_page_id
            self._next_page_id += 1
            self._pages[page_id] = HistoryPage(
                page_id=page_id,
                title=title,
                target=target,
                first_seen=ts,
                last_seen=ts,
                fingerprint=fingerprint,
                jpeg_bytes=jpeg_bytes,
                width=width,
                height=height,
            )
            while len(self._pages) > self._max_pages:
                self._pages.popitem(last=False)
            return page_id

    def list_earlier_pages(
        self,
        current_image: Image.Image | None = None,
        current_target: str | None = None,
        limit: int = 8,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """返回排除过期页与当前画面后的历史页面元数据，按从旧到新排序并最多保留最近 limit 条。"""
        current_fp = (
            compute_thumb_fingerprint(current_image, grid=self._grid)
            if current_image is not None
            else None
        )
        ts = self._resolve_now(now)

        with self._lock:
            self._prune_expired_locked(ts)
            if limit <= 0 or not self._pages:
                return []

            items: list[dict[str, Any]] = []
            for page in self._pages.values():
                if current_fp is not None and (
                    current_target is None or page.target == current_target
                ):
                    diff = fingerprint_diff_ratio(
                        page.fingerprint,
                        current_fp,
                        luma_delta=self._luma_delta,
                    )
                    if diff <= self._same_page_threshold:
                        continue

                items.append(
                    {
                        "page_id": page.page_id,
                        "title": page.title,
                        "target": page.target,
                        "ago_sec": round(max(0.0, ts - page.last_seen), 2),
                        "stayed_sec": round(max(0.0, page.last_seen - page.first_seen), 2),
                        "size": f"{page.width}x{page.height}",
                    }
                )

            if len(items) > limit:
                items = items[-limit:]
            return items

    def format_summary(
        self,
        current_image: Image.Image | None = None,
        current_target: str | None = None,
        limit: int = 8,
        now: float | None = None,
    ) -> str:
        """生成紧凑的单行条目列表文本，便于直接拼入观测响应。"""
        pages = self.list_earlier_pages(
            current_image=current_image,
            current_target=current_target,
            limit=limit,
            now=now,
        )
        if not pages:
            return ""

        lines = [
            (
                f"page_id={item['page_id']} | {item['target']} | "
                f"{_sanitize_single_line(item['title'])} | {item['size']} | "
                f"{item['ago_sec']:.1f}s ago (stayed {item['stayed_sec']:.1f}s)"
            )
            for item in pages
        ]
        return "\n".join(lines)

    def get_page_jpeg(self, page_id: int, now: float | None = None) -> bytes | None:
        """按 page_id 获取尚未过期的纯内存 JPEG 字节流。"""
        ts = self._resolve_now(now)
        with self._lock:
            self._prune_expired_locked(ts)
            page = self._pages.get(page_id)
            if page is None:
                return None
            return page.jpeg_bytes

    def clear(self) -> None:
        """清空所有内存中的历史页面快照。"""
        with self._lock:
            self._pages.clear()
            self._uses_explicit_now = False

    def stats(self, now: float | None = None) -> dict[str, Any]:
        """返回当前缓存页数与 JPEG 总字节数统计信息。"""
        with self._lock:
            if now is not None:
                self._prune_expired_locked(float(now))
            elif not self._uses_explicit_now:
                self._prune_expired_locked(time.monotonic())

            total_bytes = sum(len(page.jpeg_bytes) for page in self._pages.values())
            return {
                "pages": len(self._pages),
                "total_bytes": total_bytes,
                "max_pages": self._max_pages,
                "ttl_sec": self._ttl_sec,
            }
