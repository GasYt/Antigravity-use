"""SayHand 四大模块（PointerLease、PreClickDriftGuard/RepeatClickTracker、FrameHistoryStore、SimDesktop）端到端联动集成测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sim_desktop import DEFAULT_HEIGHT, DEFAULT_WIDTH, SimDesktop, build_standard_scenarios

from agyuse.config import PolicyConfig, clear_policy_cache, save_policy_config
from agyuse.dpi import MonitorInfo, Rect
from agyuse.executor import ActionExecutor
from agyuse.failsafe import FailsafeMonitor
from agyuse.frame_history import FrameHistoryStore
from agyuse.observer import ObservationSnapshot, ObservationStore, Observer
from agyuse.pointer_lease import LeaseState
from agyuse.policy import PolicyEngine, WindowInfo
from agyuse.uia import UiaNode


class _SimMssShot:
    """将 SimDesktop 当前渲染帧包装为 mss.grab() 兼容的 BGRA 截图对象。"""

    def __init__(self, img: Image.Image) -> None:
        rgb = img if img.mode == "RGB" else img.convert("RGB")
        self.size = rgb.size
        # Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX") 期待 4 字节 BGRX
        self.bgra = rgb.convert("RGBA").tobytes("raw", "BGRA")


def _mount_sim_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sim: SimDesktop,
    *,
    policy_cfg: PolicyConfig | None = None,
    frame_history: FrameHistoryStore | None = None,
) -> tuple[ObservationStore, Observer, ActionExecutor, PolicyEngine]:
    """在 tmp_path 中组装完全离线的 Observer + ActionExecutor，抓图源直连 SimDesktop。"""
    clear_policy_cache()
    monkeypatch.setenv("PLUGIN_DATA", str(tmp_path))
    cfg_path = tmp_path / "policy.json"
    save_policy_config(
        policy_cfg
        or PolicyConfig(
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
        ),
        path=cfg_path,
    )

    screen_rect = Rect(0, 0, sim.width, sim.height)
    mon = MonitorInfo(0, "SIM_DISPLAY", True, screen_rect, screen_rect, 96, 96)

    def _current_win() -> WindowInfo:
        st = sim.current_state
        return WindowInfo(
            hwnd=1001,
            pid=4200,
            process=st.process_name,
            title=st.title,
            rect=screen_rect,
            is_foreground=True,
            is_minimized=False,
            is_elevated=False,
        )

    class _FakeMSS:
        def __enter__(self) -> _FakeMSS:
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

        def grab(self, _region: dict[str, int]) -> _SimMssShot:
            return _SimMssShot(sim.render())

    monkeypatch.setattr("agyuse.observer._resolve_target", lambda _t: (screen_rect, None, mon, _current_win()))
    monkeypatch.setattr("agyuse.observer.get_foreground_window_info", _current_win)
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([], False))
    monkeypatch.setattr("agyuse.observer.mss.MSS", _FakeMSS)

    store = ObservationStore(max_entries=20, default_ttl_sec=60.0, persist_to_disk=True)
    failsafe = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    policy = PolicyEngine(config_path=cfg_path, audit_path=tmp_path / "audit.jsonl")
    observer = Observer(store=store, failsafe=failsafe, frame_history=frame_history)
    executor = ActionExecutor(store=store, observer=observer, policy=policy, failsafe=failsafe)
    return store, observer, executor, policy


@pytest.mark.unit
def test_policy_config_sayhand_defaults_and_legacy_compat() -> None:
    """验证 PolicyConfig 新增三项 SayHand 配置默认为 True，且兼容旧版缺失字段的 JSON。"""
    default_cfg = PolicyConfig()
    assert default_cfg.pointer_lease_enabled is True
    assert default_cfg.pre_click_drift_guard is True
    assert default_cfg.frame_history_enabled is True

    legacy_cfg = PolicyConfig.from_dict({})
    assert legacy_cfg.pointer_lease_enabled is True
    assert legacy_cfg.pre_click_drift_guard is True
    assert legacy_cfg.frame_history_enabled is True

    coerced = PolicyConfig.from_dict(
        {
            "pointer_lease_enabled": 0,
            "pre_click_drift_guard": "",
            "frame_history_enabled": 1,
        }
    )
    assert coerced.pointer_lease_enabled is False
    assert coerced.pre_click_drift_guard is False
    assert coerced.frame_history_enabled is True


@pytest.mark.unit
def test_popup_drift_scenario_end_to_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """联动 SimDesktop popup_drift_scenario：定时弹窗突变触发首次拦截，再次尝试 insist 放行。"""
    sim = build_standard_scenarios()["popup_drift_scenario"]
    store, observer, executor, policy = _mount_sim_env(monkeypatch, tmp_path, sim)

    # 1. 在 product_page 状态进行观测，自动采集 reference_image 并挂到快照
    payload, jpeg_bytes = observer.observe(
        target="screen",
        include_uia=True,
        include_screenshot=True,
        image_max_dim=1600,
        ocr_fallback="off",
    )
    assert jpeg_bytes is not None
    snap = store.get(payload["observation_id"])
    assert snap is not None
    assert snap.reference_image is not None
    assert snap.reference_image.size == (DEFAULT_WIDTH, DEFAULT_HEIGHT)

    # 验证 reference_image 不参与 recent_observations.json 序列化
    recent_file = tmp_path / "recent_observations.json"
    assert recent_file.exists()
    recent_json = json.loads(recent_file.read_text(encoding="utf-8"))
    assert "reference_image" not in recent_json[snap.observation_id]

    # Buy Now 按钮中心 (600, 455)，在未漂移前校验应直接放行
    ok_res = executor.check_pre_click_drift(snap, 600, 455, sim.render())
    assert ok_res is not None
    assert ok_res.allow is True
    assert ok_res.stale is False
    assert ok_res.insisted is False

    # 2. 推进虚拟时钟 300ms 触发定时弹窗遮挡，目标像素发生突变
    entered = sim.advance_ms(300)
    assert entered == ["popup_overlay"]

    first_res = executor.check_pre_click_drift(snap, 600, 455, sim.render())
    assert first_res is not None
    assert first_res.allow is False
    assert first_res.stale is True
    assert first_res.insisted is False
    assert first_res.reason == "target_area_changed"

    # 3. 同一目标短窗内再次尝试，触发 insist 放行
    second_res = executor.check_pre_click_drift(snap, 600, 455, sim.render())
    assert second_res is not None
    assert second_res.allow is True
    assert second_res.stale is True
    assert second_res.insisted is True
    assert second_res.reason == "insisted_after_drift"

    # 4. 策略关闭 pre_click_drift_guard 时返回 None
    clear_policy_cache()
    save_policy_config(
        PolicyConfig(
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
            pre_click_drift_guard=False,
        ),
        path=tmp_path / "policy.json",
    )
    assert executor.check_pre_click_drift(snap, 600, 455, sim.render()) is None


@pytest.mark.unit
def test_check_pre_click_drift_local_coord_translation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 check_pre_click_drift 将屏幕物理坐标精确换算为相对于目标矩形的局部像素坐标。"""
    sim = build_standard_scenarios()["popup_drift_scenario"]
    _, _, executor, _ = _mount_sim_env(monkeypatch, tmp_path, sim)

    # 构造带偏移窗口 rect (1000, 500) -> 200x160 局部图像
    before_img = Image.new("RGB", (200, 160), (240, 240, 240))
    after_img = Image.new("RGB", (200, 160), (240, 240, 240))
    # 仅在局部坐标 (150, 120) 附近绘制色块变化，对应物理坐标 (1150, 620)
    for x in range(130, 175):
        for y in range(100, 145):
            after_img.putpixel((x, y), (220, 20, 40))

    snap = ObservationSnapshot(
        observation_id="obs_offset_1",
        created_at=0.0,
        expires_at=9999.0,
        target="hwnd:2002",
        target_rect=Rect(1000, 500, 1200, 660),
        foreground_hwnd=2002,
        foreground_process="msedge.exe",
        foreground_title="Shop",
        target_hwnd=2002,
        reference_image=before_img,
    )

    # 点击远离变化区域的位置 (1020, 520) -> 局部 (20, 20)，应判定未漂移
    clean_res = executor.check_pre_click_drift(snap, 1020, 520, after_img)
    assert clean_res is not None
    assert clean_res.allow is True
    assert clean_res.stale is False

    # 点击变化区域内部 (1150, 620) -> 局部 (150, 120)，应命中漂移拦截
    drift_res = executor.check_pre_click_drift(snap, 1150, 620, after_img)
    assert drift_res is not None
    assert drift_res.allow is False
    assert drift_res.stale is True


