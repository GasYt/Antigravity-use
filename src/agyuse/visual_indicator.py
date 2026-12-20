"""AGYUse 实时跟随虚拟小鼠标指针 + 动作微标签（AgentCursorOverlay）。

特性：
- 常驻单 Win32 UI 线程 + 空闲淡出后 `SW_HIDE` 隐藏复用，消除窗口重建延迟与销毁竞态，零阻塞执行器主路径；
- 原生刷新率 VSync 动画驱动：静止/隐藏态阻塞 `GetMessageW`（0% CPU），动画态采用 `PeekMessageW` + `DwmFlush()`
  （不可用时按 `monitor.refresh_hz` 精准帧间隔回退 + `timeBeginPeriod(1)`），全程由 `time.perf_counter()` 驱动；
- Antigravity 深空蓝紫渐变实心指针 + 白色高光细描边，固定最大波纹画布原点消除脉冲跳变；
- 差异化动作波纹（左键蓝紫单环 / 右键琥珀紫环 / 双击双环 / 中键青紫环 / 长按进度弧）+ 超长标签自动省略号截断；
- Premultiplied BGRA 字节流缓存 + 纯位移零 GDI 更新 + 淡出纯 Alpha 更新；
- 多显示器混合 DPI 动态适配 + 4 象限智能边缘翻转（支持负坐标虚拟桌面）；
- 校验 `WDA_EXCLUDEFROMCAPTURE` 返回值并提供截屏防污染兜底 `suspend_for_capture()` / `resume_after_capture()`。
"""

from __future__ import annotations

import atexit
import ctypes
import functools
import math
import threading
import time
from typing import Callable

from PIL import Image, ImageDraw, ImageFilter

from . import dpi as _dpi
from .dpi import MonitorInfo, Rect, enable_dpi_awareness, get_primary_monitor
from .overlay_hud import (
    _MSG,
    _WNDCLASSEXW,
    HTTRANSPARENT,
    HUD_EX_STYLE,
    MA_NOACTIVATE,
    PM_REMOVE,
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
    _move_layered_window,
    _push_layered_bgra,
    _push_layered_image,
    _set_layered_alpha,
    premultiply_rgba_to_bgra,
)

DEFAULT_HALO_RADIUS = 26
DEFAULT_HALO_DURATION_MS = 240
DEFAULT_CURSOR_IDLE_SEC = 2.0
DEFAULT_CURSOR_IDLE_MS = 2000

_FADE_OUT_DURATION_SEC = 0.15
_GLIDE_MIN_SEC = 0.11
_GLIDE_MAX_SEC = 0.20

_CLICK_LIKE_KINDS: frozenset[str] = frozenset(
    {"click", "double_click", "right_click", "middle_click", "long_press"}
)

_RIPPLE_DURATIONS_SEC: dict[str, float] = {
    "click": 0.20,
    "right_click": 0.21,
    "double_click": 0.24,
    "middle_click": 0.20,
    "long_press": 0.24,
    "drag": 0.18,
}

# 径向微光配色（向后兼容 build_cursor_halo_image）
_CORE_RGB = (238, 244, 255)    # 中心极柔亮白微光
_MID_RGB = (108, 128, 246)     # Antigravity 蓝紫过渡
_OUTER_RGB = (212, 162, 198)   # 外缘极淡暖金紫柔雾
_CORE_MAX_ALPHA = 158

# Antigravity 深空蓝紫渐变实心指针 + 白色高光细描边配色
_PTR_GRAD_TOP_RGB = (66, 133, 244)     # Google/Antigravity 亮蓝 #4285F4
_PTR_GRAD_MID_RGB = (99, 102, 241)     # 深空靛蓝 #6366F1
_PTR_GRAD_BOT_RGB = (139, 92, 246)     # 星云紫 #8B5CF6
_PTR_FILL_ALPHA = 248
_PTR_HIGHLIGHT_RGBA = (255, 255, 255, 245)
_PTR_SHADOW_RGBA = (10, 12, 22, 120)

# 右下/四象限动作微标签配色（呼应 Antigravity 深空黑曜石 + 四色极光）
_BADGE_BG_RGBA = (17, 19, 26, 224)
_BADGE_TEXT_RGBA = (248, 250, 252, 248)
_BADGE_PRISM_STOPS = [
    (66, 133, 244),   # #4285F4 蓝
    (139, 92, 246),   # #8B5CF6 紫
    (245, 158, 11),   # #F59E0B 暖金
    (52, 168, 83),    # #34A853 翠绿
]

_CLASS_AGENT_CURSOR = "AGYUseAgentCursorWindow"
_WM_APP_CURSOR_UPDATE = WM_APP + 201
_WM_APP_CURSOR_CLOSE = WM_APP + 202
_WM_APP_CURSOR_HIDE = WM_APP + 203
_WM_APP_CURSOR_SUSPEND = WM_APP + 204
_TIMER_ID_CURSOR_IDLE = 2


def _lerp_rgb(
    c1: tuple[int, int, int], c2: tuple[int, int, int], t: float
) -> tuple[int, int, int]:
    u = max(0.0, min(1.0, t))
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * u)),
        int(round(c1[1] + (c2[1] - c1[1]) * u)),
        int(round(c1[2] + (c2[2] - c1[2]) * u)),
    )


def _resolve_monitor_for_point(px: int, py: int) -> MonitorInfo:
    """按物理坐标查询所在显示器（兼容 dpi.py 同步升级前后版本）。"""
    fn = getattr(_dpi, "get_monitor_for_point", None)
    if callable(fn):
        try:
            mon = fn(int(px), int(py))
            if mon is not None:
                return mon
        except Exception:
            pass
    return get_primary_monitor()


def compute_badge_quadrant(
    px: int,
    py: int,
    monitor_rect: Rect,
    scale: float = 1.0,
    badge_w: int = 160,
    badge_h: int = 24,
) -> str:
    """根据 (px, py) 与所在显示器边界计算微标签 4 象限翻转方向（br/bl/tr/tl）。"""
    s = max(1.0, float(scale))
    need_r = round(14 * s) + int(badge_w) + round(8 * s)
    need_b = round(14 * s) + int(badge_h) + round(8 * s)
    need_l = round(8 * s) + int(badge_w) + round(8 * s)
    need_t = round(8 * s) + int(badge_h) + round(8 * s)

    flip_x = (px + need_r > monitor_rect.right) and (px - need_l >= monitor_rect.left)
    flip_y = (py + need_b > monitor_rect.bottom) and (py - need_t >= monitor_rect.top)
    return ("t" if flip_y else "b") + ("l" if flip_x else "r")


