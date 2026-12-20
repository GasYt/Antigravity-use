"""v0.7.0 原生零依赖 OCR 引擎单元测试（零桌面副作用，跨平台 Mock 验证）。"""

from __future__ import annotations

import builtins
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from PIL import Image

import agyuse.ocr as ocr_mod
from agyuse.dpi import Rect
from agyuse.ocr import (
    CREATE_NO_WINDOW,
    _macos_bbox_to_top_left_pixels,
    _parse_ocr_json_output,
    _run_macos_vision_ocr,
    _run_windows_winrt_ocr,
    is_native_ocr_available,
    merge_uia_and_ocr_nodes,
    recognize_image_ocr,
)
from agyuse.uia import UiaNode, find_matching_uia_node


def _make_uia_node(
    ref_id: str,
    role: str,
    name: str,
    rect: Rect,
    *,
    value: str = "",
    automation_id: str = "",
    enabled: bool = True,
) -> UiaNode:
    target = Rect(0, 0, 1920, 1080)
    from agyuse.dpi import rect_to_norm

    bbox = rect_to_norm(rect, target)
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
        enabled=enabled,
        focused=False,
        readonly=(role == "Text"),
        is_password=False,
        value=value,
    )


@pytest.mark.unit
def test_recognize_image_ocr_scales_back_to_target_rect() -> None:
    """缩放后的截图经 OCR 识别后应按比例准确回映到多屏全局物理 target_rect。"""
    img = Image.new("RGB", (960, 540), color="white")
    # 模拟副屏 1920x1080 区域（图像被缩小了 2 倍）
    target_rect = Rect(1920, 100, 3840, 1180)

    def fake_backend(_im: Image.Image, timeout_sec: float = 2.0) -> list[dict]:
        assert timeout_sec == 1.5
        return [
            {"text": "开始游戏", "x": 100, "y": 50, "w": 200, "h": 40},
            {"text": "系统设置", "x": 400, "y": 250, "w": 160, "h": 30},
        ]

    nodes = recognize_image_ocr(
        img,
        target_rect,
        start_index=3,
        timeout_sec=1.5,
        backend_fn=fake_backend,
    )
    assert len(nodes) == 2
    n1, n2 = nodes
    assert n1.ref_id == "o3"
    assert n2.ref_id == "o4"
    assert n1.role == "Text"
    assert n1.automation_id == "ocr_text"
    assert n1.readonly is True
    assert n1.enabled is True
    assert n1.is_password is False
    assert n1.value == ""

    # 2x 缩放 + (1920, 100) 全局偏移
    assert n1.physical_rect == Rect(2120, 200, 2520, 280)
    assert n2.physical_rect == Rect(2720, 600, 3040, 660)
    assert 0.0 <= n1.center[0] <= 1000.0
    assert 0.0 <= n1.center[1] <= 1000.0


@pytest.mark.unit
def test_ocr_compact_dsl_and_dynamic_selector_matching() -> None:
    """OCR 节点应生成 o* 紧凑单行 DSL，并兼容 find_matching_uia_node 动态选择器。"""
    img = Image.new("RGB", (1000, 1000), color="white")
    target_rect = Rect(0, 0, 1000, 1000)

    nodes = recognize_image_ocr(
        img,
        target_rect,
        backend_fn=lambda _im: [
            {"text": "确认提交", "x": 450, "y": 280, "w": 100, "h": 40},
            {"text": "取消操作", "x": 200, "y": 280, "w": 100, "h": 40},
        ],
    )
    line = nodes[0].to_compact_line()
    assert line.startswith('o1 Text "确认提交" [')
    assert "id=ocr_text" in line
    assert "#ro" in line

    hit = find_matching_uia_node(
        nodes,
        match_name="*提交*",
        match_role="Text",
        match_automation_id="ocr_text",
    )
    assert hit is not None
    assert hit.ref_id == "o1"
    assert hit.name == "确认提交"


