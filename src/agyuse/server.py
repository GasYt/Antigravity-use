"""AGYUse MCP Server 入口：基于 mcp 2.x MCPServer (Stdio) 暴露 5 个桌面操控工具。"""

from __future__ import annotations

import atexit
import json
import sys
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from agyuse.dpi import enable_dpi_awareness

# 最先锁定高 DPI 感知，再加载 UIA 与 MCP 组件
enable_dpi_awareness()

from mcp.server.mcpserver import Image, MCPServer  # noqa: E402,I001
from mcp.types import ToolAnnotations  # noqa: E402,I001

from agyuse.config import (  # noqa: E402,I001
    VALID_SPEED_PROFILES,
    SpeedProfile,
    get_audit_log_path,
    load_policy_config,
    normalize_process_name,
    save_policy_config,
)
from agyuse.console_app import (  # noqa: E402,I001
    CONSOLE_APP_URI,
    CONSOLE_MIME_TYPE,
    CONSOLE_PANE_META,
    build_console_state,
    get_console_app_html,
)
from agyuse.dpi import get_monitor_for_hwnd, list_monitors, rect_to_norm  # noqa: E402,I001
from agyuse.executor import ActionExecutor, ActionRequest  # noqa: E402,I001
from agyuse.failsafe import FailsafeMonitor  # noqa: E402,I001
from agyuse.hot_state import HotObservationCache  # noqa: E402,I001
from agyuse.observer import ObservationStore, Observer  # noqa: E402,I001
from agyuse.pip_overlay import create_platform_pip_overlay  # noqa: E402,I001
from agyuse.policy import (  # noqa: E402,I001
    PolicyEngine,
    get_window_info,
    list_top_windows,
)
from agyuse.scope_pin import ScopePinManager  # noqa: E402,I001


