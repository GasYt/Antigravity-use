"""AGYUse v0.8.1 Observer 与 Executor 核心编排修复单元测试及 macOS 全链路模拟测试。"""

from __future__ import annotations

import io
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agyuse import observer as observer_mod
from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import (
    ObservationStore,
    Observer,
    _capture_jpeg,
    _capture_pil_for_ocr,
    _merge_popup_and_main_nodes,
    _resolve_target,
    compute_uia_diff,
)
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.uia import UiaNode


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
    focused: bool = False,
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
        focused=focused,
        readonly=False,
        is_password=is_password,
        value=value,
    )


@pytest.mark.unit
def test_observation_store_monotonic_seq_and_recent_disk_sync(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 ObservationStore 淘汰后序号单调递增（不再卡在 0021）及 recent_observations.json 原子同步。"""
    # 1. 无 PLUGIN_DATA 且无 ~/.agyuse 时不创建新目录或文件
    fake_home = tmp_path / "empty_home"
    fake_home.mkdir()
    monkeypatch.delenv("PLUGIN_DATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    store_mem = ObservationStore(max_entries=20, default_ttl_sec=30.0)
    win = _win(hwnd=501, pid=9001, process="notepad.exe", title="Doc")
    ids = [store_mem.create("hwnd:501", win.rect, win, []).observation_id for _ in range(25)]
    assert ids[20].startswith("obs_0021_")
    assert ids[21].startswith("obs_0022_")
    assert ids[24].startswith("obs_0025_")
    assert not (fake_home / ".agyuse").exists()

    # 2. 设置 PLUGIN_DATA 时同步未过期观测摘要到 recent_observations.json
    data_dir = tmp_path / "plugin_data"
    monkeypatch.setenv("PLUGIN_DATA", str(data_dir))
    store_disk = ObservationStore(max_entries=2, default_ttl_sec=30.0)
    s1 = store_disk.create("hwnd:501", win.rect, win, [], target_win=win, obs_signature="sig1")
    s2 = store_disk.create("hwnd:502", win.rect, win, [], target_win=_win(hwnd=502, pid=9002, title="W2"))
    s3 = store_disk.create("hwnd:503", win.rect, win, [], target_win=_win(hwnd=503, pid=9003, title="W3"))

    recent_file = data_dir / "recent_observations.json"
    assert recent_file.exists()
    parsed = json.loads(recent_file.read_text(encoding="utf-8"))
    assert s1.observation_id not in parsed
    assert s2.observation_id in parsed and s3.observation_id in parsed
    assert parsed[s3.observation_id]["target_hwnd"] == 503
    assert parsed[s3.observation_id]["target_pid"] == 9003
    assert parsed[s3.observation_id]["target_process"] == "notepad.exe"
    assert parsed[s3.observation_id]["target_title"] == "W3"
    assert parsed[s3.observation_id]["expires_epoch"] > 0


@pytest.mark.unit
def test_compute_uia_diff_handles_ref_id_shift_and_signature_guard(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证顶部插入节点导致 ref_id 顺延时不退化回全量，且参数签名变化时禁用误算 diff。"""
    base_nodes = [
        _node(f"e{i}", "Button", f"Button_{i}", Rect(10, 40 * i, 180, 40 * i + 30), aid=f"btn_{i}")
        for i in range(1, 41)
    ]
    prev_dict = {n.ref_id: n for n in base_nodes}

    # 顶部插入 1 个新按钮，导致后续 40 个节点 ref_id 顺延 +1
    inserted = _node("e1", "Button", "TopBanner", Rect(10, 5, 180, 35), aid="top_banner")
    shifted_nodes = [inserted] + [
        _node(f"e{i + 1}", "Button", f"Button_{i}", Rect(10, 40 * i, 180, 40 * i + 30), aid=f"btn_{i}")
        for i in range(1, 41)
    ]
    diff_text, used_diff = compute_uia_diff(prev_dict, shifted_nodes)
    assert used_diff is True
    assert "+ e1 Button" in diff_text
    assert "~ " not in diff_text
    assert "40 unchanged nodes shifted ref_id" in diff_text

    # 仅有 ref_id 变化而语义完全一致时，直接判 unchanged
    reindexed_same = [
        _node(f"e{i + 10}", "Button", f"Button_{i}", Rect(10, 40 * i, 180, 40 * i + 30), aid=f"btn_{i}")
        for i in range(1, 41)
    ]
    unchanged_text, used_unchanged = compute_uia_diff(prev_dict, reindexed_same)
    assert used_unchanged is True
    assert unchanged_text == "unchanged (40 nodes)"

    # Observer.observe 在切换 max_uia_nodes 或 crop_box 时由于 obs_signature 不同，绝不误用旧 diff
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(PolicyConfig(hot_cache_enabled=False, ocr_fallback="off"), path=cfg_path)
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    win = _win(hwnd=601, pid=4200)
    mon = MonitorInfo(0, "DISPLAY1", True, win.rect, win.rect, 96, 96)
    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win.rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr(
        "agyuse.observer.capture_uia_tree",
        lambda max_nodes=50, **_kw: (base_nodes[:max_nodes], len(base_nodes) > max_nodes),
    )

    obs = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))
    p1, _ = obs.observe(target="hwnd:601", max_uia_nodes=10, compact=True, diff=True, ocr_fallback="off")
    assert "uia" in p1
    p2, _ = obs.observe(target="hwnd:601", max_uia_nodes=20, compact=True, diff=True, ocr_fallback="off")
    assert "uia" in p2 and "uia_diff" not in p2