@pytest.mark.unit
def test_recognize_image_ocr_password_mask_sanitization_and_resilience() -> None:
    """疑似密码掩码字符（全 •/*）应被清洗过滤，且后端异常时安全返回空列表。"""
    img = Image.new("RGB", (500, 300), color="white")
    target_rect = Rect(0, 0, 500, 300)

    nodes = recognize_image_ocr(
        img,
        target_rect,
        max_items=2,
        min_text_len=2,
        backend_fn=lambda _im: [
            {"text": "••••••", "x": 10, "y": 10, "w": 80, "h": 20},
            {"text": "******", "x": 10, "y": 40, "w": 80, "h": 20},
            {"text": "A", "x": 10, "y": 70, "w": 20, "h": 20},  # 低于 min_text_len=2
            {"text": "有效按钮", "x": 10, "y": 100, "w": 90, "h": 30},
            {"text": "第二项", "x": 10, "y": 140, "w": 80, "h": 30},
            {"text": "超出上限项", "x": 10, "y": 180, "w": 80, "h": 30},
        ],
    )
    assert [n.name for n in nodes] == ["有效按钮", "第二项"]
    assert [n.ref_id for n in nodes] == ["o1", "o2"]

    def broken_backend(_im: Image.Image) -> list[dict]:
        raise RuntimeError("boom")

    assert recognize_image_ocr(img, target_rect, backend_fn=broken_backend) == []


@pytest.mark.unit
def test_merge_uia_and_ocr_nodes_dedup_logic() -> None:
    """验证 IoU >= 0.45 与中心点落在同名交互控件内部的去重逻辑及 UIA 优先顺序。"""
    uia_nodes = [
        # e1: 大内边距按钮，OCR 在其中心附近识别出相同文本（IoU < 0.45）
        _make_uia_node("e1", "Button", "确定", Rect(100, 100, 300, 180)),
        # e2: 与 OCR 框高度重合（IoU >= 0.45）
        _make_uia_node("e2", "Button", "Submit", Rect(100, 220, 220, 260)),
        # e3: 含 value 的输入框
        _make_uia_node("e3", "Edit", "搜索框", Rect(100, 300, 400, 340), value="hello world"),
        # e4: 无文本的交互按钮，应保留覆盖在其上的 OCR 文本
        _make_uia_node("e4", "Button", "", Rect(500, 100, 620, 140)),
    ]

    ocr_nodes = [
        # 命中 center_inside_skip
        _make_uia_node("o1", "Text", "确定", Rect(175, 130, 225, 150), automation_id="ocr_text"),
        # 命中 IoU >= 0.45
        _make_uia_node("o2", "Text", "Subm1t", Rect(105, 222, 215, 258), automation_id="ocr_text"),
        # 命中 value 中心重合
        _make_uia_node("o3", "Text", "hello world", Rect(120, 310, 260, 330), automation_id="ocr_text"),
        # e1 内部右上角无关角标文本（文本不重合且 IoU 小）-> 应保留
        _make_uia_node("o4", "Text", "99+", Rect(265, 105, 295, 125), automation_id="ocr_text"),
        # 落在无名按钮 e4 上 -> 应保留以补充语义
        _make_uia_node("o5", "Text", "立即登录", Rect(510, 105, 610, 135), automation_id="ocr_text"),
        # 完全独立 Canvas 文本 -> 应保留
        _make_uia_node("o6", "Text", "Canvas文本", Rect(700, 400, 820, 430), automation_id="ocr_text"),
    ]

    merged = merge_uia_and_ocr_nodes(uia_nodes, ocr_nodes, iou_threshold=0.45, center_inside_skip=True)
    assert [n.ref_id for n in merged] == ["e1", "e2", "e3", "e4", "o4", "o5", "o6"]

    # 关闭 center_inside_skip 时，低 IoU 的 o1 不再被中心包含规则剔除
    merged_no_center = merge_uia_and_ocr_nodes(
        uia_nodes, [ocr_nodes[0], ocr_nodes[1]], iou_threshold=0.45, center_inside_skip=False
    )
    assert [n.ref_id for n in merged_no_center] == ["e1", "e2", "e3", "e4", "o1"]


