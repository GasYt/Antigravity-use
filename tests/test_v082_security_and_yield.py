"""AGYUse v0.8.2 安全护栏修复、O1 配置底座、O2 键盘让权与 O3 高危控件检查点单元测试。"""

from __future__ import annotations

import ctypes
import json
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace

import pytest

from agyuse import config as agyuse_config
from agyuse import failsafe, scope_pin
from agyuse.config import (
    DEFAULT_CONFIRM_CONTROL_KEYWORDS,
    SPEED_PROFILE_PARAMS,
    VALID_SPEED_PROFILES,
    PolicyConfig,
    clear_policy_cache,
    get_speed_profile_params,
    load_policy_config,
    save_policy_config,
)
from agyuse.dpi import Rect
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.scope_pin import _is_owned_by_target_hwnd

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"


def _import_pre_tool_use():
    """动态导入 hooks/pre_tool_use.py。"""
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    import pre_tool_use  # type: ignore

    return pre_tool_use


def _setup_policy_env(tmp_path: Path, monkeypatch, policy_dict: dict | None = None) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    clear_policy_cache()
    if policy_dict is not None:
        (data_dir / "policy.json").write_text(
            json.dumps(policy_dict, ensure_ascii=False), encoding="utf-8"
        )
    return data_dir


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


# ---------------------------------------------------------------------------
# 1. BUG-01：focus_window 子串匹配方向绕过修复
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bug01_focus_window_substring_bypass_blocked(tmp_path: Path, monkeypatch) -> None:
    _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    def _eval_focus(target_process: str, in_batch: bool = False) -> dict:
        step = {"action": "focus_window", "target_process": target_process}
        if in_batch:
            payload = {"toolCall": {"name": "computer_batch", "args": {"steps": [step]}}}
        else:
            payload = {"toolCall": {"name": "computer_act", "args": step}}
        return hook.evaluate(payload, fg_process="notepad.exe", fg_title="记事本")

    # "co" 命中 HARD_BLOCK_PROCESSES (consent.exe / coreautha)，不可被白名单或 len>=3 绕过
    assert _eval_focus("co")["decision"] == "deny"
    assert _eval_focus("co", in_batch=True)["decision"] == "deny"
    # "consent" 不得降级为 ask，必须严格 deny
    assert _eval_focus("consent")["decision"] == "deny"
    # "win" 命中 loginwindow，不可被 winword.exe 白名单放行
    assert _eval_focus("win")["decision"] == "deny"

    # "power" 命中 confirm_required (powershell.exe)，不得因命中 microsoft powerpoint 而放行
    assert _eval_focus("power")["decision"] == "ask"
    assert _eval_focus("power", in_batch=True)["decision"] == "ask"
    assert _eval_focus("code")["decision"] == "ask"

    # 纯白名单短名与全名保持 allow
    assert _eval_focus("notepad")["decision"] == "allow"
    assert _eval_focus("notepad.exe")["decision"] == "allow"


