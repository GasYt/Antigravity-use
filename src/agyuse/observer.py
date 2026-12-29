"""双模态桌面观测引擎：UIA Tree-first + 按需 mss/Pillow 截图 + observation_id 租约缓存。"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

import mss
from PIL import Image, ImageDraw

from agyuse.config import get_data_dir, load_policy_config
from agyuse.dpi import (
    MonitorInfo,
    Rect,
    enable_dpi_awareness,
    get_monitor_for_hwnd,
    get_virtual_screen_rect,
    list_monitors,
    rect_to_norm,
)
from agyuse.failsafe import FailsafeMonitor
from agyuse.frame_history import FrameHistoryStore
from agyuse.hot_state import HotObservationCache
from agyuse.ocr import (
    is_native_ocr_available,
    merge_uia_and_ocr_nodes,
    recognize_image_ocr,
)
from agyuse.policy import WindowInfo, get_foreground_window_info, get_window_info, list_top_windows
from agyuse.uia import UiaNode, capture_same_pid_popup_nodes, capture_uia_tree

_DEFAULT_CAPTURE_UIA_TREE = capture_uia_tree

_DEFAULT_RECOGNIZE_IMAGE_OCR = recognize_image_ocr

try:
    from agyuse.background_win32 import capture_window_image, capture_window_printwindow
except Exception:  # pragma: no cover - 兼容模块尚未就绪时的降级
    capture_window_image = None  # type: ignore[assignment]
    capture_window_printwindow = None  # type: ignore[assignment]

_DEFAULT_CAPTURE_WINDOW_PRINTWINDOW = capture_window_printwindow

try:
    from agyuse.visual_indicator import (
        is_cursor_capture_excluded,
        resume_cursor_after_capture,
        suspend_cursor_for_capture,
    )
except Exception:  # pragma: no cover - 兼容降级
    is_cursor_capture_excluded = None  # type: ignore[assignment]
    suspend_cursor_for_capture = None  # type: ignore[assignment]
    resume_cursor_after_capture = None  # type: ignore[assignment]


@contextmanager
def _suspend_overlays_if_needed(
    hud: Any = None,
    cursor_overlay: Any = None,
    annotation_overlay: Any = None,
):
    """在 mss 截屏前检查 HUD/小鼠标/圈注层是否启用截屏排除；未排除时临时挂起并在截屏后恢复。"""
    suspended_hud = False
    suspended_cursor_obj = False
    suspended_cursor_global = False
    suspended_ann = False

    if hud is not None:
        try:
            if hasattr(hud, "is_capture_excluded") and not hud.is_capture_excluded():
                hud.suspend_for_capture()
                suspended_hud = True
        except Exception:
            pass

    if cursor_overlay is not None:
        try:
            if (
                hasattr(cursor_overlay, "is_capture_excluded")
                and not cursor_overlay.is_capture_excluded()
            ):
                cursor_overlay.suspend_for_capture()
                suspended_cursor_obj = True
        except Exception:
            pass
    elif (
        is_cursor_capture_excluded is not None
        and suspend_cursor_for_capture is not None
        and resume_cursor_after_capture is not None
    ):
        try:
            if not is_cursor_capture_excluded():
                suspend_cursor_for_capture()
                suspended_cursor_global = True
        except Exception:
            pass

    if annotation_overlay is not None:
        try:
            if (
                hasattr(annotation_overlay, "is_capture_excluded")
                and not annotation_overlay.is_capture_excluded()
            ):
                annotation_overlay.suspend_for_capture()
                suspended_ann = True
        except Exception:
            pass

    try:
        yield
    finally:
        if suspended_ann and annotation_overlay is not None:
            try:
                annotation_overlay.resume_after_capture()
            except Exception:
                pass
        if suspended_cursor_obj and cursor_overlay is not None:
            try:
                cursor_overlay.resume_after_capture()
            except Exception:
                pass
        if suspended_cursor_global and resume_cursor_after_capture is not None:
            try:
                resume_cursor_after_capture()
            except Exception:
                pass
        if suspended_hud and hud is not None:
            try:
                hud.resume_after_capture()
            except Exception:
                pass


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
    target_hwnd: int = 0
    target_pid: int = 0
    target_process: str = ""
    target_title: str = ""
    obs_signature: str = ""
    nodes: dict[str, UiaNode] = field(default_factory=dict)
    reference_image: Image.Image | None = field(default=None, repr=False, compare=False)

    def is_expired(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        return t > self.expires_at


def _is_screen_level_target(target: str) -> bool:
    """判断目标是否为屏幕级观测目标（screen / virtual_screen / monitor:*）。"""
    t = (target or "").strip().lower()
    return t in ("screen", "virtual_screen") or t.startswith("monitor:")


class ObservationStore:
    """线程安全的内存环形感知租约缓存，防止陈旧坐标误操作。"""

    def __init__(
        self,
        max_entries: int = 20,
        default_ttl_sec: float = 30.0,
        persist_to_disk: bool | None = None,
    ) -> None:
        self._max_entries = max_entries
        self._default_ttl = default_ttl_sec
        self._persist_to_disk = persist_to_disk
        self._lock = threading.RLock()
        self._seq: int = 0
        self._items: OrderedDict[str, ObservationSnapshot] = OrderedDict()

    def _sync_recent_observations_to_disk(
        self, snapshot_items: list[ObservationSnapshot], mono_now: float
    ) -> None:
        """将未过期的观测摘要原子写入磁盘，供 PreToolUse Hook 校验真实目标窗口与高危控件名称。"""
        if self._persist_to_disk is False:
            return
        if self._persist_to_disk is None and not (
            os.environ.get("PLUGIN_DATA", "").strip() or (Path.home() / ".agyuse").exists()
        ):
            return
        try:
            epoch_now = time.time()
            payload: dict[str, dict[str, Any]] = {}
            for s in snapshot_items:
                if s.is_expired(mono_now):
                    continue
                remaining_ttl = max(0.0, s.expires_at - mono_now)
                payload[s.observation_id] = {
                    "target": s.target,
                    "target_rect": [
                        s.target_rect.left,
                        s.target_rect.top,
                        s.target_rect.right,
                        s.target_rect.bottom,
                    ],
                    "target_hwnd": s.target_hwnd,
                    "target_pid": s.target_pid,
                    "target_process": s.target_process,
                    "target_title": s.target_title,
                    "expires_epoch": epoch_now + remaining_ttl,
                    "node_names": {
                        rid: n.name[:80]
                        for rid, n in s.nodes.items()
                        if n.name and not n.is_password
                    },
                }
            target_path = get_data_dir(ensure_exists=True) / "recent_observations.json"
            tmp_path = target_path.with_name(
                f".{target_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, target_path)
        except Exception:
            pass

    def create(
        self,
        target: str,
        target_rect: Rect,
        fg: WindowInfo | None,
        nodes: list[UiaNode],
        ttl_sec: float | None = None,
        target_win: WindowInfo | None = None,
        obs_signature: str = "",
        reference_image: Image.Image | None = None,
    ) -> ObservationSnapshot:
        now = time.monotonic()
        bound_win = target_win if (target_win is not None or _is_screen_level_target(target)) else fg
        with self._lock:
            self._seq += 1
            seq = self._seq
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
                target_hwnd=bound_win.hwnd if bound_win else 0,
                target_pid=bound_win.pid if bound_win else 0,
                target_process=bound_win.process if bound_win else "",
                target_title=bound_win.title if bound_win else "",
                obs_signature=obs_signature,
                nodes={n.ref_id: n for n in nodes},
                reference_image=reference_image,
            )
            self._items[obs_id] = snap
            while len(self._items) > self._max_entries:
                self._items.popitem(last=False)
            snapshot_items = list(self._items.values())
        self._sync_recent_observations_to_disk(snapshot_items, now)
        return snap

    def get(self, observation_id: str) -> ObservationSnapshot | None:
        with self._lock:
            return self._items.get(observation_id)

    def get_latest_for_target(
        self, target_hwnd: int, target: str
    ) -> ObservationSnapshot | None:
        """获取同一目标窗口最近一次未过期的观测快照，用于增量 UIA 差分。"""
        if not target_hwnd:
            return None
        with self._lock:
            for snap in reversed(self._items.values()):
                if snap.target_hwnd == target_hwnd and snap.target == target and not snap.is_expired():
                    return snap
        return None


def _semantic_node_keys(nodes: list[UiaNode]) -> dict[tuple, UiaNode]:
    """生成稳定语义键 (role, automation_id, name, qx, qy, occ_idx) 映射，抵抗 ref_id 漂移。"""
    counts: dict[tuple, int] = {}
    out: dict[tuple, UiaNode] = {}
    for n in nodes:
        qx = int(round(float(n.center[0]) / 20.0)) * 20
        qy = int(round(float(n.center[1]) / 20.0)) * 20
        base = (n.role, n.automation_id, n.name, qx, qy)
        occ = counts.get(base, 0)
        counts[base] = occ + 1
        out[(*base, occ)] = n
    return out


def _strip_ref_id(compact_line: str) -> str:
    """剥离紧凑行首的 e{idx} 引用前缀，用于识别真实语义变更而非顺延偏移。"""
    return compact_line.split(" ", 1)[1] if " " in compact_line else compact_line


def compute_uia_diff(
    prev_nodes: dict[str, UiaNode], curr_nodes: list[UiaNode]
) -> tuple[str, bool]:
    """基于稳定语义键计算紧凑 UIA 节点行差分（+新增 / ~变更 / -移除），输出最新 ref_id。

    返回: (diff_text, is_diff_used)
    若差分文本比全量紧凑文本更长，则回退为全量（返回 is_diff_used=False）。
    """
    prev_list = list(prev_nodes.values())
    curr_lines = [n.to_compact_line() for n in curr_nodes]
    prev_stripped = [_strip_ref_id(n.to_compact_line()) for n in prev_list]
    curr_stripped = [_strip_ref_id(line) for line in curr_lines]
    if len(prev_list) == len(curr_nodes) and prev_stripped == curr_stripped:
        return f"unchanged ({len(curr_nodes)} nodes)", True

    prev_map = _semantic_node_keys(prev_list)
    curr_map = _semantic_node_keys(curr_nodes)

    diff_lines: list[str] = []
    shifted_count = 0
    for key, node in curr_map.items():
        curr_line = node.to_compact_line()
        prev_node = prev_map.get(key)
        if prev_node is None:
            diff_lines.append(f"+ {curr_line}")
        elif _strip_ref_id(prev_node.to_compact_line()) != _strip_ref_id(curr_line):
            diff_lines.append(f"~ {curr_line}")
        elif prev_node.ref_id != node.ref_id:
            shifted_count += 1
    for key, prev_node in prev_map.items():
        if key not in curr_map:
            short_name = f' "{prev_node.name[:30]}"' if prev_node.name else ""
            diff_lines.append(f"- {prev_node.ref_id} {prev_node.role}{short_name}")

    if shifted_count > 0:
        diff_lines.append(f"# {shifted_count} unchanged nodes shifted ref_id")

    diff_text = "\n".join(diff_lines)
    full_text = "\n".join(curr_lines)
    if len(diff_text) < len(full_text):
        return diff_text, True
    return full_text, False


class TargetResolutionError(RuntimeError):
    """显式 hwnd:/process: 目标未命中或窗口最小化/离屏时的解析错误。"""


def _is_window_minimized_or_offscreen(win: WindowInfo) -> bool:
    return bool(
        win.is_minimized
        or win.rect.left <= -30000
        or win.rect.top <= -30000
        or win.rect.width <= 0
        or win.rect.height <= 0
    )


def _resolve_target(target: str) -> tuple[Rect, int | None, MonitorInfo, WindowInfo | None]:
    """解析观测目标（screen / active_window / foreground / monitor:N / hwnd:N / process:xxx）。"""
    monitors = list_monitors()
    if monitors:
        primary = next((m for m in monitors if m.is_primary), monitors[0])
    else:
        vr = get_virtual_screen_rect()
        primary = MonitorInfo(0, "PRIMARY", True, vr, vr, 96, 96)
    t = (target or "screen").strip().lower()

    if t in {"active_window", "foreground"}:
        fg = get_foreground_window_info()
        if fg and not _is_window_minimized_or_offscreen(fg):
            mon = get_monitor_for_hwnd(fg.hwnd, monitors) or primary
            return fg.rect, fg.hwnd, mon, fg
        return primary.physical_rect, None, primary, fg

    if t.startswith("monitor:"):
        try:
            idx = int(t.split(":", 1)[1])
            for m in monitors:
                if m.id == idx:
                    return m.physical_rect, None, m, None
        except ValueError:
            pass
        return primary.physical_rect, None, primary, None

    if t.startswith("hwnd:"):
        raw_hwnd = t.split(":", 1)[1].strip()
        try:
            hwnd = int(raw_hwnd)
        except ValueError as exc:
            raise TargetResolutionError(f"无效的窗口句柄目标: {target}") from exc
        win = get_window_info(hwnd)
        if win is None:
            raise TargetResolutionError(f"未找到目标窗口: {target}")
        if _is_window_minimized_or_offscreen(win):
            raise TargetResolutionError(
                f"目标窗口 {target} ({win.process}) 已最小化或离屏，无法观测，请先恢复窗口。"
            )
        mon = get_monitor_for_hwnd(win.hwnd, monitors) or primary
        return win.rect, win.hwnd, mon, win

    if t.startswith("process:"):
        proc = t.split(":", 1)[1].strip()
        if not proc:
            raise TargetResolutionError(f"无效的进程目标: {target}")
        wins = list_top_windows(include_minimized=False, process_filter=proc)
        for win in wins:
            if not _is_window_minimized_or_offscreen(win):
                mon = get_monitor_for_hwnd(win.hwnd, monitors) or primary
                return win.rect, win.hwnd, mon, win
        min_wins = list_top_windows(include_minimized=True, process_filter=proc)
        if min_wins:
            raise TargetResolutionError(
                f"目标进程窗口 {target} 当前已最小化或离屏，无法观测，请先通过 focus_window 恢复。"
            )
        raise TargetResolutionError(f"未找到匹配的进程窗口: {target}")

    if t == "virtual_screen":
        vr = get_virtual_screen_rect()
        return vr, None, primary, None

    return primary.physical_rect, None, primary, None


def _mask_password_regions(
    img: Image.Image,
    nodes: list[UiaNode],
    crop_box: list[float] | None = None,
) -> Image.Image:
    """对 is_password=True 的 UIA 控件区域在截图上绘制实心黑框遮罩，防止凭据泄露。"""
    pwd_nodes = [n for n in nodes if n.is_password]
    if not pwd_nodes:
        return img

    draw = ImageDraw.Draw(img)
    w, h = img.size
    if crop_box is not None:
        cx1, cy1, cx2, cy2 = crop_box
        span_x = max(1e-6, cx2 - cx1)
        span_y = max(1e-6, cy2 - cy1)
    else:
        cx1, cy1, span_x, span_y = 0.0, 0.0, 1000.0, 1000.0

    for n in pwd_nodes:
        nx1 = (n.bbox[0] - cx1) / span_x
        ny1 = (n.bbox[1] - cy1) / span_y
        nx2 = (n.bbox[2] - cx1) / span_x
        ny2 = (n.bbox[3] - cy1) / span_y
        if nx2 <= 0.0 or ny2 <= 0.0 or nx1 >= 1.0 or ny1 >= 1.0:
            continue
        x1 = max(0, min(w - 1, int(round(nx1 * max(1, w - 1)))))
        y1 = max(0, min(h - 1, int(round(ny1 * max(1, h - 1)))))
        x2 = max(x1 + 1, min(w, int(round(nx2 * max(1, w - 1)))))
        y2 = max(y1 + 1, min(h, int(round(ny2 * max(1, h - 1)))))
        draw.rectangle([x1, y1, x2, y2], fill=(0, 0, 0))
    return img


def _annotate_image(img: Image.Image, nodes: list[UiaNode]) -> Image.Image:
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
    return img


def _normalize_crop_box(crop_box: list[float] | None) -> list[float] | None:
    """校验并规范化 norm_1000 局部裁剪框 [x1, y1, x2, y2]。"""
    if not crop_box or len(crop_box) != 4:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in crop_box)
    except (TypeError, ValueError):
        return None
    x1 = max(0.0, min(1000.0, x1))
    y1 = max(0.0, min(1000.0, y1))
    x2 = max(0.0, min(1000.0, x2))
    y2 = max(0.0, min(1000.0, y2))
    if x2 <= x1 or y2 <= y1:
        return None
    return [round(x1, 1), round(y1, 1), round(x2, 1), round(y2, 1)]


def _resolve_crop_rect(target_rect: Rect, crop_box: list[float] | None) -> Rect | None:
    """将 norm_1000 裁剪框映射到目标物理矩形子区域。"""
    norm = _normalize_crop_box(crop_box)
    if norm is None or target_rect.width <= 0 or target_rect.height <= 0:
        return None
    x1, y1, x2, y2 = norm
    px1 = target_rect.left + int(round((x1 / 1000.0) * target_rect.width))
    py1 = target_rect.top + int(round((y1 / 1000.0) * target_rect.height))
    px2 = target_rect.left + int(round((x2 / 1000.0) * target_rect.width))
    py2 = target_rect.top + int(round((y2 / 1000.0) * target_rect.height))
    px1 = max(target_rect.left, min(target_rect.right - 1, px1))
    py1 = max(target_rect.top, min(target_rect.bottom - 1, py1))
    px2 = max(px1 + 1, min(target_rect.right, px2))
    py2 = max(py1 + 1, min(target_rect.bottom, py2))
    return Rect(px1, py1, px2, py2)


def _crop_pil_image_norm(img: Image.Image, norm_crop: list[float]) -> Image.Image:
    """按归一化坐标 [x1, y1, x2, y2] 裁剪 PIL 图像，并确保原图及时关闭无句柄泄漏。"""
    w, h = img.size
    if w <= 0 or h <= 0:
        return img
    cx1 = max(0, min(w - 1, int(round((norm_crop[0] / 1000.0) * w))))
    cy1 = max(0, min(h - 1, int(round((norm_crop[1] / 1000.0) * h))))
    cx2 = max(cx1 + 1, min(w, int(round((norm_crop[2] / 1000.0) * w))))
    cy2 = max(cy1 + 1, min(h, int(round((norm_crop[3] / 1000.0) * h))))
    try:
        cropped = img.crop((cx1, cy1, cx2, cy2))
    finally:
        img.close()
    return cropped


def _filter_and_remap_nodes_for_crop(
    nodes: list[UiaNode],
    crop_phys_rect: Rect,
) -> list[UiaNode]:
    """过滤出裁剪子区域内的节点，并将 bbox/center 重映射到 crop_phys_rect 坐标系。"""
    remapped: list[UiaNode] = []
    for n in nodes:
        pr = n.physical_rect
        if (
            pr.right <= crop_phys_rect.left
            or pr.left >= crop_phys_rect.right
            or pr.bottom <= crop_phys_rect.top
            or pr.top >= crop_phys_rect.bottom
        ):
            continue
        raw_bbox = rect_to_norm(pr, crop_phys_rect)
        new_bbox = [round(max(0.0, min(1000.0, float(v))), 1) for v in raw_bbox]
        new_center = [
            round((new_bbox[0] + new_bbox[2]) / 2.0, 1),
            round((new_bbox[1] + new_bbox[3]) / 2.0, 1),
        ]
        remapped.append(replace(n, bbox=new_bbox, center=new_center))
    return remapped


def _merge_popup_and_main_nodes(
    popup_nodes: list[UiaNode],
    main_nodes: list[UiaNode],
    max_nodes: int,
) -> tuple[list[UiaNode], bool]:
    """将同进程弹出菜单节点置于主窗节点之前去重合并，并重排 e1..eN 引用编号。"""
    seen: set[tuple] = set()
    merged: list[UiaNode] = []
    truncated = False
    for n in [*popup_nodes, *main_nodes]:
        key = (
            n.role,
            n.automation_id,
            n.name,
            n.physical_rect.left,
            n.physical_rect.top,
            n.physical_rect.right,
            n.physical_rect.bottom,
        )
        if key in seen:
            continue
        seen.add(key)
        if len(merged) >= max_nodes:
            truncated = True
            break
        merged.append(replace(n, ref_id=f"e{len(merged) + 1}"))
    return merged, truncated


_SPARSE_SEMANTIC_ROLES: frozenset[str] = frozenset(
    {"Edit", "Document", "Text", "ListItem", "MenuItem", "TreeItem"}
)


def _has_sparse_content_area(nodes: list[UiaNode], target_rect: Rect) -> bool:
    """判定窗口是否属于外框有 UIA 但内部核心内容区全自绘的稀疏空洞窗口。

    仅在窗口尺寸达到主窗口量级（width >= 300 且 height >= 250）时进行空洞判定，
    避免对仅有 1~2 个按钮的小型弹窗误触发 OCR 冷启动。
    """
    if target_rect.width < 300 or target_rect.height < 250:
        return False
    if len(nodes) <= 2:
        return True
    # 3~4 个节点的小型测试/工具栏窗口不按“外框空洞”误判，外框 >= 5 节点时才检测核心内容区空洞
    if len(nodes) < 5:
        return False

    core_left = target_rect.left + target_rect.width * 0.10
    core_right = target_rect.right - target_rect.width * 0.10
    core_top = target_rect.top + target_rect.height * 0.08
    core_bottom = target_rect.bottom - target_rect.height * 0.08

    core_count = 0
    semantic_count = 0
    for node in nodes:
        if node.role in _SPARSE_SEMANTIC_ROLES:
            semantic_count += 1
        cx = (node.physical_rect.left + node.physical_rect.right) / 2.0
        cy = (node.physical_rect.top + node.physical_rect.bottom) / 2.0
        if core_left <= cx <= core_right and core_top <= cy <= core_bottom:
            core_count += 1

    return core_count <= 2 and semantic_count == 0


def _finalize_jpeg_image(
    img: Image.Image,
    *,
    max_dim: int,
    nodes: list[UiaNode],
    annotate_uia: bool,
    quality: int,
    norm_crop: list[float] | None,
    nodes_remapped: bool = False,
    captured_image_out: list[Image.Image] | None = None,
) -> tuple[bytes, list[int]]:
    """统一后处理管线：先提取独立参考帧 -> resize -> 密码区黑框遮罩 -> 再画清晰 UIA 标注 -> 单次 JPEG 编码。"""
    try:
        mask_crop = None if nodes_remapped else norm_crop
        if captured_image_out is not None:
            ref_img = img.copy()
            if nodes and any(n.is_password for n in nodes):
                ref_img = _mask_password_regions(ref_img, nodes, crop_box=mask_crop)
            captured_image_out.append(ref_img)

        w, h = img.size
        if max_dim > 0 and max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            new_size = (max(1, int(round(w * scale))), max(1, int(round(h * scale))))
            resized = img.resize(new_size, Image.Resampling.LANCZOS)
            img.close()
            img = resized

        if nodes:
            img = _mask_password_regions(img, nodes, crop_box=mask_crop)
            if annotate_uia and (norm_crop is None or nodes_remapped):
                img = _annotate_image(img, nodes)

        buf = io.BytesIO()
        try:
            img.save(buf, format="JPEG", quality=quality, optimize=True)
            return buf.getvalue(), [img.size[0], img.size[1]]
        finally:
            buf.close()
    finally:
        img.close()


def _capture_pil_for_ocr(
    rect: Rect,
    *,
    target_hwnd: int | None = None,
    is_target_foreground: bool = True,
    hud: Any = None,
    cursor_overlay: Any = None,
    annotation_overlay: Any = None,
) -> Image.Image | None:
    """抓取用于原生离线 OCR 兜底的目标区域 RGB PIL 图像（后台窗口失败时绝不误拍前台遮挡窗口）。"""
    enable_dpi_awareness()
    if target_hwnd:
        if sys.platform == "darwin":
            try:
                from agyuse import macos_quartz

                img = macos_quartz.capture_window_quartz(int(target_hwnd))
                if img is not None:
                    return img
            except Exception:
                pass

        if (
            capture_window_printwindow is not None
            and capture_window_printwindow is not _DEFAULT_CAPTURE_WINDOW_PRINTWINDOW
        ):
            try:
                pw_res = capture_window_printwindow(int(target_hwnd), max_dim=0, quality=90)
                if pw_res is not None:
                    pw_bytes, _ = pw_res
                    raw_img = Image.open(io.BytesIO(pw_bytes))
                    try:
                        return raw_img.convert("RGB")
                    finally:
                        raw_img.close()
            except Exception:
                pass

        if capture_window_image is not None:
            try:
                img = capture_window_image(int(target_hwnd))
                if img is not None:
                    return img
            except Exception:
                pass

        if not is_target_foreground:
            return None

    try:
        with _suspend_overlays_if_needed(
            hud=hud,
            cursor_overlay=cursor_overlay,
            annotation_overlay=annotation_overlay,
        ):
            with mss.MSS() as sct:
                shot = sct.grab(
                    {
                        "left": rect.left,
                        "top": rect.top,
                        "width": max(1, rect.width),
                        "height": max(1, rect.height),
                    }
                )
                return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
    except Exception:
        return None


def _capture_jpeg(
    rect: Rect,
    max_dim: int,
    nodes: list[UiaNode],
    annotate_uia: bool,
    quality: int = 72,
    target_hwnd: int | None = None,
    crop_box: list[float] | None = None,
    hud: Any = None,
    cursor_overlay: Any = None,
    annotation_overlay: Any = None,
    is_target_foreground: bool = True,
    nodes_remapped: bool = False,
    captured_image_out: list[Image.Image] | None = None,
) -> tuple[bytes | None, list[int] | None]:
    """抓取目标画面：指定 hwnd 时优先窗口专属抓图（后台窗口失败时绝不误拍前台遮挡窗口），支持密码遮罩与重映射标注。"""
    enable_dpi_awareness()
    norm_crop = _normalize_crop_box(crop_box)
    has_pwd_nodes = any(n.is_password for n in nodes)

    if target_hwnd:
        if sys.platform == "darwin":
            try:
                from agyuse import macos_quartz

                img = macos_quartz.capture_window_quartz(int(target_hwnd))
                if img is not None:
                    if norm_crop is not None:
                        img = _crop_pil_image_norm(img, norm_crop)
                    return _finalize_jpeg_image(
                        img,
                        max_dim=max_dim,
                        nodes=nodes,
                        annotate_uia=annotate_uia,
                        quality=quality,
                        norm_crop=norm_crop,
                        nodes_remapped=nodes_remapped,
                        captured_image_out=captured_image_out,
                    )
            except Exception:
                pass

        # 1. 若测试/外部 monkeypatch 了 capture_window_printwindow，则优先兼容调用
        if (
            capture_window_printwindow is not None
            and capture_window_printwindow is not _DEFAULT_CAPTURE_WINDOW_PRINTWINDOW
        ):
            try:
                pw_max_dim = 0 if (norm_crop is not None or has_pwd_nodes or annotate_uia) else max_dim
                pw_res = capture_window_printwindow(
                    int(target_hwnd), max_dim=pw_max_dim, quality=90 if pw_max_dim == 0 else quality
                )
                if pw_res is not None:
                    pw_bytes, pw_size = pw_res
                    if norm_crop is not None or has_pwd_nodes or (annotate_uia and nodes):
                        raw_img = Image.open(io.BytesIO(pw_bytes))
                        try:
                            img = raw_img.convert("RGB")
                        finally:
                            raw_img.close()
                        if norm_crop is not None:
                            img = _crop_pil_image_norm(img, norm_crop)
                        return _finalize_jpeg_image(
                            img,
                            max_dim=max_dim,
                            nodes=nodes,
                            annotate_uia=annotate_uia,
                            quality=quality,
                            norm_crop=norm_crop,
                            nodes_remapped=nodes_remapped,
                            captured_image_out=captured_image_out,
                        )
                    return pw_bytes, pw_size
            except Exception:
                pass

        # 2. 正常生产路径：直接获取原始 PIL.Image，消除二次 JPEG 编解码
        if capture_window_image is not None:
            try:
                img = capture_window_image(int(target_hwnd))
                if img is not None:
                    if norm_crop is not None:
                        img = _crop_pil_image_norm(img, norm_crop)
                    return _finalize_jpeg_image(
                        img,
                        max_dim=max_dim,
                        nodes=nodes,
                        annotate_uia=annotate_uia,
                        quality=quality,
                        norm_crop=norm_crop,
                        nodes_remapped=nodes_remapped,
                        captured_image_out=captured_image_out,
                    )
            except Exception:
                pass

        if not is_target_foreground:
            return None, None

    grab_rect = _resolve_crop_rect(rect, norm_crop) if norm_crop is not None else rect
    if grab_rect is None:
        grab_rect = rect

    with _suspend_overlays_if_needed(
        hud=hud,
        cursor_overlay=cursor_overlay,
        annotation_overlay=annotation_overlay,
    ):
        with mss.MSS() as sct:
            shot = sct.grab(
                {
                    "left": grab_rect.left,
                    "top": grab_rect.top,
                    "width": max(1, grab_rect.width),
                    "height": max(1, grab_rect.height),
                }
            )
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    return _finalize_jpeg_image(
        img,
        max_dim=max_dim,
        nodes=nodes,
        annotate_uia=annotate_uia,
        quality=quality,
        norm_crop=norm_crop,
        nodes_remapped=nodes_remapped,
        captured_image_out=captured_image_out,
    )


_DEFAULT_CAPTURE_JPEG = _capture_jpeg


class Observer:
    """统一桌面观测器。"""

    def __init__(
        self,
        store: ObservationStore,
        failsafe: FailsafeMonitor,
        hud: Any = None,
        cursor_overlay: Any = None,
        annotation_overlay: Any = None,
        hot_cache: HotObservationCache | None = None,
        frame_history: FrameHistoryStore | None = None,
    ) -> None:
        self._store = store
        self._failsafe = failsafe
        self._hud = hud
        self._cursor_overlay = cursor_overlay
        self._annotation_overlay = annotation_overlay
        self._hot_cache = hot_cache if hot_cache is not None else HotObservationCache()
        self.frame_history: FrameHistoryStore = (
            frame_history if frame_history is not None else FrameHistoryStore()
        )
        # O4：线程安全观测延迟遥测统计
        self._telemetry_lock = threading.Lock()
        self._observe_count: int = 0
        self._total_observe_ms: float = 0.0
        self._last_observe_ms: float = 0.0

    def list_frame_history(self, limit: int = 8) -> list[dict[str, Any]]:
        """返回纯内存历史页面库中最近归档的屏幕页面元数据列表。"""
        return self.frame_history.list_earlier_pages(limit=limit)

    def get_frame_history_jpeg(self, page_id: int) -> bytes | None:
        """按 page_id 获取纯内存历史页面库中的 JPEG 字节流。"""
        return self.frame_history.get_page_jpeg(page_id)

    def _record_observe_latency(self, elapsed_ms: float) -> None:
        """记录单次观测耗时（毫秒）。"""
        with self._telemetry_lock:
            self._observe_count += 1
            self._total_observe_ms += float(elapsed_ms)
            self._last_observe_ms = float(elapsed_ms)

    def get_telemetry(self) -> dict[str, Any]:
        """返回观测耗时与热缓存命中遥测快照。"""
        with self._telemetry_lock:
            cnt = self._observe_count
            avg_ms = round(self._total_observe_ms / cnt, 3) if cnt > 0 else 0.0
            last_ms = round(self._last_observe_ms, 3)
        cache_tel = (
            self._hot_cache.telemetry()
            if self._hot_cache is not None and hasattr(self._hot_cache, "telemetry")
            else {"hits": 0, "misses": 0, "invalidations": 0, "hit_rate": 0.0, "entries": 0}
        )
        return {
            "observe_count": cnt,
            "last_observe_ms": last_ms,
            "avg_observe_ms": avg_ms,
            "hot_cache": cache_tel,
        }

    def observe(
        self,
        target: str = "screen",
        include_uia: bool = True,
        include_screenshot: bool = False,
        auto_screenshot_on_sparse_uia: bool = False,
        annotate_uia: bool = False,
        max_uia_nodes: int = 50,
        image_max_dim: int = 960,
        compact: bool = True,
        crop_box: list[float] | None = None,
        diff: bool = True,
        ocr_fallback: Literal["auto", "always", "off"] | None = None,
    ) -> tuple[dict, bytes | None]:
        """执行一次桌面观测，返回 (结构化元数据字典, 可选 JPEG 字节流)。"""
        t0 = time.perf_counter()
        enable_dpi_awareness()
        try:
            target_rect, target_hwnd, monitor, target_win = _resolve_target(target)
        except TargetResolutionError as exc:
            elapsed_err_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            self._record_observe_latency(elapsed_err_ms)
            err_payload: dict[str, Any] = {
                "ok": False,
                "target": target,
                "target_resolved": False,
                "error": str(exc),
            }
            if not compact:
                err_payload["elapsed_ms"] = elapsed_err_ms
                err_payload["hot_cache_hit"] = False
            return err_payload, None
        fg = get_foreground_window_info()
        is_screen_target = _is_screen_level_target(target)
        bound_win = target_win if (target_win is not None or is_screen_target) else fg
        bound_hwnd = bound_win.hwnd if bound_win else 0
        is_target_foreground = (target_hwnd is None) or (fg is not None and fg.hwnd == target_hwnd)

        cfg = load_policy_config()
        effective_ocr = (
            ocr_fallback if ocr_fallback in ("auto", "always", "off") else cfg.ocr_fallback
        )
        max_nodes = max(1, min(300, max_uia_nodes))
        norm_crop = _normalize_crop_box(crop_box)
        obs_signature = f"{max_nodes}|{effective_ocr}|{norm_crop}"

        prev_snap = (
            self._store.get_latest_for_target(bound_hwnd, target)
            if (compact and diff and include_uia and bound_hwnd)
            else None
        )
        if prev_snap is not None and prev_snap.obs_signature and prev_snap.obs_signature != obs_signature:
            prev_snap = None

        nodes: list[UiaNode] = []
        uia_truncated = False
        hot_cache_hit = False
        ocr_img: Image.Image | None = None
        captured_ref_image: Image.Image | None = None
        capture_warning: str | None = None
        snapshot_rect = target_rect
        try:
            if include_uia:
                uia_hwnd = target_hwnd if target_hwnd is not None else (fg.hwnd if fg else None)
                if target_hwnd is None and is_screen_target and sys.platform == "win32":
                    host_procs = {
                        str(p).strip().lower() for p in cfg.host_processes if str(p).strip()
                    }
                    fg_proc = (fg.process or "").strip().lower() if fg else ""
                    fg_is_host = bool(fg_proc and fg_proc in host_procs)
                    no_intersection = fg is not None and (
                        fg.rect.right <= target_rect.left
                        or fg.rect.left >= target_rect.right
                        or fg.rect.bottom <= target_rect.top
                        or fg.rect.top >= target_rect.bottom
                    )
                    if fg_is_host or no_intersection:
                        try:
                            import ctypes

                            shell_hwnd = int(ctypes.windll.user32.GetShellWindow() or 0)
                            if shell_hwnd:
                                uia_hwnd = shell_hwnd
                        except Exception:
                            pass
                cache_key = f"{target}|{uia_hwnd or 0}|{max_nodes}|{effective_ocr}"
                cached: tuple[list[UiaNode], bool] | None = None

                if cfg.hot_cache_enabled and self._hot_cache is not None:
                    self._hot_cache.touch_lease(30.0)
                    cached = self._hot_cache.get_if_fresh(
                        cache_key,
                        hwnd=uia_hwnd,
                        target_rect=target_rect,
                        max_age_sec=cfg.hot_cache_max_age_sec,
                    )

                if cached is not None:
                    nodes, uia_truncated = cached
                    hot_cache_hit = True
                else:
                    nodes, uia_truncated = capture_uia_tree(
                        target_hwnd=uia_hwnd,
                        target_rect=target_rect,
                        max_nodes=max_nodes,
                    )
                    if (
                        capture_uia_tree is _DEFAULT_CAPTURE_UIA_TREE
                        and uia_hwnd
                        and bound_win is not None
                        and bound_win.pid > 0
                    ):
                        try:
                            popup_nodes = capture_same_pid_popup_nodes(
                                bound_win.pid,
                                exclude_hwnd=uia_hwnd,
                                max_nodes=max(20, max_nodes // 2),
                                time_budget_sec=0.25,
                            )
                            if popup_nodes:
                                nodes, popup_truncated = _merge_popup_and_main_nodes(
                                    popup_nodes, nodes, max_nodes=max_nodes
                                )
                                uia_truncated = uia_truncated or popup_truncated
                        except Exception:
                            pass

                    need_ocr = (effective_ocr == "always") or (
                        effective_ocr == "auto"
                        and (len(nodes) == 0 or _has_sparse_content_area(nodes, target_rect))
                    )
                    ocr_ready = is_native_ocr_available() or (
                        recognize_image_ocr is not _DEFAULT_RECOGNIZE_IMAGE_OCR
                    )
                    if need_ocr and ocr_ready:
                        ocr_img = _capture_pil_for_ocr(
                            target_rect,
                            target_hwnd=target_hwnd,
                            is_target_foreground=is_target_foreground,
                            hud=self._hud,
                            cursor_overlay=self._cursor_overlay,
                            annotation_overlay=self._annotation_overlay,
                        )
                        if ocr_img is not None:
                            try:
                                ocr_nodes = recognize_image_ocr(ocr_img, target_rect)
                                if ocr_nodes:
                                    nodes = merge_uia_and_ocr_nodes(nodes, ocr_nodes)
                                    if len(nodes) > max_nodes:
                                        nodes = nodes[:max_nodes]
                                        uia_truncated = True
                            except Exception:
                                pass

                    if cfg.hot_cache_enabled and self._hot_cache is not None:
                        self._hot_cache.put(
                            cache_key,
                            hwnd=uia_hwnd,
                            target_rect=target_rect,
                            nodes=nodes,
                            truncated=uia_truncated,
                        )

            nodes_remapped = False
            if norm_crop is not None:
                crop_phys_rect = _resolve_crop_rect(target_rect, norm_crop)
                if crop_phys_rect is not None:
                    snapshot_rect = crop_phys_rect
                    if nodes:
                        nodes = _filter_and_remap_nodes_for_crop(nodes, crop_phys_rect)
                    nodes_remapped = True

            need_shot = include_screenshot or (
                include_uia
                and (len(nodes) == 0 or (auto_screenshot_on_sparse_uia and len(nodes) < 5))
            )
            jpeg_bytes: bytes | None = None
            image_size: list[int] | None = None
            if need_shot:
                captured_images: list[Image.Image] = []
                if (
                    ocr_img is not None
                    and capture_window_printwindow is _DEFAULT_CAPTURE_WINDOW_PRINTWINDOW
                ):
                    reused_img = ocr_img
                    ocr_img = None
                    if norm_crop is not None:
                        reused_img = _crop_pil_image_norm(reused_img, norm_crop)
                    jpeg_bytes, image_size = _finalize_jpeg_image(
                        reused_img,
                        max_dim=image_max_dim,
                        nodes=nodes,
                        annotate_uia=annotate_uia,
                        quality=72,
                        norm_crop=norm_crop,
                        nodes_remapped=nodes_remapped,
                        captured_image_out=captured_images,
                    )
                else:
                    capture_kwargs: dict[str, Any] = {
                        "rect": target_rect,
                        "max_dim": image_max_dim,
                        "nodes": nodes,
                        "annotate_uia": annotate_uia,
                        "quality": 72,
                        "target_hwnd": target_hwnd,
                        "crop_box": norm_crop,
                        "hud": self._hud,
                        "cursor_overlay": self._cursor_overlay,
                        "annotation_overlay": self._annotation_overlay,
                        "is_target_foreground": is_target_foreground,
                        "nodes_remapped": nodes_remapped,
                    }
                    if _capture_jpeg is _DEFAULT_CAPTURE_JPEG:
                        capture_kwargs["captured_image_out"] = captured_images
                    jpeg_bytes, image_size = _capture_jpeg(**capture_kwargs)

                if captured_images:
                    captured_ref_image = captured_images[0]
                elif jpeg_bytes is not None:
                    try:
                        with Image.open(io.BytesIO(jpeg_bytes)) as decoded_img:
                            captured_ref_image = decoded_img.convert("RGB")
                    except Exception:
                        pass

                if jpeg_bytes is None and target_hwnd is not None and not is_target_foreground:
                    capture_warning = "background_window_capture_unavailable"
            elif ocr_img is not None:
                try:
                    if norm_crop is not None:
                        w, h = ocr_img.size
                        if w > 0 and h > 0:
                            cx1 = max(0, min(w - 1, int(round((norm_crop[0] / 1000.0) * w))))
                            cy1 = max(0, min(h - 1, int(round((norm_crop[1] / 1000.0) * h))))
                            cx2 = max(cx1 + 1, min(w, int(round((norm_crop[2] / 1000.0) * w))))
                            cy2 = max(cy1 + 1, min(h, int(round((norm_crop[3] / 1000.0) * h))))
                            captured_ref_image = ocr_img.crop((cx1, cy1, cx2, cy2))
                        else:
                            captured_ref_image = ocr_img.copy()
                    else:
                        captured_ref_image = ocr_img.copy()
                    if nodes and any(n.is_password for n in nodes):
                        mask_crop = None if nodes_remapped else norm_crop
                        captured_ref_image = _mask_password_regions(
                            captured_ref_image, nodes, crop_box=mask_crop
                        )
                except Exception:
                    captured_ref_image = None
        finally:
            if ocr_img is not None:
                try:
                    ocr_img.close()
                except Exception:
                    pass

        snap = self._store.create(
            target=target,
            target_rect=snapshot_rect,
            fg=fg,
            nodes=nodes,
            target_win=target_win,
            obs_signature=obs_signature,
            reference_image=captured_ref_image,
        )

        if captured_ref_image is not None and bool(getattr(cfg, "frame_history_enabled", True)):
            try:
                record_title = (
                    (bound_win.title if bound_win and bound_win.title else "")
                    or (fg.title if fg and fg.title else "")
                    or target
                )
                self.frame_history.record(
                    captured_ref_image,
                    title=record_title,
                    target=target,
                )
            except Exception:
                pass

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        self._record_observe_latency(elapsed_ms)

        fs_status = self._failsafe.status()
        if compact:
            payload: dict = {
                "observation_id": snap.observation_id,
                "target": target,
                "window": (
                    f"{bound_win.process} (hwnd:{bound_win.hwnd}) {bound_win.title[:60]}"
                    if bound_win
                    else None
                ),
            }
            if include_uia:
                if prev_snap is not None:
                    diff_text, used_diff = compute_uia_diff(prev_snap.nodes, nodes)
                    if used_diff:
                        payload["uia_diff"] = diff_text
                    else:
                        payload["uia"] = diff_text
                else:
                    payload["uia"] = "\n".join(n.to_compact_line() for n in nodes)
            if uia_truncated:
                payload["uia_truncated"] = True
            if image_size is not None:
                payload["image_size"] = image_size
            if norm_crop is not None and image_size is not None:
                payload["crop_box"] = norm_crop
            if capture_warning is not None:
                payload["capture_warning"] = capture_warning
            if fs_status.get("tripped"):
                payload["failsafe_tripped"] = fs_status.get("reason", "tripped")
            return payload, jpeg_bytes

        payload = {
            "observation_id": snap.observation_id,
            "expires_in_sec": 30,
            "target": target,
            "target_rect": snapshot_rect.to_list(),
            "display": monitor.to_dict(),
            "image_size": image_size,
            "crop_box": norm_crop if image_size is not None else None,
            "foreground_window": fg.to_dict() if fg else None,
            "target_window": target_win.to_dict() if target_win else None,
            "uia_nodes": [n.to_dict() for n in nodes],
            "uia_truncated": uia_truncated,
            "security_state": fs_status,
            "elapsed_ms": elapsed_ms,
            "hot_cache_hit": hot_cache_hit,
        }
        if capture_warning is not None:
            payload["capture_warning"] = capture_warning
        return payload, jpeg_bytes
