"""路线 B：模型无关 Live 实时流核心运行时与 CLI 入口。"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import inspect
import json
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from typing import Any, Literal

from agyuse.config import VALID_SPEED_PROFILES
from agyuse.executor import ActionExecutor, ActionRequest
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationStore, Observer
from agyuse.policy import PolicyEngine

if sys.platform == "win32":
    from agyuse.overlay_hud import DesktopOverlayHUD
else:  # pragma: no cover - 非 Windows 平台占位
    DesktopOverlayHUD = None  # type: ignore[assignment,misc]

try:
    from agyuse.live_capture import LiveCaptureConfig, LiveFrame, LiveScreenStream
except ImportError:  # pragma: no cover - 允许兄弟模块未落盘时独立导入测试运行时
    LiveCaptureConfig = None  # type: ignore[assignment,misc]
    LiveFrame = None  # type: ignore[assignment,misc]
    LiveScreenStream = None  # type: ignore[assignment,misc]

try:
    from agyuse.live_provider import (
        DEFAULT_LIVE_SYSTEM_PROMPT,
        LiveEvent,
        LiveModelClient,
        LiveProviderConfig,
    )
except ImportError:  # pragma: no cover - 允许兄弟模块未落盘时独立导入测试运行时
    DEFAULT_LIVE_SYSTEM_PROMPT = (
        "你是 AGYUse 桌面实时控制智能体。请结合最新屏幕帧与精简 UIA 摘要，"
        "持续流式输出思考、局部放大或单步桌面动作，并在任务完成后输出 done。"
    )
    LiveEvent = None  # type: ignore[assignment,misc]
    LiveModelClient = None  # type: ignore[assignment,misc]
    LiveProviderConfig = None  # type: ignore[assignment,misc]

_ACTION_REQUEST_FIELDS = frozenset(f.name for f in fields(ActionRequest))
_MAX_UIA_CONTEXT_CHARS = 1200
_NON_MUTATING_ACTIONS = frozenset({"wait", "move"})
_NO_CHANGE_DIFF_THRESHOLD = 0.005


@dataclass(slots=True)
class LiveSessionConfig:
    """Live 实时流会话配置。"""

    goal: str = ""
    target: str = "screen"
    max_turns: int = 20
    max_actions_per_turn: int = 8
    max_history_messages: int = 8
    speed_profile: str = "fast"
    background_mode: str = "auto"
    frame_wait_timeout_sec: float = 2.0
    post_action_settle_sec: float = 0.25


@dataclass(slots=True)
class LiveSessionSummary:
    """Live 实时流会话结束摘要。"""

    status: Literal[
        "completed",
        "stopped",
        "yielded_to_user",
        "failsafe_tripped",
        "max_turns",
        "error",
    ]
    turns: int
    actions_executed: int
    frames_sent: int
    summary: str
    last_error: str | None = None
    elapsed_sec: float = 0.0
    capture_stats: dict[str, Any] = field(default_factory=dict)


def _safe_hud_update(hud: Any, text: str) -> None:
    """安全更新桌面 HUD 状态文案（兼容不同实现，绝不抛异常阻断主流程）。"""
    if hud is None or not text:
        return
    try:
        if hasattr(hud, "update_status"):
            hud.update_status(text)
        elif hasattr(hud, "show"):
            hud.show(text)
    except Exception:
        pass


def _safe_hud_show(hud: Any, text: str) -> None:
    """安全显示桌面 HUD。"""
    if hud is None:
        return
    try:
        if hasattr(hud, "show"):
            hud.show(text)
        elif hasattr(hud, "update_status"):
            hud.update_status(text)
    except Exception:
        pass


def _safe_hud_release(hud: Any) -> None:
    """安全隐藏或释放桌面 HUD。"""
    if hud is None:
        return
    try:
        if hasattr(hud, "release"):
            hud.release()
        elif hasattr(hud, "hide"):
            hud.hide()
    except Exception:
        pass


def _normalize_crop_box(raw_box: Any) -> list[float] | None:
    """校验并规范化归一化裁剪框 [x1, y1, x2, y2]（0..1000）。"""
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None
    try:
        coords = [float(v) for v in raw_box]
    except (TypeError, ValueError):
        return None
    x1, y1, x2, y2 = (max(0.0, min(1000.0, v)) for v in coords)
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1, y1, x2, y2]


def _remap_coord_from_crop(local_val: float, c_min: float, c_max: float) -> int:
    """将局部特写画面中的 0..1000 相对坐标线性映射回全屏 norm_1000 整型坐标。"""
    global_val = round(c_min + (local_val / 1000.0) * (c_max - c_min))
    return max(0, min(1000, int(global_val)))


def _remap_action_payload(
    payload: dict[str, Any],
    crop_box: list[float] | None,
) -> dict[str, Any]:
    """当当前帧为局部裁剪帧且动作坐标采用 norm_1000 时，将其重映射回全屏坐标系。"""
    if crop_box is None:
        return dict(payload)
    coord_space = str(payload.get("coord_space") or "norm_1000").strip().lower()
    if coord_space == "physical":
        return dict(payload)

    x1, y1, x2, y2 = crop_box
    mapped = dict(payload)
    for key, c_min, c_max in (
        ("x", x1, x2),
        ("y", y1, y2),
        ("to_x", x1, x2),
        ("to_y", y1, y2),
    ):
        raw_val = mapped.get(key)
        if raw_val is not None:
            try:
                mapped[key] = _remap_coord_from_crop(float(raw_val), c_min, c_max)
            except (TypeError, ValueError):
                pass

    raw_ann_box = mapped.get("annotate_box")
    if isinstance(raw_ann_box, (list, tuple)) and len(raw_ann_box) == 4:
        try:
            ax1, ay1, ax2, ay2 = (float(v) for v in raw_ann_box)
            mapped["annotate_box"] = [
                _remap_coord_from_crop(ax1, x1, x2),
                _remap_coord_from_crop(ay1, y1, y2),
                _remap_coord_from_crop(ax2, x1, x2),
                _remap_coord_from_crop(ay2, y1, y2),
            ]
        except (TypeError, ValueError):
            pass

    return mapped


def _remap_crop_box_from_parent(
    local_crop: list[float],
    parent_crop: list[float] | None,
) -> list[float] | None:
    """在嵌套 zoom 场景下，将局部特写内的新增裁剪框线性映射回全屏 norm_1000。"""
    if parent_crop is None:
        return local_crop
    px1, py1, px2, py2 = parent_crop
    lx1, ly1, lx2, ly2 = local_crop
    gx1 = _remap_coord_from_crop(lx1, px1, px2)
    gy1 = _remap_coord_from_crop(ly1, py1, py2)
    gx2 = _remap_coord_from_crop(lx2, px1, px2)
    gy2 = _remap_coord_from_crop(ly2, py1, py2)
    return _normalize_crop_box([gx1, gy1, gx2, gy2])


def _format_crop_box_label(crop_box: list[float] | tuple[float, ...]) -> list[int | float]:
    """将裁剪框格式化为紧凑的数值列表用于上下文提示。"""
    return [int(v) if float(v).is_integer() else round(float(v), 2) for v in crop_box]


def _safe_capture_stats(capture: Any) -> dict[str, Any]:
    """安全采集采帧流统计信息，兼容未实现 stats() 的轻量 Stub。"""
    stats_fn = getattr(capture, "stats", None)
    if not callable(stats_fn):
        return {}
    try:
        res = stats_fn()
        return dict(res) if isinstance(res, dict) else {}
    except Exception:
        return {}


def _unpack_event(raw_event: Any) -> tuple[str, dict[str, Any]]:
    """统一解包 LiveEvent 对象或字典事件为 (type, payload)。"""
    if isinstance(raw_event, dict):
        ev_type = str(raw_event.get("type") or "raw")
        payload = raw_event.get("payload")
        return ev_type, dict(payload) if isinstance(payload, dict) else {}
    ev_type = str(getattr(raw_event, "type", "raw"))
    payload = getattr(raw_event, "payload", None)
    return ev_type, dict(payload) if isinstance(payload, dict) else {}


def _build_action_request(payload: dict[str, Any], default_speed_profile: str) -> ActionRequest:
    """将模型输出的动作字典安全映射为 ActionRequest。"""
    kwargs: dict[str, Any] = {}
    for key, val in payload.items():
        if key in _ACTION_REQUEST_FIELDS and val is not None:
            kwargs[key] = val

    if "action" not in kwargs:
        kwargs["action"] = str(payload.get("action") or "")

    raw_profile = kwargs.get("speed_profile") or default_speed_profile
    if isinstance(raw_profile, str):
        norm_profile = raw_profile.strip().lower()
        if norm_profile in VALID_SPEED_PROFILES:
            kwargs["speed_profile"] = norm_profile
        else:
            kwargs.pop("speed_profile", None)

    return ActionRequest(**kwargs)


def _invoke_executor(
    executor: Any,
    observation_id: str,
    payload: dict[str, Any],
    config: LiveSessionConfig,
) -> dict[str, Any]:
    """同步调用执行器执行单步动作，兼容真实 ActionExecutor 与内存 Stub。"""
    allow_focus_change = bool(payload.get("allow_focus_change", False))
    background_mode = str(payload.get("background_mode") or config.background_mode or "auto")
    safety_acknowledgement = bool(payload.get("safety_acknowledgement", False))

    fn = executor.execute_action
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_varkw = False

    if "req" in params or not ("action" in params or has_varkw):
        req = _build_action_request(payload, config.speed_profile)
        raw_res = fn(
            observation_id=observation_id,
            req=req,
            allow_focus_change=allow_focus_change,
            observe_after=False,
            include_screenshot=False,
            background_mode=background_mode,
            safety_acknowledgement=safety_acknowledgement,
        )
    else:
        candidate_kwargs: dict[str, Any] = {
            "observation_id": observation_id,
            "action": dict(payload),
            "speed_profile": payload.get("speed_profile") or config.speed_profile,
            "background_mode": background_mode,
            "allow_focus_change": allow_focus_change,
            "safety_acknowledgement": safety_acknowledgement,
        }
        if has_varkw:
            call_kwargs = candidate_kwargs
        else:
            call_kwargs = {k: v for k, v in candidate_kwargs.items() if k in params}
        raw_res = fn(**call_kwargs)

    if isinstance(raw_res, tuple) and raw_res:
        first = raw_res[0]
        return dict(first) if isinstance(first, dict) else {"ok": False, "error": "invalid_result"}
    if isinstance(raw_res, dict):
        return dict(raw_res)
    return {"ok": False, "error": "invalid_executor_result"}


def _format_observation_context(
    turn: int,
    obs_payload: dict[str, Any],
    frame: Any,
    *,
    extra_hints: list[str] | None = None,
) -> str:
    """构造紧凑的纯文本轮次观测摘要（绝不包含任何图像二进制或 base64 数据）。"""
    parts = [f"[Turn {turn}]"]
    obs_id = obs_payload.get("observation_id")
    if obs_id:
        parts.append(f"observation_id={obs_id}")

    if frame is not None:
        seq = getattr(frame, "seq", None)
        reason = getattr(frame, "reason", None)
        crop_box = getattr(frame, "crop_box", None)
        norm_crop = _normalize_crop_box(crop_box)
        title = getattr(frame, "title", None)
        frame_bits: list[str] = []
        if seq is not None:
            frame_bits.append(f"seq={seq}")
        if reason:
            frame_bits.append(f"reason={reason}")
        if crop_box:
            frame_bits.append(f"crop={crop_box}")
        if title:
            frame_bits.append(f"frame_title={str(title)[:60]}")
        if frame_bits:
            parts.append("frame(" + ", ".join(frame_bits) + ")")
        if norm_crop is not None:
            parts.append(
                f"[ZOOM_VIEW crop_box={_format_crop_box_label(norm_crop)}] "
                "当前画面为局部特写放大图，请直接按当前特写画面 0..1000 坐标输出动作或再次 zoom，系统会自动重映射回全屏坐标。"
            )

    if extra_hints:
        for hint in extra_hints:
            if hint:
                parts.append(hint)

    win = obs_payload.get("window")
    if win:
        parts.append(f"window={str(win)[:120]}")

    uia_diff = obs_payload.get("uia_diff")
    uia = obs_payload.get("uia")
    uia_text = uia_diff if uia_diff else uia
    if isinstance(uia_text, str) and uia_text.strip():
        snippet = uia_text.strip()
        if len(snippet) > _MAX_UIA_CONTEXT_CHARS:
            snippet = snippet[:_MAX_UIA_CONTEXT_CHARS] + "\n...[truncated]"
        label = "uia_diff" if uia_diff else "uia"
        parts.append(f"{label}:\n{snippet}")

    return "\n".join(parts)


def _format_action_receipt(payload: dict[str, Any], result: dict[str, Any]) -> str:
    """将单步执行回执格式化为极简文本。"""
    act_name = str(result.get("action") or payload.get("action") or "unknown")
    if result.get("ok") is False or result.get("error"):
        err = result.get("error") or result.get("message") or result.get("status") or "failed"
        return f"{act_name} -> error({err})"
    mode = result.get("mode")
    if mode:
        return f"{act_name}[{mode}] -> ok"
    return f"{act_name} -> ok"


def _trim_history(messages: list[dict[str, str]], max_messages: int) -> list[dict[str, str]]:
    """按滑动窗口上限裁剪文本历史，保留初始目标与最近轮次消息。"""
    limit = int(max_messages)
    if limit <= 0:
        return []
    if len(messages) <= limit:
        return [dict(m) for m in messages]
    if limit == 1:
        return [dict(messages[-1])]
    kept = [messages[0], *messages[-(limit - 1) :]]
    return [dict(m) for m in kept]


async def _close_async_iter(stream_iter: Any) -> None:
    """安全关闭被提前中断的异步流式迭代器。"""
    aclose = getattr(stream_iter, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            pass


class LiveRuntime:
    """模型无关 Live 实时流核心调度运行时。"""

    def __init__(
        self,
        *,
        capture: Any,
        client: Any,
        observer: Any,
        executor: Any,
        failsafe: Any = None,
        hud: Any = None,
        session_config: LiveSessionConfig | None = None,
        system_prompt: str | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._capture = capture
        self._client = client
        self._observer = observer
        self._executor = executor
        self._failsafe = failsafe
        self._hud = hud
        self._config = session_config or LiveSessionConfig()
        self._system_prompt = (
            system_prompt if system_prompt is not None else DEFAULT_LIVE_SYSTEM_PROMPT
        )
        self._on_event = on_event

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._steer_event = threading.Event()
        self._steer_queue: list[str] = []

    def steer(self, instruction: str) -> None:
        """线程安全实时插话接口：入队新指令并立即置位转向标志以中断当前流。"""
        text = str(instruction or "").strip()
        if not text:
            return
        with self._lock:
            self._steer_queue.append(text)
            self._steer_event.set()

    def stop(self) -> None:
        """线程安全优雅停止接口。"""
        self._stop_event.set()

    def _is_stopped(self) -> bool:
        return self._stop_event.is_set()

    def _is_failsafe_tripped(self) -> bool:
        if self._failsafe is None:
            return False
        try:
            return bool(self._failsafe.is_tripped())
        except Exception:
            return False

    def _has_pending_steer(self) -> bool:
        return self._steer_event.is_set()

    def _drain_steers(self) -> list[str]:
        with self._lock:
            items = list(self._steer_queue)
            self._steer_queue.clear()
            self._steer_event.clear()
            return items

    def _emit_event(self, payload: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(payload)
        except Exception:
            pass

    async def _acquire_frame(
        self,
        *,
        is_initial: bool,
        pending_crop_box: list[float] | None,
    ) -> Any:
        """按轮次状态与局部裁剪请求获取本轮画面帧。"""
        if pending_crop_box is not None:
            return await asyncio.to_thread(
                self._capture.capture_once,
                reason="crop",
                crop_box=pending_crop_box,
            )
        if is_initial:
            return await asyncio.to_thread(self._capture.capture_once, reason="initial")

        frame = await self._capture.next_frame(timeout=self._config.frame_wait_timeout_sec)
        if frame is None:
            frame = await asyncio.to_thread(self._capture.get_latest_frame)
        if frame is None:
            frame = await asyncio.to_thread(self._capture.capture_once, reason="forced")
        return frame

    async def _interruptible_settle(self, delay_sec: float) -> None:
        """可被 stop / steer / failsafe 立即唤醒的动作后稳定等待。"""
        remaining = max(0.0, float(delay_sec))
        while remaining > 0.0:
            if (
                self._is_stopped()
                or self._is_failsafe_tripped()
                or self._has_pending_steer()
            ):
                return
            step = min(0.05, remaining)
            await asyncio.sleep(step)
            remaining -= step

    def _build_request_messages(
        self,
        history: list[dict[str, str]],
        obs_context: str,
    ) -> list[dict[str, str]]:
        """构造严格受 max_history_messages 限制的模型请求消息列表（无历史大图）。"""
        limit = max(1, int(self._config.max_history_messages))
        if limit == 1:
            base = history[0]["content"] if history else ""
            merged = f"{base}\n\n{obs_context}".strip() if base else obs_context
            return [{"role": "user", "content": merged}]

        trimmed = _trim_history(history, limit - 1)
        trimmed.append({"role": "user", "content": obs_context})
        return trimmed

    async def run(self, goal: str | None = None) -> LiveSessionSummary:
        """启动实时流主循环，直到完成、让权、急停、停止或达到最大轮次。"""
        start_mono = time.monotonic()
        effective_goal = (goal if goal is not None else self._config.goal).strip()

        self._capture.start()
        _safe_hud_show(self._hud, f"Live 启动: {effective_goal[:32] or '运行中'}")

        try:
            summary = await self._run_session(effective_goal)
        except Exception as exc:
            summary = LiveSessionSummary(
                status="error",
                turns=0,
                actions_executed=0,
                frames_sent=0,
                summary=f"Live 运行时异常: {exc}",
                last_error=str(exc),
            )
        finally:
            try:
                self._capture.stop()
            except Exception:
                pass
            _safe_hud_release(self._hud)

        summary.elapsed_sec = round(max(0.0, time.monotonic() - start_mono), 6)
        summary.capture_stats = _safe_capture_stats(self._capture)
        return summary

    async def _run_session(self, effective_goal: str) -> LiveSessionSummary:
        """执行实时流会话主循环（由 run() 外层统一收尾与采集遥测）。"""
        history: list[dict[str, str]] = []
        if effective_goal:
            history.append({"role": "user", "content": f"任务目标: {effective_goal}"})
        else:
            history.append({"role": "user", "content": "任务目标: 请观察当前桌面并协助执行。"})

        turns = 0
        actions_executed = 0
        frames_sent = 0
        pending_crop_box: list[float] | None = None
        prev_turn_had_mutating_action = False
        no_change_streak = 0

        try:
            while True:
                # 1. 轮次前检查停止与 Failsafe 急停
                if self._is_stopped():
                    return LiveSessionSummary(
                        status="stopped",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary="会话已被用户或外部调用停止。",
                    )
                if self._is_failsafe_tripped():
                    return LiveSessionSummary(
                        status="failsafe_tripped",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary="Failsafe 急停已触发，Live 会话已安全中止。",
                    )

                # 消费任何待处理的实时插话指令，写入滑动窗口文本历史
                for steer_text in self._drain_steers():
                    history.append({"role": "user", "content": f"实时插话指令: {steer_text}"})
                    _safe_hud_update(self._hud, f"转向: {steer_text[:28]}")
                    self._emit_event({"type": "steer", "turn": turns, "instruction": steer_text})
                history = _trim_history(history, self._config.max_history_messages)

                if turns >= int(self._config.max_turns):
                    return LiveSessionSummary(
                        status="max_turns",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary=f"已达到最大轮次上限 ({self._config.max_turns})，停止继续推理。",
                    )

                turns += 1
                is_initial = turns == 1
                crop_to_use = pending_crop_box
                pending_crop_box = None

                # 2. 获取本轮画面帧
                frame = await self._acquire_frame(
                    is_initial=is_initial,
                    pending_crop_box=crop_to_use,
                )
                frame_b64 = getattr(frame, "base64_jpeg", None) if frame is not None else None
                if frame_b64:
                    frames_sent += 1

                active_crop = (
                    _normalize_crop_box(getattr(frame, "crop_box", None))
                    if frame is not None
                    else None
                )
                if (
                    active_crop is None
                    and crop_to_use is not None
                    and frame is not None
                    and getattr(frame, "reason", None) == "crop"
                ):
                    active_crop = crop_to_use

                is_crop_frame = frame is not None and (
                    getattr(frame, "reason", None) == "crop" or active_crop is not None
                )

                # 动作后画面无变化检测与防呆提醒（仅针对非 crop 帧）
                turn_hints: list[str] = []
                if frame is not None and not is_crop_frame:
                    raw_diff = getattr(frame, "diff_ratio", None)
                    try:
                        diff_val = float(raw_diff) if raw_diff is not None else None
                    except (TypeError, ValueError):
                        diff_val = None

                    if (
                        prev_turn_had_mutating_action
                        and diff_val is not None
                        and diff_val < _NO_CHANGE_DIFF_THRESHOLD
                    ):
                        no_change_streak += 1
                        turn_hints.append(
                            f"[HINT] 上一轮动作后画面几乎无变化 (diff_ratio={diff_val:.4f})，"
                            "请勿重复盲点同一位置，可尝试 zoom 放大核实或改用快捷键。"
                            f"[连续无变化: {no_change_streak}]"
                        )
                    elif diff_val is not None and diff_val >= _NO_CHANGE_DIFF_THRESHOLD:
                        no_change_streak = 0

                if self._is_stopped():
                    return LiveSessionSummary(
                        status="stopped",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary="会话已被停止。",
                    )
                if self._is_failsafe_tripped():
                    return LiveSessionSummary(
                        status="failsafe_tripped",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary="Failsafe 急停已触发，Live 会话已安全中止。",
                    )

                # 3. 获取新鲜 observation_id 与精简 UIA 摘要
                raw_obs = await asyncio.to_thread(
                    self._observer.observe,
                    target=self._config.target,
                    include_screenshot=False,
                    compact=True,
                    diff=True,
                )
                obs_payload = raw_obs[0] if isinstance(raw_obs, tuple) else dict(raw_obs)
                observation_id = str(obs_payload.get("observation_id") or "")

                if obs_payload.get("failsafe_tripped") or self._is_failsafe_tripped():
                    return LiveSessionSummary(
                        status="failsafe_tripped",
                        turns=turns,
                        actions_executed=actions_executed,
                        frames_sent=frames_sent,
                        summary="观测阶段检测到 Failsafe 急停已触发，会话已安全中止。",
                    )

                obs_context = _format_observation_context(
                    turns,
                    obs_payload,
                    frame,
                    extra_hints=turn_hints,
                )
                request_messages = self._build_request_messages(history, obs_context)

                # 4. 流式接收并边收边分发事件
                turn_actions = 0
                turn_mutating_actions = 0
                turn_thoughts: list[str] = []
                turn_receipts: list[str] = []
                zoom_requested = False
                steered_in_turn = False

                stream_iter = self._client.stream_events(
                    system_prompt=self._system_prompt,
                    messages=request_messages,
                    frame_jpeg_b64=frame_b64,
                )
                try:
                    async for raw_event in stream_iter:
                        if self._is_stopped():
                            return LiveSessionSummary(
                                status="stopped",
                                turns=turns,
                                actions_executed=actions_executed,
                                frames_sent=frames_sent,
                                summary="会话在流式推理期间被停止。",
                            )
                        if self._is_failsafe_tripped():
                            return LiveSessionSummary(
                                status="failsafe_tripped",
                                turns=turns,
                                actions_executed=actions_executed,
                                frames_sent=frames_sent,
                                summary="Failsafe 急停已触发，已中断当前流式动作循环。",
                            )
                        if self._has_pending_steer():
                            steered_in_turn = True
                            break

                        ev_type, payload = _unpack_event(raw_event)

                        if ev_type == "thought":
                            thought_text = str(
                                payload.get("text")
                                or payload.get("thought")
                                or payload.get("message")
                                or ""
                            ).strip()
                            if thought_text:
                                turn_thoughts.append(thought_text)
                                _safe_hud_update(self._hud, thought_text[:48])
                            self._emit_event(
                                {
                                    "type": "thought",
                                    "turn": turns,
                                    "text": thought_text,
                                    "payload": payload,
                                }
                            )

                        elif ev_type == "zoom":
                            local_crop = _normalize_crop_box(
                                payload.get("crop_box") or payload.get("box")
                            )
                            if local_crop is not None:
                                mapped_crop = _remap_crop_box_from_parent(local_crop, active_crop)
                                if mapped_crop is not None:
                                    pending_crop_box = mapped_crop
                                    zoom_requested = True
                            self._emit_event(
                                {
                                    "type": "zoom",
                                    "turn": turns,
                                    "crop_box": pending_crop_box,
                                    "payload": payload,
                                }
                            )
                            if zoom_requested:
                                break

                        elif ev_type == "action":
                            if self._is_stopped():
                                return LiveSessionSummary(
                                    status="stopped",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary="会话在动作执行前被停止。",
                                )
                            if self._is_failsafe_tripped():
                                return LiveSessionSummary(
                                    status="failsafe_tripped",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary="Failsafe 急停已激活，拒绝执行后续动作。",
                                )
                            if self._has_pending_steer():
                                steered_in_turn = True
                                break

                            if turn_actions >= int(self._config.max_actions_per_turn):
                                turn_receipts.append(
                                    f"limit_reached({self._config.max_actions_per_turn})"
                                )
                                break

                            mapped_payload = _remap_action_payload(payload, active_crop)
                            action_res = await asyncio.to_thread(
                                _invoke_executor,
                                self._executor,
                                observation_id,
                                mapped_payload,
                                self._config,
                            )
                            turn_actions += 1
                            act_name = str(mapped_payload.get("action") or "").strip().lower()
                            if act_name and act_name not in _NON_MUTATING_ACTIONS:
                                turn_mutating_actions += 1

                            self._emit_event(
                                {
                                    "type": "action",
                                    "turn": turns,
                                    "action": mapped_payload,
                                    "result": action_res,
                                }
                            )

                            # 检查人机共驾柔性让权
                            if (
                                action_res.get("status") == "yielded_to_user"
                                or action_res.get("yielded") is True
                            ):
                                _safe_hud_update(self._hud, "检测到用户接管，已让出控制权")
                                return LiveSessionSummary(
                                    status="yielded_to_user",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary=str(
                                        action_res.get("message")
                                        or "检测到用户手动接管鼠标/键盘，Live 会话已柔性让权退出。"
                                    ),
                                )

                            # 检查安全拦截 / 人工确认边界
                            safety_decision = action_res.get("safety_decision")
                            if safety_decision in ("require_confirmation", "blocked"):
                                err_detail = str(
                                    action_res.get("error")
                                    or action_res.get("message")
                                    or safety_decision
                                )
                                reason_label = (
                                    "需人工确认"
                                    if safety_decision == "require_confirmation"
                                    else "被安全策略拦截"
                                )
                                return LiveSessionSummary(
                                    status="stopped",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary=f"动作{reason_label} ({safety_decision}): {err_detail}",
                                )

                            if action_res.get("ok", True) is not False:
                                actions_executed += 1

                            try:
                                self._capture.request_force_frame()
                            except Exception:
                                pass

                            turn_receipts.append(_format_action_receipt(mapped_payload, action_res))

                            # 执行完动作后立即检查是否被转向、停止或急停
                            if self._is_stopped():
                                return LiveSessionSummary(
                                    status="stopped",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary="会话在动作执行后被停止。",
                                )
                            if self._is_failsafe_tripped():
                                return LiveSessionSummary(
                                    status="failsafe_tripped",
                                    turns=turns,
                                    actions_executed=actions_executed,
                                    frames_sent=frames_sent,
                                    summary="动作执行后检测到 Failsafe 急停触发。",
                                )
                            if self._has_pending_steer():
                                steered_in_turn = True
                                break

                        elif ev_type == "done":
                            done_summary = str(
                                payload.get("summary")
                                or payload.get("text")
                                or payload.get("message")
                                or "任务已完成"
                            ).strip()
                            self._emit_event(
                                {
                                    "type": "done",
                                    "turn": turns,
                                    "summary": done_summary,
                                    "payload": payload,
                                }
                            )
                            return LiveSessionSummary(
                                status="completed",
                                turns=turns,
                                actions_executed=actions_executed,
                                frames_sent=frames_sent,
                                summary=done_summary,
                            )

                        elif ev_type == "error":
                            err_msg = str(
                                payload.get("error")
                                or payload.get("message")
                                or "模型流式响应错误"
                            ).strip()
                            self._emit_event(
                                {
                                    "type": "error",
                                    "turn": turns,
                                    "error": err_msg,
                                    "payload": payload,
                                }
                            )
                            return LiveSessionSummary(
                                status="error",
                                turns=turns,
                                actions_executed=actions_executed,
                                frames_sent=frames_sent,
                                summary=f"流式推理出错: {err_msg}",
                                last_error=err_msg,
                            )

                        else:
                            self._emit_event(
                                {
                                    "type": ev_type,
                                    "turn": turns,
                                    "payload": payload,
                                }
                            )
                finally:
                    await _close_async_iter(stream_iter)

                prev_turn_had_mutating_action = turn_mutating_actions > 0

                # 将本轮极简纯文本摘要写入滑动窗口历史
                summary_bits: list[str] = [f"[Turn {turns}]"]
                if turn_thoughts:
                    summary_bits.append(f"思考: {turn_thoughts[-1][:120]}")
                if turn_receipts:
                    summary_bits.append("回执: " + "; ".join(turn_receipts))
                if zoom_requested and pending_crop_box is not None:
                    summary_bits.append(f"请求局部放大: {pending_crop_box}")
                if steered_in_turn:
                    summary_bits.append("已被实时插话打断")
                history.append({"role": "assistant", "content": " | ".join(summary_bits)})
                history = _trim_history(history, self._config.max_history_messages)

                if (
                    turn_actions > 0
                    and not zoom_requested
                    and not steered_in_turn
                    and self._config.post_action_settle_sec > 0
                ):
                    await self._interruptible_settle(self._config.post_action_settle_sec)

        except Exception as exc:
            return LiveSessionSummary(
                status="error",
                turns=turns,
                actions_executed=actions_executed,
                frames_sent=frames_sent,
                summary=f"Live 运行时异常: {exc}",
                last_error=str(exc),
            )


def build_arg_parser() -> argparse.ArgumentParser:
    """构建路线 B Live 实时流 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="agyuse-live",
        description="AGYUse 路线 B（模型无关 Live 实时流）桌面自动化命令行入口",
    )
    parser.add_argument("--goal", type=str, default="", help="要执行的桌面任务目标描述")
    parser.add_argument("--preset", type=str, default=None, help="Live Provider 预设名称")
    parser.add_argument("--model", type=str, default=None, help="覆盖默认推理模型名称")
    parser.add_argument("--base-url", type=str, default=None, help="覆盖模型接口 Base URL")
    parser.add_argument(
        "--target",
        type=str,
        default="screen",
        help="观测与采帧目标（screen / active_window / hwnd:N / process:xxx.exe）",
    )
    parser.add_argument("--monitor-fps", type=float, default=12.0, help="后台变化监测帧率")
    parser.add_argument("--max-emit-fps", type=float, default=2.0, help="最大向模型推流帧率")
    parser.add_argument("--max-turns", type=int, default=20, help="最大推理轮次上限")
    return parser