@functools.lru_cache(maxsize=16)
def _build_cursor_halo_cached(radius: int, max_alpha: int = _CORE_MAX_ALPHA) -> Image.Image:
    r_px = max(10, min(96, int(radius)))
    size = r_px * 2
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    inv_r = 1.0 / (size / 2.0)

    pixels: list[tuple[int, int, int, int]] = []
    for y in range(size):
        dy = y - cy
        for x in range(size):
            dx = x - cx
            dist = math.hypot(dx, dy) * inv_r
            if dist >= 1.0:
                pixels.append((0, 0, 0, 0))
                continue
            alpha = int(round(max_alpha * math.exp(-3.6 * dist * dist) * (1.0 - dist)))
            if alpha <= 0:
                pixels.append((0, 0, 0, 0))
                continue
            if dist <= 0.45:
                r, g, b = _lerp_rgb(_CORE_RGB, _MID_RGB, dist / 0.45)
            else:
                r, g, b = _lerp_rgb(_MID_RGB, _OUTER_RGB, (dist - 0.45) / 0.55)
            pixels.append((r, g, b, alpha))

    img = Image.new("RGBA", (size, size))
    img.putdata(pixels)
    return img


def build_cursor_halo_image(radius: int = DEFAULT_HALO_RADIUS) -> Image.Image:
    """生成以光标为中心的极淡 Antigravity 蓝紫金径向柔光点 RGBA 纹理。"""
    return _build_cursor_halo_cached(max(12, min(96, int(radius)))).copy()


def _truncate_badge_text(
    label: str,
    font,
    probe: ImageDraw.ImageDraw,
    max_text_w_2x: int,
) -> tuple[str, tuple[int, int, int, int]]:
    """超长动作微标签按可用宽度自动截断并追加省略号 `…`。"""
    bbox = probe.textbbox((0, 0), label, font=font)
    if (bbox[2] - bbox[0]) <= max_text_w_2x or len(label) <= 2:
        return label, bbox
    trimmed = label
    while len(trimmed) > 2:
        trimmed = trimmed[:-1]
        cand = trimmed.rstrip() + "…"
        cb = probe.textbbox((0, 0), cand, font=font)
        if (cb[2] - cb[0]) <= max_text_w_2x:
            return cand, cb
    cand = label[:1] + "…"
    return cand, probe.textbbox((0, 0), cand, font=font)