@pytest.mark.unit
def test_notepad_workflow_frame_history_dedup_and_jpeg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """联动 SimDesktop notepad_workflow：记录多步状态切换、同状态去重、并可通过 JPEG 还原有效图像。"""
    sim = build_standard_scenarios()["notepad_workflow"]
    fh_store = FrameHistoryStore(
        max_pages=16,
        ttl_sec=600.0,
        same_page_threshold=0.004,
        luma_delta=4,
    )
    _, observer, executor, _ = _mount_sim_env(
        monkeypatch, tmp_path, sim, frame_history=fh_store
    )
    assert observer.frame_history is fh_store

    # Step 1: desktop 状态观测，连续采样两次应去重为 1 页
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 1

    # Step 2: 点击桌面图标进入 notepad_open
    assert sim.dispatch("click", x=120, y=150).state == "notepad_open"
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 2

    # Step 3: 输入文本进入 notepad_edited
    assert sim.dispatch("type_text_at", x=300, y=220, text="hello sayhand").state == "notepad_edited"
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 3

    # Step 4: 点击保存进入 notepad_saved
    assert sim.dispatch("click", x=240, y=100).state == "notepad_saved"
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 4

    # 同一状态再次观测应原地去重而非新增第 5 页
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 4

    pages = observer.list_frame_history(limit=8)
    assert len(pages) == 4
    titles = [p["title"] for p in pages]
    assert titles == [
        "Desktop",
        "Untitled - Notepad",
        "*Untitled - Notepad",
        "notes.txt - Notepad",
    ]

    # 验证 get_frame_history_jpeg / get_page_jpeg 能还原有效图像
    for page in pages:
        raw_jpeg = observer.get_frame_history_jpeg(page["page_id"])
        assert raw_jpeg is not None
        assert raw_jpeg == fh_store.get_page_jpeg(page["page_id"])
        with Image.open(io.BytesIO(raw_jpeg)) as restored:
            assert restored.width > 0 and restored.height > 0
            assert restored.getpixel((0, 0)) is not None

    # 校验 get_telemetry() 反映真实归档页数
    tel = executor.get_telemetry()
    assert tel["sayhand_guards"]["frame_history_enabled"] is True
    assert tel["sayhand_guards"]["frame_history_pages"] == 4

    # 关闭 frame_history_enabled 并落盘后，再次观测新画面不会归档新帧
    clear_policy_cache()
    save_policy_config(
        PolicyConfig(
            visual_indicator=False,
            ambient_hud=False,
            hot_cache_enabled=False,
            ui_settle_enabled=False,
            ocr_fallback="off",
            frame_history_enabled=False,
        ),
        path=tmp_path / "policy.json",
    )
    sim._render_cache.clear()
    sim._states["notepad_saved"].blocks.append(
        (sim._states["notepad_saved"].blocks[0][0], (220, 38, 38))
    )
    observer.observe(target="screen", include_uia=False, include_screenshot=True, ocr_fallback="off")
    assert fh_store.stats()["pages"] == 4