def _resolve_live_dependencies() -> tuple[Any, Any, Any, Any]:
    """解析或延迟导入 live_capture 与 live_provider 核心组件。"""
    cap_cfg_cls = LiveCaptureConfig
    cap_stream_cls = LiveScreenStream
    prov_cfg_cls = LiveProviderConfig
    prov_client_cls = LiveModelClient

    if cap_cfg_cls is None or cap_stream_cls is None:
        mod = importlib.import_module("agyuse.live_capture")
        cap_cfg_cls = getattr(mod, "LiveCaptureConfig")
        cap_stream_cls = getattr(mod, "LiveScreenStream")

    if prov_cfg_cls is None or prov_client_cls is None:
        mod = importlib.import_module("agyuse.live_provider")
        prov_cfg_cls = getattr(mod, "LiveProviderConfig")
        prov_client_cls = getattr(mod, "LiveModelClient")

    return cap_cfg_cls, cap_stream_cls, prov_cfg_cls, prov_client_cls


def _build_capture_config(cap_cfg_cls: Any, args: argparse.Namespace) -> Any:
    """兼容构造 LiveCaptureConfig 实例。"""
    candidates = {
        "target": args.target,
        "monitor_fps": args.monitor_fps,
        "max_emit_fps": args.max_emit_fps,
    }
    try:
        sig = inspect.signature(cap_cfg_cls)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs = candidates if has_varkw else {k: v for k, v in candidates.items() if k in params}
        return cap_cfg_cls(**kwargs)
    except (TypeError, ValueError):
        return cap_cfg_cls(**candidates)


