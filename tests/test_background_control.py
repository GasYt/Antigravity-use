"""后台/被遮挡窗口截屏与无焦点操控模块的单元测试与实机测试。"""

from __future__ import annotations

import ctypes
import io
import os
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from agyuse import background_win32 as bg
from agyuse.dpi import Rect
from agyuse.policy import get_foreground_window_info, list_top_windows
from agyuse.uia import UiaNode


def _make_node(
    ref_id: str = "e1",
    role: str = "Button",
    name: str = "确定",
    automation_id: str = "btn_ok",
    rect: Rect = Rect(100, 100, 200, 140),
    readonly: bool = False,
    is_password: bool = False,
) -> UiaNode:
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id=automation_id,
        bbox=[100.0, 100.0, 200.0, 140.0],
        center=[150.0, 120.0],
        physical_rect=rect,
        enabled=True,
        focused=False,
        readonly=readonly,
        is_password=is_password,
        value="",
    )


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom

    def width(self) -> int:
        return self.right - self.left

    def height(self) -> int:
        return self.bottom - self.top


class _FakeUiaControl:
    def __init__(
        self,
        control_type: str,
        name: str = "",
        automation_id: str = "",
        rect: _FakeRect | None = None,
        children: list[_FakeUiaControl] | None = None,
        invoke_pattern=None,
        toggle_pattern=None,
        selection_pattern=None,
        value_pattern=None,
    ) -> None:
        self.ControlTypeName = control_type
        self.Name = name
        self.AutomationId = automation_id
        self.BoundingRectangle = rect or _FakeRect(0, 0, 500, 400)
        self._children = children or []
        self._invoke = invoke_pattern
        self._toggle = toggle_pattern
        self._selection = selection_pattern
        self._value = value_pattern

    def GetChildren(self):
        return list(self._children)

    def GetInvokePattern(self):
        return self._invoke

    def GetTogglePattern(self):
        return self._toggle

    def GetSelectionItemPattern(self):
        return self._selection

    def GetValuePattern(self):
        return self._value


class _DummyInitCtx:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


def _make_fake_user32_and_gdi32():
    user32 = MagicMock()
    gdi32 = MagicMock()
    kernel32 = MagicMock()

    user32.IsWindow.return_value = 1
    user32.IsWindowVisible.return_value = 1
    user32.IsIconic.return_value = 0

    def _get_window_rect(_hwnd, rect_ptr):
        rect_obj = ctypes.cast(rect_ptr, ctypes.POINTER(bg.RECT)).contents
        rect_obj.left = 0
        rect_obj.top = 0
        rect_obj.right = 1200
        rect_obj.bottom = 600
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

    return user32, gdi32, kernel32


def test_make_lparam_handles_positive_and_negative_coords():
    assert bg._make_lparam(10, 20) == ((20 << 16) | 10)
    lp = bg._make_lparam(-5, -10)
    assert (lp & 0xFFFF) == (0xFFFF - 4)
    assert ((lp >> 16) & 0xFFFF) == (0xFFFF - 9)


def test_capture_window_printwindow_rejects_invalid_and_minimized():
    user32, gdi32, _ = _make_fake_user32_and_gdi32()
    with patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32)):
        assert bg.capture_window_printwindow(0) is None

        user32.IsWindow.return_value = 0
        assert bg.capture_window_printwindow(1234) is None

        user32.IsWindow.return_value = 1
        user32.IsIconic.return_value = 1
        assert bg.capture_window_printwindow(1234) is None


def test_capture_window_printwindow_fallback_on_black_and_resizes():
    user32, gdi32, _ = _make_fake_user32_and_gdi32()
    black_img = Image.new("RGB", (1200, 600), (0, 0, 0))
    color_img = Image.new("RGB", (1200, 600), (40, 120, 220))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32)),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[black_img, color_img]),
    ):
        result = bg.capture_window_printwindow(1234, max_dim=600, quality=72)

    assert result is not None
    jpeg_bytes, size = result
    assert size == [600, 300]
    assert len(jpeg_bytes) > 100
    decoded = Image.open(io.BytesIO(jpeg_bytes))
    assert decoded.size == (600, 300)

    # 先尝试 PW_RENDERFULLCONTENT(2)，因全黑降级为 0
    flags_called = [call.args[2] for call in user32.PrintWindow.call_args_list]
    assert flags_called == [bg.PW_RENDERFULLCONTENT, bg.PW_DEFAULT]
    # GDI 资源释放校验
    gdi32.SelectObject.assert_any_call(222, 444)
    gdi32.DeleteObject.assert_called_once_with(333)
    gdi32.DeleteDC.assert_called_once_with(222)
    user32.ReleaseDC.assert_called_once_with(0, 111)


