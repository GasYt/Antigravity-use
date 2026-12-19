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


@pytest.mark.unit
def test_submit_uia_sta_timeout_cancels_future(monkeypatch: pytest.MonkeyPatch) -> None:
    import concurrent.futures

    from agyuse import uia

    cancelled = {"value": False}

    class _SlowFuture:
        def result(self, timeout=None):
            raise concurrent.futures.TimeoutError()

        def cancel(self):
            cancelled["value"] = True
            return True

    monkeypatch.setattr(uia.sys, "platform", "win32")
    monkeypatch.setattr(uia._UIA_WORKER, "submit", lambda *a, **kw: _SlowFuture())
    with pytest.raises(concurrent.futures.TimeoutError):
        uia.submit_uia_sta(lambda: True, timeout=0.05)
    assert cancelled["value"] is True


@pytest.mark.unit
def test_submit_uia_sta_non_win32_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    from agyuse import uia

    monkeypatch.setattr(uia.sys, "platform", "linux")
    assert uia.submit_uia_sta(lambda x, y=1: x + y, 2, y=3, timeout=0.1) == 5


@pytest.mark.unit
def test_try_uia_set_value_guards_non_empty_value_without_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from agyuse import uia
    from agyuse.dpi import Rect

    set_calls: list[str] = []
    vp = SimpleNamespace(IsReadOnly=False, Value="实时原文本")

    def _set_val(v: str) -> None:
        set_calls.append(v)
        vp.Value = v

    vp.SetValue = _set_val
    fake_ctrl = SimpleNamespace(IsPassword=False, GetValuePattern=lambda: vp)

    monkeypatch.setattr(uia.auto, "ControlFromPoint", lambda _x, _y: fake_ctrl)
    monkeypatch.setattr(uia, "submit_uia_sta", lambda fn, *a, timeout=1.5, **kw: fn(*a, **kw))

    node_cached_non_empty = uia.UiaNode(
        ref_id="e1",
        role="Edit",
        name="输入",
        automation_id="edit1",
        bbox=[0, 0, 100, 40],
        center=[50, 20],
        physical_rect=Rect(0, 0, 100, 40),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="缓存原文本",
    )
    node_cached_empty = uia.UiaNode(
        ref_id="e2",
        role="Edit",
        name="输入",
        automation_id="edit2",
        bbox=[0, 0, 100, 40],
        center=[50, 20],
        physical_rect=Rect(0, 0, 100, 40),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="",
    )

    # 1. ref_node.value 非空且 clear_before_typing=False -> 拒绝覆盖
    assert uia.try_uia_set_value(0, node_cached_non_empty, "覆盖值", clear_before_typing=False) is False
    # 2. ref_node.value 为空但实时 vp.Value 非空且 clear_before_typing=False -> 拒绝覆盖
    assert uia.try_uia_set_value(0, node_cached_empty, "覆盖值", clear_before_typing=False) is False
    assert set_calls == []
    assert vp.Value == "实时原文本"

    # 3. clear_before_typing=True -> 允许全量替换
    assert uia.try_uia_set_value(0, node_cached_non_empty, "新值", clear_before_typing=True) is True
    assert set_calls == ["新值"]
    assert vp.Value == "新值"
