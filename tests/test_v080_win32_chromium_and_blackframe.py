"""v0.8.0 Windows Chromium 惰性 UIA 唤醒、macOS 弹出菜单委托与 PrintWindow 黑帧回退测试。"""

from __future__ import annotations

import ctypes
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image, ImageDraw

from agyuse import background_win32 as bg
from agyuse import uia
from agyuse.dpi import Rect


def _make_fake_user32_and_gdi32_for_capture(*, fg_hwnd: int = 0):
    user32 = MagicMock()
    gdi32 = MagicMock()

    user32.IsWindow.return_value = 1
    user32.IsWindowVisible.return_value = 1
    user32.IsIconic.return_value = 0
    user32.GetForegroundWindow.return_value = fg_hwnd

    def _get_window_rect(_hwnd, rect_ptr):
        rect_obj = ctypes.cast(rect_ptr, ctypes.POINTER(bg.RECT)).contents
        rect_obj.left = 100
        rect_obj.top = 50
        rect_obj.right = 900
        rect_obj.bottom = 650
        return 1

    user32.GetWindowRect.side_effect = _get_window_rect
    user32.GetDC.return_value = 111
    user32.ReleaseDC.return_value = 1
    user32.PrintWindow.return_value = 1

    gdi32.CreateCompatibleDC.return_value = 222
    gdi32.CreateCompatibleBitmap.return_value = 333
    gdi32.SelectObject.return_value = 444
    gdi32.DeleteObject.return_value = 1
    gdi32.DeleteDC.return_value = 1
    return user32, gdi32


@pytest.mark.unit
def test_is_blank_or_black_frame_detects_black_near_black_and_transparent() -> None:
    all_black = Image.new("RGB", (640, 480), (0, 0, 0))
    near_black = Image.new("RGB", (640, 480), (2, 2, 2))
    noisy_black = Image.new("RGB", (320, 240), (0, 0, 0))
    noisy_black.putpixel((10, 10), (10, 10, 10))
    transparent_rgba = Image.new("RGBA", (200, 150), (255, 255, 255, 0))

    assert bg.is_blank_or_black_frame(all_black) is True
    assert bg.is_blank_or_black_frame(near_black) is True
    assert bg.is_blank_or_black_frame(noisy_black) is True
    assert bg.is_blank_or_black_frame(transparent_rgba) is True


@pytest.mark.unit
def test_is_blank_or_black_frame_preserves_white_and_dark_mode_apps() -> None:
    pure_white = Image.new("RGB", (640, 480), (255, 255, 255))
    solid_vscode_dark = Image.new("RGB", (640, 480), (30, 30, 30))

    # 真实 #121212 暗黑模式带微弱边框与文字线条
    dark_mode_ui = Image.new("RGB", (640, 480), (18, 18, 18))
    draw = ImageDraw.Draw(dark_mode_ui)
    draw.rectangle([4, 4, 635, 475], outline=(42, 42, 42), width=2)
    draw.rectangle([20, 40, 300, 64], fill=(140, 140, 140))

    assert bg.is_blank_or_black_frame(pure_white) is False
    assert bg.is_blank_or_black_frame(solid_vscode_dark) is False
    assert bg.is_blank_or_black_frame(dark_mode_ui) is False


@pytest.mark.win32_mock
def test_printwindow_near_black_frame_falls_back_to_pw_default() -> None:
    user32, gdi32 = _make_fake_user32_and_gdi32_for_capture(fg_hwnd=9999)
    near_black = Image.new("RGB", (800, 600), (2, 2, 2))
    good_img = Image.new("RGB", (800, 600), (30, 30, 30))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32), create=True),
        patch.object(bg, "is_rtl_window", return_value=False),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[near_black, good_img]),
    ):
        img = bg.capture_window_image(1234)

    assert img is good_img
    flags_called = [call.args[2] for call in user32.PrintWindow.call_args_list]
    assert flags_called == [bg.PW_RENDERFULLCONTENT, bg.PW_DEFAULT]


