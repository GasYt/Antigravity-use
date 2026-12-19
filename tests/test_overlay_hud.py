"""DesktopOverlayHUD Antigravity 四色极光柔雾、深空黑曜石毛玻璃 HUD 与蓝紫金光标光斑测试。"""

from __future__ import annotations

import ctypes
import threading
import time

import pytest

from agyuse import overlay_hud, visual_indicator
from agyuse.dpi import Rect
from agyuse.overlay_hud import (
    DEFAULT_GLOW_PX,
    DEFAULT_MAX_GLOW_ALPHA,
    DEFAULT_STATUS_TEXT,
    HUD_EX_STYLE,
    DesktopOverlayHUD,
    build_glow_strip_image,
    build_pill_image,
    compute_adaptive_glow_px,
    compute_border_rects,
    compute_pill_rect,
    premultiply_rgba_to_bgra,
)
from agyuse.visual_indicator import (
    DEFAULT_HALO_RADIUS,
    AgentCursorOverlay,
    build_agent_cursor_image,
    build_cursor_halo_image,
    close_agent_cursor,
    compute_badge_quadrant,
    flash_click_indicator,
    hide_agent_cursor,
    show_agent_cursor,
)

GWL_EXSTYLE = -20


def _wait_until(predicate, timeout: float = 2.0, interval: float = 0.03) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def test_compute_adaptive_glow_and_border_rects():
    mon_1080 = Rect(0, 0, 1920, 1080)
    glow = compute_adaptive_glow_px(mon_1080, scale=1.0)
    assert 75 <= glow <= 95

    edges = compute_border_rects(mon_1080, border_px=glow)
    assert edges["top"] == (0, 0, 1920, glow)
    assert edges["bottom"] == (0, 1080 - glow, 1920, glow)
    assert edges["left"] == (0, glow, glow, 1080 - 2 * glow)
    assert edges["right"] == (1920 - glow, glow, glow, 1080 - 2 * glow)