@pytest.mark.unit
def test_windows_winrt_ocr_powershell_json_and_temp_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mock subprocess.run 验证 PowerShell WinRT JSON 解析、标志位与临时文件必删。"""
    img = Image.new("RGB", (320, 180), color="white")
    captured: dict = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        # 验证调用时刻临时 PNG 文件确实已落盘
        ps_text = cmd[-1]
        assert "-NoProfile" in cmd
        assert "-NonInteractive" in cmd
        assert "$env:AGYUSE_OCR_IMAGE_PATH" in ps_text
        assert "__IMAGE_PATH__" not in ps_text
        assert "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8" in ps_text
        env = kwargs.get("env")
        assert env is not None
        assert env["AGYUSE_OCR_IMAGE_PATH"] not in ps_text
        assert os.path.exists(env["AGYUSE_OCR_IMAGE_PATH"])
        # 单对象输出（模拟 PowerShell 5.1 单元素数组 ConvertTo-Json 行为）+ 前置噪声
        stdout = '\ufeffWARNING: profile\n{"text": "确定", "x": 12, "y": 24, "w": 64, "h": 28}'
        assert "Windows.Media.Ocr.OcrEngine" in ps_text
        return SimpleNamespace(returncode=0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    created_paths: list[str] = []
    orig_ntf = ocr_mod.tempfile.NamedTemporaryFile

    def spy_ntf(*args, **kwargs):
        tf = orig_ntf(*args, **kwargs)
        created_paths.append(tf.name)
        return tf

    monkeypatch.setattr(ocr_mod.tempfile, "NamedTemporaryFile", spy_ntf)

    items = _run_windows_winrt_ocr(img, timeout_sec=1.8)
    assert items == [{"text": "确定", "x": 12.0, "y": 24.0, "w": 64.0, "h": 28.0}]
    assert captured["kwargs"]["timeout"] == 1.8
    if sys.platform == "win32":
        assert captured["kwargs"]["creationflags"] == CREATE_NO_WINDOW
    assert len(created_paths) == 1
    assert not os.path.exists(created_paths[0])


@pytest.mark.unit
def test_windows_winrt_ocr_timeout_and_error_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PowerShell 超时或返回非零退出码/非法 JSON 时安全降级为 [] 且清理临时文件。"""
    img = Image.new("RGB", (200, 100), color="white")
    created_paths: list[str] = []
    orig_ntf = ocr_mod.tempfile.NamedTemporaryFile

    def spy_ntf(*args, **kwargs):
        tf = orig_ntf(*args, **kwargs)
        created_paths.append(tf.name)
        return tf

    monkeypatch.setattr(ocr_mod.tempfile, "NamedTemporaryFile", spy_ntf)

    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs.get("timeout", 2.0))

    monkeypatch.setattr(subprocess, "run", timeout_run)
    assert _run_windows_winrt_ocr(img, timeout_sec=0.5) == []
    assert created_paths and not os.path.exists(created_paths[-1])

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="err"),
    )
    assert _run_windows_winrt_ocr(img) == []

    assert _parse_ocr_json_output("not-json-at-all") == []


