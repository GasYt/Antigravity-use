"""visual_guard 模块单元测试：邻域裁剪、防漂移校验、视觉反应检测与重复点击提醒。"""

from __future__ import annotations

import threading

import pytest
from PIL import Image, ImageDraw

from agyuse.visual_guard import (
    PreClickDriftGuard,
    RepeatClickTracker,
    compare_patches,
    detect_visual_reaction,
    extract_patch,
)


def _solid_image(width: int = 240, height: int = 180, color: tuple[int, int, int] = (30, 34, 42)) -> Image.Image:
    """创建指定纯色测试图像。"""
    return Image.new("RGB", (width, height), color)


def _paint_rect(
    image: Image.Image,
    box: tuple[int, int, int, int],
    color: tuple[int, int, int],
) -> Image.Image:
    """在图像副本上绘制实心矩形，用于模拟光标或控件变化。"""
    out = image.copy()
    draw = ImageDraw.Draw(out)
    draw.rectangle(box, fill=color)
    return out


@pytest.mark.unit
def test_extract_patch_boundary_clamp_and_edge_cases() -> None:
    img = _solid_image(200, 150)

    # 中心区域完整裁剪 2*60 x 2*40
    center_patch = extract_patch(img, 100, 75, half_w=60, half_h=40)
    assert center_patch.size == (120, 80)

    # 左上角边缘 clamp 到 [0, 60) x [0, 40)
    corner_patch = extract_patch(img, 0, 0, half_w=60, half_h=40)
    assert corner_patch.size == (60, 40)

    # 右下角边缘 clamp
    br_patch = extract_patch(img, 195, 145, half_w=60, half_h=40)
    assert br_patch.size == (65, 45)

    # 图像外完全无交集坐标安全返回空图
    outside_patch = extract_patch(img, -200, -200, half_w=60, half_h=40)
    assert outside_patch.size == (0, 0)

    # 空图与非法半宽高安全返回空图
    empty_img = _solid_image(0, 0)
    assert extract_patch(empty_img, 10, 10).size == (0, 0)
    assert extract_patch(img, 10, 10, half_w=0, half_h=40).size == (0, 0)
    assert extract_patch(img, float("nan"), 10).size == (0, 0)  # type: ignore[arg-type]


@pytest.mark.unit
def test_compare_patches_static_and_blinking_cursor_filtered() -> None:
    base = _solid_image(120, 80, (40, 40, 40))

    # 静止画面通过
    static_res = compare_patches(base, base.copy())
    assert static_res.changed is False
    assert static_res.changed_pixels == 0
    assert static_res.diff_ratio == 0.0
    assert static_res.total_pixels == 60 * 40

    # 模拟 2x16 闪烁文本光标（仅少量像素变化，应被阈值过滤）
    cursor_img = _paint_rect(base, (58, 32, 59, 47), (255, 255, 255))
    cursor_res = compare_patches(base, cursor_img)
    assert cursor_res.changed is False
    assert cursor_res.changed_pixels < 24
    assert cursor_res.diff_ratio < 0.05

    # 通道差在容忍范围内（<= channel_delta）也不应触发变化
    subtle_img = _solid_image(120, 80, (55, 55, 55))
    subtle_res = compare_patches(base, subtle_img, channel_delta=20)
    assert subtle_res.changed is False
    assert subtle_res.changed_pixels == 0


@pytest.mark.unit
def test_compare_patches_size_mismatch_and_real_change() -> None:
    before = _solid_image(120, 80, (30, 30, 30))
    # 尺寸不一致但内容一致，resize 对齐后应判定未变化
    same_content_diff_size = _solid_image(100, 60, (30, 30, 30))
    aligned_res = compare_patches(before, same_content_diff_size)
    assert aligned_res.changed is False

    # 局部明显突变（例如弹出按钮或文字块 40x30）应判定为变化
    changed_img = _paint_rect(before, (20, 20, 60, 50), (240, 90, 40))
    diff_res = compare_patches(before, changed_img)
    assert diff_res.changed is True
    assert diff_res.changed_pixels >= 24
    assert diff_res.diff_ratio >= 0.05