def test_compute_pill_rect_centered_and_clamped():
    mon = Rect(-1920, 0, 0, 1080)
    x, y, w, h = compute_pill_rect(mon, pill_width=300, pill_height=54, top_margin=14, halo_pad=10)
    assert (x, y, w, h) == (-1920 + (1920 - 300) // 2, 4, 300, 54)

    x2, y2, w2, h2 = compute_pill_rect(mon, pill_width=5000, pill_height=54, top_margin=14, halo_pad=10)
    assert w2 <= mon.width - 32
    assert x2 >= mon.left
    assert y2 == 4
    assert h2 == 54


def test_four_color_aurora_glow_and_premultiplied_bgra():
    g = DEFAULT_GLOW_PX
    top = build_glow_strip_image("top", 400, g, max_alpha=DEFAULT_MAX_GLOW_ALPHA)
    bottom = build_glow_strip_image("bottom", 400, g, max_alpha=DEFAULT_MAX_GLOW_ALPHA)
    left = build_glow_strip_image("left", g, 240, max_alpha=DEFAULT_MAX_GLOW_ALPHA)
    right = build_glow_strip_image("right", g, 240, max_alpha=DEFAULT_MAX_GLOW_ALPHA)

    assert top.mode == "RGBA"
    assert top.size == (400, g)

    # 1. 轻盈克制的峰值 Alpha（78~92），内侧严格衰减为 0
    mid_x = 200
    alphas = [top.getpixel((mid_x, y))[3] for y in range(g)]
    assert 78 <= alphas[0] <= 92
    assert alphas[-1] == 0
    for i in range(len(alphas) - 1):
        assert alphas[i] >= alphas[i + 1]
    assert alphas[g // 2] < alphas[0] // 2

    assert 78 <= bottom.getpixel((mid_x, g - 1))[3] <= 92
    assert bottom.getpixel((mid_x, 0))[3] == 0
    assert 78 <= left.getpixel((0, 120))[3] <= 92
    assert left.getpixel((g - 1, 120))[3] == 0
    assert 78 <= right.getpixel((g - 1, 120))[3] <= 92
    assert right.getpixel((0, 120))[3] == 0

    # 2. 验证 Antigravity 四色极光辨识度（绝非全纯蓝）：
    # 左上蓝、右上紫、右下暖金、左下翠绿
    tl = top.getpixel((0, 0))
    tr = top.getpixel((399, 0))
    br = bottom.getpixel((399, g - 1))
    bl = bottom.getpixel((0, g - 1))
    assert tl[2] > tl[0] and tl[2] > 200          # Google 蓝
    assert tr[0] > tl[0] and tr[2] > 200          # 星云紫
    assert br[0] > 200 and br[1] > 120 and br[2] < 60   # 暖金琥珀
    assert bl[1] > bl[0] and bl[1] > bl[2]        # 翡翠青绿

    # 3. 四角接缝连续性
    for x in range(0, g, 4):
        assert abs(top.getpixel((x, g - 1))[3] - left.getpixel((x, 0))[3]) <= 2

    # 4. Premultiplied BGRA 合法性
    bgra = premultiply_rgba_to_bgra(top)
    assert len(bgra) == 400 * g * 4
    for offset in range(0, len(bgra), 16):
        b, gr, r, a = bgra[offset], bgra[offset + 1], bgra[offset + 2], bgra[offset + 3]
        assert b <= a and gr <= a and r <= a
        if a == 0:
            assert (b, gr, r) == (0, 0, 0)


def test_obsidian_glass_hud_prism_border_and_dots():
    img = build_pill_image(DEFAULT_STATUS_TEXT, scale=1.0, max_width=800)
    assert img.mode == "RGBA"
    w, h = img.size
    # 内容区 ~34px + 上下各 ~10px 微晕画布 => 总高度约 50~58px
    assert 50 <= h <= 60
    assert 190 <= w <= 800

    # 画布最外角完全淡出
    assert img.getpixel((0, 0))[3] <= 5
    assert img.getpixel((w - 1, h - 1))[3] <= 5

    # 深空黑曜石毛玻璃内部背景（靠右内边距，避开文字与描边）：暗灰黑且 alpha ~ 212
    inner_px = img.getpixel((w - 18, h // 2))
    assert 190 <= inner_px[3] <= 235
    assert inner_px[0] < 50 and inner_px[1] < 55 and inner_px[2] < 70

    # 顶部极光细描边：左半偏蓝紫，右半偏暖金/绿（多彩流光）
    border_left = img.getpixel((w // 4, 10))
    border_right = img.getpixel((w * 3 // 4, 10))
    assert border_left[2] > border_left[0] or border_left[2] > 100
    assert border_right[0] > 80 or border_right[1] > 100

    # 超长文本自动截断不超宽
    long_img = build_pill_image("AGYUse 正在操作 " + "超长应用名称" * 30, scale=1.0, max_width=420)
    assert long_img.width <= 420


def test_cursor_halo_compact_antigravity_and_flash():
    halo = build_cursor_halo_image(DEFAULT_HALO_RADIUS)
    size = DEFAULT_HALO_RADIUS * 2
    assert halo.mode == "RGBA"
    assert halo.size == (size, size)

    c = size // 2
    center_px = halo.getpixel((c, c))
    mid_px = halo.getpixel((c + size // 4, c))
    edge_px = halo.getpixel((0, 0))

    assert 130 <= center_px[3] <= 170
    assert 3 < mid_px[3] < center_px[3]
    assert edge_px[3] == 0

    bgra = premultiply_rgba_to_bgra(halo)
    for offset in range(0, len(bgra), 4):
        b, g, r, a = bgra[offset], bgra[offset + 1], bgra[offset + 2], bgra[offset + 3]
        assert b <= a and g <= a and r <= a

    user32 = ctypes.windll.user32
    fg_before = user32.GetForegroundWindow()
    flash_click_indicator(200, 200, radius=26, duration_ms=90)
    time.sleep(0.14)
    assert user32.GetForegroundWindow() == fg_before


def test_show_update_release_and_capture_flag():
    user32 = ctypes.windll.user32
    fg_before = user32.GetForegroundWindow()

    # 默认 exclude_from_capture=True
    hud = DesktopOverlayHUD(idle_hide_sec=5.0)
    assert hud._exclude_from_capture is True
    assert not hud.is_visible()
    try:
        hud.show()
        assert _wait_until(lambda: hud.is_visible() and hud._pill_hwnd != 0, timeout=2.0)
        assert hud.status_text == DEFAULT_STATUS_TEXT

        pill_hwnd = hud._pill_hwnd
        assert pill_hwnd != 0
        ex_style = user32.GetWindowLongW(pill_hwnd, GWL_EXSTYLE)
        assert (ex_style & HUD_EX_STYLE) == HUD_EX_STYLE
        assert user32.GetForegroundWindow() == fg_before

        next_text = "AGYUse 正在操作 notepad.exe · Esc 退出"
        hud.update_status(next_text)
        assert hud.status_text == next_text
        assert hud.is_visible()
        time.sleep(0.05)
        assert user32.GetForegroundWindow() == fg_before

        # release() 仅 SW_HIDE 复用常驻窗口，不销毁句柄
        hud.release()
        assert not hud.is_visible()
        assert hud._pill_hwnd == pill_hwnd
    finally:
        hud.close()

    assert not hud.is_visible()
    assert hud._pill_hwnd == 0

    # 支持 exclude_from_capture=False 用于无干扰实拍预览
    preview_hud = DesktopOverlayHUD(idle_hide_sec=3.0, exclude_from_capture=False)
    assert preview_hud._exclude_from_capture is False
    try:
        preview_hud.show(DEFAULT_STATUS_TEXT)
        assert _wait_until(lambda: preview_hud.is_visible() and preview_hud._pill_hwnd != 0, timeout=2.0)
    finally:
        preview_hud.close()
    assert not preview_hud.is_visible()
    assert preview_hud._pill_hwnd == 0


def test_idle_auto_hide_and_timer_refresh():
    hud = DesktopOverlayHUD(idle_hide_sec=0.35)
    try:
        hud.show(DEFAULT_STATUS_TEXT)
        assert _wait_until(lambda: hud.is_visible() and hud._pill_hwnd != 0, timeout=2.0)

        time.sleep(0.2)
        hud.update_status("AGYUse 正在操作 calc.exe · Esc 退出")
        time.sleep(0.2)
        assert hud.is_visible()

        assert _wait_until(lambda: not hud.is_visible(), timeout=1.5)
    finally:
        hud.close()


def test_idempotent_show_hide_cycles():
    hud = DesktopOverlayHUD(idle_hide_sec=5.0)
    try:
        hud.hide()
        hud.hide()
        hud.update_status("AGYUse 待命中")
        assert not hud.is_visible()

        hud.show("状态 1")
        assert _wait_until(lambda: hud.is_visible() and hud._pill_hwnd != 0, timeout=2.0)
        t1 = hud._thread
        sid1 = hud._session_id
        hwnd1 = hud._pill_hwnd
        assert hud.is_visible()

        hud.show("状态 2")
        assert hud._thread is t1
        assert hud._session_id == sid1
        assert hud.status_text == "状态 2"

        hud.hide()
        assert not hud.is_visible()

        # 常驻 SW_HIDE 复用：再次 show 复用同一线程与句柄
        hud.show("状态 3")
        assert _wait_until(lambda: hud.is_visible(), timeout=2.0)
        assert hud.status_text == "状态 3"
        assert hud._thread is t1
        assert hud._pill_hwnd == hwnd1
    finally:
        hud.close()
    assert not hud.is_visible()
    assert hud._pill_hwnd == 0


def test_thread_safety_concurrent_calls():
    hud = DesktopOverlayHUD(idle_hide_sec=2.0)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for step in range(5):
                hud.show(f"AGYUse 并发任务 #{idx}-{step} · Esc 退出")
                hud.update_status(f"AGYUse 正在操作 app{idx}.exe · Esc 退出")
                _ = hud.is_visible()
                if step == 2 and idx % 2 == 0:
                    hud.hide()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    hud.close()
    assert errors == []
    assert not hud.is_visible()
    assert len(overlay_hud._HWND_TO_SESSION) == 0


def test_graceful_degradation_when_win32_unavailable(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(overlay_hud, "_get_api", lambda: None)
    hud = DesktopOverlayHUD(idle_hide_sec=1.0)
    hud.show("测试安全降级")
    assert not hud.is_visible()
    hud.update_status("更新文案")
    assert hud.status_text == "更新文案"
    hud.hide()
    assert not hud.is_visible()


def test_agent_cursor_image_tip_alignment_badge_and_bgra():
    # 1. 无动作标签：紧凑指针 + 微光，Premultiplied BGRA 合法
    img_plain, (tip_x, tip_y) = build_agent_cursor_image("", scale=1.0, pulse=False)
    assert img_plain.mode == "RGBA"
    assert 0 < tip_x < img_plain.width
    assert 0 < tip_y < img_plain.height
    # 指针主体靠近尖端偏下像素应为 Antigravity 蓝紫渐变主体（蓝色通道占优且高不透明度）
    body_px = img_plain.getpixel((tip_x + 2, tip_y + 6))
    assert body_px[3] >= 220
    assert body_px[2] > 180 and body_px[2] > body_px[0]

    # 2. 带动作微标签 + 点击脉冲：尺寸大于无标签，且右下方存在深空黑曜石徽章
    img_badge, (btip_x, btip_y) = build_agent_cursor_image("点击", scale=1.0, pulse=True)
    assert img_badge.width > img_plain.width
    assert img_badge.height > img_plain.height
    assert btip_x >= tip_x and btip_y >= tip_y

    # 验证 Premultiplied BGRA 严格满足 0 <= B, G, R <= A
    bgra = premultiply_rgba_to_bgra(img_badge)
    assert len(bgra) == img_badge.width * img_badge.height * 4
    for offset in range(0, len(bgra), 4):
        b, g, r, a = bgra[offset], bgra[offset + 1], bgra[offset + 2], bgra[offset + 3]
        assert b <= a and g <= a and r <= a
        if a == 0:
            assert (b, g, r) == (0, 0, 0)


def test_agent_cursor_overlay_reuse_idle_hide_and_global_helpers():
    user32 = ctypes.windll.user32
    fg_before = user32.GetForegroundWindow()

    # 1. AgentCursorOverlay 连续 move_to 复用单个常驻分层窗口，不抢焦点，空闲自动 SW_HIDE 复用
    cursor = AgentCursorOverlay(idle_hide_sec=0.25)
    assert not cursor.is_visible()
    try:
        cursor.move_to(260, 260, "移动")
        assert _wait_until(lambda: cursor.is_visible() and cursor._hwnd != 0, timeout=2.0)
        hwnd1 = cursor._hwnd
        assert hwnd1 != 0
        ex_style = user32.GetWindowLongW(hwnd1, GWL_EXSTYLE)
        assert (ex_style & HUD_EX_STYLE) == HUD_EX_STYLE

        cursor.move_to(320, 300, "点击", pulse=True)
        assert cursor._hwnd == hwnd1  # 复用同一窗口，零重建闪烁
        assert cursor.state == (320, 300, "点击")
        assert user32.GetForegroundWindow() == fg_before

        # 超过空闲阈值自动 SW_HIDE 隐去，但常驻句柄仍在
        assert _wait_until(lambda: not cursor.is_visible(), timeout=2.0)
        assert cursor._hwnd == hwnd1

        # 再次唤起仍复用同一窗口句柄
        cursor.move_to(360, 340, "拖动")
        assert _wait_until(lambda: cursor.is_visible(), timeout=2.0)
        assert cursor._hwnd == hwnd1
    finally:
        cursor.close()
    assert not cursor.is_visible()
    assert cursor._hwnd == 0

    # 2. 便捷函数 show_agent_cursor / hide_agent_cursor / close_agent_cursor 生命周期与零泄漏校验
    try:
        show_agent_cursor(280, 280, "拖拽", duration_ms=1200)
        global_overlay = visual_indicator._get_default_cursor_overlay()
        assert _wait_until(lambda: global_overlay.is_visible() and global_overlay._hwnd != 0, timeout=2.0)
        assert user32.GetForegroundWindow() == fg_before
        hide_agent_cursor()
        assert not global_overlay.is_visible()
    finally:
        close_agent_cursor()
    assert visual_indicator._DEFAULT_CURSOR_OVERLAY is None
    assert len(visual_indicator._CURSOR_HWND_TO_OVERLAY) == 0


def test_agent_cursor_concurrent_stress_and_zero_leak():
    cursor = AgentCursorOverlay(idle_hide_sec=0.35)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for step in range(8):
                x = 200 + idx * 25 + step * 10
                y = 200 + step * 12
                if step % 3 == 0:
                    cursor.move_immediate(x, y, f"拖动#{idx}", action_kind="drag")
                else:
                    cursor.move_to(x, y, f"点击#{idx}", action_kind="click", pulse=(step % 2 == 0))
                _ = cursor.is_visible()
                if step == 4 and idx % 2 == 0:
                    cursor.hide()
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    cursor.close()
    assert errors == []
    assert not cursor.is_visible()
    assert cursor._hwnd == 0
    assert len(visual_indicator._CURSOR_HWND_TO_OVERLAY) == 0


def test_agent_cursor_frame_waiter_dwm_and_refresh_hz_fallback(monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    # 1. 注入自定义 frame_waiter 路径
    waited_hz: list[int] = []
    c_custom = AgentCursorOverlay(frame_waiter=lambda hz: waited_hz.append(hz))
    c_custom._ui_refresh_hz = 165
    c_custom._wait_next_frame(SimpleNamespace(dwmapi=None))
    assert waited_hz == [165]

    # 2. DwmFlush 成功路径（hr == 0，不应回退 time.sleep）
    slept: list[float] = []
    monkeypatch.setattr(visual_indicator.time, "sleep", lambda dt: slept.append(dt))

    dwm_calls = {"n": 0}

    class _OkDwm:
        @staticmethod
        def DwmFlush():
            dwm_calls["n"] += 1
            return 0

    c_dwm = AgentCursorOverlay()
    c_dwm._ui_shown = True
    c_dwm._ui_refresh_hz = 144
    c_dwm._wait_next_frame(SimpleNamespace(dwmapi=_OkDwm()))
    assert dwm_calls["n"] == 1
    assert slept == []
    assert c_dwm._ui_dwm_ok is True

    # 3. DwmFlush 返回非零错误码时熔断并按 refresh_hz 回退 sleep
    class _FailDwm:
        @staticmethod
        def DwmFlush():
            return -2147467259  # E_FAIL

    c_dwm._wait_next_frame(SimpleNamespace(dwmapi=_FailDwm()))
    assert c_dwm._ui_dwm_ok is False
    assert len(slept) == 1
    assert abs(slept[0] - (1.0 / 144.0)) < 1e-6


def test_compute_badge_quadrant_and_long_label_truncation():
    # 含负坐标的副屏：[-1920, 0, 0, 1080]
    neg_mon = Rect(-1920, 0, 0, 1080)
    assert compute_badge_quadrant(-1600, 300, neg_mon, scale=1.0) == "br"
    assert compute_badge_quadrant(-40, 300, neg_mon, scale=1.0) == "bl"
    assert compute_badge_quadrant(-1600, 1060, neg_mon, scale=1.0) == "tr"
    assert compute_badge_quadrant(-40, 1060, neg_mon, scale=1.0) == "tl"

    # 超长动作微标签自动截断并控制整体宽度不溢出
    from PIL import Image, ImageDraw

    long_label = '输入 "' + "这是一段非常长的中文测试文本" * 10 + '"'
    font = overlay_hud._load_ui_font(20)
    probe = ImageDraw.Draw(Image.new("RGBA", (16, 16), (0, 0, 0, 0)))
    truncated, tb = visual_indicator._truncate_badge_text(long_label, font, probe, max_text_w_2x=240)
    assert truncated.endswith("…")
    assert len(truncated) < len(long_label)
    assert (tb[2] - tb[0]) <= 240

    img_long, _ = build_agent_cursor_image(long_label, scale=1.0, pulse=False, quadrant="br")
    img_short, _ = build_agent_cursor_image("点击", scale=1.0, pulse=False, quadrant="br")
    assert img_long.width <= 260
    assert img_long.width >= img_short.width


def test_hud_font_lru_cache_hits_without_repeated_disk_probe(monkeypatch: pytest.MonkeyPatch):
    overlay_hud._load_ui_font.cache_clear()
    info0 = overlay_hud._load_ui_font.cache_info()
    assert info0.maxsize == 32
    assert info0.currsize == 0

    f1 = overlay_hud._load_ui_font(22)
    info1 = overlay_hud._load_ui_font.cache_info()
    assert info1.misses == 1
    assert info1.hits == 0

    # 命中缓存时不再触发 os.path.exists 磁盘探测
    monkeypatch.setattr(
        overlay_hud.os.path,
        "exists",
        lambda _p: (_ for _ in ()).throw(AssertionError("缓存命中不应重复探测字体磁盘路径")),
    )
    f2 = overlay_hud._load_ui_font(22)
    assert f2 is f1
    info2 = overlay_hud._load_ui_font.cache_info()
    assert info2.hits == 1
    assert info2.misses == 1


def test_agent_cursor_texture_cache_bounds_and_reuse():
    rgba_cache = visual_indicator._build_agent_cursor_cached
    bgra_cache = visual_indicator._build_agent_cursor_bgra_cached

    assert rgba_cache.cache_info().maxsize == 32
    assert bgra_cache.cache_info().maxsize == 48

    rgba_cache.cache_clear()
    bgra_cache.cache_clear()

    # 模拟 60 条不同动态输入预览文案，验证峰值缓存条目严格受限于 32 / 48
    for i in range(60):
        bgra_cache(f'输入 "preview-{i}"', 100, False, "br")

    assert rgba_cache.cache_info().currsize == 32
    assert bgra_cache.cache_info().currsize == 48

    # 验证静态移动与波纹帧依然零重复渲染（命中缓存）
    bgra_cache("点击", 100, True, "br")
    hits_before = bgra_cache.cache_info().hits
    misses_before = bgra_cache.cache_info().misses
    bgra_cache("点击", 100, True, "br")
    assert bgra_cache.cache_info().hits == hits_before + 1
    assert bgra_cache.cache_info().misses == misses_before

    rgba_hits_before = rgba_cache.cache_info().hits
    rgba_misses_before = rgba_cache.cache_info().misses
    for _ in range(5):
        rgba_cache("点击", 100, True, "br")
    assert rgba_cache.cache_info().hits == rgba_hits_before + 5
    assert rgba_cache.cache_info().misses == rgba_misses_before