@pytest.mark.unit
def test_crop_box_remaps_snapshot_rect_nodes_password_mask_and_click_coords(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 crop_box 下快照 target_rect、UIA bbox、密码遮罩、ref_id 标注与点击物理坐标 100% 对齐。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(hot_cache_enabled=False, ocr_fallback="off", visual_indicator=False, ambient_hud=False),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    win_rect = Rect(100, 200, 1100, 1000)  # 1000x800
    win = _win(hwnd=701, pid=4300, rect=win_rect)
    mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)

    # 裁剪区 [250, 250, 750, 750] -> 物理 Rect(350, 400, 850, 800) (500x400)
    outside_btn = _node("e1", "Button", "外部按钮", Rect(120, 220, 220, 260), container=win_rect)
    pwd_node = _node(
        "e2",
        "Edit",
        "密码框",
        Rect(450, 480, 650, 520),  # 裁剪图局部像素 (100, 80) -> (300, 120)
        container=win_rect,
        is_password=True,
    )

    # 生成一张全白 1000x800 原图供 PrintWindow 返回
    native_img = Image.new("RGB", (1000, 800), (255, 255, 255))
    buf = io.BytesIO()
    native_img.save(buf, format="JPEG", quality=95)
    native_bytes = buf.getvalue()
    native_img.close()
    buf.close()

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (win_rect, win.hwnd, mon, win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([outside_btn, pwd_node], False))
    monkeypatch.setattr(
        "agyuse.observer.capture_window_printwindow",
        lambda hwnd, max_dim=960, quality=72: (native_bytes, [1000, 800]),
    )

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    obs = Observer(store=store, failsafe=fs)
    payload, jpeg_bytes = obs.observe(
        target="hwnd:701",
        crop_box=[250, 250, 750, 750],
        include_screenshot=True,
        annotate_uia=True,
        compact=False,
        ocr_fallback="off",
    )
    assert jpeg_bytes is not None
    assert payload["target_rect"] == [350, 400, 850, 800]
    assert payload["image_size"] == [500, 400]
    # 外部节点已被过滤，密码框 bbox 已重映射到 crop_phys_rect (500x400) 坐标系
    assert len(payload["uia_nodes"]) == 1
    remapped_pwd = payload["uia_nodes"][0]
    assert remapped_pwd["ref_id"] == "e2"
    assert remapped_pwd["bbox"] == [200.4, 200.5, 599.2, 298.2]

    # 验证 JPEG 内密码框中心 (200, 100) 被纯黑遮罩覆盖，而左下角空白 (40, 350) 保持白色
    out_img = Image.open(io.BytesIO(jpeg_bytes))
    try:
        pwd_px = out_img.getpixel((200, 100))
        bg_px = out_img.getpixel((40, 350))
        assert max(pwd_px) < 15
        assert min(bg_px) > 240
    finally:
        out_img.close()

    # 验证 Executor 使用裁剪图中的 (200, 200) 归一化坐标点击时，精确落到物理 (450, 480) 而非全窗坐标
    clicked: list[tuple[int, int]] = []
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda _h: win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda px, py, **_kw: clicked.append((px, py)))

    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)
    res, _ = executor.execute_action(
        payload["observation_id"],
        ActionRequest(action="click", x=200, y=200),
        observe_after=False,
    )
    assert res["ok"] is True
    assert clicked == [(450, 480)]