@pytest.mark.unit
def test_pre_click_drift_guard_insist_and_timeout() -> None:
    guard = PreClickDriftGuard()
    before = _solid_image(300, 240, (25, 30, 35))

    # 1. 静止邻域直接放行
    res_ok = guard.check("win:1", before, before.copy(), cx=150, cy=120, now=100.0)
    assert res_ok.allow is True
    assert res_ok.stale is False
    assert res_ok.insisted is False
    assert res_ok.diff.changed is False

    # 2. 局部发生突变 -> 首次拦截并记录退回时间戳
    drifted = _paint_rect(before, (120, 95, 185, 145), (255, 220, 40))
    res_block = guard.check(
        "win:1",
        before,
        drifted,
        cx=150,
        cy=120,
        insist_window_sec=8.0,
        now=100.0,
    )
    assert res_block.allow is False
    assert res_block.stale is True
    assert res_block.insisted is False
    assert res_block.reason == "target_area_changed"
    assert res_block.diff.changed is True

    # 3. insist_window_sec 内再次请求 -> 自动 insist 放行并清除退回记录
    res_insist = guard.check(
        "win:1",
        before,
        drifted,
        cx=150,
        cy=120,
        insist_window_sec=8.0,
        now=105.0,
    )
    assert res_insist.allow is True
    assert res_insist.stale is True
    assert res_insist.insisted is True

    # 4. 退回记录已被清除，若再次发生漂移应重新拦截（不会永久放行）
    res_reblock = guard.check(
        "win:1",
        before,
        drifted,
        cx=150,
        cy=120,
        insist_window_sec=8.0,
        now=106.0,
    )
    assert res_reblock.allow is False
    assert res_reblock.stale is True
    assert res_reblock.insisted is False
    assert res_reblock.reason == "target_area_changed"

    # 5. 超出 insist_window_sec 后再次请求 -> 超时重新拦截并刷新时间戳
    res_expired = guard.check(
        "win:1",
        before,
        drifted,
        cx=150,
        cy=120,
        insist_window_sec=8.0,
        now=115.0,
    )
    assert res_expired.allow is False
    assert res_expired.stale is True
    assert res_expired.insisted is False
    assert res_expired.reason == "target_area_changed"


@pytest.mark.unit
def test_detect_visual_reaction_local_and_fullscreen() -> None:
    before = _solid_image(1280, 720, (20, 25, 30))

    # 目标周围无变化（仅远离目标的角落发生变化，局部检测应为 False）
    far_change = _paint_rect(before, (10, 10, 180, 150), (255, 255, 255))
    local_none = detect_visual_reaction(before, far_change, cx=900, cy=500, half_w=80, half_h=60)
    assert local_none.changed is False

    # 目标周围产生弹窗/高亮变化，局部检测为 True
    near_change = _paint_rect(before, (860, 470, 960, 540), (60, 180, 255))
    local_hit = detect_visual_reaction(before, near_change, cx=900, cy=500, half_w=80, half_h=60)
    assert local_hit.changed is True

    # 全图缩放采样：无坐标时检测全局变化
    global_none = detect_visual_reaction(before, before.copy())
    assert global_none.changed is False

    # 全图显著弹窗变化（超过 5% 区域）
    global_dialog = _paint_rect(before, (400, 180, 880, 540), (240, 240, 245))
    global_hit = detect_visual_reaction(before, global_dialog)
    assert global_hit.changed is True


@pytest.mark.unit
def test_repeat_click_tracker_warning_reset_and_window() -> None:
    tracker = RepeatClickTracker()

    # 第 1 次点击无视觉变化：不告警
    h1 = tracker.record_click("app:demo", 100, 200, visual_changed=False, now=10.0)
    assert h1.same_spot_count == 1
    assert h1.no_effect_streak == 1
    assert h1.warning is None

    # 第 2 次点击邻近坐标（距离 <= 24）且无变化：触发中文告警
    h2 = tracker.record_click("app:demo", 110, 208, visual_changed=False, now=12.0)
    assert h2.same_spot_count == 2
    assert h2.no_effect_streak == 2
    assert h2.warning is not None
    assert "2 次" in h2.warning

    # 第 3 次点击仍然无变化：streak 递增
    h3 = tracker.record_click("app:demo", 102, 198, visual_changed=False, now=14.0)
    assert h3.same_spot_count == 3
    assert h3.no_effect_streak == 3
    assert h3.warning is not None
    assert "3 次" in h3.warning

    # 第 4 次点击产生了视觉变化：重置 no_effect_streak 与 warning
    h4 = tracker.record_click("app:demo", 100, 200, visual_changed=True, now=15.0)
    assert h4.same_spot_count == 4
    assert h4.no_effect_streak == 0
    assert h4.warning is None

    # 有反应之后再次点击无变化 1 次：streak 从 1 重新起算，不触发告警
    h5 = tracker.record_click("app:demo", 100, 200, visual_changed=False, now=16.0)
    assert h5.no_effect_streak == 1
    assert h5.warning is None

    # 超过时间窗口后，旧记录滑出，重新从 1 开始计数
    h6 = tracker.record_click("app:demo", 100, 200, visual_changed=False, window_sec=15.0, now=40.0)
    assert h6.same_spot_count == 1
    assert h6.no_effect_streak == 1
    assert h6.warning is None


@pytest.mark.unit
def test_thread_safety_smoke() -> None:
    guard = PreClickDriftGuard()
    tracker = RepeatClickTracker()
    base = _solid_image(160, 120, (10, 20, 30))
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            for step in range(20):
                guard.check(f"k:{idx % 3}", base, base, 80, 60, now=float(step))
                tracker.record_click(f"k:{idx % 3}", 80, 60, visual_changed=(step % 4 == 0), now=float(step))
        except BaseException as exc:  # pragma: no cover - 仅失败时捕获
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
