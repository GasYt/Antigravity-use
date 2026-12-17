"""observation_id 感知租约过期与前台窗口漂移拦截测试。"""

import time

from agyuse.dpi import Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, WindowInfo


def test_observation_ttl_expiry(tmp_path):
    store = ObservationStore(max_entries=5, default_ttl_sec=0.05)
    fg = WindowInfo(101, 10, "notepad.exe", "Untitled", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("screen", Rect(0, 0, 2560, 1600), fg, [], ttl_sec=0.05)
    assert not snap.is_expired()
    time.sleep(0.07)
    assert snap.is_expired()


def test_foreground_window_drift_blocks_execution(monkeypatch, tmp_path):
    store = ObservationStore(max_entries=5, default_ttl_sec=30.0)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(
        config_path=tmp_path / "policy.json", audit_path=tmp_path / "audit.jsonl"
    )
    observer = Observer(store=store, failsafe=failsafe)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

    orig_fg = WindowInfo(101, 10, "notepad.exe", "Note", Rect(0, 0, 800, 600), True, False, False)
    snap = store.create("screen", Rect(0, 0, 2560, 1600), orig_fg, [])

    drifted_fg = WindowInfo(202, 20, "pwsh.exe", "Terminal", Rect(0, 0, 800, 600), True, False, False)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: drifted_fg)

    res, _ = executor.execute_action(
        observation_id=snap.observation_id,
        req=ActionRequest(action="click", x=500, y=500),
        allow_focus_change=False,
    )
    assert res["ok"] is False
    assert "漂移" in res["error"]
