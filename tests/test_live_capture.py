"""Live 实时流屏幕高频采样与变化门控模块单元测试。"""

from __future__ import annotations

import asyncio
import base64
import io
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from agyuse import live_capture
from agyuse.frame_history import FrameHistoryStore
from agyuse.live_capture import LiveCaptureConfig, LiveFrame, LiveScreenStream


def _make_solid(
    size: tuple[int, int] = (320, 180),
    color: tuple[int, int, int] = (30, 60, 90),
) -> Image.Image:
    """构造纯色 RGB 测试图像。"""
    return Image.new("RGB", size, color)


def _make_patterned(
    size: tuple[int, int] = (640, 360),
    bg: tuple[int, int, int] = (15, 15, 15),
    fg: tuple[int, int, int] = (240, 240, 240),
    quadrant: int = 0,
) -> Image.Image:
    """构造指定象限高亮的测试图像，用于稳定触发亮度指纹变化。"""
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    half_w, half_h = w // 2, h // 2
    boxes = [
        (0, 0, half_w, half_h),
        (half_w, 0, w - 1, half_h),
        (0, half_h, half_w, h - 1),
        (half_w, half_h, w - 1, h - 1),
    ]
    draw.rectangle(boxes[quadrant % 4], fill=fg)
    return img


@pytest.mark.unit
def test_live_frame_and_config_validation() -> None:
    frame = LiveFrame(
        seq=1,
        timestamp=123.45,
        target="screen",
        jpeg_bytes=b"\xff\xd8\xff\xd9",
        width=100,
        height=50,
        diff_ratio=1.0,
        reason="initial",
        title="测试窗口",
        crop_box=(10, 20, 300, 400),
    )
    assert frame.base64_jpeg == base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii")
    assert frame.crop_box == (10, 20, 300, 400)

    cfg = LiveCaptureConfig()
    assert cfg.monitor_fps == 8.0
    assert cfg.max_emit_fps == 2.0
    assert cfg.motion_threshold == 0.015
    assert cfg.heartbeat_sec == 4.0
    assert cfg.max_dim == 1280
    assert cfg.jpeg_quality == 75

    for bad_kwargs in (
        {"target": "   "},
        {"monitor_fps": 0.5},
        {"monitor_fps": 31.0},
        {"monitor_fps": float("nan")},
        {"max_emit_fps": 0.1},
        {"max_emit_fps": 16.0},
        {"motion_threshold": -0.01},
        {"motion_threshold": 1.1},
        {"heartbeat_sec": -1.0},
        {"max_dim": 0},
        {"jpeg_quality": 0},
        {"jpeg_quality": 101},
    ):
        with pytest.raises(ValueError):
            LiveCaptureConfig(**bad_kwargs)


@pytest.mark.unit
def test_capture_once_full_and_crop_hd() -> None:
    # 构造 2000x1000 原图，并在右下区域绘制纯白块，验证 crop_box 局部高清原图裁剪
    src = Image.new("RGB", (2000, 1000), (20, 30, 40))
    draw = ImageDraw.Draw(src)
    draw.rectangle([1000, 500, 1999, 999], fill=(240, 240, 240))

    store = FrameHistoryStore(max_pages=8)
    cfg = LiveCaptureConfig(target="screen", max_dim=1000, jpeg_quality=80)
    stream = LiveScreenStream(
        cfg,
        capture_fn=lambda target: (src, f"标题-{target}"),
        history_store=store,
    )

    full = stream.capture_once(reason="initial")
    assert full.seq == 1
    assert full.reason == "initial"
    assert full.diff_ratio == 1.0
    assert full.crop_box is None
    assert (full.width, full.height) == (1000, 500)
    assert full.title == "标题-screen"
    assert store.stats()["pages"] == 1

    # 裁剪 [500, 500, 1000, 1000] 对应物理像素 1000x500（局部高清原图不被 max_dim=1000 缩放，甚至超 1000 也保留原分辨率）
    crop_frame = stream.capture_once(reason="crop", crop_box=(500, 500, 1000, 1000))
    assert crop_frame.seq == 2
    assert crop_frame.reason == "crop"
    assert crop_frame.crop_box == (500, 500, 1000, 1000)
    assert (crop_frame.width, crop_frame.height) == (1000, 500)

    decoded = Image.open(io.BytesIO(crop_frame.jpeg_bytes))
    assert decoded.size == (1000, 500)
    assert decoded.getpixel((500, 250))[0] > 200
    assert stream.get_latest_frame() == crop_frame

    with pytest.raises(ValueError):
        stream.capture_once(reason="crop", crop_box=(500, 500, 500, 900))