class _NoopOverlay:
    """非目标平台或模块未就绪时的空 HUD/光标兜底实现。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def show(self, *args: Any, **kwargs: Any) -> None:
        pass

    def hide(self) -> None:
        pass

    def clear(self) -> None:
        pass

    def release(self) -> None:
        pass

    def close(self) -> None:
        pass

    @property
    def items(self) -> list[Any]:
        return []

    def is_visible(self) -> bool:
        return False

    def is_capture_excluded(self) -> bool:
        return True

    def suspend_for_capture(self) -> None:
        pass

    def resume_after_capture(self) -> None:
        pass

    def move_to(self, *args: Any, **kwargs: Any) -> None:
        pass

    def move_immediate(self, *args: Any, **kwargs: Any) -> None:
        pass


if sys.platform == "darwin":
    try:
        from agyuse.macos_overlay import (  # noqa: E402,I001
            MacOSAgentCursorOverlay as _PlatformCursorOverlay,
            MacOSAnnotationOverlay as _PlatformAnnotationOverlay,
            MacOSOverlayHUD as _PlatformOverlayHUD,
            hide_agent_cursor_macos as hide_agent_cursor,
        )
    except ImportError:
        _PlatformOverlayHUD = _NoopOverlay  # type: ignore[assignment,misc]
        _PlatformCursorOverlay = _NoopOverlay  # type: ignore[assignment,misc]
        _PlatformAnnotationOverlay = _NoopOverlay  # type: ignore[assignment,misc]

        def hide_agent_cursor() -> None:
            pass

    try:
        from agyuse.macos_quartz import release_all_inputs_macos as release_all_inputs  # noqa: E402,I001
    except ImportError:

        def release_all_inputs() -> None:
            pass
elif sys.platform == "win32":
    from agyuse.annotation_overlay import (  # noqa: E402,I001
        AnnotationOverlay as _PlatformAnnotationOverlay,
    )
    from agyuse.input_win32 import release_all_inputs  # noqa: E402,I001
    from agyuse.overlay_hud import DesktopOverlayHUD as _PlatformOverlayHUD  # noqa: E402,I001
    from agyuse.visual_indicator import (  # noqa: E402,I001
        AgentCursorOverlay as _PlatformCursorOverlay,
        hide_agent_cursor,
    )
else:
    _PlatformOverlayHUD = _NoopOverlay  # type: ignore[assignment,misc]
    _PlatformCursorOverlay = _NoopOverlay  # type: ignore[assignment,misc]
    _PlatformAnnotationOverlay = _NoopOverlay  # type: ignore[assignment,misc]

    def hide_agent_cursor() -> None:
        pass

    def release_all_inputs() -> None:
        pass


ActionType = Literal[
    "click",
    "double_click",
    "right_click",
    "middle_click",
    "move",
    "drag",
    "scroll",
    "type",
    "type_text_at",
    "key",
    "hotkey",
    "wait",
    "focus_window",
    "long_press",
    "long_press_at",
    "swipe",
    "go_back",
    "go_forward",
    "annotate",
    "clear_annotations",
]


class BatchStepModel(BaseModel):
    """computer_batch 单步动作参数模型。"""

    action: ActionType
    ref_id: str | None = None
    x: float | None = None
    y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    coord_space: Literal["norm_1000", "physical"] = "norm_1000"
    text: str | None = None
    keys: list[str] | None = None
    input_method: Literal["auto", "uia", "unicode", "paste"] = "auto"
    scroll_dy: int = 0
    scroll_dx: int = 0
    wait_ms: int = Field(default=500, ge=0, le=10000)
    target_process: str | None = None
    target_title: str | None = None
    target_hwnd: int | None = None
    clear_before_typing: bool = False
    press_enter: bool = False
    duration_ms: int | None = None
    direction: Literal["up", "down", "left", "right"] | None = None
    magnitude: int | None = None
    annotate_style: Literal["aurora", "step", "confirm", "laser_ring"] = "aurora"
    annotate_label: str | None = None
    annotate_step: int | None = None
    annotate_box: list[float] | None = None
    match_name: str | None = None
    match_role: str | None = None
    match_automation_id: str | None = None
    wait_appear_ms: int = Field(default=1200, ge=0, le=10000)
    speed_profile: SpeedProfile | None = None
    expect_window_title: str | None = None
    expect_node_name: str | None = None


_hud = _PlatformOverlayHUD(idle_hide_sec=12.0)
_cursor_overlay = _PlatformCursorOverlay()
_annotation_overlay = _PlatformAnnotationOverlay()
try:
    _pip_overlay: Any = create_platform_pip_overlay()
except Exception:
    _pip_overlay = _NoopOverlay()
_hot_cache = HotObservationCache()


def _cleanup_overlays() -> None:
    for overlay in (_pip_overlay, _annotation_overlay, _cursor_overlay, _hud):
        try:
            overlay.close()
        except Exception:
            pass
    try:
        _hot_cache.close()
    except Exception:
        pass


atexit.register(_cleanup_overlays)


def _on_failsafe_trip() -> None:
    release_all_inputs()
    for overlay in (_pip_overlay, _annotation_overlay, _cursor_overlay):
        try:
            overlay.hide()
        except Exception:
            pass
    hide_agent_cursor()
    _hud.hide()


_failsafe = FailsafeMonitor(on_trip_release_inputs=_on_failsafe_trip)
_store = ObservationStore(max_entries=20, default_ttl_sec=30.0, persist_to_disk=True)
_policy = PolicyEngine()
_observer = Observer(
    store=_store,
    failsafe=_failsafe,
    hud=_hud,
    cursor_overlay=_cursor_overlay,
    annotation_overlay=_annotation_overlay,
    hot_cache=_hot_cache,
    pip_overlay=_pip_overlay,
)
_executor = ActionExecutor(
    store=_store,
    observer=_observer,
    policy=_policy,
    failsafe=_failsafe,
    hud=_hud,
    cursor_overlay=_cursor_overlay,
    annotation_overlay=_annotation_overlay,
    hot_cache=_hot_cache,
    pip_overlay=_pip_overlay,
)


@asynccontextmanager
async def _lifespan(_server: MCPServer):
    _failsafe.start()
    try:
        yield
    finally:
        hide_agent_cursor()
        _cleanup_overlays()
        _failsafe.stop()


mcp = MCPServer(
    name="agyuse_mcp",
    instructions=(
        "AGYUse 极速桌面操控 (Win/Mac): "
        "1) 起手同回合并行调 computer_windows(include_minimized=True) 与目标 computer_observe；"
        "2) 凡 ≥2 步操作必须合并为单次 computer_batch(speed_profile='fast', observe_after=True, include_screenshot=True)，严禁拆成多次 computer_act；"
        "3) 自绘/IM窗口(如微信/Qt)用 ocr_fallback='always' 并置前(foreground)或用 Ctrl+F 搜索直达；"
        "4) 汇报前必须核验截图确认真实生效，结束调 computer_policy(op='release_hud')。"
    ),
    lifespan=_lifespan,
)


def _dumps(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _format_result(payload: dict[str, Any], jpeg_bytes: bytes | None) -> Any:
    text = _dumps(payload)
    if jpeg_bytes is not None:
        return [text, Image(data=jpeg_bytes, format="jpeg")]
    return text


@mcp.resource(
    CONSOLE_APP_URI,
    name="agyuse_console",
    title="AGYUse 控制台",
    description="原生 Antigravity MCP App 侧边栏安全策略、靶向围栏与实时审计控制台。",
    mime_type=CONSOLE_MIME_TYPE,
)
def agyuse_console_resource() -> str:
    """提供零外部 CDN、严格符合 MCP Apps CSP 的侧边栏控制台单文件 HTML。"""
    return get_console_app_html()


PolicyOp = Literal[
    "get",
    "allow_process",
    "remove_process",
    "set_confirm_mode",
    "set_protect_host_app",
    "set_auto_approve_confirm_tier",
    "set_visual_indicator",
    "set_ambient_hud",
    "set_pip_preview",
    "set_auto_focus_target",
    "release_hud",
    "set_confirm_title_keywords",
    "set_failsafe_hotkey",
    "reset_failsafe",
    "pin_target",
    "unpin_target",
]


@mcp.tool(
    annotations=ToolAnnotations(
        title="观测桌面与窗口",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def computer_observe(
    target: str = "screen",
    include_uia: bool = True,
    include_screenshot: bool = False,
    auto_screenshot_on_sparse_uia: bool = False,
    annotate_uia: bool = False,
    max_uia_nodes: int = 50,
    image_max_dim: int = 960,
    compact: bool = True,
    crop_box: Annotated[
        list[float] | None,
        Field(
            default=None,
            description="局部原图裁剪框 [x1, y1, x2, y2]，单位为 norm_1000 (0..1000)。",
        ),
    ] = None,
    diff: bool = True,
    ocr_fallback: Annotated[
        Literal["auto", "always", "off"] | None,
        Field(
            default=None,
            description="原生离线 OCR 兜底策略：auto(UIA 稀疏时自动启用)/always/off。",
        ),
    ] = None,
) -> Any:
    """观测桌面/窗口（支持 hwnd:N / process:app.exe / active_window / screen、crop_box 局部裁剪与 diff 差分）。对微信/QQ/飞书/Qt/Canvas 等外框有 UIA 但内部自绘的应用，请传 ocr_fallback='always' 与 include_screenshot=True；观测系统托盘请用 target='screen' 配合右下角 crop_box。"""
    clamped_dim = max(240, min(1920, int(image_max_dim)))
    payload, jpeg_bytes = _observer.observe(
        target=target,
        include_uia=include_uia,
        include_screenshot=include_screenshot,
        auto_screenshot_on_sparse_uia=auto_screenshot_on_sparse_uia,
        annotate_uia=annotate_uia,
        max_uia_nodes=max_uia_nodes,
        image_max_dim=clamped_dim,
        compact=compact,
        crop_box=crop_box,
        diff=diff,
        ocr_fallback=ocr_fallback,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool(
    annotations=ToolAnnotations(
        title="单步桌面操作",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
def computer_act(
    observation_id: str,
    action: ActionType,
    ref_id: str | None = None,
    x: float | None = None,
    y: float | None = None,
    to_x: float | None = None,
    to_y: float | None = None,
    coord_space: Literal["norm_1000", "physical"] = "norm_1000",
    text: str | None = None,
    keys: list[str] | None = None,
    input_method: Literal["auto", "uia", "unicode", "paste"] = "auto",
    scroll_dy: int = 0,
    scroll_dx: int = 0,
    wait_ms: int = 500,
    target_process: str | None = None,
    target_title: str | None = None,
    target_hwnd: int | None = None,
    clear_before_typing: bool = False,
    press_enter: bool = False,
    duration_ms: int | None = None,
    direction: Literal["up", "down", "left", "right"] | None = None,
    magnitude: int | None = None,
    annotate_style: Literal["aurora", "step", "confirm", "laser_ring"] = "aurora",
    annotate_label: str | None = None,
    annotate_step: int | None = None,
    annotate_box: list[float] | None = None,
    match_name: str | None = None,
    match_role: str | None = None,
    match_automation_id: str | None = None,
    wait_appear_ms: int = 1200,
    speed_profile: SpeedProfile | None = None,
    expect_window_title: str | None = None,
    expect_node_name: str | None = None,
    allow_focus_change: bool = False,
    observe_after: bool = False,
    include_screenshot: bool = False,
    background_mode: Literal["auto", "background", "foreground"] = "auto",
    safety_acknowledgement: bool = False,
) -> Any:
    """[单步微调工具] 执行单个原子动作。注意：若后续有紧邻步骤（如点击后立即输入发送、展开菜单后点击子项），请改用 computer_batch 一次完成。"""
    req = ActionRequest(
        action=action,
        ref_id=ref_id,
        x=x,
        y=y,
        to_x=to_x,
        to_y=to_y,
        coord_space=coord_space,
        text=text,
        keys=keys,
        input_method=input_method,
        scroll_dy=scroll_dy,
        scroll_dx=scroll_dx,
        wait_ms=wait_ms,
        target_process=target_process,
        target_title=target_title,
        target_hwnd=target_hwnd,
        clear_before_typing=clear_before_typing,
        press_enter=press_enter,
        duration_ms=duration_ms,
        direction=direction,
        magnitude=magnitude,
        annotate_style=annotate_style,
        annotate_label=annotate_label,
        annotate_step=annotate_step,
        annotate_box=annotate_box,
        match_name=match_name,
        match_role=match_role,
        match_automation_id=match_automation_id,
        wait_appear_ms=wait_appear_ms,
        speed_profile=speed_profile,
        expect_window_title=expect_window_title,
        expect_node_name=expect_node_name,
    )
    payload, jpeg_bytes = _executor.execute_action(
        observation_id=observation_id,
        req=req,
        allow_focus_change=allow_focus_change,
        observe_after=observe_after,
        include_screenshot=include_screenshot,
        background_mode=background_mode,
        safety_acknowledgement=safety_acknowledgement,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool(
    annotations=ToolAnnotations(
        title="批量执行桌面操作",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
def computer_batch(
    observation_id: str,
    steps: Annotated[
        list[BatchStepModel],
        Field(min_length=1, max_length=12, description="顺序执行的动作列表（1–12 步）。"),
    ],
    allow_focus_change: bool = False,
    observe_after: bool = True,
    include_screenshot: bool = False,
    background_mode: Literal["auto", "background", "foreground"] = "auto",
    safety_acknowledgement: bool = False,
) -> Any:
    """[首选主力工具] 单批顺序执行 1–12 步桌面操作（推荐多步连招如 focus_window + 点击/快捷键搜索 + type_text_at + 回车一次性完成，设 speed_profile='fast' 与 include_screenshot=True 闭环校验，消除多轮往返延迟）。"""
    reqs = [
        ActionRequest(
            action=s.action,
            ref_id=s.ref_id,
            x=s.x,
            y=s.y,
            to_x=s.to_x,
            to_y=s.to_y,
            coord_space=s.coord_space,
            text=s.text,
            keys=s.keys,
            input_method=s.input_method,
            scroll_dy=s.scroll_dy,
            scroll_dx=s.scroll_dx,
            wait_ms=s.wait_ms,
            target_process=s.target_process,
            target_title=s.target_title,
            target_hwnd=s.target_hwnd,
            clear_before_typing=s.clear_before_typing,
            press_enter=s.press_enter,
            duration_ms=s.duration_ms,
            direction=s.direction,
            magnitude=s.magnitude,
            annotate_style=s.annotate_style,
            annotate_label=s.annotate_label,
            annotate_step=s.annotate_step,
            annotate_box=s.annotate_box,
            match_name=s.match_name,
            match_role=s.match_role,
            match_automation_id=s.match_automation_id,
            wait_appear_ms=s.wait_appear_ms,
            speed_profile=s.speed_profile,
            expect_window_title=s.expect_window_title,
            expect_node_name=s.expect_node_name,
        )
        for s in steps
    ]
    payload, jpeg_bytes = _executor.execute_batch(
        observation_id=observation_id,
        steps=reqs,
        allow_focus_change=allow_focus_change,
        observe_after=observe_after,
        include_screenshot=include_screenshot,
        background_mode=background_mode,
        safety_acknowledgement=safety_acknowledgement,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool(
    annotations=ToolAnnotations(
        title="枚举显示器与窗口",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
def computer_windows(
    include_minimized: bool = False,
    process_filter: str | None = None,
) -> str:
    """枚举显示器与可见顶层窗口。"""
    monitors = list_monitors()
    windows = list_top_windows(include_minimized=include_minimized, process_filter=process_filter)
    win_list = []
    for w in windows:
        tier = _policy.classify_process(w.process, w.is_elevated)
        mon = get_monitor_for_hwnd(w.hwnd, monitors)
        bbox_norm = rect_to_norm(w.rect, mon.physical_rect)
        entry = w.to_dict(policy_tier=tier, bbox_norm=bbox_norm)
        entry["monitor_id"] = mon.id
        win_list.append(entry)

    return _dumps(
        {
            "monitors": [m.to_dict() for m in monitors],
            "windows": win_list,
            "failsafe": _failsafe.status(),
        }
    )


def _collect_telemetry() -> dict[str, Any]:
    """聚合 Observer、HotObservationCache 与 ActionExecutor 的性能遥测指标。"""
    obs_tel = _observer.get_telemetry() if hasattr(_observer, "get_telemetry") else {}
    act_tel = _executor.get_telemetry() if hasattr(_executor, "get_telemetry") else {}
    return {
        **(obs_tel if isinstance(obs_tel, dict) else {}),
        **(act_tel if isinstance(act_tel, dict) else {}),
    }


def _build_policy_console_payload(
    cfg: Any,
    *,
    op_name: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构建兼容历史字段与 MCP App 侧边栏控制台全量状态的结构化返回载荷。"""
    policy_path = getattr(_policy, "_config_path", None)
    audit_path = getattr(_policy, "_audit_path", None) or get_audit_log_path()
    pin_path = (policy_path.parent / "scope_pin.json") if policy_path is not None else None
    pin_status = ScopePinManager(path=pin_path).status()

    fs_raw = _failsafe.status()
    fs_for_console = {
        **fs_raw,
        "human_yield_active": bool(
            fs_raw.get("human_yield_active") or fs_raw.get("human_yielded")
        ),
        "human_yield_reason": fs_raw.get("human_yield_reason") or fs_raw.get("yield_reason", ""),
    }

    win_dicts: list[dict[str, Any]] = []
    try:
        for w in list_top_windows(include_minimized=False):
            tier = _policy.classify_process(w.process, w.is_elevated)
            win_dicts.append(w.to_dict(policy_tier=tier))
    except Exception:
        win_dicts = []

    macos_perms: dict[str, bool] | None = None
    if sys.platform == "darwin":
        try:
            from agyuse import macos_quartz

            macos_perms = macos_quartz.check_macos_permissions()
        except ImportError:
            macos_perms = {
                "accessibility": False,
                "screen_recording": False,
            }

    raw_policy_dict: dict[str, Any] = {
        "platform": sys.platform,
        "allowlist": cfg.allowlist,
        "confirm_required": cfg.confirm_required,
        "host_processes": cfg.host_processes,
        "protect_host_app": cfg.protect_host_app,
        "auto_approve_confirm_tier": cfg.auto_approve_confirm_tier,
        "confirm_mode": cfg.confirm_mode,
        "confirm_hotkeys": cfg.confirm_hotkeys,
        "confirm_title_keywords": cfg.confirm_title_keywords,
        "confirm_control_keywords": getattr(cfg, "confirm_control_keywords", []),
        "speed_profile": getattr(cfg, "speed_profile", "balanced"),
        "visual_indicator": cfg.visual_indicator,
        "ambient_hud": cfg.ambient_hud,
        "pip_preview": cfg.pip_preview,
        "ocr_fallback": cfg.ocr_fallback,
        "hot_cache_enabled": cfg.hot_cache_enabled,
        "hot_cache_max_age_sec": cfg.hot_cache_max_age_sec,
        "ui_settle_enabled": cfg.ui_settle_enabled,
        "ui_settle_max_ms": cfg.ui_settle_max_ms,
        "auto_focus_target": cfg.auto_focus_target,
        "failsafe_hotkey": cfg.failsafe_hotkey,
        "failsafe_corner": cfg.failsafe_corner,
        "human_yield_enabled": cfg.human_yield_enabled,
        "human_keyboard_yield_enabled": getattr(cfg, "human_keyboard_yield_enabled", True),
        "human_yield_threshold_px": cfg.human_yield_threshold_px,
        "human_yield_grace_ms": cfg.human_yield_grace_ms,
        "failsafe_esc_mode": cfg.failsafe_esc_mode,
        "esc_double_tap_ms": cfg.esc_double_tap_ms,
    }
    if macos_perms is not None:
        raw_policy_dict["macos_permissions"] = macos_perms

    telemetry_data = _collect_telemetry()
    console_state = build_console_state(
        policy_data=raw_policy_dict,
        failsafe_status=fs_for_console,
        pin_status=pin_status,
        windows=win_dicts,
        audit_log_path=audit_path,
        telemetry=telemetry_data,
    )

    payload: dict[str, Any] = {
        "ok": True,
        **raw_policy_dict,
        "version": console_state["version"],
        "generated_at": console_state["generated_at"],
        "policy": console_state["policy"],
        "failsafe": {**fs_raw, **console_state["failsafe"]},
        "pin": console_state["pin"],
        "windows": console_state["windows"],
        "audit_entries": console_state["audit_entries"],
        "audit_count": console_state["audit_count"],
        "telemetry": console_state["telemetry"],
        "recent_audit": console_state["audit_entries"],
        "audit_log_path": str(audit_path),
    }
    if op_name is not None:
        payload["op"] = op_name
    if extra:
        payload.update(extra)
    if macos_perms is not None:
        payload["macos_permissions"] = macos_perms
    return payload