@pytest.mark.unit
def test_background_capture_unavailable_never_falls_back_to_mss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证后台窗口专属抓图失败时严禁回退 mss 误拍前台遮挡窗口，并返回 capture_warning。"""
    clear_policy_cache()
    save_policy_config(PolicyConfig(hot_cache_enabled=False, ocr_fallback="off"), path=tmp_path / "policy.json")
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))

    bg_win = _win(hwnd=801, pid=4400, process="notepad.exe", title="BG", is_foreground=False)
    fg_win = _win(hwnd=802, pid=4401, process="chrome.exe", title="SecretFG", is_foreground=True)
    mon = MonitorInfo(0, "DISPLAY1", True, bg_win.rect, bg_win.rect, 96, 96)

    mss_called = {"n": 0}

    class _FailMSS:
        def __enter__(self):
            mss_called["n"] += 1
            raise AssertionError("后台窗口抓图失败时绝不能调用 mss.MSS()")

        def __exit__(self, *_a):
            return False

    monkeypatch.setattr("agyuse.observer.mss.MSS", _FailMSS)
    monkeypatch.setattr("agyuse.observer.capture_window_printwindow", lambda *_a, **_kw: None)
    monkeypatch.setattr("agyuse.observer.capture_window_image", lambda *_a, **_kw: None)

    assert _capture_pil_for_ocr(bg_win.rect, target_hwnd=801, is_target_foreground=False) is None
    assert _capture_jpeg(bg_win.rect, 960, [], False, target_hwnd=801, is_target_foreground=False) == (None, None)
    assert mss_called["n"] == 0

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (bg_win.rect, bg_win.hwnd, mon, bg_win))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))

    obs = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))
    payload, shot = obs.observe(target="hwnd:801", include_screenshot=True, compact=True, ocr_fallback="off")
    assert shot is None
    assert payload.get("capture_warning") == "background_window_capture_unavailable"
    assert mss_called["n"] == 0


@pytest.mark.unit
def test_resolve_target_secondary_monitor_and_popup_merge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """验证 _resolve_target 返回窗口实际所在副屏 MonitorInfo，且 Observer 自动合并同进程弹出菜单节点。"""
    primary_mon = MonitorInfo(0, "DISPLAY1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96)
    sec_mon = MonitorInfo(1, "DISPLAY2", False, Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1040), 96, 96)
    sec_win = _win(hwnd=901, pid=4500, rect=Rect(-1600, 100, -600, 700))

    monkeypatch.setattr("agyuse.observer.list_monitors", lambda: [primary_mon, sec_mon])
    monkeypatch.setattr("agyuse.observer.get_monitor_for_hwnd", lambda hwnd, _m: sec_mon if hwnd == 901 else primary_mon)
    monkeypatch.setattr("agyuse.observer.get_window_info", lambda hwnd: sec_win if hwnd == 901 else None)
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", lambda: sec_win)
    monkeypatch.setattr("agyuse.observer.list_top_windows", lambda **_kw: [sec_win])

    for target_expr in ("hwnd:901", "process:notepad.exe", "active_window"):
        _rect, _hwnd, mon, _w = _resolve_target(target_expr)
        assert mon.id == 1

    # 验证同进程弹出菜单节点置前去重并重排 e1..eN
    popup_item = _node("e1", "MenuItem", "另存为", Rect(20, 50, 140, 80))
    dup_item = _node("e1", "MenuItem", "另存为", Rect(20, 50, 140, 80))
    main_btn = _node("e2", "Button", "保存", Rect(200, 100, 280, 140))
    merged, truncated = _merge_popup_and_main_nodes([popup_item], [dup_item, main_btn], max_nodes=10)
    assert truncated is False
    assert [n.ref_id for n in merged] == ["e1", "e2"]
    assert [n.name for n in merged] == ["另存为", "保存"]

    # 在默认 capture_uia_tree 分支下验证 Observer.observe 自动合并 capture_same_pid_popup_nodes
    clear_policy_cache()
    save_policy_config(PolicyConfig(hot_cache_enabled=False, ocr_fallback="off"), path=tmp_path / "policy.json")
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    def fake_main_uia(**_kw):
        return ([dup_item, main_btn], False)

    monkeypatch.setattr(observer_mod, "_DEFAULT_CAPTURE_UIA_TREE", fake_main_uia)
    monkeypatch.setattr(observer_mod, "capture_uia_tree", fake_main_uia)
    monkeypatch.setattr(observer_mod, "capture_same_pid_popup_nodes", lambda *_a, **_kw: [popup_item])
    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (sec_win.rect, sec_win.hwnd, sec_mon, sec_win))

    obs = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))
    payload, _ = obs.observe(target="hwnd:901", compact=True, ocr_fallback="off")
    assert "e1 MenuItem" in payload["uia"]
    assert "e2 Button" in payload["uia"]


@pytest.mark.unit
def test_macos_darwin_cross_module_integration_and_tuple_truthiness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """macOS (darwin) 跨模块全链路集成模拟：AX 元组解包、press_enter 关键字传参、clicks/double、on_step 与 failsafe 兼容。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            auto_focus_target=True,
            visual_indicator=False,
            ambient_hud=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    bg_win = _win(hwnd=3101, pid=7100, process="TextEdit", title="Note", is_foreground=False)
    fg_win = _win(hwnd=3102, pid=7101, process="Finder", title="Finder", is_foreground=True)
    btn = _node("e1", "Button", "OK", Rect(100, 100, 200, 140))
    edit = _node("e2", "Edit", "Search", Rect(100, 200, 300, 240))

    calls: list[tuple[Any, ...]] = []
    ax_click_ret = {"val": (False, "ax_press_failed")}

    fake_macos_ax = types.ModuleType("agyuse.macos_ax")
    fake_macos_ax.background_click_ax = lambda hwnd, node, px, py: (
        calls.append(("bg_click_ax", hwnd, node.ref_id, px, py)),
        ax_click_ret["val"],
    )[1]
    fake_macos_ax.try_ax_set_value = lambda *, text, ref_node, target_hwnd, clear_before_typing=False: (
        calls.append(("ax_set_value", target_hwnd, ref_node.ref_id, text, clear_before_typing)),
        True,
    )[1]

    fake_macos_quartz = types.ModuleType("agyuse.macos_quartz")
    # 故意使用旧版 double 参数、无 on_step / 无 failsafe 签名，验证兼容层不抛 TypeError
    fake_macos_quartz.focus_window_macos = lambda hwnd: (calls.append(("focus_mac", hwnd)), True)[1]
    fake_macos_quartz.click_physical_macos = lambda px, py, button="left", double=False: calls.append(
        ("click_mac_double", px, py, button, double)
    )
    fake_macos_quartz.move_physical_macos = lambda px, py: calls.append(("move_mac", px, py))
    fake_macos_quartz.drag_physical_macos = lambda sx, sy, ex, ey: calls.append(("drag_mac", sx, sy, ex, ey))
    fake_macos_quartz.swipe_physical_macos = lambda sx, sy, ex, ey, duration_ms=280: calls.append(
        ("swipe_mac", sx, sy, ex, ey, duration_ms)
    )
    fake_macos_quartz.send_hotkey_macos = lambda keys: calls.append(("hotkey_mac", list(keys)))
    fake_macos_quartz.type_text_macos = lambda **kw: (calls.append(("type_mac", kw["text"])), "cgevent")[1]
    fake_macos_quartz.scroll_physical_macos = lambda px, py, dy=0, dx=0: calls.append(("scroll_mac", px, py, dy, dx))

    monkeypatch.setitem(sys.modules, "agyuse.macos_ax", fake_macos_ax)
    monkeypatch.setitem(sys.modules, "agyuse.macos_quartz", fake_macos_quartz)
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: bg_win if h == 3101 else fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: bg_win)

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs)

    snap_bg = store.create("hwnd:3101", bg_win.rect, fg_win, [btn, edit], target_win=bg_win)

    # 1. background_click_ax 返回 (False, reason) 时绝不能被误判为成功！在 background 模式下应报错
    res_fail, _ = executor.execute_action(
        snap_bg.observation_id,
        ActionRequest(action="click", ref_id="e1"),
        background_mode="background",
        observe_after=False,
    )
    assert res_fail["ok"] is False

    # 2. background_click_ax 返回 (True, "ok") 时返回 mode="bg_ax"
    ax_click_ret["val"] = (True, "ok")
    res_ok, _ = executor.execute_action(
        snap_bg.observation_id,
        ActionRequest(action="click", ref_id="e1"),
        background_mode="background",
        observe_after=False,
    )
    assert res_ok["ok"] is True and res_ok["mode"] == "bg_ax"
    assert ("bg_click_ax", 3101, "e1", 150, 120) in calls

    # 3. 后台 type(..., press_enter=True) 在 background 模式下移除硬阻断并正确传入关键字参数
    res_type_bg, _ = executor.execute_action(
        snap_bg.observation_id,
        ActionRequest(action="type", ref_id="e2", text="hello mac", clear_before_typing=True, press_enter=True),
        background_mode="background",
        observe_after=False,
    )
    assert res_type_bg["ok"] is True
    assert res_type_bg["mode"] == "bg"
    assert ("ax_set_value", 3101, "e2", "hello mac", True) in calls

    # 4. auto 模式下 press_enter=True 若无 AXConfirm：先后台写值，再切前台仅补发 Enter（不重复打字！）
    calls.clear()
    res_type_auto, _ = executor.execute_action(
        snap_bg.observation_id,
        ActionRequest(action="type", ref_id="e2", text="once", press_enter=True),
        background_mode="auto",
        observe_after=False,
    )
    assert res_type_auto["ok"] is True
    assert ("ax_set_value", 3101, "e2", "once", False) in calls
    assert ("hotkey_mac", ["enter"]) in calls
    assert not any(c[0] == "type_mac" for c in calls)

    # 5. 前台 double_click / drag / swipe / hotkey(esc) 均兼容旧签名不报 TypeError
    snap_fg = store.create("hwnd:3102", fg_win.rect, fg_win, [], target_win=fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: fg_win)
    r_dc, _ = executor.execute_action(snap_fg.observation_id, ActionRequest(action="double_click", x=500, y=500))
    r_dr, _ = executor.execute_action(snap_fg.observation_id, ActionRequest(action="drag", x=100, y=100, to_x=300, to_y=300))
    r_sw, _ = executor.execute_action(snap_fg.observation_id, ActionRequest(action="swipe", x=400, y=500, direction="up", magnitude=200))
    r_hk, _ = executor.execute_action(snap_fg.observation_id, ActionRequest(action="key", keys=["esc"]))
    assert r_dc["ok"] and r_dr["ok"] and r_sw["ok"] and r_hk["ok"]
    assert ("click_mac_double", 500, 400, "left", True) in calls
    assert ("hotkey_mac", ["esc"]) in calls