@pytest.mark.unit
def test_motion_gating_heartbeat_force_and_bounded_buffer() -> None:
    lock = threading.Lock()
    img_static = _make_solid((320, 180), (40, 40, 40))
    img_moved = _make_patterned((320, 180), quadrant=1)
    state = {"img": img_static, "title": "静止"}

    def fake_capture(_target: str) -> tuple[Image.Image, str]:
        with lock:
            return state["img"], state["title"]

    store = FrameHistoryStore(max_pages=8)
    cfg = LiveCaptureConfig(
        monitor_fps=30.0,
        max_emit_fps=15.0,
        motion_threshold=0.05,
        heartbeat_sec=0.0,
    )
    stream = LiveScreenStream(cfg, capture_fn=fake_capture, history_store=store)

    async def _run() -> None:
        stream.start()
        try:
            first = await stream.next_frame(timeout=1.0)
            assert first is not None
            assert first.reason == "initial"
            assert first.seq == 1

            # 静止状态下无变化且 heartbeat_sec=0，应被门控跳过而不推送新帧
            no_frame = await stream.next_frame(timeout=0.14)
            assert no_frame is None
            assert stream.stats()["skipped_frames"] >= 1

            # 请求强推一帧，应立即在下次采样推送 reason="forced"
            stream.request_force_frame()
            forced = await stream.next_frame(timeout=1.0)
            assert forced is not None
            assert forced.reason == "forced"

            # 切换画面触发 motion 关键帧
            with lock:
                state["img"] = img_moved
                state["title"] = "变化后"
            moved = await stream.next_frame(timeout=1.0)
            assert moved is not None
            assert moved.reason == "motion"
            assert moved.diff_ratio >= 0.05
            assert moved.title == "变化后"

            # 测试有界缓冲仅保留最新未读关键帧：连续制造两次变化但不立即读取
            img_q2 = _make_patterned((320, 180), quadrant=2)
            img_q3 = _make_patterned((320, 180), quadrant=3)
            with lock:
                state["img"] = img_q2
                state["title"] = "Q2"
            await asyncio.sleep(0.12)
            with lock:
                state["img"] = img_q3
                state["title"] = "Q3"
            await asyncio.sleep(0.12)

            latest_unread = await stream.next_frame(timeout=0.5)
            assert latest_unread is not None
            assert latest_unread.title == "Q3"
            # 队列不应积压旧帧 Q2
            assert await stream.next_frame(timeout=0.05) is None
        finally:
            stream.stop()

    asyncio.run(_run())
    stats = stream.stats()
    assert stats["running"] is False
    assert stats["sampled_frames"] >= stats["emitted_frames"]
    assert 0.0 <= stats["skip_ratio"] <= 1.0
    assert store.stats()["pages"] >= 2


@pytest.mark.unit
def test_heartbeat_and_max_emit_fps_rate_limit() -> None:
    counter = {"idx": 0}
    frames = [
        _make_patterned((320, 180), quadrant=0),
        _make_patterned((320, 180), quadrant=1),
        _make_patterned((320, 180), quadrant=2),
        _make_patterned((320, 180), quadrant=3),
    ]

    def changing_capture(_target: str) -> tuple[Image.Image, str]:
        idx = counter["idx"]
        counter["idx"] += 1
        return frames[idx % len(frames)], f"frame-{idx}"

    # monitor_fps=30，但 max_emit_fps=2.0（每 0.5s 最多 1 帧），验证高速变化下严格限流
    cfg = LiveCaptureConfig(
        monitor_fps=30.0,
        max_emit_fps=2.0,
        motion_threshold=0.01,
        heartbeat_sec=0.0,
    )
    stream = LiveScreenStream(cfg, capture_fn=changing_capture)
    with stream:
        time.sleep(0.32)
    stats_rl = stream.stats()
    assert stats_rl["sampled_frames"] >= 5
    # 0.32s 内以 max_emit_fps=2.0 最多发出首帧 + 1 帧
    assert stats_rl["emitted_frames"] <= 2
    assert stats_rl["skipped_frames"] >= 3

    # 验证静止画面下 heartbeat_sec 到期补帧
    static_img = _make_solid((240, 135), (60, 80, 100))
    hb_cfg = LiveCaptureConfig(
        monitor_fps=25.0,
        max_emit_fps=15.0,
        motion_threshold=0.05,
        heartbeat_sec=0.12,
    )
    hb_stream = LiveScreenStream(hb_cfg, capture_fn=lambda _t: (static_img, "静止心跳"))

    async def _check_hb() -> None:
        hb_stream.start()
        try:
            f1 = await hb_stream.next_frame(timeout=0.8)
            assert f1 is not None and f1.reason == "initial"
            f2 = await hb_stream.next_frame(timeout=0.8)
            assert f2 is not None and f2.reason == "forced"
            assert f2.diff_ratio == 0.0
        finally:
            hb_stream.stop()

    asyncio.run(_check_hb())