def test_capture_window_printwindow_returns_none_when_all_black():
    user32, gdi32, _ = _make_fake_user32_and_gdi32()
    black_img = Image.new("RGB", (1200, 600), (0, 0, 0))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32)),
        patch.object(bg, "_extract_image_from_bitmap", side_effect=[black_img, black_img]),
    ):
        assert bg.capture_window_printwindow(1234) is None


def test_background_click_uia_patterns():
    user32, _, _ = _make_fake_user32_and_gdi32()

    inv = MagicMock()
    btn = _FakeUiaControl(
        "ButtonControl",
        name="确定",
        automation_id="btn_ok",
        rect=_FakeRect(100, 100, 200, 140),
        invoke_pattern=inv,
    )
    tog = MagicMock()
    chk = _FakeUiaControl(
        "CheckBoxControl",
        name="自动保存",
        automation_id="chk_auto",
        rect=_FakeRect(100, 160, 200, 190),
        toggle_pattern=tog,
    )
    sel = MagicMock()
    tab = _FakeUiaControl(
        "TabItemControl",
        name="设置",
        automation_id="tab_cfg",
        rect=_FakeRect(100, 200, 200, 230),
        selection_pattern=sel,
    )
    root = _FakeUiaControl("WindowControl", name="Main", children=[btn, chk, tab])

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32)),
        patch.object(bg.auto, "UIAutomationInitializerInThread", _DummyInitCtx),
        patch.object(bg.auto, "ControlFromHandle", return_value=root),
    ):
        assert bg.background_click_uia(1234, _make_node(role="Button", name="确定", automation_id="btn_ok")) is True
        inv.Invoke.assert_called_once()

        assert (
            bg.background_click_uia(
                1234,
                _make_node(role="CheckBox", name="自动保存", automation_id="chk_auto", rect=Rect(100, 160, 200, 190)),
            )
            is True
        )
        tog.Toggle.assert_called_once()

        assert (
            bg.background_click_uia(
                1234,
                _make_node(role="TabItem", name="设置", automation_id="tab_cfg", rect=Rect(100, 200, 200, 230)),
            )
            is True
        )
        sel.Select.assert_called_once()


def test_background_click_postmessage_resolves_child_and_buttons():
    user32, _, _ = _make_fake_user32_and_gdi32()
    user32.PostMessageW.return_value = 1

    def _screen_to_client(hwnd, pt_ptr):
        pt = ctypes.cast(pt_ptr, ctypes.POINTER(bg.POINT)).contents
        if hwnd == 1000:
            pt.x -= 100
            pt.y -= 50
        elif hwnd == 2000:
            pt.x -= 120
            pt.y -= 80
        return 1

    user32.ScreenToClient.side_effect = _screen_to_client
    user32.ChildWindowFromPointEx.side_effect = [2000, 2000, 2000, 2000]

    with patch("ctypes.windll", SimpleNamespace(user32=user32)):
        ok_left = bg.background_click_postmessage(1000, 150, 110, button="left")
        ok_right = bg.background_click_postmessage(1000, 150, 110, button="right")

    assert ok_left is True
    assert ok_right is True
    expected_lparam = bg._make_lparam(30, 30)
    calls = [c.args for c in user32.PostMessageW.call_args_list]
    assert (2000, bg.WM_LBUTTONDOWN, bg.MK_LBUTTON, expected_lparam) in calls
    assert (2000, bg.WM_LBUTTONUP, 0, expected_lparam) in calls
    assert (2000, bg.WM_RBUTTONDOWN, bg.MK_RBUTTON, expected_lparam) in calls
    assert (2000, bg.WM_RBUTTONUP, 0, expected_lparam) in calls


