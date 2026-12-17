"""受控动作调度与批处理执行器：租约校验、窗口漂移检测与穿窗防护。"""

from __future__ import annotations

import time
from dataclasses import dataclass

from agyuse.dpi import Rect, norm_to_physical
from agyuse.failsafe import FailsafeMonitor
from agyuse.input_win32 import (
    click_physical,
    drag_physical,
    move_physical,
    scroll_physical,
    send_hotkey,
    type_text,
)
from agyuse.observer import ObservationSnapshot, ObservationStore, Observer
from agyuse.policy import (
    PolicyEngine,
    WindowInfo,
    focus_window_by_hwnd,
    get_foreground_window_info,
    get_window_at_point,
    list_top_windows,
)
from agyuse.uia import UiaNode
from agyuse.visual_indicator import flash_click_indicator

MAX_BATCH_STEPS = 12
MAX_WAIT_MS = 10000


@dataclass
class ActionRequest:
    """单步桌面操作请求。"""

    action: str
    ref_id: str | None = None
    x: float | None = None
    y: float | None = None
    to_x: float | None = None
    to_y: float | None = None
    coord_space: str = "norm_1000"
    text: str | None = None
    keys: list[str] | None = None
    input_method: str = "auto"
    scroll_dy: int = 0
    scroll_dx: int = 0
    wait_ms: int = 500
    target_process: str | None = None
    target_title: str | None = None
    target_hwnd: int | None = None