@pytest.mark.unit
def test_next_frame_wakes_and_returns_none_on_stop() -> None:
    static_img = _make_solid((200, 120), (50, 50, 50))
    stream = LiveScreenStream(
        LiveCaptureConfig(monitor_fps=20.0, heartbeat_sec=0.0),
        capture_fn=lambda _t: (static_img, "静止"),
    )

    async def _run() -> None:
        stream.start()
        initial = await stream.next_frame(timeout=1.0)
        assert initial is not None

        async def _stop_soon() -> None:
            await asyncio.sleep(0.06)
            stream.stop()

        stopper = asyncio.create_task(_stop_soon())
        res = await stream.next_frame(timeout=3.0)
        await stopper
        assert res is None

    asyncio.run(_run())


@pytest.mark.unit
def test_default_capture_mss_and_win32_hwnd_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Mock mss 验证默认屏幕抓图路径
    fake_img = Image.new("RGB", (64, 32), (10, 120, 220))
    raw_bgrx = fake_img.convert("RGBA").tobytes("raw", "BGRA")

    class FakeMSS:
        monitors = [
            {"left": 0, "top": 0, "width": 128, "height": 64},
            {"left": 0, "top": 0, "width": 64, "height": 32},
        ]

        def __enter__(self) -> FakeMSS:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def grab(self, _monitor: dict[str, int]) -> SimpleNamespace:
            return SimpleNamespace(size=(64, 32), bgra=raw_bgrx)

    monkeypatch.setattr(live_capture, "mss", SimpleNamespace(MSS=FakeMSS))
    stream = LiveScreenStream(LiveCaptureConfig(target="screen"))
    frame = stream.capture_once()
    assert (frame.width, frame.height) == (64, 32)
    assert frame.target == "screen"

    # 2. 在 Win32 环境下模拟 hwnd 目标命中 background_win32 与返回 None 时回退 mss
    if sys.platform == "win32":
        import agyuse.background_win32 as bg_mod

        win_img = Image.new("RGB", (80, 40), (200, 50, 30))
        monkeypatch.setattr(bg_mod, "capture_window_image", lambda hwnd: win_img)
        monkeypatch.setattr(live_capture, "_get_win32_window_title", lambda hwnd, fb: f"Win-{hwnd}")
        win_stream = LiveScreenStream(LiveCaptureConfig(target="hwnd:12345"))
        f_win = win_stream.capture_once()
        assert (f_win.width, f_win.height) == (80, 40)
        assert f_win.title == "Win-12345"

        # 当 capture_window_image 返回 None 时应安全回退 mss
        monkeypatch.setattr(bg_mod, "capture_window_image", lambda hwnd: None)
        f_fb = win_stream.capture_once()
        assert (f_fb.width, f_fb.height) == (64, 32)