def test_background_type_prefers_uia_and_falls_back_to_wm_char():
    user32, _, _ = _make_fake_user32_and_gdi32()
    user32.PostMessageW.return_value = 1
    user32.GetClassNameW.return_value = 0
    user32.EnumChildWindows.return_value = 1

    vp = SimpleNamespace(IsReadOnly=False, Value="")

    def _set_val(v: str):
        vp.Value = v

    vp.SetValue = _set_val
    edit_ctrl = _FakeUiaControl(
        "EditControl",
        name="编辑器",
        automation_id="edit_main",
        rect=_FakeRect(10, 10, 300, 200),
        value_pattern=vp,
    )
    root = _FakeUiaControl("WindowControl", name="Main", children=[edit_ctrl])

    edit_node = _make_node(role="Edit", name="编辑器", automation_id="edit_main", rect=Rect(10, 10, 300, 200))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32)),
        patch.object(bg.auto, "UIAutomationInitializerInThread", _DummyInitCtx),
        patch.object(bg.auto, "ControlFromHandle", return_value=root),
    ):
        ok, method = bg.background_type(1000, "你好AGYUse", ref_node=edit_node)
        assert ok is True
        assert method == "uia_value"
        assert vp.Value == "你好AGYUse"

        # 无 ref_node 时走 PostMessageW(WM_CHAR)
        ok2, method2 = bg.background_type(1000, "A中\n", ref_node=None)
        assert ok2 is True
        assert method2 == "postmessage_char"

    posted_chars = [
        c.args[2] for c in user32.PostMessageW.call_args_list if c.args[1] == bg.WM_CHAR
    ]
    assert posted_chars == [ord("A"), ord("中"), ord("\r")]


def test_background_key_sends_keydown_and_keyup_with_scancode():
    user32, _, _ = _make_fake_user32_and_gdi32()
    user32.PostMessageW.return_value = 1
    user32.MapVirtualKeyW.return_value = 0x1C  # Enter scan code

    with patch("ctypes.windll", SimpleNamespace(user32=user32)):
        assert bg.background_key(1000, 0) is False
        assert bg.background_key(1000, 0x0D) is True

    calls = [c.args for c in user32.PostMessageW.call_args_list]
    assert len(calls) == 2
    assert calls[0][0] == 1000 and calls[0][1] == bg.WM_KEYDOWN and calls[0][2] == 0x0D
    assert ((calls[0][3] >> 16) & 0xFF) == 0x1C
    assert calls[1][0] == 1000 and calls[1][1] == bg.WM_KEYUP and calls[1][2] == 0x0D
    assert (calls[1][3] & (1 << 30)) != 0 and (calls[1][3] & (1 << 31)) != 0


def test_focus_window_smooth_uses_attach_thread_input_fallback_and_detaches():
    user32, _, kernel32 = _make_fake_user32_and_gdi32()
    user32.IsIconic.return_value = 1
    # 第一次检查 fg!=1000 -> 尝试直接 SetForegroundWindow 后仍为 9999 -> AttachThreadInput 兜底后变为 1000
    user32.GetForegroundWindow.side_effect = [9999, 9999, 9999, 1000]
    user32.GetWindowThreadProcessId.side_effect = [201, 202]
    kernel32.GetCurrentThreadId.return_value = 100
    user32.AttachThreadInput.return_value = 1

    with patch("ctypes.windll", SimpleNamespace(user32=user32, kernel32=kernel32)):
        ok = bg.focus_window_smooth(1000)

    assert ok is True
    user32.ShowWindow.assert_any_call(1000, bg.SW_RESTORE)
    # 必须成对 Attach 和 Detach
    user32.AttachThreadInput.assert_any_call(100, 201, True)
    user32.AttachThreadInput.assert_any_call(100, 202, True)
    user32.AttachThreadInput.assert_any_call(100, 201, False)
    user32.AttachThreadInput.assert_any_call(100, 202, False)


