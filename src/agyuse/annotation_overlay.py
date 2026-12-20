"""AGYUse 屏幕极光圈注高亮层（On-Screen Aurora Annotations + 高危点击琥珀预确认）。

特性：
- Windows 端基于 Pillow 2x 超采样抗锯齿绘制 + 32-bit Premultiplied BGRA + `UpdateLayeredWindow`；
- 常驻后台单 Win32 UI 线程 + 空闲 `SW_HIDE` 隐藏复用，0% 空闲 CPU，绝不抢占目标窗口焦点；
- 采用 `HUD_EX_STYLE`（`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW`）
  100% 鼠标点击穿透，并默认启用 `WDA_EXCLUDEFROMCAPTURE` 对截屏隐身，支持 `suspend_for_capture()` / `resume_after_capture()` 兜底；
- 支持 4 种渲染风格：
  1. `aurora`：Antigravity 四色极光圆角高亮框 + 柔和外发光 + 上/下自适应边缘翻转黑曜石微胶囊；
  2. `step`：多步教学导览模式——同一画布累积保留多个步骤框、圆形序号徽章 `1/2/3`、步骤说明胶囊与相邻引导连线；
  3. `confirm`：高危动作预确认模式——琥珀金 (`#F59E0B`) 双层警示框 + `"⚠ 待确认点击"`（或自定义文案）深色琥珀胶囊；
  4. `laser_ring`：Skydive 风格拟人手绘感双圈流光椭圆环绕目标区域 + 底部（自适应翻转）胶囊标签。
"""

from __future__ import annotations

import atexit
import ctypes
import math
import threading
import time
from dataclasses import dataclass
from typing import Literal

from PIL import Image, ImageDraw, ImageFilter

from . import dpi as _dpi
from .dpi import MonitorInfo, Rect, enable_dpi_awareness, get_primary_monitor
from .overlay_hud import (
    _MSG,
    _WNDCLASSEXW,
    HTTRANSPARENT,
    HUD_EX_STYLE,
    MA_NOACTIVATE,
    SW_HIDE,
    SW_SHOWNOACTIVATE,
    WM_APP,
    WM_ERASEBKGND,
    WM_MOUSEACTIVATE,
    WM_NCHITTEST,
    WM_QUIT,
    WM_TIMER,
    WNDPROC,
    WS_POPUP,
    _apply_capture_exclusion,
    _get_api,
    _load_ui_font,
    _push_layered_image,
)

AnnotationStyle = Literal["aurora", "step", "confirm", "laser_ring"]
ANNOTATION_STYLES: tuple[AnnotationStyle, ...] = ("aurora", "step", "confirm", "laser_ring")
DEFAULT_ANNOTATION_DURATION_MS = 3200
DEFAULT_CONFIRM_LABEL = "⚠ 待确认点击"

_AURORA_STOPS_RGB: list[tuple[int, int, int]] = [
    (66, 133, 244),   # Google 蓝 #4285F4
    (139, 92, 246),   # 星云紫 #8B5CF6
    (245, 158, 11),   # 琥珀金 #F59E0B
    (52, 168, 83),    # 翡翠绿 #34A853
]
_STEP_STOPS_RGB: list[tuple[int, int, int]] = [
    (66, 133, 244),   # #4285F4
    (99, 102, 241),   # #6366F1
    (139, 92, 246),   # #8B5CF6
    (52, 168, 83),    # #34A853
]
_LASER_STOPS_RGB: list[tuple[int, int, int]] = [
    (56, 189, 248),   # #38BDF8
    (66, 133, 244),   # #4285F4
    (139, 92, 246),   # #8B5CF6
    (245, 158, 11),   # #F59E0B
]
_CONFIRM_AMBER_RGB = (245, 158, 11)   # #F59E0B
_CONFIRM_GOLD_RGB = (251, 191, 36)    # #FBBF24

_CAPSULE_BG_RGBA = (17, 19, 26, 228)
_CAPSULE_TEXT_RGBA = (248, 250, 252, 250)
_CONFIRM_BG_RGBA = (28, 20, 10, 236)
_CONFIRM_TEXT_RGBA = (254, 243, 199, 252)

_CLASS_ANNOTATION = "AGYUseAnnotationOverlayWindow"
_WM_APP_ANN_UPDATE = WM_APP + 301
_WM_APP_ANN_CLOSE = WM_APP + 302
_WM_APP_ANN_HIDE = WM_APP + 303
_WM_APP_ANN_SUSPEND = WM_APP + 304
_TIMER_ID_ANN_IDLE = 3


@dataclass(frozen=True)
class AnnotationItem:
    """单个屏幕极光圈注高亮条目。"""

    rect: Rect
    style: AnnotationStyle = "aurora"
    label: str = ""
    step: int | None = None


def _normalize_style(style: str | None) -> AnnotationStyle:
    s = (style or "aurora").strip().lower()
    if s in ANNOTATION_STYLES:
        return s  # type: ignore[return-value]
    return "aurora"


