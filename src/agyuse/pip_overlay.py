"""AGYUse 后台专属工作台与画中画（PiP）实时预览浮窗（深空黑曜石毛玻璃 + 四色极光描边）。

特性：
- 延续 Antigravity 深空黑曜石毛玻璃（#11131A → #181B26，Alpha ≈ 232）与 1.5px 四色极光渐变细描边；
- 纯函数高清 2x 超采样渲染器 ``build_pip_card_image``：
  - 顶部 28px 状态头（翡翠绿在线圆点、自动省略号标题、右侧紧凑动作微标签）；
  - 中央视口区按宽高比无变形 Letterbox 居中嵌入后台画面，无帧时显示克制占位；
  - 支持 ``0..1000`` 归一化落点绘制极光蓝紫准星圆环与中心高光点；
- 纯函数位置计算 ``compute_pip_window_origin`` / ``compute_pip_bounds``：
  - 默认锚定主显示器 ``work_area``（避开任务栏）右下角内侧留白 18px，支持四角停靠；
- 跨平台无焦点穿透覆盖层：
  - Windows ``DesktopPiPOverlay``：常驻单 Win32 UI 线程 + ``UpdateLayeredWindow`` 预乘 BGRA
    + ``WDA_EXCLUDEFROMCAPTURE`` 防截屏套娃 + 独立后台线程低频保鲜刷新（2 FPS）与空闲超时自动隐藏（0% CPU）；
  - macOS ``MacOSPiPOverlay``：基于 AppKit 透明无焦点 ``NSWindow``（``NSWindowSharingNone`` + ``ignoresMouseEvents=True``）；
  - Linux / 无图形会话自动返回 ``_NoopPiPOverlay``，保证全平台安全导入与调用。
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFilter

try:
    from .background_win32 import capture_window_image
except Exception:  # pragma: no cover - 非 Windows 平台无 uiautomation 依赖时安全降级
    capture_window_image = None  # type: ignore[assignment]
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
    _push_layered_bgra,
    _Win32API,
    premultiply_rgba_to_bgra,
)

CornerLiteral = Literal["bottom_right", "bottom_left", "top_right", "top_left"]

DEFAULT_PIP_TITLE = "后台工作台"
DEFAULT_PIP_WIDTH = 312
DEFAULT_PIP_HEIGHT = 204
DEFAULT_PIP_MARGIN = 18
DEFAULT_IDLE_TIMEOUT_SEC = 12.0
DEFAULT_REFRESH_FPS = 2.0

_VALID_CORNERS = frozenset({"bottom_right", "bottom_left", "top_right", "top_left"})

# 视觉色彩规范（Antigravity 深空黑曜石 + 四色极光）
_OBSIDIAN_TOP_RGB = (17, 19, 26)       # #11131A
_OBSIDIAN_BOTTOM_RGB = (24, 27, 38)    # #181B26
_OBSIDIAN_FILL_ALPHA = 232

_VIEWPORT_BG_RGBA = (10, 12, 18, 246)
_VIEWPORT_RING_RGBA = (255, 255, 255, 22)
_HEADER_DIVIDER_RGBA = (255, 255, 255, 20)

_PRISM_STOPS_RGB = [
    (66, 133, 244),   # #4285F4 Google 蓝
    (139, 92, 246),   # #8B5CF6 星云紫
    (245, 158, 11),   # #F59E0B 暖金琥珀
    (52, 168, 83),    # #34A853 翡翠绿
]
_PRISM_BORDER_ALPHA = 212
_PRISM_HALO_ALPHA = 54
_SHADOW_ALPHA = 92

_ONLINE_DOT_RGBA = (52, 168, 83, 248)        # #34A853
_ONLINE_DOT_GLOW_RGBA = (52, 168, 83, 72)
_TITLE_TEXT_RGBA = (248, 250, 252, 246)
_PLACEHOLDER_TEXT_RGBA = (156, 163, 175, 215)
_BADGE_FILL_RGBA = (66, 133, 244, 42)
_BADGE_BORDER_RGBA = (139, 92, 246, 128)
_BADGE_TEXT_RGBA = (219, 234, 254, 242)

# 极光蓝紫落点准星色板
_RETICLE_GLOW_RGBA = (66, 133, 244, 76)
_RETICLE_RING_RGBA = (139, 92, 246, 236)
_RETICLE_TICK_RGBA = (96, 165, 250, 224)
_RETICLE_CENTER_OUTLINE_RGBA = (66, 133, 244, 245)
_RETICLE_CENTER_RGBA = (255, 255, 255, 255)

# Win32 自定义消息与定时器 ID
WM_APP_PIP_UPDATE = WM_APP + 201
WM_APP_PIP_HIDE = WM_APP + 202
WM_APP_PIP_SUSPEND = WM_APP + 203
WM_APP_PIP_CLOSE = WM_APP + 204
_TIMER_ID_PIP_IDLE = 1
_CLASS_PIP = "AGYUsePiPWorkbenchWindow"


def _coerce_rect(rect_like: Rect | tuple[int, int, int, int]) -> Rect:
    """将 Rect 或 4 元组规范化为 Rect。"""
    if isinstance(rect_like, Rect):
        return rect_like
    if isinstance(rect_like, (tuple, list)) and len(rect_like) == 4:
        left, top, right, bottom = (int(v) for v in rect_like)
        return Rect(left=left, top=top, right=right, bottom=bottom)
    raise TypeError(f"Unsupported rect_like type: {type(rect_like)!r}")


def _truncate_text_to_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: Any,
    max_width_px: int,
) -> str:
    """按像素宽度安全截断字符串并自动添加省略号。"""
    raw = str(text or "")
    if not raw or max_width_px <= 0:
        return ""
    bbox = draw.textbbox((0, 0), raw, font=font)
    if (bbox[2] - bbox[0]) <= max_width_px:
        return raw

    ellipsis = "…"
    eb = draw.textbbox((0, 0), ellipsis, font=font)
    if (eb[2] - eb[0]) > max_width_px:
        return ""

    lo, hi = 0, len(raw)
    best = ellipsis
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = raw[:mid] + ellipsis
        cb = draw.textbbox((0, 0), cand, font=font)
        if (cb[2] - cb[0]) <= max_width_px:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def compute_pip_window_origin(
    work_rect: Rect | tuple[int, int, int, int],
    window_width: int,
    window_height: int,
    *,
    margin: int = DEFAULT_PIP_MARGIN,
    corner: CornerLiteral = "bottom_right",
    halo_pad: int = 0,
) -> tuple[int, int]:
    """计算画中画浮窗在目标工作区四角内侧留白 ``margin`` 的左上角物理像素坐标 ``(x, y)``。"""
    if corner not in _VALID_CORNERS:
        raise ValueError(f"Unsupported corner: {corner!r}")

    rect = _coerce_rect(work_rect)
    w = max(1, int(window_width))
    h = max(1, int(window_height))
    m = max(0, int(margin))
    pad = max(0, int(halo_pad))

    if corner.endswith("right"):
        x = rect.right - m + pad - w
    else:
        x = rect.left + m - pad

    if corner.startswith("bottom"):
        y = rect.bottom - m + pad - h
    else:
        y = rect.top + m - pad

    # 若工作区较小导致边界越界，向工作区内安全钳制
    if w <= rect.width + 2 * pad:
        x = max(rect.left - pad, min(x, rect.right + pad - w))
    else:
        x = rect.left + (rect.width - w) // 2

    if h <= rect.height + 2 * pad:
        y = max(rect.top - pad, min(y, rect.bottom + pad - h))
    else:
        y = rect.top + (rect.height - h) // 2

    return int(x), int(y)


# 兼容大小写别名
compute_pip_window_Origin = compute_pip_window_origin


def compute_pip_bounds(
    work_rect: Rect | tuple[int, int, int, int],
    card_width: int = DEFAULT_PIP_WIDTH,
    card_height: int = DEFAULT_PIP_HEIGHT,
    *,
    margin: int = DEFAULT_PIP_MARGIN,
    corner: CornerLiteral = "bottom_right",
    scale: float = 1.0,
    halo_pad: int = 0,
) -> tuple[int, int, int, int]:
    """计算经 DPI 缩放后的画中画浮窗完整矩形 ``(x, y, width, height)``。"""
    s = max(0.5, min(4.0, float(scale)))
    w = max(120, int(round(card_width * s)))
    h = max(90, int(round(card_height * s)))
    scaled_margin = int(round(margin * s))
    scaled_pad = int(round(halo_pad * s)) if halo_pad > 0 else 0
    x, y = compute_pip_window_origin(
        work_rect,
        w,
        h,
        margin=scaled_margin,
        corner=corner,
        halo_pad=scaled_pad,
    )
    return x, y, w, h


def build_pip_card_image(
    frame: Image.Image | None,
    *,
    title: str = DEFAULT_PIP_TITLE,
    action_status: str = "",
    last_point_norm: tuple[float, float] | None = None,
    card_width: int = DEFAULT_PIP_WIDTH,
    card_height: int = DEFAULT_PIP_HEIGHT,
    scale: float = 1.0,
) -> Image.Image:
    """渲染 Antigravity 深空黑曜石毛玻璃画中画（PiP）实时预览卡片 RGBA 图像（2x SSAA）。"""
    s = max(0.5, min(4.0, float(scale)))
    total_w = max(120, int(round(card_width * s)))
    total_h = max(90, int(round(card_height * s)))

    ss = 2
    w2 = total_w * ss
    h2 = total_h * ss

    halo_pad = max(4, int(round(6 * s)))
    x0 = halo_pad * ss
    y0 = halo_pad * ss
    x1 = (total_w - halo_pad) * ss - 1
    y1 = (total_h - halo_pad) * ss - 1
    card_w2 = max(32, x1 - x0 + 1)

    corner_r = max(6, int(round(12 * s))) * ss
    header_h = max(20, int(round(28 * s))) * ss

    # 1. 四色极光渐变底图 + 外围柔和暗影/微晕
    prism_seed = Image.new("RGB", (len(_PRISM_STOPS_RGB), 1))
    prism_seed.putdata(_PRISM_STOPS_RGB)
    prism_rgb = prism_seed.resize((w2, h2), Image.Resampling.BILINEAR)
    pr, pg, pb = prism_rgb.split()

    shadow_mask = Image.new("L", (w2, h2), 0)
    shadow_dy = max(1, round(2 * s * ss))
    ImageDraw.Draw(shadow_mask).rounded_rectangle(
        [x0, min(h2 - 2, y0 + shadow_dy), x1, min(h2 - 1, y1 + shadow_dy)],
        radius=corner_r,
        fill=_SHADOW_ALPHA,
    )
    shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(radius=max(2, round(3.2 * s * ss))))
    shadow_layer = Image.merge(
        "RGBA",
        (
            Image.new("L", (w2, h2), 4),
            Image.new("L", (w2, h2), 6),
            Image.new("L", (w2, h2), 12),
            shadow_mask,
        ),
    )

    halo_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(halo_mask).rounded_rectangle(
        [max(0, x0 - ss), max(0, y0 - ss), min(w2 - 1, x1 + ss), min(h2 - 1, y1 + ss)],
        radius=corner_r + ss,
        fill=_PRISM_HALO_ALPHA,
    )
    halo_mask = halo_mask.filter(ImageFilter.GaussianBlur(radius=max(2, round(3.5 * s * ss))))
    halo_layer = Image.merge("RGBA", (pr, pg, pb, halo_mask))
    canvas = Image.alpha_composite(shadow_layer, halo_layer)

    # 2. 深空黑曜石渐变圆角底板（Alpha ≈ 232）
    obs_seed = Image.new("RGB", (1, 2))
    obs_seed.putdata([_OBSIDIAN_TOP_RGB, _OBSIDIAN_BOTTOM_RGB])
    obs_rgb = obs_seed.resize((w2, h2), Image.Resampling.BILINEAR)
    or_, og, ob = obs_rgb.split()

    obs_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(obs_mask).rounded_rectangle(
        [x0, y0, x1, y1],
        radius=corner_r,
        fill=_OBSIDIAN_FILL_ALPHA,
    )
    obsidian_layer = Image.merge("RGBA", (or_, og, ob, obs_mask))
    canvas = Image.alpha_composite(canvas, obsidian_layer)

    # 3. 中央内容视口区（计算几何边界，优先绘制视口内容再叠加玻璃边框）
    pad_x = max(4, round(8 * s * ss))
    pad_top = max(2, round(4 * s * ss))
    pad_bottom = max(4, round(8 * s * ss))
    vp_x0 = x0 + pad_x
    vp_y0 = min(y1 - 8, y0 + header_h + pad_top)
    vp_x1 = max(vp_x0 + 8, x1 - pad_x)
    vp_y1 = max(vp_y0 + 8, y1 - pad_bottom)
    vp_w = vp_x1 - vp_x0 + 1
    vp_h = vp_y1 - vp_y0 + 1
    vp_r = max(3, round(7 * s * ss))

    vp_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    vp_draw = ImageDraw.Draw(vp_layer, "RGBA")
    vp_draw.rounded_rectangle(
        [vp_x0, vp_y0, vp_x1, vp_y1],
        radius=vp_r,
        fill=_VIEWPORT_BG_RGBA,
    )

    has_valid_frame = frame is not None and frame.width > 0 and frame.height > 0
    if has_valid_frame and frame is not None:
        ratio = min(vp_w / float(frame.width), vp_h / float(frame.height))
        draw_w = max(1, int(round(frame.width * ratio)))
        draw_h = max(1, int(round(frame.height * ratio)))
        img_x = vp_x0 + (vp_w - draw_w) // 2
        img_y = vp_y0 + (vp_h - draw_h) // 2

        scaled_frame = frame.convert("RGBA").resize((draw_w, draw_h), Image.Resampling.LANCZOS)
        frame_surface = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        frame_surface.paste(scaled_frame, (img_x, img_y))

        vp_clip_mask = Image.new("L", (w2, h2), 0)
        ImageDraw.Draw(vp_clip_mask).rounded_rectangle(
            [vp_x0, vp_y0, vp_x1, vp_y1],
            radius=vp_r,
            fill=255,
        )
        clipped_frame = Image.composite(
            frame_surface,
            Image.new("RGBA", (w2, h2), (0, 0, 0, 0)),
            vp_clip_mask,
        )
        vp_layer = Image.alpha_composite(vp_layer, clipped_frame)
        content_bounds = (img_x, img_y, draw_w, draw_h)
    else:
        placeholder_font = _load_ui_font(max(12, round(11.0 * s * ss)))
        placeholder_text = "等待后台画面…"
        pb_box = vp_draw.textbbox((0, 0), placeholder_text, font=placeholder_font)
        pw = pb_box[2] - pb_box[0]
        ph = pb_box[3] - pb_box[1]
        px_text = vp_x0 + (vp_w - pw) // 2 - pb_box[0]
        py_text = vp_y0 + (vp_h - ph) // 2 - pb_box[1]
        vp_draw.text(
            (px_text, py_text),
            placeholder_text,
            font=placeholder_font,
            fill=_PLACEHOLDER_TEXT_RGBA,
        )
        content_bounds = (vp_x0, vp_y0, vp_w, vp_h)

    # 视口微细内框线
    ImageDraw.Draw(vp_layer, "RGBA").rounded_rectangle(
        [vp_x0, vp_y0, vp_x1, vp_y1],
        radius=vp_r,
        outline=_VIEWPORT_RING_RGBA,
        width=max(1, round(1.0 * s * ss)),
    )
    canvas = Image.alpha_composite(canvas, vp_layer)

    # 4. 归一化落点准星（极光蓝紫准星圆环 + 中心高光点）
    if last_point_norm is not None:
        nx = max(0.0, min(1000.0, float(last_point_norm[0])))
        ny = max(0.0, min(1000.0, float(last_point_norm[1])))
        cx_box, cy_box, cw_box, ch_box = content_bounds
        px = cx_box + (nx / 1000.0) * max(1, cw_box - 1)
        py = cy_box + (ny / 1000.0) * max(1, ch_box - 1)

        reticle_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        r_draw = ImageDraw.Draw(reticle_layer, "RGBA")

        r_glow = max(6, round(11.0 * s * ss))
        r_ring = max(4, round(6.8 * s * ss))
        r_dot = max(2, round(2.3 * s * ss))
        ring_w = max(2, round(1.6 * s * ss))
        tick_len = max(3, round(3.5 * s * ss))

        r_draw.ellipse(
            [px - r_glow, py - r_glow, px + r_glow, py + r_glow],
            fill=_RETICLE_GLOW_RGBA,
        )
        r_draw.ellipse(
            [px - r_ring, py - r_ring, px + r_ring, py + r_ring],
            outline=_RETICLE_RING_RGBA,
            width=ring_w,
        )
        # 四向短十字准星刻度
        gap = r_ring - max(1, round(1.0 * s * ss))
        outer = r_ring + tick_len
        r_draw.line([(px - outer, py), (px - gap, py)], fill=_RETICLE_TICK_RGBA, width=ring_w)
        r_draw.line([(px + gap, py), (px + outer, py)], fill=_RETICLE_TICK_RGBA, width=ring_w)
        r_draw.line([(px, py - outer), (px, py - gap)], fill=_RETICLE_TICK_RGBA, width=ring_w)
        r_draw.line([(px, py + gap), (px, py + outer)], fill=_RETICLE_TICK_RGBA, width=ring_w)

        # 中心高光点
        r_draw.ellipse(
            [px - r_dot - ss, py - r_dot - ss, px + r_dot + ss, py + r_dot + ss],
            fill=_RETICLE_CENTER_OUTLINE_RGBA,
        )
        r_draw.ellipse(
            [px - r_dot, py - r_dot, px + r_dot, py + r_dot],
            fill=_RETICLE_CENTER_RGBA,
        )

        # 裁切在卡片主体内部，防止准星溢出圆角外框
        card_clip = Image.new("L", (w2, h2), 0)
        ImageDraw.Draw(card_clip).rounded_rectangle(
            [x0, y0, x1, y1],
            radius=corner_r,
            fill=255,
        )
        reticle_clipped = Image.composite(
            reticle_layer,
            Image.new("RGBA", (w2, h2), (0, 0, 0, 0)),
            card_clip,
        )
        canvas = Image.alpha_composite(canvas, reticle_clipped)

    # 5. 顶部 28px 状态头（在线圆点 + 标题 + 紧凑动作微标签）
    fg_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    fg_draw = ImageDraw.Draw(fg_layer, "RGBA")

    div_y = y0 + header_h
    fg_draw.line(
        [(x0 + pad_x, div_y), (x1 - pad_x, div_y)],
        fill=_HEADER_DIVIDER_RGBA,
        width=max(1, round(1.0 * s * ss)),
    )

    dot_cy = y0 + header_h // 2
    dot_cx = x0 + max(8, round(14 * s * ss))
    dot_r_glow = max(3, round(5.0 * s * ss))
    dot_r = max(2, round(3.2 * s * ss))
    fg_draw.ellipse(
        [dot_cx - dot_r_glow, dot_cy - dot_r_glow, dot_cx + dot_r_glow, dot_cy + dot_r_glow],
        fill=_ONLINE_DOT_GLOW_RGBA,
    )
    fg_draw.ellipse(
        [dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r],
        fill=_ONLINE_DOT_RGBA,
    )

    # 右侧动作微标签
    status_clean = str(action_status or "").strip()
    right_reserved_px = pad_x
    if status_clean:
        badge_font = _load_ui_font(max(11, round(10.0 * s * ss)))
        badge_pad_x = max(4, round(6 * s * ss))
        badge_pad_y = max(2, round(2.5 * s * ss))
        max_badge_text_w = max(24, int(card_w2 * 0.44) - badge_pad_x * 2)
        badge_label = _truncate_text_to_width(fg_draw, status_clean, badge_font, max_badge_text_w)
        if badge_label:
            bb = fg_draw.textbbox((0, 0), badge_label, font=badge_font)
            bt_w = bb[2] - bb[0]
            bt_h = bb[3] - bb[1]
            badge_w = bt_w + badge_pad_x * 2
            badge_h = min(header_h - round(6 * s * ss), bt_h + badge_pad_y * 2)
            bx1 = x1 - pad_x
            bx0 = bx1 - badge_w
            by0 = y0 + (header_h - badge_h) // 2
            by1 = by0 + badge_h
            fg_draw.rounded_rectangle(
                [bx0, by0, bx1, by1],
                radius=max(3, round(5 * s * ss)),
                fill=_BADGE_FILL_RGBA,
                outline=_BADGE_BORDER_RGBA,
                width=max(1, round(1.0 * s * ss)),
            )
            fg_draw.text(
                (bx0 + badge_pad_x - bb[0], by0 + (badge_h - bt_h) // 2 - bb[1]),
                badge_label,
                font=badge_font,
                fill=_BADGE_TEXT_RGBA,
            )
            right_reserved_px = (x1 - bx0) + max(4, round(6 * s * ss))

    # 标题文本（自动省略号截断）
    title_font = _load_ui_font(max(12, round(11.5 * s * ss)))
    title_x = dot_cx + dot_r + max(4, round(7 * s * ss))
    avail_title_w = max(16, (x1 - right_reserved_px) - title_x)
    title_text = _truncate_text_to_width(
        fg_draw,
        str(title or DEFAULT_PIP_TITLE),
        title_font,
        avail_title_w,
    )
    if title_text:
        tb = fg_draw.textbbox((0, 0), title_text, font=title_font)
        th = tb[3] - tb[1]
        fg_draw.text(
            (title_x - tb[0], y0 + (header_h - th) // 2 - tb[1]),
            title_text,
            font=title_font,
            fill=_TITLE_TEXT_RGBA,
        )

    canvas = Image.alpha_composite(canvas, fg_layer)

    # 6. 1.5px 四色极光渐变细描边
    stroke_w = max(2, round(1.5 * s * ss))
    border_mask = Image.new("L", (w2, h2), 0)
    ImageDraw.Draw(border_mask).rounded_rectangle(
        [x0, y0, x1, y1],
        radius=corner_r,
        outline=_PRISM_BORDER_ALPHA,
        width=stroke_w,
    )
    border_layer = Image.merge("RGBA", (pr, pg, pb, border_mask))
    canvas = Image.alpha_composite(canvas, border_layer)

    return canvas.resize((total_w, total_h), Image.Resampling.LANCZOS)


def _format_pip_title(process_name: str) -> str:
    clean = str(process_name or "").strip()
    if clean:
        return f"PiP · {clean}"
    return f"PiP · {DEFAULT_PIP_TITLE}"


# ---------------------------------------------------------------------------
# Windows 常驻无焦点分层覆盖层：DesktopPiPOverlay
# ---------------------------------------------------------------------------

_PIP_CLASS_LOCK = threading.Lock()
_PIP_CLASS_REGISTERED = False
_PIP_REGISTRY_LOCK = threading.Lock()
_PIP_HWND_TO_SESSION: dict[int, _PiPSession] = {}


class _PiPSession:
    """绑定到常驻 Win32 UI 线程与单个 PiP 窗口句柄的会话状态。"""

    def __init__(self, overlay: DesktopPiPOverlay, session_id: int) -> None:
        self.overlay = overlay
        self.session_id = session_id
        self.hwnd: int = 0
        self.shown: bool = False
        self.closed: bool = False
        self.last_pos: tuple[int, int] | None = None
        self.last_size: tuple[int, int] | None = None


def _hide_pip_session(api: _Win32API, session: _PiPSession) -> None:
    if session.hwnd:
        try:
            api.user32.KillTimer(session.hwnd, _TIMER_ID_PIP_IDLE)
        except Exception:
            pass
        try:
            api.user32.ShowWindow(session.hwnd, SW_HIDE)
        except Exception:
            pass
    session.shown = False


def _teardown_pip_session(api: _Win32API, session: _PiPSession) -> None:
    session.closed = True
    _hide_pip_session(api, session)
    if session.hwnd:
        try:
            if api.user32.IsWindow(session.hwnd):
                api.user32.DestroyWindow(session.hwnd)
        except Exception:
            pass
    try:
        api.user32.PostQuitMessage(0)
    except Exception:
        pass


def _sync_and_show_pip_session(api: _Win32API, session: _PiPSession) -> None:
    overlay = session.overlay
    with overlay._lock:
        should_show = bool(overlay._visible and not overlay._suspended and not overlay._closed)
        title = _format_pip_title(overlay._process_name)
        action_status = overlay._action_status
        last_point_norm = overlay._last_point_norm
        frame = overlay._frame.copy() if overlay._frame is not None else None
        corner = overlay._corner
        margin = overlay._margin
        card_w = overlay._card_width
        card_h = overlay._card_height
        remaining_idle = overlay._remaining_idle_sec_locked()
        target_work_rect = overlay._target_work_rect
        target_scale = overlay._target_scale
        if should_show and math.isfinite(remaining_idle) and remaining_idle <= 0.02:
            overlay._visible = False
            should_show = False

    if not should_show or not session.hwnd:
        if frame is not None:
            try:
                frame.close()
            except Exception:
                pass
        _hide_pip_session(api, session)
        overlay._capture_wakeup_event.set()
        return

    if target_work_rect is None:
        mon = get_primary_monitor()
        work_rect = mon.work_area
        scale = max(1.0, float(mon.dpi_x) / 96.0)
    else:
        work_rect = target_work_rect
        if target_scale is not None:
            scale = target_scale
        else:
            mon = get_primary_monitor()
            scale = max(1.0, float(mon.dpi_x) / 96.0)

    if work_rect.width <= 0 or work_rect.height <= 0:
        if frame is not None:
            try:
                frame.close()
            except Exception:
                pass
        return

    try:
        card_img = build_pip_card_image(
            frame,
            title=title,
            action_status=action_status,
            last_point_norm=last_point_norm,
            card_width=card_w,
            card_height=card_h,
            scale=scale,
        )
    finally:
        if frame is not None:
            try:
                frame.close()
            except Exception:
                pass

    x, y, w, h = compute_pip_bounds(
        work_rect,
        card_width=card_w,
        card_height=card_h,
        margin=margin,
        corner=corner,
        scale=scale,
    )
    if card_img.size != (w, h):
        w, h = card_img.size

    bgra = premultiply_rgba_to_bgra(card_img)
    try:
        card_img.close()
    except Exception:
        pass

    ok = _push_layered_bgra(
        api,
        session.hwnd,
        x,
        y,
        bgra,
        w,
        h,
        const_alpha=255,
        show=not session.shown,
    )
    if ok:
        session.last_pos = (x, y)
        session.last_size = (w, h)
        if not session.shown:
            api.user32.ShowWindow(session.hwnd, SW_SHOWNOACTIVATE)
            session.shown = True

    if math.isfinite(remaining_idle):
        idle_ms = max(50, int(remaining_idle * 1000))
        api.user32.SetTimer(session.hwnd, _TIMER_ID_PIP_IDLE, idle_ms, None)
    else:
        api.user32.KillTimer(session.hwnd, _TIMER_ID_PIP_IDLE)


def _pip_wndproc_impl(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    api = _get_api()
    if api is None:
        return 0
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1

    with _PIP_REGISTRY_LOCK:
        session = _PIP_HWND_TO_SESSION.get(int(hwnd) if hwnd else 0)

    if msg == WM_APP_PIP_UPDATE:
        if session is not None and not session.closed:
            try:
                _sync_and_show_pip_session(api, session)
            except Exception:
                pass
        return 0

    if msg == WM_APP_PIP_HIDE:
        if session is not None and not session.closed:
            try:
                _hide_pip_session(api, session)
            except Exception:
                pass
        return 0

    if msg == WM_APP_PIP_SUSPEND:
        if session is not None and not session.closed:
            try:
                _hide_pip_session(api, session)
            except Exception:
                pass
            session.overlay._suspend_ack_event.set()
        return 0

    if msg == WM_TIMER and wparam == _TIMER_ID_PIP_IDLE:
        if session is not None and not session.closed:
            overlay = session.overlay
            should_hide = False
            remaining = 0.0
            with overlay._lock:
                if not overlay._visible or overlay._suspended:
                    should_hide = True
                else:
                    remaining = overlay._remaining_idle_sec_locked()
                    if remaining <= 0.02:
                        overlay._visible = False
                        should_hide = True
            if should_hide:
                _hide_pip_session(api, session)
                overlay._capture_wakeup_event.set()
            elif math.isfinite(remaining):
                try:
                    api.user32.SetTimer(
                        hwnd,
                        _TIMER_ID_PIP_IDLE,
                        max(50, int(remaining * 1000)),
                        None,
                    )
                except Exception:
                    pass
        return 0

    if msg == WM_APP_PIP_CLOSE:
        if session is not None:
            _teardown_pip_session(api, session)
        else:
            api.user32.PostQuitMessage(0)
        return 0

    return int(api.user32.DefWindowProcW(hwnd, msg, wparam, lparam))


_PIP_WNDPROC_CB = WNDPROC(_pip_wndproc_impl)


def _ensure_pip_window_class(api: _Win32API) -> bool:
    global _PIP_CLASS_REGISTERED
    if _PIP_CLASS_REGISTERED:
        return True
    with _PIP_CLASS_LOCK:
        if _PIP_CLASS_REGISTERED:
            return True
        hinst = api.kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _PIP_WNDPROC_CB
        wc.hInstance = hinst
        wc.lpszClassName = _CLASS_PIP
        atom = api.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:
            return False
        _PIP_CLASS_REGISTERED = True
        return True


class DesktopPiPOverlay:
    """Windows 桌面后台工作台画中画（PiP）实时预览浮窗。

    采用常驻单 Win32 UI 线程 + 独立后台保鲜抓屏线程：
    - 非阻塞更新、鼠标点击完全穿透（``WS_EX_TRANSPARENT`` + ``HTTRANSPARENT``）、绝不抢占前台焦点（``WS_EX_NOACTIVATE``）；
    - 默认启用 ``WDA_EXCLUDEFROMCAPTURE`` 防截屏套娃，并提供 ``suspend_for_capture()`` / ``resume_after_capture()`` 兜底；
    - 活跃期内以低频（默认 2 FPS）后台抓取 ``hwnd`` 刷新，空闲超时或 ``hide()`` 后进入零轮询阻塞等待（0% CPU）。
    """

    def __init__(
        self,
        *,
        idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
        refresh_fps: float = DEFAULT_REFRESH_FPS,
        corner: CornerLiteral = "bottom_right",
        margin: int = DEFAULT_PIP_MARGIN,
        card_width: int = DEFAULT_PIP_WIDTH,
        card_height: int = DEFAULT_PIP_HEIGHT,
        exclude_from_capture: bool = True,
    ) -> None:
        if corner not in _VALID_CORNERS:
            raise ValueError(f"Unsupported corner: {corner!r}")
        self._default_idle_timeout_sec = max(0.0, float(idle_timeout_sec))
        self._active_idle_timeout_sec = self._default_idle_timeout_sec
        self._refresh_interval = (1.0 / max(0.2, float(refresh_fps))) if refresh_fps > 0 else 0.0
        self._corner: CornerLiteral = corner
        self._margin = max(0, int(margin))
        self._card_width = max(120, int(card_width))
        self._card_height = max(90, int(card_height))
        self._exclude_from_capture = bool(exclude_from_capture)

        self._lock = threading.RLock()
        self._hwnd_target: int = 0
        self._process_name: str = ""
        self._action_status: str = ""
        self._last_point_norm: tuple[float, float] | None = None
        self._frame: Image.Image | None = None
        self._frame_provided_explicitly: bool = False
        self._last_activity: float = 0.0

        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._session_id: int = 0

        self._pip_hwnd: int = 0
        self._ui_thread_id: int = 0
        self._ui_thread: threading.Thread | None = None
        self._capture_thread: threading.Thread | None = None
        self._ready_event: threading.Event | None = None
        self._suspend_ack_event = threading.Event()
        self._capture_wakeup_event = threading.Event()

        self._target_work_rect: Rect | None = None
        self._target_scale: float | None = None
        self._capture_excluded: bool = False

    def _remaining_idle_sec_locked(self) -> float:
        if self._active_idle_timeout_sec <= 0:
            return float("inf")
        return self._active_idle_timeout_sec - (time.monotonic() - self._last_activity)

    def is_visible(self) -> bool:
        """返回 PiP 预览窗当前是否处于逻辑显示状态。"""
        with self._lock:
            return bool(
                self._visible
                and not self._suspended
                and not self._closed
                and self._ui_thread is not None
                and self._ui_thread.is_alive()
            )

    def is_capture_excluded(self) -> bool:
        """返回 PiP 预览窗是否已成功启用 ``WDA_EXCLUDEFROMCAPTURE`` 截屏隐身。"""
        with self._lock:
            return bool(self._capture_excluded)

    def update_preview(
        self,
        hwnd: int = 0,
        *,
        process_name: str = "",
        action_status: str = "",
        last_point_norm: tuple[float, float] | None = None,
        frame: Image.Image | None = None,
        idle_timeout_sec: float | None = None,
        monitor: MonitorInfo | None = None,
        work_rect: Rect | tuple[int, int, int, int] | None = None,
    ) -> None:
        """非阻塞显示或更新后台窗口画中画预览（线程安全）。"""
        api = _get_api()
        if api is None:
            return

        resolved_rect: Rect | None = None
        resolved_scale: float | None = None
        if monitor is not None:
            resolved_rect = monitor.work_area
            resolved_scale = max(1.0, float(getattr(monitor, "dpi_x", 96)) / 96.0)
        elif work_rect is not None:
            resolved_rect = _coerce_rect(work_rect)

        frame_copy: Image.Image | None = None
        if frame is not None:
            frame_copy = frame.copy()

        pip_to_update = 0
        should_wake_capture = False
        target_hwnd = max(0, int(hwnd))

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            was_visible = self._visible
            prev_hwnd = self._hwnd_target

            self._hwnd_target = target_hwnd
            self._process_name = str(process_name or "")
            self._action_status = str(action_status or "")
            self._last_point_norm = (
                (float(last_point_norm[0]), float(last_point_norm[1]))
                if last_point_norm is not None
                else None
            )

            if frame_copy is not None:
                if self._frame is not None:
                    try:
                        self._frame.close()
                    except Exception:
                        pass
                self._frame = frame_copy
                self._frame_provided_explicitly = True
            elif target_hwnd != prev_hwnd:
                if self._frame is not None:
                    try:
                        self._frame.close()
                    except Exception:
                        pass
                self._frame = None
                self._frame_provided_explicitly = False
            else:
                self._frame_provided_explicitly = False

            if idle_timeout_sec is not None:
                self._active_idle_timeout_sec = max(0.0, float(idle_timeout_sec))
            else:
                self._active_idle_timeout_sec = self._default_idle_timeout_sec

            if resolved_rect is not None:
                self._target_work_rect = resolved_rect
                if resolved_scale is not None:
                    self._target_scale = resolved_scale

            self._last_activity = time.monotonic()
            self._visible = True
            if not was_visible:
                self._session_id += 1

            if self._ui_thread is not None and self._ui_thread.is_alive():
                pip_to_update = self._pip_hwnd
            else:
                if was_visible:
                    self._session_id += 1
                sid = self._session_id
                ready_event = threading.Event()
                self._ready_event = ready_event
                ui_t = threading.Thread(
                    target=self._ui_thread_main,
                    args=(sid, ready_event),
                    name=f"AGYUsePiPOverlayUI-{sid}",
                    daemon=True,
                )
                self._ui_thread = ui_t
                ui_t.start()

            if self._capture_thread is None or not self._capture_thread.is_alive():
                cap_t = threading.Thread(
                    target=self._capture_worker_main,
                    args=(self._session_id,),
                    name=f"AGYUsePiPCapture-{self._session_id}",
                    daemon=True,
                )
                self._capture_thread = cap_t
                cap_t.start()

            should_wake_capture = target_hwnd > 0 and frame_copy is None

        if pip_to_update:
            try:
                api.user32.PostMessageW(pip_to_update, WM_APP_PIP_UPDATE, 0, 0)
            except Exception:
                pass

        if should_wake_capture:
            self._capture_wakeup_event.set()

    def hide(self) -> None:
        """非阻塞隐藏 PiP 浮窗（``SW_HIDE`` 常驻复用，后台抓屏进入 0% CPU 等待）。"""
        api = _get_api()
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            pip_hwnd = self._pip_hwnd

        self._capture_wakeup_event.set()
        if api is not None and pip_hwnd:
            try:
                api.user32.PostMessageW(pip_hwnd, WM_APP_PIP_HIDE, 0, 0)
            except Exception:
                pass

    def release(self) -> None:
        """释放当前会话的预览显示（等同 ``hide()``，保留常驻线程复用）。"""
        self.hide()

    def suspend_for_capture(self, *, force: bool = False) -> None:
        """截屏前兜底隐藏：若未启用 ``WDA_EXCLUDEFROMCAPTURE``（或 ``force=True``）且当前可见，则临时隐藏。"""
        api = _get_api()
        with self._lock:
            if (self._capture_excluded and not force) or not self._visible or self._suspended:
                return
            self._suspended = True
            self._suspended_was_visible = True
            pip_hwnd = self._pip_hwnd

        self._capture_wakeup_event.set()
        if api is not None and pip_hwnd:
            self._suspend_ack_event.clear()
            try:
                if api.user32.PostMessageW(pip_hwnd, WM_APP_PIP_SUSPEND, 0, 0):
                    self._suspend_ack_event.wait(timeout=0.08)
            except Exception:
                pass

    def resume_after_capture(self) -> None:
        """截屏后恢复：若先前因兜底策略被临时隐藏，则恢复显示。"""
        api = _get_api()
        pip_hwnd = 0
        with self._lock:
            if not self._suspended:
                return
            restore = self._suspended_was_visible and self._visible and not self._closed
            self._suspended = False
            self._suspended_was_visible = False
            if restore:
                pip_hwnd = self._pip_hwnd

        self._capture_wakeup_event.set()
        if api is not None and pip_hwnd:
            try:
                api.user32.PostMessageW(pip_hwnd, WM_APP_PIP_UPDATE, 0, 0)
            except Exception:
                pass

    def close(self) -> None:
        """永久销毁 PiP 窗口并停止常驻 UI 线程与后台抓屏线程。"""
        api = _get_api()
        with self._lock:
            self._session_id += 1
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            pip_hwnd = self._pip_hwnd
            tid = self._ui_thread_id
            ui_thread = self._ui_thread
            cap_thread = self._capture_thread
            self._pip_hwnd = 0
            self._ui_thread_id = 0
            self._ui_thread = None
            self._capture_thread = None
            self._ready_event = None
            self._capture_excluded = False
            if self._frame is not None:
                try:
                    self._frame.close()
                except Exception:
                    pass
                self._frame = None

        self._capture_wakeup_event.set()

        if api is not None:
            try:
                posted = False
                if pip_hwnd:
                    posted = bool(api.user32.PostMessageW(pip_hwnd, WM_APP_PIP_CLOSE, 0, 0))
                if not posted and tid:
                    api.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass

        cur = threading.current_thread()
        if cap_thread is not None and cap_thread.is_alive() and cap_thread is not cur:
            cap_thread.join(timeout=1.5)
        if ui_thread is not None and ui_thread.is_alive() and ui_thread is not cur:
            ui_thread.join(timeout=1.5)

    def __enter__(self) -> DesktopPiPOverlay:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _capture_worker_main(self, start_session_id: int) -> None:
        """后台抓屏工作线程：活跃期低频抓图刷新，空闲/隐藏期无限阻塞等待（0% CPU）。"""
        del start_session_id
        api = _get_api()
        try:
            while True:
                self._capture_wakeup_event.clear()
                with self._lock:
                    if self._closed:
                        return
                    active = bool(self._visible and not self._suspended)
                    target_hwnd = self._hwnd_target
                    sid = self._session_id
                    explicit_frame = self._frame_provided_explicitly
                    self._frame_provided_explicitly = False
                    interval = self._refresh_interval

                if not active or target_hwnd <= 0:
                    self._capture_wakeup_event.wait()
                    continue

                # 若本次刚刚直接传入了显式 frame，则先跳过首轮抓图，等待一个保鲜间隔再抓取
                if explicit_frame:
                    if interval <= 0:
                        self._capture_wakeup_event.wait()
                    else:
                        self._capture_wakeup_event.wait(timeout=interval)
                    continue

                captured: Image.Image | None = None
                try:
                    captured = capture_window_image(target_hwnd)
                except Exception:
                    captured = None

                if captured is not None:
                    pip_hwnd = 0
                    accepted = False
                    with self._lock:
                        if (
                            not self._closed
                            and self._visible
                            and not self._suspended
                            and self._session_id == sid
                            and self._hwnd_target == target_hwnd
                        ):
                            if self._frame is not None:
                                try:
                                    self._frame.close()
                                except Exception:
                                    pass
                            self._frame = captured
                            pip_hwnd = self._pip_hwnd
                            accepted = True
                    if not accepted:
                        try:
                            captured.close()
                        except Exception:
                            pass
                    elif api is not None and pip_hwnd:
                        try:
                            api.user32.PostMessageW(pip_hwnd, WM_APP_PIP_UPDATE, 0, 0)
                        except Exception:
                            pass

                if interval <= 0:
                    self._capture_wakeup_event.wait()
                else:
                    self._capture_wakeup_event.wait(timeout=interval)
        finally:
            with self._lock:
                if self._capture_thread is threading.current_thread():
                    self._capture_thread = None

    def _ui_thread_main(self, session_id: int, ready_event: threading.Event) -> None:
        api = _get_api()
        if api is None:
            ready_event.set()
            return

        session: _PiPSession | None = None
        try:
            enable_dpi_awareness()
            if not _ensure_pip_window_class(api):
                return

            hinst = api.kernel32.GetModuleHandleW(None)
            session = _PiPSession(overlay=self, session_id=session_id)

            hwnd = api.user32.CreateWindowExW(
                HUD_EX_STYLE,
                _CLASS_PIP,
                "",
                WS_POPUP,
                0,
                0,
                self._card_width,
                self._card_height,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                return

            ihwnd = int(hwnd)
            session.hwnd = ihwnd
            with _PIP_REGISTRY_LOCK:
                _PIP_HWND_TO_SESSION[ihwnd] = session

            excluded = False
            if self._exclude_from_capture:
                excluded = _apply_capture_exclusion(api, ihwnd)

            with self._lock:
                if self._closed:
                    return
                self._pip_hwnd = ihwnd
                self._ui_thread_id = int(api.kernel32.GetCurrentThreadId())
                self._capture_excluded = excluded

            _sync_and_show_pip_session(api, session)
            ready_event.set()

            msg = _MSG()
            while api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                api.user32.TranslateMessage(ctypes.byref(msg))
                api.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if session is not None and session.hwnd:
                try:
                    api.user32.KillTimer(session.hwnd, _TIMER_ID_PIP_IDLE)
                except Exception:
                    pass
                try:
                    if api.user32.IsWindow(session.hwnd):
                        api.user32.DestroyWindow(session.hwnd)
                except Exception:
                    pass
                with _PIP_REGISTRY_LOCK:
                    _PIP_HWND_TO_SESSION.pop(session.hwnd, None)

            with self._lock:
                if self._ui_thread is threading.current_thread():
                    self._visible = False
                    self._pip_hwnd = 0
                    self._ui_thread_id = 0
                    self._ui_thread = None
                    self._ready_event = None
                    self._capture_excluded = False

            self._suspend_ack_event.set()
            ready_event.set()


# ---------------------------------------------------------------------------
# macOS 原生穿透覆盖层：MacOSPiPOverlay（非 macOS / 无 GUI 会话自动静默降级）
# ---------------------------------------------------------------------------


def _resolve_macos_work_rect(backend: Any, explicit_rect: Any = None) -> tuple[Rect, float]:
    """解析 macOS 主屏可见工作区（避开 Dock 与菜单栏，使用主屏原点翻转），回退标准 Rect。"""
    if explicit_rect is not None:
        return _coerce_rect(explicit_rect), 1.0
    if backend is not None:
        try:
            from .macos_overlay import _screen_height_for_flip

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
                full_frame = target_screen.frame()
                vis_frame = target_screen.visibleFrame()
                scale = 1.0
                if hasattr(target_screen, "backingScaleFactor"):
                    scale = max(1.0, float(target_screen.backingScaleFactor()))
                fallback_rect = Rect(
                    0,
                    0,
                    max(1, int(round(full_frame.size.width))),
                    max(1, int(round(full_frame.size.height))),
                )
                screen_h = _screen_height_for_flip(backend.appkit, fallback_rect)
                left = int(round(vis_frame.origin.x))
                w = max(1, int(round(vis_frame.size.width)))
                h = max(1, int(round(vis_frame.size.height)))
                # 将 Cocoa 左下角坐标转换为桌面左上角坐标系
                top = int(round(screen_h - (vis_frame.origin.y + vis_frame.size.height)))
                return Rect(left=left, top=top, right=left + w, bottom=top + h), scale
        except Exception:
            pass
    return Rect(left=0, top=25, right=1440, bottom=860), 1.0


class MacOSPiPOverlay:
    """macOS 原生透明无焦点画中画（PiP）预览浮窗（基于 AppKit ``NSWindow``）。

    在非 macOS 平台、缺少 PyObjC 或无 WindowServer GUI 会话时自动静默降级为无副作用空操作。
    """

    def __init__(
        self,
        *,
        idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
        refresh_fps: float = DEFAULT_REFRESH_FPS,
        corner: CornerLiteral = "bottom_right",
        margin: int = DEFAULT_PIP_MARGIN,
        card_width: int = DEFAULT_PIP_WIDTH,
        card_height: int = DEFAULT_PIP_HEIGHT,
        exclude_from_capture: bool = True,
        _backend: Any = None,
        _in_helper: bool = False,
    ) -> None:
        if corner not in _VALID_CORNERS:
            raise ValueError(f"Unsupported corner: {corner!r}")
        self._default_idle_timeout_sec = max(0.0, float(idle_timeout_sec))
        self._active_idle_timeout_sec = self._default_idle_timeout_sec
        self._refresh_fps = float(refresh_fps)
        self._corner: CornerLiteral = corner
        self._margin = max(0, int(margin))
        self._card_width = max(120, int(card_width))
        self._card_height = max(90, int(card_height))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._backend = _backend
        self._custom_backend = _backend is not None
        self._in_helper = bool(_in_helper)

        self._lock = threading.RLock()
        self._process_name: str = ""
        self._action_status: str = ""
        self._last_point_norm: tuple[float, float] | None = None
        self._frame: Image.Image | None = None
        self._target_work_rect: Rect | None = None
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False
        self._idle_timer: threading.Timer | None = None
        self._idle_deadline: float | None = None
        self._window: tuple[Any, Any] | None = None

    def _resolve_backend(self) -> Any:
        from .macos_overlay import _get_macos_backend

        if self._custom_backend:
            return self._backend
        return _get_macos_backend()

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

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self._active_idle_timeout_sec <= 0 or self._closed:
            return
        self._idle_deadline = time.monotonic() + self._active_idle_timeout_sec
        # Helper 模式下由主线程事件循环轮询 _idle_deadline，禁止跨线程 Timer 直调 NSWindow
        if self._in_helper:
            return
        timer = threading.Timer(self._active_idle_timeout_sec, self.hide)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def check_idle_timeout(self, now: float | None = None) -> bool:
        """在主线程检查空闲超时并自动隐藏 PiP 浮窗（用于 Helper 主循环安全调度）。"""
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

    def update_preview(
        self,
        hwnd: int = 0,
        *,
        process_name: str = "",
        action_status: str = "",
        last_point_norm: tuple[float, float] | None = None,
        frame: Image.Image | None = None,
        idle_timeout_sec: float | None = None,
        monitor: MonitorInfo | None = None,
        work_rect: Rect | tuple[int, int, int, int] | None = None,
    ) -> None:
        from .macos_overlay import (
            _dispatch_main,
            _encode_pil_png_b64,
            _get_hud_helper_client,
            _serialize_rect,
            _should_use_macos_helper,
        )

        resolved_rect: Rect | None = None
        if monitor is not None:
            resolved_rect = monitor.work_area
        elif work_rect is not None:
            resolved_rect = _coerce_rect(work_rect)

        captured_frame: Image.Image | None = None
        if frame is None and not isinstance(hwnd, bool) and isinstance(hwnd, int) and hwnd > 0:
            try:
                from . import macos_quartz

                captured_frame = macos_quartz.capture_window_quartz(hwnd)
            except Exception:
                captured_frame = None

        if frame is not None:
            frame_copy: Image.Image | None = frame.copy()
        elif captured_frame is not None:
            frame_copy = captured_frame
        else:
            frame_copy = None

        with self._lock:
            if self._closed:
                if frame_copy is not None:
                    frame_copy.close()
                return
            self._suspended = False
            self._suspended_was_visible = False
            self._process_name = str(process_name or "")
            self._action_status = str(action_status or "")
            self._last_point_norm = (
                (float(last_point_norm[0]), float(last_point_norm[1]))
                if last_point_norm is not None
                else None
            )
            if frame_copy is not None:
                if self._frame is not None:
                    try:
                        self._frame.close()
                    except Exception:
                        pass
                self._frame = frame_copy
            if resolved_rect is not None:
                self._target_work_rect = resolved_rect
            if idle_timeout_sec is not None:
                self._active_idle_timeout_sec = max(0.0, float(idle_timeout_sec))
            else:
                self._active_idle_timeout_sec = self._default_idle_timeout_sec

            self._visible = True
            self._arm_idle_timer_locked()

            snap_process = self._process_name
            snap_status = self._action_status
            snap_point = list(self._last_point_norm) if self._last_point_norm is not None else None
            snap_idle = self._active_idle_timeout_sec
            snap_rect = _serialize_rect(self._target_work_rect)

        backend = self._resolve_backend()
        if backend is None:
            if frame_copy is not None:
                with self._lock:
                    if self._frame is frame_copy:
                        self._frame = None
                try:
                    frame_copy.close()
                except Exception:
                    pass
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
            ipc_frame = frame_copy
            resized_ipc_frame: Image.Image | None = None
            if frame_copy is not None:
                max_dim = max(self._card_width * 2, 640)
                fw, fh = frame_copy.size
                if fw > max_dim or fh > max_dim:
                    ratio = min(max_dim / float(fw), max_dim / float(fh))
                    nw = max(1, int(round(fw * ratio)))
                    nh = max(1, int(round(fh * ratio)))
                    resized_ipc_frame = frame_copy.resize((nw, nh), Image.Resampling.LANCZOS)
                    ipc_frame = resized_ipc_frame
            try:
                frame_b64 = _encode_pil_png_b64(ipc_frame)
            finally:
                if resized_ipc_frame is not None:
                    try:
                        resized_ipc_frame.close()
                    except Exception:
                        pass
            # Helper 进程已收到独立图像副本，及时释放主进程冗余缓存
            if frame_copy is not None:
                with self._lock:
                    if self._frame is frame_copy:
                        self._frame = None
                try:
                    frame_copy.close()
                except Exception:
                    pass
            _get_hud_helper_client().send(
                {
                    "cmd": "pip_update",
                    "process_name": snap_process,
                    "action_status": snap_status,
                    "last_point_norm": snap_point,
                    "frame_b64": frame_b64,
                    "idle_timeout_sec": snap_idle,
                    "work_rect": snap_rect,
                    "corner": self._corner,
                    "margin": self._margin,
                    "card_width": self._card_width,
                    "card_height": self._card_height,
                    "exclude_from_capture": self._exclude_from_capture,
                }
            )
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def hide(self) -> None:
        from .macos_overlay import _dispatch_main, _get_hud_helper_client, _should_use_macos_helper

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
            _get_hud_helper_client().send_if_running({"cmd": "pip_hide"})
            return
        _dispatch_main(backend, self._ui_hide)

    def release(self) -> None:
        self.hide()

    def suspend_for_capture(self, *, force: bool = False) -> None:
        from .macos_overlay import _dispatch_main, _get_hud_helper_client, _should_use_macos_helper

        with self._lock:
            if (self._capture_excluded and not force) or not self._visible or self._suspended or self._closed:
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
            _get_hud_helper_client().send_if_running({"cmd": "pip_suspend", "force": bool(force)})
            return
        _dispatch_main(backend, self._ui_hide)

    def resume_after_capture(self) -> None:
        from .macos_overlay import _dispatch_main, _get_hud_helper_client, _should_use_macos_helper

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
            _get_hud_helper_client().send({"cmd": "pip_resume"})
            return
        _dispatch_main(backend, self._ui_sync_and_show, backend)

    def close(self) -> None:
        from .macos_overlay import _dispatch_main, _get_hud_helper_client, _should_use_macos_helper

        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            self._closed = True
            self._capture_excluded = False
            self._cancel_idle_timer_locked()
            if self._frame is not None:
                try:
                    self._frame.close()
                except Exception:
                    pass
                self._frame = None

        backend = self._resolve_backend()
        if backend is None:
            with self._lock:
                self._window = None
            return
        if _should_use_macos_helper(
            custom_backend=self._custom_backend,
            in_helper=self._in_helper,
            backend=backend,
        ):
            _get_hud_helper_client().send_if_running({"cmd": "pip_close"})
            return
        _dispatch_main(backend, self._ui_close)

    def __enter__(self) -> MacOSPiPOverlay:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ui_sync_and_show(self, backend: Any) -> None:
        import inspect

        from .macos_overlay import (
            _create_transparent_nswindow,
            _get_backing_scale,
            _pil_image_to_nsimage,
            _screen_height_for_flip,
            _to_cocoa_y,
        )

        with self._lock:
            if self._closed or not self._visible or self._suspended:
                self._ui_hide()
                return
            title = _format_pip_title(self._process_name)
            action_status = self._action_status
            last_point_norm = self._last_point_norm
            frame = self._frame.copy() if self._frame is not None else None
            explicit_rect = self._target_work_rect
            corner = self._corner
            margin = self._margin
            card_w = self._card_width
            card_h = self._card_height

        work_rect, _ = _resolve_macos_work_rect(backend, explicit_rect)
        backing_scale = _get_backing_scale(backend.appkit)
        screen_h = _screen_height_for_flip(backend.appkit, work_rect)
        # macOS NSWindow 几何尺寸严格保持 1x logical points，避免 Retina 2x 膨胀
        logical_scale = 1.0
        x, y, w, h = compute_pip_bounds(
            work_rect,
            card_width=card_w,
            card_height=card_h,
            margin=margin,
            corner=corner,
            scale=logical_scale,
        )

        supports_logical_size = False
        try:
            supports_logical_size = "logical_size" in inspect.signature(_pil_image_to_nsimage).parameters
        except Exception:
            supports_logical_size = False
        render_scale = backing_scale if supports_logical_size else logical_scale

        try:
            card_img = build_pip_card_image(
                frame,
                title=title,
                action_status=action_status,
                last_point_norm=last_point_norm,
                card_width=card_w,
                card_height=card_h,
                scale=render_scale,
            )
        finally:
            if frame is not None:
                try:
                    frame.close()
                except Exception:
                    pass

        if supports_logical_size:
            ns_img = _pil_image_to_nsimage(backend.appkit, card_img, logical_size=(w, h))
        else:
            ns_img = _pil_image_to_nsimage(backend.appkit, card_img)
        try:
            card_img.close()
        except Exception:
            pass
        if ns_img is None:
            return
        if hasattr(ns_img, "setSize_") and hasattr(backend.appkit, "NSMakeSize"):
            try:
                ns_img.setSize_(backend.appkit.NSMakeSize(float(w), float(h)))
            except Exception:
                pass

        cocoa_y = _to_cocoa_y(y, h, screen_h)
        with self._lock:
            if self._closed:
                return
            pair = self._window
            if pair is None:
                win, img_view, excluded = _create_transparent_nswindow(backend.appkit, x, cocoa_y, w, h)
                if not self._exclude_from_capture and hasattr(win, "setSharingType_"):
                    try:
                        sharing_ro = getattr(backend.appkit, "NSWindowSharingReadOnly", 1)
                        win.setSharingType_(sharing_ro)
                        excluded = False
                    except Exception:
                        pass
                self._window = (win, img_view)
                self._capture_excluded = bool(excluded and self._exclude_from_capture)
            else:
                win, img_view = pair

        try:
            win.setFrame_display_(backend.appkit.NSMakeRect(float(x), float(cocoa_y), float(w), float(h)), False)
            img_view.setFrame_(backend.appkit.NSMakeRect(0.0, 0.0, float(w), float(h)))
            if hasattr(img_view, "setImageScaling_"):
                try:
                    img_view.setImageScaling_(getattr(backend.appkit, "NSImageScaleProportionallyUpOrDown", 3))
                except Exception:
                    pass
            img_view.setImage_(ns_img)
            win.orderFrontRegardless()
        except Exception:
            pass

    def _ui_hide(self) -> None:
        with self._lock:
            pair = self._window
        if pair is not None:
            try:
                pair[0].orderOut_(None)
            except Exception:
                pass

    def _ui_close(self) -> None:
        with self._lock:
            pair = self._window
            self._window = None
        if pair is not None:
            try:
                pair[0].orderOut_(None)
                pair[0].close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 通用无操作回退实现与跨平台工厂函数
# ---------------------------------------------------------------------------


class _NoopPiPOverlay:
    """非 Windows/macOS 平台下的安全无副作用 PiP 覆盖层回退实现。"""

    def __init__(
        self,
        *,
        idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
        refresh_fps: float = DEFAULT_REFRESH_FPS,
        corner: CornerLiteral = "bottom_right",
        margin: int = DEFAULT_PIP_MARGIN,
        card_width: int = DEFAULT_PIP_WIDTH,
        card_height: int = DEFAULT_PIP_HEIGHT,
        exclude_from_capture: bool = True,
    ) -> None:
        if corner not in _VALID_CORNERS:
            raise ValueError(f"Unsupported corner: {corner!r}")
        self._idle_timeout_sec = max(0.0, float(idle_timeout_sec))
        self._refresh_fps = float(refresh_fps)
        self._corner = corner
        self._margin = max(0, int(margin))
        self._card_width = max(120, int(card_width))
        self._card_height = max(90, int(card_height))
        self._exclude_from_capture = bool(exclude_from_capture)
        self._visible = False
        self._suspended = False
        self._closed = False

    def is_visible(self) -> bool:
        return False

    def is_capture_excluded(self) -> bool:
        return False

    def update_preview(
        self,
        hwnd: int = 0,
        *,
        process_name: str = "",
        action_status: str = "",
        last_point_norm: tuple[float, float] | None = None,
        frame: Image.Image | None = None,
        idle_timeout_sec: float | None = None,
        monitor: MonitorInfo | None = None,
        work_rect: Rect | tuple[int, int, int, int] | None = None,
    ) -> None:
        del hwnd, process_name, action_status, last_point_norm, frame, idle_timeout_sec, monitor, work_rect

    def hide(self) -> None:
        self._visible = False
        self._suspended = False

    def release(self) -> None:
        self.hide()

    def suspend_for_capture(self, *, force: bool = False) -> None:
        del force

    def resume_after_capture(self) -> None:
        pass

    def close(self) -> None:
        self._visible = False
        self._suspended = False
        self._closed = True

    def __enter__(self) -> _NoopPiPOverlay:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


def create_platform_pip_overlay(
    *,
    idle_timeout_sec: float = DEFAULT_IDLE_TIMEOUT_SEC,
    refresh_fps: float = DEFAULT_REFRESH_FPS,
    corner: CornerLiteral = "bottom_right",
    margin: int = DEFAULT_PIP_MARGIN,
    card_width: int = DEFAULT_PIP_WIDTH,
    card_height: int = DEFAULT_PIP_HEIGHT,
    exclude_from_capture: bool = True,
) -> DesktopPiPOverlay | MacOSPiPOverlay | _NoopPiPOverlay:
    """按当前运行平台创建后台工作台画中画（PiP）实时预览浮窗实例。"""
    kwargs: dict[str, Any] = {
        "idle_timeout_sec": idle_timeout_sec,
        "refresh_fps": refresh_fps,
        "corner": corner,
        "margin": margin,
        "card_width": card_width,
        "card_height": card_height,
        "exclude_from_capture": exclude_from_capture,
    }
    if sys.platform == "win32":
        return DesktopPiPOverlay(**kwargs)
    if sys.platform == "darwin":
        return MacOSPiPOverlay(**kwargs)
    return _NoopPiPOverlay(**kwargs)


__all__ = [
    "CornerLiteral",
    "DEFAULT_IDLE_TIMEOUT_SEC",
    "DEFAULT_PIP_HEIGHT",
    "DEFAULT_PIP_MARGIN",
    "DEFAULT_PIP_TITLE",
    "DEFAULT_PIP_WIDTH",
    "DEFAULT_REFRESH_FPS",
    "DesktopPiPOverlay",
    "MacOSPiPOverlay",
    "_NoopPiPOverlay",
    "build_pip_card_image",
    "compute_pip_bounds",
    "compute_pip_window_Origin",
    "compute_pip_window_origin",
    "create_platform_pip_overlay",
]