# 收敛 RGBA 底图缓存上限至 32，避免动态输入预览文案累积大量双份大内存纹理（波纹帧仍可零重复渲染）
@functools.lru_cache(maxsize=32)
def _build_agent_cursor_cached(
    action_label: str,
    scale_key: int,
    pulse: bool,
    quadrant: str = "br",
) -> tuple[Image.Image, tuple[int, int]]:
    """构建 2x 超采样抗锯齿虚拟小鼠标 + 四象限动作微标签 RGBA 纹理（固定最大波纹半径原点）。"""
    s = max(1.0, scale_key / 100.0)
    ss = 2
    label = action_label.strip()
    q = quadrant if quadrant in ("br", "bl", "tr", "tl") else "br"

    # 固定最大波纹半径，消除 pulse/ripple 切换时窗口尺寸与热点跳变
    max_ripple_r = round(26 * s)
    halo_r = round((20 if pulse else 15) * s)
    halo_alpha = 152 if pulse else 96

    ptr_w = round(14 * s)
    ptr_h = round(20 * s)

    # 测量微标签尺寸并支持超长自动省略号截断
    badge_w = 0
    badge_h = 0
    font = None
    display_label = label
    text_bbox = (0, 0, 0, 0)
    if label:
        badge_h = max(19, round(21 * s))
        font = _load_ui_font(round(10.5 * s * ss))
        probe = ImageDraw.Draw(Image.new("RGBA", (16, 16), (0, 0, 0, 0)))
        pad_x = round(8 * s)
        max_badge_w = round(160 * s)
        max_text_w_1x = max(24, max_badge_w - pad_x * 2 - 2)
        display_label, text_bbox = _truncate_badge_text(label, font, probe, max_text_w_1x * ss)
        text_w_1x = math.ceil(max(0, text_bbox[2] - text_bbox[0]) / ss)
        badge_w = min(max_badge_w, max(round(34 * s), pad_x * 2 + text_w_1x + 2))

    margin = round(6 * s)
    # 计算四象限中 tip 相对画布的原点与徽章左上角坐标
    off_x_r = round(14 * s)
    off_y_b = round(14 * s)
    off_x_l = round(8 * s)
    off_y_t = round(8 * s)

    if label and "l" in q:
        tip_x = max(max_ripple_r, badge_w + off_x_l + margin)
    else:
        tip_x = max_ripple_r

    if label and "t" in q:
        tip_y = max(max_ripple_r, badge_h + off_y_t + margin)
    else:
        tip_y = max_ripple_r

    badge_x = (tip_x - off_x_l - badge_w) if ("l" in q) else (tip_x + off_x_r)
    badge_y = (tip_y - off_y_t - badge_h) if ("t" in q) else (tip_y + off_y_b)

    right_extent = max(tip_x + max_ripple_r, tip_x + ptr_w + margin)
    bottom_extent = max(tip_y + max_ripple_r, tip_y + ptr_h + margin)
    if label:
        right_extent = max(right_extent, badge_x + badge_w + margin)
        bottom_extent = max(bottom_extent, badge_y + badge_h + margin)

    total_w = max(16, int(right_extent))
    total_h = max(16, int(bottom_extent))
    w2 = total_w * ss
    h2 = total_h * ss
    canvas = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))

    # 层 1：指针尖端柔和蓝紫微光晕
    halo_2x = _build_cursor_halo_cached(halo_r * ss, halo_alpha)
    canvas.alpha_composite(
        halo_2x, (tip_x * ss - halo_2x.width // 2, tip_y * ss - halo_2x.height // 2)
    )

    # 层 2：深空黑曜石动作微标签（若 label 非空）
    if label and font is not None:
        bx0 = badge_x * ss
        by0 = badge_y * ss
        bx1 = (badge_x + badge_w) * ss - 1
        by1 = (badge_y + badge_h) * ss - 1
        br2 = round(7 * s * ss)

        bshadow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ImageDraw.Draw(bshadow, "RGBA").rounded_rectangle(
            [bx0, by0 + ss, bx1, by1 + ss], radius=br2, fill=(8, 10, 18, 98)
        )
        bshadow = bshadow.filter(ImageFilter.GaussianBlur(radius=round(2.0 * s * ss)))
        canvas = Image.alpha_composite(canvas, bshadow)

        bfill = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        ImageDraw.Draw(bfill, "RGBA").rounded_rectangle(
            [bx0, by0, bx1, by1], radius=br2, fill=_BADGE_BG_RGBA
        )
        canvas = Image.alpha_composite(canvas, bfill)

        bw2 = max(1, bx1 - bx0 + 1)
        bh2 = max(1, by1 - by0 + 1)
        prism_seed = Image.new("RGB", (len(_BADGE_PRISM_STOPS), 1))
        prism_seed.putdata(_BADGE_PRISM_STOPS)
        prism_rgb = prism_seed.resize((bw2, bh2), Image.Resampling.BILINEAR)
        pr, pg, pb = prism_rgb.split()
        bmask = Image.new("L", (bw2, bh2), 0)
        ImageDraw.Draw(bmask).rounded_rectangle(
            [0, 0, bw2 - 1, bh2 - 1],
            radius=br2,
            outline=196,
            width=max(2, round(1.1 * s * ss)),
        )
        border_patch = Image.merge("RGBA", (pr, pg, pb, bmask))
        canvas.alpha_composite(border_patch, (bx0, by0))

        btext = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
        tdraw = ImageDraw.Draw(btext, "RGBA")
        tw2 = text_bbox[2] - text_bbox[0]
        th2 = text_bbox[3] - text_bbox[1]
        tx = bx0 + (bw2 - tw2) // 2 - text_bbox[0]
        ty = by0 + (bh2 - th2) // 2 - text_bbox[1]
        tdraw.text((tx, ty), display_label, font=font, fill=_BADGE_TEXT_RGBA)
        canvas = Image.alpha_composite(canvas, btext)

    # 层 3：Antigravity 深空蓝紫渐变实心指针 + 白色高光细描边（尖端严格对齐 (tip_x, tip_y)）
    rel_pts = [
        (0.0, 0.0),
        (0.0, 16.8),
        (3.9, 13.1),
        (6.8, 18.8),
        (9.1, 17.7),
        (6.2, 12.1),
        (11.9, 12.1),
    ]
    pts_2x = [
        (round((tip_x + dx * s) * ss), round((tip_y + dy * s) * ss))
        for dx, dy in rel_pts
    ]

    # 指针柔和暗影
    pshadow = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    sh_pts = [(x + round(1.1 * s * ss), y + round(1.6 * s * ss)) for x, y in pts_2x]
    ImageDraw.Draw(pshadow, "RGBA").polygon(sh_pts, fill=_PTR_SHADOW_RGBA)
    pshadow = pshadow.filter(ImageFilter.GaussianBlur(radius=round(1.7 * s * ss)))
    canvas = Image.alpha_composite(canvas, pshadow)

    # 蓝紫渐变实心填充
    min_x = max(0, min(p[0] for p in pts_2x) - 2)
    min_y = max(0, min(p[1] for p in pts_2x) - 2)
    max_x = min(w2 - 1, max(p[0] for p in pts_2x) + 2)
    max_y = min(h2 - 1, max(p[1] for p in pts_2x) + 2)
    pw2 = max(1, max_x - min_x + 1)
    ph2 = max(1, max_y - min_y + 1)

    grad_seed = Image.new("RGB", (1, 3))
    grad_seed.putdata([_PTR_GRAD_TOP_RGB, _PTR_GRAD_MID_RGB, _PTR_GRAD_BOT_RGB])
    grad_rgb = grad_seed.resize((pw2, ph2), Image.Resampling.BILINEAR)
    gr, gg, gb = grad_rgb.split()

    pmask = Image.new("L", (pw2, ph2), 0)
    local_pts = [(x - min_x, y - min_y) for x, y in pts_2x]
    ImageDraw.Draw(pmask).polygon(local_pts, fill=_PTR_FILL_ALPHA)
    ptr_fill = Image.merge("RGBA", (gr, gg, gb, pmask))
    canvas.alpha_composite(ptr_fill, (min_x, min_y))

    # 白色高光细描边（与系统白色光标形成鲜明辨识层次）
    stroke_layer = Image.new("RGBA", (w2, h2), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(stroke_layer, "RGBA")
    stroke_w = max(2, round(1.35 * s * ss))
    sdraw.line(pts_2x + [pts_2x[0]], fill=_PTR_HIGHLIGHT_RGBA, width=stroke_w, joint="curve")
    canvas = Image.alpha_composite(canvas, stroke_layer)

    out = canvas.resize((total_w, total_h), Image.Resampling.LANCZOS)
    return out, (tip_x, tip_y)


# 收敛预乘 BGRA 字节流缓存上限至 48，保障常见状态零重复预乘的同时大幅压低峰值纹理内存占用
@functools.lru_cache(maxsize=48)
def _build_agent_cursor_bgra_cached(
    action_label: str,
    scale_key: int,
    pulse: bool,
    quadrant: str = "br",
) -> tuple[bytes, int, int, int, int]:
    """缓存预乘后的 BGRA 字节流与热点坐标，避免每次移动重复 premultiply。"""
    img, (tip_x, tip_y) = _build_agent_cursor_cached(action_label, scale_key, pulse, quadrant)
    bgra = premultiply_rgba_to_bgra(img)
    return bgra, img.width, img.height, tip_x, tip_y


def build_agent_cursor_image(
    action_label: str = "",
    *,
    scale: float = 1.0,
    pulse: bool = False,
    quadrant: str = "br",
) -> tuple[Image.Image, tuple[int, int]]:
    """生成 AGYUse 虚拟小鼠标指针与动作微标签 RGBA 纹理，返回 (image, (tip_x, tip_y))。"""
    scale_key = max(100, min(300, int(round(max(1.0, float(scale)) * 100))))
    q = quadrant if quadrant in ("br", "bl", "tr", "tl") else "br"
    img, hotspot = _build_agent_cursor_cached(
        str(action_label or "").strip(), scale_key, bool(pulse), q
    )
    return img.copy(), hotspot


def _composite_ripple_frame(
    base_img: Image.Image,
    tip_x: int,
    tip_y: int,
    scale: float,
    action_kind: str,
    progress: float,
) -> Image.Image:
    """按 action_kind 与进度 progress∈[0,1] 在指针尖端叠加差异化点击波纹（2x 局部超采样）。"""
    p = max(0.0, min(1.0, float(progress)))
    s = max(1.0, float(scale))
    max_r = round(24 * s)
    patch_half = max_r + round(4 * s)
    patch_size = patch_half * 2
    ss = 2
    ps2 = patch_size * ss
    c2 = patch_half * ss

    patch = Image.new("RGBA", (ps2, ps2), (0, 0, 0, 0))
    draw = ImageDraw.Draw(patch, "RGBA")

    def _draw_ring(u: float, color_a: tuple[int, int, int], color_b: tuple[int, int, int]) -> None:
        if u <= 0.0 or u >= 1.0:
            return
        ease = 1.0 - (1.0 - u) ** 3
        r = max(2.0, (4.0 + (max_r - 4.0) * ease) * ss)
        alpha = int(round(215 * (1.0 - u) ** 1.35))
        if alpha <= 2:
            return
        rgb = _lerp_rgb(color_a, color_b, u)
        width = max(2, int(round((2.4 - 1.2 * u) * s * ss)))
        draw.ellipse([c2 - r, c2 - r, c2 + r, c2 + r], outline=(*rgb, alpha), width=width)

    kind = (action_kind or "click").strip().lower()
    if kind == "right_click":
        _draw_ring(p, (245, 158, 11), (168, 85, 247))  # 琥珀 -> 紫
    elif kind == "double_click":
        _draw_ring(min(1.0, p * 1.25), (66, 133, 244), (139, 92, 246))
        if p > 0.24:
            _draw_ring((p - 0.24) / 0.76, (99, 102, 241), (236, 72, 153))
    elif kind == "middle_click":
        _draw_ring(p, (52, 168, 83), (99, 102, 241))  # 翠青 -> 靛紫
    elif kind == "long_press":
        r = round(16 * s * ss)
        end_deg = -90.0 + 360.0 * min(1.0, p * 1.1)
        alpha = int(round(225 * (1.0 - 0.45 * p)))
        rgb = _lerp_rgb((66, 133, 244), (245, 158, 11), p)
        width = max(3, int(round(2.4 * s * ss)))
        draw.arc(
            [c2 - r, c2 - r, c2 + r, c2 + r],
            start=-90.0,
            end=end_deg,
            fill=(*rgb, alpha),
            width=width,
        )
    else:  # click / drag / default
        _draw_ring(p, (66, 133, 244), (139, 92, 246))  # Antigravity 蓝 -> 紫

    patch_1x = patch.resize((patch_size, patch_size), Image.Resampling.LANCZOS)
    frame = base_img.copy()
    frame.alpha_composite(patch_1x, (tip_x - patch_half, tip_y - patch_half))
    return frame


_CURSOR_CLASS_LOCK = threading.Lock()
_CURSOR_CLASS_REGISTERED = False
_CURSOR_REGISTRY_LOCK = threading.Lock()
_CURSOR_HWND_TO_OVERLAY: dict[int, AgentCursorOverlay] = {}


def _cursor_wndproc_impl(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
    api = _get_api()
    if api is None:
        return 0
    if msg == WM_NCHITTEST:
        return HTTRANSPARENT
    if msg == WM_MOUSEACTIVATE:
        return MA_NOACTIVATE
    if msg == WM_ERASEBKGND:
        return 1

    with _CURSOR_REGISTRY_LOCK:
        overlay = _CURSOR_HWND_TO_OVERLAY.get(int(hwnd))

    if msg == _WM_APP_CURSOR_UPDATE:
        if overlay is not None:
            try:
                overlay._on_ui_update_command(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_CURSOR_HIDE:
        if overlay is not None:
            try:
                overlay._on_ui_hide_command(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_CURSOR_SUSPEND:
        if overlay is not None:
            try:
                overlay._on_ui_suspend_command(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == WM_TIMER and wparam == _TIMER_ID_CURSOR_IDLE:
        if overlay is not None:
            try:
                overlay._on_ui_idle_timer(api, int(hwnd))
            except Exception:
                pass
        return 0

    if msg == _WM_APP_CURSOR_CLOSE:
        try:
            api.user32.KillTimer(hwnd, _TIMER_ID_CURSOR_IDLE)
            if api.user32.IsWindow(hwnd):
                api.user32.DestroyWindow(hwnd)
        except Exception:
            pass
        api.user32.PostQuitMessage(0)
        return 0

    return int(api.user32.DefWindowProcW(hwnd, msg, wparam, lparam))


_CURSOR_WNDPROC_CB = WNDPROC(_cursor_wndproc_impl)


def _ensure_cursor_window_class(api) -> bool:
    global _CURSOR_CLASS_REGISTERED
    if _CURSOR_CLASS_REGISTERED:
        return True
    with _CURSOR_CLASS_LOCK:
        if _CURSOR_CLASS_REGISTERED:
            return True
        hinst = api.kernel32.GetModuleHandleW(None)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.lpfnWndProc = _CURSOR_WNDPROC_CB
        wc.hInstance = hinst
        wc.lpszClassName = _CLASS_AGENT_CURSOR
        atom = api.user32.RegisterClassExW(ctypes.byref(wc))
        if not atom and ctypes.get_last_error() != 1410:
            return False
        _CURSOR_CLASS_REGISTERED = True
        return True


class AgentCursorOverlay:
    """常驻单分层窗口的实时跟随虚拟小鼠标指针 + 动作微标签（VSync 平滑动画、零阻塞、空闲淡出 SW_HIDE 复用）。"""

    def __init__(
        self,
        idle_hide_sec: float = DEFAULT_CURSOR_IDLE_SEC,
        exclude_from_capture: bool = True,
        frame_waiter: Callable[[int], None] | None = None,
    ) -> None:
        self._default_idle_sec = max(0.05, float(idle_hide_sec))
        self._active_idle_sec = self._default_idle_sec
        self._exclude_from_capture = bool(exclude_from_capture)
        self._frame_waiter = frame_waiter
        self._lock = threading.RLock()

        # 目标状态（跨线程共享，由 _lock 保护）
        self._px: int = 0
        self._py: int = 0
        self._action_label: str = ""
        self._action_kind: str = "move"
        self._pulse: bool = False
        self._smooth_requested: bool = True
        self._update_seq: int = 0
        self._pulse_seq: int = 0
        self._last_activity: float = 0.0
        self._visible: bool = False
        self._suspended: bool = False
        self._suspended_was_visible: bool = False
        self._closed: bool = False
        self._capture_excluded: bool = False

        # 线程与句柄状态
        self._session_id: int = 0
        self._hwnd: int = 0
        self._ui_thread_id: int = 0
        self._thread: threading.Thread | None = None
        self._suspend_ack_event = threading.Event()

        # UI 线程私有动画状态（仅在 UI 线程访问）
        self._ui_shown: bool = False
        self._ui_last_update_seq: int = 0
        self._ui_last_pulse_seq: int = 0
        self._ui_curr_x: float = 0.0
        self._ui_curr_y: float = 0.0
        self._ui_glide_active: bool = False
        self._ui_glide_start_x: float = 0.0
        self._ui_glide_start_y: float = 0.0
        self._ui_glide_target_x: float = 0.0
        self._ui_glide_target_y: float = 0.0
        self._ui_glide_start_ts: float = 0.0
        self._ui_glide_dur_sec: float = _GLIDE_MIN_SEC

        self._ui_ripple_active: bool = False
        self._ui_ripple_start_ts: float = 0.0
        self._ui_ripple_dur_sec: float = 0.20
        self._ui_ripple_kind: str = "click"

        self._ui_fade_active: bool = False
        self._ui_fade_start_ts: float = 0.0

        self._ui_surface_key: tuple[str, int, bool, str] | None = None
        self._ui_tip_x: int = 0
        self._ui_tip_y: int = 0
        self._ui_scale: float = 1.0
        self._ui_refresh_hz: int = 60
        self._ui_quadrant: str = "br"
        self._ui_label: str = ""
        self._ui_pulse: bool = False
        self._ui_dwm_ok: bool = True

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

    @property
    def state(self) -> tuple[int, int, str]:
        with self._lock:
            return (self._px, self._py, self._action_label)

    def _remaining_idle_sec(self) -> float:
        with self._lock:
            return self._active_idle_sec - (time.monotonic() - self._last_activity)

    def _ensure_ui_thread_locked(self) -> int:
        """在持有 _lock 时确保常驻 UI 线程已启动，返回已就绪的 hwnd（若尚在启动则返回 0）。"""
        if self._thread is not None and self._thread.is_alive():
            return self._hwnd
        self._session_id += 1
        sid = self._session_id
        t = threading.Thread(
            target=self._ui_thread_main,
            args=(sid,),
            name=f"AGYUseAgentCursor-{sid}",
            daemon=True,
        )
        self._thread = t
        t.start()
        return 0

    def move_to(
        self,
        px: int,
        py: int,
        action_label: str = "",
        *,
        action_kind: str = "move",
        pulse: bool | None = None,
        smooth: bool = True,
        idle_ms: int | None = None,
        duration_ms: int | None = None,
    ) -> None:
        """非阻塞移动虚拟小鼠标至物理坐标 (px, py) 并更新动作微标签与波纹动画。"""
        api = _get_api()
        if api is None:
            return

        kind = str(action_kind or "move").strip().lower()
        effective_pulse = (kind in _CLICK_LIKE_KINDS) if pulse is None else bool(pulse)
        raw_idle_ms = idle_ms if idle_ms is not None else duration_ms
        idle_sec = (
            max(0.08, int(raw_idle_ms) / 1000.0)
            if raw_idle_ms is not None
            else self._default_idle_sec
        )

        with self._lock:
            self._closed = False
            self._suspended = False
            self._suspended_was_visible = False
            self._px = int(px)
            self._py = int(py)
            self._action_label = str(action_label or "").strip()
            self._action_kind = kind
            self._pulse = effective_pulse
            self._smooth_requested = bool(smooth)
            self._active_idle_sec = idle_sec
            self._last_activity = time.monotonic()
            self._visible = True
            self._update_seq += 1
            if effective_pulse:
                self._pulse_seq += 1
            hwnd_to_update = self._ensure_ui_thread_locked()

        if hwnd_to_update:
            try:
                api.user32.PostMessageW(hwnd_to_update, _WM_APP_CURSOR_UPDATE, 0, 0)
            except Exception:
                pass

    def move_immediate(
        self,
        px: int,
        py: int,
        action_label: str = "",
        *,
        action_kind: str = "drag",
        pulse: bool | None = None,
        idle_ms: int | None = None,
    ) -> None:
        """非阻塞即时定位虚拟小鼠标（无滑行延迟，用于拖拽/滑屏每步实时跟随）。"""
        self.move_to(
            px,
            py,
            action_label=action_label,
            action_kind=action_kind,
            pulse=False if pulse is None else pulse,
            smooth=False,
            idle_ms=idle_ms,
        )

    def hide(self) -> None:
        """非阻塞立即隐藏虚拟小鼠标（SW_HIDE 常驻复用，不销毁窗口、不阻塞调用线程）。"""
        api = _get_api()
        with self._lock:
            self._visible = False
            self._suspended = False
            self._suspended_was_visible = False
            hwnd = self._hwnd

        if api is not None and hwnd:
            try:
                api.user32.PostMessageW(hwnd, _WM_APP_CURSOR_HIDE, 0, 0)
            except Exception:
                pass

    def release(self) -> None:
        self.hide()

    def suspend_for_capture(self) -> None:
        """截屏前兜底隐藏：若 WDA_EXCLUDEFROMCAPTURE 未生效且当前可见，临时 SW_HIDE 避免拍入截图。"""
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
                if api.user32.PostMessageW(hwnd, _WM_APP_CURSOR_SUSPEND, 0, 0):
                    self._suspend_ack_event.wait(timeout=0.08)
            except Exception:
                pass

    def resume_after_capture(self) -> None:
        """截屏后恢复显示（若先前因兜底策略被临时隐藏）。"""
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
                api.user32.PostMessageW(hwnd, _WM_APP_CURSOR_UPDATE, 0, 0)
            except Exception:
                pass

    def close(self) -> None:
        """永久销毁虚拟小鼠标窗口并退出常驻 UI 线程（用于服务退出或测试收尾）。"""
        api = _get_api()
        with self._lock:
            self._session_id += 1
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

        if api is not None:
            try:
                if hwnd:
                    api.user32.PostMessageW(hwnd, _WM_APP_CURSOR_CLOSE, 0, 0)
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

    # ---------------- UI 线程内部状态机与 VSync 渲染 ----------------

    def _is_animating(self) -> bool:
        return bool(self._ui_glide_active or self._ui_ripple_active or self._ui_fade_active)

    def _push_static_surface(
        self,
        api,
        hwnd: int,
        x_f: float,
        y_f: float,
        *,
        force_surface: bool = False,
        const_alpha: int = 255,
    ) -> None:
        scale_key = max(100, min(300, int(round(self._ui_scale * 100))))
        surface_key = (self._ui_label, scale_key, self._ui_pulse, self._ui_quadrant)
        if force_surface or surface_key != self._ui_surface_key:
            bgra, w, h, tip_x, tip_y = _build_agent_cursor_bgra_cached(*surface_key)
            self._ui_surface_key = surface_key
            self._ui_tip_x = tip_x
            self._ui_tip_y = tip_y
            _push_layered_bgra(
                api,
                hwnd,
                int(round(x_f)) - tip_x,
                int(round(y_f)) - tip_y,
                bgra,
                w,
                h,
                const_alpha=const_alpha,
                show=False,
            )
        else:
            # 纹理未变：纯位移更新（零 GDI 分配）
            _move_layered_window(
                api,
                hwnd,
                int(round(x_f)) - self._ui_tip_x,
                int(round(y_f)) - self._ui_tip_y,
            )

    def _on_ui_hide_command(self, api, hwnd: int) -> None:
        self._ui_glide_active = False
        self._ui_ripple_active = False
        self._ui_fade_active = False
        try:
            api.user32.KillTimer(hwnd, _TIMER_ID_CURSOR_IDLE)
        except Exception:
            pass
        if self._ui_shown:
            api.user32.ShowWindow(hwnd, SW_HIDE)
            self._ui_shown = False

    def _on_ui_suspend_command(self, api, hwnd: int) -> None:
        self._on_ui_hide_command(api, hwnd)
        self._suspend_ack_event.set()

    def _on_ui_idle_timer(self, api, hwnd: int) -> None:
        should_fade = False
        remaining = 0.0
        with self._lock:
            if not self._visible or self._suspended:
                self._on_ui_hide_command(api, hwnd)
                return
            remaining = self._remaining_idle_sec()
            if remaining <= 0.02:
                should_fade = True
        if should_fade:
            try:
                api.user32.KillTimer(hwnd, _TIMER_ID_CURSOR_IDLE)
            except Exception:
                pass
            if self._ui_shown:
                self._ui_fade_active = True
                self._ui_fade_start_ts = time.perf_counter()
            else:
                with self._lock:
                    self._visible = False
        else:
            try:
                api.user32.SetTimer(
                    hwnd, _TIMER_ID_CURSOR_IDLE, max(50, int(remaining * 1000)), None
                )
            except Exception:
                pass

    def _on_ui_update_command(self, api, hwnd: int) -> None:
        with self._lock:
            should_show = bool(self._visible and not self._suspended and not self._closed)
            px, py = self._px, self._py
            label = self._action_label
            kind = self._action_kind
            pulse = self._pulse
            smooth = self._smooth_requested
            update_seq = self._update_seq
            pulse_seq = self._pulse_seq
            idle_ms = max(60, int(self._active_idle_sec * 1000))

        if not should_show:
            self._on_ui_hide_command(api, hwnd)
            return

        # 按目标点动态获取所在显示器 DPI、刷新率与边缘翻转象限
        mon = _resolve_monitor_for_point(px, py)
        scale = max(1.0, float(getattr(mon, "dpi_x", 96)) / 96.0)
        refresh_hz = int(getattr(mon, "refresh_hz", 60) or 60)
        quadrant = compute_badge_quadrant(px, py, mon.physical_rect, scale=scale)

        self._ui_scale = scale
        self._ui_refresh_hz = max(30, refresh_hz)
        self._ui_quadrant = quadrant
        self._ui_label = label
        self._ui_pulse = pulse

        was_shown = self._ui_shown
        was_fading = self._ui_fade_active
        self._ui_fade_active = False

        now = time.perf_counter()
        if not was_shown:
            # 首次显现或隐藏后唤醒：直接落在目标点，不从 (0,0) 飞入
            self._ui_curr_x = float(px)
            self._ui_curr_y = float(py)
            self._ui_glide_active = False
        elif smooth:
            dist = math.hypot(px - self._ui_curr_x, py - self._ui_curr_y)
            if dist >= 3.0:
                self._ui_glide_start_x = self._ui_curr_x
                self._ui_glide_start_y = self._ui_curr_y
                self._ui_glide_target_x = float(px)
                self._ui_glide_target_y = float(py)
                self._ui_glide_start_ts = now
                self._ui_glide_dur_sec = max(
                    _GLIDE_MIN_SEC, min(_GLIDE_MAX_SEC, _GLIDE_MIN_SEC + dist / 4500.0)
                )
                self._ui_glide_active = True
            else:
                self._ui_curr_x = float(px)
                self._ui_curr_y = float(py)
                self._ui_glide_active = False
        else:
            self._ui_curr_x = float(px)
            self._ui_curr_y = float(py)
            self._ui_glide_active = False

        if pulse_seq != self._ui_last_pulse_seq and pulse:
            self._ui_last_pulse_seq = pulse_seq
            self._ui_ripple_active = True
            self._ui_ripple_start_ts = now
            self._ui_ripple_kind = kind
            self._ui_ripple_dur_sec = _RIPPLE_DURATIONS_SEC.get(kind, 0.20)
        elif update_seq != self._ui_last_update_seq and not pulse:
            self._ui_ripple_active = False

        self._ui_last_update_seq = update_seq

        # 立即推送首帧并恢复满透明度（若先前在淡出或隐藏态）
        self._push_static_surface(
            api,
            hwnd,
            self._ui_curr_x,
            self._ui_curr_y,
            force_surface=(not was_shown or was_fading),
            const_alpha=255,
        )
        if not self._ui_shown:
            api.user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            self._ui_shown = True

        api.user32.SetTimer(hwnd, _TIMER_ID_CURSOR_IDLE, idle_ms, None)

    def _step_animation_frame(self, api, hwnd: int) -> None:
        """按 time.perf_counter() 真实流逝时间推进当前帧（滑行 / 波纹 / 淡出）。"""
        now = time.perf_counter()

        # 1. 平滑滑行 easeOutCubic
        if self._ui_glide_active:
            t = (now - self._ui_glide_start_ts) / max(1e-3, self._ui_glide_dur_sec)
            if t >= 1.0:
                self._ui_curr_x = self._ui_glide_target_x
                self._ui_curr_y = self._ui_glide_target_y
                self._ui_glide_active = False
            else:
                ease = 1.0 - (1.0 - t) ** 3
                self._ui_curr_x = (
                    self._ui_glide_start_x
                    + (self._ui_glide_target_x - self._ui_glide_start_x) * ease
                )
                self._ui_curr_y = (
                    self._ui_glide_start_y
                    + (self._ui_glide_target_y - self._ui_glide_start_y) * ease
                )

        # 2. 淡出过渡（纯 Alpha 更新，零 GDI 分配）
        if self._ui_fade_active:
            fp = (now - self._ui_fade_start_ts) / _FADE_OUT_DURATION_SEC
            if fp >= 1.0:
                self._ui_fade_active = False
                self._ui_glide_active = False
                self._ui_ripple_active = False
                if self._ui_shown:
                    api.user32.ShowWindow(hwnd, SW_HIDE)
                    self._ui_shown = False
                with self._lock:
                    if self._remaining_idle_sec() <= 0.02:
                        self._visible = False
                return
            alpha = max(1, int(round(255 * (1.0 - fp))))
            _set_layered_alpha(
                api,
                hwnd,
                alpha,
                x=int(round(self._ui_curr_x)) - self._ui_tip_x,
                y=int(round(self._ui_curr_y)) - self._ui_tip_y,
            )
            return

        # 3. 点击波纹帧（叠加于缓存底图之上）
        if self._ui_ripple_active:
            rp = (now - self._ui_ripple_start_ts) / max(1e-3, self._ui_ripple_dur_sec)
            if rp >= 1.0:
                self._ui_ripple_active = False
                self._push_static_surface(
                    api, hwnd, self._ui_curr_x, self._ui_curr_y, force_surface=True
                )
            else:
                scale_key = max(100, min(300, int(round(self._ui_scale * 100))))
                base_img, (tip_x, tip_y) = _build_agent_cursor_cached(
                    self._ui_label, scale_key, self._ui_pulse, self._ui_quadrant
                )
                self._ui_tip_x = tip_x
                self._ui_tip_y = tip_y
                frame = _composite_ripple_frame(
                    base_img, tip_x, tip_y, self._ui_scale, self._ui_ripple_kind, rp
                )
                try:
                    _push_layered_image(
                        api,
                        hwnd,
                        int(round(self._ui_curr_x)) - tip_x,
                        int(round(self._ui_curr_y)) - tip_y,
                        frame,
                        const_alpha=255,
                        show=False,
                    )
                finally:
                    try:
                        frame.close()
                    except Exception:
                        pass
            return

        # 4. 纯滑行位移动画（零 GDI 分配）
        self._push_static_surface(api, hwnd, self._ui_curr_x, self._ui_curr_y, force_surface=False)

    def _wait_next_frame(self, api) -> None:
        """与显示器原生 VSync 同步（DwmFlush 优先，无头/异常自动回退 refresh_hz 精准定时）。"""
        hz = max(30, int(self._ui_refresh_hz or 60))
        if self._frame_waiter is not None:
            self._frame_waiter(hz)
            return

        if self._ui_dwm_ok and self._ui_shown and api.dwmapi is not None:
            try:
                hr = int(api.dwmapi.DwmFlush())
                if hr == 0:
                    return
                self._ui_dwm_ok = False
            except Exception:
                self._ui_dwm_ok = False

        time.sleep(1.0 / hz)

    def _ui_thread_main(self, session_id: int) -> None:
        api = _get_api()
        if api is None:
            return

        ihwnd = 0
        timer_period_active = False
        try:
            enable_dpi_awareness()
            if not _ensure_cursor_window_class(api):
                return

            hinst = api.kernel32.GetModuleHandleW(None)
            hwnd = api.user32.CreateWindowExW(
                HUD_EX_STYLE,
                _CLASS_AGENT_CURSOR,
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
            with _CURSOR_REGISTRY_LOCK:
                _CURSOR_HWND_TO_OVERLAY[ihwnd] = self

            excluded = False
            if self._exclude_from_capture:
                excluded = _apply_capture_exclusion(api, ihwnd)

            with self._lock:
                if self._closed:
                    return
                self._hwnd = ihwnd
                self._ui_thread_id = int(api.kernel32.GetCurrentThreadId())
                self._capture_excluded = excluded

            # 首次同步最新指令并按需显式呈现
            self._on_ui_update_command(api, ihwnd)

            msg = _MSG()
            while True:
                if self._is_animating():
                    if not timer_period_active and api.winmm is not None:
                        try:
                            api.winmm.timeBeginPeriod(1)
                            timer_period_active = True
                        except Exception:
                            pass

                    quit_seen = False
                    while api.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                        if msg.message == WM_QUIT:
                            quit_seen = True
                            break
                        api.user32.TranslateMessage(ctypes.byref(msg))
                        api.user32.DispatchMessageW(ctypes.byref(msg))
                    if quit_seen:
                        break

                    if self._is_animating():
                        self._step_animation_frame(api, ihwnd)
                        if self._is_animating():
                            self._wait_next_frame(api)
                else:
                    if timer_period_active and api.winmm is not None:
                        try:
                            api.winmm.timeEndPeriod(1)
                        except Exception:
                            pass
                        timer_period_active = False

                    ret = int(api.user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
                    if ret <= 0:
                        break
                    api.user32.TranslateMessage(ctypes.byref(msg))
                    api.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if timer_period_active and api.winmm is not None:
                try:
                    api.winmm.timeEndPeriod(1)
                except Exception:
                    pass
            if ihwnd:
                try:
                    api.user32.KillTimer(ihwnd, _TIMER_ID_CURSOR_IDLE)
                except Exception:
                    pass
                try:
                    if api.user32.IsWindow(ihwnd):
                        api.user32.DestroyWindow(ihwnd)
                except Exception:
                    pass
                with _CURSOR_REGISTRY_LOCK:
                    _CURSOR_HWND_TO_OVERLAY.pop(ihwnd, None)

            with self._lock:
                if self._hwnd == ihwnd or self._thread is threading.current_thread():
                    self._visible = False
                    self._hwnd = 0
                    self._ui_thread_id = 0
                    self._thread = None
                    self._capture_excluded = False

            self._suspend_ack_event.set()


_DEFAULT_CURSOR_LOCK = threading.Lock()
_DEFAULT_CURSOR_OVERLAY: AgentCursorOverlay | None = None


def _get_default_cursor_overlay() -> AgentCursorOverlay:
    global _DEFAULT_CURSOR_OVERLAY
    if _DEFAULT_CURSOR_OVERLAY is None:
        with _DEFAULT_CURSOR_LOCK:
            if _DEFAULT_CURSOR_OVERLAY is None:
                _DEFAULT_CURSOR_OVERLAY = AgentCursorOverlay(
                    idle_hide_sec=DEFAULT_CURSOR_IDLE_SEC
                )
    return _DEFAULT_CURSOR_OVERLAY


def show_agent_cursor(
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
    """便捷接口：将全局复用的 AGYUse 虚拟小鼠标平滑移动至 (px, py) 并显示动作微标签与波纹。"""
    resolved_idle_ms = (
        idle_ms
        if idle_ms is not None
        else (duration_ms if duration_ms is not None else DEFAULT_CURSOR_IDLE_MS)
    )
    resolved_kind = str(action_kind or "move").strip().lower()
    if pulse is None and resolved_kind == "move" and action_label:
        if any(k in str(action_label) for k in ("点击", "双击", "右键", "中键", "长按")):
            pulse = True
            if "双击" in str(action_label):
                resolved_kind = "double_click"
            elif "右键" in str(action_label):
                resolved_kind = "right_click"
            elif "中键" in str(action_label):
                resolved_kind = "middle_click"
            elif "长按" in str(action_label):
                resolved_kind = "long_press"
            else:
                resolved_kind = "click"

    _get_default_cursor_overlay().move_to(
        px,
        py,
        action_label=action_label,
        action_kind=resolved_kind,
        pulse=pulse,
        smooth=smooth,
        idle_ms=resolved_idle_ms,
    )


def move_agent_cursor_immediate(
    px: int,
    py: int,
    action_label: str = "",
    *,
    action_kind: str = "drag",
    pulse: bool | None = None,
    idle_ms: int | None = None,
) -> None:
    """便捷接口：无插值即时同步虚拟小鼠标坐标（适用于拖拽/滑屏实时跟随）。"""
    _get_default_cursor_overlay().move_immediate(
        px,
        py,
        action_label=action_label,
        action_kind=action_kind,
        pulse=pulse,
        idle_ms=idle_ms if idle_ms is not None else DEFAULT_CURSOR_IDLE_MS,
    )


def hide_agent_cursor() -> None:
    """便捷接口：立即隐藏全局复用的 AGYUse 虚拟小鼠标（SW_HIDE 复用，不销毁常驻线程）。"""
    with _DEFAULT_CURSOR_LOCK:
        overlay = _DEFAULT_CURSOR_OVERLAY
    if overlay is not None:
        overlay.hide()


def close_agent_cursor() -> None:
    """便捷接口：永久关闭并销毁全局虚拟小鼠标窗口与常驻 UI 线程（进程退出/测试收尾）。"""
    global _DEFAULT_CURSOR_OVERLAY
    with _DEFAULT_CURSOR_LOCK:
        overlay = _DEFAULT_CURSOR_OVERLAY
        _DEFAULT_CURSOR_OVERLAY = None
    if overlay is not None:
        overlay.close()


def is_cursor_capture_excluded() -> bool:
    """返回全局虚拟小鼠标窗口是否已成功启用 WDA_EXCLUDEFROMCAPTURE。"""
    with _DEFAULT_CURSOR_LOCK:
        overlay = _DEFAULT_CURSOR_OVERLAY
    if overlay is None:
        return True
    return overlay.is_capture_excluded()


def suspend_cursor_for_capture() -> None:
    """截屏前兜底隐藏全局虚拟小鼠标（仅在 WDA_EXCLUDEFROMCAPTURE 未生效时起作用）。"""
    with _DEFAULT_CURSOR_LOCK:
        overlay = _DEFAULT_CURSOR_OVERLAY
    if overlay is not None:
        overlay.suspend_for_capture()


def resume_cursor_after_capture() -> None:
    """截屏后恢复全局虚拟小鼠标显示。"""
    with _DEFAULT_CURSOR_LOCK:
        overlay = _DEFAULT_CURSOR_OVERLAY
    if overlay is not None:
        overlay.resume_after_capture()


def flash_click_indicator(
    px: int,
    py: int,
    radius: int = DEFAULT_HALO_RADIUS,
    duration_ms: int = DEFAULT_HALO_DURATION_MS,
) -> None:
    """向后兼容薄封装：委托给常驻 AgentCursorOverlay 在 (px, py) 触发一次点击波纹。"""
    _ = radius  # 保留签名兼容，由 AgentCursorOverlay 统一按 DPI 渲染
    _get_default_cursor_overlay().move_to(
        px,
        py,
        action_label="",
        action_kind="click",
        pulse=True,
        smooth=False,
        idle_ms=max(240, int(duration_ms)),
    )


atexit.register(close_agent_cursor)
