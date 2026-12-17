"""AGYUse MCP Server 入口：基于 mcp 2.x MCPServer (Stdio) 暴露 5 个桌面操控工具。"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, Literal

from pydantic import BaseModel, Field

from agyuse.dpi import enable_dpi_awareness

# 最先锁定高 DPI 感知，再加载 UIA 与 MCP 组件
enable_dpi_awareness()

from mcp.server.mcpserver import Image, MCPServer  # noqa: E402

from agyuse.config import (  # noqa: E402
    get_audit_log_path,
    load_policy_config,
    save_policy_config,
)
from agyuse.dpi import list_monitors, rect_to_norm  # noqa: E402
from agyuse.executor import ActionExecutor, ActionRequest  # noqa: E402
from agyuse.failsafe import FailsafeMonitor  # noqa: E402
from agyuse.input_win32 import release_all_inputs  # noqa: E402
from agyuse.observer import ObservationStore, Observer  # noqa: E402
from agyuse.policy import PolicyEngine, list_top_windows  # noqa: E402


class BatchStepModel(BaseModel):
    """computer_batch 单步动作参数模型。"""

    action: Literal[
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "hotkey",
        "wait",
        "focus_window",
    ]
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


_failsafe = FailsafeMonitor(on_trip_release_inputs=release_all_inputs)
_store = ObservationStore(max_entries=20, default_ttl_sec=30.0)
_policy = PolicyEngine()
_observer = Observer(store=_store, failsafe=_failsafe)
_executor = ActionExecutor(store=_store, observer=_observer, policy=_policy, failsafe=_failsafe)


@asynccontextmanager
async def _lifespan(_server: MCPServer):
    _failsafe.start()
    try:
        yield
    finally:
        _failsafe.stop()


mcp = MCPServer(
    name="agyuse_mcp",
    instructions=(
        "AGYUse Windows Computer Use MCP Server。"
        "交互前先调用 computer_observe 获取 observation_id 与 UIA 树；"
        "多步操作优先使用 computer_batch；遇到 UAC、锁屏或 Failsafe 立即停止交还用户。"
    ),
    lifespan=_lifespan,
)


def _format_result(payload: dict[str, Any], jpeg_bytes: bytes | None) -> Any:
    text = json.dumps(payload, ensure_ascii=False)
    if jpeg_bytes is not None:
        return [text, Image(data=jpeg_bytes, format="jpeg")]
    return text


@mcp.tool()
def computer_observe(
    target: str = "screen",
    include_uia: bool = True,
    include_screenshot: bool = False,
    auto_screenshot_on_sparse_uia: bool = True,
    annotate_uia: bool = False,
    max_uia_nodes: int = 120,
    image_max_dim: int = 1280,
) -> Any:
    """观测桌面 UIA 控件树并按需内联回传压缩截图，同时签发 observation_id 感知租约。"""
    payload, jpeg_bytes = _observer.observe(
        target=target,
        include_uia=include_uia,
        include_screenshot=include_screenshot,
        auto_screenshot_on_sparse_uia=auto_screenshot_on_sparse_uia,
        annotate_uia=annotate_uia,
        max_uia_nodes=max_uia_nodes,
        image_max_dim=image_max_dim,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool()
def computer_act(
    observation_id: str,
    action: Literal[
        "click",
        "double_click",
        "right_click",
        "middle_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "hotkey",
        "wait",
        "focus_window",
    ],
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
    allow_focus_change: bool = False,
    observe_after: bool = False,
    include_screenshot: bool = False,
) -> Any:
    """执行单步受控桌面交互（支持 ref_id 语义定位或 norm_1000 归一化坐标）。"""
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
    )
    payload, jpeg_bytes = _executor.execute_action(
        observation_id=observation_id,
        req=req,
        allow_focus_change=allow_focus_change,
        observe_after=observe_after,
        include_screenshot=include_screenshot,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool()
def computer_batch(
    observation_id: str,
    steps: list[BatchStepModel],
    allow_focus_change: bool = False,
    observe_after: bool = True,
    include_screenshot: bool = False,
) -> Any:
    """顺序执行最多 12 步动作并在结束后统一返回最新桌面观测（大幅降低往返延迟）。"""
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
        )
        for s in steps
    ]
    payload, jpeg_bytes = _executor.execute_batch(
        observation_id=observation_id,
        steps=reqs,
        allow_focus_change=allow_focus_change,
        observe_after=observe_after,
        include_screenshot=include_screenshot,
    )
    return _format_result(payload, jpeg_bytes)


@mcp.tool()
def computer_windows(
    include_minimized: bool = False,
    process_filter: str | None = None,
) -> str:
    """纯只读枚举显示器物理参数（含 DPI 缩放比）与当前可见顶层窗口及策略分级。"""
    monitors = list_monitors()
    primary_rect = monitors[0].physical_rect
    for m in monitors:
        if m.is_primary:
            primary_rect = m.physical_rect
            break

    windows = list_top_windows(include_minimized=include_minimized, process_filter=process_filter)
    win_list = []
    for w in windows:
        tier = _policy.classify_process(w.process, w.is_elevated)
        bbox_norm = rect_to_norm(w.rect, primary_rect)
        win_list.append(w.to_dict(policy_tier=tier, bbox_norm=bbox_norm))

    return json.dumps(
        {
            "monitors": [m.to_dict() for m in monitors],
            "windows": win_list,
            "failsafe": _failsafe.status(),
        },
        ensure_ascii=False,
    )


@mcp.tool()
def computer_policy(
    op: Literal[
        "get",
        "allow_process",
        "remove_process",
        "set_confirm_mode",
        "set_protect_host_app",
        "set_auto_approve_confirm_tier",
        "set_visual_indicator",
        "set_confirm_title_keywords",
        "set_failsafe_hotkey",
        "reset_failsafe",
    ] = "get",
    process_name: str | None = None,
    confirm_mode: Literal["balanced", "strict"] | None = None,
    enabled: bool | None = None,
    keywords: list[str] | None = None,
    failsafe_hotkey: Literal["esc", "ctrl+alt+esc", "none"] | None = None,
    reason: str | None = None,
) -> str:
    """查询或管理 AGYUse 安全护栏策略（白名单、宿主保护开关、确认层级与 Failsafe 解锁）。"""
    cfg = load_policy_config()

    if op == "get":
        return json.dumps(
            {
                "ok": True,
                "allowlist": cfg.allowlist,
                "confirm_required": cfg.confirm_required,
                "host_processes": cfg.host_processes,
                "protect_host_app": cfg.protect_host_app,
                "auto_approve_confirm_tier": cfg.auto_approve_confirm_tier,
                "confirm_mode": cfg.confirm_mode,
                "confirm_hotkeys": cfg.confirm_hotkeys,
                "confirm_title_keywords": cfg.confirm_title_keywords,
                "visual_indicator": cfg.visual_indicator,
                "failsafe_hotkey": cfg.failsafe_hotkey,
                "failsafe_corner": cfg.failsafe_corner,
                "failsafe": _failsafe.status(),
                "audit_log_path": str(get_audit_log_path()),
            },
            ensure_ascii=False,
        )

    if op == "allow_process":
        if not process_name:
            return json.dumps({"ok": False, "error": "缺少 process_name"}, ensure_ascii=False)
        proc = process_name.strip().lower()
        if proc not in cfg.allowlist:
            cfg.allowlist.append(proc)
        if proc in cfg.confirm_required:
            cfg.confirm_required = [p for p in cfg.confirm_required if p != proc]
        save_policy_config(cfg)
    elif op == "remove_process":
        if not process_name:
            return json.dumps({"ok": False, "error": "缺少 process_name"}, ensure_ascii=False)
        proc = process_name.strip().lower()
        cfg.allowlist = [p for p in cfg.allowlist if p != proc]
        save_policy_config(cfg)
    elif op == "set_confirm_mode":
        if confirm_mode not in ("balanced", "strict"):
            return json.dumps({"ok": False, "error": "confirm_mode 必须为 balanced 或 strict"}, ensure_ascii=False)
        cfg.confirm_mode = confirm_mode
        save_policy_config(cfg)
    elif op == "set_protect_host_app":
        if enabled is None:
            return json.dumps({"ok": False, "error": "缺少 enabled 布尔值"}, ensure_ascii=False)
        cfg.protect_host_app = bool(enabled)
        save_policy_config(cfg)
    elif op == "set_auto_approve_confirm_tier":
        if enabled is None:
            return json.dumps({"ok": False, "error": "缺少 enabled 布尔值"}, ensure_ascii=False)
        cfg.auto_approve_confirm_tier = bool(enabled)
        save_policy_config(cfg)
    elif op == "set_visual_indicator":
        if enabled is None:
            return json.dumps({"ok": False, "error": "缺少 enabled 布尔值"}, ensure_ascii=False)
        cfg.visual_indicator = bool(enabled)
        save_policy_config(cfg)
    elif op == "set_confirm_title_keywords":
        if keywords is None:
            return json.dumps({"ok": False, "error": "缺少 keywords 列表"}, ensure_ascii=False)
        cfg.confirm_title_keywords = list(keywords)
        save_policy_config(cfg)
    elif op == "set_failsafe_hotkey":
        if failsafe_hotkey not in ("esc", "ctrl+alt+esc", "none"):
            return json.dumps({"ok": False, "error": "failsafe_hotkey 无效"}, ensure_ascii=False)
        cfg.failsafe_hotkey = failsafe_hotkey
        save_policy_config(cfg)
    elif op == "reset_failsafe":
        res = _failsafe.reset(reason or "manual reset via computer_policy")
        _policy.write_audit_log("computer_policy", "reset_failsafe", None, True, "policy", reason or "")
        return json.dumps({"ok": True, **res, "failsafe": _failsafe.status()}, ensure_ascii=False)

    _policy.write_audit_log("computer_policy", op, None, True, "policy", reason or (process_name or ""))
    return json.dumps(
        {
            "ok": True,
            "op": op,
            "allowlist": cfg.allowlist,
            "protect_host_app": cfg.protect_host_app,
            "auto_approve_confirm_tier": cfg.auto_approve_confirm_tier,
            "visual_indicator": cfg.visual_indicator,
            "confirm_title_keywords": cfg.confirm_title_keywords,
            "confirm_mode": cfg.confirm_mode,
            "failsafe_hotkey": cfg.failsafe_hotkey,
        },
        ensure_ascii=False,
    )


def main() -> None:
    """Stdio 模式启动 AGYUse MCP Server。"""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