@pytest.mark.win32_mock
def test_printwindow_double_black_foreground_falls_back_to_mss() -> None:
    user32, gdi32 = _make_fake_user32_and_gdi32_for_capture(fg_hwnd=1234)
    black_img_1 = Image.new("RGB", (800, 600), (0, 0, 0))
    black_img_2 = Image.new("RGB", (800, 600), (0, 0, 0))
    closed: list[str] = []
    orig_close_1 = black_img_1.close
    orig_close_2 = black_img_2.close
    black_img_1.close = lambda: (closed.append("first"), orig_close_1())  # type: ignore[method-assign]
    black_img_2.close = lambda: (closed.append("second"), orig_close_2())  # type: ignore[method-assign]

    # 构造 BGRX 伪造 mss 截图帧（蓝色通道=200, 绿色=100, 红色=50 -> RGB=(50, 100, 200)）
    fake_bgra = bytes([200, 100, 50, 255]) * (800 * 600)
    fake_shot = SimpleNamespace(size=(800, 600), bgra=fake_bgra)
    fake_sct = MagicMock()
    fake_sct.grab.return_value = fake_shot
    fake_sct.__enter__.return_value = fake_sct
    fake_sct.__exit__.return_value = False
    fake_mss_mod = SimpleNamespace(mss=MagicMock(return_value=fake_sct))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32), create=True),
        patch.object(bg, "is_rtl_window", return_value=False),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[black_img_1, black_img_2]),
        patch.object(bg, "mss", fake_mss_mod),
    ):
        img = bg.capture_window_image(1234)

    assert img is not None
    assert img.size == (800, 600)
    assert img.getpixel((10, 10)) == (50, 100, 200)
    assert closed == ["first", "second"]
    img.close()
    fake_sct.grab.assert_called_once_with({"left": 100, "top": 50, "width": 800, "height": 600})
    flags_called = [call.args[2] for call in user32.PrintWindow.call_args_list]
    assert flags_called == [bg.PW_RENDERFULLCONTENT, bg.PW_DEFAULT]


@pytest.mark.win32_mock
def test_printwindow_double_black_background_does_not_use_mss() -> None:
    user32, gdi32 = _make_fake_user32_and_gdi32_for_capture(fg_hwnd=9999)
    black_img_1 = Image.new("RGB", (800, 600), (0, 0, 0))
    black_img_2 = Image.new("RGB", (800, 600), (0, 0, 0))
    fake_mss_mod = SimpleNamespace(mss=MagicMock())

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32), create=True),
        patch.object(bg, "is_rtl_window", return_value=False),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[black_img_1, black_img_2]),
        patch.object(bg, "mss", fake_mss_mod),
    ):
        assert bg.capture_window_printwindow(1234) is None

    fake_mss_mod.mss.assert_not_called()


@pytest.mark.win32_mock
def test_wake_chromium_accessibility_sends_wm_getobject_and_oleacc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia.sys, "platform", "win32")

    class_map = {
        1000: "Chrome_WidgetWin_1",
        1001: "Intermediate D3D Window",
        1002: "Chrome_RenderWidgetHostHWND",
        2000: "Notepad",
    }

    fake_user32 = MagicMock()

    def _get_class_name(hwnd, buf, _max_len):
        name = class_map.get(int(hwnd), "")
        buf.value = name
        return len(name)

    def _enum_children(hwnd, cb, lparam):
        if int(hwnd) == 1000:
            cb(1001, lparam)
            cb(1002, lparam)
        return 1

    fake_user32.GetClassNameW.side_effect = _get_class_name
    fake_user32.EnumChildWindows.side_effect = _enum_children
    fake_user32.SendMessageTimeoutW.return_value = 1

    fake_oleacc = MagicMock()
    fake_oleacc.AccessibleObjectFromWindow.return_value = 0

    with patch("ctypes.windll", SimpleNamespace(user32=fake_user32, oleacc=fake_oleacc), create=True):
        assert uia.wake_chromium_accessibility(1000) is True
        sent_targets = [c.args[0] for c in fake_user32.SendMessageTimeoutW.call_args_list]
        assert sent_targets == [1000, 1002]
        for c in fake_user32.SendMessageTimeoutW.call_args_list:
            assert c.args[1] == uia.WM_GETOBJECT
            assert c.args[2] == 0
            assert c.args[3] == uia.OBJID_CLIENT
            assert c.args[4] == uia.SMTO_ABORTIFHUNG
            assert c.args[5] == 60
        acc_targets = [c.args[0] for c in fake_oleacc.AccessibleObjectFromWindow.call_args_list]
        assert acc_targets == [1000, 1002]
        assert 1000 in uia._WOKEN_CHROMIUM_HWNDS

        # 非 Chromium 窗口不应触发唤醒
        fake_user32.SendMessageTimeoutW.reset_mock()
        assert uia.wake_chromium_accessibility(2000) is False
        fake_user32.SendMessageTimeoutW.assert_not_called()