@pytest.mark.unit
def test_macos_vision_ocr_coord_flip_and_missing_module_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 macOS Vision 左下原点归一化坐标系翻转及缺包安全降级。"""
    # 1) 纯几何坐标翻转测试（1000x500 图像，底部 0.7、高度 0.2 -> 顶部 1-(0.7+0.2)=0.1 -> y=50, h=100）
    x, y, w, h = _macos_bbox_to_top_left_pixels(0.1, 0.7, 0.3, 0.2, 1000, 500)
    assert (x, y, w, h) == pytest.approx((100.0, 50.0, 300.0, 100.0))

    # 2) Mock PyObjC Vision 模块端到端验证
    class FakeCandidate:
        def __init__(self, text: str) -> None:
            self._text = text

        def string(self) -> str:
            return self._text

    class FakeObs:
        def __init__(self, text: str, bx: float, by: float, bw: float, bh: float) -> None:
            self._text = text
            self._box = SimpleNamespace(
                origin=SimpleNamespace(x=bx, y=by),
                size=SimpleNamespace(width=bw, height=bh),
            )

        def topCandidates_(self, _n: int):
            return [FakeCandidate(self._text)]

        def boundingBox(self):
            return self._box

    class FakeRequest:
        def setRecognitionLanguages_(self, langs):
            self.langs = langs

        def setRecognitionLevel_(self, level):
            self.level = level

        def setUsesLanguageCorrection_(self, flag):
            self.corr = flag

        def results(self):
            return [FakeObs("菜单栏", 0.1, 0.7, 0.3, 0.2)]

    class FakeRequestCls:
        @staticmethod
        def alloc():
            return SimpleNamespace(init=lambda: FakeRequest())

    class FakeHandler:
        def performRequests_error_(self, _reqs, _err):
            return (True, None)

    class FakeHandlerCls:
        @staticmethod
        def alloc():
            return SimpleNamespace(initWithData_options_=lambda _data, _opts: FakeHandler())

    fake_vision = SimpleNamespace(
        VNRecognizeTextRequest=FakeRequestCls,
        VNImageRequestHandler=FakeHandlerCls,
        VNRequestTextRecognitionLevelAccurate=1,
    )

    img = Image.new("RGB", (1000, 500), color="white")
    monkeypatch.setitem(sys.modules, "Vision", fake_vision)
    items = _run_macos_vision_ocr(img)
    assert len(items) == 1
    assert items[0]["text"] == "菜单栏"
    assert (items[0]["x"], items[0]["y"], items[0]["w"], items[0]["h"]) == pytest.approx(
        (100.0, 50.0, 300.0, 100.0)
    )

    # 3) 模拟缺失 Vision 模块时安全返回 []
    monkeypatch.delitem(sys.modules, "Vision", raising=False)
    real_import = builtins.__import__

    def no_vision_import(name, *args, **kwargs):
        if name == "Vision":
            raise ModuleNotFoundError("No module named 'Vision'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_vision_import)
    monkeypatch.setattr(
        ocr_mod.importlib,
        "import_module",
        lambda name: (_ for _ in ()).throw(ModuleNotFoundError(name)) if name == "Vision" else real_import(name),
    )
    assert _run_macos_vision_ocr(img) == []


@pytest.mark.unit
def test_is_native_ocr_available_cross_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证跨平台原生 OCR 可用性探测函数。"""
    monkeypatch.setattr(ocr_mod.sys, "platform", "linux")
    assert is_native_ocr_available() is False

    monkeypatch.setattr(ocr_mod.sys, "platform", "win32")
    monkeypatch.setattr(ocr_mod.shutil, "which", lambda name: "C:\\Windows\\powershell.exe" if "powershell" in name else None)
    assert is_native_ocr_available() is True

    monkeypatch.setattr(ocr_mod.shutil, "which", lambda _name: None)
    assert is_native_ocr_available() is False

    monkeypatch.setattr(ocr_mod.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "Vision", SimpleNamespace())
    assert is_native_ocr_available() is True