def _resolve_monitor_for_rect(rect: Rect) -> MonitorInfo:
    """根据目标物理矩形中心点解析所在显示器（支持多屏与负坐标）。"""
    cx = (rect.left + rect.right) // 2
    cy = (rect.top + rect.bottom) // 2
    fn = getattr(_dpi, "get_monitor_for_point", None)
    if callable(fn):
        try:
            mon = fn(cx, cy)
            if mon is not None:
                return mon
        except Exception:
            pass
    return get_primary_monitor()


def _make_gradient_rgb(
    width: int, height: int, stops: list[tuple[int, int, int]]
) -> tuple[Image.Image, Image.Image, Image.Image]:
    """生成水平方向平滑渐变的三通道 (R, G, B) 图像。"""
    w = max(1, int(width))
    h = max(1, int(height))
    seed = Image.new("RGB", (len(stops), 1))
    seed.putdata(stops)
    grad = seed.resize((w, h), Image.Resampling.BILINEAR)
    return grad.split()


def _measure_capsule_size(
    label: str, scale: float, max_width: int = 360
) -> tuple[str, int, int, tuple[int, int, int, int], object]:
    """测量 2x 字体与自适应截断后的微胶囊尺寸 (1x 物理像素)。"""
    s = max(1.0, float(scale))
    ss = 2
    font = _load_ui_font(round(11.5 * s * ss))
    probe_img = Image.new("RGBA", (16, 16), (0, 0, 0, 0))
    probe = ImageDraw.Draw(probe_img)

    text = str(label or "").strip()
    pad_x = round(10 * s)
    max_w_1x = max(80, int(max_width))
    avail_text_2x = max(32, (max_w_1x - pad_x * 2 - 4) * ss)

    bbox = probe.textbbox((0, 0), text, font=font)
    if (bbox[2] - bbox[0]) > avail_text_2x and len(text) > 2:
        trimmed = text
        while len(trimmed) > 2:
            trimmed = trimmed[:-1]
            cand = trimmed.rstrip() + "…"
            cb = probe.textbbox((0, 0), cand, font=font)
            if (cb[2] - cb[0]) <= avail_text_2x:
                text = cand
                bbox = cb
                break
    try:
        probe_img.close()
    except Exception:
        pass

    text_w_1x = math.ceil(max(0, bbox[2] - bbox[0]) / ss)
    cap_w = min(max_w_1x, max(round(44 * s), pad_x * 2 + text_w_1x + 2))
    cap_h = max(24, round(26 * s))
    return text, cap_w, cap_h, bbox, font


def compute_label_placement(
    box: Rect,
    label_w: int,
    label_h: int,
    bounds: Rect,
    *,
    scale: float = 1.0,
    prefer: str = "top",
) -> tuple[int, int, str]:
    """计算微胶囊标签位置并支持顶部/底部边界自适应翻转，返回 (left, top, 'top'|'bottom')。"""
    s = max(1.0, float(scale))
    gap = max(6, round(8 * s))
    margin = max(4, round(6 * s))

    top_y = box.top - gap - label_h
    bot_y = box.bottom + gap
    fits_top = top_y >= bounds.top + margin
    fits_bot = bot_y + label_h <= bounds.bottom - margin

    if prefer == "bottom":
        if fits_bot or not fits_top:
            side = "bottom"
            ly = bot_y
        else:
            side = "top"
            ly = top_y
    else:
        if fits_top or not fits_bot:
            side = "top"
            ly = top_y
        else:
            side = "bottom"
            ly = bot_y

    lx = box.left
    if lx + label_w > bounds.right - margin:
        lx = bounds.right - margin - label_w
    if lx < bounds.left + margin:
        lx = bounds.left + margin

    ly = max(bounds.top + margin, min(bounds.bottom - margin - label_h, ly))
    return int(lx), int(ly), side


def compute_annotation_canvas_bounds(
    items: list[AnnotationItem],
    monitor_rect: Rect,
    *,
    scale: float = 1.0,
) -> Rect:
    """计算足以容纳所有圈注框、外发光、序号徽章与说明胶囊的紧致物理像素画布矩形。"""
    if not items:
        return monitor_rect
    s = max(1.0, float(scale))
    pad_l = round(42 * s)
    pad_r = round(260 * s)
    pad_t = round(64 * s)
    pad_b = round(64 * s)

    min_x = min(it.rect.left for it in items) - pad_l
    min_y = min(it.rect.top for it in items) - pad_t
    max_x = max(it.rect.right for it in items) + pad_r
    max_y = max(it.rect.bottom for it in items) + pad_b

    left = max(monitor_rect.left, min_x)
    top = max(monitor_rect.top, min_y)
    right = min(monitor_rect.right, max(left + 64, max_x))
    bottom = min(monitor_rect.bottom, max(top + 64, max_y))
    if right <= left:
        right = min(monitor_rect.right, left + 64)
    if bottom <= top:
        bottom = min(monitor_rect.bottom, top + 64)
    return Rect(int(left), int(top), int(right), int(bottom))


