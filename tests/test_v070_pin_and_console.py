"""v0.7.0 @App 靶向围栏引擎与原生 Antigravity MCP App 控制台单元测试。"""

from __future__ import annotations

import json
import re

import pytest

from agyuse.console_app import (
    CONSOLE_APP_URI,
    CONSOLE_MIME_TYPE,
    CONSOLE_PANE_META,
    build_console_state,
    get_console_app_html,
)
from agyuse.dpi import Rect
from agyuse.policy import WindowInfo
from agyuse.scope_pin import (
    PinState,
    ScopePinManager,
    clear_pin_state,
    get_scope_pin_path,
    load_pin_state,
    save_pin_state,
)


def _make_win(
    *,
    hwnd: int = 1001,
    pid: int = 4200,
    process: str = "notepad.exe",
    title: str = "Untitled - Notepad",
    is_foreground: bool = True,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=Rect(0, 0, 800, 600),
        is_foreground=is_foreground,
        is_minimized=False,
        is_elevated=False,
    )


@pytest.mark.unit
def test_scope_pin_unpinned_default_and_validation(tmp_path):
    pin_path = tmp_path / "scope_pin.json"
    mgr = ScopePinManager(path=pin_path)

    # 未锁定时默认放行任意窗口（含 None）
    assert mgr.state.pinned is False
    ok, reason = mgr.check_window_allowed(_make_win())
    assert ok is True and reason == "unpinned"
    ok_none, reason_none = mgr.check_window_allowed(None)
    assert ok_none is True and reason_none == "unpinned"

    # 无任何有效条件或负数句柄/PID 必须抛 ValueError
    with pytest.raises(ValueError):
        mgr.pin()
    with pytest.raises(ValueError):
        mgr.pin(hwnd=0, pid=0, process="   ", title="  ")
    with pytest.raises(ValueError):
        mgr.pin(hwnd=-1, process="notepad.exe")
    with pytest.raises(ValueError):
        mgr.pin(pid=-10, process="notepad.exe")


@pytest.mark.unit
def test_scope_pin_persistence_and_cross_process_sync(monkeypatch, tmp_path):
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    expected_path = get_scope_pin_path()
    assert expected_path == tmp_path / "scope_pin.json"

    writer = ScopePinManager()
    pinned = writer.pin(hwnd=8888, pid=3100, process=r"C:\Windows\System32\Notepad.exe", title="Notes")
    assert pinned.pinned is True
    assert pinned.target_process == "notepad.exe"
    assert pinned.pinned_at != ""
    assert expected_path.exists()

    # 模拟独立 Hook/MCP 进程通过磁盘共享读取同一围栏状态
    reader = ScopePinManager()
    status = reader.status()
    assert status["pinned"] is True
    assert status["target_hwnd"] == 8888
    assert status["target_pid"] == 3100
    assert status["target_process"] == "notepad.exe"
    assert status["target_title"] == "Notes"

    # 解除围栏后跨实例同步失效
    writer.unpin()
    assert load_pin_state().pinned is False
    assert reader.state.pinned is False

    # 损坏 JSON 文件应安全回退为未锁定状态
    expected_path.write_text("{corrupt json", encoding="utf-8")
    assert load_pin_state().pinned is False

    # 模块级 save/clear 便捷函数验证
    save_pin_state(PinState(pinned=True, target_process="calc.exe"))
    assert load_pin_state().target_process == "calc.exe"
    clear_pin_state()
    assert load_pin_state().pinned is False


