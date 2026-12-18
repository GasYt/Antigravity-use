"""T-05: UIA HRESULT 6 类错误码归一化与 IUIAutomation2 超时配置测试。"""

from __future__ import annotations

import pytest

from agyuse.uia import UIA_ERROR_CODES, classify_uia_hresult, normalize_hresult


@pytest.mark.unit
@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (0x80040201, "UIA_E_ELEMENTNOTAVAILABLE"),
        (0x80040200, "UIA_E_ELEMENTNOTENABLED"),
        (0x80040202, "UIA_E_NOCLICKABLEPOINT"),
        (0x80040204, "UIA_E_PROXYASSEMBLYNOTLOADED"),
        (0x80131509, "UIA_E_INVALIDOPERATION"),
        (0x80131505, "UIA_E_TIMEOUT"),
    ],
)
def test_classify_all_six_uia_hresults(code: int, expected: str) -> None:
    assert classify_uia_hresult(code) == expected
    # 同时覆盖有符号 32 位表示
    signed = code - 0x100000000
    assert normalize_hresult(signed) == code
    assert classify_uia_hresult(signed) == expected


@pytest.mark.unit
def test_classify_uia_hresult_from_exception_text() -> None:
    assert len(UIA_ERROR_CODES) == 6
    assert classify_uia_hresult(RuntimeError("COM error 0x80040201")) == "UIA_E_ELEMENTNOTAVAILABLE"
    assert classify_uia_hresult(RuntimeError("unrelated failure")) is None