class ActionExecutor:
    """协调策略校验、租约校验、物理输入与批后观测的核心执行器。"""

    def __init__(
        self,
        store: ObservationStore,
        observer: Observer,
        policy: PolicyEngine,
        failsafe: FailsafeMonitor,
    ) -> None:
        self._store = store
        self._observer = observer
        self._policy = policy
        self._failsafe = failsafe

    def _validate_lease(
        self, observation_id: str, allow_focus_change: bool
    ) -> tuple[ObservationSnapshot | None, str | None]:
        if not observation_id:
            return None, "缺少 observation_id，请先调用 computer_observe 获取最新桌面感知。"
        snap = self._store.get(observation_id)
        if snap is None:
            return None, f"无效或已被淘汰的 observation_id: {observation_id}，请重新观测。"
        if snap.is_expired():
            return None, f"observation_id ({observation_id}) 已超过 30 秒租约有效期，请重新观测。"
        if not allow_focus_change and snap.foreground_hwnd:
            fg = get_foreground_window_info()
            if fg and fg.hwnd != snap.foreground_hwnd:
                return None, (
                    f"检测到前台窗口漂移（原 hwnd={snap.foreground_hwnd} [{snap.foreground_process}]，"
                    f"当前 hwnd={fg.hwnd} [{fg.process} / {fg.title[:40]}]），已中止操作以防误触。"
                )
        return snap, None

    def _resolve_point(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
    ) -> tuple[int, int, UiaNode | None]:
        if req.ref_id:
            node = snap.nodes.get(req.ref_id)
            if node is None:
                raise ValueError(f"在观测 {snap.observation_id} 中未找到 ref_id={req.ref_id}")
            px = (node.physical_rect.left + node.physical_rect.right) // 2
            py = (node.physical_rect.top + node.physical_rect.bottom) // 2
            return px, py, node

        if req.x is None or req.y is None:
            raise ValueError("坐标类动作必须提供 ref_id 或 (x, y)。")
        if req.coord_space == "physical":
            return int(round(req.x)), int(round(req.y)), None
        px, py = norm_to_physical(req.x, req.y, snap.target_rect)
        return px, py, None

    def _resolve_end_point(self, req: ActionRequest, snap: ObservationSnapshot) -> tuple[int, int]:
        if req.to_x is None or req.to_y is None:
            raise ValueError("drag 动作必须提供终点 (to_x, to_y)。")
        if req.coord_space == "physical":
            return int(round(req.to_x)), int(round(req.to_y))
        return norm_to_physical(req.to_x, req.to_y, snap.target_rect)

    def _check_window_and_audit(
        self,
        win: WindowInfo | None,
        action_desc: str,
        tool_name: str,
        detail: str = "",
    ) -> tuple[bool, str]:
        fs = self._failsafe.status()
        allowed, tier, reason = self._policy.check_write_permission(
            win, action_desc, failsafe_tripped=fs["tripped"], failsafe_reason=fs["reason"]
        )
        self._policy.write_audit_log(
            tool=tool_name,
            action=action_desc,
            window=win,
            allowed=allowed,
            tier=tier,
            detail=detail,
        )
        return allowed, reason

    def _execute_single_step(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
        tool_name: str,
    ) -> dict:
        act = req.action.strip().lower()

        if act == "wait":
            if self._failsafe.is_tripped():
                raise PermissionError(f"Failsafe 已激活: {self._failsafe.status()['reason']}")
            ms = max(0, min(MAX_WAIT_MS, int(req.wait_ms)))
            time.sleep(ms / 1000.0)
            return {"ok": True, "action": "wait", "wait_ms": ms}

        if act == "focus_window":
            candidates = list_top_windows(include_minimized=True)
            chosen: WindowInfo | None = None
            for w in candidates:
                if req.target_hwnd and w.hwnd == req.target_hwnd:
                    chosen = w
                    break
                if req.target_process and req.target_process.lower() in w.process:
                    if not req.target_title or req.target_title.lower() in w.title.lower():
                        chosen = w
                        break
                if req.target_title and not req.target_process and req.target_title.lower() in w.title.lower():
                    chosen = w
                    break
            allowed, reason = self._check_window_and_audit(chosen, "focus_window", tool_name)
            if not allowed:
                raise PermissionError(reason)
            assert chosen is not None
            if not focus_window_by_hwnd(chosen.hwnd):
                raise RuntimeError(f"无法将窗口 {chosen.title} (hwnd={chosen.hwnd}) 置前。")
            time.sleep(0.08)
            return {"ok": True, "action": "focus_window", "target_window": chosen.to_dict()}

        if act in {"click", "double_click", "right_click", "middle_click", "move", "drag", "scroll"}:
            px, py, _node = self._resolve_point(req, snap)
            hit_win = get_window_at_point(px, py) or get_foreground_window_info()
            allowed, reason = self._check_window_and_audit(
                hit_win, act, tool_name, detail=f"({px},{py})"
            )
            if not allowed:
                raise PermissionError(reason)

            if self._policy.config.visual_indicator and act in {
                "click",
                "double_click",
                "right_click",
                "middle_click",
                "drag",
            }:
                flash_click_indicator(px, py)

            if act == "move":
                move_physical(px, py)
            elif act == "click":
                click_physical(px, py, button="left", clicks=1)
            elif act == "double_click":
                click_physical(px, py, button="left", clicks=2)
            elif act == "right_click":
                click_physical(px, py, button="right", clicks=1)
            elif act == "middle_click":
                click_physical(px, py, button="middle", clicks=1)
            elif act == "drag":
                ex, ey = self._resolve_end_point(req, snap)
                drag_physical(px, py, ex, ey)
            elif act == "scroll":
                scroll_physical(px, py, dy=req.scroll_dy, dx=req.scroll_dx)

            return {
                "ok": True,
                "action": act,
                "executed_at_physical": [px, py],
                "target_window": hit_win.to_dict() if hit_win else None,
            }

        if act == "type":
            if req.text is None:
                raise ValueError("type 动作必须提供 text 参数。")
            fg = get_foreground_window_info()
            node: UiaNode | None = None
            if req.ref_id:
                node = snap.nodes.get(req.ref_id)
                if node is None:
                    raise ValueError(f"在观测 {snap.observation_id} 中未找到 ref_id={req.ref_id}")
                px = (node.physical_rect.left + node.physical_rect.right) // 2
                py = (node.physical_rect.top + node.physical_rect.bottom) // 2
                hit_win = get_window_at_point(px, py) or fg
                allowed, reason = self._check_window_and_audit(
                    hit_win, "type", tool_name, detail=req.text
                )
                if not allowed:
                    raise PermissionError(reason)
                click_physical(px, py, button="left", clicks=1)
                time.sleep(0.03)
                target_win = hit_win
            else:
                allowed, reason = self._check_window_and_audit(
                    fg, "type", tool_name, detail=req.text
                )
                if not allowed:
                    raise PermissionError(reason)
                target_win = fg

            used = type_text(
                text=req.text,
                method=req.input_method,
                target_hwnd=target_win.hwnd if target_win else 0,
                ref_node=node,
            )
            return {
                "ok": True,
                "action": "type",
                "input_method_used": used,
                "target_window": target_win.to_dict() if target_win else None,
            }

        if act in {"key", "hotkey"}:
            keys = list(req.keys or ([] if not req.text else [req.text]))
            if not keys:
                raise ValueError(f"{act} 动作必须提供 keys 列表。")
            fg = get_foreground_window_info()
            allowed, reason = self._check_window_and_audit(
                fg, act, tool_name, detail="+".join(keys)
            )
            if not allowed:
                raise PermissionError(reason)
            send_hotkey(keys, failsafe=self._failsafe)
            return {
                "ok": True,
                "action": act,
                "keys": keys,
                "target_window": fg.to_dict() if fg else None,
            }

        raise ValueError(f"不支持的动作类型: {req.action!r}")

    def execute_action(
        self,
        observation_id: str,
        req: ActionRequest,
        allow_focus_change: bool = False,
        observe_after: bool = False,
        include_screenshot: bool = False,
    ) -> tuple[dict, bytes | None]:
        """执行单步操作并可选返回新观测。"""
        snap, err = self._validate_lease(observation_id, allow_focus_change)
        if err or snap is None:
            return {"ok": False, "error": err}, None

        try:
            res = self._execute_single_step(req, snap, tool_name="computer_act")
        except Exception as exc:
            return {"ok": False, "action": req.action, "error": str(exc)}, None

        jpeg_bytes: bytes | None = None
        if observe_after:
            obs_payload, jpeg_bytes = self._observer.observe(
                target=snap.target,
                include_screenshot=include_screenshot,
            )
            res["observation"] = obs_payload
        return res, jpeg_bytes

    def execute_batch(
        self,
        observation_id: str,
        steps: list[ActionRequest],
        allow_focus_change: bool = False,
        observe_after: bool = True,
        include_screenshot: bool = False,
    ) -> tuple[dict, bytes | None]:
        """顺序执行最多 12 步动作，遇安全拦截或错误立即中止，末步可选统一观测。"""
        if not steps:
            return {"ok": False, "error": "steps 不能为空。"}, None
        if len(steps) > MAX_BATCH_STEPS:
            return {
                "ok": False,
                "error": f"单次批处理最多允许 {MAX_BATCH_STEPS} 步，当前为 {len(steps)} 步。",
            }, None

        snap, err = self._validate_lease(observation_id, allow_focus_change)
        if err or snap is None:
            return {"ok": False, "error": err}, None

        step_results: list[dict] = []
        failed_step: dict | None = None

        for idx, step in enumerate(steps):
            try:
                res = self._execute_single_step(step, snap, tool_name="computer_batch")
                res["step_index"] = idx
                step_results.append(res)
                time.sleep(0.02)
            except Exception as exc:
                failed_step = {
                    "step_index": idx,
                    "action": step.action,
                    "error": str(exc),
                }
                break

        ok = failed_step is None
        out: dict = {
            "ok": ok,
            "completed_steps": len(step_results),
            "total_steps": len(steps),
            "step_results": step_results,
        }
        if failed_step is not None:
            out["failed_step"] = failed_step

        jpeg_bytes: bytes | None = None
        if observe_after:
            obs_payload, jpeg_bytes = self._observer.observe(
                target=snap.target,
                include_screenshot=include_screenshot,
            )
            out["observation"] = obs_payload
        return out, jpeg_bytes