@pytest.mark.unit
def test_scope_pin_hwnd_and_same_process_popup_allowed(tmp_path):
    mgr = ScopePinManager(path=tmp_path / "scope_pin.json")
    mgr.pin(hwnd=1001, pid=4200, process="Notepad.exe")

    # 1) 精确匹配 HWND 放行
    ok, _ = mgr.check_window_allowed(_make_win(hwnd=1001, pid=4200, process="notepad.exe"))
    assert ok is True

    # 2) 同 PID 弹出的菜单/子对话框放行
    ok_pid, _ = mgr.check_window_allowed(_make_win(hwnd=1002, pid=4200, process="notepad.exe", title="另存为"))
    assert ok_pid is True

    # 3) 同进程名子窗放行
    ok_proc, _ = mgr.check_window_allowed(_make_win(hwnd=1003, pid=4300, process=r"C:\Windows\notepad.exe"))
    assert ok_proc is True

    # 4) 越界其他进程/窗口阻断
    ok_other, reason_other = mgr.check_window_allowed(_make_win(hwnd=2001, pid=9999, process="calc.exe"))
    assert ok_other is False
    assert "calc.exe" in reason_other

    # 5) 目标窗口为 None 时阻断
    ok_none, reason_none = mgr.check_window_allowed(None)
    assert ok_none is False
    assert "未解析到目标窗口" in reason_none


@pytest.mark.unit
def test_scope_pin_process_normalization_cross_platform(tmp_path):
    mgr = ScopePinManager(path=tmp_path / "scope_pin.json")

    # Windows 路径归一化
    mgr.pin(process=r"C:\Program Files\Microsoft VS Code\Code.exe")
    assert mgr.check_window_allowed(_make_win(process="Code.exe"))[0] is True
    assert mgr.check_window_allowed(_make_win(process="pwsh.exe"))[0] is False

    # macOS .app 归一化
    mgr.pin(process="/Applications/Safari.app")
    assert mgr.state.target_process == "safari"
    assert mgr.check_window_allowed(_make_win(process="Safari"))[0] is True
    assert mgr.check_window_allowed(_make_win(process="Finder"))[0] is False


@pytest.mark.unit
def test_scope_pin_title_constraint_and_popup_menu_exemption(tmp_path):
    mgr = ScopePinManager(path=tmp_path / "scope_pin.json")
    mgr.pin(process="notepad.exe", title="DesignDoc")

    # 大小写不敏感子串匹配通过
    assert mgr.check_window_allowed(_make_win(process="notepad.exe", title="2026-designdoc.md - Notepad"))[0] is True

    # 标题不匹配拦截
    ok_bad, reason_bad = mgr.check_window_allowed(_make_win(process="notepad.exe", title="Secret.txt - Notepad"))
    assert ok_bad is False
    assert "DesignDoc" in reason_bad

    # 同进程无标题 #32768 弹出菜单豁免标题检查
    assert mgr.check_window_allowed(_make_win(hwnd=1099, process="notepad.exe", title=""))[0] is True

    # 不同进程即使无标题也拦截
    assert mgr.check_window_allowed(_make_win(hwnd=2099, process="calc.exe", title=""))[0] is False

    # 仅锁定标题（无进程/HWND/PID锚点）时，空标题窗口不豁免
    mgr.pin(title="DesignDoc")
    assert mgr.check_window_allowed(_make_win(process="calc.exe", title=""))[0] is False
    assert mgr.check_window_allowed(_make_win(process="calc.exe", title="DesignDoc v2"))[0] is True


@pytest.mark.unit
def test_console_app_metadata_contract():
    assert CONSOLE_APP_URI == "ui://agyuse/console.html"
    assert CONSOLE_MIME_TYPE == "text/html;profile=mcp-app"
    assert CONSOLE_PANE_META["ui"]["resourceUri"] == CONSOLE_APP_URI
    entrypoints = CONSOLE_PANE_META["com.google.antigravity/ui"]["entrypoints"]
    types = {ep["type"]: ep for ep in entrypoints}
    assert "aux_pane" in types
    assert "global" in types
    assert types["aux_pane"]["title"] == "AGYUse 控制台"
    assert types["aux_pane"]["hideFloatingComposer"] is False
    assert types["global"]["title"] == "AGYUse 控制台"