def _format_cli_action_detail(action: dict[str, Any], result: dict[str, Any]) -> str:
    """格式化 CLI 控制台展示的单步动作摘要。"""
    act_name = str(result.get("action") or action.get("action") or "unknown")
    detail_bit = ""
    if action.get("x") is not None and action.get("y") is not None:
        if action.get("to_x") is not None and action.get("to_y") is not None:
            detail_bit = (
                f"@({action.get('x')},{action.get('y')})"
                f"->({action.get('to_x')},{action.get('to_y')})"
            )
        else:
            detail_bit = f"@({action.get('x')},{action.get('y')})"
    elif action.get("keys"):
        detail_bit = f"[{action.get('keys')}]"
    elif action.get("text"):
        txt = str(action.get("text"))
        preview = txt if len(txt) <= 20 else txt[:20] + "…"
        detail_bit = f'"{preview}"'

    if result.get("ok") is False or result.get("error"):
        err = result.get("error") or result.get("message") or result.get("status") or "failed"
        return f"{act_name}{detail_bit} -> error({err})"
    mode = result.get("mode")
    status_bit = f"ok[{mode}]" if mode else "ok"
    return f"{act_name}{detail_bit} -> {status_bit}"


def _default_cli_event_printer(event: dict[str, Any]) -> None:
    """CLI 默认实时事件流回调：将简洁可读的进度行输出到标准错误流。"""
    ev_type = str(event.get("type") or "raw")
    turn = event.get("turn", 0)
    if ev_type == "thought":
        text = str(event.get("text") or "").strip()
        if not text:
            return
        line = f"[Turn {turn}] 思考: {text}"
    elif ev_type == "action":
        action = event.get("action")
        result = event.get("result")
        detail = _format_cli_action_detail(
            action if isinstance(action, dict) else {},
            result if isinstance(result, dict) else {},
        )
        line = f"[Turn {turn}] 动作: {detail}"
    elif ev_type == "zoom":
        crop_box = event.get("crop_box")
        line = f"[Turn {turn}] 缩放: crop_box={crop_box}"
    elif ev_type == "steer":
        instruction = str(event.get("instruction") or "").strip()
        line = f"[Turn {turn}] 插话: {instruction}"
    elif ev_type == "done":
        summary_text = str(event.get("summary") or "").strip()
        line = f"[Turn {turn}] 完成: {summary_text}"
    elif ev_type == "error":
        err = str(event.get("error") or "").strip()
        line = f"[Turn {turn}] 错误: {err}"
    else:
        line = f"[Turn {turn}] {ev_type}"

    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def main(argv: list[str] | None = None) -> int:
    """CLI 主入口。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    goal = str(args.goal or "").strip()
    if not goal:
        sys.stderr.write("错误: 请通过 --goal 指定要执行的桌面任务目标。\n")
        sys.stderr.flush()
        return 2

    try:
        cap_cfg_cls, cap_stream_cls, prov_cfg_cls, prov_client_cls = _resolve_live_dependencies()
    except ImportError as exc:
        sys.stderr.write(f"错误: 缺少 Live 依赖模块 ({exc})。\n")
        sys.stderr.flush()
        return 1

    provider_cfg = prov_cfg_cls.from_env(preset=args.preset)
    overrides: dict[str, Any] = {}
    if args.model:
        overrides["model"] = args.model
    if args.base_url:
        overrides["base_url"] = args.base_url
    if overrides:
        if is_dataclass(provider_cfg):
            provider_cfg = replace(provider_cfg, **overrides)
        else:
            for k, v in overrides.items():
                setattr(provider_cfg, k, v)

    capture_cfg = _build_capture_config(cap_cfg_cls, args)
    capture = cap_stream_cls(capture_cfg)
    client = prov_client_cls(provider_cfg)

    hud = DesktopOverlayHUD(idle_hide_sec=12.0) if DesktopOverlayHUD is not None else None
    failsafe = FailsafeMonitor(require_active_session=True, stale_lock_ttl_sec=300.0)
    store = ObservationStore(max_entries=20, default_ttl_sec=30.0, persist_to_disk=False)
    policy = PolicyEngine()
    observer = Observer(store=store, failsafe=failsafe, hud=hud)
    executor = ActionExecutor(
        store=store,
        observer=observer,
        policy=policy,
        failsafe=failsafe,
        hud=hud,
    )

    session_cfg = LiveSessionConfig(
        goal=goal,
        target=args.target,
        max_turns=max(1, int(args.max_turns)),
    )
    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        failsafe=failsafe,
        hud=hud,
        session_config=session_cfg,
        on_event=_default_cli_event_printer,
    )

    failsafe.start()
    try:
        summary = asyncio.run(runtime.run(goal=goal))
    finally:
        failsafe.stop()
        if hud is not None and hasattr(hud, "close"):
            try:
                hud.close()
            except Exception:
                pass

    sys.stdout.write(json.dumps(asdict(summary), ensure_ascii=False) + "\n")
    sys.stdout.flush()
    if summary.status in ("completed", "stopped", "yielded_to_user"):
        return 0
    if summary.status == "max_turns":
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
