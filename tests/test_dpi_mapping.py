"""DPI 感知、150% 缩放、多屏负坐标与 SendInput 0..65535 映射精度测试。"""

import ctypes

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from agyuse import dpi
from agyuse.dpi import (
    DEVMODEW,
    MonitorInfo,
    RECT,
    Rect,
    enable_dpi_awareness,
    get_monitor_for_hwnd,
    get_monitor_for_point,
    get_primary_monitor,
    norm_to_physical,
    physical_to_norm,
    physical_to_sendinput_abs,
    rect_to_norm,
)
from agyuse.input_win32 import INPUT


def test_input_struct_size_64bit():
    assert ctypes.sizeof(INPUT) == 40


def test_norm_roundtrip_2560x1600_150_percent():
    target = Rect(0, 0, 2560, 1600)
    px, py = norm_to_physical(500.0, 500.0, target)
    assert abs(px - 1280) <= 1
    assert abs(py - 800) <= 1

    nx, ny = physical_to_norm(px, py, target)
    assert abs(nx - 500.0) <= 0.6
    assert abs(ny - 500.0) <= 0.6


def test_norm_clamping_boundaries():
    target = Rect(0, 0, 2560, 1600)
    assert norm_to_physical(-50.0, -10.0, target) == (0, 0)
    assert norm_to_physical(1500.0, 2000.0, target) == (2559, 1599)


def test_multi_monitor_negative_virtual_coords():
    # 模拟左侧有一块 1920x1080 副屏（X: -1920..0），主屏为 2560x1600（X: 0..2560）
    virtual = Rect(-1920, 0, 2560, 1600)
    ax_min, ay_min = physical_to_sendinput_abs(-1920, 0, virtual)
    ax_max, ay_max = physical_to_sendinput_abs(2559, 1599, virtual)
    assert ax_min == 0 and ay_min == 0
    assert ax_max == 65535 and ay_max == 65535


def test_rect_to_norm():
    target = Rect(0, 0, 2001, 1001)
    box = Rect(200, 100, 1001, 501)
    assert rect_to_norm(box, target) == [100.0, 100.0, 500.0, 500.0]


def test_live_primary_monitor_dpi():
    enable_dpi_awareness()
    mon = get_primary_monitor()
    assert mon.physical_rect.width >= 800
    assert mon.dpi_x >= 96
    assert mon.refresh_hz >= 30


def test_query_refresh_hz_mock_and_fallback():
    default_mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)
    assert default_mon.refresh_hz == 60
    assert dpi._query_refresh_hz("") == 60

    user32 = MagicMock()

    def _enum_144(_dev, _mode, dm_ptr):
        dm = ctypes.cast(dm_ptr, ctypes.POINTER(DEVMODEW)).contents
        dm.dmDisplayFrequency = 144
        return 1

    user32.EnumDisplaySettingsW.side_effect = _enum_144
    with patch("ctypes.windll", SimpleNamespace(user32=user32)):
        assert dpi._query_refresh_hz("\\\\.\\DISPLAY1") == 144

    def _enum_invalid(_dev, _mode, dm_ptr):
        dm = ctypes.cast(dm_ptr, ctypes.POINTER(DEVMODEW)).contents
        dm.dmDisplayFrequency = 1
        return 1

    user32.EnumDisplaySettingsW.side_effect = _enum_invalid
    with patch("ctypes.windll", SimpleNamespace(user32=user32)):
        assert dpi._query_refresh_hz("\\\\.\\DISPLAY1") == 60


def test_get_monitor_for_point_negative_coords_and_out_of_bounds():
    left_mon = MonitorInfo(
        1, "\\\\.\\DISPLAY2", False, Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), 96, 96, 60, "\\\\.\\DISPLAY2"
    )
    primary_mon = MonitorInfo(
        0, "\\\\.\\DISPLAY1", True, Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 144, 144, 165, "\\\\.\\DISPLAY1"
    )
    mons = [left_mon, primary_mon]

    assert get_monitor_for_point(-960, 540, monitors=mons) == left_mon
    assert get_monitor_for_point(1280, 800, monitors=mons) == primary_mon
    # 越界点返回距离最近的显示器
    assert get_monitor_for_point(-2500, 500, monitors=mons) == left_mon
    assert get_monitor_for_point(3000, 900, monitors=mons) == primary_mon


def test_get_monitor_for_hwnd_window_rect_and_invalid_fallback():
    left_mon = MonitorInfo(
        1, "\\\\.\\DISPLAY2", False, Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), 96, 96, 60, "\\\\.\\DISPLAY2"
    )
    primary_mon = MonitorInfo(
        0, "\\\\.\\DISPLAY1", True, Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 144, 144, 165, "\\\\.\\DISPLAY1"
    )
    mons = [left_mon, primary_mon]

    user32 = MagicMock()
    user32.IsWindow.return_value = 1

    def _get_rect_left(_hwnd, rect_ptr):
        rc = ctypes.cast(rect_ptr, ctypes.POINTER(RECT)).contents
        rc.left, rc.top, rc.right, rc.bottom = -1200, 100, -400, 700
        return 1

    user32.GetWindowRect.side_effect = _get_rect_left
    with patch("ctypes.windll", SimpleNamespace(user32=user32)):
        assert get_monitor_for_hwnd(12345, monitors=mons) == left_mon
        # 无效句柄回退主屏
        assert get_monitor_for_hwnd(0, monitors=mons) == primary_mon
