"""Antigravity PreToolUse hooks/pre_tool_use.py protojson 契约与性能测试。"""

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"


def _load_hook_module():
    spec = importlib.util.spec_from_file_location("pre_tool_use", HOOK_SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_hook_decisions_contract(monkeypatch, tmp_path):
    mod = _load_hook_module()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    # 非 AGYUse 工具直接放行
    res = mod.evaluate(
        {"toolCall": {"name": "call_mcp_tool", "args": {"ServerName": "other", "ToolName": "x"}}}
    )
    assert res == {"decision": "allow"}

    # 只读观测直接放行
    res = mod.evaluate({"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_observe", "args": {}}})
    assert res == {"decision": "allow"}

    # 策略变更强制 force_ask
    res = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_policy",
                "args": {"op": "set_protect_host_app", "enabled": False},
            }
        }
    )
    assert res["decision"] == "force_ask"

    # 白名单 notepad.exe 写操作默认放行
    res = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="notepad.exe",
        fg_title="无标题 - 记事本",
    )
    assert res["decision"] == "allow"

    # 白名单浏览器打开敏感支付/Checkout 标题时触发 ask 确认
    res_pay = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="msedge.exe",
        fg_title="Stripe Checkout - Payment",
    )
    assert res_pay["decision"] == "ask"
    assert "checkout" in res_pay["reason"].lower()

    # 清空 confirm_title_keywords 后放行
    (tmp_path / "policy.json").write_text(
        json.dumps({"confirm_title_keywords": []}), encoding="utf-8"
    )
    res_pay_off = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="msedge.exe",
        fg_title="Stripe Checkout - Payment",
    )
    assert res_pay_off["decision"] == "allow"
    (tmp_path / "policy.json").unlink()

    # Alt+F4 与 Shift+Delete 默认不再拦截
    res_altf4 = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "hotkey", "keys": ["alt", "f4"]},
            }
        },
        fg_process="notepad.exe",
    )
    assert res_altf4["decision"] == "allow"

    # confirm_required 进程（pwsh.exe）默认返回 ask
    res_term = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "type"}}},
        fg_process="pwsh.exe",
    )
    assert res_term["decision"] == "ask"

    # 开启 auto_approve_confirm_tier 后 pwsh.exe 自动放行
    (tmp_path / "policy.json").write_text(
        json.dumps({"auto_approve_confirm_tier": True}), encoding="utf-8"
    )
    res_auto = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "type"}}},
        fg_process="pwsh.exe",
    )
    assert res_auto["decision"] == "allow"

    # Failsafe 锁激活后全部写入拒绝
    (tmp_path / "failsafe.lock").write_text(json.dumps({"tripped": True}), encoding="utf-8")
    res_fs = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="notepad.exe",
    )
    assert res_fs["decision"] == "deny"


def test_hook_cli_latency_and_json_output(tmp_path):
    payload = {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_observe", "args": {}}}
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env={"SystemRoot": "C:\\Windows", "PLUGIN_DATA": str(tmp_path)},
        timeout=5,
        check=True,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    out = json.loads(proc.stdout)
    assert out == {"decision": "allow"}
    assert elapsed_ms < 1000.0
