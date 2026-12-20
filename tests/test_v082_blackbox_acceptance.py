"""AGYUse v0.8.2 跨模块端到端黑盒验收测试套件（纯隔离环境，零物理外设与用户目录副作用）。"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agyuse import server
from agyuse.config import (
    DEFAULT_CONFIRM_CONTROL_KEYWORDS,
    PolicyConfig,
    clear_policy_cache,
    get_speed_profile_params,
    save_policy_config,
)
from agyuse.console_app import build_console_state
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor
from agyuse.failsafe import FailsafeMonitor
from agyuse.hot_state import HotObservationCache
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.uia import UiaNode

pytestmark = pytest.mark.unit

HOOK_SCRIPT = Path(__file__).resolve().parent.parent / "hooks" / "pre_tool_use.py"


def _parse_mcp_result(raw: Any) -> dict[str, Any]:
    """统一解析 server.computer_* 返回值（兼容纯 JSON 字符串或 [JSON, Image] 列表）。"""
    if isinstance(raw, list):
        assert raw and isinstance(raw[0], str)
        return json.loads(raw[0])
    assert isinstance(raw, str)
    return json.loads(raw)


def _make_window(
    hwnd: int = 1001,
    pid: int = 4100,
    process: str = "notepad.exe",
    title: str = "无标题 - 记事本",
    rect: Rect | None = None,
    *,
    is_foreground: bool = True,
) -> WindowInfo:
    """构造测试用隔离窗口元数据。"""
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=rect or Rect(0, 0, 1280, 720),
        is_foreground=is_foreground,
        is_minimized=False,
        is_elevated=False,
    )


def _make_node(
    ref_id: str,
    role: str,
    name: str,
    rect: Rect,
    *,
    container: Rect | None = None,
    automation_id: str = "",
    is_password: bool = False,
) -> UiaNode:
    """构造测试用 UIA 控件节点。"""
    base = container or Rect(0, 0, 1280, 720)
    bw = max(1, base.width)
    bh = max(1, base.height)
    bbox = [
        round((rect.left - base.left) / bw * 1000.0, 1),
        round((rect.top - base.top) / bh * 1000.0, 1),
        round((rect.right - base.left) / bw * 1000.0, 1),
        round((rect.bottom - base.top) / bh * 1000.0, 1),
    ]
    center = [
        round((bbox[0] + bbox[2]) / 2.0, 1),
        round((bbox[1] + bbox[3]) / 2.0, 1),
    ]
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id=automation_id,
        bbox=bbox,
        center=center,
        physical_rect=rect,
        enabled=True,
        focused=False,
        readonly=False,
        is_password=is_password,
        value="",
    )


def _noop_overlay() -> SimpleNamespace:
    """构造无物理屏幕绘制副作用的轻量覆盖层替身。"""
    return SimpleNamespace(
        show=lambda *_a, **_kw: None,
        hide=lambda: None,
        clear=lambda: None,
        release=lambda: None,
        close=lambda: None,
        move_to=lambda *_a, **_kw: None,
        move_immediate=lambda *_a, **_kw: None,
        suspend_for_capture=lambda: None,
        resume_after_capture=lambda: None,
        update_preview=lambda *_a, **_kw: None,
        is_visible=lambda: False,
        is_capture_excluded=lambda: True,
        items=[],
    )


def _run_pre_tool_use_subprocess(
    tool_name: str,
    args: dict[str, Any],
    *,
    plugin_data: Path | None = None,
    home_dir: Path | None = None,
    use_mcp_wrapper: bool = False,
    fg_window: tuple[str, str] | None = None,
) -> dict[str, Any]:
    """以独立子进程黑盒执行 hooks/pre_tool_use.py 并解析 JSON 决策。"""
    if use_mcp_wrapper:
        payload = {
            "toolCall": {
                "name": "call_mcp_tool",
                "args": {
                    "ServerName": "agyuse_mcp",
                    "ToolName": tool_name,
                    "Arguments": args,
                },
            }
        }
    else:
        payload = {
            "toolCall": {
                "name": f"mcp_agyuse_agyuse_mcp_{tool_name}",
                "args": args,
            }
        }

    env = dict(os.environ)
    if plugin_data is not None:
        env["PLUGIN_DATA"] = str(plugin_data)
    else:
        env.pop("PLUGIN_DATA", None)
    if home_dir is not None:
        env["HOME"] = str(home_dir)
        env["USERPROFILE"] = str(home_dir)

    if fg_window is None:
        cmd = [sys.executable, str(HOOK_SCRIPT)]
    else:
        # 仅屏蔽真实 OS 前台窗口查询以避免受运行测试时的宿主桌面窗口影响，其余磁盘读取与决策全量走真实子进程
        hooks_dir = str(HOOK_SCRIPT.parent)
        fg_proc, fg_title = fg_window
        bootstrap = (
            "import sys; "
            f"sys.path.insert(0, {hooks_dir!r}); "
            "import pre_tool_use; "
            f"pre_tool_use._get_foreground_window = lambda: ({fg_proc!r}, {fg_title!r}); "
            "pre_tool_use.main()"
        )
        cmd = [sys.executable, "-c", bootstrap]

    proc = subprocess.run(
        cmd,
        input=json.dumps(payload, ensure_ascii=False),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=10,
        env=env,
        check=True,
    )
    assert proc.stdout.strip(), f"PreToolUse stdout 为空，stderr={proc.stderr!r}"
    return json.loads(proc.stdout)


def _isolate_os_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    """屏蔽真实屏幕截图、系统弹窗扫描与底层键鼠注入调用。"""
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    monkeypatch.setattr(
        "agyuse.observer._capture_jpeg",
        lambda **_kw: (b"\xff\xd8\xff\xe0stub", [960, 540]),
    )
    monkeypatch.setattr("agyuse.observer.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])
    monkeypatch.setattr("agyuse.executor.try_uia_set_value", None)


def _mount_isolated_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    cfg: PolicyConfig | None = None,
    hot_cache_enabled: bool = False,
    persist_to_disk: bool = True,
) -> dict[str, Any]:
    """在 tmp_path 中组装完全隔离的 MCP Server 运行实例并挂载至 agyuse.server。"""
    clear_policy_cache()
    _isolate_os_backends(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))

    effective_cfg = cfg or PolicyConfig(
        visual_indicator=False,
        ambient_hud=False,
        pip_preview=False,
        hot_cache_enabled=hot_cache_enabled,
        ui_settle_enabled=False,
        ocr_fallback="off",
    )
    cfg_path = data_dir / "policy.json"
    save_policy_config(effective_cfg, path=cfg_path)

    fs = FailsafeMonitor(lock_path=data_dir / "failsafe.lock")
    store = ObservationStore(max_entries=20, default_ttl_sec=30.0, persist_to_disk=persist_to_disk)
    policy = PolicyEngine(config_path=cfg_path, audit_path=data_dir / "audit.jsonl")
    hot_cache = HotObservationCache(enable_win_events=False)
    overlay = _noop_overlay()
    obs = Observer(
        store=store,
        failsafe=fs,
        hud=overlay,
        cursor_overlay=overlay,
        annotation_overlay=overlay,
        hot_cache=hot_cache,
        pip_overlay=overlay,
    )
    executor = ActionExecutor(
        store=store,
        observer=obs,
        policy=policy,
        failsafe=fs,
        hud=overlay,
        cursor_overlay=overlay,
        annotation_overlay=overlay,
        hot_cache=hot_cache,
        pip_overlay=overlay,
    )

    monkeypatch.setattr(server, "_failsafe", fs)
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.setattr(server, "_policy", policy)
    monkeypatch.setattr(server, "_hot_cache", hot_cache)
    monkeypatch.setattr(server, "_observer", obs)
    monkeypatch.setattr(server, "_executor", executor)
    monkeypatch.setattr(server, "_hud", overlay)
    monkeypatch.setattr(server, "_cursor_overlay", overlay)
    monkeypatch.setattr(server, "_annotation_overlay", overlay)
    monkeypatch.setattr(server, "_pip_overlay", overlay)

    return {
        "data_dir": data_dir,
        "cfg_path": cfg_path,
        "fs": fs,
        "store": store,
        "policy": policy,
        "hot_cache": hot_cache,
        "observer": obs,
        "executor": executor,
    }


# ---------------------------------------------------------------------------
# 1. 跨进程全链路安全闭环（BUG-13 + O3 + P0-2）
# ---------------------------------------------------------------------------


def test_cross_process_fresh_install_security_closure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """全新空目录首次观测即落盘且脱敏密码框，跨进程 Hook 与 MCP 执行端双层拦截高危操作。"""
    fresh_home = tmp_path / "fresh_home"
    fresh_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: fresh_home)

    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    clear_policy_cache()
    _isolate_os_backends(monkeypatch)

    host_fg = _make_window(
        hwnd=5001, pid=500, process="antigravity.exe", title="Antigravity", is_foreground=True
    )
    bg_explorer = _make_window(
        hwnd=5002, pid=502, process="explorer.exe", title="文件管理", is_foreground=False
    )
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1280, 720), Rect(0, 0, 1280, 720), 96, 96)

    danger_btn = _make_node("e1", "Button", "永久删除", Rect(100, 120, 220, 160))
    safe_btn = _make_node("e2", "Button", "确定", Rect(240, 120, 320, 160))
    pwd_box = _make_node(
        "e3",
        "Edit",
        "MasterSecretPassword_DoNotLeak",
        Rect(100, 200, 320, 240),
        is_password=True,
    )

    monkeypatch.setattr(
        "agyuse.observer._resolve_target",
        lambda _t: (bg_explorer.rect, bg_explorer.hwnd, mon, bg_explorer),
    )
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: host_fg)
    monkeypatch.setattr(
        "agyuse.observer.capture_uia_tree",
        lambda **_kw: ([danger_btn, safe_btn, pwd_box], False),
    )

    clicked_points: list[tuple[int, int]] = []
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: host_fg)
    monkeypatch.setattr(
        "agyuse.executor.get_window_info",
        lambda hwnd: bg_explorer if hwnd == bg_explorer.hwnd else host_fg,
    )
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: bg_explorer)
    monkeypatch.setattr(
        "agyuse.executor.background_click_uia",
        lambda _hwnd, node, **_kw: (
            clicked_points.append(((node.physical_rect.left + node.physical_rect.right) // 2, (node.physical_rect.top + node.physical_rect.bottom) // 2)),
            True,
        )[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.background_click_postmessage",
        lambda _hwnd, x, y, **_kw: (clicked_points.append((x, y)), True)[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda x, y, **_kw: clicked_points.append((x, y)),
    )

    dot_dir = fresh_home / ".agyuse"
    assert not dot_dir.exists()

    fs = FailsafeMonitor(lock_path=dot_dir / "failsafe.lock")
    store = ObservationStore(max_entries=20, default_ttl_sec=30.0, persist_to_disk=True)
    policy = PolicyEngine(config_path=dot_dir / "policy.json", audit_path=dot_dir / "audit.jsonl")
    hot_cache = HotObservationCache(enable_win_events=False)
    overlay = _noop_overlay()
    obs = Observer(
        store=store,
        failsafe=fs,
        hud=overlay,
        cursor_overlay=overlay,
        annotation_overlay=overlay,
        hot_cache=hot_cache,
        pip_overlay=overlay,
    )
    executor = ActionExecutor(
        store=store,
        observer=obs,
        policy=policy,
        failsafe=fs,
        hud=overlay,
        cursor_overlay=overlay,
        annotation_overlay=overlay,
        hot_cache=hot_cache,
        pip_overlay=overlay,
    )
    monkeypatch.setattr(server, "_failsafe", fs)
    monkeypatch.setattr(server, "_store", store)
    monkeypatch.setattr(server, "_policy", policy)
    monkeypatch.setattr(server, "_hot_cache", hot_cache)
    monkeypatch.setattr(server, "_observer", obs)
    monkeypatch.setattr(server, "_executor", executor)
    monkeypatch.setattr(server, "_hud", overlay)
    monkeypatch.setattr(server, "_cursor_overlay", overlay)
    monkeypatch.setattr(server, "_annotation_overlay", overlay)
    monkeypatch.setattr(server, "_pip_overlay", overlay)

    try:
        # 1) 全新环境首次通过 server.computer_observe 观测，自动落盘 recent_observations.json
        obs_payload = _parse_mcp_result(
            server.computer_observe(target="hwnd:5002", compact=True, ocr_fallback="off")
        )
        obs_id = obs_payload["observation_id"]

        recent_file = dot_dir / "recent_observations.json"
        assert recent_file.exists(), "BUG-13：全新环境首次观测必须自动生成 recent_observations.json"
        recent_raw = recent_file.read_text(encoding="utf-8")
        assert "MasterSecretPassword_DoNotLeak" not in recent_raw, "密码框名称严禁落盘泄漏"

        recent_data = json.loads(recent_raw)
        assert obs_id in recent_data
        node_names = recent_data[obs_id]["node_names"]
        assert node_names["e1"] == "永久删除"
        assert node_names["e2"] == "确定"
        assert "e3" not in node_names

        # 2) 跨进程子进程调用 hooks/pre_tool_use.py：高危 ref_id=e1 未确认返回 ask，普通 ref_id=e2 返回 allow
        hook_ask = _run_pre_tool_use_subprocess(
            "computer_act",
            {"action": "click", "observation_id": obs_id, "ref_id": "e1"},
            home_dir=fresh_home,
            fg_window=("antigravity.exe", "Antigravity"),
        )
        assert hook_ask["decision"] == "ask"
        assert "永久删除" in hook_ask["reason"]

        hook_allow = _run_pre_tool_use_subprocess(
            "computer_act",
            {"action": "click", "observation_id": obs_id, "ref_id": "e2"},
            home_dir=fresh_home,
            fg_window=("antigravity.exe", "Antigravity"),
        )
        assert hook_allow["decision"] == "allow"

        # 3) 进程内 server.computer_act 对高危按钮 e1：未确认返回 require_confirmation，携带 safety_acknowledgement=True 放行
        act_need = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_id,
                action="click",
                ref_id="e1",
                safety_acknowledgement=False,
            )
        )
        assert act_need["ok"] is False
        assert act_need["safety_decision"] == "require_confirmation"
        assert len(clicked_points) == 0

        act_ack = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_id,
                action="click",
                ref_id="e1",
                safety_acknowledgement=True,
            )
        )
        assert act_ack["ok"] is True
        assert len(clicked_points) == 1

        # 4) Hook 中模型自填 safety_acknowledgement=True 在 auto_approve_confirm_tier=False 时仍拦截，授权后放行
        hook_self_ack = _run_pre_tool_use_subprocess(
            "computer_act",
            {
                "action": "click",
                "observation_id": obs_id,
                "ref_id": "e1",
                "safety_acknowledgement": True,
            },
            home_dir=fresh_home,
            use_mcp_wrapper=True,
            fg_window=("antigravity.exe", "Antigravity"),
        )
        assert hook_self_ack["decision"] == "ask"

        save_policy_config(PolicyConfig(auto_approve_confirm_tier=True), path=dot_dir / "policy.json")
        hook_auto_approved = _run_pre_tool_use_subprocess(
            "computer_act",
            {
                "action": "click",
                "observation_id": obs_id,
                "ref_id": "e1",
                "safety_acknowledgement": True,
            },
            home_dir=fresh_home,
            fg_window=("antigravity.exe", "Antigravity"),
        )
        assert hook_auto_approved["decision"] == "allow"

        # 5) computer_policy(op="get") 空参 allow；夹带 control_keywords 或 speed_profile 一律 force_ask
        pol_empty = _run_pre_tool_use_subprocess("computer_policy", {}, home_dir=fresh_home)
        assert pol_empty["decision"] == "allow"

        pol_get = _run_pre_tool_use_subprocess(
            "computer_policy", {"op": "get"}, home_dir=fresh_home
        )
        assert pol_get["decision"] == "allow"

        for smuggled in (
            {"op": "get", "control_keywords": []},
            {"op": "get", "speed_profile": "fast"},
        ):
            pol_smuggle = _run_pre_tool_use_subprocess(
                "computer_policy", smuggled, home_dir=fresh_home
            )
            assert pol_smuggle["decision"] == "force_ask"
    finally:
        hot_cache.close()


# ---------------------------------------------------------------------------
# 2. 批处理跨窗口切换、选择器与推测断言短路（BUG-02 + O3）
# ---------------------------------------------------------------------------


def test_batch_window_switch_updates_pid_and_assertions_short_circuit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """批处理 focus_window 切换后同步 target_pid 与观测 target，且断言失配立即短路跳过后续危险步。"""
    env = _mount_isolated_server(tmp_path, monkeypatch)
    hot_cache: HotObservationCache = env["hot_cache"]

    win1 = _make_window(hwnd=1001, pid=111, process="notepad.exe", title="Doc1 - 记事本")
    win2 = _make_window(hwnd=2002, pid=222, process="calc.exe", title="计算器 - 标准")
    mon = MonitorInfo(0, "DISPLAY1", True, win1.rect, win1.rect, 96, 96)

    eq_btn = _make_node("c1", "Button", "Equals", Rect(200, 220, 280, 270))
    res_node = _make_node("c2", "Text", "Result: 42", Rect(100, 80, 320, 130))

    state = {"fg": win1}
    scanned_pids: list[int] = []
    observed_targets: list[str] = []
    clicked_pts: list[tuple[int, int]] = []

    def _resolve_target(target: str):
        observed_targets.append(target)
        cur = win2 if target == "hwnd:2002" else win1
        return cur.rect, cur.hwnd, mon, cur

    def _popup_nodes(pid: int, **_kw):
        scanned_pids.append(pid)
        return []

    def _capture_uia_exec(**kw):
        if kw.get("target_hwnd") == win2.hwnd:
            return [eq_btn, res_node], False
        return [], False

    monkeypatch.setattr("agyuse.observer._resolve_target", _resolve_target)
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: state["fg"])
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: state["fg"])
    monkeypatch.setattr(
        "agyuse.executor.get_window_info",
        lambda h: win2 if h == win2.hwnd else (win1 if h == win1.hwnd else None),
    )
    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda **_kw: [win1, win2])
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: state["fg"])
    monkeypatch.setattr(
        "agyuse.executor.focus_window_by_hwnd",
        lambda h: (state.__setitem__("fg", win2 if h == win2.hwnd else win1), True)[1],
    )
    monkeypatch.setattr("agyuse.executor.focus_window_smooth", None)
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", _popup_nodes)
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", _capture_uia_exec)
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda x, y, **_kw: clicked_pts.append((x, y)),
    )

    try:
        obs_res = _parse_mcp_result(
            server.computer_observe(target="hwnd:1001", compact=True, ocr_fallback="off")
        )
        obs_id = obs_res["observation_id"]

        # 1) 第 0 步 focus_window 切换至 calc.exe (hwnd=2002, pid=222)，第 1 步选择器点击与断言均应基于新窗口
        batch_ok = _parse_mcp_result(
            server.computer_batch(
                observation_id=obs_id,
                steps=[
                    server.BatchStepModel(
                        action="focus_window",
                        target_process="calc.exe",
                        expect_window_title="*计算器*",
                    ),
                    server.BatchStepModel(
                        action="click",
                        match_name="Equals",
                        expect_node_name="Result*",
                        wait_appear_ms=100,
                    ),
                ],
                allow_focus_change=True,
                observe_after=True,
            )
        )
        assert batch_ok["ok"] is True
        assert batch_ok["done"] == 2
        assert 222 in scanned_pids and 111 not in scanned_pids
        assert observed_targets[-1] == "hwnd:2002"
        assert len(clicked_pts) == 1

        # 2) 断言失配熔断短路：第 1 步断言失败，第 2 步后续点击绝不执行
        clicked_pts.clear()
        state["fg"] = win1
        obs_res2 = _parse_mcp_result(
            server.computer_observe(target="hwnd:1001", compact=True, ocr_fallback="off")
        )
        batch_halt = _parse_mcp_result(
            server.computer_batch(
                observation_id=obs_res2["observation_id"],
                steps=[
                    server.BatchStepModel(
                        action="focus_window",
                        target_process="calc.exe",
                        expect_window_title="*计算器*",
                    ),
                    server.BatchStepModel(
                        action="click",
                        match_name="Equals",
                        expect_window_title="完全不存在的对话框标题",
                    ),
                    server.BatchStepModel(
                        action="click",
                        x=500,
                        y=500,
                    ),
                ],
                allow_focus_change=True,
                observe_after=False,
            )
        )
        assert batch_halt["ok"] is False
        assert batch_halt["error"] == "assertion_failed"
        assert batch_halt["halted_at_index"] == 1
        assert batch_halt["failed_step"]["i"] == 1
        assert len(clicked_pts) == 1  # 第 2 步 (500, 500) 被短路跳过
    finally:
        hot_cache.close()


# ---------------------------------------------------------------------------
# 3. 双模态人类接管让权与 Agent 自发键豁免（O2）
# ---------------------------------------------------------------------------


def test_dual_modal_human_keyboard_yield_and_self_key_exemption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证前台人类物理按键上升沿触发柔性让权且不死锁，Agent 自发键入与后台模式不受自锁干扰。"""
    env = _mount_isolated_server(tmp_path, monkeypatch)
    fs: FailsafeMonitor = env["fs"]
    hot_cache: HotObservationCache = env["hot_cache"]
    data_dir: Path = env["data_dir"]

    win_fg = _make_window(hwnd=3001, pid=3100, process="notepad.exe", title="编辑文档", is_foreground=True)
    win_bg = _make_window(hwnd=3002, pid=3200, process="notepad.exe", title="后台文档", is_foreground=False)
    mon = MonitorInfo(0, "DISPLAY1", True, win_fg.rect, win_fg.rect, 96, 96)

    monkeypatch.setattr(
        "agyuse.observer._resolve_target",
        lambda t: (
            (win_bg.rect, win_bg.hwnd, mon, win_bg)
            if t == "hwnd:3002"
            else (win_fg.rect, win_fg.hwnd, mon, win_fg)
        ),
    )
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win_fg)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_fg)
    monkeypatch.setattr(
        "agyuse.executor.get_window_info",
        lambda h: win_bg if h == win_bg.hwnd else win_fg,
    )
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win_fg)
    monkeypatch.setattr("agyuse.executor.move_physical", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.type_text", lambda **_kw: "unicode")
    monkeypatch.setattr(
        "agyuse.executor.background_type",
        lambda *_a, **_kw: (True, "bg_uia"),
    )
    # 物理光标坐标与 1280x720 norm_1000 (300, 300) 对应点 (384, 216) 对齐，确保仅由键盘上升沿触发让权
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: (384, 216))

    # 模拟后台哨兵线程处于运行态（仅用于激活 _probe_physical_keyboard_typing，绝不启动真实 Win32 钩子循环）
    fake_thread = SimpleNamespace(is_alive=lambda: True)
    fs._running = True
    fs._thread = fake_thread  # type: ignore[assignment]

    down_keys: set[int] = set()
    monkeypatch.setattr(FailsafeMonitor, "_sample_down_keys", staticmethod(lambda: set(down_keys)))

    try:
        obs_fg = _parse_mcp_result(
            server.computer_observe(target="hwnd:3001", compact=True, ocr_fallback="off")
        )
        obs_id = obs_fg["observation_id"]

        # 1) Agent 自身前台 type / hotkey 期间抑制窗口生效，即使采样键集合波动也不误触发让权
        down_keys.add(0x41)  # 'A'
        r_type = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_id,
                action="type",
                x=300,
                y=300,
                text="hello world",
            )
        )
        assert r_type["ok"] is True

        r_hk = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_id,
                action="hotkey",
                keys=["ctrl", "s"],
            )
        )
        assert r_hk["ok"] is True
        assert fs.is_tripped() is False
        assert not (data_dir / "failsafe.lock").exists()

        # 2) 前台批处理中人类物理按键上升沿（未在抑制期内）-> 触发 status="yielded_to_user" 且绝不写 failsafe.lock
        down_keys.clear()
        orig_sleep = fs.sleep_with_interrupts

        def _human_press_during_batch(dur: float, **_kw: Any) -> str:
            # 模拟移动后宽限期已过且用户按下新物理键 'H' (0x48)
            fs._agent_cursor_grace_until = 0.0
            fs._agent_key_grace_until = 0.0
            down_keys.add(0x48)
            if fs.check_human_yield(env["policy"].config):
                return "yielded"
            return orig_sleep(dur, **_kw)

        monkeypatch.setattr(fs, "sleep_with_interrupts", _human_press_during_batch)

        r_yield = _parse_mcp_result(
            server.computer_batch(
                observation_id=obs_id,
                steps=[
                    server.BatchStepModel(action="move", x=300, y=300),
                    server.BatchStepModel(action="wait", wait_ms=200),
                    server.BatchStepModel(action="click", x=400, y=400),
                ],
                observe_after=False,
            )
        )
        assert r_yield["ok"] is False
        assert r_yield["status"] == "yielded_to_user"
        assert r_yield["yielded"] is True
        assert "keyboard" in r_yield["message"].lower()
        assert fs.is_tripped() is False
        assert not (data_dir / "failsafe.lock").exists()

        # 3) 柔性让权无需 reset_failsafe：下一次后台动作依然可直接执行，且不受前台人类连续打字干扰
        obs_bg = _parse_mcp_result(
            server.computer_observe(target="hwnd:3002", compact=True, ocr_fallback="off")
        )
        down_keys.add(0x4A)  # 'J'
        r_bg = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_bg["observation_id"],
                action="type",
                text="background safe",
                background_mode="background",
            )
        )
        assert r_bg["ok"] is True
        assert r_bg["mode"] == "bg"
    finally:
        fs._running = False
        fs._thread = None
        hot_cache.close()