@pytest.mark.unit
def test_build_console_state_tail_jsonl_and_corrupt_tolerance(tmp_path):
    audit_path = tmp_path / "audit.jsonl"
    lines: list[str] = []
    for idx in range(40):
        lines.append(
            json.dumps(
                {
                    "ts": f"2026-12-20T01:00:{idx:02d}+00:00",
                    "tool": "computer_act",
                    "action": "click",
                    "process": "notepad.exe",
                    "hwnd": 1000 + idx,
                    "title": f"Doc-{idx}",
                    "allowed": idx % 3 != 0,
                    "tier": "allow" if idx % 3 != 0 else "unlisted",
                    "detail": f"step-{idx}",
                },
                ensure_ascii=False,
            )
        )
    # 穿插损坏行、非字典 JSON 与空行
    lines.insert(15, "{broken json line")
    lines.insert(30, "[1, 2, 3]")
    lines.append("   ")
    lines.append("not-json-at-all")
    audit_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    state = build_console_state(
        policy_data={"allowlist": ["notepad.exe"], "confirm_mode": "balanced", "pip_preview": True},
        failsafe_status={"tripped": False, "human_yield_active": True},
        pin_status={"pinned": True, "target_process": "notepad.exe", "target_hwnd": 1039},
        windows=[{"hwnd": 1039, "pid": 4200, "process": "notepad.exe", "title": "Doc-39", "policy_tier": "allow"}],
        audit_log_path=audit_path,
        max_audit_entries=25,
    )

    assert state["audit_count"] == 25
    entries = state["audit_entries"]
    assert len(entries) == 25
    # 必须倒序最新在前
    assert entries[0]["detail"] == "step-39"
    assert entries[-1]["detail"] == "step-15"
    assert state["policy"]["pip_preview"] is True
    assert state["failsafe"]["human_yield_active"] is True
    assert state["pin"]["pinned"] is True

    # 总序列化体积远小于 100KB（严守 < 1 MiB 限制）
    serialized = json.dumps(state, ensure_ascii=False)
    assert len(serialized.encode("utf-8")) < 100 * 1024


@pytest.mark.unit
def test_build_console_state_redaction_and_large_tail_seek(tmp_path):
    audit_path = tmp_path / "audit.jsonl"

    # 写入 >300KB 数据触发尾部 seek 分支，并在末尾追加含未脱敏敏感字样的条目
    filler = "x" * 600
    rows = [
        json.dumps(
            {
                "ts": f"2026-12-20T00:00:{i % 60:02d}+00:00",
                "tool": "computer_act",
                "action": "type",
                "process": "chrome.exe",
                "hwnd": i,
                "title": "Page",
                "allowed": True,
                "tier": "allow",
                "detail": filler,
            }
        )
        for i in range(520)
    ]
    rows.append(
        json.dumps(
            {
                "ts": "2026-12-20T01:05:00+00:00",
                "tool": "computer_act",
                "action": "type",
                "process": "chrome.exe",
                "hwnd": 9999,
                "title": "Login password=mysecret",
                "allowed": False,
                "tier": "confirm_required",
                "detail": "sk-abcdefghijklmnopqrstuvwxyz1234",
            }
        )
    )
    audit_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

    state = build_console_state(
        policy_data={},
        failsafe_status={},
        pin_status={},
        windows=[{"hwnd": 9999, "pid": 12, "process": "chrome.exe", "title": "api_key=secret123"}],
        audit_log_path=audit_path,
        max_audit_entries=10,
    )

    assert state["audit_count"] == 10
    latest = state["audit_entries"][0]
    assert latest["hwnd"] == 9999
    assert latest["title"] == "[REDACTED_SENSITIVE]"
    assert latest["detail"] == "[REDACTED_SENSITIVE]"
    assert state["windows"][0]["title"] == "[REDACTED_SENSITIVE]"

    # 缺失审计文件时安全返回空列表
    missing_state = build_console_state(
        policy_data={},
        failsafe_status={},
        pin_status={},
        windows=[],
        audit_log_path=tmp_path / "does_not_exist.jsonl",
    )
    assert missing_state["audit_entries"] == []
    assert missing_state["audit_count"] == 0