@pytest.mark.unit
def test_target_resolution_active_window_process_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agyuse.background_win32 as bg_mod
    import agyuse.policy as policy_mod

    live_capture._close_tls_mss()
    screen_img = Image.new("RGB", (64, 32), (10, 20, 30))
    all_img = Image.new("RGB", (128, 32), (40, 50, 60))
    raw_screen = screen_img.convert("RGBA").tobytes("raw", "BGRA")
    raw_all = all_img.convert("RGBA").tobytes("raw", "BGRA")
    grabbed_monitors: list[int] = []

    class FakeMSS:
        monitors = [
            {"id": 0, "left": 0, "top": 0, "width": 128, "height": 32},
            {"id": 1, "left": 0, "top": 0, "width": 64, "height": 32},
        ]

        def grab(self, monitor: dict[str, int]) -> SimpleNamespace:
            grabbed_monitors.append(monitor["id"])
            if monitor["id"] == 0:
                return SimpleNamespace(size=(128, 32), bgra=raw_all)
            return SimpleNamespace(size=(64, 32), bgra=raw_screen)

        def close(self) -> None:
            return None

    monkeypatch.setattr(live_capture, "mss", SimpleNamespace(MSS=FakeMSS))
    monkeypatch.setattr(live_capture.sys, "platform", "win32")

    captured_hwnds: list[int] = []

    def fake_capture_window(hwnd: int) -> Image.Image | None:
        captured_hwnds.append(hwnd)
        if hwnd == 101:
            return Image.new("RGB", (90, 45), (100, 120, 140))
        if hwnd == 202:
            return Image.new("RGB", (110, 55), (150, 160, 170))
        return None

    monkeypatch.setattr(bg_mod, "capture_window_image", fake_capture_window)

    # 1. active_window 命中前台窗口
    monkeypatch.setattr(
        policy_mod,
        "get_foreground_window_info",
        lambda: SimpleNamespace(hwnd=101, title="前台文档"),
    )
    fg_frame = LiveScreenStream(LiveCaptureConfig(target="active_window")).capture_once()
    assert (fg_frame.width, fg_frame.height) == (90, 45)
    assert fg_frame.title == "前台文档"
    assert captured_hwnds[-1] == 101

    # 2. active_window 返回 None 或无效 hwnd 时安全回退 mss
    monkeypatch.setattr(policy_mod, "get_foreground_window_info", lambda: None)
    fg_fallback = LiveScreenStream(LiveCaptureConfig(target="active_window")).capture_once()
    assert (fg_fallback.width, fg_fallback.height) == (64, 32)
    assert grabbed_monitors[-1] == 1

    # 3. process:app.exe 匹配首个可见窗口并支持标题解析
    seen_filters: list[str | None] = []

    def fake_list_top_windows(
        include_minimized: bool = False,
        process_filter: str | None = None,
    ) -> list[SimpleNamespace]:
        assert include_minimized is False
        seen_filters.append(process_filter)
        if process_filter == "notepad.exe":
            return [
                SimpleNamespace(hwnd=202, title="无标题 - 记事本"),
                SimpleNamespace(hwnd=303, title="第二个窗口"),
            ]
        if process_filter == "broken.exe":
            return [SimpleNamespace(hwnd=999, title="抓图失败窗口")]
        return []

    monkeypatch.setattr(policy_mod, "list_top_windows", fake_list_top_windows)
    proc_frame = LiveScreenStream(LiveCaptureConfig(target="process:notepad.exe")).capture_once()
    assert seen_filters[-1] == "notepad.exe"
    assert (proc_frame.width, proc_frame.height) == (110, 55)
    assert proc_frame.title == "无标题 - 记事本"
    assert captured_hwnds[-1] == 202

    # 4. process 未匹配、空进程名或 capture_window_image 返回 None 时回退 mss
    proc_miss = LiveScreenStream(LiveCaptureConfig(target="process:missing.exe")).capture_once()
    assert (proc_miss.width, proc_miss.height) == (64, 32)

    proc_empty = LiveScreenStream(LiveCaptureConfig(target="process:   ")).capture_once()
    assert (proc_empty.width, proc_empty.height) == (64, 32)

    proc_fail = LiveScreenStream(LiveCaptureConfig(target="process:broken.exe")).capture_once()
    assert (proc_fail.width, proc_fail.height) == (64, 32)

    # 5. target="all" 走虚拟全屏 monitors[0]
    all_frame = LiveScreenStream(LiveCaptureConfig(target="all")).capture_once()
    assert (all_frame.width, all_frame.height) == (128, 32)
    assert grabbed_monitors[-1] == 0

    # 6. 非 win32 平台强制安全回退 mss
    monkeypatch.setattr(live_capture.sys, "platform", "linux")
    non_win_frame = LiveScreenStream(LiveCaptureConfig(target="active_window")).capture_once()
    assert (non_win_frame.width, non_win_frame.height) == (64, 32)
    live_capture._close_tls_mss()


