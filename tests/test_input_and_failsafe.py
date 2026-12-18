"""T-07: 三级文本注入链、UTF-16LE 代理对拆包与 Failsafe 急停防失联测试。"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from agyuse.failsafe import FailsafeMonitor
from agyuse.input_win32 import KEYEVENTF_KEYUP, KEYEVENTF_UNICODE, send_unicode_text


@pytest.mark.win32_mock
def test_send_unicode_text_splits_surrogate_pairs_for_emoji() -> None:
    captured = []

    def _capture(events):
        captured.extend(events)
        return len(events)

    with patch("agyuse.input_win32._send_inputs", side_effect=_capture):
        send_unicode_text("中😀")

    # '中' = 1 UTF-16 code unit (2 events), '😀' = 2 UTF-16 surrogate units (4 events)
    assert len(captured) == 6
    code_units = [ev.ki.wScan for ev in captured if not (ev.ki.dwFlags & KEYEVENTF_KEYUP)]
    assert code_units == [ord("中"), 0xD83D, 0xDE00]
    assert all(ev.ki.dwFlags & KEYEVENTF_UNICODE for ev in captured)


@pytest.mark.unit
def test_failsafe_trip_and_reset_cycle(tmp_path: Path) -> None:
    lock_path = tmp_path / "failsafe.lock"
    called = []
    mon = FailsafeMonitor(lock_path=lock_path, on_trip_release_inputs=lambda: called.append(True))
    assert not mon.is_tripped()
    mon.trip("manual test")
    assert mon.is_tripped()
    assert lock_path.exists()
    assert called == [True]
    mon.reset("recovered")
    assert not mon.is_tripped()
    assert not lock_path.exists()