def _draw_capsule(
    canvas_2x: Image.Image,
    *,
    lx: int,
    ly: int,
    cap_w: int,
    cap_h: int,
    display_text: str,
    text_bbox: tuple[int, int, int, int],
    font: object,
    scale: float,
    stops: list[tuple[int, int, int]],
    bg_rgba: tuple[int, int, int, int],
    text_rgba: tuple[int, int, int, int],
) -> Image.Image:
    """在 2x 超采样画布上绘制带柔影、极光细描边与抗锯齿文字的微胶囊。"""
    s = max(1.0, float(scale))
    ss = 2
    w2, h2 = canvas_2x.size
    x0 = lx * ss
    y0 = ly * ss
    x1 = (lx + cap_w) * ss - 1
    y1 = (ly + cap_h) * ss - 1
    r2 = max(8, round(8 * s * ss))

    # 微弱外投影
    sh_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(sh_layer, "RGBA").rounded_rectangle(
        [x0, y0 + ss, x1, y1 + ss], radius=r2, fill=(8, 10, 18, 115)
    )
    sh_layer = sh_layer.filter(ImageFilter.GaussianBlur(radius=round(2.5 * s * ss)))
    canvas_2x = Image.alpha_composite(canvas_2x, sh_layer)

    # 黑曜石底色
    bg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(bg_layer, "RGBA").rounded_rectangle(
        [x0, y0, x1, y1], radius=r2, fill=bg_rgba
    )
    canvas_2x = Image.alpha_composite(canvas_2x, bg_layer)

    # 渐变细描边
    bw2 = max(1, x1 - x0 + 1)
    bh2 = max(1, y1 - y0 + 1)
    pr, pg, pb = _make_gradient_rgb(bw2, bh2, stops)
    bmask = Image.new("L", (bw2, bh2), 0)
    ImageDraw.Draw(bmask).rounded_rectangle(
        [0, 0, bw2 - 1, bh2 - 1],
        radius=r2,
        outline=215,
        width=max(2, round(1.3 * s * ss)),
    )
    border_patch = Image.merge("RGBA", (pr, pg, pb, bmask))
    canvas_2x.alpha_composite(border_patch, (x0, y0))

    # 清晰文字
    fg = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fdraw = ImageDraw.Draw(fg, "RGBA")
    tw2 = text_bbox[2] - text_bbox[0]
    th2 = text_bbox[3] - text_bbox[1]
    tx = x0 + (bw2 - tw2) // 2 - text_bbox[0]
    ty = y0 + (bh2 - th2) // 2 - text_bbox[1]
    fdraw.text((tx, ty), display_text, font=font, fill=text_rgba)
    return Image.alpha_composite(canvas_2x, fg)