@pytest.mark.unit
def test_windows_winrt_ocr_special_path_env_isolation_and_unlink_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """含空格/中文/单引号/注入载荷的临时路径经环境变量传递，且 unlink 抛 PermissionError 不外泄。"""
    img = Image.new("RGB", (160, 80), color="white")
    tricky_path = r"C:\Users\O'Connor 测试;whoami\Temp\a'$(id).png"
    captured: dict = {}

    class _FakeTempFile:
        def __init__(self) -> None:
            self.name = tricky_path

        def __enter__(self) -> _FakeTempFile:
            return self

        def __exit__(self, *_exc) -> None:
            pass

    monkeypatch.setattr(ocr_mod.tempfile, "NamedTemporaryFile", lambda **_kw: _FakeTempFile())
    monkeypatch.setattr(img, "save", lambda path, format="PNG": None)

    def _timeout_and_capture(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["env"] = kwargs.get("env")
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=0.2)

    unlink_calls: list[str] = []

    def _locked_unlink(path: str) -> None:
        unlink_calls.append(path)
        raise PermissionError("file still locked")

    monkeypatch.setattr(subprocess, "run", _timeout_and_capture)
    monkeypatch.setattr(ocr_mod.os, "unlink", _locked_unlink)

    assert _run_windows_winrt_ocr(img, timeout_sec=0.2) == []
    assert captured["env"]["AGYUSE_OCR_IMAGE_PATH"] == tricky_path
    assert "O'Connor" not in captured["cmd"][-1]
    assert "whoami" not in captured["cmd"][-1]
    assert "$env:AGYUSE_OCR_IMAGE_PATH" in captured["cmd"][-1]
    assert unlink_calls == [tricky_path]


@pytest.mark.unit
def test_observer_ocr_auto_threshold_only_triggers_when_uia_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """ocr_fallback='auto' 仅在 UIA 节点数为 0 时触发，1~2 个真实按钮弹窗不冷启动 OCR。"""
    from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
    from agyuse.dpi import MonitorInfo
    from agyuse.failsafe import FailsafeMonitor
    from agyuse.observer import ObservationStore, Observer
    from agyuse.policy import WindowInfo

    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(hot_cache_enabled=False), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    win = WindowInfo(
        hwnd=4001,
        pid=9001,
        process="dialog.exe",
        title="Confirm",
        rect=Rect(0, 0, 400, 200),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )
    mon = MonitorInfo(0, "D1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)
    ocr_calls = {"n": 0}

    def _fake_ocr(_img: Image.Image, _rect: Rect, **_kw):
        ocr_calls["n"] += 1
        return [_make_uia_node("o1", "Text", "补充说明", Rect(20, 20, 120, 50), automation_id="ocr_text")]

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.is_native_ocr_available", lambda: True)
    monkeypatch.setattr("agyuse.observer.recognize_image_ocr", _fake_ocr)
    monkeypatch.setattr(
        "agyuse.observer._capture_pil_for_ocr",
        lambda *_a, **_kw: Image.new("RGB", (400, 200), color="white"),
    )

    observer = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))

    # 1~2 个真实交互按钮（如确认/取消弹窗）-> auto 不得触发 OCR
    one_node = [_make_uia_node("e1", "Button", "确定", Rect(100, 120, 180, 160))]
    two_nodes = [
        _make_uia_node("e1", "Button", "确定", Rect(100, 120, 180, 160)),
        _make_uia_node("e2", "Button", "取消", Rect(200, 120, 280, 160)),
    ]
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (one_node, False))
    observer.observe(target="hwnd:4001", ocr_fallback="auto")
    assert ocr_calls["n"] == 0

    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (two_nodes, False))
    observer.observe(target="hwnd:4001", ocr_fallback="auto")
    assert ocr_calls["n"] == 0

    # 显式 always 即使存在 2 个节点也应叠加 OCR
    p_always, _ = observer.observe(target="hwnd:4001", diff=False, ocr_fallback="always")
    assert ocr_calls["n"] == 1
    assert "补充说明" in p_always["uia"]

    # 真正空 UIA 树 (len == 0) -> auto 触发 OCR
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))
    p_empty, _ = observer.observe(target="hwnd:4001", diff=False, ocr_fallback="auto")
    assert ocr_calls["n"] == 2
    assert "补充说明" in p_empty["uia"]
