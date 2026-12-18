"""T-06: DWMWA_EXTENDED_FRAME_BOUNDS 可见几何校准、RTL 检测与 HUD 排捕常量测试。"""

from __future__ import annotations

import ctypes
from unittest.mock import MagicMock, patch

import pytest

from agyuse.background_win32 import WS_EX_LAYOUTRTL, is_rtl_window
from agyuse.dpi import DWMWA_EXTENDED_FRAME_BOUNDS, get_extended_frame_bounds
from agyuse.overlay_hud import WDA_EXCLUDEFROMCAPTURE


@pytest.mark.win32_mock
def test_get_extended_frame_bounds_prefers_dwm() -> None:
    fake_dwm = MagicMock()

    def _fill_rect(_hwnd, attr, ptr, _size):
        assert attr == DWMWA_EXTENDED_FRAME_BOUNDS
        r = ctypes.cast(ptr, ctypes.POINTER(ctypes.c_long * 4)).contents
        r[0], r[1], r[2], r[3] = 8, 0, 1208, 800
        return 0

    fake_dwm.DwmGetWindowAttribute.side_effect = _fill_rect
    with patch("agyuse.dpi.ctypes.WinDLL", return_value=fake_dwm):
        rect = get_extended_frame_bounds(1234)
    assert rect is not None
    assert rect.to_list() == [8, 0, 1208, 800]


@pytest.mark.win32_mock
def test_is_rtl_window_detects_layout_flag() -> None:
    fake_user32 = MagicMock()
    fake_user32.GetWindowLongW.return_value = WS_EX_LAYOUTRTL
    with patch("agyuse.background_win32.ctypes.WinDLL", return_value=fake_user32):
        assert is_rtl_window(99) is True

    fake_user32.GetWindowLongW.return_value = 0
    with patch("agyuse.background_win32.ctypes.WinDLL", return_value=fake_user32):
        assert is_rtl_window(99) is False


@pytest.mark.unit
def test_wda_excludefromcapture_constant() -> None:
    assert WDA_EXCLUDEFROMCAPTURE == 0x00000011
