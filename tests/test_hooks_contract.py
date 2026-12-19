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
    (tmp_path / "failsafe.lock").unlink()
    if (tmp_path / "policy.json").exists():
        (tmp_path / "policy.json").unlink()

    # computer_policy: get 与 release_hud 免确认放行，reset_failsafe 需 force_ask
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "get"}}}
    )["decision"] == "allow"
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "release_hud"}}}
    )["decision"] == "allow"
    assert mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_policy", "args": {"op": "reset_failsafe"}}}
    )["decision"] == "force_ask"

    # HARD_BLOCK_PROCESSES (consent.exe / logonui.exe) 始终硬拦截
    for hard_proc in ("consent.exe", "logonui.exe"):
        res_hb = mod.evaluate(
            {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
            fg_process=hard_proc,
            fg_title="System Security",
        )
        assert res_hb["decision"] == "deny"

    # 宿主进程 antigravity.exe：后台/自动模式豁免交由进程内 PolicyEngine，前台模式与 focus_window(宿主) 仍硬拦截
    res_host_bg = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click", "background_mode": "auto"}}},
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_host_bg["decision"] == "allow"

    res_host_fg = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click", "background_mode": "foreground"}}},
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_host_fg["decision"] == "deny"

    res_host_focus = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "focus_window", "target_process": "antigravity.exe"},
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_host_focus["decision"] == "deny"

    # unlisted 进程触发 ask
    res_unlisted = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="unknown_tool.exe",
        fg_title="Unknown",
    )
    assert res_unlisted["decision"] == "ask"

    # confirm_hotkeys 在 computer_batch 中生效 + confirm_mode="strict" 拦截白名单
    (tmp_path / "policy.json").write_text(
        json.dumps({"confirm_hotkeys": ["ctrl+alt+del"], "confirm_mode": "balanced"}), encoding="utf-8"
    )
    res_batch_hk = mod.evaluate(
        {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "agyuse_mcp",
                    "ToolName": "computer_batch",
                    "Arguments": {
                        "steps": [
                            {"action": "click", "x": 500, "y": 500},
                            {"action": "hotkey", "keys": ["Ctrl", "Alt", "Del"]},
                        ]
                    },
                },
            }
        },
        fg_process="notepad.exe",
        fg_title="Note",
    )
    assert res_batch_hk["decision"] == "ask"

    (tmp_path / "policy.json").write_text(json.dumps({"confirm_mode": "strict"}), encoding="utf-8")
    res_strict = mod.evaluate(
        {"toolCall": {"name": "mcp_agyuse_agyuse_mcp_computer_act", "args": {"action": "click"}}},
        fg_process="notepad.exe",
        fg_title="Note",
    )
    assert res_strict["decision"] == "ask"


def test_hook_hotkey_normalization_and_host_focus_matching(monkeypatch, tmp_path):
    mod = _load_hook_module()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    # 1. 热键别名、左右修饰键与固定顺序归一化（配置端 + 提取端）
    (tmp_path / "policy.json").write_text(
        json.dumps(
            {
                "confirm_hotkeys": ["Delete+Menu+Control", "LWin+Return", "escape", "Menu+Left", "Menu+Right", "cmd+[", "cmd+]"],
                "confirm_mode": "balanced",
            }
        ),
        encoding="utf-8",
    )

    # computer_act: 顺序打乱 + 左右修饰键别名
    res_alias = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "hotkey", "keys": ["RAlt", "LCtrl", "Del"]},
            }
        },
        fg_process="notepad.exe",
        fg_title="Note",
    )
    assert res_alias["decision"] == "ask"
    assert "ctrl+alt+del" in res_alias["reason"]

    # computer_act: keys 为空但提供单键 text 回退（含别名 Escape -> esc）
    res_text_fb = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "key", "keys": [], "text": "Escape"},
            }
        },
        fg_process="notepad.exe",
        fg_title="Note",
    )
    assert res_text_fb["decision"] == "ask"
    assert "esc" in res_text_fb["reason"]

    # computer_act: go_back / go_forward 隐式热键 alt+left / alt+right
    res_back = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {"action": "go_back"},
            }
        },
        fg_process="msedge.exe",
        fg_title="Browser",
    )
    assert res_back["decision"] == "ask"
    expected_back = "cmd+[" if sys.platform == "darwin" else "alt+left"
    assert expected_back in res_back["reason"]

    # computer_batch: 包含 go_forward 与 text 回退热键
    res_batch_fwd = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_batch",
                "args": {"steps": [{"action": "go_forward"}]},
            }
        },
        fg_process="msedge.exe",
        fg_title="Browser",
    )
    assert res_batch_fwd["decision"] == "ask"
    expected_fwd = "cmd+]" if sys.platform == "darwin" else "alt+right"
    assert expected_fwd in res_batch_fwd["reason"]

    res_batch_text = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_batch",
                "args": {"steps": [{"action": "key", "text": "Super+Enter"}]},
            }
        },
        fg_process="notepad.exe",
        fg_title="Note",
    )
    assert res_batch_text["decision"] == "ask"
    assert "win+enter" in res_batch_text["reason"]

    # 2. _targets_host_focus 归一化路径与子串匹配（对齐 executor.py focus_window）
    for target_proc in (
        "antigravity",
        "Antigravity",
        r"C:\Users\Dev\AppData\Local\Programs\Antigravity\Antigravity.exe",
    ):
        res_sub = mod.evaluate(
            {
                "toolCall": {
                    "name": "mcp_agyuse_agyuse_mcp_computer_act",
                    "args": {
                        "action": "focus_window",
                        "target_process": target_proc,
                        "background_mode": "auto",
                    },
                }
            },
            fg_process="antigravity.exe",
            fg_title="Antigravity",
        )
        assert res_sub["decision"] == "deny", f"target_process={target_proc} got {res_sub}"

    res_batch_host = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_batch",
                "args": {
                    "background_mode": "auto",
                    "steps": [{"action": "focus_window", "target_process": "antigravity"}],
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_batch_host["decision"] == "deny"

    res_non_host = mod.evaluate(
        {
            "toolCall": {
                "name": "mcp_agyuse_agyuse_mcp_computer_act",
                "args": {
                    "action": "focus_window",
                    "target_process": "notepad.exe",
                    "background_mode": "auto",
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_non_host["decision"] == "allow"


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