# ---------------------------------------------------------------------------
# 4. 三档速度配置、遥测闭环与 MCP Schema 契约（O1 + O4）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("profile", "expected_sleep", "expected_drag_steps"),
    [
        ("deliberate", 0.140, 18),
        ("balanced", 0.005, 10),
        ("fast", 0.002, 4),
    ],
)
def test_speed_profiles_end_to_end_via_mcp_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    expected_sleep: float,
    expected_drag_steps: int,
) -> None:
    """通过 server.computer_policy 切换三档速度并在批处理与物理拖拽中验证节奏参数闭环。"""
    env = _mount_isolated_server(tmp_path, monkeypatch)
    fs: FailsafeMonitor = env["fs"]
    hot_cache: HotObservationCache = env["hot_cache"]

    win = _make_window(hwnd=4001, pid=4400, process="notepad.exe", title="SpeedTest")
    mon = MonitorInfo(0, "DISPLAY1", True, win.rect, win.rect, 96, 96)

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)

    recorded_drag_profiles: list[str | None] = []
    monkeypatch.setattr(
        "agyuse.executor.drag_physical",
        lambda *_a, **kw: recorded_drag_profiles.append(kw.get("speed_profile")),
    )

    inter_sleeps: list[float] = []
    monkeypatch.setattr(
        fs,
        "sleep_with_interrupts",
        lambda sec, **_kw: (inter_sleeps.append(sec), "ok")[1],
    )

    try:
        # 切换速度档位
        pol_res = _parse_mcp_result(
            server.computer_policy(op="get", speed_profile=profile)  # type: ignore[arg-type]
        )
        assert pol_res["ok"] is True
        assert pol_res["policy"]["speed_profile"] == profile

        obs_res = _parse_mcp_result(
            server.computer_observe(target="hwnd:4001", compact=True, ocr_fallback="off")
        )
        batch_res = _parse_mcp_result(
            server.computer_batch(
                observation_id=obs_res["observation_id"],
                steps=[
                    server.BatchStepModel(action="drag", x=100, y=100, to_x=300, to_y=300),
                    server.BatchStepModel(action="click", x=300, y=300),
                ],
                observe_after=False,
            )
        )
        assert batch_res["ok"] is True
        assert recorded_drag_profiles == [profile]
        assert inter_sleeps == [pytest.approx(expected_sleep)]
        assert get_speed_profile_params(profile)["drag_steps"] == expected_drag_steps
    finally:
        hot_cache.close()


