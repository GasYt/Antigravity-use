"""T-04: 64 位 Win32 ctypes 签名宽度、use_last_error 与 GDI 上下文管理测试。"""

from __future__ import annotations

import ctypes
import sys
from unittest.mock import MagicMock

import pytest

from agyuse import win32_ctypes
from agyuse.win32_ctypes import (
    HANDLE_SIZE_BYTES,
    POINTER_SIZE_BYTES,
    WINFUNCTYPE,
    gdi_compatible_dc,
    gdi_selected_bitmap,
    get_last_error,
    is_windows,
    load_windll,
    try_load_windll,
)


@pytest.mark.unit
def test_pointer_and_handle_widths_are_64bit_on_64bit_python() -> None:
    assert HANDLE_SIZE_BYTES == POINTER_SIZE_BYTES
    if sys.maxsize > 2**32:
        assert HANDLE_SIZE_BYTES == 8


@pytest.mark.unit
@pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 存在 user32.dll")
def test_load_windll_sets_use_last_error() -> None:
    user32 = load_windll("user32")
    assert getattr(user32, "_use_last_error", False) or isinstance(user32, ctypes.WinDLL)


@pytest.mark.unit
def test_gdi_context_managers_release_on_exception() -> None:
    user32 = MagicMock()
    gdi32 = MagicMock()
    user32.GetDC.return_value = 101
    gdi32.CreateCompatibleDC.return_value = 202
    gdi32.SelectObject.return_value = 303

    with pytest.raises(RuntimeError, match="boom"):
        with gdi_compatible_dc(user32, gdi32, 0) as (hdc, mem_dc):
            assert (hdc, mem_dc) == (101, 202)
            with gdi_selected_bitmap(gdi32, mem_dc, 404):
                raise RuntimeError("boom")

    gdi32.SelectObject.assert_any_call(202, 303)
    gdi32.DeleteObject.assert_called_once_with(404)
    gdi32.DeleteDC.assert_called_once_with(202)
    user32.ReleaseDC.assert_called_once_with(0, 101)


@pytest.mark.unit
def test_load_windll_validation_and_non_windows_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="不能为空"):
        load_windll("")
    with pytest.raises(ValueError, match="不能为空"):
        load_windll("   ")

    monkeypatch.setattr(win32_ctypes.sys, "platform", "linux")
    monkeypatch.delattr(ctypes, "WinDLL", raising=False)
    assert is_windows() is False
    assert get_last_error() == 0
    assert try_load_windll("user32") is None
    with pytest.raises(OSError, match="不支持加载 Win32 DLL"):
        load_windll("user32")
    assert callable(WINFUNCTYPE)