@pytest.mark.win32_mock
def test_wake_chromium_accessibility_detects_webview2_host_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia.sys, "platform", "win32")

    class_map = {
        3000: "HwndWrapper[MyApp.exe;;abc]",
        3001: "Chrome_WidgetWin_0",
        3002: "Chrome_RenderWidgetHostHWND",
    }
    fake_user32 = MagicMock()

    def _get_class_name(hwnd, buf, _max_len):
        name = class_map.get(int(hwnd), "")
        buf.value = name
        return len(name)

    def _enum_children(hwnd, cb, lparam):
        if int(hwnd) == 3000:
            cb(3001, lparam)
            cb(3002, lparam)
        return 1

    fake_user32.GetClassNameW.side_effect = _get_class_name
    fake_user32.EnumChildWindows.side_effect = _enum_children
    fake_user32.SendMessageTimeoutW.return_value = 1

    with patch("ctypes.windll", SimpleNamespace(user32=fake_user32), create=True):
        assert uia.wake_chromium_accessibility(3000) is True
        sent_targets = [c.args[0] for c in fake_user32.SendMessageTimeoutW.call_args_list]
        assert sent_targets == [3000, 3001, 3002]


@pytest.mark.unit
def test_capture_uia_tree_wakes_sparse_chromium_and_respects_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia.sys, "platform", "win32")
    monkeypatch.setattr(uia, "auto", object())

    def _item(role: str, name: str, aid: str = "") -> dict:
        return {
            "priority": 0,
            "role": role,
            "name": name,
            "automation_id": aid,
            "bbox": [0.0, 0.0, 100.0, 50.0],
            "center": [50.0, 25.0],
            "physical_rect": Rect(0, 0, 100, 50),
            "enabled": True,
            "focused": False,
            "readonly": False,
            "is_password": False,
            "value": "",
        }

    walk_calls = {"count": 0}
    wake_calls: list[int] = []
    sleep_calls: list[float] = []

    def _fake_submit(fn, *args, **kwargs):
        walk_calls["count"] += 1
        raw_items = args[6]
        if walk_calls["count"] == 1:
            # 首次仅返回 2 个外框标题栏按钮
            raw_items.extend([_item("Button", "最小化", "Minimize"), _item("Button", "关闭", "Close")])
        elif walk_calls["count"] == 2:
            # 唤醒重采拿到 Document 与网页正文控件
            raw_items.extend(
                [
                    _item("Document", "Page"),
                    _item("Edit", "Search", "q"),
                    _item("Button", "Submit", "go"),
                ]
            )
        else:
            # 后续已命中缓存的场景（只遍历一次）
            raw_items.extend([_item("Button", "最小化", "Minimize")])

        fut = MagicMock()
        fut.result.return_value = False
        return fut

    monkeypatch.setattr(uia._UIA_WORKER, "submit", _fake_submit)
    monkeypatch.setattr(uia, "wake_chromium_accessibility", lambda hwnd: wake_calls.append(hwnd) or True)
    monkeypatch.setattr(uia.time, "sleep", lambda sec: sleep_calls.append(sec))

    nodes1, truncated1 = uia.capture_uia_tree(
        target_hwnd=5555,
        target_rect=Rect(0, 0, 1280, 800),
        time_budget_sec=1.2,
    )
    assert truncated1 is False
    assert wake_calls == [5555]
    assert len(sleep_calls) == 1
    assert sleep_calls[0] == pytest.approx(0.075, abs=0.01)
    assert walk_calls["count"] == 2
    assert any(n.role == "Document" for n in nodes1)
    assert 5555 in uia._WOKEN_CHROMIUM_HWNDS

    # 第 2 次在 60s TTL 内访问同一 hwnd：零睡眠、零重复唤醒、仅遍历 1 次
    nodes2, _ = uia.capture_uia_tree(
        target_hwnd=5555,
        target_rect=Rect(0, 0, 1280, 800),
        time_budget_sec=1.2,
    )
    assert len(nodes2) == 1
    assert wake_calls == [5555]
    assert len(sleep_calls) == 1
    assert walk_calls["count"] == 3