@pytest.mark.unit
def test_tls_mss_reuse_and_rebuild_on_error(monkeypatch: pytest.MonkeyPatch) -> None:
    live_capture._close_tls_mss()
    img_bytes = Image.new("RGB", (48, 24), (80, 90, 100)).convert("RGBA").tobytes("raw", "BGRA")
    events: list[str] = []
    state = {"created": 0, "closed": 0, "fail_once": False}

    class TrackingMSS:
        monitors = [{"left": 0, "top": 0, "width": 48, "height": 24}]

        def __init__(self) -> None:
            state["created"] += 1
            self.instance_id = state["created"]
            events.append(f"init:{self.instance_id}")

        def grab(self, _monitor: dict[str, int]) -> SimpleNamespace:
            if state["fail_once"]:
                state["fail_once"] = False
                events.append(f"fail:{self.instance_id}")
                raise OSError("模拟 GDI DC 失效")
            events.append(f"grab:{self.instance_id}")
            return SimpleNamespace(size=(48, 24), bgra=img_bytes)

        def close(self) -> None:
            state["closed"] += 1
            events.append(f"close:{self.instance_id}")

    monkeypatch.setattr(live_capture, "mss", SimpleNamespace(MSS=TrackingMSS))
    stream = LiveScreenStream(LiveCaptureConfig(target="screen"))

    # 连续两次抓屏应复用同一个线程局部 MSS 实例
    f1 = stream.capture_once()
    f2 = stream.capture_once()
    assert (f1.width, f1.height) == (48, 24)
    assert (f2.width, f2.height) == (48, 24)
    assert state["created"] == 1
    assert state["closed"] == 0

    # 抓屏异常时应关闭旧实例并重建新实例重试成功
    state["fail_once"] = True
    f3 = stream.capture_once()
    assert (f3.width, f3.height) == (48, 24)
    assert state["created"] == 2
    assert state["closed"] == 1
    assert events == ["init:1", "grab:1", "grab:1", "fail:1", "close:1", "init:2", "grab:2"]

    live_capture._close_tls_mss()
    assert state["closed"] == 2


@pytest.mark.unit
def test_image_cleanup_ownership_and_last_diff_ratio_stats(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 默认抓屏模式下（_default_capture），capture_once 与 _sample_loop 会释放临时 Image
    closed_ids: list[int] = []
    created_imgs: list[Image.Image] = []
    toggle = {"moved": False}

    def tracking_default_capture(_target: str) -> tuple[Image.Image, str]:
        img = _make_patterned((160, 90), quadrant=1 if toggle["moved"] else 0)
        orig_close = img.close

        def _wrapped_close() -> None:
            closed_ids.append(id(img))
            orig_close()

        img.close = _wrapped_close  # type: ignore[method-assign]
        created_imgs.append(img)
        return img, "默认抓屏"

    monkeypatch.setattr(live_capture, "_default_capture", tracking_default_capture)
    default_stream = LiveScreenStream(
        LiveCaptureConfig(monitor_fps=30.0, max_emit_fps=15.0, motion_threshold=0.05, heartbeat_sec=0.0)
    )
    init_stats = default_stream.stats()
    assert isinstance(init_stats["last_diff_ratio"], float)
    assert init_stats["last_diff_ratio"] == 0.0

    # capture_once（普通帧 + crop 帧）均应释放源图
    f1 = default_stream.capture_once(reason="initial")
    assert f1.diff_ratio == 1.0
    assert default_stream.stats()["last_diff_ratio"] == 1.0
    f_crop = default_stream.capture_once(reason="crop", crop_box=(0, 0, 500, 500))
    assert f_crop.diff_ratio == 1.0
    assert default_stream.stats()["last_diff_ratio"] == 1.0
    assert len(closed_ids) == 2

    # 后台采样跳过静止帧时也应及时释放临时 Image，并将 last_diff_ratio 更新为实际低差分值
    async def _run_default_loop() -> None:
        # 先消费掉 capture_once 产生的未读帧
        stale = await default_stream.next_frame(timeout=0.1)
        assert stale is not None and stale.reason == "crop"

        default_stream.start()
        try:
            await asyncio.sleep(0.12)
            assert default_stream.stats()["skipped_frames"] >= 1
            assert default_stream.stats()["last_diff_ratio"] == 0.0

            toggle["moved"] = True
            moved = await default_stream.next_frame(timeout=1.0)
            assert moved is not None
            assert moved.reason == "motion"
            assert default_stream.stats()["last_diff_ratio"] >= 0.05
        finally:
            default_stream.stop()

    asyncio.run(_run_default_loop())
    assert len(closed_ids) == len(created_imgs)

    # 2. 自定义 capture_fn 复用同一张 Image 时，绝不能误关调用方图像
    reused_img = _make_patterned((160, 90), quadrant=0)
    reused_closed = {"count": 0}
    orig_reused_close = reused_img.close

    def _forbid_close() -> None:
        reused_closed["count"] += 1
        orig_reused_close()

    reused_img.close = _forbid_close  # type: ignore[method-assign]
    custom_stream = LiveScreenStream(
        LiveCaptureConfig(monitor_fps=25.0, heartbeat_sec=0.0),
        capture_fn=lambda _t: (reused_img, "复用图像"),
    )
    custom_stream.capture_once()
    custom_stream.capture_once()
    assert custom_stream.stats()["last_diff_ratio"] == 0.0
    assert reused_closed["count"] == 0
    orig_reused_close()
