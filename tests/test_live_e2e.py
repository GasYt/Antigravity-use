"""本机实机端到端受控测试（默认跳过，设置 AGYUSE_RUN_LIVE_TESTS=1 后执行）。"""

import os
import subprocess
import time

import pytest

from agyuse.dpi import enable_dpi_awareness, get_cursor_pos, get_primary_monitor
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.input_win32 import move_physical, release_all_inputs
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, focus_window_by_hwnd, list_top_windows

pytestmark = pytest.mark.skipif(
    os.environ.get("AGYUSE_RUN_LIVE_TESTS") != "1",
    reason="默认跳过桌面实机测试；设置 AGYUSE_RUN_LIVE_TESTS=1 后运行。",
)


def test_live_dpi_cursor_alignment():
    enable_dpi_awareness()
    mon = get_primary_monitor()
    assert mon.physical_rect.width >= 800
    assert mon.physical_rect.height >= 600
    assert mon.dpi_x >= 96

    target_x = mon.physical_rect.left + mon.physical_rect.width // 2
    target_y = mon.physical_rect.top + mon.physical_rect.height // 2
    move_physical(target_x, target_y)
    time.sleep(0.05)
    cx, cy = get_cursor_pos()
    assert abs(cx - target_x) <= 2
    assert abs(cy - target_y) <= 2


def test_live_notepad_batch_chinese_and_screenshot(tmp_path):
    enable_dpi_awareness()
    proc = subprocess.Popen(["notepad.exe"])
    try:
        target_win = None
        for _ in range(30):
            wins = list_top_windows(process_filter="notepad.exe")
            if wins:
                target_win = wins[0]
                break
            time.sleep(0.2)
        assert target_win is not None, "未能启动或检测到 notepad.exe 窗口"

        focus_window_by_hwnd(target_win.hwnd)
        time.sleep(0.3)

        failsafe = FailsafeMonitor(
            lock_path=tmp_path / "failsafe.lock", on_trip_release_inputs=release_all_inputs
        )
        store = ObservationStore()
        policy = PolicyEngine(
            config_path=tmp_path / "policy.json", audit_path=tmp_path / "audit.jsonl"
        )
        observer = Observer(store=store, failsafe=failsafe)
        executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)

        obs, _ = observer.observe(target=f"hwnd:{target_win.hwnd}", include_screenshot=False)
        obs_id = obs["observation_id"]

        # 选中全屏中心编辑区并输入中文 + Emoji
        test_text = "AGYUse 中文测试：高DPI与IME输入 ✅"
        res, jpeg = executor.execute_batch(
            observation_id=obs_id,
            steps=[
                ActionRequest(action="click", x=500, y=500),
                ActionRequest(action="hotkey", keys=["ctrl", "a"]),
                ActionRequest(action="type", text=test_text, input_method="unicode"),
                ActionRequest(action="wait", wait_ms=200),
            ],
            observe_after=True,
            include_screenshot=True,
        )
        assert res["ok"] is True
        assert jpeg is not None and len(jpeg) > 1000
        assert res["observation"]["observation_id"] != obs_id
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