def test_modern_framework_skips_postmessage_click_and_type():
    user32, _, _ = _make_fake_user32_and_gdi32()

    for modern_cls in ("Chrome_WidgetWin_1", "ApplicationFrameWindow"):
        with (
            patch("ctypes.windll", SimpleNamespace(user32=user32)),
            patch.object(bg, "_get_class_name", return_value=modern_cls),
        ):
            assert bg.background_click_postmessage(1000, 100, 100) is False
            ok, reason = bg.background_type(1000, "hello", ref_node=None)
            assert ok is False
            assert "modern" in reason or "unsupported" in reason
            user32.PostMessageW.assert_not_called()


def test_focus_window_smooth_preserves_existing_ws_ex_topmost():
    user32, _, kernel32 = _make_fake_user32_and_gdi32()
    user32.GetForegroundWindow.side_effect = [9999, 9999, 9999, 9999, 1000]
    user32.GetWindowThreadProcessId.side_effect = [201, 202]
    kernel32.GetCurrentThreadId.return_value = 100
    user32.AttachThreadInput.return_value = 1
    # 目标窗口原本就是 WS_EX_TOPMOST
    user32.GetWindowLongW.return_value = bg.WS_EX_TOPMOST

    with patch("ctypes.windll", SimpleNamespace(user32=user32, kernel32=kernel32)):
        ok = bg.focus_window_smooth(1000)

    assert ok is True
    # 原本已是置顶窗时，不应调用 HWND_NOTOPMOST 撤销其置顶属性
    notopmost_calls = [c for c in user32.SetWindowPos.call_args_list if c.args[1] == bg.HWND_NOTOPMOST]
    assert notopmost_calls == []


def test_capture_window_image_split_returns_pil_image():
    user32, gdi32, _ = _make_fake_user32_and_gdi32()
    color_img = Image.new("RGB", (1200, 600), (60, 140, 220))

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32)),
        patch.object(bg, "_extract_image_from_bitmap", return_value=color_img),
    ):
        img = bg.capture_window_image(1234)
    assert img is not None
    assert img.size == (1200, 600)


def test_capture_window_image_returns_none_for_rtl_window():
    user32, gdi32, _ = _make_fake_user32_and_gdi32()
    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32, gdi32=gdi32)),
        patch.object(bg, "is_rtl_window", return_value=True),
    ):
        assert bg.capture_window_image(1234) is None
    user32.PrintWindow.assert_not_called()


def test_background_type_does_not_overwrite_non_empty_value_without_clear():
    user32, _, _ = _make_fake_user32_and_gdi32()
    user32.PostMessageW.return_value = 1
    user32.GetClassNameW.return_value = 0
    user32.EnumChildWindows.return_value = 1

    set_calls: list[str] = []
    vp = SimpleNamespace(IsReadOnly=False, Value="实时旧内容")

    def _set_val(v: str):
        set_calls.append(v)
        vp.Value = v

    vp.SetValue = _set_val
    edit_ctrl = _FakeUiaControl(
        "EditControl",
        name="编辑器",
        automation_id="edit_main",
        rect=_FakeRect(10, 10, 300, 200),
        value_pattern=vp,
    )
    root = _FakeUiaControl("WindowControl", name="Main", children=[edit_ctrl])

    node_with_value = UiaNode(
        ref_id="e1",
        role="Edit",
        name="编辑器",
        automation_id="edit_main",
        bbox=[10.0, 10.0, 300.0, 200.0],
        center=[155.0, 105.0],
        physical_rect=Rect(10, 10, 300, 200),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="观测旧内容",
    )
    node_empty_cached = _make_node(
        role="Edit", name="编辑器", automation_id="edit_main", rect=Rect(10, 10, 300, 200)
    )

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32)),
        patch.object(bg.auto, "UIAutomationInitializerInThread", _DummyInitCtx),
        patch.object(bg.auto, "ControlFromHandle", return_value=root),
    ):
        # 1. ref_node.value 非空且 clear_before_typing=False -> 跳过 SetValue，降级 WM_CHAR
        ok1, method1 = bg.background_type(1000, "追加1", ref_node=node_with_value, clear_before_typing=False)
        assert ok1 is True and method1 == "postmessage_char"
        assert set_calls == []
        assert vp.Value == "实时旧内容"

        # 2. ref_node.value 为空但实时 vp.Value 非空且 clear_before_typing=False -> 同样禁止覆盖
        ok2, method2 = bg.background_type(1000, "追加2", ref_node=node_empty_cached, clear_before_typing=False)
        assert ok2 is True and method2 == "postmessage_char"
        assert set_calls == []
        assert vp.Value == "实时旧内容"

        # 3. clear_before_typing=True -> 允许 UIA SetValue 全量替换
        ok3, method3 = bg.background_type(1000, "新内容", ref_node=node_with_value, clear_before_typing=True)
        assert ok3 is True and method3 == "uia_value"
        assert set_calls == ["新内容"]
        assert vp.Value == "新内容"