# ---------------------------------------------------------------------------
# 2. BUG-03：Hook @App 靶向围栏同 PID 模态对话框豁免与单窗口隔离
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bug03_hook_scope_pin_modal_dialog_exemption(tmp_path: Path, monkeypatch) -> None:
    data_dir = _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    (data_dir / "scope_pin.json").write_text(
        json.dumps(
            {
                "pinned": True,
                "target_hwnd": 1001,
                "target_pid": 4200,
                "target_process": "notepad.exe",
                "target_title": "無標題 - 記事本",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    now = time.time()
    (data_dir / "recent_observations.json").write_text(
        json.dumps(
            {
                "obs_modal_cn": {
                    "hwnd": 1003,
                    "pid": 4200,
                    "process": "notepad.exe",
                    "title": "另存为",
                    "expires_epoch": now + 60,
                },
                "obs_modal_en": {
                    "hwnd": 1004,
                    "pid": 4200,
                    "process": "notepad.exe",
                    "title": "Save As",
                    "expires_epoch": now + 60,
                },
                "obs_other_main": {
                    "hwnd": 2002,
                    "pid": 4200,
                    "process": "notepad.exe",
                    "title": "另一个独立窗口.txt",
                    "expires_epoch": now + 60,
                },
                "obs_diff_pid_modal": {
                    "hwnd": 3003,
                    "pid": 9999,
                    "process": "notepad.exe",
                    "title": "另存为",
                    "expires_epoch": now + 60,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def _eval_click(obs_id: str) -> dict:
        return hook.evaluate(
            {
                "toolCall": {
                    "name": "computer_act",
                    "args": {"action": "click", "observation_id": obs_id, "background_mode": "auto"},
                }
            },
            fg_process="antigravity.exe",
            fg_title="Antigravity",
        )

    assert _eval_click("obs_modal_cn")["decision"] == "allow"
    assert _eval_click("obs_modal_en")["decision"] == "allow"
    # 同 PID 但拥有独立非模态标题的另一主窗口必须继续拒绝
    assert _eval_click("obs_other_main")["decision"] == "deny"
    # 不同 PID 即使标题为“另存为”也必须拒绝
    assert _eval_click("obs_diff_pid_modal")["decision"] == "deny"


# ---------------------------------------------------------------------------
# 3. BUG-05：scope_pin.py GetWindow 64 位安全 ctypes 原型与高位句柄链路
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_bug05_scope_pin_getwindow_64bit_prototype_and_high_hwnd(monkeypatch) -> None:
    if sys.platform == "win32":
        scope_pin._configure_win32_prototypes()
        get_win = ctypes.windll.user32.GetWindow
        assert list(get_win.argtypes or []) == [wintypes.HWND, wintypes.UINT]
        assert get_win.restype == wintypes.HWND

    high_target = 0x0000000180001234
    high_child = 0x0000000180005678
    high_mid = 0x0000000080009999

    def _fake_get_window(hwnd: int, cmd: int) -> int:
        assert cmd == scope_pin._GW_OWNER
        if hwnd == high_child:
            return high_mid
        if hwnd == high_mid:
            return high_target
        return 0

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        scope_pin.ctypes,
        "windll",
        SimpleNamespace(user32=SimpleNamespace(GetWindow=_fake_get_window)),
        raising=False,
    )
    assert _is_owned_by_target_hwnd(high_child, high_target) is True
    assert _is_owned_by_target_hwnd(high_child, 0x0000000180000001) is False


# ---------------------------------------------------------------------------
# 4. P0-2：computer_policy(op="get") 夹带写参数强制 force_ask
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_p02_hook_policy_get_rejects_smuggled_write_args(tmp_path: Path, monkeypatch) -> None:
    _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    def _eval_policy(args: dict) -> dict:
        return hook.evaluate(
            {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": args}}
        )

    assert _eval_policy({})["decision"] == "allow"
    assert _eval_policy({"op": "get"})["decision"] == "allow"
    assert (
        _eval_policy(
            {
                "op": "get",
                "toolSummary": "Inspect policy",
                "reason": "status",
                "speed_profile": None,
                "control_keywords": None,
            }
        )["decision"]
        == "allow"
    )

    for smuggled in (
        {"op": "get", "speed_profile": "fast"},
        {"op": "get", "control_keywords": ["custom"]},
        {"op": "get", "enabled": False},
        {"op": "GET", "confirm_mode": "strict"},
        {"op": "get", "process_name": "pwsh.exe"},
    ):
        res = _eval_policy(smuggled)
        assert res["decision"] == "force_ask", f"args={smuggled} got {res}"


# ---------------------------------------------------------------------------
# 5. O1：SpeedProfile 与 PolicyConfig 序列化底座
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_o1_speed_profile_params_and_policy_config_serialization(tmp_path: Path) -> None:
    clear_policy_cache()
    assert VALID_SPEED_PROFILES == frozenset({"deliberate", "balanced", "fast"})
    assert set(SPEED_PROFILE_PARAMS.keys()) == {"deliberate", "balanced", "fast"}

    deliberate = get_speed_profile_params("deliberate")
    balanced = get_speed_profile_params("balanced")
    fast = get_speed_profile_params("fast")
    assert deliberate["drag_steps"] > balanced["drag_steps"] > fast["drag_steps"]
    assert deliberate["inter_step_sec"] > balanced["inter_step_sec"] > fast["inter_step_sec"]
    assert deliberate["settle_scale"] > balanced["settle_scale"] > fast["settle_scale"]
    # 非法、空值或非字符串输入均安全回退到 balanced 且返回副本
    for bad_profile in ("unknown_mode", None, "", 123, True, ["fast"]):
        fallback = get_speed_profile_params(bad_profile)  # type: ignore[arg-type]
        assert fallback == balanced
    fallback = get_speed_profile_params("unknown_mode")
    fallback["drag_steps"] = 999
    assert get_speed_profile_params("balanced")["drag_steps"] == 10
    assert PolicyConfig.from_dict({"speed_profile": 123}).speed_profile == "balanced"
    assert PolicyConfig.from_dict({"speed_profile": True}).speed_profile == "balanced"
    assert PolicyConfig(speed_profile=123).normalized().speed_profile == "balanced"  # type: ignore[arg-type]

    # to_dict / from_dict 与磁盘持久化向后兼容
    cfg_path = tmp_path / "policy.json"
    cfg = PolicyConfig(
        speed_profile="FAST",
        confirm_control_keywords=["  Format Disk  ", "永久删除"],
        human_keyboard_yield_enabled=False,
    ).normalized()
    assert cfg.speed_profile == "fast"
    assert cfg.confirm_control_keywords == ["format disk", "永久删除"]
    assert cfg.human_keyboard_yield_enabled is False

    raw = cfg.to_dict()
    restored = PolicyConfig.from_dict(raw)
    assert restored.speed_profile == "fast"
    assert restored.confirm_control_keywords == ["format disk", "永久删除"]
    assert restored.human_keyboard_yield_enabled is False

    save_policy_config(cfg, path=cfg_path)
    loaded = load_policy_config(path=cfg_path)
    assert loaded.speed_profile == "fast"
    assert loaded.confirm_control_keywords == ["format disk", "永久删除"]
    assert loaded.human_keyboard_yield_enabled is False

    # 缺失新增字段的旧版 JSON 自动回退默认值
    legacy_path = tmp_path / "legacy_policy.json"
    legacy_path.write_text(json.dumps({"confirm_mode": "balanced"}), encoding="utf-8")
    legacy_loaded = load_policy_config(path=legacy_path)
    assert legacy_loaded.speed_profile == "balanced"
    assert legacy_loaded.confirm_control_keywords == list(DEFAULT_CONFIRM_CONTROL_KEYWORDS)
    assert legacy_loaded.human_keyboard_yield_enabled is True


# ---------------------------------------------------------------------------
# 6. O2：物理键盘接管让权底座与防误触三不变量
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_o2_keyboard_yield_rising_edge_and_invariants(tmp_path: Path, monkeypatch) -> None:
    lock_path = tmp_path / "failsafe.lock"
    mon = FailsafeMonitor(lock_path=lock_path)
    cfg = PolicyConfig(
        human_yield_enabled=True,
        human_yield_threshold_px=32,
        human_keyboard_yield_enabled=True,
    )

    monkeypatch.setattr(failsafe, "get_cursor_pos", lambda: (500, 500))

    # 不变量 1：后台模式（未登记 _agent_cursor_pos）即便探测函数被覆写也绝不触发
    monkeypatch.setattr(mon, "_probe_physical_keyboard_typing", lambda: "A")
    assert mon.check_human_yield(cfg) is False
    assert mon.is_human_yielded() is False

    # 不变量 2：Agent 自注入按键抑制窗口期（mark_agent_key_activity）内免触发
    mon.record_agent_cursor(500, 500, grace_ms=0)
    mon.mark_agent_key_activity(grace_ms=400)
    assert mon.check_human_yield(cfg) is False

    # 抑制期结束后（grace_ms=0）探测到键盘输入 -> 柔性让权（不写锁文件），reason 含 keyboard
    mon.clear_human_yield(clear_cursor=True)
    mon.record_agent_cursor(500, 500, grace_ms=0)
    assert mon.check_human_yield(cfg) is True
    assert mon.is_human_yielded() is True
    assert mon.is_tripped() is False
    assert not lock_path.exists()
    assert "keyboard" in mon.status()["yield_reason"].lower()

    # human_keyboard_yield_enabled=False 时忽略键盘探测
    mon.clear_human_yield(clear_cursor=True)
    mon.record_agent_cursor(500, 500, grace_ms=0)
    cfg_no_kbd = PolicyConfig(human_yield_enabled=True, human_keyboard_yield_enabled=False)
    assert mon.check_human_yield(cfg_no_kbd) is False


@pytest.mark.unit
def test_o2_probe_physical_keyboard_win32_rising_edge_and_unstarted_guard(
    tmp_path: Path, monkeypatch
) -> None:
    mon = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    key_states: dict[int, int] = {0x41: 0x8000}

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(
        failsafe.ctypes,
        "windll",
        SimpleNamespace(
            user32=SimpleNamespace(GetAsyncKeyState=lambda vk: key_states.get(vk, 0))
        ),
        raising=False,
    )

    # 不变量 3：哨兵线程未运行（_running=False）时，即使 GetAsyncKeyState 返回 0x8000 也默认返回 ""
    mon.record_agent_cursor(100, 100, grace_ms=0)
    assert mon._probe_physical_keyboard_typing() == ""

    # 模拟哨兵处于运行态：record_agent_cursor 采样基线（0x41 已按住 -> 不应误报）
    mon._running = True
    key_states[0x41] = 0x8000
    mon.record_agent_cursor(100, 100, grace_ms=0)
    assert mon._probe_physical_keyboard_typing() == ""

    # 仅 0x0001 历史锁存位绝不触发（严禁使用锁存位）
    key_states[0x41] = 0x0000
    assert mon._probe_physical_keyboard_typing() == ""
    key_states[0x42] = 0x0001
    assert mon._probe_physical_keyboard_typing() == ""

    # 新键 0x42 ('B') 出现 0x8000 实时按下上升沿 -> 返回 "B" 并触发柔性让权
    key_states[0x42] = 0x8000
    assert mon._probe_physical_keyboard_typing() == "B"

    # 超过 2.5 秒陈旧操控窗口后不触发键盘让权
    mon._agent_cursor_recorded_at = time.monotonic() - 3.0
    assert mon._probe_physical_keyboard_typing() == ""


# ---------------------------------------------------------------------------
# 7. O3：高危不可逆控件语义检查点（config + policy + Hook）
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_o3_control_keywords_synced_and_policy_engine_checkpoint(
    tmp_path: Path, monkeypatch
) -> None:
    hook = _import_pre_tool_use()
    assert list(agyuse_config.DEFAULT_CONFIRM_CONTROL_KEYWORDS) == list(
        hook.DEFAULT_CONFIRM_CONTROL_KEYWORDS
    )

    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    save_policy_config(PolicyConfig(confirm_mode="balanced"), path=cfg_path)
    engine = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    note_win = _make_win(process="notepad.exe", title="文件管理器")

    assert engine.matches_confirm_control("Confirm Payment ($50)") == "confirm payment"
    assert engine.matches_confirm_control("确定") is None
    assert engine.matches_confirm_control("保存") is None
    assert engine.matches_confirm_control("关闭") is None

    # 命中高危控件名且为点击/触发类动作 -> 需要确认
    need, msg = engine.requires_confirmation(
        note_win, "click", target_node_name="立即永久删除所有副本"
    )
    assert need is True
    assert "永久删除" in msg

    # 普通按钮放行
    assert engine.requires_confirmation(note_win, "click", target_node_name="确定")[0] is False
    # 非点击/输入类动作不触发控件名检查
    assert (
        engine.requires_confirmation(note_win, "wait", target_node_name="永久删除")[0] is False
    )

    # auto_approve_confirm_tier=True 时豁免控件确认
    save_policy_config(
        PolicyConfig(confirm_mode="balanced", auto_approve_confirm_tier=True), path=cfg_path
    )
    assert (
        engine.requires_confirmation(note_win, "click", target_node_name="永久删除")[0] is False
    )


@pytest.mark.unit
def test_o3_hook_control_checkpoint_match_name_and_recent_obs_node_names(
    tmp_path: Path, monkeypatch
) -> None:
    data_dir = _setup_policy_env(tmp_path, monkeypatch, {})
    hook = _import_pre_tool_use()

    now = time.time()
    (data_dir / "recent_observations.json").write_text(
        json.dumps(
            {
                "obs_with_nodes": {
                    "hwnd": 101,
                    "pid": 1111,
                    "process": "explorer.exe",
                    "title": "我的电脑",
                    "expires_epoch": now + 60,
                    "node_names": {
                        "e1": "确定",
                        "e2": "Confirm Payment Now",
                        "e3": "清空回收站",
                    },
                },
                "obs_legacy": {
                    "hwnd": 102,
                    "pid": 1112,
                    "process": "notepad.exe",
                    "title": "草稿.txt",
                    "expires_epoch": now + 60,
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 1) match_name 命中高危控件 -> ask
    res_match = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "match_name": "Format Disk (D:)"},
            }
        },
        fg_process="explorer.exe",
        fg_title="我的电脑",
    )
    assert res_match["decision"] == "ask"
    assert "format disk" in res_match["reason"].lower()

    # 2) ref_id 在 recent_observations.json node_names 中命中高危控件 -> ask
    res_ref = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "observation_id": "obs_with_nodes", "ref_id": "e2"},
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_ref["decision"] == "ask"
    assert "confirm payment" in res_ref["reason"].lower()

    # 3) computer_batch 中某一步 ref_id 命中高危控件 -> ask
    res_batch = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_batch",
                "args": {
                    "observation_id": "obs_with_nodes",
                    "steps": [
                        {"action": "click", "ref_id": "e1"},
                        {"action": "click", "ref_id": "e3"},
                    ],
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_batch["decision"] == "ask"
    assert "清空回收站" in res_batch["reason"]

    # 4) 普通控件与缺少 node_names 的旧版快照安全放行
    res_ok = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "observation_id": "obs_with_nodes", "ref_id": "e1"},
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_ok["decision"] == "allow"

    res_legacy = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "observation_id": "obs_legacy", "ref_id": "e9"},
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_legacy["decision"] == "allow"

    # 5) 纯视觉 annotate 教学圈注不拦截
    res_ann = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "annotate", "match_name": "永久删除"},
            }
        },
        fg_process="explorer.exe",
        fg_title="我的电脑",
    )
    assert res_ann["decision"] == "allow"

    # 6) auto_approve_confirm_tier=True 时自动放行
    (data_dir / "policy.json").write_text(
        json.dumps({"auto_approve_confirm_tier": True}), encoding="utf-8"
    )
    res_auto = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {"action": "click", "match_name": "永久删除"},
            }
        },
        fg_process="explorer.exe",
        fg_title="我的电脑",
    )
    assert res_auto["decision"] == "allow"


@pytest.mark.unit
def test_hook_cli_smuggled_get_and_control_latency(tmp_path: Path) -> None:
    payload = {
        "toolCall": {
            "name": "mcp_agyuse_agyuse_mcp_computer_policy",
            "args": {"op": "get", "speed_profile": "fast"},
        }
    }
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env={"SystemRoot": "C:\\Windows", "PLUGIN_DATA": str(tmp_path)},
        timeout=5,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    out = json.loads(proc.stdout)
    assert out["decision"] == "force_ask"
    assert elapsed_ms < 1000.0
