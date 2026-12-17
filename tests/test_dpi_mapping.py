"""DPI 感知、150% 缩放、多屏负坐标与 SendInput 0..65535 映射精度测试。"""

import ctypes

from agyuse.dpi import (
    Rect,
    enable_dpi_awareness,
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