def test_background_click_uia_and_set_value_use_sta_worker_with_timeout():
    import concurrent.futures

    user32, _, _ = _make_fake_user32_and_gdi32()
    edit_node = _make_node(role="Edit", name="编辑器", automation_id="edit_main")
    btn_node = _make_node(role="Button", name="确定", automation_id="btn_ok")

    seen_timeouts: list[float] = []

    def _timeout_submit(_fn, *_a, timeout=1.5, **_kw):
        seen_timeouts.append(timeout)
        raise concurrent.futures.TimeoutError()

    with (
        patch("ctypes.windll", SimpleNamespace(user32=user32)),
        patch.object(bg, "submit_uia_sta", side_effect=_timeout_submit),
    ):
        assert bg.background_click_uia(1234, btn_node) is False
        assert bg._try_background_uia_set_value(1234, edit_node, "hi", clear_before_typing=True) is False

    assert seen_timeouts == [1.5, 1.5]


@pytest.mark.skipif(
    os.environ.get("AGYUSE_RUN_LIVE_TESTS") != "1",
    reason="默认跳过实机测试；设置 AGYUSE_RUN_LIVE_TESTS=1 后运行。",
)
def test_live_background_printwindow_and_focus_on_occluded_notepad():
    """实机验证：在记事本被其他窗口遮挡（非前台）时，PrintWindow 截屏、后台输入与平滑置前均生效。"""
    proc = subprocess.Popen(["notepad.exe"])
    try:
        notepad_win = None
        for _ in range(30):
            wins = list_top_windows(process_filter="notepad.exe")
            if wins:
                notepad_win = wins[0]
                break
            time.sleep(0.2)
        assert notepad_win is not None, "未能启动或检测到 notepad.exe 窗口"

        # 找一个非 notepad 的可见窗口并置前，确保 notepad 处于后台非前台状态
        other_wins = [
            w
            for w in list_top_windows()
            if w.hwnd != notepad_win.hwnd and not w.is_minimized and w.rect.width > 200
        ]
        if other_wins:
            bg.focus_window_smooth(other_wins[0].hwnd)
            time.sleep(0.25)

        fg_before = get_foreground_window_info()
        # 1) 后台/非前台状态下 PrintWindow 截屏
        shot = bg.capture_window_printwindow(notepad_win.hwnd, max_dim=960, quality=72)
        assert shot is not None, "PrintWindow 后台抓取 notepad 失败"
        jpeg_bytes, dims = shot
        assert len(jpeg_bytes) > 1000
        assert max(dims) <= 960

        # 2) 后台无焦点发送文本与按键（不应抢占前台焦点）
        ok_type, method = bg.background_type(notepad_win.hwnd, "BGTest", ref_node=None)
        assert ok_type is True
        assert method in {"uia_value", "postmessage_char"}
        assert bg.background_key(notepad_win.hwnd, 0x0D) is True

        fg_after_bg = get_foreground_window_info()
        if fg_before and fg_before.hwnd != notepad_win.hwnd and fg_after_bg:
            assert fg_after_bg.hwnd != notepad_win.hwnd, "后台操控意外抢占了前台焦点"

        # 3) 平滑置前验证
        assert bg.focus_window_smooth(notepad_win.hwnd) is True
        time.sleep(0.15)
        fg_final = get_foreground_window_info()
        assert fg_final is not None and fg_final.hwnd == notepad_win.hwnd
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
