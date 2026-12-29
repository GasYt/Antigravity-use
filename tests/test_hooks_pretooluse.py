"""T-01: PreToolUse Hook Fail-Closed、双轨匹配与 release_hud 防夹带黑盒测试。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"
HOOKS_JSON = Path(__file__).resolve().parent.parent / "hooks.json"


def _run_hook(raw_stdin: str, env_extra: dict[str, str] | None = None) -> tuple[int, dict]:
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=raw_stdin,
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        env=env,
        check=False,
    )
    assert proc.stdout.strip(), f"hook stdout 为空，stderr={proc.stderr!r}"
    return proc.returncode, json.loads(proc.stdout)


@pytest.mark.contract
def test_hooks_json_supports_eager_and_lazy_matchers() -> None:
    import re

    cfg = json.loads(HOOKS_JSON.read_text(encoding="utf-8"))
    matcher = cfg["agyuse-safety-guard"]["PreToolUse"][0]["matcher"]
    pattern = re.compile(matcher)
    assert pattern.search("mcp_agyuse_computer_act")
    assert pattern.search("mcp_agyuse_agyuse_mcp_computer_policy")
    assert pattern.search("call_mcp_tool")
    assert pattern.search("mcp_tool")


@pytest.mark.contract
def test_malformed_json_fails_closed_with_exit_0(tmp_path: Path) -> None:
    rc, data = _run_hook("{invalid-json", {"PLUGIN_DATA": str(tmp_path)})
    assert rc == 0
    assert data["decision"] == "deny"
    assert "Fail-Closed" in data["reason"]


@pytest.mark.contract
def test_hook_handles_cp1252_console_encoding(tmp_path: Path) -> None:
    rc, data = _run_hook(
        "{invalid-json",
        {"PLUGIN_DATA": str(tmp_path), "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"},
    )
    assert rc == 0
    assert data["decision"] == "deny"
    assert "Fail-Closed" in data["reason"]


@pytest.mark.contract
def test_non_object_json_fails_closed_with_exit_0(tmp_path: Path) -> None:
    rc, data = _run_hook("[1, 2, 3]", {"PLUGIN_DATA": str(tmp_path)})
    assert rc == 0
    assert data["decision"] == "deny"


@pytest.mark.contract
def test_release_hud_clean_allowed_and_extra_fields_denied(tmp_path: Path) -> None:
    clean_payload = json.dumps(
        {
            "toolCall": {
                "name": "mcp_agyuse_computer_policy",
                "args": {"op": "release_hud"},
            }
        }
    )
    rc, data = _run_hook(clean_payload, {"PLUGIN_DATA": str(tmp_path)})
    assert rc == 0
    assert data["decision"] == "allow"

    # 宿主注入的 toolSummary 与审计 reason（含 None 与 500 字符边界）应放行
    meta_ok_payload = json.dumps(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_policy",
                "args": {
                    "op": "release_hud",
                    "toolSummary": "Release HUD overlay",
                    "reason": "a" * 500,
                    "enabled": None,
                },
            }
        }
    )
    rc, data = _run_hook(meta_ok_payload, {"PLUGIN_DATA": str(tmp_path)})
    assert rc == 0
    assert data["decision"] == "allow"

    # toolSummary / reason 非字符串或超长时必须拒绝
    for bad_args, desc in (
        ({"op": "release_hud", "toolSummary": 123}, "toolSummary"),
        ({"op": "release_hud", "reason": True}, "reason"),
        ({"op": "release_hud", "toolSummary": "x" * 501}, "toolSummary"),
        ({"op": "release_hud", "reason": "r" * 501}, "reason"),
    ):
        bad_payload = json.dumps(
            {
                "toolCall": {
                    "name": "mcp_agyuse_computer_policy",
                    "args": bad_args,
                }
            }
        )
        rc, data = _run_hook(bad_payload, {"PLUGIN_DATA": str(tmp_path)})
        assert rc == 0
        assert data["decision"] == "deny", f"args={bad_args} got {data}"
        assert desc in data["reason"]

    # 夹带任何其他策略变更字段依然严格拒绝
    for extra_key, extra_val in (
        ("enabled", False),
        ("process_name", "pwsh.exe"),
        ("confirm_mode", "balanced"),
        ("keywords", []),
        ("failsafe_hotkey", "none"),
    ):
        dirty_payload = json.dumps(
            {
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "agyuse_mcp",
                        "ToolName": "computer_policy",
                        "Arguments": {"op": "release_hud", extra_key: extra_val},
                    },
                }
            }
        )
        rc, data = _run_hook(dirty_payload, {"PLUGIN_DATA": str(tmp_path)})
        assert rc == 0
        assert data["decision"] == "deny", f"extra={extra_key} got {data}"
        assert extra_key in data["reason"]


@pytest.mark.contract
def test_high_risk_policy_changes_require_force_ask(tmp_path: Path) -> None:
    for args in (
        {"op": "set_protect_host_app", "enabled": False},
        {"op": "set_auto_approve_confirm_tier", "enabled": True},
        {"op": "set_failsafe_hotkey", "failsafe_hotkey": "none"},
        {"op": "reset_failsafe"},
    ):
        payload = json.dumps(
            {
                "toolCall": {
                    "name": "mcp_agyuse_computer_policy",
                    "args": args,
                }
            }
        )
        rc, data = _run_hook(payload, {"PLUGIN_DATA": str(tmp_path)})
        assert rc == 0
        assert data["decision"] == "force_ask", f"args={args} got {data}"


@pytest.mark.contract
def test_hook_normalizes_full_windows_process_path(tmp_path: Path) -> None:
    sys.path.insert(0, str(HOOK_SCRIPT.parent))
    import pre_tool_use

    payload = {
        "toolCall": {
            "name": "mcp_agyuse_computer_act",
            "args": {"action": "click", "background_mode": "foreground"},
        }
    }
    res = pre_tool_use.evaluate(
        payload,
        fg_process=r"C:\Users\Dev\AppData\Local\Programs\Antigravity\Antigravity.exe",
        fg_title="Google Antigravity",
    )
    assert res["decision"] == "deny"


@pytest.mark.contract
def test_hook_allows_foreground_batch_starting_with_non_host_focus(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前台在宿主应用时，foreground 批处理首步为 focus_window 指向非宿主白名单目标应放行。"""
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    sys.path.insert(0, str(HOOK_SCRIPT.parent))
    import pre_tool_use

    payload_ok = {
        "toolCall": {
            "name": "mcp_agyuse_computer_batch",
            "args": {
                "background_mode": "foreground",
                "steps": [
                    {"action": "focus_window", "target_hwnd": 132908, "target_process": "notepad.exe"},
                    {"action": "click", "x": 500, "y": 500},
                ],
            },
        }
    }
    res_ok = pre_tool_use.evaluate(
        payload_ok,
        fg_process="Antigravity.exe",
        fg_title="Google Antigravity",
    )
    assert res_ok["decision"] == "allow", res_ok

    # 但首步 focus_window 仍指向宿主应用时必须继续硬拦截
    payload_host = {
        "toolCall": {
            "name": "mcp_agyuse_computer_batch",
            "args": {
                "background_mode": "foreground",
                "steps": [
                    {"action": "focus_window", "target_process": "Antigravity.exe"},
                    {"action": "click", "x": 500, "y": 500},
                ],
            },
        }
    }
    res_host = pre_tool_use.evaluate(
        payload_host,
        fg_process="Antigravity.exe",
        fg_title="Google Antigravity",
    )
    assert res_host["decision"] == "deny", res_host