@pytest.mark.unit
def test_executor_bg_scroll_uia_type_bypass_settle_cap_batch_nodes_and_clamp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 Windows 后台滚轮、前台 UIA 写入跳过 Ctrl+A、settle 上限放开、切窗清 nodes 与多屏死区钳制。"""
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        PolicyConfig(
            pip_preview=True,
            ui_settle_enabled=True,
            ui_settle_max_ms=800,
            visual_indicator=False,
            ambient_hud=False,
            ocr_fallback="off",
        ),
        path=cfg_path,
    )
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    if sys.platform != "win32":
        monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    bg_win = _win(hwnd=4101, pid=8100, process="notepad.exe", title="Bg", is_foreground=False)
    fg_win = _win(hwnd=4102, pid=8101, process="notepad.exe", title="Fg", is_foreground=True)
    edit_node = _node("e1", "Edit", "Editor", Rect(100, 100, 400, 200), container=fg_win.rect)

    pip_calls: list[int] = []

    class _SpyPiP:
        def update_preview(self, hwnd: int, **_kw: Any) -> None:
            pip_calls.append(hwnd)

    events: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "agyuse.executor.background_scroll_postmessage",
        lambda hwnd, x, y, dy=0, dx=0: (events.append(("bg_scroll", hwnd, x, y, dy, dx)), True)[1],
    )
    monkeypatch.setattr("agyuse.executor.get_foreground_window_info", lambda: fg_win)
    monkeypatch.setattr("agyuse.executor.get_window_info", lambda h: bg_win if h == 4101 else fg_win)
    monkeypatch.setattr("agyuse.executor.click_physical", lambda x, y, **_kw: events.append(("click", x, y)))
    monkeypatch.setattr("agyuse.executor.send_hotkey", lambda keys, **_kw: events.append(("hotkey", list(keys))))
    monkeypatch.setattr("agyuse.executor.type_text", lambda **kw: (events.append(("type_text", kw["text"])), "unicode")[1])

    store = ObservationStore()
    fs = FailsafeMonitor(lock_path=tmp_path / "fs.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    obs = Observer(store=store, failsafe=fs)
    executor = ActionExecutor(store=store, observer=obs, policy=policy, failsafe=fs, pip_overlay=_SpyPiP())

    # 1. 后台 scroll 接入
    snap_bg = store.create("hwnd:4101", bg_win.rect, fg_win, [], target_win=bg_win)
    r_sc, _ = executor.execute_action(
        snap_bg.observation_id,
        ActionRequest(action="scroll", x=500, y=500, direction="down", magnitude=300),
        background_mode="background",
    )
    assert r_sc["ok"] is True and r_sc["mode"] == "bg_msg"
    assert ("bg_scroll", 4101, 500, 400, -3, 0) in events
    assert pip_calls == [4101]

    # 2. 前台 type(..., ref_id="e1", clear_before_typing=True, press_enter=True) 命中 try_uia_set_value 时跳过 Ctrl+A
    monkeypatch.setattr("agyuse.executor.get_window_at_point", lambda _x, _y: fg_win)
    monkeypatch.setattr(
        "agyuse.executor.try_uia_set_value",
        lambda hwnd, node, text, clear_before_typing=False: (
            events.append(("uia_set", hwnd, node.ref_id, text, clear_before_typing)),
            True,
        )[1],
    )
    snap_fg = store.create("hwnd:4102", fg_win.rect, fg_win, [edit_node], target_win=fg_win)
    r_uia_type, _ = executor.execute_action(
        snap_fg.observation_id,
        ActionRequest(action="type", ref_id="e1", text="safe value", clear_before_typing=True, press_enter=True),
    )
    assert r_uia_type["ok"] is True
    assert ("uia_set", 4102, "e1", "safe value", True) in events
    assert ("hotkey", ["ctrl", "a"]) not in events
    assert ("hotkey", ["enter"]) in events
    assert not any(e[0] == "type_text" for e in events)

    # 3. _settle_before_observe 尊重 ui_settle_max_ms=800（不再被 260 锁死）
    settle_seen: list[int] = []
    monkeypatch.setattr(
        "agyuse.executor.wait_for_ui_settle",
        lambda **kw: (settle_seen.append(kw["max_wait_ms"]), {"settled": True})[1],
    )
    executor._settle_before_observe(snap_fg, had_write=True)
    assert settle_seen == [800]

    # 4. execute_batch 中 focus_window 切往新窗口后清空旧 nodes，防止后续步骤误点旧 ref_id
    monkeypatch.setattr("agyuse.executor.list_top_windows", lambda **_kw: [fg_win, bg_win])
    monkeypatch.setattr("agyuse.executor.focus_window_smooth", lambda _h: True)
    r_batch, _ = executor.execute_batch(
        snap_fg.observation_id,
        [
            ActionRequest(action="focus_window", target_hwnd=4101),
            ActionRequest(action="click", ref_id="e1"),
        ],
        observe_after=False,
    )
    assert r_batch["ok"] is False
    assert r_batch["halted_at_index"] == 1
    assert "e1" in r_batch["failed_step"]["error"]

    # 5. 多屏死区物理坐标钳制保护
    events.clear()
    monkeypatch.setattr(
        "agyuse.executor._dpi_mod.clamp_point_to_monitors",
        lambda px, py: (min(999, max(0, px)), min(799, max(0, py))),
        raising=False,
    )
    monkeypatch.setattr(
        "agyuse.executor.get_window_at_point",
        lambda px, py: fg_win if (0 <= px < 1000 and 0 <= py < 800) else None,
    )
    r_clamp, _ = executor.execute_action(
        snap_fg.observation_id,
        ActionRequest(action="click", x=1500, y=900, coord_space="physical"),
    )
    assert r_clamp["ok"] is True
    assert ("click", 999, 799) in events