@mcp.tool(
    annotations=ToolAnnotations(
        title="管理安全策略与 HUD",
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    ),
    meta=CONSOLE_PANE_META,
)
def computer_policy(
    op: Annotated[
        PolicyOp,
        Field(description="策略操作类型（默认 get 返回控制台全量状态）。"),
    ] = "get",
    process_name: str | None = None,
    confirm_mode: Literal["balanced", "strict"] | None = None,
    enabled: bool | None = None,
    keywords: list[str] | None = None,
    failsafe_hotkey: Literal["esc", "ctrl+alt+esc", "none"] | None = None,
    reason: str | None = None,
    target_hwnd: int | None = None,
    target_title: str | None = None,
    speed_profile: SpeedProfile | None = None,
    control_keywords: list[str] | None = None,
) -> str:
    """查询或管理策略（白名单/宿主保护/HUD/PiP 预览/@App 靶向围栏/自动聚焦/Failsafe）。"""
    policy_path = getattr(_policy, "_config_path", None)
    pin_path = (policy_path.parent / "scope_pin.json") if policy_path is not None else None
    pin_mgr = ScopePinManager(path=pin_path)
    cfg = load_policy_config(policy_path)

    def _invalid_policy_arg(error_msg: str, target_hint: str = "") -> str:
        """记录策略参数校验失败审计日志并返回统一错误 JSON。"""
        detail = f"{error_msg}: {target_hint}" if target_hint else error_msg
        _policy.write_audit_log(
            "computer_policy", op, None, False, "policy_invalid_arg", detail
        )
        return _dumps({"ok": False, "error": error_msg})

    def _apply_optional_extensions() -> str | None:
        """应用可选 speed_profile 与 control_keywords 扩展配置，非法参数返回错误 JSON 字符串。"""
        changed = False
        if speed_profile is not None:
            if not isinstance(speed_profile, str):
                return _invalid_policy_arg(
                    "speed_profile 必须为 deliberate、balanced 或 fast",
                    type(speed_profile).__name__,
                )
            sp_norm = speed_profile.strip().lower()
            if sp_norm not in VALID_SPEED_PROFILES:
                return _invalid_policy_arg(
                    "speed_profile 必须为 deliberate、balanced 或 fast",
                    str(speed_profile),
                )
            cfg.speed_profile = sp_norm
            changed = True
        if control_keywords is not None:
            if not isinstance(control_keywords, (list, tuple, set)) or not all(
                isinstance(k, str) for k in control_keywords
            ):
                return _invalid_policy_arg(
                    "control_keywords 必须为字符串列表",
                    type(control_keywords).__name__,
                )
            cfg.confirm_control_keywords = [
                k.strip().lower() for k in control_keywords if k.strip()
            ]
            changed = True
        if changed:
            save_policy_config(cfg, path=policy_path)
        return None

    if op == "get":
        if speed_profile is None and control_keywords is None:
            return _dumps(_build_policy_console_payload(cfg))
        err_json = _apply_optional_extensions()
        if err_json is not None:
            return err_json
        _policy.write_audit_log(
            "computer_policy",
            "get",
            None,
            True,
            "policy",
            reason or f"speed_profile={cfg.speed_profile}",
        )
        return _dumps(_build_policy_console_payload(cfg, op_name="get"))

    if op == "allow_process":
        ok_proc, proc_or_err = _policy.validate_allow_process(process_name or "")
        if not ok_proc:
            return _invalid_policy_arg(proc_or_err, (process_name or "").strip())
        proc = proc_or_err
        if proc not in cfg.allowlist:
            cfg.allowlist.append(proc)
        if proc in cfg.confirm_required:
            cfg.confirm_required = [p for p in cfg.confirm_required if p != proc]
        save_policy_config(cfg, path=policy_path)
    elif op == "remove_process":
        proc = normalize_process_name(process_name or "")
        if not proc:
            return _invalid_policy_arg("缺少 process_name")
        cfg.allowlist = [p for p in cfg.allowlist if p != proc]
        save_policy_config(cfg, path=policy_path)
    elif op == "set_confirm_mode":
        if confirm_mode not in ("balanced", "strict"):
            return _invalid_policy_arg("confirm_mode 必须为 balanced 或 strict")
        cfg.confirm_mode = confirm_mode
        save_policy_config(cfg, path=policy_path)
    elif op == "set_protect_host_app":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.protect_host_app = bool(enabled)
        save_policy_config(cfg, path=policy_path)
    elif op == "set_auto_approve_confirm_tier":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.auto_approve_confirm_tier = bool(enabled)
        save_policy_config(cfg, path=policy_path)
    elif op == "set_visual_indicator":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.visual_indicator = bool(enabled)
        save_policy_config(cfg, path=policy_path)
        if not cfg.visual_indicator:
            _cursor_overlay.hide()
            hide_agent_cursor()
    elif op == "set_ambient_hud":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.ambient_hud = bool(enabled)
        save_policy_config(cfg, path=policy_path)
        if not cfg.ambient_hud:
            _hud.hide()
    elif op == "set_pip_preview":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.pip_preview = bool(enabled)
        save_policy_config(cfg, path=policy_path)
        if not cfg.pip_preview:
            _pip_overlay.hide()
    elif op == "set_auto_focus_target":
        if enabled is None:
            return _invalid_policy_arg("缺少 enabled 布尔值")
        cfg.auto_focus_target = bool(enabled)
        save_policy_config(cfg, path=policy_path)
    elif op == "release_hud":
        _pip_overlay.release()
        _annotation_overlay.release()
        _cursor_overlay.release()
        hide_agent_cursor()
        _hud.release()
        _policy.write_audit_log("computer_policy", "release_hud", None, True, "policy", reason or "")
        return _dumps(
            {
                "ok": True,
                "op": "release_hud",
                "hud_visible": _hud.is_visible(),
                "cursor_visible": _cursor_overlay.is_visible(),
                "annotation_visible": _annotation_overlay.is_visible(),
                "pip_visible": _pip_overlay.is_visible(),
            }
        )
    elif op == "set_confirm_title_keywords":
        if keywords is None:
            return _invalid_policy_arg("缺少 keywords 列表")
        cfg.confirm_title_keywords = list(keywords)
        save_policy_config(cfg, path=policy_path)
    elif op == "set_failsafe_hotkey":
        if failsafe_hotkey not in ("esc", "ctrl+alt+esc", "none"):
            return _invalid_policy_arg("failsafe_hotkey 无效")
        cfg.failsafe_hotkey = failsafe_hotkey
        save_policy_config(cfg, path=policy_path)
    elif op == "reset_failsafe":
        res = _failsafe.reset(reason or "manual reset via computer_policy")
        _policy.write_audit_log("computer_policy", "reset_failsafe", None, True, "policy", reason or "")
        compact_reset: dict[str, Any] = {
            "ok": True,
            "op": "reset_failsafe",
            **res,
            "failsafe": _failsafe.status(),
        }
        return _dumps(compact_reset)
    elif op == "pin_target":
        resolved_win = None
        if target_hwnd is not None and int(target_hwnd) > 0:
            try:
                resolved_win = get_window_info(int(target_hwnd))
            except Exception:
                resolved_win = None
        pin_proc = process_name or (resolved_win.process if resolved_win else "")
        pin_pid = resolved_win.pid if resolved_win else 0
        pin_title = target_title if target_title is not None else (resolved_win.title if resolved_win else "")
        try:
            pin_mgr.pin(
                hwnd=int(target_hwnd or 0),
                pid=pin_pid,
                process=pin_proc,
                title=pin_title,
            )
        except ValueError as exc:
            return _invalid_policy_arg(str(exc), str(target_hwnd or process_name or target_title or ""))
    elif op == "unpin_target":
        pin_mgr.unpin()

    if op not in ("release_hud", "reset_failsafe") and (
        speed_profile is not None or control_keywords is not None
    ):
        err_json = _apply_optional_extensions()
        if err_json is not None:
            return err_json

    _policy.write_audit_log(
        "computer_policy",
        op,
        None,
        True,
        "policy",
        reason or (process_name or (f"hwnd:{target_hwnd}" if target_hwnd else (target_title or ""))),
    )
    if op in ("allow_process", "remove_process"):
        norm_proc = normalize_process_name(process_name or "")
        compact_proc: dict[str, Any] = {
            "ok": True,
            "op": op,
            "process_name": norm_proc,
            "allowlist": cfg.allowlist,
            "failsafe": {"tripped": _failsafe.is_tripped()},
        }
        if speed_profile is not None:
            compact_proc["speed_profile"] = cfg.speed_profile
        if control_keywords is not None:
            compact_proc["confirm_control_keywords"] = cfg.confirm_control_keywords
        return _dumps(compact_proc)
    return _dumps(_build_policy_console_payload(cfg, op_name=op))


def main() -> None:
    """Stdio 模式启动 AGYUse MCP Server。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
