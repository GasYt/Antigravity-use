"""双模态桌面观测引擎：UIA Tree-first + 按需 mss/Pillow 截图 + observation_id 租约缓存。"""

from __future__ import annotations

import io
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

import mss
from PIL import Image, ImageDraw

from agyuse.dpi import (
    MonitorInfo,
    Rect,
    enable_dpi_awareness,
    get_primary_monitor,
    get_virtual_screen_rect,
    list_monitors,
)
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import WindowInfo, get_foreground_window_info, get_window_info
from agyuse.uia import UiaNode, capture_uia_tree


@dataclass
class ObservationSnapshot:
    """单次观测的感知租约快照。"""

    observation_id: str
    created_at: float
    expires_at: float
    target: str
    target_rect: Rect
    foreground_hwnd: int
    foreground_process: str
    foreground_title: str
    nodes: dict[str, UiaNode] = field(default_factory=dict)

    def is_expired(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return t > self.expires_at


class ObservationStore:
    """内存环形感知租约缓存，防止陈旧坐标误操作。"""

    def __init__(self, max_entries: int = 20, default_ttl_sec: float = 30.0) -> None:
        self._max_entries = max_entries
        self._default_ttl = default_ttl_sec
        self._items: OrderedDict[str, ObservationSnapshot] = OrderedDict()

    def create(
        self,
        target: str,
        target_rect: Rect,
        fg: WindowInfo | None,
        nodes: list[UiaNode],
        ttl_sec: float | None = None,
    ) -> ObservationSnapshot:
        now = time.monotonic()
        seq = len(self._items) + 1
        obs_id = f"obs_{seq:04d}_{uuid.uuid4().hex[:4]}"
        snap = ObservationSnapshot(
            observation_id=obs_id,
            created_at=now,
            expires_at=now + (ttl_sec if ttl_sec is not None else self._default_ttl),
            target=target,
            target_rect=target_rect,
            foreground_hwnd=fg.hwnd if fg else 0,
            foreground_process=fg.process if fg else "",
            foreground_title=fg.title if fg else "",
            nodes={n.ref_id: n for n in nodes},
        )
        self._items[obs_id] = snap
        while len(self._items) > self._max_entries:
            self._items.popitem(last=False)
        return snap

    def get(self, observation_id: str) -> ObservationSnapshot | None:
        return self._items.get(observation_id)


def _resolve_target(target: str) -> tuple[Rect, int | None, MonitorInfo]:
    """解析观测目标（screen / active_window / monitor:N / hwnd:N）。"""
    monitors = list_monitors()
    if monitors:
        primary = next((m for m in monitors if m.is_primary), monitors[0])
    else:
        vr = get_virtual_screen_rect()
        primary = MonitorInfo(0, "PRIMARY", True, vr, vr, 96, 96)
    t = (target or "screen").strip().lower()

    if t == "active_window":
        fg = get_foreground_window_info()
        if fg and fg.rect.width > 0 and fg.rect.height > 0:
            return fg.rect, fg.hwnd, primary
        return primary.physical_rect, None, primary

    if t.startswith("monitor:"):
        try:
            idx = int(t.split(":", 1)[1])
            for m in monitors:
                if m.id == idx:
                    return m.physical_rect, None, m
        except ValueError:
            pass
        return primary.physical_rect, None, primary

    if t.startswith("hwnd:"):
        try:
            hwnd = int(t.split(":", 1)[1])
            win = get_window_info(hwnd)
            if win and win.rect.width > 0 and win.rect.height > 0:
                return win.rect, win.hwnd, primary
        except ValueError:
            pass
        return primary.physical_rect, None, primary

    if t == "virtual_screen":
        vr = get_virtual_screen_rect()
        return vr, None, primary

    return primary.physical_rect, None, primary


def _capture_jpeg(
    rect: Rect,
    max_dim: int,
    nodes: list[UiaNode],
    annotate_uia: bool,
) -> tuple[bytes, list[int]]:
    """使用 mss 抓取物理区域，缩放至 max_dim 并可选叠加 SoM 控件框。"""
    enable_dpi_awareness()
    with mss.MSS() as sct:
        shot = sct.grab(
            {
                "left": rect.left,
                "top": rect.top,
                "width": max(1, rect.width),
                "height": max(1, rect.height),
            }
        )
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    if annotate_uia and nodes:
        draw = ImageDraw.Draw(img)
        w, h = img.size
        for n in nodes[:80]:
            x1 = int((n.bbox[0] / 1000.0) * max(1, w - 1))
            y1 = int((n.bbox[1] / 1000.0) * max(1, h - 1))
            x2 = int((n.bbox[2] / 1000.0) * max(1, w - 1))
            y2 = int((n.bbox[3] / 1000.0) * max(1, h - 1))
            draw.rectangle([x1, y1, x2, y2], outline=(255, 72, 32), width=2)
            draw.rectangle([x1, max(0, y1 - 14), x1 + len(n.ref_id) * 8 + 6, y1], fill=(255, 72, 32))
            draw.text((x1 + 3, max(0, y1 - 13)), n.ref_id, fill=(255, 255, 255))

    w, h = img.size
    if max_dim > 0 and max(w, h) > max_dim:
        scale = max_dim / float(max(w, h))
        new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82, optimize=True)
    return buf.getvalue(), [img.size[0], img.size[1]]


class Observer:
    """统一桌面观测器。"""

    def __init__(self, store: ObservationStore, failsafe: FailsafeMonitor) -> None:
        self._store = store
        self._failsafe = failsafe

    def observe(
        self,
        target: str = "screen",
        include_uia: bool = True,
        include_screenshot: bool = False,
        auto_screenshot_on_sparse_uia: bool = True,
        annotate_uia: bool = False,
        max_uia_nodes: int = 120,
        image_max_dim: int = 1280,
    ) -> tuple[dict, bytes | None]:
        """执行一次桌面观测，返回 (结构化元数据字典, 可选 JPEG 字节流)。"""
        enable_dpi_awareness()
        target_rect, target_hwnd, monitor = _resolve_target(target)
        fg = get_foreground_window_info()

        nodes: list[UiaNode] = []
        uia_truncated = False
        if include_uia:
            uia_hwnd = target_hwnd if target_hwnd is not None else (fg.hwnd if fg else None)
            nodes, uia_truncated = capture_uia_tree(
                target_hwnd=uia_hwnd,
                target_rect=target_rect,
                max_nodes=max(1, min(300, max_uia_nodes)),
            )

        need_shot = include_screenshot or (
            auto_screenshot_on_sparse_uia and include_uia and len(nodes) < 5
        )
        jpeg_bytes: bytes | None = None
        image_size: list[int] | None = None
        if need_shot:
            jpeg_bytes, image_size = _capture_jpeg(
                rect=target_rect,
                max_dim=image_max_dim,
                nodes=nodes,
                annotate_uia=annotate_uia,
            )

        snap = self._store.create(
            target=target,
            target_rect=target_rect,
            fg=fg,
            nodes=nodes,
        )

        payload = {
            "observation_id": snap.observation_id,
            "expires_in_sec": 30,
            "target": target,
            "target_rect": target_rect.to_list(),
            "display": monitor.to_dict(),
            "image_size": image_size,
            "foreground_window": fg.to_dict() if fg else None,
            "uia_nodes": [n.to_dict() for n in nodes],
            "uia_truncated": uia_truncated,
            "security_state": self._failsafe.status(),
        }
        return payload, jpeg_bytes