def _draw_step_badge(
    canvas_2x: Image.Image,
    *,
    cx_1x: int,
    cy_1x: int,
    step_num: int,
    scale: float,
) -> Image.Image:
    """在 2x 画布上绘制多步导览圆形序号徽章。"""
    s = max(1.0, float(scale))
    ss = 2
    w2, h2 = canvas_2x.size
    r = max(10, round(11 * s)) * ss
    cx = cx_1x * ss
    cy = cy_1x * ss

    sh = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    ImageDraw.Draw(sh, "RGBA").ellipse(
        [cx - r, cy - r + ss, cx + r, cy + r + ss], fill=(8, 10, 18, 130)
    )
    sh = sh.filter(ImageFilter.GaussianBlur(radius=round(2.0 * s * ss)))
    canvas_2x = Image.alpha_composite(canvas_2x, sh)

    d = r * 2 + 1
    pr, pg, pb = _make_gradient_rgb(d, d, [(66, 133, 244), (139, 92, 246)])
    cmask = Image.new("L", (d, d), 0)
    ImageDraw.Draw(cmask).ellipse([0, 0, d - 1, d - 1], fill=246)
    badge = Image.merge("RGBA", (pr, pg, pb, cmask))
    canvas_2x.alpha_composite(badge, (cx - r, cy - r))

    ring = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    rdraw = ImageDraw.Draw(ring, "RGBA")
    rdraw.ellipse(
        [cx - r, cy - r, cx + r, cy + r],
        outline=(255, 255, 255, 235),
        width=max(2, round(1.3 * s * ss)),
    )
    font = _load_ui_font(round(11.5 * s * ss))
    num_text = str(step_num)
    tb = rdraw.textbbox((0, 0), num_text, font=font)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    rdraw.text((cx - tw // 2 - tb[0], cy - th // 2 - tb[1]), num_text, font=font, fill=(255, 255, 255, 252))
    return Image.alpha_composite(canvas_2x, ring)


def build_annotation_canvas_image(
    items: list[AnnotationItem],
    canvas_rect: Rect | None = None,
    *,
    scale: float = 1.0,
    monitor_rect: Rect | None = None,
) -> Image.Image:
    """纯函数构建屏幕极光圈注高亮层 RGBA 纹理（2x 超采样抗锯齿，无任何 GUI 副作用）。"""
    s = max(1.0, float(scale))
    ss = 2
    if not items:
        w = max(1, canvas_rect.width if canvas_rect else 64)
        h = max(1, canvas_rect.height if canvas_rect else 64)
        return Image.new("RGBA", (w, h), (0, 0, 0, 0))

    if canvas_rect is None:
        base_bounds = monitor_rect or Rect(
            min(it.rect.left for it in items) - round(160 * s),
            min(it.rect.top for it in items) - round(90 * s),
            max(it.rect.right for it in items) + round(280 * s),
            max(it.rect.bottom for it in items) + round(90 * s),
        )
        canvas_rect = compute_annotation_canvas_bounds(items, base_bounds, scale=s)

    cw = max(1, canvas_rect.width)
    ch = max(1, canvas_rect.height)
    w2 = cw * ss
    h2 = ch * ss
    canvas = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))

    # 1. 多步教学导览模式：在步骤框之间先绘制柔和虚线引导连线
    step_items = [it for it in items if _normalize_style(it.style) == "step"]
    if len(step_items) >= 2:
        conn_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        cdraw = ImageDraw.Draw(conn_layer, "RGBA")
        for i in range(len(step_items) - 1):
            a = step_items[i].rect
            b = step_items[i + 1].rect
            ax = ((a.left + a.right) / 2.0 - canvas_rect.left) * ss
            ay = ((a.top + a.bottom) / 2.0 - canvas_rect.top) * ss
            bx = ((b.left + b.right) / 2.0 - canvas_rect.left) * ss
            by = ((b.top + b.bottom) / 2.0 - canvas_rect.top) * ss
            dist = math.hypot(bx - ax, by - ay)
            if dist > 4.0:
                seg_len = max(8.0, 10.0 * s * ss)
                gap_len = max(5.0, 7.0 * s * ss)
                step_d = seg_len + gap_len
                n_seg = max(1, int(dist / step_d))
                for k in range(n_seg):
                    u0 = (k * step_d) / dist
                    u1 = min(1.0, (k * step_d + seg_len) / dist)
                    cdraw.line(
                        [
                            (round(ax + (bx - ax) * u0), round(ay + (by - ay) * u0)),
                            (round(ax + (bx - ax) * u1), round(ay + (by - ay) * u1)),
                        ],
                        fill=(99, 102, 241, 185),
                        width=max(2, round(2.0 * s * ss)),
                    )
        canvas = Image.alpha_composite(canvas, conn_layer)

    # 2. 逐个绘制高亮框、流光椭圆与标签
    local_bounds = Rect(0, 0, cw, ch)
    for idx, item in enumerate(items, start=1):
        style = _normalize_style(item.style)
        max_lx1 = max(2, cw - 11)
        max_ly1 = max(2, ch - 11)
        lx1 = max(2, min(max_lx1, item.rect.left - canvas_rect.left))
        ly1 = max(2, min(max_ly1, item.rect.top - canvas_rect.top))
        lx2 = max(lx1 + 1, min(max(lx1 + 1, cw - 3), max(lx1 + 8, item.rect.right - canvas_rect.left)))
        ly2 = max(ly1 + 1, min(max(ly1 + 1, ch - 3), max(ly1 + 8, item.rect.bottom - canvas_rect.top)))
        local_box = Rect(lx1, ly1, lx2, ly2)

        x0, y0, x1, y1 = lx1 * ss, ly1 * ss, lx2 * ss, ly2 * ss
        bw2 = max(4, x1 - x0 + 1)
        bh2 = max(4, y1 - y0 + 1)
        corner_r2 = max(8, round(10 * s * ss))

        if style == "confirm":
            stops = [_CONFIRM_AMBER_RGB, _CONFIRM_GOLD_RGB, _CONFIRM_AMBER_RGB]
            # 外层琥珀警告柔光
            glow_mask = Image.new("L", (w2, h2), 0)
            ImageDraw.Draw(glow_mask).rounded_rectangle(
                [x0 - round(3 * s * ss), y0 - round(3 * s * ss), x1 + round(3 * s * ss), y1 + round(3 * s * ss)],
                radius=corner_r2 + round(3 * s * ss),
                outline=155,
                width=max(4, round(4.5 * s * ss)),
            )
            glow_mask = glow_mask.filter(ImageFilter.GaussianBlur(radius=round(4.5 * s * ss)))
            ar, ag, ab = _make_gradient_rgb(w2, h2, stops)
            canvas = Image.alpha_composite(canvas, Image.merge("RGBA", (ar, ag, ab, glow_mask)))

            # 温暖琥珀底色轻罩
            tint = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
            ImageDraw.Draw(tint, "RGBA").rounded_rectangle(
                [x0, y0, x1, y1], radius=corner_r2, fill=(245, 158, 11, 28)
            )
            canvas = Image.alpha_composite(canvas, tint)

            # 双层警示边框
            box_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
            bdraw = ImageDraw.Draw(box_layer, "RGBA")
            bdraw.rounded_rectangle(
                [x0 - round(2 * s * ss), y0 - round(2 * s * ss), x1 + round(2 * s * ss), y1 + round(2 * s * ss)],
                radius=corner_r2 + round(2 * s * ss),
                outline=(245, 158, 11, 165),
                width=max(2, round(1.5 * s * ss)),
            )
            bdraw.rounded_rectangle(
                [x0, y0, x1, y1],
                radius=corner_r2,
                outline=(251, 191, 36, 245),
                width=max(3, round(2.5 * s * ss)),
            )
            canvas = Image.alpha_composite(canvas, box_layer)

            lbl_text = item.label.strip() or DEFAULT_CONFIRM_LABEL
            disp, cap_w, cap_h, tb, font = _measure_capsule_size(lbl_text, s)
            px, py, _ = compute_label_placement(
                local_box, cap_w, cap_h, local_bounds, scale=s, prefer="top"
            )
            canvas = _draw_capsule(
                canvas,
                lx=px,
                ly=py,
                cap_w=cap_w,
                cap_h=cap_h,
                display_text=disp,
                text_bbox=tb,
                font=font,
                scale=s,
                stops=stops,
                bg_rgba=_CONFIRM_BG_RGBA,
                text_rgba=_CONFIRM_TEXT_RGBA,
            )
            continue

        if style == "laser_ring":
            stops = _LASER_STOPS_RGB
            pad_e = round(10 * s * ss)
            ex0 = max(2, min(max(2, w2 - 4), x0 - pad_e))
            ey0 = max(2, min(max(2, h2 - 4), y0 - pad_e))
            ex1 = max(ex0 + 1, min(max(ex0 + 1, w2 - 3), x1 + pad_e))
            ey1 = max(ey0 + 1, min(max(ey0 + 1, h2 - 3), y1 + pad_e))

            # 外柔光椭圆
            halo_m = Image.new("L", (w2, h2), 0)
            ImageDraw.Draw(halo_m).ellipse(
                [ex0, ey0, ex1, ey1], outline=140, width=max(4, round(4.5 * s * ss))
            )
            halo_m = halo_m.filter(ImageFilter.GaussianBlur(radius=round(4.0 * s * ss)))
            lr, lg, lb = _make_gradient_rgb(w2, h2, stops)
            canvas = Image.alpha_composite(canvas, Image.merge("RGBA", (lr, lg, lb, halo_m)))

            # 手绘感双圈流光椭圆（外主环 + 微偏移内环）
            ring_m = Image.new("L", (w2, h2), 0)
            rdraw = ImageDraw.Draw(ring_m)
            rdraw.arc(
                [ex0, ey0, ex1, ey1],
                start=18,
                end=352,
                fill=242,
                width=max(3, round(2.5 * s * ss)),
            )
            off = max(2, round(3.0 * s * ss))
            rdraw.arc(
                [ex0 + off, ey0 + off // 2, ex1 - off // 2, ey1 - off],
                start=-145,
                end=170,
                fill=200,
                width=max(2, round(1.7 * s * ss)),
            )
            canvas = Image.alpha_composite(canvas, Image.merge("RGBA", (lr, lg, lb, ring_m)))

            if item.label.strip():
                disp, cap_w, cap_h, tb, font = _measure_capsule_size(item.label, s)
                ring_box = Rect(
                    max(0, lx1 - round(10 * s)),
                    max(0, ly1 - round(10 * s)),
                    min(cw, lx2 + round(10 * s)),
                    min(ch, ly2 + round(10 * s)),
                )
                px, py, _ = compute_label_placement(
                    ring_box, cap_w, cap_h, local_bounds, scale=s, prefer="bottom"
                )
                canvas = _draw_capsule(
                    canvas,
                    lx=px,
                    ly=py,
                    cap_w=cap_w,
                    cap_h=cap_h,
                    display_text=disp,
                    text_bbox=tb,
                    font=font,
                    scale=s,
                    stops=stops,
                    bg_rgba=_CAPSULE_BG_RGBA,
                    text_rgba=_CAPSULE_TEXT_RGBA,
                )
            continue

        # "aurora" 或 "step"
        stops = _STEP_STOPS_RGB if style == "step" else _AURORA_STOPS_RGB
        glow_mask = Image.new("L", (w2, h2), 0)
        ImageDraw.Draw(glow_mask).rounded_rectangle(
            [x0 - round(2 * s * ss), y0 - round(2 * s * ss), x1 + round(2 * s * ss), y1 + round(2 * s * ss)],
            radius=corner_r2 + round(2 * s * ss),
            outline=150,
            width=max(4, round(4.5 * s * ss)),
        )
        glow_mask = glow_mask.filter(ImageFilter.GaussianBlur(radius=round(4.0 * s * ss)))
        gr, gg, gb = _make_gradient_rgb(w2, h2, stops)
        canvas = Image.alpha_composite(canvas, Image.merge("RGBA", (gr, gg, gb, glow_mask)))

        # 微弱内部高光底
        inner_tint = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ImageDraw.Draw(inner_tint, "RGBA").rounded_rectangle(
            [x0, y0, x1, y1], radius=corner_r2, fill=(66, 133, 244, 18)
        )
        canvas = Image.alpha_composite(canvas, inner_tint)

        # 清晰极光渐变边框
        pr, pg, pb = _make_gradient_rgb(bw2, bh2, stops)
        border_m = Image.new("L", (bw2, bh2), 0)
        ImageDraw.Draw(border_m).rounded_rectangle(
            [0, 0, bw2 - 1, bh2 - 1],
            radius=corner_r2,
            outline=242,
            width=max(3, round(2.4 * s * ss)),
        )
        canvas.alpha_composite(Image.merge("RGBA", (pr, pg, pb, border_m)), (x0, y0))

        if style == "step":
            step_num = int(item.step) if item.step is not None else idx
            badge_cx = max(round(12 * s), lx1)
            badge_cy = max(round(12 * s), ly1)
            canvas = _draw_step_badge(
                canvas, cx_1x=badge_cx, cy_1x=badge_cy, step_num=step_num, scale=s
            )

        if item.label.strip():
            disp, cap_w, cap_h, tb, font = _measure_capsule_size(item.label, s)
            # step 模式下避开左上角圆形序号徽章
            anchor_box = (
                Rect(min(cw - 20, lx1 + round(16 * s)), ly1, lx2, ly2)
                if style == "step"
                else local_box
            )
            px, py, _ = compute_label_placement(
                anchor_box, cap_w, cap_h, local_bounds, scale=s, prefer="top"
            )
            canvas = _draw_capsule(
                canvas,
                lx=px,
                ly=py,
                cap_w=cap_w,
                cap_h=cap_h,
                display_text=disp,
                text_bbox=tb,
                font=font,
                scale=s,
                stops=stops,
                bg_rgba=_CAPSULE_BG_RGBA,
                text_rgba=_CAPSULE_TEXT_RGBA,
            )

    return canvas.resize((cw, ch), Image.Resampling.LANCZOS)


_ANN_CLASS_LOCK = threading.Lock()
_ANN_CLASS_REGISTERED = False
_ANN_REGISTRY_LOCK = threading.Lock()
_ANN_HWND_TO_OVERLAY: dict[int, AnnotationOverlay] = {}


def _ann_wndproc_impl(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    api = _get_api()
    if api is None:
        return 0
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1

    with _ANN_REGISTRY_LOCK:
        overlay = _ANN_HWND_TO_OVERLAY.get(int(hwnd))

    if msg == _WM_APP_ANN_UPDATE:
        if overlay is not None:
            try:
                overlay._on_ui_update(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_ANN_HIDE:
        if overlay is not None:
            try:
                overlay._on_ui_hide(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_ANN_SUSPEND:
        if overlay is not None:
            try:
                overlay._on_ui_suspend(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == WM_TIMER and wparam == _TIMER_ID_ANN_IDLE:
        if overlay is not None:
            try:
                overlay._on_ui_idle_timer(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_ANN_CLOSE:
        try:
            api.user32.KillTimer(hwnd, _TIMER_ID_ANN_IDLE)
            if api.user32.IsWindow(hwnd):
                api.user32.DestroyWindow(hwnd)
        except Exception:
            pass
        api.user32.PostQuitMessage(0)
        return 0

    return int(api.user32.DefWindowProcW(hwnd, msg, wparam, lparam))


_ANN_WNDPROC_CB = WNDPROC(_ann_wndproc_impl)


def _ensure_ann_window_class(api) -> bool:
    global _ANN_CLASS_REGISTERED
    if _ANN_CLASS_REGISTERED:
        return True
    with _ANN_CLASS_LOCK:
        if _ANN_CLASS_REGISTERED:
            return True
        hinst = api.kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _ANN_WNDPROC_CB
        wc.hInstance = hinst
        wc.lpszClassName = _CLASS_ANNOTATION
        atom = api.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:
            return False
        _ANN_CLASS_REGISTERED = True
        return True


class AnnotationOverlay:
    """Windows 常驻单线程屏幕极光圈注高亮层（SW_HIDE 复用 + WDA_EXCLUDEFROMCAPTURE）。"""

    def __init__(
        self,
        default_duration_ms: int = DEFAULT_ANNOTATION_DURATION_MS,
        exclude_from_capture: bool = True,
    ) -> None:
        self._default_duration_ms = max(200, int(default_duration_ms))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._lock = threading.RLock()

        self._items: list[AnnotationItem] = []
        self._target_monitor: MonitorInfo | None = None
        self._active_duration_sec: float = self._default_duration_ms / 1000.0
        self._last_activity: float = 0.0
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False

        self._session_id: int = 0
        self._hwnd: int = 0
        self._ui_thread_id: int = 0
        self._thread: threading.Thread | None = None
        self._suspend_ack_event = threading.Event()
        self._ui_shown: bool = False

    @property
    def items(self) -> list[AnnotationItem]:
        with self._lock:
            return list(self._items)

    def is_visible(self) -> bool:
        with self._lock:
            return bool(
                self._visible
                and not self._suspended
                and not self._closed
                and self._thread is not None
                and self._thread.is_alive()
            )

    def is_capture_excluded(self) -> bool:
        with self._lock:
            return bool(self._capture_excluded)

    def _remaining_sec(self) -> float:
        with self._lock:
            return self._active_duration_sec - (time.monotonic() - self._last_activity)

    def _ensure_ui_thread_locked(self) -> int:
        if self._thread is not None and self._thread.is_alive():
            return self._hwnd
        self._session_id += 1
        sid = self._session_id
        t = threading.Thread(
            target=self._ui_thread_main,
            args=(sid,),
            name=f"AGYUseAnnotationOverlay-{sid}",
            daemon=True,
        )
        self._thread = t
        t.start()
        return 0

    def show(
        self,
        rect: Rect,
        *,
        style: str = "aurora",
        label: str = "",
        step: int | None = None,
        duration_ms: int | None = None,
        monitor: MonitorInfo | None = None,
    ) -> None:
        """非阻塞显示极光圈注高亮框（step 模式自动累积多步，非 step 模式替换当前焦点）。"""
        api = _get_api()
        norm_style = _normalize_style(style)
        dur_ms = max(200, min(60000, int(duration_ms or self._default_duration_ms)))
        clean_label = str(label or "").strip()

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            if norm_style == "step":
                existing_steps = [it for it in self._items if it.style == "step"]
                step_no = int(step) if step is not None else (len(existing_steps) + 1)
                new_item = AnnotationItem(rect=rect, style="step", label=clean_label, step=step_no)
                # 覆盖同序号步骤或追加新步骤
                updated = [it for it in existing_steps if it.step != step_no]
                updated.append(new_item)
                updated.sort(key=lambda it: it.step or 0)
                self._items = updated
            else:
                self._items = [
                    AnnotationItem(rect=rect, style=norm_style, label=clean_label, step=step)
                ]
            if monitor is not None:
                self._target_monitor = monitor
            elif norm_style != "step":
                # 切换非 step 圈注或 confirm 框时清空旧显示器缓存，避免跨屏时被夹紧回上一块显示器
                self._target_monitor = None
            self._active_duration_sec = dur_ms / 1000.0
            self._last_activity = time.monotonic()
            self._visible = True
            if api is None:
                return
            hwnd = self._ensure_ui_thread_locked()

        if hwnd:
            try:
                api.user32.PostMessageW(hwnd, _WM_APP_ANN_UPDATE, 0, 0)
            except Exception:
                pass

    def clear(self) -> None:
        """清空所有圈注条目并隐藏图层。"""
        api = _get_api()
        with self._lock:
            self._items.clear()
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            hwnd = self._hwnd
        if api is not None and hwnd:
            try:
                api.user32.PostMessageW(hwnd, _WM_APP_ANN_HIDE, 0, 0)
            except Exception:
                pass

    def hide(self) -> None:
        self.clear()

    def release(self) -> None:
        self.clear()

    def suspend_for_capture(self) -> None:
        api = _get_api()
        with self._lock:
            if self._capture_excluded or not self._visible or self._suspended:
                return
            self._suspended = True
            self._suspended_was_visible = True
            hwnd = self._hwnd
        if api is not None and hwnd:
            self._suspend_ack_event.clear()
            try:
                if api.user32.PostMessageW(hwnd, _WM_APP_ANN_SUSPEND, 0, 0):
                    self._suspend_ack_event.wait(timeout=0.08)
            except Exception:
                pass

    def resume_after_capture(self) -> None:
        api = _get_api()
        hwnd = 0
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            if restore:
                hwnd = self._hwnd
        if api is not None and hwnd:
            try:
                api.user32.PostMessageW(hwnd, _WM_APP_ANN_UPDATE, 0, 0)
            except Exception:
                pass

    def close(self) -> None:
        api = _get_api()
        with self._lock:
            self._session_id += 1
            self._items.clear()
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            hwnd = self._hwnd
            tid = self._ui_thread_id
            thread = self._thread
            self._hwnd = 0
            self._ui_thread_id = 0
            self._thread = None
            self._capture_excluded = False
            self._ui_shown = False

        if api is not None:
            try:
                if hwnd:
                    api.user32.PostMessageW(hwnd, _WM_APP_ANN_CLOSE, 0, 0)
                elif tid:
                    api.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=1.5)

    def _on_ui_hide(self, api, hwnd: int) -> None:
        try:
            api.user32.KillTimer(hwnd, _TIMER_ID_ANN_IDLE)
        except Exception:
            pass
        if self._ui_shown:
            api.user32.ShowWindow(hwnd, SW_HIDE)
            self._ui_shown = False

    def _on_ui_suspend(self, api, hwnd: int) -> None:
        self._on_ui_hide(api, hwnd)
        self._suspend_ack_event.set()

    def _on_ui_idle_timer(self, api, hwnd: int) -> None:
        should_hide = False
        remaining = 0.0
        with self._lock:
            if not self._visible or self._suspended:
                should_hide = True
            else:
                remaining = self._remaining_sec()
                if remaining <= 0.02:
                    self._visible = False
                    self._items.clear()
                    should_hide = True
        if should_hide:
            self._on_ui_hide(api, hwnd)
        else:
            try:
                api.user32.SetTimer(hwnd, _TIMER_ID_ANN_IDLE, max(50, int(remaining * 1000)), None)
            except Exception:
                pass

    def _on_ui_update(self, api, hwnd: int) -> None:
        with self._lock:
            should_show = bool(
                self._visible and not self._suspended and not self._closed and self._items
            )
            items = list(self._items)
            mon = self._target_monitor
            idle_ms = max(80, int(self._active_duration_sec * 1000))

        if not should_show:
            self._on_ui_hide(api, hwnd)
            return

        if mon is None:
            if len(items) == 1:
                mon = _resolve_monitor_for_rect(items[0].rect)
                mon_rect = mon.physical_rect
            else:
                # 多步导览可能跨越多块显示器：按各步骤所在显示器矩形并集构建画布边界
                resolved_mons = [_resolve_monitor_for_rect(it.rect) for it in items]
                mon = resolved_mons[0]
                mon_rect = Rect(
                    min(m.physical_rect.left for m in resolved_mons),
                    min(m.physical_rect.top for m in resolved_mons),
                    max(m.physical_rect.right for m in resolved_mons),
                    max(m.physical_rect.bottom for m in resolved_mons),
                )
        else:
            mon_rect = mon.physical_rect
        scale = max(1.0, float(getattr(mon, "dpi_x", 96)) / 96.0)
        canvas_rect = compute_annotation_canvas_bounds(items, mon_rect, scale=scale)
        img = build_annotation_canvas_image(
            items, canvas_rect=canvas_rect, scale=scale, monitor_rect=mon_rect
        )
        try:
            with self._lock:
                # 渲染期间若已被 clear/suspend/close，放弃推送避免已隐藏圈注闪现
                if not (self._visible and not self._suspended and not self._closed and self._items):
                    should_abort = True
                else:
                    should_abort = False
            if should_abort:
                self._on_ui_hide(api, hwnd)
                return
            _push_layered_image(
                api,
                hwnd,
                canvas_rect.left,
                canvas_rect.top,
                img,
                const_alpha=255,
                show=False,
            )
        finally:
            try:
                img.close()
            except Exception:
                pass
        if not self._ui_shown:
            api.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            self._ui_shown = True
        api.user32.SetTimer(hwnd, _TIMER_ID_ANN_IDLE, idle_ms, None)

    def _ui_thread_main(self, session_id: int) -> None:
        api = _get_api()
        if api is None:
            return
        ihwnd = 0
        try:
            enable_dpi_awareness()
            if not _ensure_ann_window_class(api):
                return
            hinst = api.kernel32.GetModuleHandleW(None)
            hwnd = api.user32.CreateWindowExW(
                HUD_EX_STYLE,
                _CLASS_ANNOTATION,
                "",
                WS_POPUP,
                0,
                0,
                64,
                64,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                return
            ihwnd = int(hwnd)
            with _ANN_REGISTRY_LOCK:
                _ANN_HWND_TO_OVERLAY[ihwnd] = self

            excluded = False
            if self._exclude_from_capture:
                excluded = _apply_capture_exclusion(api, ihwnd)

            with self._lock:
                if self._closed or self._session_id != session_id:
                    return
                self._hwnd = ihwnd
                self._ui_thread_id = int(api.kernel32.GetCurrentThreadId())
                self._capture_excluded = excluded
                self._ui_shown = False

            self._on_ui_update(api, ihwnd)

            msg = _MSG()
            while api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                api.user32.TranslateMessage(ctypes.byref(msg))
                api.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if ihwnd:
                try:
                    api.user32.KillTimer(ihwnd, _TIMER_ID_ANN_IDLE)
                except Exception:
                    pass
                try:
                    if api.user32.IsWindow(ihwnd):
                        api.user32.DestroyWindow(ihwnd)
                except Exception:
                    pass
                with _ANN_REGISTRY_LOCK:
                    _ANN_HWND_TO_OVERLAY.pop(ihwnd, None)

            with self._lock:
                # 仅当当前仍是活跃会话时才重置实例状态，防止旧线程退出清空新线程状态（如 ihwnd==0 竞态）
                if self._session_id == session_id:
                    self._visible = False
                    self._hwnd = 0
                    self._ui_thread_id = 0
                    self._thread = None
                    self._capture_excluded = False
                    self._ui_shown = False
            self._suspend_ack_event.set()


_DEFAULT_ANN_LOCK = threading.Lock()
_DEFAULT_ANN_OVERLAY: AnnotationOverlay | None = None


def _get_default_annotation_overlay() -> AnnotationOverlay:
    global _DEFAULT_ANN_OVERLAY
    if _DEFAULT_ANN_OVERLAY is None:
        with _DEFAULT_ANN_LOCK:
            if _DEFAULT_ANN_OVERLAY is None:
                _DEFAULT_ANN_OVERLAY = AnnotationOverlay()
    return _DEFAULT_ANN_OVERLAY


def show_annotation(
    rect: Rect,
    *,
    style: str = "aurora",
    label: str = "",
    step: int | None = None,
    duration_ms: int = DEFAULT_ANNOTATION_DURATION_MS,
) -> None:
    """便捷接口：在全局复用的圈注图层上显示高亮框。"""
    _get_default_annotation_overlay().show(
        rect, style=style, label=label, step=step, duration_ms=duration_ms
    )


def clear_annotations() -> None:
    """便捷接口：立即清除并隐藏全局圈注图层。"""
    with _DEFAULT_ANN_LOCK:
        ov = _DEFAULT_ANN_OVERLAY
    if ov is not None:
        ov.clear()


def close_annotation_overlay() -> None:
    """便捷接口：永久销毁全局圈注图层（进程退出/测试清理）。"""
    global _DEFAULT_ANN_OVERLAY
    with _DEFAULT_ANN_LOCK:
        ov = _DEFAULT_ANN_OVERLAY
        _DEFAULT_ANN_OVERLAY = None
    if ov is not None:
        ov.close()


atexit.register(close_annotation_overlay)
