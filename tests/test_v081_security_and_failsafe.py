"""AGYUse v0.8.1 安全护栏、Failsafe、控制台与安装脚本专项单元测试。"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agyuse import config as agyuse_config
from agyuse import console_app, failsafe, policy
from agyuse.dpi import MonitorInfo, Rect
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.scope_pin import ScopePinManager


def _import_pre_tool_use():
    """动态导入 hooks/pre_tool_use.py。"""
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    import pre_tool_use  # type: ignore

    return pre_tool_use


def _make_win(
    hwnd: int = 1001,
    pid: int = 4200,
    process: str = "notepad.exe",
    title: str = "无标题 - 记事本",
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=Rect(0, 0, 800, 600),
        is_foreground=True,
        is_minimized=False,
        is_elevated=False,
    )


def _setup_policy_env(tmp_path: Path, monkeypatch, policy_dict: dict | None = None) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    agyuse_config.clear_policy_cache()
    if policy_dict is not None:
        (data_dir / "policy.json").write_text(
            json.dumps(policy_dict, ensure_ascii=False), encoding="utf-8"
        )
    return data_dir


# ---------------------------------------------------------------------------
# 1. config.py 与 hooks/pre_tool_use.py 名单同步及辅助路径
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_lists_synced_between_config_and_hook():
    hook = _import_pre_tool_use()

    expected_hard_block = {
        "consent.exe",
        "logonui.exe",
        "securityagent",
        "coreautha",
        "loginwindow",
        "universalaccessauthwarn",
        "authorizationhost",
        "coreauthui",
        "coreauthd",
    }
    assert expected_hard_block.issubset(set(agyuse_config.HARD_BLOCK_PROCESSES))
    assert set(agyuse_config.HARD_BLOCK_PROCESSES) == set(hook.HARD_BLOCK_PROCESSES)

    expected_allow_items = {
        "访达",
        "文本编辑",
        "预览",
        "计算器",
        "备忘录",
        "microsoft word",
        "microsoft excel",
        "microsoft powerpoint",
        "pages",
        "numbers",
        "keynote",
    }
    assert expected_allow_items.issubset(set(agyuse_config.DEFAULT_ALLOWLIST))
    assert set(agyuse_config.DEFAULT_ALLOWLIST) == set(hook.DEFAULT_ALLOWLIST)

    expected_confirm_items = {
        "终端",
        "系统设置",
        "活动监视器",
        "钥匙串访问",
        "visual studio code",
    }
    assert expected_confirm_items.issubset(set(agyuse_config.DEFAULT_CONFIRM_REQUIRED))
    assert set(agyuse_config.DEFAULT_CONFIRM_REQUIRED) == set(hook.DEFAULT_CONFIRM_REQUIRED)


@pytest.mark.unit
def test_get_recent_observations_path(tmp_path, monkeypatch):
    target_dir = tmp_path / "plugin_data"
    monkeypatch.setenv("PLUGIN_DATA", str(target_dir))

    p_no_create = agyuse_config.get_recent_observations_path(ensure_exists=False)
    assert p_no_create == target_dir / "recent_observations.json"
    assert not target_dir.exists()

    p_created = agyuse_config.get_recent_observations_path(ensure_exists=True)
    assert p_created == target_dir / "recent_observations.json"
    assert target_dir.is_dir()


# ---------------------------------------------------------------------------
# 2. policy.py 热键归一化与 DWM Extended Frame Bounds 裁剪
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_hotkey_command_alias_matches(tmp_path, monkeypatch):
    _setup_policy_env(
        tmp_path,
        monkeypatch,
        {"confirm_hotkeys": ["command+q", "cmd+shift+s"]},
    )
    engine = PolicyEngine()
    assert engine.matches_confirm_hotkey(["cmd", "q"]) == "command+q"
    assert engine.matches_confirm_hotkey(["command", "q"]) == "command+q"
    assert engine.matches_confirm_hotkey(["rshift", "command", "s"]) == "cmd+shift+s"


@pytest.mark.unit
def test_get_window_info_uses_extended_frame_bounds_when_not_minimized(monkeypatch):
    if sys.platform != "win32":
        pytest.skip("Win32 专属测试")

    class _FakeUser32:
        def __init__(self, minimized: bool):
            self._minimized = minimized

        def IsWindow(self, hwnd):
            return True

        def GetWindowThreadProcessId(self, hwnd, pid_ptr):
            pid_ptr._obj.value = 1234
            return 1

        def GetWindowRect(self, hwnd, rect_ptr):
            rect_ptr._obj.left = 100
            rect_ptr._obj.top = 100
            rect_ptr._obj.right = 916
            rect_ptr._obj.bottom = 708
            return True

        def GetWindowTextLengthW(self, hwnd):
            return 4

        def GetWindowTextW(self, hwnd, buf, n):
            buf.value = "Test"
            return 4

        def GetForegroundWindow(self):
            return 1001

        def IsIconic(self, hwnd):
            return self._minimized

    monkeypatch.setattr(policy, "enable_dpi_awareness", lambda: None)
    monkeypatch.setattr(policy, "get_process_name_by_pid", lambda pid: "notepad.exe")
    monkeypatch.setattr(policy, "is_process_elevated", lambda pid=None: False)

    # 1) 未最小化且 get_extended_frame_bounds 返回有效矩形时应覆盖阴影边界
    fake_u32 = _FakeUser32(minimized=False)
    monkeypatch.setattr(policy.ctypes, "windll", SimpleNamespace(user32=fake_u32))
    with patch("agyuse.dpi.get_extended_frame_bounds", return_value=Rect(107, 100, 909, 701)):
        info = policy.get_window_info(1001)
    assert info is not None
    assert info.rect == Rect(107, 100, 909, 701)

    # 2) 返回空/零宽高/异常时安全回退到 GetWindowRect
    with patch("agyuse.dpi.get_extended_frame_bounds", return_value=Rect(0, 0, 0, 0)):
        info_zero = policy.get_window_info(1001)
    assert info_zero is not None and info_zero.rect == Rect(100, 100, 916, 708)

    with patch("agyuse.dpi.get_extended_frame_bounds", side_effect=RuntimeError("dwm fail")):
        info_err = policy.get_window_info(1001)
    assert info_err is not None and info_err.rect == Rect(100, 100, 916, 708)

    # 3) 最小化窗口不调用 DWM 替换
    monkeypatch.setattr(policy.ctypes, "windll", SimpleNamespace(user32=_FakeUser32(minimized=True)))
    with patch("agyuse.dpi.get_extended_frame_bounds", return_value=Rect(10, 10, 50, 50)) as mock_ext:
        info_min = policy.get_window_info(1001)
    assert info_min is not None
    assert info_min.is_minimized is True
    assert info_min.rect == Rect(100, 100, 916, 708)
    mock_ext.assert_not_called()


# ---------------------------------------------------------------------------
# 3. scope_pin.py 修复单窗口锁定越界漏洞
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_scope_pin_hwnd_rejects_other_titled_window_same_process(tmp_path):
    mgr = ScopePinManager(path=tmp_path / "scope_pin.json")
    mgr.pin(hwnd=1001, pid=4200, process="notepad.exe", title="Doc1.txt")

    # 精确匹配 HWND 放行
    ok_exact, _ = mgr.check_window_allowed(_make_win(hwnd=1001, pid=4200, process="notepad.exe", title="Doc1.txt"))
    assert ok_exact is True

    # 同进程无标题弹出菜单豁免放行，且同 PID 常见“另存为”模态子框豁免放行
    ok_popup, _ = mgr.check_window_allowed(_make_win(hwnd=1002, pid=4200, process="notepad.exe", title="   "))
    assert ok_popup is True
    ok_modal, _ = mgr.check_window_allowed(_make_win(hwnd=1003, pid=4200, process="notepad.exe", title="另存为"))
    assert ok_modal is True

    # 同进程但拥有非空独立标题的另一主窗口拒绝越界（当带窗口标题锁定或纯 HWND 锁定时）
    ok_other_titled, reason_titled = mgr.check_window_allowed(
        _make_win(hwnd=2002, pid=4200, process="notepad.exe", title="另一个独立窗口.txt")
    )
    assert ok_other_titled is False
    assert "Doc1.txt" in reason_titled

    mgr.pin(hwnd=1001)
    ok_other_win, reason = mgr.check_window_allowed(
        _make_win(hwnd=2002, pid=4200, process="notepad.exe", title="另一个独立窗口.txt")
    )
    assert ok_other_win is False
    assert "HWND=1001" in reason

    # 不同进程的无标题窗口也应拒绝
    ok_diff_proc, _ = mgr.check_window_allowed(
        _make_win(hwnd=3003, pid=9999, process="calc.exe", title="")
    )
    assert ok_diff_proc is False


# ---------------------------------------------------------------------------
# 4. hooks/pre_tool_use.py 高危越权绕过拦截
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_hook_blocks_self_filled_safety_acknowledgement(tmp_path, monkeypatch):
    _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    res_act = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "x": 100, "y": 100, "safety_acknowledgement": True},
            }
        },
        fg_process="notepad.exe",
        fg_title="无标题 - 记事本",
    )
    assert res_act["decision"] == "ask"
    assert "safety_acknowledgement=true" in res_act["reason"]

    res_batch = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_batch",
                "args": {
                    "steps": [{"action": "click", "x": 10, "y": 10}],
                    "safety_acknowledgement": True,
                },
            }
        },
        fg_process="notepad.exe",
        fg_title="无标题 - 记事本",
    )
    assert res_batch["decision"] == "ask"

    # 纯视觉 annotate 仍允许放行
    res_ann = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "annotate", "safety_acknowledgement": True},
            }
        },
        fg_process="notepad.exe",
        fg_title="无标题 - 记事本",
    )
    assert res_ann["decision"] == "allow"

    # 宿主进程仍优先 deny，不被 safety_acknowledgement 降级为 ask
    res_host = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {
                    "action": "click",
                    "background_mode": "foreground",
                    "safety_acknowledgement": True,
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_host["decision"] == "deny"


@pytest.mark.unit
def test_hook_validates_recent_observations_binding(tmp_path, monkeypatch):
    data_dir = _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    now = time.time()
    obs_data = {
        "obs_allow": {
            "process": "notepad.exe",
            "title": "草稿.txt",
            "hwnd": 101,
            "pid": 1111,
            "expires_epoch": now + 60,
        },
        "obs_confirm": {
            "process": "pwsh.exe",
            "title": "Windows PowerShell",
            "hwnd": 102,
            "pid": 2222,
            "expires_epoch": now + 60,
        },
        "obs_unlisted": {
            "process": "custom_tool.exe",
            "title": "Custom Tool",
            "hwnd": 103,
            "pid": 3333,
            "expires_epoch": now + 60,
        },
        "obs_title": {
            "process": "notepad.exe",
            "title": "收银台支付确认",
            "hwnd": 104,
            "pid": 4444,
            "expires_epoch": now + 60,
        },
        "obs_host": {
            "process": "antigravity.exe",
            "title": "Antigravity",
            "hwnd": 105,
            "pid": 5555,
            "expires_epoch": now + 60,
        },
        "obs_hard": {
            "process": "loginwindow",
            "title": "Login",
            "hwnd": 106,
            "pid": 6666,
            "expires_epoch": now + 60,
        },
        "obs_expired": {
            "process": "pwsh.exe",
            "title": "Expired",
            "hwnd": 107,
            "pid": 7777,
            "expires_epoch": now - 10,
        },
    }
    (data_dir / "recent_observations.json").write_text(json.dumps(obs_data), encoding="utf-8")

    def _eval(obs_id: str, bg_mode: str = "auto"):
        return hook.evaluate(
            {
                "toolCall": {
                    "name": "computer_act",
                    "args": {
                        "action": "click",
                        "observation_id": obs_id,
                        "background_mode": bg_mode,
                    },
                }
            },
            fg_process="antigravity.exe",
            fg_title="Antigravity",
        )

    assert _eval("obs_allow")["decision"] == "allow"
    assert _eval("obs_confirm")["decision"] == "ask"
    assert _eval("obs_unlisted")["decision"] == "ask"
    assert _eval("obs_title")["decision"] == "ask"
    assert _eval("obs_host")["decision"] == "deny"
    assert _eval("obs_hard")["decision"] == "deny"
    # 过期观测不误拦（兼容旧测试无 observation_id 放行）
    assert _eval("obs_expired")["decision"] == "allow"

    # 开启 @App 围栏锁定 notepad.exe (hwnd=101) 时，auto/background 跨应用绑定应直接 deny
    (data_dir / "scope_pin.json").write_text(
        json.dumps(
            {
                "pinned": True,
                "target_hwnd": 101,
                "target_pid": 1111,
                "target_process": "notepad.exe",
                "target_title": "草稿.txt",
            }
        ),
        encoding="utf-8",
    )
    assert _eval("obs_allow", "background")["decision"] == "allow"
    assert _eval("obs_confirm", "auto")["decision"] == "deny"
    assert _eval("obs_title", "background")["decision"] == "deny"


@pytest.mark.unit
def test_hook_focus_window_hardening(tmp_path, monkeypatch):
    _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    def _focus(target_process=None, target_title=None, in_batch: bool = False):
        step = {"action": "focus_window"}
        if target_process is not None:
            step["target_process"] = target_process
        if target_title is not None:
            step["target_title"] = target_title
        if in_batch:
            return hook.evaluate(
                {"toolCall": {"name": "computer_batch", "args": {"steps": [step]}}},
                fg_process="notepad.exe",
                fg_title="记事本",
            )
        return hook.evaluate(
            {"toolCall": {"name": "computer_act", "args": step}},
            fg_process="notepad.exe",
            fg_title="记事本",
        )

    # 未传 target_process 但标题匹配宿主进程 -> deny
    assert _focus(target_title="Antigravity")["decision"] == "deny"
    assert _focus(target_process="antigravity.exe", in_batch=True)["decision"] == "deny"
    assert _focus(target_process="coreauthui")["decision"] == "deny"
    assert _focus(target_title="支付宝收银台")["decision"] == "ask"
    assert _focus(target_process="pwsh.exe")["decision"] == "ask"
    assert _focus(target_process="unknown_tool.exe")["decision"] == "ask"
    assert _focus(target_process="notepad.exe")["decision"] == "allow"
    assert _focus(target_process="notepad")["decision"] == "allow"


@pytest.mark.unit
def test_hook_type_implicit_hotkeys(tmp_path, monkeypatch):
    _setup_policy_env(
        tmp_path,
        monkeypatch,
        {"confirm_hotkeys": ["ctrl+a", "cmd+a", "enter"]},
    )
    hook = _import_pre_tool_use()

    res_clear = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {
                    "action": "type_text_at",
                    "x": 100,
                    "y": 100,
                    "text": "hello",
                    "clear_before_typing": True,
                },
            }
        },
        fg_process="notepad.exe",
        fg_title="记事本",
    )
    assert res_clear["decision"] == "ask"

    res_enter = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_batch",
                "args": {
                    "steps": [{"action": "type", "text": "world", "press_enter": True}],
                },
            }
        },
        fg_process="notepad.exe",
        fg_title="记事本",
    )
    assert res_enter["decision"] == "ask"

    # 未触发受控热键时放行
    res_plain = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "type", "text": "hello"},
            }
        },
        fg_process="notepad.exe",
        fg_title="记事本",
    )
    assert res_plain["decision"] == "allow"


# ---------------------------------------------------------------------------
# 5. failsafe.py 线程锁、Windows 快击 Esc 不吞键与阶梯多屏热区
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_failsafe_restore_from_disk_lock_and_win32_fast_double_esc(tmp_path, monkeypatch):
    lock_file = tmp_path / "failsafe.lock"
    lock_file.write_text('{"reason": "disk lock", "tripped_at": "2026-01-01T00:00:00Z"}', encoding="utf-8")
    mon_restored = FailsafeMonitor(lock_path=lock_file)
    assert mon_restored.is_tripped() is True
    assert mon_restored.status()["reason"] == "disk lock"

    if sys.platform != "win32":
        return

    mon = FailsafeMonitor(lock_path=tmp_path / "failsafe2.lock")
    cfg = SimpleNamespace(failsafe_hotkey="esc", failsafe_esc_mode="double_lock", esc_double_tap_ms=450)

    # 序列:
    # 1) 0x8001: 按下中且有按下记录 -> 第1击（软中断）
    # 2) 0x8000: 仍长按中 -> 不重复计数
    # 3) 0x0001: 25ms 内迅速松开又再次点按并已松开（仅低位 0x0001 为 1）-> 第2击（硬急停 trip）
    states = iter([0x8001, 0x8000, 0x0001])

    class _FakeUser32:
        def GetAsyncKeyState(self, vk):
            return next(states, 0)

    monkeypatch.setattr(failsafe.ctypes, "windll", SimpleNamespace(user32=_FakeUser32()))

    mon._poll_win32_esc_edge(cfg)
    assert mon.is_soft_interrupted() is True
    assert mon.is_tripped() is False

    mon._poll_win32_esc_edge(cfg)
    assert mon.is_tripped() is False

    mon._poll_win32_esc_edge(cfg)
    assert mon.is_tripped() is True


@pytest.mark.unit
def test_failsafe_stepped_multimonitor_corners_and_seam(tmp_path, monkeypatch):
    mon = FailsafeMonitor(lock_path=tmp_path / "failsafe_corner.lock")

    # 阶梯双屏：左屏 (0, 300, 1920, 1380)，右屏 (1920, 0, 3840, 1080)
    stepped_monitors = [
        MonitorInfo(0, "DISPLAY1", True, Rect(0, 300, 1920, 1380), Rect(0, 300, 1920, 1340), 96, 96),
        MonitorInfo(1, "DISPLAY2", False, Rect(1920, 0, 3840, 1080), Rect(1920, 0, 3840, 1040), 96, 96),
    ]
    pos = [500, 500]
    monkeypatch.setattr(failsafe, "get_virtual_screen_rect", lambda: Rect(0, 0, 3840, 1380))
    monkeypatch.setattr(failsafe, "list_monitors", lambda: stepped_monitors)
    monkeypatch.setattr(failsafe, "get_cursor_pos", lambda: tuple(pos))

    # 先离开热区 arm
    assert mon._is_in_corner() is False
    # 左屏真实物理左上外角 (1, 301) 应触发
    pos[:] = [1, 301]
    assert mon._is_in_corner() is True

    # 重新 arm 后测右屏真实物理左上外角 (1921, 1) 应触发
    pos[:] = [500, 500]
    mon._corner_armed = False
    assert mon._is_in_corner() is False
    pos[:] = [1921, 1]
    assert mon._is_in_corner() is True

    # 并排双屏：左屏 (-1920, 0, 0, 1080)，右屏 (0, 0, 1920, 1080)，接缝 (0, 0) 绝不误触
    flat_monitors = [
        MonitorInfo(0, "DISPLAY1", False, Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), 96, 96),
        MonitorInfo(1, "DISPLAY2", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96),
    ]
    mon2 = FailsafeMonitor(lock_path=tmp_path / "failsafe_flat.lock")
    pos2 = [500, 500]
    monkeypatch.setattr(failsafe, "get_virtual_screen_rect", lambda: Rect(-1920, 0, 1920, 1080))
    monkeypatch.setattr(failsafe, "list_monitors", lambda: flat_monitors)
    monkeypatch.setattr(failsafe, "get_cursor_pos", lambda: tuple(pos2))

    assert mon2._is_in_corner() is False
    pos2[:] = [0, 0]
    assert mon2._is_in_corner() is False
    pos2[:] = [-1919, 1]
    assert mon2._is_in_corner() is True


# ---------------------------------------------------------------------------
# 6. console_app.py v0.8.1 状态字段与 HTML UI 组件
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_console_app_v081_state_and_html(tmp_path):
    state = console_app.build_console_state(
        policy_data={
            "platform": "darwin",
            "macos_permissions": {"accessibility": False, "screen_recording": True},
            "allowlist": ["notepad.exe", "访达"],
        },
        failsafe_status={"tripped": False, "soft_interrupted": True},
        pin_status={"pinned": False},
        windows=[],
        audit_log_path=tmp_path / "missing_audit.jsonl",
    )
    assert state["version"] == "0.8.1"
    assert state["policy"]["macos_permissions"] == {
        "accessibility": False,
        "screen_recording": True,
    }
    assert state["failsafe"]["soft_interrupted"] is True

    html = console_app.get_console_app_html()
    assert "0.8.1" in html
    assert "0.7.0" not in html
    assert "macosPermBanner" in html
    assert "allowlistChips" in html
    assert "remove_process" in html


# ---------------------------------------------------------------------------
# 7. install.ps1 契约与 hooks.json 绝对路径替换
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_install_ps1_rewrites_hooks_json_without_policy_json():
    repo_root = Path(__file__).resolve().parent.parent
    script = (repo_root / "install.ps1").read_text(encoding="utf-8")
    assert "policy.json" not in script
    assert "AGY" + "-use" not in script
    assert "hooks.json" in script
    assert "hooks/run_hook.cmd" in script
    assert "hooks\\run_hook.cmd" in script
