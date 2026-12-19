"""受控动作调度与批处理执行器：租约校验、后台无焦点操控、原子输入、移动端手势、safety_decision 与 HUD 联动。"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Literal

from agyuse.dpi import get_cursor_pos, get_monitor_for_hwnd, norm_to_physical
from agyuse.failsafe import FailsafeMonitor
from agyuse.observer import ObservationSnapshot, ObservationStore, Observer
from agyuse.policy import (
    PolicyEngine,
    WindowInfo,
    focus_window_by_hwnd,
    get_foreground_window_info,
    get_window_at_point,
    get_window_info,
    list_top_windows,
    redact_sensitive_text,
)
from agyuse.uia import UiaNode

if sys.platform == "win32":
    from agyuse.background_win32 import (
        background_click_postmessage,
        background_click_uia,
        background_key,
        background_type,
        focus_window_smooth,
    )
    from agyuse.input_win32 import (
        click_physical,
        drag_physical,
        long_press_physical,
        move_physical,
        resolve_vk,
        scroll_physical,
        send_hotkey,
        swipe_physical,
        type_text,
    )
    from agyuse.overlay_hud import DesktopOverlayHUD
    from agyuse.visual_indicator import (
        AgentCursorOverlay,
        hide_agent_cursor,
        move_agent_cursor_immediate,
        show_agent_cursor,
    )
else:
    background_click_postmessage = None  # type: ignore[assignment]
    background_click_uia = None  # type: ignore[assignment]
    background_key = None  # type: ignore[assignment]
    background_type = None  # type: ignore[assignment]
    focus_window_smooth = None  # type: ignore[assignment]
    click_physical = None  # type: ignore[assignment]
    drag_physical = None  # type: ignore[assignment]
    long_press_physical = None  # type: ignore[assignment]
    move_physical = None  # type: ignore[assignment]
    resolve_vk = None  # type: ignore[assignment]
    scroll_physical = None  # type: ignore[assignment]
    send_hotkey = None  # type: ignore[assignment]
    swipe_physical = None  # type: ignore[assignment]
    type_text = None  # type: ignore[assignment]
    DesktopOverlayHUD = Any  # type: ignore[assignment,misc]
    AgentCursorOverlay = Any  # type: ignore[assignment,misc]
    hide_agent_cursor = None  # type: ignore[assignment]
    move_agent_cursor_immediate = None  # type: ignore[assignment]
    show_agent_cursor = None  # type: ignore[assignment]

MAX_BATCH_STEPS = 12
MAX_WAIT_MS = 10000

BackgroundMode = Literal["auto", "background", "foreground"]
Direction = Literal["up", "down", "left", "right"]

_CURSOR_ACTION_LABELS: dict[str, str] = {
    "click": "点击",
    "double_click": "双击",
    "right_click": "右键",
    "middle_click": "中键",
    "move": "移动",
    "drag": "拖拽",
    "scroll": "滚动",
    "long_press": "长按",
    "swipe": "滑屏",
    "type": "输入",
    "key": "按键",
    "hotkey": "快捷键",
    "go_back": "后退",
    "go_forward": "前进",
    "focus_window": "切换窗口",
}


def _format_scroll_label(dy: int, dx: int) -> str:
    if dy > 0:
        return "向上滚动"
    if dy < 0:
        return "向下滚动"
    if dx < 0:
        return "向左滚动"
    if dx > 0:
        return "向右滚动"
    return "滚动"


def _format_keys_label(keys: list[str]) -> str:
    formatted = "+".join(
        (k.strip().upper() if len(k.strip()) == 1 else k.strip().capitalize())
        for k in keys
        if k and k.strip()
    )
    if not formatted:
        return "按键"
    prefix = "按键" if len(keys) == 1 else "快捷键"
    return f"{prefix} {formatted}"


def _format_type_cursor_label(
    text: str,
    node: UiaNode | None,
    win: WindowInfo | None,
    sensitive_keywords: list[str],
) -> str:
    if node is not None and node.is_password:
        return "输入密码"
    if win is not None and win.title:
        title_lower = win.title.lower()
        if any(kw and kw in title_lower for kw in sensitive_keywords):
            return "输入文本"
    if redact_sensitive_text(text) == "[REDACTED_SENSITIVE]":
        return "输入文本"
    preview = " ".join((text or "").split())
    if not preview:
        return "输入文本"
    if len(preview) > 10:
        preview = preview[:10] + "…"
    return f'输入 "{preview}"'


class SafetyDecisionError(PermissionError):
    """携带结构化 safety_decision（blocked / require_confirmation）的安全拦截异常。"""

    def __init__(self, reason: str, safety_decision: str = "blocked", tier: str = "unknown") -> None:
        super().__init__(reason)
        self.safety_decision = safety_decision
        self.tier = tier


def _resolve_scroll_deltas(
    scroll_dy: int,
    scroll_dx: int,
    direction: str | None,
    magnitude: int | None,
) -> tuple[int, int]:
    """将 direction + magnitude (0..1000) 折算为滚轮刻度（与显式 scroll_dy/scroll_dx 兼容）。"""
    if scroll_dy != 0 or scroll_dx != 0 or not direction:
        return scroll_dy, scroll_dx
    mag = max(50, min(1000, int(magnitude if magnitude is not None else 300)))
    notches = max(1, int(round(mag / 100.0)))
    d = direction.strip().lower()
    if d == "up":
        return notches, 0
    if d == "down":
        return -notches, 0
    if d == "right":
        return 0, notches
    if d == "left":
        return 0, -notches
    return scroll_dy, scroll_dx


@dataclass
class ActionRequest:
    """单步桌面/移动端投屏操作请求。"""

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
    clear_before_typing: bool = False
    press_enter: bool = False
    duration_ms: int | None = None
    direction: Direction | None = None
    magnitude: int | None = None


def _supports_kwarg(fn: object, name: str) -> bool:
    """检查目标可调用对象是否接受指定关键字参数（兼容旧版 mock lambda）。"""
    try:
        sig = inspect.signature(fn)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == name:
            return True
    return False


class ActionExecutor:
    """协调策略校验、safety_decision、租约校验、后台/前台输入、HUD 与批后观测的核心执行器。"""

    def __init__(
        self,
        store: ObservationStore,
        observer: Observer,
        policy: PolicyEngine,
        failsafe: FailsafeMonitor,
        hud: DesktopOverlayHUD | None = None,
        cursor_overlay: AgentCursorOverlay | None = None,
    ) -> None:
        self._store = store
        self._observer = observer
        self._policy = policy
        self._failsafe = failsafe
        self._hud = hud
        self._cursor = cursor_overlay
        self._last_cursor_pos: tuple[int, int] | None = None
        # 写操作串行互斥锁，防止并发 execute_action / execute_batch 争抢鼠标与焦点
        self._exec_lock = threading.RLock()

    def _notify_hud(self, proc: str | None, target_hwnd: int | None = None) -> None:
        cfg = self._policy.config
        if self._hud is None or not cfg.ambient_hud:
            return
        label = proc or "桌面"
        hk = getattr(cfg, "failsafe_hotkey", "esc")
        if hk == "esc":
            suffix = " · 按 Esc 退出"
        elif hk == "ctrl+alt+esc":
            suffix = " · 按 Ctrl+Alt+Esc 退出"
        else:
            suffix = ""
        text = f"AGYUse 正在操作 {label}{suffix}"
        if target_hwnd:
            try:
                mon = get_monitor_for_hwnd(int(target_hwnd))
                self._hud.show(text, monitor=mon)
                return
            except TypeError:
                pass
            except Exception:
                pass
        self._hud.show(text)

    def _current_cursor_anchor(self, fallback_win: WindowInfo | None = None) -> tuple[int, int]:
        if self._last_cursor_pos is not None:
            return self._last_cursor_pos
        try:
            return get_cursor_pos()
        except Exception:
            pass
        if fallback_win is not None and fallback_win.rect.width > 0 and fallback_win.rect.height > 0:
            return (
                (fallback_win.rect.left + fallback_win.rect.right) // 2,
                (fallback_win.rect.top + fallback_win.rect.bottom) // 2,
            )
        return (0, 0)

    def _show_cursor(
        self,
        px: int,
        py: int,
        label: str,
        *,
        action_kind: str = "move",
        pulse: bool | None = None,
        smooth: bool | None = None,
    ) -> None:
        self._last_cursor_pos = (int(px), int(py))
        cfg = self._policy.config
        if not cfg.visual_indicator:
            return
        use_smooth = bool(getattr(cfg, "cursor_smooth_move", True)) if smooth is None else bool(smooth)
        idle_ms = max(100, int(round(float(getattr(cfg, "cursor_idle_sec", 2.0)) * 1000)))
        if self._cursor is not None:
            self._cursor.move_to(
                px,
                py,
                action_label=label,
                action_kind=action_kind,
                pulse=pulse,
                smooth=use_smooth,
                idle_ms=idle_ms,
            )
        else:
            if sys.platform == "darwin":
                try:
                    from agyuse import macos_overlay

                    macos_overlay.show_agent_cursor_macos(
                        px,
                        py,
                        action_label=label,
                        action_kind=action_kind,
                        pulse=pulse,
                        smooth=use_smooth,
                        idle_ms=idle_ms,
                    )
                except Exception:
                    pass
            elif show_agent_cursor is not None:
                show_agent_cursor(
                    px,
                    py,
                    action_label=label,
                    action_kind=action_kind,
                    pulse=pulse,
                    smooth=use_smooth,
                    idle_ms=idle_ms,
                )

    def _show_cursor_immediate(
        self,
        px: int,
        py: int,
        label: str,
        *,
        action_kind: str = "drag",
    ) -> None:
        self._last_cursor_pos = (int(px), int(py))
        cfg = self._policy.config
        if not cfg.visual_indicator:
            return
        idle_ms = max(100, int(round(float(getattr(cfg, "cursor_idle_sec", 2.0)) * 1000)))
        if self._cursor is not None:
            self._cursor.move_immediate(
                px,
                py,
                action_label=label,
                action_kind=action_kind,
                idle_ms=idle_ms,
            )
        else:
            if sys.platform == "darwin":
                try:
                    from agyuse import macos_overlay

                    macos_overlay.move_agent_cursor_immediate_macos(
                        px,
                        py,
                        action_label=label,
                        action_kind=action_kind,
                        idle_ms=idle_ms,
                    )
                except Exception:
                    pass
            elif move_agent_cursor_immediate is not None:
                move_agent_cursor_immediate(
                    px,
                    py,
                    action_label=label,
                    action_kind=action_kind,
                    idle_ms=idle_ms,
                )

    def _release_hud(self) -> None:
        if self._cursor is not None:
            self._cursor.release()
        else:
            if sys.platform == "darwin":
                try:
                    from agyuse import macos_overlay

                    macos_overlay.hide_agent_cursor_macos()
                except Exception:
                    pass
            elif hide_agent_cursor is not None:
                hide_agent_cursor()
        if self._hud is not None:
            if hasattr(self._hud, "release"):
                self._hud.release()
            else:
                self._hud.hide()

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
                if self._policy.config.auto_focus_target and snap.target_hwnd:
                    bound = get_window_info(snap.target_hwnd)
                    if bound is not None:
                        return snap, None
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
        if req.to_x is not None and req.to_y is not None:
            if req.coord_space == "physical":
                return int(round(req.to_x)), int(round(req.to_y))
            return norm_to_physical(req.to_x, req.to_y, snap.target_rect)

        if req.direction and req.x is not None and req.y is not None:
            dist = max(20, min(1000, int(req.magnitude if req.magnitude is not None else 300)))
            d = req.direction.strip().lower()
            dx = dist if d == "right" else (-dist if d == "left" else 0)
            dy = dist if d == "down" else (-dist if d == "up" else 0)
            if req.coord_space == "physical":
                return int(round(req.x + dx)), int(round(req.y + dy))
            nx = max(0.0, min(1000.0, float(req.x) + dx))
            ny = max(0.0, min(1000.0, float(req.y) + dy))
            return norm_to_physical(nx, ny, snap.target_rect)

        raise ValueError("drag/swipe 动作必须提供终点 (to_x, to_y) 或 (direction, magnitude)。")

    def _check_window_and_audit(
        self,
        win: WindowInfo | None,
        action_desc: str,
        tool_name: str,
        detail: str = "",
        safety_acknowledgement: bool = False,
        keys: list[str] | str | None = None,
        record_audit: bool = True,
    ) -> None:
        """统一策略校验、safety_decision 分级判定与 JSONL 审计；未放行时抛出 SafetyDecisionError。"""
        fs = self._failsafe.status()
        allowed, tier, reason = self._policy.check_write_permission(
            win, action_desc, failsafe_tripped=fs["tripped"], failsafe_reason=fs["reason"]
        )
        if not allowed:
            self._policy.write_audit_log(
                tool=tool_name,
                action=action_desc,
                window=win,
                allowed=False,
                tier=tier,
                detail=detail,
            )
            raise SafetyDecisionError(reason, safety_decision="blocked", tier=tier)

        need_confirm = False
        confirm_msg = ""
        req_confirm_fn = getattr(self._policy, "requires_confirmation", None)
        if callable(req_confirm_fn):
            need_confirm, confirm_msg = req_confirm_fn(win, action_desc, keys=keys)

        if need_confirm:
            if not safety_acknowledgement:
                self._policy.write_audit_log(
                    tool=tool_name,
                    action=action_desc,
                    window=win,
                    allowed=False,
                    tier=tier,
                    detail=f"require_confirmation: {detail}",
                )
                raise SafetyDecisionError(
                    confirm_msg or "该高风险动作需要人工确认后携带 safety_acknowledgement=true 重试。",
                    safety_decision="require_confirmation",
                    tier=tier,
                )
            detail = f"[safety_acknowledged] {detail}".strip()

        if record_audit:
            self._policy.write_audit_log(
                tool=tool_name,
                action=action_desc,
                window=win,
                allowed=True,
                tier=tier,
                detail=detail,
            )

    def _get_bound_window(self, snap: ObservationSnapshot) -> WindowInfo | None:
        if snap.target_hwnd:
            return get_window_info(snap.target_hwnd)
        return None

    def _focus_window(self, hwnd: int) -> bool:
        """按当前平台路由窗口置前逻辑。"""
        if sys.platform == "darwin":
            try:
                from agyuse import macos_quartz

                if macos_quartz.focus_window_macos(hwnd):
                    return True
            except ImportError:
                pass
            return focus_window_by_hwnd(hwnd)
        return bool((focus_window_smooth is not None and focus_window_smooth(hwnd)) or focus_window_by_hwnd(hwnd))

    def _try_auto_focus(self, bound_win: WindowInfo) -> None:
        if not self._policy.config.auto_focus_target:
            raise SafetyDecisionError(
                f"目标窗口 {bound_win.process} (hwnd={bound_win.hwnd}) 不在前台，且 auto_focus_target=false。",
                safety_decision="blocked",
                tier="focus_drift",
            )
        if not self._focus_window(bound_win.hwnd):
            raise RuntimeError(f"无法将目标窗口 {bound_win.process} (hwnd={bound_win.hwnd}) 置前。")
        time.sleep(0.035)

    def _execute_single_step(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
        tool_name: str,
        background_mode: BackgroundMode = "auto",
        safety_acknowledgement: bool = False,
    ) -> dict:
        act = req.action.strip().lower()
        if act == "type_text_at":
            act = "type"
        elif act == "long_press_at":
            act = "long_press"

        if act == "wait":
            if self._failsafe.is_tripped():
                raise SafetyDecisionError(
                    f"Failsafe 已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            ms = max(0, min(MAX_WAIT_MS, int(req.wait_ms)))
            if not self._failsafe.sleep_unless_tripped(ms / 1000.0):
                raise SafetyDecisionError(
                    f"Failsafe 已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            return {"ok": True, "action": "wait", "ms": ms}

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
                if (
                    req.target_title
                    and not req.target_process
                    and req.target_title.lower() in w.title.lower()
                ):
                    chosen = w
                    break
            self._check_window_and_audit(
                chosen, "focus_window", tool_name, safety_acknowledgement=safety_acknowledgement
            )
            assert chosen is not None
            self._notify_hud(chosen.process, target_hwnd=chosen.hwnd)
            ax, ay = self._current_cursor_anchor(chosen)
            self._show_cursor(
                ax,
                ay,
                f"切换 {chosen.process}" if chosen.process else "切换窗口",
                action_kind="nav",
                pulse=False,
                smooth=False,
            )
            if not self._focus_window(chosen.hwnd):
                raise RuntimeError(f"无法将窗口 {chosen.title} (hwnd={chosen.hwnd}) 置前。")
            time.sleep(0.035)
            return {"ok": True, "action": "focus_window", "hwnd": chosen.hwnd}

        bound_win = self._get_bound_window(snap)
        is_bg = bound_win is not None and not bound_win.is_foreground

        if act in {
            "click",
            "double_click",
            "right_click",
            "middle_click",
            "move",
            "drag",
            "scroll",
            "long_press",
            "swipe",
        }:
            px, py, node = self._resolve_point(req, snap)
            cursor_shown = False
            audited_hwnd = 0

            if is_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    act,
                    tool_name,
                    detail=f"({px},{py})",
                    safety_acknowledgement=safety_acknowledgement,
                )
                audited_hwnd = bound_win.hwnd
                self._notify_hud(bound_win.process, target_hwnd=bound_win.hwnd)

                if background_mode in ("auto", "background"):
                    if act == "click" and node is not None:
                        if not cursor_shown:
                            self._show_cursor(
                                px, py, _CURSOR_ACTION_LABELS.get(act, "点击"), action_kind=act, pulse=True
                            )
                            cursor_shown = True
                        if sys.platform == "darwin":
                            try:
                                from agyuse import macos_ax

                                if macos_ax.background_click_ax(bound_win.hwnd, node):
                                    return {"ok": True, "action": act, "at": [px, py], "mode": "bg_ax"}
                            except ImportError:
                                pass
                        elif background_click_uia is not None and background_click_uia(bound_win.hwnd, node):
                            return {"ok": True, "action": act, "at": [px, py], "mode": "bg_uia"}
                    if act in {"click", "right_click", "middle_click"}:
                        if not cursor_shown:
                            self._show_cursor(
                                px, py, _CURSOR_ACTION_LABELS.get(act, "点击"), action_kind=act, pulse=True
                            )
                            cursor_shown = True
                        btn = "left" if act == "click" else ("right" if act == "right_click" else "middle")
                        if (
                            sys.platform != "darwin"
                            and background_click_postmessage is not None
                            and background_click_postmessage(bound_win.hwnd, px, py, button=btn)
                        ):
                            return {"ok": True, "action": act, "at": [px, py], "mode": "bg_msg"}
                    if background_mode == "background":
                        raise RuntimeError(f"动作 {act} 不支持后台无焦点模式。")

                self._try_auto_focus(bound_win)

            hit_win = get_window_at_point(px, py) or get_foreground_window_info()
            self._check_window_and_audit(
                hit_win,
                act,
                tool_name,
                detail=f"({px},{py})",
                safety_acknowledgement=safety_acknowledgement,
                record_audit=(not audited_hwnd or (hit_win is not None and hit_win.hwnd != audited_hwnd)),
            )
            self._notify_hud(
                hit_win.process if hit_win else snap.target_process,
                target_hwnd=hit_win.hwnd if hit_win else snap.target_hwnd,
            )

            is_click_like = act in {
                "click",
                "double_click",
                "right_click",
                "middle_click",
                "drag",
                "long_press",
                "swipe",
            }
            if act == "scroll":
                dy, dx = _resolve_scroll_deltas(
                    req.scroll_dy, req.scroll_dx, req.direction, req.magnitude
                )
                if not cursor_shown:
                    self._show_cursor(
                        px, py, _format_scroll_label(dy, dx), action_kind="scroll", pulse=False
                    )
                    cursor_shown = True
                if sys.platform == "darwin":
                    from agyuse import macos_quartz

                    macos_quartz.scroll_physical_macos(px, py, dy=dy, dx=dx)
                else:
                    scroll_physical(px, py, dy=dy, dx=dx)
                return {"ok": True, "action": act, "at": [px, py], "mode": "fg"}

            end_pt: tuple[int, int] | None = None
            if act in {"drag", "swipe"}:
                ex, ey = self._resolve_end_point(req, snap)
                end_pt = (ex, ey)
                end_win = get_window_at_point(ex, ey) or hit_win
                if end_win is None or (hit_win is not None and end_win.hwnd != hit_win.hwnd):
                    self._check_window_and_audit(
                        end_win,
                        f"{act}_end",
                        tool_name,
                        detail=f"({px},{py})->({ex},{ey})",
                        safety_acknowledgement=safety_acknowledgement,
                        record_audit=False,
                    )

            act_kind = "drag" if act == "swipe" else act
            act_label = _CURSOR_ACTION_LABELS.get(act, "")
            if not cursor_shown:
                self._show_cursor(px, py, act_label, action_kind=act_kind, pulse=is_click_like)
                cursor_shown = True

            if sys.platform == "darwin":
                from agyuse import macos_quartz

                if act == "move":
                    macos_quartz.move_physical_macos(px, py)
                elif act == "click":
                    macos_quartz.click_physical_macos(px, py, button="left", clicks=1)
                elif act == "double_click":
                    macos_quartz.click_physical_macos(px, py, button="left", clicks=2)
                elif act == "right_click":
                    macos_quartz.click_physical_macos(px, py, button="right", clicks=1)
                elif act == "middle_click":
                    macos_quartz.click_physical_macos(px, py, button="middle", clicks=1)
                elif act == "long_press":
                    lp_fn = macos_quartz.long_press_physical_macos
                    lp_kwargs_mac: dict = {"duration_ms": req.duration_ms or 650}
                    if _supports_kwarg(lp_fn, "failsafe"):
                        lp_kwargs_mac["failsafe"] = self._failsafe
                    lp_fn(px, py, **lp_kwargs_mac)
                elif act == "drag":
                    assert end_pt is not None
                    ex, ey = end_pt
                    drag_fn = macos_quartz.drag_physical_macos
                    drag_kwargs_mac: dict = {
                        "on_step": lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        )
                    }
                    if _supports_kwarg(drag_fn, "failsafe"):
                        drag_kwargs_mac["failsafe"] = self._failsafe
                    drag_fn(px, py, ex, ey, **drag_kwargs_mac)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")
                elif act == "swipe":
                    assert end_pt is not None
                    ex, ey = end_pt
                    swipe_fn = macos_quartz.swipe_physical_macos
                    swipe_kwargs_mac: dict = {
                        "duration_ms": req.duration_ms or 280,
                        "on_step": lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        ),
                    }
                    if _supports_kwarg(swipe_fn, "failsafe"):
                        swipe_kwargs_mac["failsafe"] = self._failsafe
                    swipe_fn(px, py, ex, ey, **swipe_kwargs_mac)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")
            else:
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
                elif act == "long_press":
                    lp_kwargs: dict = {"duration_ms": req.duration_ms or 650}
                    if _supports_kwarg(long_press_physical, "failsafe"):
                        lp_kwargs["failsafe"] = self._failsafe
                    long_press_physical(px, py, **lp_kwargs)
                elif act == "drag":
                    assert end_pt is not None
                    ex, ey = end_pt
                    drag_kwargs: dict = {
                        "on_step": lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        )
                    }
                    if _supports_kwarg(drag_physical, "failsafe"):
                        drag_kwargs["failsafe"] = self._failsafe
                    drag_physical(px, py, ex, ey, **drag_kwargs)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")
                elif act == "swipe":
                    assert end_pt is not None
                    ex, ey = end_pt
                    swipe_kwargs: dict = {
                        "duration_ms": req.duration_ms or 280,
                        "on_step": lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        ),
                    }
                    if _supports_kwarg(swipe_physical, "failsafe"):
                        swipe_kwargs["failsafe"] = self._failsafe
                    swipe_physical(px, py, ex, ey, **swipe_kwargs)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")

            return {"ok": True, "action": act, "at": [px, py], "mode": "fg"}

        if act == "type":
            if req.text is None:
                raise ValueError("type 动作必须提供 text 参数。")
            node: UiaNode | None = None
            click_pt: tuple[int, int] | None = None
            if req.ref_id:
                node = snap.nodes.get(req.ref_id)
                if node is None:
                    raise ValueError(f"在观测 {snap.observation_id} 中未找到 ref_id={req.ref_id}")
                click_pt = (
                    (node.physical_rect.left + node.physical_rect.right) // 2,
                    (node.physical_rect.top + node.physical_rect.bottom) // 2,
                )
            elif req.x is not None and req.y is not None:
                if req.coord_space == "physical":
                    click_pt = (int(round(req.x)), int(round(req.y)))
                else:
                    click_pt = norm_to_physical(req.x, req.y, snap.target_rect)

            pwd_tag = ", masked=true" if (node is not None and node.is_password) else ""
            type_audit_detail = f"len={len(req.text)}, method={req.input_method}{pwd_tag}"
            audited_hwnd = 0

            if is_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    "type",
                    tool_name,
                    detail=type_audit_detail,
                    safety_acknowledgement=safety_acknowledgement,
                )
                audited_hwnd = bound_win.hwnd
                self._notify_hud(bound_win.process, target_hwnd=bound_win.hwnd)
                type_label = _format_type_cursor_label(
                    req.text, node, bound_win, self._policy.config.confirm_title_keywords
                )

                if background_mode in ("auto", "background"):
                    if click_pt is not None:
                        self._show_cursor(
                            click_pt[0], click_pt[1], type_label, action_kind="type", pulse=False
                        )
                        if (
                            node is None
                            and sys.platform != "darwin"
                            and background_click_postmessage is not None
                        ):
                            background_click_postmessage(bound_win.hwnd, click_pt[0], click_pt[1])
                    else:
                        ax, ay = self._current_cursor_anchor(bound_win)
                        self._show_cursor(
                            ax, ay, type_label, action_kind="type", pulse=False, smooth=False
                        )
                    if sys.platform == "darwin":
                        ok_bg = False
                        used_bg = "ax_unavailable"
                        if node is not None and not req.press_enter:
                            try:
                                from agyuse import macos_ax

                                if macos_ax.try_ax_set_value(
                                    bound_win.hwnd,
                                    node,
                                    req.text,
                                    clear_before_typing=req.clear_before_typing,
                                ):
                                    ok_bg = True
                                    used_bg = "ax_value"
                            except ImportError:
                                pass
                    elif background_type is not None:
                        ok_bg, used_bg = background_type(
                            bound_win.hwnd,
                            req.text,
                            ref_node=node,
                            clear_before_typing=req.clear_before_typing,
                            press_enter=req.press_enter,
                        )
                    else:
                        ok_bg, used_bg = False, "unsupported_platform"
                    if ok_bg:
                        return {"ok": True, "action": "type", "method": used_bg, "mode": "bg"}
                    if background_mode == "background":
                        raise RuntimeError(f"后台无焦点输入失败 ({used_bg})。")

                self._try_auto_focus(bound_win)

            fg = get_foreground_window_info()
            if click_pt is not None:
                px, py = click_pt
                hit_win = get_window_at_point(px, py) or fg
                self._check_window_and_audit(
                    hit_win,
                    "type",
                    tool_name,
                    detail=type_audit_detail,
                    safety_acknowledgement=safety_acknowledgement,
                    record_audit=(not audited_hwnd or (hit_win is not None and hit_win.hwnd != audited_hwnd)),
                )
                self._notify_hud(
                    hit_win.process if hit_win else snap.target_process,
                    target_hwnd=hit_win.hwnd if hit_win else snap.target_hwnd,
                )
                type_label = _format_type_cursor_label(
                    req.text, node, hit_win, self._policy.config.confirm_title_keywords
                )
                self._show_cursor(px, py, type_label, action_kind="type", pulse=True)
                if sys.platform == "darwin":
                    from agyuse import macos_quartz

                    macos_quartz.click_physical_macos(px, py, button="left", clicks=1)
                else:
                    click_physical(px, py, button="left", clicks=1)
                time.sleep(0.01)
                target_win = hit_win
            else:
                self._check_window_and_audit(
                    fg,
                    "type",
                    tool_name,
                    detail=type_audit_detail,
                    safety_acknowledgement=safety_acknowledgement,
                    record_audit=(not audited_hwnd or (fg is not None and fg.hwnd != audited_hwnd)),
                )
                self._notify_hud(
                    fg.process if fg else snap.target_process,
                    target_hwnd=fg.hwnd if fg else snap.target_hwnd,
                )
                type_label = _format_type_cursor_label(
                    req.text, node, fg, self._policy.config.confirm_title_keywords
                )
                ax, ay = self._current_cursor_anchor(fg)
                self._show_cursor(
                    ax, ay, type_label, action_kind="type", pulse=False, smooth=False
                )
                target_win = fg

            if sys.platform == "darwin":
                from agyuse import macos_quartz

                if req.clear_before_typing:
                    macos_quartz.send_hotkey_macos(["cmd", "a"], failsafe=self._failsafe)
                    time.sleep(0.008)
                    macos_quartz.send_hotkey_macos(["backspace"], failsafe=self._failsafe)
                    time.sleep(0.008)

                used = macos_quartz.type_text_macos(
                    text=req.text,
                    method=req.input_method,
                    target_hwnd=target_win.hwnd if target_win else 0,
                    ref_node=node,
                    clear_before_typing=req.clear_before_typing,
                )
                if req.press_enter:
                    time.sleep(0.008)
                    macos_quartz.send_hotkey_macos(["enter"], failsafe=self._failsafe)
            else:
                if req.clear_before_typing:
                    send_hotkey(["ctrl", "a"], failsafe=self._failsafe)
                    time.sleep(0.008)
                    send_hotkey(["backspace"], failsafe=self._failsafe)
                    time.sleep(0.008)

                used = type_text(
                    text=req.text,
                    method=req.input_method,
                    target_hwnd=target_win.hwnd if target_win else 0,
                    ref_node=node,
                    clear_before_typing=req.clear_before_typing,
                )
                if req.press_enter:
                    time.sleep(0.008)
                    send_hotkey(["enter"], failsafe=self._failsafe)
            return {"ok": True, "action": "type", "method": used, "mode": "fg"}

        if act in {"go_back", "go_forward"}:
            nav_vk = 0xA6 if act == "go_back" else 0xA7
            if sys.platform == "darwin":
                nav_keys = ["cmd", "["] if act == "go_back" else ["cmd", "]"]
            else:
                nav_keys = ["alt", "left"] if act == "go_back" else ["alt", "right"]
            nav_label = _CURSOR_ACTION_LABELS.get(act, "导航")
            audited_hwnd = 0

            if is_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    act,
                    tool_name,
                    detail=act,
                    safety_acknowledgement=safety_acknowledgement,
                    keys=nav_keys,
                )
                audited_hwnd = bound_win.hwnd
                self._notify_hud(bound_win.process, target_hwnd=bound_win.hwnd)
                ax, ay = self._current_cursor_anchor(bound_win)
                self._show_cursor(ax, ay, nav_label, action_kind="nav", pulse=False, smooth=False)
                if (
                    sys.platform != "darwin"
                    and background_mode in ("auto", "background")
                    and background_key is not None
                    and background_key(bound_win.hwnd, nav_vk)
                ):
                    return {"ok": True, "action": act, "mode": "bg_msg"}
                if background_mode == "background":
                    raise RuntimeError(f"动作 {act} 不支持后台无焦点模式。")
                self._try_auto_focus(bound_win)

            fg = get_foreground_window_info()
            self._check_window_and_audit(
                fg,
                act,
                tool_name,
                detail=act,
                safety_acknowledgement=safety_acknowledgement,
                keys=nav_keys,
                record_audit=(not audited_hwnd or (fg is not None and fg.hwnd != audited_hwnd)),
            )
            self._notify_hud(
                fg.process if fg else snap.target_process,
                target_hwnd=fg.hwnd if fg else snap.target_hwnd,
            )
            ax, ay = self._current_cursor_anchor(fg)
            self._show_cursor(ax, ay, nav_label, action_kind="nav", pulse=False, smooth=False)
            if sys.platform == "darwin":
                from agyuse import macos_quartz

                macos_quartz.send_hotkey_macos(nav_keys, failsafe=self._failsafe)
            else:
                send_hotkey(nav_keys, failsafe=self._failsafe)
            return {"ok": True, "action": act, "mode": "fg"}

        if act in {"key", "hotkey"}:
            keys = list(req.keys or ([] if not req.text else [req.text]))
            if not keys:
                raise ValueError(f"{act} 动作必须提供 keys 列表。")
            key_label = _format_keys_label(keys)
            audited_hwnd = 0

            if is_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    act,
                    tool_name,
                    detail="+".join(keys),
                    safety_acknowledgement=safety_acknowledgement,
                    keys=keys,
                )
                audited_hwnd = bound_win.hwnd
                self._notify_hud(bound_win.process, target_hwnd=bound_win.hwnd)
                ax, ay = self._current_cursor_anchor(bound_win)
                self._show_cursor(ax, ay, key_label, action_kind=act, pulse=False, smooth=False)

                if (
                    sys.platform != "darwin"
                    and background_mode in ("auto", "background")
                    and len(keys) == 1
                    and resolve_vk is not None
                    and background_key is not None
                ):
                    try:
                        vk = resolve_vk(keys[0])
                    except ValueError:
                        vk = 0
                    if vk and background_key(bound_win.hwnd, vk):
                        return {"ok": True, "action": act, "keys": keys, "mode": "bg_msg"}
                if background_mode == "background":
                    raise RuntimeError(f"按键 {keys} 不支持后台无焦点模式。")

                self._try_auto_focus(bound_win)

            fg = get_foreground_window_info()
            self._check_window_and_audit(
                fg,
                act,
                tool_name,
                detail="+".join(keys),
                safety_acknowledgement=safety_acknowledgement,
                keys=keys,
                record_audit=(not audited_hwnd or (fg is not None and fg.hwnd != audited_hwnd)),
            )
            self._notify_hud(
                fg.process if fg else snap.target_process,
                target_hwnd=fg.hwnd if fg else snap.target_hwnd,
            )
            ax, ay = self._current_cursor_anchor(fg)
            self._show_cursor(ax, ay, key_label, action_kind=act, pulse=False, smooth=False)
            if sys.platform == "darwin":
                from agyuse import macos_quartz

                macos_quartz.send_hotkey_macos(keys, failsafe=self._failsafe)
            else:
                send_hotkey(keys, failsafe=self._failsafe)
            return {"ok": True, "action": act, "keys": keys, "mode": "fg"}

        raise ValueError(f"不支持的动作类型: {req.action!r}")

    def execute_action(
        self,
        observation_id: str,
        req: ActionRequest,
        allow_focus_change: bool = False,
        observe_after: bool = False,
        include_screenshot: bool = False,
        background_mode: BackgroundMode = "auto",
        safety_acknowledgement: bool = False,
    ) -> tuple[dict, bytes | None]:
        """执行单步操作并可选返回紧凑新观测。"""
        with self._exec_lock:
            snap, err = self._validate_lease(observation_id, allow_focus_change)
            if err or snap is None:
                return {"ok": False, "error": err}, None

            t0 = time.monotonic()
            try:
                res = self._execute_single_step(
                    req,
                    snap,
                    tool_name="computer_act",
                    background_mode=background_mode,
                    safety_acknowledgement=safety_acknowledgement,
                )
            except SafetyDecisionError as exc:
                self._release_hud()
                return {
                    "ok": False,
                    "action": req.action,
                    "error": str(exc),
                    "safety_decision": exc.safety_decision,
                    "tier": exc.tier,
                }, None
            except Exception as exc:
                self._release_hud()
                if self._failsafe.is_tripped():
                    return {
                        "ok": False,
                        "action": req.action,
                        "error": str(exc),
                        "safety_decision": "blocked",
                        "tier": "failsafe",
                    }, None
                return {"ok": False, "action": req.action, "error": str(exc)}, None

            compact_res: dict = {
                "ok": True,
                "action": res.get("action", req.action),
                "ms": int(round((time.monotonic() - t0) * 1000)),
            }
            if "mode" in res:
                compact_res["mode"] = res["mode"]

            jpeg_bytes: bytes | None = None
            if observe_after:
                obs_payload, jpeg_bytes = self._observer.observe(
                    target=snap.target,
                    include_screenshot=include_screenshot,
                    compact=True,
                    diff=True,
                )
                compact_res["observation"] = obs_payload
            return compact_res, jpeg_bytes

    def execute_batch(
        self,
        observation_id: str,
        steps: list[ActionRequest],
        allow_focus_change: bool = False,
        observe_after: bool = True,
        include_screenshot: bool = False,
        background_mode: BackgroundMode = "auto",
        safety_acknowledgement: bool = False,
    ) -> tuple[dict, bytes | None]:
        """顺序执行最多 12 步动作，遇安全拦截或错误立即中止，末步可选统一紧凑差分观测。"""
        if not steps:
            return {"ok": False, "error": "steps 不能为空。"}, None
        if len(steps) > MAX_BATCH_STEPS:
            return {
                "ok": False,
                "error": f"单次批处理最多允许 {MAX_BATCH_STEPS} 步，当前为 {len(steps)} 步。",
            }, None

        with self._exec_lock:
            snap, err = self._validate_lease(observation_id, allow_focus_change)
            if err or snap is None:
                return {"ok": False, "error": err}, None

            t0 = time.monotonic()
            completed = 0
            failed_step: dict | None = None
            safety_decision: str | None = None
            n_steps = len(steps)

            for idx, step in enumerate(steps):
                try:
                    # 每步执行前强制复检 Failsafe 状态与前台系统安全边界
                    if self._failsafe.is_tripped():
                        raise SafetyDecisionError(
                            f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                            safety_decision="blocked",
                            tier="failsafe",
                        )
                    fg_check = get_foreground_window_info()
                    if fg_check is not None:
                        fg_tier = self._policy.classify_process(fg_check.process, fg_check.is_elevated)
                        if fg_tier == "hard_block":
                            raise SafetyDecisionError(
                                f"检测到前台窗口切换至系统安全边界 {fg_check.process}（UAC/锁屏），批处理已立即中止。",
                                safety_decision="blocked",
                                tier="hard_block",
                            )

                    step_res = self._execute_single_step(
                        step,
                        snap,
                        tool_name="computer_batch",
                        background_mode=background_mode,
                        safety_acknowledgement=safety_acknowledgement,
                    )
                    completed += 1
                    if step_res.get("action") == "focus_window" and step_res.get("hwnd"):
                        new_win = get_window_info(int(step_res["hwnd"]))
                        if new_win is not None:
                            t_lower = (snap.target or "").strip().lower()
                            use_new_rect = (
                                t_lower in {"active_window", "foreground"}
                                or t_lower.startswith(("hwnd:", "process:"))
                            ) and new_win.rect.width > 0 and new_win.rect.height > 0
                            snap = replace(
                                snap,
                                target_rect=new_win.rect if use_new_rect else snap.target_rect,
                                foreground_hwnd=new_win.hwnd,
                                foreground_process=new_win.process,
                                foreground_title=new_win.title,
                                target_hwnd=new_win.hwnd,
                                target_process=new_win.process,
                                target_title=new_win.title,
                            )
                    if idx + 1 < n_steps:
                        time.sleep(0.005)
                except SafetyDecisionError as exc:
                    self._release_hud()
                    safety_decision = exc.safety_decision
                    failed_step = {
                        "i": idx,
                        "action": step.action,
                        "error": str(exc),
                        "safety_decision": exc.safety_decision,
                        "tier": exc.tier,
                    }
                    break
                except Exception as exc:
                    self._release_hud()
                    if self._failsafe.is_tripped():
                        safety_decision = "blocked"
                        failed_step = {
                            "i": idx,
                            "action": step.action,
                            "error": str(exc),
                            "safety_decision": "blocked",
                            "tier": "failsafe",
                        }
                    else:
                        failed_step = {
                            "i": idx,
                            "action": step.action,
                            "error": str(exc),
                        }
                    break

            ok = failed_step is None
            out: dict = {
                "ok": ok,
                "done": completed,
                "total": n_steps,
                "ms": int(round((time.monotonic() - t0) * 1000)),
            }
            if failed_step is not None:
                out["failed_step"] = failed_step
                out["halted_at_index"] = failed_step["i"]
            if safety_decision is not None:
                out["safety_decision"] = safety_decision

            jpeg_bytes: bytes | None = None
            if observe_after:
                obs_payload, jpeg_bytes = self._observer.observe(
                    target=snap.target,
                    include_screenshot=include_screenshot,
                    compact=True,
                    diff=True,
                )
                out["observation"] = obs_payload
            return out, jpeg_bytes
