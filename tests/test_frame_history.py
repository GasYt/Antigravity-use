"""纯内存屏幕历史页面指纹存档与回看模块单元测试。"""

from __future__ import annotations

import io
from concurrent.futures import ThreadPoolExecutor

import pytest
from PIL import Image, ImageDraw

from agyuse.frame_history import (
    FrameHistoryStore,
    HistoryPage,
    compute_thumb_fingerprint,
    fingerprint_diff_ratio,
)


def _make_solid_image(
    size: tuple[int, int] = (320, 180),
    color: tuple[int, int, int] | tuple[int, int, int, int] = (30, 60, 90),
    mode: str = "RGB",
) -> Image.Image:
    """构造纯色测试图像。"""
    return Image.new(mode, size, color)


def _make_striped_image(
    size: tuple[int, int] = (480, 270),
    bg: tuple[int, int, int] = (20, 20, 20),
    fg: tuple[int, int, int] = (240, 240, 240),
    horizontal: bool = True,
) -> Image.Image:
    """构造带有明显宏观明暗分区的测试图像，便于产生差异明显的网格指纹。"""
    img = Image.new("RGB", size, bg)
    draw = ImageDraw.Draw(img)
    w, h = size
    if horizontal:
        draw.rectangle([0, 0, w - 1, h // 2], fill=fg)
    else:
        draw.rectangle([0, 0, w // 2, h - 1], fill=fg)
    return img


@pytest.mark.unit
def test_compute_thumb_fingerprint_and_diff_ratio() -> None:
    img_a = _make_solid_image((640, 360), (100, 100, 100))
    img_b = _make_solid_image((640, 360), (104, 104, 104))
    img_c = _make_striped_image((640, 360), bg=(10, 10, 10), fg=(240, 240, 240))

    fp_a = compute_thumb_fingerprint(img_a)
    fp_b = compute_thumb_fingerprint(img_b)
    fp_c = compute_thumb_fingerprint(img_c)

    assert isinstance(fp_a, bytes)
    assert len(fp_a) == 48 * 27
    assert fingerprint_diff_ratio(fp_a, fp_a) == 0.0
    # 亮度差 4 <= 默认 luma_delta=6，应视为无显著差异
    assert fingerprint_diff_ratio(fp_a, fp_b) == 0.0
    assert fingerprint_diff_ratio(fp_a, fp_b, luma_delta=2) == 1.0
    assert fingerprint_diff_ratio(fp_a, fp_c) > 0.3
    # 长度不同直接返回 1.0
    assert fingerprint_diff_ratio(fp_a, b"\x00" * 10) == 1.0
    assert fingerprint_diff_ratio(b"", b"") == 0.0

    with pytest.raises(ValueError):
        compute_thumb_fingerprint(img_a, grid=(0, 27))


@pytest.mark.unit
def test_same_page_dedup_preserves_page_id_and_updates_in_place() -> None:
    store = FrameHistoryStore(max_pages=10, same_page_threshold=0.05)

    base = _make_solid_image((480, 270), (40, 40, 40))
    tweaked = base.copy()
    # 仅修改极小一块区域（模拟输入了几个字符），差异比例应远低于 0.05
    draw = ImageDraw.Draw(tweaked)
    draw.rectangle([10, 10, 16, 16], fill=(255, 255, 255))

    pid1 = store.record(base, title="编辑器 - 未保存", target="screen", now=100.0)
    pid2 = store.record(tweaked, title="编辑器 - 已输入", target="screen", now=112.5)

    assert pid1 == pid2
    assert store.stats(now=112.5)["pages"] == 1

    # 切到完全不同的页面，再回看刚才的页，检查 title/stayed_sec/ago_sec 是否正确更新
    other = _make_striped_image((480, 270), horizontal=False)
    pid3 = store.record(other, title="终端", target="screen", now=120.0)
    assert pid3 != pid1

    earlier = store.list_earlier_pages(
        current_image=other,
        current_target="screen",
        now=125.0,
    )
    assert len(earlier) == 1
    item = earlier[0]
    assert item["page_id"] == pid1
    assert item["title"] == "编辑器 - 已输入"
    assert item["target"] == "screen"
    assert item["stayed_sec"] == 12.5
    assert item["ago_sec"] == 12.5
    assert item["size"] == "480x270"

    # 验证 get_page_jpeg 返回的是更新后的图像而非最初图像
    raw = store.get_page_jpeg(pid1, now=125.0)
    assert raw is not None
    decoded = Image.open(io.BytesIO(raw))
    assert decoded.getpixel((13, 13))[0] > 150


@pytest.mark.unit
def test_different_targets_are_stored_separately() -> None:
    store = FrameHistoryStore()
    img = _make_solid_image((320, 180), (120, 120, 120))

    pid_screen = store.record(img, title="桌面", target="screen", now=10.0)
    pid_win = store.record(img, title="记事本", target="hwnd:1001", now=11.0)

    assert pid_screen != pid_win
    assert store.stats(now=11.0)["pages"] == 2

    # 以 current_target="hwnd:1001" 查询时，仅排除 hwnd:1001 的同画面，保留 screen
    earlier = store.list_earlier_pages(
        current_image=img,
        current_target="hwnd:1001",
        now=12.0,
    )
    assert [p["page_id"] for p in earlier] == [pid_screen]


@pytest.mark.unit
def test_list_earlier_pages_order_limit_and_format_summary() -> None:
    store = FrameHistoryStore(max_pages=10)
    images = [
        _make_solid_image((320, 180), (20, 20, 20)),
        _make_solid_image((320, 180), (220, 220, 220)),
        _make_striped_image((320, 180), horizontal=True),
        _make_striped_image((320, 180), horizontal=False),
    ]
    titles = ["页1", "页2\n带换行", "页3", "当前页4"]
    pids = [
        store.record(img, title=title, target="screen", now=100.0 + idx * 10.0)
        for idx, (img, title) in enumerate(zip(images, titles))
    ]

    # 排除当前页 4，且 limit=2 时应返回最近 2 条较早页面，按从旧到新排列（页2、页3）
    earlier = store.list_earlier_pages(
        current_image=images[-1],
        current_target="screen",
        limit=2,
        now=150.0,
    )
    assert [item["page_id"] for item in earlier] == [pids[1], pids[2]]

    summary = store.format_summary(
        current_image=images[-1],
        current_target="screen",
        limit=2,
        now=150.0,
    )
    lines = summary.splitlines()
    assert len(lines) == 2
    assert f"page_id={pids[1]}" in lines[0]
    assert "页2 带换行" in lines[0]
    assert f"page_id={pids[2]}" in lines[1]

    # 仅有一页且与当前画面一致时，summary 应为空字符串
    single_store = FrameHistoryStore()
    single_store.record(images[0], title="唯一页", target="screen", now=1.0)
    assert (
        single_store.format_summary(current_image=images[0], current_target="screen", now=2.0) == ""
    )


@pytest.mark.unit
def test_max_pages_eviction_and_move_to_end() -> None:
    store = FrameHistoryStore(max_pages=2)
    img1 = _make_solid_image((200, 120), (10, 10, 10))
    img2 = _make_solid_image((200, 120), (200, 200, 200))
    img3 = _make_striped_image((200, 120), horizontal=True)

    pid1 = store.record(img1, title="P1", now=1.0)
    pid2 = store.record(img2, title="P2", now=2.0)
    # 再次观测到 img1 微调，应把 pid1 移至队列末尾
    pid1_again = store.record(img1, title="P1-refresh", now=3.0)
    assert pid1_again == pid1

    # 插入第 3 个页面，容量为 2，应淘汰最旧的 pid2，而不是 pid1
    pid3 = store.record(img3, title="P3", now=4.0)

    assert store.get_page_jpeg(pid2, now=4.0) is None
    assert store.get_page_jpeg(pid1, now=4.0) is not None
    assert store.get_page_jpeg(pid3, now=4.0) is not None
    assert store.stats(now=4.0)["pages"] == 2


@pytest.mark.unit
def test_ttl_expiration_and_clear() -> None:
    store = FrameHistoryStore(ttl_sec=30.0)
    img1 = _make_solid_image((200, 120), (30, 30, 30))
    img2 = _make_solid_image((200, 120), (210, 210, 210))

    pid1 = store.record(img1, title="旧页", now=100.0)
    pid2 = store.record(img2, title="新页", now=120.0)

    # now=135.0 时 pid1 已过期 (35 > 30)，pid2 仍有效 (15 <= 30)
    assert store.get_page_jpeg(pid1, now=135.0) is None
    assert store.get_page_jpeg(pid2, now=135.0) is not None

    earlier = store.list_earlier_pages(now=135.0)
    assert [item["page_id"] for item in earlier] == [pid2]
    assert store.stats(now=135.0)["pages"] == 1

    store.clear()
    assert store.stats(now=135.0) == {
        "pages": 0,
        "total_bytes": 0,
        "max_pages": 24,
        "ttl_sec": 30.0,
    }
    assert store.get_page_jpeg(pid2, now=135.0) is None


@pytest.mark.unit
def test_jpeg_downscale_rgba_decoding_and_stats() -> None:
    store = FrameHistoryStore(max_dim=800, jpeg_quality=75)
    # 传入 RGBA 且超长边图像，验证自动转 RGB + 等比缩放 + 纯内存 JPEG 可解码
    large_rgba = _make_solid_image((2400, 1200), (80, 140, 200, 255), mode="RGBA")
    pid = store.record(large_rgba, title="超大图", now=1.0)

    jpeg_bytes = store.get_page_jpeg(pid, now=1.0)
    assert jpeg_bytes is not None
    assert jpeg_bytes.startswith(b"\xff\xd8")

    decoded = Image.open(io.BytesIO(jpeg_bytes))
    assert decoded.format == "JPEG"
    assert decoded.size == (800, 400)

    stats = store.stats(now=1.0)
    assert stats["pages"] == 1
    assert stats["total_bytes"] == len(jpeg_bytes)

    pages = store.list_earlier_pages(now=2.0)
    assert pages[0]["size"] == "800x400"


@pytest.mark.unit
def test_history_page_dataclass_fields() -> None:
    page = HistoryPage(
        page_id=1,
        title="示例",
        target="screen",
        first_seen=10.0,
        last_seen=12.0,
        fingerprint=b"\x01\x02",
        jpeg_bytes=b"\xff\xd8\xff\xd9",
        width=100,
        height=50,
    )
    assert page.page_id == 1
    assert page.width == 100
    assert page.height == 50


@pytest.mark.unit
def test_thread_safety_concurrent_record_and_read() -> None:
    store = FrameHistoryStore(max_pages=12, ttl_sec=600.0)
    imgs = [
        _make_solid_image((240, 135), (idx * 15 % 255, (idx * 45) % 255, (idx * 75) % 255))
        for idx in range(20)
    ]

    def _worker(worker_id: int) -> list[int]:
        pids: list[int] = []
        for step in range(10):
            img = imgs[(worker_id * 3 + step) % len(imgs)]
            pid = store.record(img, title=f"w{worker_id}-s{step}", target="screen")
            pids.append(pid)
            _ = store.list_earlier_pages(current_image=img, current_target="screen", limit=5)
            _ = store.get_page_jpeg(pid)
            _ = store.stats()
        return pids

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(6)))

    assert all(len(r) == 10 for r in results)
    final_stats = store.stats()
    assert 1 <= final_stats["pages"] <= 12
    assert final_stats["total_bytes"] > 0