@pytest.mark.unit
def test_capture_same_pid_popup_nodes_delegates_on_darwin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agyuse

    expected = [
        uia.UiaNode(
            ref_id="e1",
            role="MenuItem",
            name="Copy",
            automation_id="",
            bbox=[10.0, 10.0, 80.0, 30.0],
            center=[45.0, 20.0],
            physical_rect=Rect(10, 10, 80, 30),
            enabled=True,
            focused=False,
            readonly=False,
            is_password=False,
            value="",
        )
    ]
    recorded: list[tuple[int, int, int, float]] = []

    def _fake_macos_popup(
        pid: int,
        exclude_hwnd: int = 0,
        max_nodes: int = 80,
        time_budget_sec: float = 0.45,
    ):
        recorded.append((pid, exclude_hwnd, max_nodes, time_budget_sec))
        return expected

    fake_macos_ax = SimpleNamespace(capture_same_pid_popup_nodes_macos=_fake_macos_popup)
    monkeypatch.setattr(agyuse, "macos_ax", fake_macos_ax, raising=False)
    monkeypatch.setattr(uia.sys, "platform", "darwin")

    res = uia.capture_same_pid_popup_nodes(pid=42, exclude_hwnd=7, max_nodes=30, time_budget_sec=0.3)
    assert res == expected
    assert recorded == [(42, 7, 30, 0.3)]

    # 若 macos_ax 未提供该方法，安全返回空列表
    monkeypatch.setattr(agyuse, "macos_ax", SimpleNamespace(), raising=False)
    assert uia.capture_same_pid_popup_nodes(pid=42) == []


@pytest.mark.unit
def test_capture_uia_tree_target_hwnd_none_wakes_foreground_chromium(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia.sys, "platform", "win32")
    monkeypatch.setattr(uia, "auto", object())

    walk_calls = {"count": 0}
    wake_calls: list[int] = []

    def _fake_submit(fn, *args, **kwargs):
        walk_calls["count"] += 1
        raw_items = args[6]
        if walk_calls["count"] == 2:
            raw_items.append(
                {
                    "priority": 0,
                    "role": "Document",
                    "name": "Tab",
                    "automation_id": "",
                    "bbox": [0.0, 0.0, 100.0, 100.0],
                    "center": [50.0, 50.0],
                    "physical_rect": Rect(0, 0, 100, 100),
                    "enabled": True,
                    "focused": False,
                    "readonly": False,
                    "is_password": False,
                    "value": "",
                }
            )
        fut = MagicMock()
        fut.result.return_value = False
        return fut

    monkeypatch.setattr(uia._UIA_WORKER, "submit", _fake_submit)
    monkeypatch.setattr(uia, "_get_foreground_hwnd_win32", lambda: 8888)
    monkeypatch.setattr(uia, "wake_chromium_accessibility", lambda hwnd: wake_calls.append(hwnd) or True)
    monkeypatch.setattr(uia.time, "sleep", lambda _sec: None)

    nodes, _ = uia.capture_uia_tree(
        target_hwnd=None,
        target_rect=Rect(0, 0, 1920, 1080),
        time_budget_sec=1.0,
    )
    assert wake_calls == [8888]
    assert walk_calls["count"] == 2
    assert len(nodes) == 1 and nodes[0].role == "Document"


@pytest.mark.unit
def test_capture_uia_tree_skips_wake_when_budget_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia.sys, "platform", "win32")
    monkeypatch.setattr(uia, "auto", object())

    now_seq = iter([100.0, 100.18, 100.19, 100.20])
    monkeypatch.setattr(uia.time, "monotonic", lambda: next(now_seq, 100.20))
    wake_calls: list[int] = []
    monkeypatch.setattr(uia, "wake_chromium_accessibility", lambda hwnd: wake_calls.append(hwnd) or True)

    fut = MagicMock()
    fut.result.return_value = False
    monkeypatch.setattr(uia._UIA_WORKER, "submit", lambda *a, **kw: fut)

    nodes, _ = uia.capture_uia_tree(
        target_hwnd=7777,
        target_rect=Rect(0, 0, 800, 600),
        time_budget_sec=0.2,
    )
    assert nodes == []
    assert wake_calls == []


