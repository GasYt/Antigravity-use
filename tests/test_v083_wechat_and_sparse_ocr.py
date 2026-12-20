"""v0.8.3 微信/Qt 等现代自绘窗口后台点击拦截与稀疏 UIA 感知盲区 OCR 触发测试。"""

from __future__ import annotations

import pytest
from PIL import Image

import agyuse.background_win32 as bg
from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import MonitorInfo, Rect, rect_to_norm
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationStore, Observer, _has_sparse_content_area
from agyuse.policy import WindowInfo
from agyuse.uia import UiaNode


def _make_node(
    ref_id: str,
    role: str,
    name: str,
    rect: Rect,
    target_rect: Rect,
    *,
    automation_id: str = "",
) -> UiaNode:
    """构造用于单测的 UiaNode 节点。"""
    bbox = rect_to_norm(rect, target_rect)
    cx = round((bbox[0] + bbox[2]) / 2.0, 1)
    cy = round((bbox[1] + bbox[3]) / 2.0, 1)
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id=automation_id,
        bbox=bbox,
        center=[cx, cy],
        physical_rect=rect,
        enabled=True,
        focused=False,
        readonly=(role == "Text"),
        is_password=False,
        value="",
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    "cls_name",
    [
        "Qt51514QWindowIcon",
        "Qt662QWindowIcon",
        "QWidget",
        "WeChatMainWndForPC",
        "WeixinWindow",
        "FlutterView",
        "SDL_app",
    ],
)
def test_modern_non_postmessage_prefixes_match_wechat_and_qt(cls_name: str) -> None:
    """现代自绘框架类名（Qt/WeChat/Weixin/Flutter/SDL）应被识别为非 PostMessage 窗口。"""
    assert bg._is_modern_non_postmessage_class(cls_name) is True


@pytest.mark.unit
def test_background_postmessage_rejects_qt_window_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qt51514QWindowIcon 等自绘窗口调用后台 PostMessage 点击/滚轮应返回 False 以回退置前模式。"""
    monkeypatch.setattr(bg, "_is_valid_window", lambda _hwnd: True)
    monkeypatch.setattr(bg, "_is_hung_window", lambda _hwnd: False)
    monkeypatch.setattr(bg, "_get_class_name", lambda _hwnd: "Qt51514QWindowIcon")

    assert bg.background_click_postmessage(12345, 500, 400) is False
    assert bg.background_scroll_postmessage(12345, 500, 400, dy=-3) is False


@pytest.mark.unit
def test_has_sparse_content_area_wechat_hollow_vs_normal_window() -> None:
    """23 个外框/侧栏按钮 + 中心 1 个 Thumb 的微信式 UIA 树应判定为稀疏空洞窗口。"""
    target_rect = Rect(0, 0, 1000, 700)

    # 构造 23 个位于外框/顶部标题栏/左侧边栏（均在核心内容区外）的 Button 节点
    hollow_nodes: list[UiaNode] = []
    # 左侧栏 12 个按钮 (x: 10..60 < 1000*0.10=100)
    for idx in range(12):
        y1 = 60 + idx * 45
        hollow_nodes.append(
            _make_node(
                f"e{idx + 1}",
                "Button",
                f"侧栏{idx + 1}",
                Rect(10, y1, 60, y1 + 36),
                target_rect,
            )
        )
    # 顶部工具栏 11 个按钮 (y: 8..44 < 700*0.08=56)
    for idx in range(11):
        x1 = 100 + idx * 75
        hollow_nodes.append(
            _make_node(
                f"e{13 + idx}",
                "Button",
                f"顶部{idx + 1}",
                Rect(x1, 8, x1 + 60, 44),
                target_rect,
            )
        )
    # 中心 1 个 Thumb 节点（非文本/输入语义）
    hollow_nodes.append(
        _make_node("e24", "Thumb", "", Rect(480, 320, 520, 360), target_rect)
    )
    assert len(hollow_nodes) == 24
    assert _has_sparse_content_area(hollow_nodes, target_rect) is True

    # 正常包含中心输入框/文本语义节点的窗口不应判定为空洞
    normal_with_semantic = [
        *hollow_nodes,
        _make_node("e25", "Edit", "输入消息", Rect(300, 560, 800, 620), target_rect),
    ]
    assert _has_sparse_content_area(normal_with_semantic, target_rect) is False

    # 正常包含足够多核心内容区交互按钮（> 2 个）的窗口不应判定为空洞
    normal_with_core_buttons = [
        *hollow_nodes,
        _make_node("e25", "Button", "卡片A", Rect(200, 200, 350, 260), target_rect),
        _make_node("e26", "Button", "卡片B", Rect(400, 200, 550, 260), target_rect),
    ]
    assert _has_sparse_content_area(normal_with_core_buttons, target_rect) is False


@pytest.mark.unit
def test_observer_auto_ocr_triggers_on_wechat_sparse_tree_and_skips_normal(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Observer.observe(..., ocr_fallback='auto') 应对微信式稀疏空洞窗口自动融合 OCR。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(hot_cache_enabled=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    target_rect = Rect(0, 0, 1000, 700)
    win = WindowInfo(
        hwnd=5001,
        pid=9501,
        process="Weixin.exe",
        title="微信",
        rect=target_rect,
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )
    mon = MonitorInfo(0, "D1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)

    ocr_calls = {"n": 0}

    def _fake_ocr(_img: Image.Image, _rect: Rect, **_kw) -> list[UiaNode]:
        ocr_calls["n"] += 1
        return [
            _make_node(
                "o1",
                "Text",
                "文件传输助手",
                Rect(160, 140, 320, 175),
                target_rect,
                automation_id="ocr_text",
            )
        ]

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.is_native_ocr_available", lambda: True)
    monkeypatch.setattr("agyuse.observer.recognize_image_ocr", _fake_ocr)
    monkeypatch.setattr(
        "agyuse.observer._capture_pil_for_ocr",
        lambda *_a, **_kw: Image.new("RGB", (1000, 700), color="white"),
    )

    observer = Observer(
        store=ObservationStore(),
        failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"),
    )

    # 1. 微信式 23 个外框/侧栏按钮 + 中心 1 个 Thumb -> 触发 OCR 融合
    hollow_nodes: list[UiaNode] = []
    for idx in range(12):
        y1 = 60 + idx * 45
        hollow_nodes.append(
            _make_node(f"e{idx + 1}", "Button", f"侧栏{idx + 1}", Rect(10, y1, 60, y1 + 36), target_rect)
        )
    for idx in range(11):
        x1 = 100 + idx * 75
        hollow_nodes.append(
            _make_node(f"e{13 + idx}", "Button", f"顶部{idx + 1}", Rect(x1, 8, x1 + 60, 44), target_rect)
        )
    hollow_nodes.append(
        _make_node("e24", "Thumb", "", Rect(480, 320, 520, 360), target_rect)
    )

    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (hollow_nodes, False))
    payload_hollow, _ = observer.observe(target="hwnd:5001", diff=False, ocr_fallback="auto")
    assert ocr_calls["n"] == 1
    assert "文件传输助手" in payload_hollow["uia"]

    # 2. 正常具有中心语义输入框的窗口 -> 不冗余触发 OCR
    normal_nodes = [
        *hollow_nodes,
        _make_node("e25", "Edit", "消息输入框", Rect(300, 550, 820, 620), target_rect),
    ]
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (normal_nodes, False))
    payload_normal, _ = observer.observe(target="hwnd:5001", diff=False, ocr_fallback="auto")
    assert ocr_calls["n"] == 1
    assert "文件传输助手" not in payload_normal["uia"]