def test_mcp_schema_and_telemetry_console_closure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """校验 MCP Schema 硬契约、非法档位防御、compact/full 遥测差异与控制台状态闭环。"""
    # 1) 验证 MCP 顶层工具与 Schema 约束不被破坏
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert set(tools.keys()) == {
        "computer_observe",
        "computer_act",
        "computer_batch",
        "computer_windows",
        "computer_policy",
    }
    policy_schema = tools["computer_policy"].input_schema
    assert len(policy_schema["properties"]["op"]["enum"]) == 16
    assert policy_schema.get("required", []) == []
    assert {"speed_profile", "control_keywords"} <= set(policy_schema["properties"].keys())

    act_props = tools["computer_act"].input_schema["properties"]
    assert {"speed_profile", "expect_window_title", "expect_node_name"} <= set(act_props.keys())

    batch_props = tools["computer_batch"].input_schema["properties"]
    assert batch_props["steps"]["minItems"] == 1
    assert batch_props["steps"]["maxItems"] == 12

    observe_props = tools["computer_observe"].input_schema["properties"]
    assert "norm_1000" in (observe_props["crop_box"].get("description") or "")

    # 2) 验证遥测闭环与非法 speed_profile 防御
    env = _mount_isolated_server(tmp_path, monkeypatch, hot_cache_enabled=True)
    hot_cache: HotObservationCache = env["hot_cache"]

    win = _make_window(hwnd=7001, pid=7100, process="notepad.exe", title="TelemetryDoc")
    mon = MonitorInfo(0, "DISPLAY1", True, win.rect, win.rect, 96, 96)
    ok_node = _make_node("n1", "Button", "提交", Rect(100, 100, 200, 140))

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([ok_node], False))

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)
    monkeypatch.setattr(server, "list_top_windows", lambda **_kw: [win])

    try:
        # 非法档位防御
        bad_pol = _parse_mcp_result(
            server.computer_policy(op="get", speed_profile="warp_speed")  # type: ignore[arg-type]
        )
        assert bad_pol["ok"] is False

        # 第 1 次 compact=False：冷启动 miss，附带 elapsed_ms 与 hot_cache_hit=False
        obs_miss = _parse_mcp_result(
            server.computer_observe(target="hwnd:7001", compact=False, ocr_fallback="off")
        )
        assert obs_miss["hot_cache_hit"] is False
        assert isinstance(obs_miss["elapsed_ms"], float) and obs_miss["elapsed_ms"] >= 0.0

        # 第 2 次 compact=False：热缓存 hit，hot_cache_hit=True
        obs_hit = _parse_mcp_result(
            server.computer_observe(target="hwnd:7001", compact=False, ocr_fallback="off")
        )
        assert obs_hit["hot_cache_hit"] is True

        # 第 3 次 compact=True：保持紧凑契约，不泄漏 elapsed_ms / hot_cache_hit
        obs_compact = _parse_mcp_result(
            server.computer_observe(target="hwnd:7001", compact=True, ocr_fallback="off")
        )
        assert "elapsed_ms" not in obs_compact
        assert "hot_cache_hit" not in obs_compact

        # 执行一次动作使热缓存失效并累加执行遥测
        act_res = _parse_mcp_result(
            server.computer_act(
                observation_id=obs_compact["observation_id"],
                action="click",
                ref_id="n1",
                observe_after=False,
            )
        )
        assert act_res["ok"] is True

        # 通过 server.computer_policy() 空参获取全量状态，验证 telemetry 与 version="0.8.1"
        pol_state = _parse_mcp_result(server.computer_policy())
        assert pol_state["ok"] is True
        assert pol_state["version"] == "0.8.1"
        assert pol_state["confirm_control_keywords"] == DEFAULT_CONFIRM_CONTROL_KEYWORDS

        tel = pol_state["telemetry"]
        assert tel["observe_count"] == 3
        assert tel["last_observe_ms"] >= 0.0
        assert tel["avg_observe_ms"] >= 0.0
        assert tel["act_count"] == 1
        assert tel["last_act_ms"] >= 0.0
        assert tel["avg_act_ms"] >= 0.0
        assert tel["peak_actions_per_min"] > 0.0
        assert tel["hot_cache"]["hits"] == 2
        assert tel["hot_cache"]["misses"] == 1
        assert tel["hot_cache"]["invalidations"] >= 1
        assert tel["hot_cache"]["hit_rate"] == pytest.approx(2 / 3, abs=0.001)

        # 验证 build_console_state 直接接收 telemetry 也可正常脱敏组装
        direct_console = build_console_state(
            policy_data={"speed_profile": "fast"},
            failsafe_status={"tripped": False},
            pin_status={"pinned": False},
            windows=[win.to_dict(policy_tier="allowlist")],
            audit_log_path=env["data_dir"] / "audit.jsonl",
            telemetry=tel,
        )
        assert direct_console["version"] == "0.8.1"
        assert direct_console["policy"]["speed_profile"] == "fast"
        assert direct_console["telemetry"]["observe_count"] == 3
        assert direct_console["telemetry"]["hot_cache"]["hits"] == 2
    finally:
        hot_cache.close()
