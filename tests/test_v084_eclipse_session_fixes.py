"""v0.8.4 Eclipse 会话 5 大缺陷修复专项自动化测试。"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agyuse import policy as agyuse_policy
from agyuse.dpi import Rect
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import WindowInfo, list_top_windows


def _import_pre_tool_use():
    """动态导入 hooks/pre_tool_use.py。"""
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    import pre_tool_use  # type: ignore

    return pre_tool_use


@pytest.mark.unit
def test_failsafe_active_session_and_stale_lock_cleanup(tmp_path: Path) -> None:
    """测试 1：验证活跃会话门控（idle -> session -> deactivate）及陈旧 failsafe.lock 自动清理。"""
    lock_path = tmp_path / "failsafe.lock"

    # 1) 写入超过 stale_lock_ttl_sec 的陈旧锁文件，初始化监控器时应自动清理
    stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    lock_path.write_text(
        json.dumps({"reason": "stale_corner_trip", "tripped_at": stale_ts}),
        encoding="utf-8",
    )

    monitor = FailsafeMonitor(
        lock_path=lock_path,
        require_active_session=True,
        stale_lock_ttl_sec=60.0,
    )
    assert monitor.is_tripped() is False
    assert not lock_path.exists()

    # 2) 空闲期 _is_session_active() 必须为 False
    assert monitor._is_session_active() is False

    # 3) 进入 execution_session 后为 True，退出后在宽限期内仍为 True，调用 deactivate_session() 后立即恢复 False
    with monitor.execution_session(grace_sec=5.0):
        assert monitor._is_session_active() is True
    assert monitor._is_session_active() is True

    monitor.deactivate_session()
    assert monitor._is_session_active() is False


@pytest.mark.unit
def test_pre_tool_use_screen_target_host_boundary(tmp_path: Path, monkeypatch) -> None:
    """测试 2：前台为宿主 antigravity.exe 且 target='screen' 时，按实际点击坐标命中进程决定 allow/deny。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))

    (data_dir / "policy.json").write_text(
        json.dumps(
            {
                "protect_host_app": True,
                "allowlist": ["explorer.exe", "notepad.exe"],
                "host_processes": ["antigravity.exe"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (data_dir / "recent_observations.json").write_text(
        json.dumps(
            {
                "obs_screen_1": {
                    "target": "screen",
                    "target_rect": [0, 0, 1920, 1080],
                    "expires_epoch": time.time() + 120.0,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    hook = _import_pre_tool_use()
    payload = {
        "toolCall": {
            "name": "computer_act",
            "args": {
                "action": "double_click",
                "x": 120,
                "y": 240,
                "observation_id": "obs_screen_1",
            },
        }
    }

    # 命中桌面 explorer.exe -> allow
    monkeypatch.setattr(hook, "_get_window_at_point", lambda _px, _py: ("explorer.exe", "Program Manager"))
    res_allow = hook.evaluate(payload, fg_process="antigravity.exe", fg_title="Antigravity")
    assert res_allow["decision"] == "allow"

    # 命中宿主 antigravity.exe -> deny
    monkeypatch.setattr(hook, "_get_window_at_point", lambda _px, _py: ("antigravity.exe", "Antigravity"))
    res_deny = hook.evaluate(payload, fg_process="antigravity.exe", fg_title="Antigravity")
    assert res_deny["decision"] == "deny"


@pytest.mark.unit
def test_list_top_windows_matches_eclipsec_for_eclipse_filter(monkeypatch) -> None:
    """测试 3：list_top_windows(process_filter='eclipse.exe') 能匹配 eclipsec.exe 进程。"""
    fake_windows = {
        101: WindowInfo(
            hwnd=101,
            pid=2001,
            process="eclipsec.exe",
            title="eclipse-workspace - Eclipse IDE",
            rect=Rect(0, 0, 1280, 800),
            is_foreground=True,
            is_minimized=False,
            is_elevated=False,
        ),
        102: WindowInfo(
            hwnd=102,
            pid=2002,
            process="notepad.exe",
            title="无标题 - 记事本",
            rect=Rect(100, 100, 700, 500),
            is_foreground=False,
            is_minimized=False,
            is_elevated=False,
        ),
    }

    fake_user32 = SimpleNamespace(
        GetForegroundWindow=lambda: 101,
        IsWindowVisible=lambda _hwnd: True,
        IsIconic=lambda _hwnd: False,
        GetWindowLongW=lambda _hwnd, _idx: 0,
        EnumWindows=lambda cb, _lp: [cb(hwnd, 0) for hwnd in fake_windows],
    )

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(agyuse_policy, "enable_dpi_awareness", lambda: None)
    monkeypatch.setattr(agyuse_policy, "WNDENUMPROC", lambda fn: fn)
    monkeypatch.setattr(
        agyuse_policy,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=fake_user32)),
    )
    monkeypatch.setattr(
        agyuse_policy,
        "get_window_info",
        lambda hwnd, fg_hwnd=0: fake_windows.get(int(hwnd)),
    )

    matched = list_top_windows(process_filter="eclipse.exe")
    assert len(matched) == 1
    assert matched[0].hwnd == 101
    assert matched[0].process == "eclipsec.exe"


@pytest.mark.unit
def test_human_yield_ignores_accidental_mouse_bump_and_transient_spike(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """测试 4：误触鼠标小幅偏移 (<150px) 或短时瞬态抖动 (<confirm_ms) 绝不触发退出，持续接管才让权。"""
    from agyuse.config import PolicyConfig, clear_policy_cache

    clear_policy_cache()
    cfg = PolicyConfig(
        human_yield_enabled=True,
        human_yield_threshold_px=150,
        human_yield_grace_ms=40,
        human_yield_confirm_ms=120,
    )
    pos = {"xy": (500, 500)}
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: pos["xy"])

    lock_path = tmp_path / "failsafe.lock"
    fs = FailsafeMonitor(lock_path=lock_path)
    fs.record_agent_cursor(500, 500, grace_ms=40)
    time.sleep(0.05)

    # 1) 误触鼠标移动 90px (< 150px) -> 即使持续保持也不触发让权
    pos["xy"] = (590, 500)
    assert fs.check_human_yield(cfg) is False
    time.sleep(0.14)
    assert fs.check_human_yield(cfg) is False
    assert fs.is_human_yielded() is False

    # 2) 短时瞬态抖动 >= 150px 但未持续过 confirm_ms 且很快回弹 -> 重置候选状态不误触发
    pos["xy"] = (700, 500)
    assert fs.check_human_yield(cfg) is False
    time.sleep(0.04)
    assert fs.check_human_yield(cfg) is False
    pos["xy"] = (520, 500)
    assert fs.check_human_yield(cfg) is False
    assert fs.is_human_yielded() is False

    # 3) 持续主动接管 (>= 150px 且维持 >= 120ms) -> 正常柔性让权，绝不写死锁文件
    pos["xy"] = (720, 500)
    assert fs.check_human_yield(cfg) is False
    time.sleep(0.13)
    assert fs.check_human_yield(cfg) is True
    assert fs.is_human_yielded() is True
    assert not lock_path.exists()