@pytest.mark.unit
def test_console_html_csp_and_jsonrpc_completeness():
    html = get_console_app_html()
    assert isinstance(html, str)
    assert len(html.encode("utf-8")) < 10 * 1024 * 1024
    assert "<style>" in html and "<script>" in html

    # 严格零外部 CDN/链接 CSP 合规性检查
    assert not re.search(r"https?://", html, re.IGNORECASE)
    assert not re.search(r"<script[^>]+src=", html, re.IGNORECASE)
    assert not re.search(r"<link[^>]+href=", html, re.IGNORECASE)
    assert "@import" not in html.lower()

    # 标准 MCP Apps JSON-RPC 2.0 方法与宿主主题适配检查
    for required_token in (
        '"2.0"',
        "ui/initialize",
        "2025-06-18",
        "ui/notifications/initialized",
        "ui/notifications/tool-result",
        "ui/notifications/host-context-changed",
        "tools/call",
        "structuredContent",
        "window.parent.postMessage",
    ):
        assert required_token in html

    # 四大面板核心工具指令与审计徽章检查
    for required_op in (
        "reset_failsafe",
        "release_hud",
        "pin_target",
        "unpin_target",
        "allow_process",
        "set_ambient_hud",
        "set_visual_indicator",
        "set_pip_preview",
        "set_protect_host_app",
        "set_confirm_mode",
        "Allowed",
        "Confirm",
        "Blocked",
    ):
        assert required_op in html


@pytest.mark.unit
def test_console_html_xss_sinks_and_mcp2_payload_unwrapping(tmp_path):
    html = get_console_app_html()

    # 1. 严禁任何危险 HTML 注入或动态代码执行汇点
    for pattern in (
        r"\binnerHTML\b",
        r"\bouterHTML\b",
        r"\binsertAdjacentHTML\b",
        r"\bdocument\.write\b",
        r"\beval\s*\(",
        r"\bnew\s+Function\b",
        r"\bon[a-z]+\s*=",
        r"javascript:",
        r"\bsrcdoc\b",
        r"dangerouslySetInnerHTML",
    ):
        assert not re.search(pattern, html, re.IGNORECASE), f"检测到高危 XSS/注入模式: {pattern}"

    # 所有动态渲染必须通过 textContent，且 message 监听器校验 event.source
    assert ".textContent =" in html
    assert "event.source !== window.parent" in html

    # 2. 兼容 mcp 2.x structuredContent = { result: "<json>" } 解包与脱敏标题防误锁
    assert "typeof sc.result === \"string\"" in html
    assert "JSON.parse(sc.result)" in html
    assert "titleLooksSanitized" in html
    assert "if (!pinArgs.target_hwnd && rawTitle && !titleLooksSanitized)" in html

    # 3. 恶意窗口标题/进程名/审计 detail 作为纯数据进入 build_console_state，且默认 pip_preview 与 config 对齐为 True
    audit_path = tmp_path / "audit.jsonl"
    xss_title = '<img src=x onerror="window.parent.postMessage(\'pwn\',\'*\')">'
    xss_detail = "');alert(1);//<b>boom</b>"
    audit_path.write_text(
        json.dumps(
            {
                "ts": "2026-12-20T01:20:00+00:00",
                "tool": "computer_act",
                "action": "click",
                "process": "chrome.exe",
                "hwnd": 555,
                "title": xss_title,
                "allowed": False,
                "tier": "unlisted",
                "detail": xss_detail,
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    state = build_console_state(
        policy_data={},
        failsafe_status={},
        pin_status={},
        windows=[{"hwnd": 555, "pid": 99, "process": "chrome.exe", "title": xss_title}],
        audit_log_path=audit_path,
    )
    assert state["policy"]["pip_preview"] is True
    assert state["audit_count"] == 1
    assert state["audit_entries"][0]["detail"] == xss_detail
    # 窗口标题未含敏感词时会被截断至安全展示长度，不含 JS 执行上下文
    assert state["windows"][0]["hwnd"] == 555