@pytest.mark.unit
def test_is_blank_or_black_frame_handles_tiny_and_empty_images() -> None:
    """极小尺寸窗口（如 1x1、1x100、100x1 及 0x0）不应抛除零或 ImageStat 异常。"""
    assert bg.is_blank_or_black_frame(Image.new("RGB", (1, 1), (0, 0, 0))) is True
    assert bg.is_blank_or_black_frame(Image.new("RGB", (1, 1), (255, 255, 255))) is False
    assert bg.is_blank_or_black_frame(Image.new("RGB", (1, 1), (30, 30, 30))) is False
    assert bg.is_blank_or_black_frame(Image.new("RGBA", (1, 1), (255, 255, 255, 0))) is True
    assert bg.is_blank_or_black_frame(Image.new("RGB", (1, 100), (0, 0, 0))) is True
    assert bg.is_blank_or_black_frame(Image.new("RGB", (100, 1), (40, 40, 40))) is False
    assert bg.is_blank_or_black_frame(Image.new("RGB", (0, 0))) is True


@pytest.mark.win32_mock
def test_printwindow_closes_discarded_black_frame_and_keeps_good_frame() -> None:
    """PW_RENDERFULLCONTENT 产生坏帧重试 PW_DEFAULT 时，必须显式关闭被丢弃的黑帧图像。"""
    user32, gdi32 = _make_fake_user32_and_gdi32_for_capture(fg_hwnd=9999)
    bad_frame = Image.new("RGB", (400, 300), (0, 0, 0))
    good_frame = Image.new("RGB", (400, 300), (30, 30, 30))
    closed: list[str] = []
    orig_bad_close = bad_frame.close
    orig_good_close = good_frame.close
    bad_frame.close = lambda: (closed.append("bad"), orig_bad_close())  # type: ignore[method-assign]
    good_frame.close = lambda: (closed.append("good"), orig_good_close())  # type: ignore[method-assign]

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32), create=True),
        patch.object(bg, "is_rtl_window", return_value=False),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[bad_frame, good_frame]),
    ):
        result = bg.capture_window_image(1234)

    assert result is good_frame
    assert closed == ["bad"]
    good_frame.close()


@pytest.mark.unit
def test_release_com_ptr_handles_null_and_zero_vtbl_safely() -> None:
    """_release_com_ptr 遇到空指针、NULL vtbl 或零 Release 地址时应安全返回零崩溃。"""
    uia._release_com_ptr(ctypes.c_void_p(0))

    # 伪造对象：首 8 字节（lpVtbl）为 NULL
    fake_obj_null_vtbl = ctypes.c_void_p(0)
    p_null_vtbl = ctypes.c_void_p(ctypes.addressof(fake_obj_null_vtbl))
    uia._release_com_ptr(p_null_vtbl)
    assert p_null_vtbl.value in (None, 0)

    # 伪造对象：vtable 存在但槽位 2 (Release) 为 0
    zero_vtbl = (ctypes.c_void_p * 4)(0, 0, 0, 0)
    fake_obj_zero_rel = ctypes.c_void_p(ctypes.addressof(zero_vtbl))
    p_zero_rel = ctypes.c_void_p(ctypes.addressof(fake_obj_zero_rel))
    uia._release_com_ptr(p_zero_rel)
    assert p_zero_rel.value in (None, 0)


@pytest.mark.unit
def test_modules_importable_without_win32_deps() -> None:
    """模拟 Linux/macOS（无 uiautomation、无 ctypes.windll）时，相关模块均可干净导入。"""
    code = (
        "import ctypes, sys\n"
        "sys.platform = 'linux'\n"
        "sys.modules['uiautomation'] = None\n"
        "if hasattr(ctypes, 'windll'):\n"
        "    delattr(ctypes, 'windll')\n"
        "for name in ('agyuse.ocr', 'agyuse.uia', 'agyuse.background_win32'):\n"
        "    __import__(name)\n"
        "print('OK')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"非 Windows 模拟导入失败: {proc.stderr}"
    assert proc.stdout.strip() == "OK"