@pytest.mark.unit
def test_pure_uia_observe_never_captures_image_or_archives_history(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """严格约束验证：纯 UIA 观测不采集图像，不触发额外截图，snap.reference_image 为 None。"""
    sim = build_standard_scenarios()["notepad_workflow"]
    _, observer, _, _ = _mount_sim_env(monkeypatch, tmp_path, sim)

    dummy_node = UiaNode(
        ref_id="e1",
        role="Button",
        name="Notepad",
        automation_id="btn_notepad",
        bbox=[62.5, 138.9, 148.4, 291.7],
        center=[105.5, 215.3],
        physical_rect=Rect(80, 100, 190, 210),
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )
    monkeypatch.setattr("agyuse.observer.capture_uia_tree", lambda **_kw: ([dummy_node], False))

    def _fail_mss() -> Any:
        raise AssertionError("纯 UIA 观测路径严禁触发 mss 截图")

    monkeypatch.setattr("agyuse.observer.mss.MSS", _fail_mss)
    payload, jpeg_bytes = observer.observe(
        target="screen",
        include_uia=True,
        include_screenshot=False,
        ocr_fallback="off",
    )
    assert jpeg_bytes is None
    snap = observer._store.get(payload["observation_id"])
    assert snap is not None
    assert snap.reference_image is None
    assert observer.frame_history.stats()["pages"] == 0


@pytest.mark.unit
def test_pointer_lease_borrow_compensates_user_motion_and_restores(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 PointerLease 在借用窗口内累加用户物理位移，退出时精准归位并同步遥测状态。"""
    sim = build_standard_scenarios()["notepad_workflow"]
    _, _, executor, _ = _mount_sim_env(monkeypatch, tmp_path, sim)

    cursor = {"pos": (320, 240)}

    def _get_cursor() -> tuple[int, int]:
        return cursor["pos"]

    def _set_cursor(x: int, y: int) -> None:
        cursor["pos"] = (x, y)

    lease = executor.pointer_lease
    assert lease.state == LeaseState.FREE
    assert executor.get_telemetry()["sayhand_guards"]["pointer_lease_active"] is False

    with lease.borrow(_get_cursor, _set_cursor, max_duration_sec=2.0) as origin:
        assert origin == (320, 240)
        assert lease.state == LeaseState.BORROWED
        assert executor.get_telemetry()["sayhand_guards"]["pointer_lease_active"] is True

        # Agent 将指针移动到目标点并执行点击
        _set_cursor(800, 500)
        assert sim.dispatch("click", x=120, y=150).state == "notepad_open"

        # 借用期间用户物理移动 (+35, -15) 两次，应拦截透传并累加补偿到 home
        v1 = lease.on_user_move(20, -5)
        v2 = lease.on_user_move(15, -10)
        assert v1.hide is True and v1.warp_to is None
        assert v2.hide is True and v2.warp_to is None
        assert lease.home() == (355, 225)

    # 退出上下文后应准确归位至 (320+35, 240-15) = (355, 225)
    assert cursor["pos"] == (355, 225)
    assert lease.state == LeaseState.FREE
    assert executor.get_telemetry()["sayhand_guards"]["pointer_lease_active"] is False


@pytest.mark.unit
def test_executor_repeat_click_feedback_and_telemetry_contract(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """验证 ActionExecutor.record_click_feedback、只读属性与 get_telemetry() 向后兼容契约。"""
    sim = build_standard_scenarios()["notepad_workflow"]
    _, _, executor, _ = _mount_sim_env(monkeypatch, tmp_path, sim)

    # 验证只读属性不可写
    for attr in ("pointer_lease", "drift_guard", "repeat_clicks"):
        assert getattr(executor, attr) is not None
        with pytest.raises(AttributeError):
            setattr(executor, attr, None)

    # 第 1 次无变化：计数为 1，暂无告警
    h1 = executor.record_click_feedback("btn_save", 240, 100, visual_changed=False)
    assert h1.same_spot_count == 1
    assert h1.no_effect_streak == 1
    assert h1.warning is None

    # 连续第 2 次无变化：产生中文纠偏告警
    h2 = executor.record_click_feedback("btn_save", 242, 101, visual_changed=False)
    assert h2.same_spot_count == 2
    assert h2.no_effect_streak == 2
    assert h2.warning is not None and "连续点击" in h2.warning

    # 产生真实视觉变化后，连续无变化计数与告警立即重置
    h3 = executor.record_click_feedback("btn_save", 240, 100, visual_changed=True)
    assert h3.same_spot_count == 3
    assert h3.no_effect_streak == 0
    assert h3.warning is None

    # 验证 get_telemetry() 保留全部原有字段且新增 sayhand_guards 摘要
    tel = executor.get_telemetry()
    assert set(["act_count", "last_act_ms", "avg_act_ms", "peak_actions_per_min"]) <= set(tel.keys())
    assert isinstance(tel["act_count"], int)
    assert isinstance(tel["last_act_ms"], float)
    assert isinstance(tel["avg_act_ms"], float)
    assert isinstance(tel["peak_actions_per_min"], float)

    guards = tel["sayhand_guards"]
    assert guards["pointer_lease_enabled"] is True
    assert guards["pointer_lease_active"] is False
    assert guards["pre_click_drift_guard"] is True
    assert guards["frame_history_enabled"] is True
