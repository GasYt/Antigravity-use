"""AGYUse v0.8.2 核心感知、调速、断言熔断、双模态让权与遥测闭环测试（纯 Mock，零桌面副作用）。"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from agyuse import console_app, server
from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.hot_state import HotObservationCache
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.scope_pin import ScopePinManager
from agyuse.uia import UiaNode

pytestmark = pytest.mark.unit


def _import_pre_tool_use():
    hooks_dir = Path(__file__).resolve().parent.parent / "hooks"
    if str(hooks_dir) not in sys.path:
        sys.path.insert(0, str(hooks_dir))
    import pre_tool_use  # type: ignore

    return pre_tool_use


def _win(
    hwnd: int = 1001,
    pid: int = 4000,
    process: str = "notepad.exe",
    title: str = "Note",
    rect: Rect | None = None,
    *,
    is_foreground: bool = True,
) -> WindowInfo:
    return WindowInfo(
        hwnd=hwnd,
        pid=pid,
        process=process,
        title=title,
        rect=rect or Rect(0, 0, 1000, 800),
        is_foreground=is_foreground,
        is_minimized=False,
        is_elevated=False,
    )


def _node(
    ref_id: str,
    role: str,
    name: str,
    rect: Rect,
    *,
    container: Rect | None = None,
    aid: str = "",
    is_password: bool = False,
    value: str = "",
) -> UiaNode:
    base = container or Rect(0, 0, 1000, 800)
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
        automation_id=aid,
        bbox=bbox,
        center=center,
        physical_rect=rect,
        enabled=True,
        focused=False,
        readonly=False,
        is_password=is_password,
        value=value,
    )


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cfg: PolicyConfig | None = None) -> Path:
    clear_policy_cache()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        cfg
        or PolicyConfig(
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
        ),
        path=cfg_path,
    )
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    return cfg_path


# ---------------------------------------------------------------------------
# 1. BUG-02：execute_batch 内 focus_window 同步更新 target_pid 与条件更新 target
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("initial_target", "expected_after_target"),
    [
        ("hwnd:1001", "hwnd:2002"),
        ("process:notepad.exe", "hwnd:2002"),
        ("screen", "screen"),
        ("virtual_screen", "virtual_screen"),
        ("monitor:0", "monitor:0"),
        ("active_window", "active_window"),
        ("foreground", "foreground"),
    ],
)
def test_bug02_batch_focus_window_updates_pid_and_scoped_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    initial_target: str,
    expected_after_target: str,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    w1 = _win(hwnd=1001, pid=111, process="notepad.exe", title="Doc1", is_foreground=True)
    w2 = _win(hwnd=2002, pid=222, process="calc.exe", title="Calculator", is_foreground=True)
    popup_ok = _node("e1", "Button", "Equals", Rect(200, 200, 300, 260))

    scanned_pids: list[int] = []
    observed_targets: list[str] = []

    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda **_kw: [w1, w2])
    monkeypatch.setattr("agyuse.executor.focus_window_smooth", lambda _h: True)
    monkeypatch.setattr("agyuse.executor.focus_window_by_hwnd", lambda _h: True)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: w2 if h == 2002 else w1)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: w2)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: w2)
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", lambda **_kw: ([], False))
    monkeypatch.setattr(
        "agyuse.executor.capture_same_pid_popup_nodes",
        lambda pid, **_kw: (scanned_pids.append(pid), [popup_ok])[1],
    )
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    monkeypatch.setattr(
        obs,
        "observe",
        lambda **kw: (observed_targets.append(kw["target"]), ({"observation_id": "obs_after"}, None))[1],
    )
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)

    snap = store.create(initial_target, w1.rect, w1, [], target_win=w1)
    res, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="focus_window", target_hwnd=2002),
            ActionRequest(action="click", match_name="Equals"),
        ],
        observe_after=True,
    )
    assert res["ok"] is True
    assert scanned_pids == [222]
    assert observed_targets == [expected_after_target]


# ---------------------------------------------------------------------------
# 2. BUG-04：annotate 补齐 @App 靶向围栏与宿主保护边界校验
# ---------------------------------------------------------------------------


def test_bug04_annotate_enforces_scope_pin_and_host_protection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    win_a = _win(hwnd=1001, pid=4100, process="notepad.exe", title="Allowed", is_foreground=True)
    win_b = _win(hwnd=2002, pid=4200, process="calc.exe", title="PinnedOut", is_foreground=False)
    win_host = _win(
        hwnd=3003, pid=4300, process="antigravity.exe", title="Antigravity", is_foreground=False
    )
    win_pwsh = _win(hwnd=4004, pid=4400, process="pwsh.exe", title="PowerShell", is_foreground=True)

    secret_node = _node("e1", "Button", "SecretBtn", Rect(50, 50, 150, 90))
    ann_calls: list[dict] = []
    ann_stub = SimpleNamespace(
        show=lambda rect, **kw: ann_calls.append({"rect": rect, **kw}),
        clear=lambda: None,
        release=lambda: None,
        is_visible=lambda: False,
    )

    ScopePinManager(path=tmp_path / "scope_pin.json").pin(
        hwnd=1001, pid=4100, process="notepad.exe", title="Allowed"
    )

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win_a)
    monkeypatch.setattr(
        "agyuse.executor.get_window_info",
        lambda h: {1001: win_a, 2002: win_b, 3003: win_host, 4004: win_pwsh}.get(h),
    )
    selector_scanned = {"n": 0}
    monkeypatch.setattr(
        "agyuse.executor.capture_uia_tree",
        lambda **_kw: (selector_scanned.__setitem__("n", selector_scanned["n"] + 1), ([secret_node], False))[1],
    )
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(
        store=store, observer=obs, policy=policy, failsafe=fs, annotation_overlay=ann_stub
    )

    # 1) 围栏外窗口 B 的 annotate 必须阻断，且不得扫描 UIA 或泄露 matched_node
    snap_b = store.create("hwnd:2002", win_b.rect, win_a, [secret_node], target_win=win_b)
    r_pin_block, _ = executor.execute_action(
        snap_b.observation_id,
        ActionRequest(action="annotate", match_name="SecretBtn"),
    )
    assert r_pin_block["ok"] is False
    assert r_pin_block["safety_decision"] == "blocked"
    assert r_pin_block["tier"] == "scope_pinned_out"
    assert "matched_node" not in r_pin_block
    assert selector_scanned["n"] == 0
    assert ann_calls == []

    # 2) 宿主窗口 annotate 必须阻断为 host_protected
    snap_host = store.create("hwnd:3003", win_host.rect, win_a, [secret_node], target_win=win_host)
    r_host_block, _ = executor.execute_action(
        snap_host.observation_id,
        ActionRequest(action="annotate", ref_id="e1"),
    )
    assert r_host_block["ok"] is False
    assert r_host_block["safety_decision"] == "blocked"
    assert r_host_block["tier"] == "host_protected"
    assert ann_calls == []

    # 3) 围栏内白名单窗口 A 正常教学圈注 100% 可用
    snap_a = store.create("hwnd:1001", win_a.rect, win_a, [secret_node], target_win=win_a)
    r_allow, _ = executor.execute_action(
        snap_a.observation_id,
        ActionRequest(action="annotate", match_name="SecretBtn", annotate_style="aurora"),
    )
    assert r_allow["ok"] is True
    assert r_allow["matched_node"]["name"] == "SecretBtn"
    assert len(ann_calls) == 1

    # 4) 解除围栏后，confirm_required 进程（pwsh.exe）的教学圈注仍正常可用
    ScopePinManager(path=tmp_path / "scope_pin.json").unpin()
    snap_pwsh = store.create("hwnd:4004", win_pwsh.rect, win_pwsh, [secret_node], target_win=win_pwsh)
    r_teach, _ = executor.execute_action(
        snap_pwsh.observation_id,
        ActionRequest(action="annotate", annotate_box=[10, 10, 200, 100], annotate_style="step"),
    )
    assert r_teach["ok"] is True


# ---------------------------------------------------------------------------
# 3. BUG-07（代码侧）：Observer.observe OCR 合并后严格执行 max_uia_nodes 截断
# ---------------------------------------------------------------------------


def test_bug07_observer_truncates_after_ocr_merge_and_sets_truncated_flag(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _setup_env(tmp_path, monkeypatch)
    win = _win(hwnd=601, pid=5100)
    mon = MonitorInfo(0, "D1", True, win.rect, win.rect, 96, 96)

    uia_nodes = [
        _node("e1", "Button", "U1", Rect(10, 10, 80, 40)),
        _node("e2", "Button", "U2", Rect(10, 60, 80, 90)),
    ]
    ocr_nodes = [
        _node("e10", "Text", "OCR1", Rect(200, 10, 280, 40)),
        _node("e11", "Text", "OCR2", Rect(200, 60, 280, 90)),
        _node("e12", "Text", "OCR3", Rect(200, 110, 280, 140)),
        _node("e13", "Text", "OCR4", Rect(200, 160, 280, 190)),
    ]

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: (list(uia_nodes), False))
    monkeypatch.setattr(
        "agyuse.observer._capture_pil_for_ocr",
        lambda *_a, **_kw: Image.new("RGB", (400, 300), (255, 255, 255)),
    )
    monkeypatch.setattr("agyuse.observer.recognize_image_ocr", lambda _img, _rect: list(ocr_nodes))

    obs = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))
    payload_full, _ = obs.observe(
        target="hwnd:601",
        max_uia_nodes=3,
        compact=False,
        ocr_fallback="always",
    )
    assert len(payload_full["uia_nodes"]) == 3
    assert payload_full["uia_truncated"] is True

    payload_compact, _ = obs.observe(
        target="hwnd:601",
        max_uia_nodes=3,
        compact=True,
        diff=False,
        ocr_fallback="always",
    )
    assert payload_compact["uia_truncated"] is True
    assert len(payload_compact["uia"].splitlines()) == 3


# ---------------------------------------------------------------------------
# 4. BUG-12（前端侧）：console_app 初始文案、版本号锁死与遥测展示
# ---------------------------------------------------------------------------


def test_bug12_console_app_initial_pip_label_version_lock_and_telemetry(tmp_path: Path) -> None:
    html = console_app.get_console_app_html()
    assert 'id="tglPipPreview" type="button">开启</button>' in html
    assert "0.8.1" in html
    assert "speedProfileBadge" in html
    assert "telemetrySummary" in html

    state = console_app.build_console_state(
        policy_data={"platform": "win32", "speed_profile": "fast"},
        failsafe_status={"tripped": False},
        pin_status={"pinned": False},
        windows=[],
        audit_log_path=tmp_path / "missing.jsonl",
        telemetry={
            "observe_count": 3,
            "last_observe_ms": 1.25,
            "avg_observe_ms": 1.5,
            "act_count": 4,
            "last_act_ms": 2.1,
            "avg_act_ms": 2.4,
            "peak_actions_per_min": 420.0,
            "hot_cache": {"hits": 2, "misses": 1, "invalidations": 1, "hit_rate": 0.6667},
        },
    )
    assert state["version"] == "0.8.1"
    assert state["policy"]["speed_profile"] == "fast"
    assert state["telemetry"]["peak_actions_per_min"] == 420.0
    assert state["telemetry"]["hot_cache"]["hit_rate"] == 0.6667


# ---------------------------------------------------------------------------
# 5. BUG-13 + O3 node_names 落盘与 PreToolUse Hook 首次观测闭环拦截
# ---------------------------------------------------------------------------


def test_bug13_persist_to_disk_first_observation_and_node_names_hook_linkage(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert server._store._persist_to_disk is True

    fake_home = tmp_path / "fresh_home"
    fake_home.mkdir()
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    clear_policy_cache()

    win_pwsh = _win(hwnd=701, pid=7100, process="pwsh.exe", title="Windows PowerShell", is_foreground=False)
    win_explorer = _win(hwnd=702, pid=7200, process="explorer.exe", title="File Explorer", is_foreground=False)
    fg_host = _win(hwnd=700, pid=7000, process="antigravity.exe", title="Antigravity", is_foreground=True)

    btn_normal = _node("e1", "Button", "确定", Rect(10, 10, 90, 40))
    btn_danger = _node("e2", "Button", "永久删除全部文件", Rect(10, 50, 180, 90))
    pwd_input = _node("e3", "Edit", "管理员密码", Rect(10, 100, 180, 140), is_password=True)

    # 1) 默认 persist_to_disk=None 在无 .agyuse / PLUGIN_DATA 时保持零磁盘副作用
    mem_store = ObservationStore()
    mem_store.create("hwnd:701", win_pwsh.rect, fg_host, [btn_normal], target_win=win_pwsh)
    assert not (fake_home / ".agyuse").exists()

    # 2) persist_to_disk=True 时无条件创建 ~/.agyuse/recent_observations.json 并落盘 node_names（过滤密码框）
    prod_store = ObservationStore(persist_to_disk=True)
    snap_pwsh = prod_store.create("hwnd:701", win_pwsh.rect, fg_host, [btn_normal], target_win=win_pwsh)
    snap_exp = prod_store.create(
        "hwnd:702", win_explorer.rect, fg_host, [btn_normal, btn_danger, pwd_input], target_win=win_explorer
    )

    recent_file = fake_home / ".agyuse" / "recent_observations.json"
    assert recent_file.exists()
    disk_data = json.loads(recent_file.read_text(encoding="utf-8"))
    assert snap_pwsh.observation_id in disk_data
    assert disk_data[snap_exp.observation_id]["node_names"] == {
        "e1": "确定",
        "e2": "永久删除全部文件",
    }
    assert "e3" not in disk_data[snap_exp.observation_id]["node_names"]

    # 3) 与 M1 hooks/pre_tool_use.py 联动：首次后台观测即可拦截 pwsh.exe 与高危控件 e2，绝不旁路
    hook = _import_pre_tool_use()
    res_pwsh = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {
                    "action": "click",
                    "observation_id": snap_pwsh.observation_id,
                    "ref_id": "e1",
                    "background_mode": "auto",
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_pwsh["decision"] == "ask"

    res_ctrl = hook.evaluate(
        {
            "toolCall": {
                "name": "computer_act",
                "args": {
                    "action": "click",
                    "observation_id": snap_exp.observation_id,
                    "ref_id": "e2",
                    "background_mode": "auto",
                },
            }
        },
        fg_process="antigravity.exe",
        fg_title="Antigravity",
    )
    assert res_ctrl["decision"] == "ask"
    assert "永久删除" in res_ctrl["reason"]


# ---------------------------------------------------------------------------
# 6. O1：三档动作节奏引擎全链路编排（Executor + Server + settle/inter_step）
# ---------------------------------------------------------------------------


def test_o1_speed_profile_executor_orchestration_and_server_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(
        tmp_path,
        monkeypatch,
        PolicyConfig(
            speed_profile="balanced",
            ui_settle_enabled=True,
            ui_settle_max_ms=200,
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
            ocr_fallback="off",
        ),
    )
    win = _win(hwnd=801, pid=8100, process="notepad.exe", title="Pad")
    seen_profiles: list[tuple[str, str | None]] = []
    settle_max_ms_seen: list[int] = []
    batch_sleeps: list[float] = []

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr(
        "agyuse.executor.click_physical",
        lambda _x, _y, **kw: seen_profiles.append(("click", kw.get("speed_profile"))),
    )
    monkeypatch.setattr(
        "agyuse.executor.drag_physical",
        lambda *_a, **kw: seen_profiles.append(("drag", kw.get("speed_profile"))),
    )
    monkeypatch.setattr(
        "agyuse.executor.swipe_physical",
        lambda *_a, **kw: seen_profiles.append(("swipe", kw.get("speed_profile"))),
    )
    monkeypatch.setattr(
        "agyuse.executor.type_text",
        lambda **kw: (seen_profiles.append(("type", kw.get("speed_profile"))), "unicode")[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.wait_for_ui_settle",
        lambda **kw: (settle_max_ms_seen.append(kw["max_wait_ms"]), {"settled": True})[1],
    )

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    orig_sleep = fs.sleep_with_interrupts

    def _spy_sleep(duration_sec: float, slice_sec: float = 0.025, **kw: Any) -> str:
        batch_sleeps.append(float(duration_sec))
        return orig_sleep(min(duration_sec, 0.002), slice_sec=0.002, **kw)

    monkeypatch.setattr(fs, "sleep_with_interrupts", _spy_sleep)
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    monkeypatch.setattr(obs, "observe", lambda **_kw: ({"observation_id": "obs_next"}, None))
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)
    snap = store.create("hwnd:801", win.rect, win, [], target_win=win)

    # 1) 单步继承策略默认 balanced，或显式覆盖 fast / deliberate
    r1, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="click", x=100, y=100), observe_after=True
    )
    r2, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="drag", x=100, y=100, to_x=200, to_y=200, speed_profile="fast"),
        observe_after=True,
    )
    r3, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="type", text="hello", speed_profile="deliberate"),
        observe_after=True,
    )
    assert r1["ok"] and r2["ok"] and r3["ok"]
    assert ("click", "balanced") in seen_profiles
    assert ("drag", "fast") in seen_profiles
    assert ("type", "deliberate") in seen_profiles
    # ui_settle_max_ms=200 -> balanced=200, fast=80, deliberate=300
    assert settle_max_ms_seen == [200, 80, 300]

    # 2) execute_batch 步间停顿受各步 speed_profile 缩放：deliberate(0.140) > balanced(0.005) > fast(0.002)
    batch_sleeps.clear()
    rb, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="click", x=100, y=100, speed_profile="deliberate"),
            ActionRequest(action="click", x=120, y=120),
            ActionRequest(action="swipe", x=100, y=100, to_x=200, to_y=200, speed_profile="fast"),
            ActionRequest(action="click", x=150, y=150),
        ],
        observe_after=False,
    )
    assert rb["ok"] is True
    assert batch_sleeps == [pytest.approx(0.140), pytest.approx(0.005), pytest.approx(0.002)]

    # 3) 验证 server.computer_act / computer_batch schema 支持 speed_profile、expect_window_title、expect_node_name
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    act_props = tools["computer_act"].input_schema["properties"]
    assert {"speed_profile", "expect_window_title", "expect_node_name"} <= set(act_props.keys())


# ---------------------------------------------------------------------------
# 7. O2：前台键盘注入抑制窗口与物理键盘接管闭环
# ---------------------------------------------------------------------------


def test_o2_executor_marks_agent_key_activity_and_yields_on_human_keyboard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    win = _win(hwnd=901, pid=9100, process="notepad.exe", title="Pad")

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.move_physical", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.executor.type_text", lambda **_kw: "unicode")

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    key_marks: list[int] = []
    orig_mark = fs.mark_agent_key_activity
    monkeypatch.setattr(
        fs,
        "mark_agent_key_activity",
        lambda grace_ms=350: (key_marks.append(grace_ms), orig_mark(grace_ms=grace_ms))[1],
    )

    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)
    snap = store.create("hwnd:901", win.rect, win, [], target_win=win)

    # 1) 前台 type / key / go_back 均调用 mark_agent_key_activity
    for req in (
        ActionRequest(action="type", text="abc"),
        ActionRequest(action="hotkey", keys=["ctrl", "s"]),
        ActionRequest(action="go_back"),
    ):
        r, _ = executor.execute_action(snap.observation_id, req, observe_after=False)
        assert r["ok"] is True
    assert len(key_marks) >= 6

    # 2) 前台操控期遇到人类物理键盘输入 -> 平滑让权并保持契约字段
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: (500, 400))
    probe_state = {"key": ""}
    monkeypatch.setattr(fs, "_probe_physical_keyboard_typing", lambda: probe_state["key"])

    def _trigger_human_key_during_wait(_dur: float, **_kw: Any) -> str:
        probe_state["key"] = "K"
        fs._agent_cursor_grace_until = 0.0
        fs._agent_key_grace_until = 0.0
        if fs.check_human_yield(policy.config):
            return "yielded"
        return "ok"

    monkeypatch.setattr(fs, "sleep_with_interrupts", _trigger_human_key_during_wait)

    res_yield, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="move", x=500, y=500),
            ActionRequest(action="wait", wait_ms=300),
            ActionRequest(action="click", x=200, y=200),
        ],
        observe_after=False,
    )
    assert res_yield["ok"] is False
    assert res_yield["status"] == "yielded_to_user"
    assert res_yield["yielded"] is True
    assert "keyboard" in res_yield["message"].lower()


# ---------------------------------------------------------------------------
# 8. O3：批处理推测式步骤断言短路 + 高危控件语义检查点确认联动
# ---------------------------------------------------------------------------


def test_o3_speculative_step_assertions_short_circuit_and_wildcard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    win = _win(hwnd=1010, pid=6100, process="notepad.exe", title="Settings - Account")
    saved_node = _node("e1", "Button", "Saved Successfully", Rect(100, 100, 220, 140))

    clicks: list[tuple[int, int]] = []
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **_kw: clicks.append((x, y)))
    monkeypatch.setattr("agyuse.executor.capture_uia_tree", lambda **_kw: ([saved_node], False))
    monkeypatch.setattr("agyuse.executor.capture_same_pid_popup_nodes", lambda *_a, **_kw: [])

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)
    snap = store.create("hwnd:1010", win.rect, win, [], target_win=win)

    # 1) 大小写不敏感子串 + * 通配符均通过
    r_pass, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="click",
            x=100,
            y=100,
            expect_window_title="*account*",
            expect_node_name="saved*",
            wait_appear_ms=50,
        ),
        observe_after=False,
    )
    assert r_pass["ok"] is True

    # 2) 单步断言失败 -> error="assertion_failed"
    r_single_fail, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="click",
            x=100,
            y=100,
            expect_window_title="Confirm Dialog",
        ),
        observe_after=False,
    )
    assert r_single_fail["ok"] is False
    assert r_single_fail["error"] == "assertion_failed"

    # 3) 批处理第 1 步断言失败 -> 立即短路熔断，绝不执行第 2 步盲点
    clicks.clear()
    r_batch_fail, _ = executor.execute_batch(
        snap.observation_id,
        [
            ActionRequest(action="click", x=100, y=100, expect_window_title="Account"),
            ActionRequest(
                action="click",
                x=200,
                y=200,
                expect_node_name="NeverAppearsBtn",
                wait_appear_ms=10,
            ),
            ActionRequest(action="click", x=300, y=300),
        ],
        observe_after=False,
    )
    assert r_batch_fail["ok"] is False
    assert r_batch_fail["error"] == "assertion_failed"
    assert r_batch_fail["halted_at_index"] == 1
    assert r_batch_fail["failed_step"]["i"] == 1
    assert r_batch_fail["failed_step"]["action"] == "click"
    assert r_batch_fail["failed_step"]["error"] == "assertion_failed"
    assert len(clicks) == 2  # 第 3 步 (300, 300) 绝对未执行


def test_o3_destructive_control_checkpoint_triggers_amber_confirm_and_allows_ack(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    win = _win(hwnd=1111, pid=6200, process="explorer.exe", title="我的电脑")
    danger_btn = _node("e1", "Button", "清空回收站", Rect(120, 200, 260, 245))
    safe_btn = _node("e2", "Button", "确定", Rect(300, 200, 380, 245))

    ann_calls: list[dict] = []
    ann_stub = SimpleNamespace(
        show=lambda rect, **kw: ann_calls.append({"rect": rect, **kw}),
        clear=lambda: None,
        release=lambda: None,
        is_visible=lambda: False,
    )
    clicked: list[tuple[int, int]] = []

    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **_kw: clicked.append((x, y)))

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(
        store=store, observer=obs, policy=policy, failsafe=fs, annotation_overlay=ann_stub
    )
    snap = store.create("hwnd:1111", win.rect, win, [danger_btn, safe_btn], target_win=win)

    # 1) 普通按钮“确定”在白名单应用直接放行
    r_safe, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="click", ref_id="e2"), observe_after=False
    )
    assert r_safe["ok"] is True
    assert len(clicked) == 1

    # 2) 高危按钮“清空回收站”无确认授权时要求人工确认，并绘制琥珀金 confirm 预警框
    r_need, _ = executor.execute_action(
        snap.observation_id, ActionRequest(action="click", ref_id="e1"), observe_after=False
    )
    assert r_need["ok"] is False
    assert r_need["safety_decision"] == "require_confirmation"
    assert "清空回收站" in r_need["error"]
    assert len(ann_calls) == 1
    assert ann_calls[0]["style"] == "confirm"
    assert ann_calls[0]["rect"] == danger_btn.physical_rect
    assert len(clicked) == 1

    # 3) 携带 safety_acknowledgement=True 后放行执行
    r_ack, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(action="click", ref_id="e1"),
        safety_acknowledgement=True,
        observe_after=False,
    )
    assert r_ack["ok"] is True
    assert len(clicked) == 2


# ---------------------------------------------------------------------------
# 9. O4：热缓存/观测/执行微秒级遥测闭环与 computer_policy 契约
# ---------------------------------------------------------------------------


def test_o4_telemetry_end_to_end_and_policy_contract(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(
        tmp_path,
        monkeypatch,
        PolicyConfig(
            hot_cache_enabled=True,
            hot_cache_max_age_sec=5.0,
            visual_indicator=False,
            ambient_hud=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
        ),
    )

    # 1) HotObservationCache 并发安全计数统计
    cache = HotObservationCache(enable_win_events=False)
    try:
        rect = Rect(0, 0, 800, 600)
        assert cache.get_if_fresh("k1", hwnd=101, target_rect=rect) is None
        cache.put("k1", hwnd=101, target_rect=rect, nodes=[_node("e1", "Button", "OK", Rect(10, 10, 50, 30))])

        def _worker() -> None:
            for _ in range(10):
                assert cache.get_if_fresh("k1", hwnd=101, target_rect=rect) is not None

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        cache.invalidate(101)
        tel = cache.telemetry()
        assert tel["hits"] == 40
        assert tel["misses"] == 1
        assert tel["invalidations"] == 1
        assert tel["hit_rate"] == pytest.approx(40 / 41, abs=0.001)
    finally:
        cache.close()

    # 2) Observer.observe(compact=False) 附带 elapsed_ms 与 hot_cache_hit，compact=True 保持精简
    win = _win(hwnd=1201, pid=6300, process="notepad.exe", title="TelemetryNote")
    mon = MonitorInfo(0, "D1", True, win.rect, win.rect, 96, 96)
    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr(
        "agyuse.observer.capture_uia_tree",
        lambda **_kw: ([_node("e1", "Button", "Go", Rect(10, 10, 80, 40))], False),
    )
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda *_a, **_kw: None)

    hot = HotObservationCache(enable_win_events=False)
    try:
        store = ObservationStore()
        fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
        policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
        obs = Observer(store=store, failsafe=fs, hot_cache=hot)
        executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs, hot_cache=hot)

        p_miss, _ = obs.observe(target="hwnd:1201", compact=False, ocr_fallback="off")
        assert p_miss["hot_cache_hit"] is False
        assert isinstance(p_miss["elapsed_ms"], float) and p_miss["elapsed_ms"] >= 0.0

        p_hit, _ = obs.observe(target="hwnd:1201", compact=False, ocr_fallback="off")
        assert p_hit["hot_cache_hit"] is True

        p_compact, _ = obs.observe(target="hwnd:1201", compact=True, ocr_fallback="off")
        assert "elapsed_ms" not in p_compact
        assert "hot_cache_hit" not in p_compact

        r_act, _ = executor.execute_action(
            p_hit["observation_id"], ActionRequest(action="click", ref_id="e1"), observe_after=False
        )
        assert r_act["ok"] is True

        # 3) server.computer_policy 暴露 telemetry 且支持可选 speed_profile/control_keywords 更新，不改 16 个枚举
        monkeypatch.setattr(server, "_policy", policy)
        monkeypatch.setattr(server, "_observer", obs)
        monkeypatch.setattr(server, "_executor", executor)
        monkeypatch.setattr(server, "_failsafe", fs)
        monkeypatch.setattr(server, "list_top_windows", lambda **_kw: [win])

        raw_get = json.loads(server.computer_policy())
        assert raw_get["ok"] is True
        assert raw_get["telemetry"]["observe_count"] == 3
        assert raw_get["telemetry"]["act_count"] == 1
        assert raw_get["telemetry"]["peak_actions_per_min"] > 0.0
        assert raw_get["telemetry"]["hot_cache"]["hits"] == 2
        assert raw_get["telemetry"]["hot_cache"]["invalidations"] >= 1

        raw_upd = json.loads(
            server.computer_policy(
                op="get",
                speed_profile="fast",
                control_keywords=["Drop Database", "永久删除"],
            )
        )
        assert raw_upd["ok"] is True
        assert raw_upd["policy"]["speed_profile"] == "fast"
        assert raw_upd["confirm_control_keywords"] == ["drop database", "永久删除"]

        # 非法 speed_profile 拒绝并返回 ok=False
        raw_bad = json.loads(server.computer_policy(op="get", speed_profile="turbo"))  # type: ignore[arg-type]
        assert raw_bad["ok"] is False
    finally:
        hot.close()


# ---------------------------------------------------------------------------
# 10. Gate 2 边界回归：focus_window 空白/路径归一化与 control_keywords 类型校验
# ---------------------------------------------------------------------------


def test_challenger_focus_window_process_normalization_and_blank_guard(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    chrome_win = _win(hwnd=2010, pid=2010, process="google chrome", title="New Tab")
    note_win = _win(hwnd=2011, pid=2011, process="notepad.exe", title="Doc")
    notes_mac = _win(hwnd=2012, pid=2012, process="notes", title="Apple Notes")

    focused_hwnds: list[int] = []
    monkeypatch.setattr(
        "agyuse.executor.list_top_windows",
        lambda **_kw: [chrome_win, note_win, notes_mac],
    )
    monkeypatch.setattr(
        "agyuse.executor.focus_window_smooth",
        lambda h: (focused_hwnds.append(h), True)[1],
    )
    monkeypatch.setattr(
        "agyuse.executor.focus_window_by_hwnd",
        lambda h: (focused_hwnds.append(h), True)[1],
    )
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: note_win)

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)
    snap = store.create("hwnd:2011", note_win.rect, note_win, [], target_win=note_win)

    # 1) 纯空白或空串 target_process 绝不能误匹配 "google chrome"，必须按 no_window 阻断
    for blank_proc in (" ", "   ", ""):
        res_blank, _ = executor.execute_action(
            snap.observation_id,
            ActionRequest(action="focus_window", target_process=blank_proc),
            observe_after=False,
        )
        assert res_blank["ok"] is False
        assert res_blank["safety_decision"] == "blocked"
        assert res_blank["tier"] == "no_window"
    assert focused_hwnds == []

    # 2) 前后空白与 Windows 完整路径应归一化并命中 notepad.exe
    for valid_proc in ("  notepad.exe  ", r"C:\Windows\System32\notepad.exe"):
        focused_hwnds.clear()
        res_ok, _ = executor.execute_action(
            snap.observation_id,
            ActionRequest(action="focus_window", target_process=valid_proc),
            observe_after=False,
        )
        assert res_ok["ok"] is True
        assert focused_hwnds == [2011]

    # 3) macOS .app 内层二进制路径应归一化并命中 notes
    focused_hwnds.clear()
    res_mac, _ = executor.execute_action(
        snap.observation_id,
        ActionRequest(
            action="focus_window",
            target_process="/Applications/Notes.app/Contents/MacOS/Notes",
        ),
        observe_after=False,
    )
    assert res_mac["ok"] is True
    assert focused_hwnds == [2012]

    # 4) 非 str speed_profile 不抛 AttributeError，安全回退策略默认档
    assert executor._resolve_speed_profile(ActionRequest(action="click", speed_profile=123)) == "balanced"  # type: ignore[arg-type]
    assert executor._resolve_speed_profile(ActionRequest(action="click", speed_profile=True)) == "balanced"  # type: ignore[arg-type]


def test_challenger_computer_policy_rejects_invalid_control_keywords_containers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    cfg_path = _setup_env(tmp_path, monkeypatch)
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    win = _win(hwnd=3001, pid=3001)

    monkeypatch.setattr(server, "_policy", policy)
    monkeypatch.setattr(server, "_failsafe", fs)
    monkeypatch.setattr(server, "list_top_windows", lambda **_kw: [win])

    orig_keywords = list(policy.config.confirm_control_keywords)

    for bad_val in (True, 123, "abc", b"abc", {"k": "v"}, [123], ["ok", False]):
        res = json.loads(
            server.computer_policy(op="get", control_keywords=bad_val)  # type: ignore[arg-type]
        )
        assert res["ok"] is False
        assert "control_keywords" in res["error"]

    # 策略文件中的 confirm_control_keywords 未被脏输入覆写破坏
    clear_policy_cache()
    assert policy.config.confirm_control_keywords == orig_keywords

    # 非字符串 speed_profile 同样结构化返回 ok=False
    res_bad_sp = json.loads(
        server.computer_policy(op="get", speed_profile=123)  # type: ignore[arg-type]
    )
    assert res_bad_sp["ok"] is False
