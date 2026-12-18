"""T-03: policy.json 原子写入、进程基名归一化与 computer_batch 中途熔断测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from agyuse.config import (
    PolicyConfig,
    clear_policy_cache,
    load_policy_config,
    normalize_process_name,
    save_policy_config,
)
from agyuse.dpi import Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationSnapshot, ObservationStore
from agyuse.policy import PolicyEngine, WindowInfo


@pytest.mark.unit
def test_normalize_process_name_handles_paths_and_case() -> None:
    assert normalize_process_name(r"C:\Windows\System32\Notepad.EXE") == "notepad.exe"
    assert normalize_process_name("  C:/Program Files/App/Antigravity.exe  ") == "antigravity.exe"
    assert normalize_process_name("") == ""


@pytest.mark.unit
def test_save_policy_config_concurrent_atomic_writes(tmp_path: Path) -> None:
    policy_path = tmp_path / "policy.json"
    clear_policy_cache()
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            for j in range(10):
                cfg = PolicyConfig(allowlist=[f"app_{idx}_{j}.exe"])
                save_policy_config(cfg, path=policy_path)
                loaded = load_policy_config(path=policy_path)
                assert loaded.allowlist
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    parsed = json.loads(policy_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    assert not list(tmp_path.glob("policy_*.tmp"))


@pytest.mark.unit
def test_policy_engine_blocks_host_with_full_path(tmp_path: Path) -> None:
    policy_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(protect_host_app=True), path=policy_path)
    engine = PolicyEngine(config_path=policy_path, audit_path=tmp_path / "audit.jsonl")
    assert (
        engine.classify_process(r"C:\Users\Test\AppData\Local\Antigravity\Antigravity.exe")
        == "host_protected"
    )
    ok, _msg = engine.validate_allow_process(r"C:\Windows\System32\consent.exe")
    assert not ok


@pytest.mark.unit
def test_batch_halts_midway_on_uac_foreground_and_reports_index(tmp_path: Path) -> None:
    normal_win = WindowInfo(
        hwnd=100,
        pid=1234,
        process="notepad.exe",
        title="Untitled",
        rect=Rect(0, 0, 800, 600),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )
    store = ObservationStore()
    snap = store.create(
        target="screen",
        target_rect=Rect(0, 0, 1920, 1080),
        fg=normal_win,
        nodes=[],
        ttl_sec=60.0,
    )

    policy = PolicyEngine(
        config_path=tmp_path / "policy.json",
        audit_path=tmp_path / "audit.jsonl",
    )
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")

    class _DummyObserver:
        def observe(self, **kwargs):
            return {"ok": True}, None

    executor = ActionExecutor(
        store=store,
        observer=_DummyObserver(),  # type: ignore[arg-type]
        policy=policy,
        failsafe=failsafe,
    )

    uac_win = WindowInfo(
        hwnd=200,
        pid=5678,
        process="consent.exe",
        title="用户帐户控制",
        rect=Rect(0, 0, 600, 400),
        is_foreground=True,
        is_minimized=False,
        is_elevated=True,
    )

    with patch("agyuse.executor.get_foreground_window_info", side_effect=[normal_win, normal_win, uac_win]):
        res, _img = executor.execute_batch(
            observation_id=snap.observation_id,
            steps=[
                ActionRequest(action="wait", wait_ms=0),
                ActionRequest(action="wait", wait_ms=0),
                ActionRequest(action="wait", wait_ms=0),
            ],
            observe_after=False,
        )

    assert res["ok"] is False
    assert res["done"] == 1
    assert res["halted_at_index"] == 1
    assert res["failed_step"]["tier"] == "hard_block"
