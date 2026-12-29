"""受控动作调度与批处理执行器：租约校验、后台无焦点操控、原子输入、移动端手势、safety_decision 与 HUD 联动。"""

from __future__ import annotations

import fnmatch
import importlib
import inspect
import math
import sys
import threading
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

from agyuse import dpi as _dpi_mod
from agyuse import policy as _policy_mod
from agyuse.annotation_overlay import (
    DEFAULT_ANNOTATION_DURATION_MS,
    AnnotationStyle,
)
from agyuse.config import (
    VALID_SPEED_PROFILES,
    SpeedProfile,
    get_speed_profile_params,
    normalize_process_name,
)
from agyuse.dpi import Rect, get_cursor_pos, get_monitor_for_hwnd, norm_to_physical
from agyuse.failsafe import FailsafeMonitor
from agyuse.hot_state import HotObservationCache, wait_for_ui_settle
from agyuse.observer import (
    ObservationSnapshot,
    ObservationStore,
    Observer,
    _capture_pil_for_ocr,
)
from agyuse.ocr import is_native_ocr_available, recognize_image_ocr
from agyuse.pointer_lease import LeaseState, PointerLease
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
from agyuse.uia import (
    UiaNode,
    capture_same_pid_popup_nodes,
    capture_uia_tree,
    find_matching_uia_node,
)
from agyuse.visual_guard import DriftCheckResult, PreClickDriftGuard, RepeatClickHint, RepeatClickTracker

if TYPE_CHECKING:
    from PIL import Image

if sys.platform == "win32":
    from agyuse import background_win32 as _bg_win32_mod
    from agyuse import input_win32 as _input_win32_mod
    from agyuse.annotation_overlay import AnnotationOverlay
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
    try:
        from agyuse.background_win32 import background_scroll_postmessage
    except Exception:  # pragma: no cover - 兼容并行模块未导出时的动态查找
        background_scroll_postmessage = None  # type: ignore[assignment]
    try:
        from agyuse.input_win32 import try_uia_set_value
    except Exception:  # pragma: no cover - 兼容并行模块未导出时的动态查找
        try_uia_set_value = None  # type: ignore[assignment]
    from agyuse.overlay_hud import DesktopOverlayHUD
    from agyuse.visual_indicator import (
        AgentCursorOverlay,
        hide_agent_cursor,
        move_agent_cursor_immediate,
        show_agent_cursor,
    )
else:
    _bg_win32_mod = None
    _input_win32_mod = None
    background_click_postmessage = None  # type: ignore[assignment]
    background_click_uia = None  # type: ignore[assignment]
    background_key = None  # type: ignore[assignment]
    background_scroll_postmessage = None  # type: ignore[assignment]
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
    try_uia_set_value = None  # type: ignore[assignment]
    type_text = None  # type: ignore[assignment]
    DesktopOverlayHUD = Any  # type: ignore[assignment,misc]
    AgentCursorOverlay = Any  # type: ignore[assignment,misc]
    AnnotationOverlay = Any  # type: ignore[assignment,misc]
    hide_agent_cursor = None  # type: ignore[assignment]
    move_agent_cursor_immediate = None  # type: ignore[assignment]
    show_agent_cursor = None  # type: ignore[assignment]

MAX_BATCH_STEPS = 12
MAX_WAIT_MS = 10000
_DEFAULT_RECOGNIZE_IMAGE_OCR = recognize_image_ocr
_VISUAL_ONLY_STEP_ACTIONS = frozenset({"wait", "annotate", "clear_annotations"})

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
    "annotate": "圈注",
    "clear_annotations": "清除圈注",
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

    def __init__(
        self,
        reason: str,
        safety_decision: str = "blocked",
        tier: str = "unknown",
        target_rect: Rect | None = None,
    ) -> None:
        super().__init__(reason)
        self.safety_decision = safety_decision
        self.tier = tier
        self.target_rect = target_rect


class _HumanYieldInterrupt(Exception):
    """检测到用户物理鼠标移动接管时触发的柔性让权中断（非异常错误）。"""


class _SoftInterrupt(Exception):
    """检测到单击 Esc 时触发的软中断（仅取消当前批次/等待，不触发死锁）。"""


class SelectorNotFoundError(RuntimeError):
    """本地动态语义选择器在 wait_appear_ms 内未命中可见启用控件时抛出。"""

    def __init__(self, message: str, selector: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.selector = selector or {}


class AssertionFailedError(RuntimeError):
    """O3 推测式步骤断言（expect_window_title / expect_node_name）未满足时抛出。"""


def _matches_expectation(expected: str, actual: str) -> bool:
    """支持大小写不敏感子串或 * / ? 通配符匹配。"""
    pat = (expected or "").strip().lower()
    if not pat:
        return True
    act_val = (actual or "").lower()
    if "*" in pat or "?" in pat:
        return fnmatch.fnmatchcase(act_val, pat)
    return pat in act_val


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
    # v0.6.0：屏幕极光圈注高亮参数
    annotate_style: AnnotationStyle = "aurora"
    annotate_label: str | None = None
    annotate_step: int | None = None
    annotate_box: list[float] | None = None
    # v0.6.0：本地动态语义选择器参数
    match_name: str | None = None
    match_role: str | None = None
    match_automation_id: str | None = None
    wait_appear_ms: int = 1200
    # v0.8.2：O1 三档调速与 O3 推测式步骤预期断言
    speed_profile: SpeedProfile | None = None
    expect_window_title: str | None = None
    expect_node_name: str | None = None


def _resolve_macos_submod(name: str) -> Any:
    """动态解析 agyuse.<name>，同时兼容 setattr(agyuse, ...) 与 setitem(sys.modules, ...) 测试替身。"""
    import agyuse as _pkg

    full_name = f"agyuse.{name}"
    attr_mod = getattr(_pkg, name, None)
    sys_mod = sys.modules.get(full_name)
    if attr_mod is not None and getattr(attr_mod, "__file__", None) is None:
        return attr_mod
    if sys_mod is not None and getattr(sys_mod, "__file__", None) is None:
        return sys_mod
    if sys_mod is not None:
        return sys_mod
    if attr_mod is not None:
        return attr_mod
    return importlib.import_module(full_name)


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


def _call_macos_background_click_ax(
    macos_ax: Any, hwnd: int, node: UiaNode, px: int, py: int
) -> bool:
    """兼容 2 参数/4 参数的 macOS AX 后台点击，并显式解包元组返回值防止假成功。"""
    fn = macos_ax.background_click_ax
    try:
        sig = inspect.signature(fn)
        params = list(sig.parameters.values())
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        pos_count = sum(
            1
            for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        )
        if has_var_pos or pos_count >= 4:
            res = fn(hwnd, node, px, py)
        else:
            res = fn(hwnd, node)
    except (TypeError, ValueError):
        res = fn(hwnd, node)
    return bool(res[0]) if isinstance(res, tuple) else bool(res)


def _call_macos_click(
    macos_quartz: Any,
    px: int,
    py: int,
    *,
    button: str = "left",
    clicks: int = 1,
    speed_profile: str | None = None,
) -> None:
    """兼容 clicks 与 double 两种签名的 macOS 前台点击，并按需透传 speed_profile。"""
    fn = macos_quartz.click_physical_macos
    extra: dict[str, Any] = {}
    if speed_profile is not None and _supports_kwarg(fn, "speed_profile"):
        extra["speed_profile"] = speed_profile
    if _supports_kwarg(fn, "clicks"):
        fn(px, py, button=button, clicks=clicks, **extra)
    else:
        fn(px, py, button=button, double=(clicks == 2), **extra)


def _call_macos_send_hotkey(
    macos_quartz: Any, keys: list[str], failsafe: FailsafeMonitor
) -> None:
    """兼容是否接收 failsafe 参数的 macOS 热键发送。"""
    fn = macos_quartz.send_hotkey_macos
    if _supports_kwarg(fn, "failsafe"):
        fn(keys, failsafe=failsafe)
        return
    has_esc = any(str(k).strip().lower() in {"esc", "escape"} for k in keys)
    sup = getattr(failsafe, "suppress_self_escape", None)
    if has_esc and callable(sup):
        with sup():
            fn(keys)
    else:
        fn(keys)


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
        annotation_overlay: AnnotationOverlay | None = None,
        hot_cache: HotObservationCache | None = None,
    ) -> None:
        self._store = store
        self._observer = observer
        self._policy = policy
        self._failsafe = failsafe
        self._hud = hud
        self._cursor = cursor_overlay
        self._annotation = annotation_overlay
        self._hot_cache = (
            hot_cache if hot_cache is not None else getattr(observer, "_hot_cache", None)
        )
        self._last_cursor_pos: tuple[int, int] | None = None
        # v0.9.0：非独占指针借用、点击前防漂移与重复点击无反应统计器
        self._pointer_lease = PointerLease()
        self._drift_guard = PreClickDriftGuard()
        self._repeat_clicks = RepeatClickTracker()
        # 写操作串行互斥锁，防止并发 execute_action / execute_batch 争抢鼠标与焦点
        self._exec_lock = threading.RLock()
        # O4：线程安全动作执行耗时与吞吐率遥测统计
        self._telemetry_lock = threading.Lock()
        self._act_count: int = 0
        self._total_act_ms: float = 0.0
        self._last_act_ms: float = 0.0
        self._peak_actions_per_min: float = 0.0

    @property
    def pointer_lease(self) -> PointerLease:
        """返回只读非独占指针借用状态机实例。"""
        return self._pointer_lease

    @property
    def drift_guard(self) -> PreClickDriftGuard:
        """返回只读点击前邻域像素防漂移守卫实例。"""
        return self._drift_guard

    @property
    def repeat_clicks(self) -> RepeatClickTracker:
        """返回只读重复点击无反应统计器实例。"""
        return self._repeat_clicks

    def check_pre_click_drift(
        self,
        snap: ObservationSnapshot,
        px: int,
        py: int,
        current_image: Image.Image | None,
    ) -> DriftCheckResult | None:
        """在策略开启且具备参考帧与当前帧时，按局部像素坐标执行点击前邻域防漂移校验。"""
        cfg = self._policy.config
        if not bool(getattr(cfg, "pre_click_drift_guard", True)):
            return None
        before_image = getattr(snap, "reference_image", None)
        if before_image is None or current_image is None:
            return None

        rect = getattr(snap, "capture_rect", None) or snap.target_rect
        local_x = int(px) - int(rect.left)
        local_y = int(py) - int(rect.top)
        if (
            rect.width > 0
            and rect.height > 0
            and before_image.width > 0
            and before_image.height > 0
            and (before_image.width != rect.width or before_image.height != rect.height)
        ):
            local_x = int(round(local_x * (before_image.width / float(rect.width))))
            local_y = int(round(local_y * (before_image.height / float(rect.height))))

        target_key = f"{snap.target}:{snap.target_hwnd}:{local_x // 8}:{local_y // 8}"
        return self._drift_guard.check(
            target_key=target_key,
            before_image=before_image,
            current_image=current_image,
            cx=local_x,
            cy=local_y,
        )

    def record_click_feedback(
        self,
        target_key: str,
        px: int,
        py: int,
        visual_changed: bool,
    ) -> RepeatClickHint:
        """记录点击后的视觉反馈并返回重复点击无反应纠偏提示。"""
        return self._repeat_clicks.record_click(
            target_key=target_key,
            cx=int(px),
            cy=int(py),
            visual_changed=bool(visual_changed),
        )

    def _record_act_telemetry(self, elapsed_ms: float, action_count: int = 1) -> None:
        """记录单步或批处理动作执行耗时与折算吞吐率（actions/min）。"""
        count = max(1, int(action_count))
        ms_val = max(0.0, float(elapsed_ms))
        safe_sec = max(0.0001, ms_val / 1000.0)
        apm = (float(count) / safe_sec) * 60.0
        with self._telemetry_lock:
            self._act_count += count
            self._total_act_ms += ms_val
            self._last_act_ms = ms_val
            if apm > self._peak_actions_per_min:
                self._peak_actions_per_min = apm

    def get_telemetry(self) -> dict[str, Any]:
        """返回动作执行耗时、峰值吞吐率与 SayHand 守护状态遥测快照。"""
        with self._telemetry_lock:
            cnt = self._act_count
            avg_ms = round(self._total_act_ms / cnt, 3) if cnt > 0 else 0.0
            last_ms = round(self._last_act_ms, 3)
            peak_apm = round(self._peak_actions_per_min, 1)

        cfg = self._policy.config
        frame_history_pages = 0
        fh = getattr(self._observer, "frame_history", None)
        if fh is not None and hasattr(fh, "stats"):
            try:
                frame_history_pages = int(fh.stats().get("pages", 0))
            except Exception:
                frame_history_pages = 0

        return {
            "act_count": cnt,
            "last_act_ms": last_ms,
            "avg_act_ms": avg_ms,
            "peak_actions_per_min": peak_apm,
            "sayhand_guards": {
                "pointer_lease_enabled": bool(getattr(cfg, "pointer_lease_enabled", True)),
                "pointer_lease_active": self._pointer_lease.state != LeaseState.FREE,
                "pointer_lease_state": self._pointer_lease.state.value,
                "pre_click_drift_guard": bool(getattr(cfg, "pre_click_drift_guard", True)),
                "frame_history_enabled": bool(getattr(cfg, "frame_history_enabled", True)),
                "frame_history_pages": frame_history_pages,
            },
        }

    def _resolve_speed_profile(self, req: ActionRequest | None = None) -> str:
        """解析有效动作调速档位：步骤显式指定优先，否则继承策略配置（默认 balanced）。"""
        if req is not None and isinstance(req.speed_profile, str):
            cand = req.speed_profile.strip().lower()
            if cand in VALID_SPEED_PROFILES:
                return cand
        raw_cfg_prof = getattr(self._policy.config, "speed_profile", "balanced")
        cfg_prof = raw_cfg_prof.strip().lower() if isinstance(raw_cfg_prof, str) else "balanced"
        return cfg_prof if cfg_prof in VALID_SPEED_PROFILES else "balanced"

    def _resolve_speed_params(self, req: ActionRequest | None = None) -> dict[str, float | int]:
        """获取有效动作调速档位对应的物理参数表。"""
        return get_speed_profile_params(self._resolve_speed_profile(req))

    def _resolve_inter_step_sec(self, req: ActionRequest | None = None) -> float:
        """解析批处理步间停顿（秒）：balanced 严格保持既有 0.005s 基线，fast 收敛至 0.002s，deliberate 为 0.140s。"""
        profile = self._resolve_speed_profile(req)
        if profile == "balanced":
            return 0.005
        params = get_speed_profile_params(profile)
        raw_sec = float(params.get("inter_step_sec", 0.005))
        if profile == "fast":
            return min(0.002, raw_sec)
        return raw_sec

    def _mark_agent_key_activity(self, grace_ms: int = 350) -> None:
        """通知 Failsafe 哨兵进入 Agent 自发按键抑制窗口，避免误触发人类键盘让权。"""
        mark_fn = getattr(self._failsafe, "mark_agent_key_activity", None)
        if callable(mark_fn):
            try:
                mark_fn(grace_ms=grace_ms)
            except Exception:
                pass

    def _human_yield_message(self) -> str:
        """提取最新的人机共驾柔性让权原因文案（兼容鼠标位移与物理键盘接管）。"""
        try:
            reason = str(self._failsafe.status().get("yield_reason") or "").strip()
            if reason:
                return reason
        except Exception:
            pass
        return "检测到用户物理键鼠接管，AGYUse 已柔性让出控制权（未触发死锁，可随时继续）"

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
        self._show_or_update_hud(text, target_hwnd=target_hwnd)

    def _show_or_update_hud(self, text: str, target_hwnd: int | None = None) -> None:
        cfg = self._policy.config
        if self._hud is None or not cfg.ambient_hud:
            return
        if target_hwnd:
            try:
                mon = get_monitor_for_hwnd(int(target_hwnd))
                self._hud.show(text, monitor=mon)
                return
            except TypeError:
                pass
            except Exception:
                pass
        if hasattr(self._hud, "is_visible") and hasattr(self._hud, "update_status"):
            try:
                if self._hud.is_visible():
                    self._hud.update_status(text)
                    return
            except Exception:
                pass
        self._hud.show(text)

    def _hide_cursor_only(self) -> None:
        if self._cursor is not None:
            if hasattr(self._cursor, "release"):
                self._cursor.release()
            else:
                self._cursor.hide()
        else:
            if sys.platform == "darwin":
                try:
                    macos_overlay = _resolve_macos_submod("macos_overlay")

                    macos_overlay.hide_agent_cursor_macos()
                except Exception:
                    pass
            elif hide_agent_cursor is not None:
                hide_agent_cursor()

    def _record_agent_cursor_pos(self, px: int, py: int) -> None:
        cfg = self._policy.config
        grace_ms = int(getattr(cfg, "human_yield_grace_ms", 280))
        self._failsafe.record_agent_cursor(px, py, grace_ms=grace_ms)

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
                    macos_overlay = _resolve_macos_submod("macos_overlay")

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
                    macos_overlay = _resolve_macos_submod("macos_overlay")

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
        self._hide_cursor_only()
        if self._annotation is not None:
            if hasattr(self._annotation, "release"):
                self._annotation.release()
            elif hasattr(self._annotation, "clear"):
                self._annotation.clear()
        if self._hud is not None:
            if hasattr(self._hud, "release"):
                self._hud.release()
            else:
                self._hud.hide()

    def _invalidate_hot_cache(self, *hwnds: int | None) -> None:
        """写入或切窗后立即失效受影响的 UIA 热缓存条目。"""
        if self._hot_cache is None:
            return
        valid = {int(h) for h in hwnds if h}
        if not valid:
            self._hot_cache.invalidate(None)
            return
        for h in valid:
            self._hot_cache.invalidate(h)

    def _settle_before_observe(
        self,
        snap: ObservationSnapshot,
        had_write: bool,
        speed_profile: str | None = None,
    ) -> None:
        """在真实写操作后的 observe_after 之前执行轻量 UI 稳态等待（受 speed_profile 调速缩放）。"""
        if not had_write:
            return
        cfg = self._policy.config
        if not bool(getattr(cfg, "ui_settle_enabled", True)):
            return
        profile = speed_profile or str(getattr(cfg, "speed_profile", "balanced") or "balanced")
        settle_scale = float(get_speed_profile_params(profile).get("settle_scale", 1.0))
        base_max_ms = max(25, min(int(getattr(cfg, "ui_settle_max_ms", 320)), 2000))
        if abs(settle_scale - 1.0) < 1e-6:
            max_ms = base_max_ms
            min_ms = 25
            poll_ms = 45
        else:
            max_ms = max(20, min(int(round(base_max_ms * settle_scale)), 3000))
            min_ms = max(10, int(round(25 * settle_scale)))
            poll_ms = max(15, int(round(45 * settle_scale)))

        def _probe() -> str:
            fg = get_foreground_window_info()
            bound = get_window_info(snap.target_hwnd) if snap.target_hwnd else None
            win = bound or fg
            dirty_gen = self._hot_cache.dirty_generation if self._hot_cache is not None else 0
            hwnd_gen = (
                self._hot_cache.get_hwnd_generation(win.hwnd)
                if (self._hot_cache is not None and win is not None and win.hwnd)
                else 0
            )
            if win is None:
                return f"none:{dirty_gen}"
            return (
                f"{win.hwnd}:{win.title}:{win.rect.left},{win.rect.top},"
                f"{win.rect.right},{win.rect.bottom}:{fg.hwnd if fg else 0}:"
                f"{dirty_gen}:{hwnd_gen}"
            )

        try:
            wait_for_ui_settle(
                probe_fn=_probe,
                failsafe=self._failsafe,
                min_wait_ms=min_ms,
                max_wait_ms=max_ms,
                poll_interval_ms=poll_ms,
                stable_streak=2,
            )
        except Exception:
            pass

    def _capture_ocr_nodes_for_selector(
        self, target_hwnd: int | None, target_rect: Rect
    ) -> list[UiaNode]:
        """当常规 UIA 树为空时，抓取目标窗口图像执行一次原生离线 OCR 供动态选择器匹配。"""
        if not is_native_ocr_available() and recognize_image_ocr is _DEFAULT_RECOGNIZE_IMAGE_OCR:
            return []
        ocr_img = _capture_pil_for_ocr(
            target_rect,
            target_hwnd=target_hwnd,
            hud=self._hud,
            cursor_overlay=self._cursor,
            annotation_overlay=self._annotation,
        )
        if ocr_img is None:
            return []
        try:
            return recognize_image_ocr(ocr_img, target_rect)
        except Exception:
            return []
        finally:
            try:
                ocr_img.close()
            except Exception:
                pass

    @staticmethod
    def _has_explicit_focus_target(req: ActionRequest) -> bool:
        """判断动作是否为带显式目标的 focus_window。"""
        if req.action.strip().lower() != "focus_window":
            return False
        has_hwnd = req.target_hwnd is not None and int(req.target_hwnd) > 0
        has_proc = isinstance(req.target_process, str) and bool(req.target_process.strip())
        has_title = isinstance(req.target_title, str) and bool(req.target_title.strip())
        return has_hwnd or has_proc or has_title

    @classmethod
    def _is_lease_exempt_action(cls, req: ActionRequest) -> bool:
        """判断单步动作是否允许豁免 observation_id 租约过期/淘汰校验。"""
        act = req.action.strip().lower()
        if act in {"wait", "clear_annotations"}:
            return True
        return cls._has_explicit_focus_target(req)

    def _build_fallback_snapshot(
        self, observation_id: str, req: ActionRequest | None = None
    ) -> ObservationSnapshot:
        """为豁免租约的恢复/置前操作构造最小可用兜底快照。"""
        fg = get_foreground_window_info()
        now = time.monotonic()
        target = "active_window"
        target_hwnd = fg.hwnd if fg else 0
        target_pid = fg.pid if fg else 0
        target_process = fg.process if fg else ""
        target_title = fg.title if fg else ""
        target_rect = fg.rect if fg else Rect(0, 0, 1, 1)

        if req is not None and req.target_hwnd is not None and int(req.target_hwnd) > 0:
            target = f"hwnd:{int(req.target_hwnd)}"
            win = get_window_info(int(req.target_hwnd))
            if win is not None:
                target_hwnd = win.hwnd
                target_pid = win.pid
                target_process = win.process
                target_title = win.title
                if win.rect.width > 0 and win.rect.height > 0:
                    target_rect = win.rect
        elif req is not None and isinstance(req.target_process, str) and req.target_process.strip():
            target = f"process:{req.target_process.strip()}"

        return ObservationSnapshot(
            observation_id=observation_id or "obs_fallback",
            created_at=now,
            expires_at=now + 30.0,
            target=target,
            target_rect=target_rect,
            foreground_hwnd=fg.hwnd if fg else 0,
            foreground_process=fg.process if fg else "",
            foreground_title=fg.title if fg else "",
            target_hwnd=target_hwnd,
            target_pid=target_pid,
            target_process=target_process,
            target_title=target_title,
            obs_signature="",
            nodes={},
        )

    def _recalibrate_norm_point_after_focus(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
        bound_win: WindowInfo,
        used_selector: bool,
    ) -> tuple[int, int] | None:
        """后台窗口置前后重查窗口矩形，对 norm_1000 坐标执行重校准以防尺寸变化或最小化恢复导致点偏。"""
        if (
            req.ref_id
            or used_selector
            or req.x is None
            or req.y is None
            or req.coord_space != "norm_1000"
        ):
            return None
        if (snap.target or "").strip().lower() == "screen":
            return None
        new_win = get_window_info(bound_win.hwnd)
        if (
            new_win is not None
            and new_win.rect.width > 0
            and new_win.rect.height > 0
            and new_win.rect != snap.target_rect
        ):
            return norm_to_physical(req.x, req.y, new_win.rect)
        return None

    def _validate_lease(
        self,
        observation_id: str,
        allow_focus_change: bool,
        *,
        exempt_lease: bool = False,
        fallback_req: ActionRequest | None = None,
    ) -> tuple[ObservationSnapshot | None, str | None]:
        if exempt_lease and self._failsafe.is_tripped():
            return None, f"Failsafe 急停已激活: {self._failsafe.status()['reason']}"

        if not observation_id:
            if exempt_lease:
                return self._build_fallback_snapshot(observation_id, fallback_req), None
            return None, "缺少 observation_id，请先调用 computer_observe 获取最新桌面感知。"

        snap = self._store.get(observation_id)
        if snap is None:
            if exempt_lease:
                return self._build_fallback_snapshot(observation_id, fallback_req), None
            return None, f"无效或已被淘汰的 observation_id: {observation_id}，请重新观测。"

        if snap.is_expired():
            if exempt_lease:
                return snap, None
            return None, f"observation_id ({observation_id}) 已超过 30 秒租约有效期，请重新观测。"

        if not exempt_lease and not allow_focus_change and snap.foreground_hwnd:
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

    @staticmethod
    def _has_dynamic_selector(req: ActionRequest) -> bool:
        if req.ref_id or (req.x is not None and req.y is not None):
            return False
        name_ok = isinstance(req.match_name, str) and bool(req.match_name.strip())
        aid_ok = isinstance(req.match_automation_id, str) and bool(req.match_automation_id.strip())
        return name_ok or aid_ok

    def _is_window_safe_to_inspect(self, win: WindowInfo | None) -> bool:
        """判断候选窗口是否允许进行动态选择器 UIA 节点采集（阻断硬边界/提权/宿主保护与 @App 围栏外窗口）。"""
        if win is None:
            return False
        tier = self._policy.classify_process(win.process, win.is_elevated)
        if tier in {"hard_block", "hard_block_elevated", "host_protected"}:
            return False
        from agyuse.scope_pin import ScopePinManager

        cfg_path = getattr(self._policy, "_config_path", None)
        pin_path = (cfg_path.parent / "scope_pin.json") if cfg_path is not None else None
        pin_ok, _ = ScopePinManager(path=pin_path).check_window_allowed(win)
        return pin_ok

    def _precheck_selector_target(
        self,
        snap: ObservationSnapshot,
        action_desc: str,
        tool_name: str,
        safety_acknowledgement: bool = False,
    ) -> None:
        """在动态选择器轮询 UIA 树之前预检目标窗口硬拦截/宿主/未授权边界，防止越界读取与信息泄漏。"""
        fs = self._failsafe.status()
        bound_win = self._get_bound_window(snap)
        candidate = bound_win if bound_win is not None else get_foreground_window_info()
        allowed, tier, reason = self._policy.check_write_permission(
            candidate,
            action_desc,
            failsafe_tripped=fs["tripped"],
            failsafe_reason=fs["reason"],
        )
        if not allowed:
            self._policy.write_audit_log(
                tool=tool_name,
                action=action_desc,
                window=candidate,
                allowed=False,
                tier=tier,
                detail=f"selector_precheck: {reason}",
            )
            raise SafetyDecisionError(reason, safety_decision="blocked", tier=tier)
        _ = safety_acknowledgement  # confirm_required 留待命中控件后带精确 target_rect 统一门禁

    def _should_route_popup_to_foreground(
        self,
        bound_win: WindowInfo | None,
        is_bg: bool,
        px: int,
        py: int,
    ) -> bool:
        """动态选择器命中同进程前台弹出菜单/对话框时，避免误向后台主窗点击或强行置前主窗关掉菜单。"""
        if not is_bg or bound_win is None:
            return False
        node_win = get_window_at_point(px, py)
        if node_win is None or node_win.hwnd == bound_win.hwnd:
            return False
        same_proc = (
            (bound_win.pid > 0 and node_win.pid == bound_win.pid)
            or (bool(bound_win.process) and node_win.process == bound_win.process)
        )
        return bool(same_proc and node_win.is_foreground)

    def _collect_live_nodes_for_selector(self, snap: ObservationSnapshot) -> list[UiaNode]:
        """快速采集当前目标窗口及同进程前台弹出菜单/对话框的 UIA / AX 节点列表（含安全边界过滤）。"""
        desk_ok, _ = _policy_mod.is_default_input_desktop()
        if not desk_ok:
            return []

        collected: list[UiaNode] = []
        bound_win = self._get_bound_window(snap)
        fg = get_foreground_window_info()

        safe_bound = self._is_window_safe_to_inspect(bound_win)
        safe_fg = self._is_window_safe_to_inspect(fg)
        target_pid = bound_win.pid if safe_bound and bound_win else (fg.pid if safe_fg and fg else 0)
        target_proc = (
            bound_win.process
            if safe_bound and bound_win
            else (snap.target_process or (fg.process if safe_fg and fg else ""))
        )

        # 1. 若前台切换为同进程弹出的菜单/对话框窗口，优先采集前台窗口节点（严禁跨越安全边界）
        if safe_fg and fg is not None and fg.hwnd and fg.hwnd != snap.target_hwnd:
            same_proc = (
                (target_pid > 0 and fg.pid == target_pid)
                or (bool(target_proc) and fg.process == target_proc)
                or not snap.target_hwnd
            )
            if same_proc and fg.rect.width > 0 and fg.rect.height > 0:
                fg_nodes, _ = capture_uia_tree(
                    target_hwnd=fg.hwnd,
                    target_rect=fg.rect,
                    max_nodes=120,
                    time_budget_sec=0.45,
                )
                collected.extend(fg_nodes)

        # 2. 同进程顶层弹出菜单（如 Win32 #32768 菜单）
        if target_pid > 0:
            popup_nodes = capture_same_pid_popup_nodes(
                target_pid,
                exclude_hwnd=snap.target_hwnd or 0,
                max_nodes=80,
                time_budget_sec=0.35,
            )
            if popup_nodes:
                collected.extend(popup_nodes)

        # 3. 绑定目标窗口（或当前观测矩形，若目标窗口不安全则跳过）
        if bound_win is not None:
            if not safe_bound:
                return collected
            q_hwnd: int | None = bound_win.hwnd
            q_rect = (
                bound_win.rect
                if bound_win.rect.width > 0 and bound_win.rect.height > 0
                else snap.target_rect
            )
        elif safe_fg and fg is not None:
            q_hwnd = snap.target_hwnd or fg.hwnd
            q_rect = snap.target_rect
        else:
            return collected

        main_nodes, _ = capture_uia_tree(
            target_hwnd=q_hwnd,
            target_rect=q_rect,
            max_nodes=120,
            time_budget_sec=0.45,
        )
        collected.extend(main_nodes)
        if not collected and getattr(self._policy.config, "ocr_fallback", "auto") != "off":
            ocr_nodes = self._capture_ocr_nodes_for_selector(q_hwnd, q_rect)
            if ocr_nodes:
                collected.extend(ocr_nodes)
        return collected

    def _resolve_dynamic_selector(self, req: ActionRequest, snap: ObservationSnapshot) -> UiaNode:
        """在 wait_appear_ms 窗口内本地轮询匹配可见启用控件，期间响应急停、软中断与柔性让权。"""
        timeout_ms = max(0, min(MAX_WAIT_MS, int(req.wait_appear_ms if req.wait_appear_ms is not None else 1200)))
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        selector_meta = {
            "match_name": req.match_name,
            "match_role": req.match_role,
            "match_automation_id": req.match_automation_id,
            "wait_appear_ms": timeout_ms,
        }

        while True:
            if self._failsafe.is_tripped():
                raise SafetyDecisionError(
                    f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            if self._failsafe.check_human_yield():
                raise _HumanYieldInterrupt(self._human_yield_message())
            if self._failsafe.is_soft_interrupted():
                self._failsafe.consume_soft_interrupt()
                raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")

            nodes = self._collect_live_nodes_for_selector(snap)
            matched = find_matching_uia_node(
                nodes,
                match_name=req.match_name,
                match_role=req.match_role,
                match_automation_id=req.match_automation_id,
            )
            if matched is not None:
                return matched

            left = deadline - time.monotonic()
            if left <= 0.0:
                break

            state = self._failsafe.sleep_with_interrupts(min(0.07, left))
            if state == "tripped":
                raise SafetyDecisionError(
                    f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            if state == "yielded":
                raise _HumanYieldInterrupt(self._human_yield_message())
            if state == "soft_interrupted":
                self._failsafe.consume_soft_interrupt()
                raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")

        raise SelectorNotFoundError(
            f"在 {timeout_ms}ms 内未找到匹配动态选择器的控件 "
            f"(match_name={req.match_name!r}, match_role={req.match_role!r}, match_automation_id={req.match_automation_id!r})",
            selector=selector_meta,
        )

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

        if self._has_dynamic_selector(req):
            node = self._resolve_dynamic_selector(req, snap)
            px = (node.physical_rect.left + node.physical_rect.right) // 2
            py = (node.physical_rect.top + node.physical_rect.bottom) // 2
            return px, py, node

        if req.x is None or req.y is None:
            raise ValueError("坐标类动作必须提供 ref_id、(x, y) 或动态选择器 (match_name/match_automation_id)。")
        if req.coord_space == "physical":
            return int(round(req.x)), int(round(req.y)), None
        px, py = norm_to_physical(req.x, req.y, snap.target_rect)
        return px, py, None

    @staticmethod
    def _box_around_point(px: int, py: int, half_w: int = 36, half_h: int = 24) -> Rect:
        return Rect(int(px) - half_w, int(py) - half_h, int(px) + half_w, int(py) + half_h)

    def _resolve_annotation_rect(
        self, req: ActionRequest, snap: ObservationSnapshot
    ) -> tuple[Rect, UiaNode | None]:
        """解析 annotate 动作的目标物理矩形（支持 annotate_box / ref_id / 动态选择器 / (x, y)）。"""
        if req.annotate_box is not None:
            if not isinstance(req.annotate_box, (list, tuple)) or len(req.annotate_box) != 4:
                raise ValueError("annotate_box 必须为包含 4 个数值的数组 [x1, y1, x2, y2]。")
            try:
                x1, y1, x2, y2 = (float(v) for v in req.annotate_box)
            except (TypeError, ValueError) as exc:
                raise ValueError("annotate_box 必须为 4 个有效有限数值 [x1, y1, x2, y2]。") from exc
            if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
                raise ValueError("annotate_box 不允许包含 NaN 或 Inf。")
            if req.coord_space == "physical":
                left, top = int(round(min(x1, x2))), int(round(min(y1, y2)))
                right, bottom = int(round(max(x1, x2))), int(round(max(y1, y2)))
            else:
                p1x, p1y = norm_to_physical(min(x1, x2), min(y1, y2), snap.target_rect)
                p2x, p2y = norm_to_physical(max(x1, x2), max(y1, y2), snap.target_rect)
                left, top, right, bottom = p1x, p1y, p2x, p2y
            return Rect(left, top, max(left + 8, right), max(top + 8, bottom)), None

        if req.ref_id:
            node = snap.nodes.get(req.ref_id)
            if node is None:
                raise ValueError(f"在观测 {snap.observation_id} 中未找到 ref_id={req.ref_id}")
            return node.physical_rect, node

        if self._has_dynamic_selector(req):
            node = self._resolve_dynamic_selector(req, snap)
            return node.physical_rect, node

        if req.x is not None and req.y is not None:
            if req.coord_space == "physical":
                px, py = int(round(req.x)), int(round(req.y))
            else:
                px, py = norm_to_physical(req.x, req.y, snap.target_rect)
            return self._box_around_point(px, py), None

        raise ValueError("annotate 动作必须提供 annotate_box、ref_id、(x, y) 或动态选择器。")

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
        target_rect: Rect | None = None,
        target_node_name: str | None = None,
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
            if _supports_kwarg(req_confirm_fn, "target_node_name"):
                need_confirm, confirm_msg = req_confirm_fn(
                    win, action_desc, keys=keys, target_node_name=target_node_name
                )
            else:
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
                resolved_rect = target_rect or (win.rect if win is not None else None)
                raise SafetyDecisionError(
                    confirm_msg or "该高风险动作需要人工确认后携带 safety_acknowledgement=true 重试。",
                    safety_decision="require_confirmation",
                    tier=tier,
                    target_rect=resolved_rect,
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

    def _handle_require_confirmation_visual(
        self, exc: SafetyDecisionError, snap: ObservationSnapshot
    ) -> None:
        """当动作触发 require_confirmation 时，自动在目标区域渲染琥珀金警示框并更新 HUD。"""
        self._hide_cursor_only()
        rect = exc.target_rect
        if rect is None or rect.width <= 0 or rect.height <= 0:
            rect = snap.target_rect
        if self._annotation is not None and rect is not None and rect.width > 0 and rect.height > 0:
            try:
                self._annotation.show(
                    rect,
                    style="confirm",
                    label="⚠ 待确认操作",
                    duration_ms=5000,
                )
            except Exception:
                pass
        self._show_or_update_hud(
            "AGYUse 等待安全确认 · Esc 退出", target_hwnd=snap.target_hwnd or None
        )

    def _get_bound_window(self, snap: ObservationSnapshot) -> WindowInfo | None:
        if snap.target_hwnd:
            return get_window_info(snap.target_hwnd)
        return None

    def _clamp_foreground_point_and_window(
        self, px: int, py: int, coord_space: str
    ) -> tuple[int, int, WindowInfo | None]:
        """前台鼠标动作前对多屏死区物理坐标做钳制，确保受击窗口审计与真实点击坐标一致。"""
        hit_win = get_window_at_point(px, py)
        clamp_fn = getattr(_dpi_mod, "clamp_point_to_monitors", None)
        if callable(clamp_fn) and (hit_win is None or coord_space != "physical"):
            try:
                cpx, cpy = clamp_fn(px, py)
                if (int(cpx), int(cpy)) != (px, py):
                    px, py = int(cpx), int(cpy)
                    hit_win = get_window_at_point(px, py)
            except Exception:
                pass
        return px, py, hit_win

    def _focus_window(self, hwnd: int) -> bool:
        """按当前平台路由窗口置前逻辑。"""
        if sys.platform == "darwin":
            try:
                macos_quartz = _resolve_macos_submod("macos_quartz")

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

    def _verify_step_assertions(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
        step_res: dict[str, Any],
    ) -> None:
        """O3：执行步骤后校验推测式界面预期断言（expect_window_title / expect_node_name）。"""
        exp_title = req.expect_window_title
        exp_node = req.expect_node_name
        has_title_assert = isinstance(exp_title, str) and bool(exp_title.strip())
        has_node_assert = isinstance(exp_node, str) and bool(exp_node.strip())
        if not has_title_assert and not has_node_assert:
            return

        effective_snap = snap
        if step_res.get("action") == "focus_window" and step_res.get("hwnd"):
            new_win = get_window_info(int(step_res["hwnd"]))
            if new_win is not None:
                effective_snap = replace(
                    snap,
                    foreground_hwnd=new_win.hwnd,
                    foreground_process=new_win.process,
                    foreground_title=new_win.title,
                    target_hwnd=new_win.hwnd,
                    target_pid=new_win.pid,
                    target_process=new_win.process,
                    target_title=new_win.title,
                )

        if has_title_assert:
            assert exp_title is not None
            target_win = self._get_bound_window(effective_snap) or get_foreground_window_info()
            actual_title = target_win.title if target_win is not None else ""
            if not _matches_expectation(exp_title, actual_title):
                raise AssertionFailedError(
                    f"步骤断言 expect_window_title={exp_title!r} 未满足"
                    f"（实际窗口标题: {actual_title!r}）。"
                )

        if has_node_assert:
            assert exp_node is not None
            timeout_ms = max(
                0,
                min(MAX_WAIT_MS, int(req.wait_appear_ms if req.wait_appear_ms is not None else 1200)),
            )
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while True:
                if self._failsafe.is_tripped():
                    raise SafetyDecisionError(
                        f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                        safety_decision="blocked",
                        tier="failsafe",
                    )
                if self._failsafe.check_human_yield():
                    raise _HumanYieldInterrupt(self._human_yield_message())
                if self._failsafe.is_soft_interrupted():
                    self._failsafe.consume_soft_interrupt()
                    raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")

                live_nodes = self._collect_live_nodes_for_selector(effective_snap)
                if any(n.name and _matches_expectation(exp_node, n.name) for n in live_nodes):
                    return

                left = deadline - time.monotonic()
                if left <= 0.0:
                    break

                state = self._failsafe.sleep_with_interrupts(min(0.06, left))
                if state == "tripped":
                    raise SafetyDecisionError(
                        f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                        safety_decision="blocked",
                        tier="failsafe",
                    )
                if state == "yielded":
                    raise _HumanYieldInterrupt(self._human_yield_message())
                if state == "soft_interrupted":
                    self._failsafe.consume_soft_interrupt()
                    raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")

            raise AssertionFailedError(
                f"在 {timeout_ms}ms 内未满足步骤断言 expect_node_name={exp_node!r}。"
            )

    def _execute_single_step(
        self,
        req: ActionRequest,
        snap: ObservationSnapshot,
        tool_name: str,
        background_mode: BackgroundMode = "auto",
        safety_acknowledgement: bool = False,
    ) -> dict:
        res = self._execute_single_step_core(
            req,
            snap,
            tool_name=tool_name,
            background_mode=background_mode,
            safety_acknowledgement=safety_acknowledgement,
        )
        act_name = str(res.get("action") or req.action).strip().lower()
        if act_name not in _VISUAL_ONLY_STEP_ACTIONS and self._hot_cache is not None:
            if act_name == "focus_window":
                self._hot_cache.invalidate(None)
            else:
                self._invalidate_hot_cache(snap.target_hwnd, snap.foreground_hwnd)
        self._verify_step_assertions(req, snap, res)
        return res

    def _execute_single_step_core(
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
            wait_state = self._failsafe.sleep_with_interrupts(ms / 1000.0)
            if wait_state == "tripped":
                raise SafetyDecisionError(
                    f"Failsafe 已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            if wait_state == "yielded":
                raise _HumanYieldInterrupt(self._human_yield_message())
            if wait_state == "soft_interrupted":
                self._failsafe.consume_soft_interrupt()
                raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")
            return {"ok": True, "action": "wait", "ms": ms}

        if act == "clear_annotations":
            if self._failsafe.is_tripped():
                raise SafetyDecisionError(
                    f"Failsafe 已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            if self._annotation is not None:
                self._annotation.clear()
            return {"ok": True, "action": "clear_annotations"}

        if act == "annotate":
            if self._failsafe.is_tripped():
                raise SafetyDecisionError(
                    f"Failsafe 已激活: {self._failsafe.status()['reason']}",
                    safety_decision="blocked",
                    tier="failsafe",
                )
            desk_ok, desk_name = _policy_mod.is_default_input_desktop()
            if not desk_ok:
                raise SafetyDecisionError(
                    f"当前处于非默认输入桌面（{desk_name}，如锁屏/UAC），拒绝渲染圈注。",
                    safety_decision="blocked",
                    tier="hard_block_desktop",
                )
            fg_ann = get_foreground_window_info()
            if fg_ann is not None and self._policy.classify_process(fg_ann.process, fg_ann.is_elevated) == "hard_block":
                raise SafetyDecisionError(
                    f"当前前台窗口 {fg_ann.process} 属于系统安全边界（UAC/锁屏），禁止圈注。",
                    safety_decision="blocked",
                    tier="hard_block",
                )
            # BUG-04：校验绑定目标窗口（或前台窗口）是否受宿主保护 / @App 靶向围栏限制，防止越界圈注或泄露节点
            bound_ann = self._get_bound_window(snap)
            candidate_ann = bound_ann if bound_ann is not None else fg_ann
            if candidate_ann is not None:
                cand_tier = self._policy.classify_process(
                    candidate_ann.process, candidate_ann.is_elevated
                )
                if cand_tier in {"hard_block", "hard_block_elevated", "host_protected"}:
                    reason_ann = (
                        f"宿主保护已启用（protect_host_app=true），禁止圈注受保护窗口 {candidate_ann.process}。"
                        if cand_tier == "host_protected"
                        else f"目标窗口 {candidate_ann.process} 属于系统安全边界（{cand_tier}），禁止圈注。"
                    )
                    self._policy.write_audit_log(
                        tool=tool_name,
                        action="annotate",
                        window=candidate_ann,
                        allowed=False,
                        tier=cand_tier,
                        detail="annotate_security_boundary",
                    )
                    raise SafetyDecisionError(
                        reason_ann, safety_decision="blocked", tier=cand_tier
                    )
                from agyuse.scope_pin import ScopePinManager

                cfg_path = getattr(self._policy, "_config_path", None)
                pin_path = (cfg_path.parent / "scope_pin.json") if cfg_path is not None else None
                pin_ok, pin_reason = ScopePinManager(path=pin_path).check_window_allowed(
                    candidate_ann
                )
                if not pin_ok:
                    self._policy.write_audit_log(
                        tool=tool_name,
                        action="annotate",
                        window=candidate_ann,
                        allowed=False,
                        tier="scope_pinned_out",
                        detail="annotate_scope_pin",
                    )
                    raise SafetyDecisionError(
                        pin_reason, safety_decision="blocked", tier="scope_pinned_out"
                    )
            used_selector = self._has_dynamic_selector(req)
            rect, node = self._resolve_annotation_rect(req, snap)
            dur_ms = req.duration_ms if req.duration_ms is not None else DEFAULT_ANNOTATION_DURATION_MS
            if self._annotation is not None:
                self._annotation.show(
                    rect,
                    style=req.annotate_style,
                    label=req.annotate_label or "",
                    step=req.annotate_step,
                    duration_ms=dur_ms,
                )
            out_ann: dict[str, Any] = {
                "ok": True,
                "action": "annotate",
                "style": req.annotate_style,
                "rect": rect.to_list(),
            }
            if used_selector and node is not None:
                out_ann["matched_node"] = {
                    "role": node.role,
                    "name": node.name,
                    "center": node.center,
                }
            return out_ann

        if act == "focus_window":
            candidates = list_top_windows(include_minimized=True)
            chosen: WindowInfo | None = None
            norm_proc = (
                normalize_process_name(req.target_process)
                if isinstance(req.target_process, str)
                else ""
            )
            has_non_empty_proc = bool(norm_proc)
            norm_title = (
                req.target_title.strip().lower()
                if isinstance(req.target_title, str)
                else ""
            )
            for w in candidates:
                if req.target_hwnd and w.hwnd == req.target_hwnd:
                    chosen = w
                    break
                if has_non_empty_proc:
                    w_proc = normalize_process_name(w.process)
                    proc_matched = (
                        norm_proc in w_proc
                        or norm_proc.removesuffix(".exe") == w_proc.removesuffix(".exe")
                    )
                    if proc_matched:
                        if not norm_title or norm_title in w.title.lower():
                            chosen = w
                            break
                elif norm_title and norm_title in w.title.lower():
                    chosen = w
                    break
            self._check_window_and_audit(
                chosen,
                "focus_window",
                tool_name,
                safety_acknowledgement=safety_acknowledgement,
                target_rect=chosen.rect if chosen is not None else None,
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
            used_selector = self._has_dynamic_selector(req)
            if used_selector:
                self._precheck_selector_target(snap, act, tool_name, safety_acknowledgement)
            px, py, node = self._resolve_point(req, snap)
            effective_bg = is_bg and not (
                used_selector and node is not None and self._should_route_popup_to_foreground(bound_win, is_bg, px, py)
            )
            target_confirm_rect = (
                node.physical_rect if node is not None else self._box_around_point(px, py)
            )
            target_ctrl_name = (
                node.name if (node is not None and node.name) else (req.match_name or None)
            )
            effective_profile = self._resolve_speed_profile(req)
            matched_meta = (
                {"role": node.role, "name": node.name, "center": node.center}
                if (used_selector and node is not None)
                else None
            )
            cursor_shown = False
            audited_hwnd = 0

            if effective_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    act,
                    tool_name,
                    detail=f"({px},{py})",
                    safety_acknowledgement=safety_acknowledgement,
                    target_rect=target_confirm_rect,
                    target_node_name=target_ctrl_name,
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
                                macos_ax = _resolve_macos_submod("macos_ax")

                                if _call_macos_background_click_ax(macos_ax, bound_win.hwnd, node, px, py):
                                    res_ax: dict[str, Any] = {"ok": True, "action": act, "at": [px, py], "mode": "bg_ax"}
                                    if matched_meta is not None:
                                        res_ax["matched_node"] = matched_meta
                                    return res_ax
                            except ImportError:
                                pass
                        elif background_click_uia is not None and background_click_uia(bound_win.hwnd, node):
                            res_uia: dict[str, Any] = {"ok": True, "action": act, "at": [px, py], "mode": "bg_uia"}
                            if matched_meta is not None:
                                res_uia["matched_node"] = matched_meta
                            return res_uia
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
                            res_msg: dict[str, Any] = {"ok": True, "action": act, "at": [px, py], "mode": "bg_msg"}
                            if matched_meta is not None:
                                res_msg["matched_node"] = matched_meta
                            return res_msg
                    if act == "scroll" and sys.platform != "darwin":
                        bg_scroll_fn = background_scroll_postmessage
                        if bg_scroll_fn is None and _bg_win32_mod is not None:
                            bg_scroll_fn = getattr(_bg_win32_mod, "background_scroll_postmessage", None)
                        if callable(bg_scroll_fn):
                            dy, dx = _resolve_scroll_deltas(
                                req.scroll_dy, req.scroll_dx, req.direction, req.magnitude
                            )
                            scroll_label = _format_scroll_label(dy, dx)
                            if not cursor_shown:
                                self._show_cursor(
                                    px, py, scroll_label, action_kind="scroll", pulse=False
                                )
                                cursor_shown = True
                            if _supports_kwarg(bg_scroll_fn, "dy"):
                                ok_scroll = bg_scroll_fn(bound_win.hwnd, px, py, dy=dy, dx=dx)
                            else:
                                ok_scroll = bg_scroll_fn(bound_win.hwnd, px, py, dy, dx)
                            if ok_scroll:
                                res_scroll_bg: dict[str, Any] = {
                                    "ok": True,
                                    "action": act,
                                    "at": [px, py],
                                    "mode": "bg_msg",
                                }
                                if matched_meta is not None:
                                    res_scroll_bg["matched_node"] = matched_meta
                                return res_scroll_bg
                    if background_mode == "background":
                        raise RuntimeError(f"动作 {act} 不支持后台无焦点模式。")

                self._try_auto_focus(bound_win)
                recal_pt = self._recalibrate_norm_point_after_focus(
                    req, snap, bound_win, used_selector
                )
                if recal_pt is not None:
                    px, py = recal_pt
                    target_confirm_rect = self._box_around_point(px, py)

            px, py, hit_win = self._clamp_foreground_point_and_window(px, py, req.coord_space)
            if hit_win is None:
                hit_win = get_foreground_window_info()
            self._check_window_and_audit(
                hit_win,
                act,
                tool_name,
                detail=f"({px},{py})",
                safety_acknowledgement=safety_acknowledgement,
                record_audit=(not audited_hwnd or (hit_win is not None and hit_win.hwnd != audited_hwnd)),
                target_rect=target_confirm_rect,
                target_node_name=target_ctrl_name,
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
                self._record_agent_cursor_pos(px, py)
                if sys.platform == "darwin":
                    macos_quartz = _resolve_macos_submod("macos_quartz")

                    macos_quartz.scroll_physical_macos(px, py, dy=dy, dx=dx)
                else:
                    scroll_physical(px, py, dy=dy, dx=dx)
                res_scroll: dict[str, Any] = {"ok": True, "action": act, "at": [px, py], "mode": "fg"}
                if matched_meta is not None:
                    res_scroll["matched_node"] = matched_meta
                return res_scroll

            end_pt: tuple[int, int] | None = None
            if act in {"drag", "swipe"}:
                ex, ey = self._resolve_end_point(req, snap)
                ex, ey, end_win = self._clamp_foreground_point_and_window(ex, ey, req.coord_space)
                end_pt = (ex, ey)
                if end_win is None:
                    end_win = hit_win
                if end_win is None or (hit_win is not None and end_win.hwnd != hit_win.hwnd):
                    self._check_window_and_audit(
                        end_win,
                        f"{act}_end",
                        tool_name,
                        detail=f"({px},{py})->({ex},{ey})",
                        safety_acknowledgement=safety_acknowledgement,
                        record_audit=False,
                        target_rect=self._box_around_point(ex, ey),
                    )

            act_kind = "drag" if act == "swipe" else act
            act_label = _CURSOR_ACTION_LABELS.get(act, "")
            if not cursor_shown:
                self._show_cursor(px, py, act_label, action_kind=act_kind, pulse=is_click_like)
                cursor_shown = True

            self._record_agent_cursor_pos(px, py)
            if sys.platform == "darwin":
                macos_quartz = _resolve_macos_submod("macos_quartz")

                if act == "move":
                    macos_quartz.move_physical_macos(px, py)
                elif act == "click":
                    _call_macos_click(
                        macos_quartz, px, py, button="left", clicks=1, speed_profile=effective_profile
                    )
                elif act == "double_click":
                    _call_macos_click(
                        macos_quartz, px, py, button="left", clicks=2, speed_profile=effective_profile
                    )
                elif act == "right_click":
                    _call_macos_click(
                        macos_quartz, px, py, button="right", clicks=1, speed_profile=effective_profile
                    )
                elif act == "middle_click":
                    _call_macos_click(
                        macos_quartz, px, py, button="middle", clicks=1, speed_profile=effective_profile
                    )
                elif act == "long_press":
                    lp_fn = macos_quartz.long_press_physical_macos
                    lp_kwargs_mac: dict = {"duration_ms": req.duration_ms or 650}
                    if _supports_kwarg(lp_fn, "failsafe"):
                        lp_kwargs_mac["failsafe"] = self._failsafe
                    with self._failsafe.suppress_human_yield(grace_ms=(req.duration_ms or 650) + 200):
                        lp_fn(px, py, **lp_kwargs_mac)
                elif act == "drag":
                    assert end_pt is not None
                    ex, ey = end_pt
                    drag_fn = macos_quartz.drag_physical_macos
                    drag_kwargs_mac: dict = {}
                    if _supports_kwarg(drag_fn, "on_step"):
                        drag_kwargs_mac["on_step"] = lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        )
                    if _supports_kwarg(drag_fn, "failsafe"):
                        drag_kwargs_mac["failsafe"] = self._failsafe
                    if _supports_kwarg(drag_fn, "speed_profile"):
                        drag_kwargs_mac["speed_profile"] = effective_profile
                    with self._failsafe.suppress_human_yield():
                        drag_fn(px, py, ex, ey, **drag_kwargs_mac)
                    self._record_agent_cursor_pos(ex, ey)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")
                elif act == "swipe":
                    assert end_pt is not None
                    ex, ey = end_pt
                    swipe_fn = macos_quartz.swipe_physical_macos
                    swipe_kwargs_mac: dict = {}
                    if _supports_kwarg(swipe_fn, "duration_ms"):
                        swipe_kwargs_mac["duration_ms"] = req.duration_ms or 280
                    if _supports_kwarg(swipe_fn, "on_step"):
                        swipe_kwargs_mac["on_step"] = lambda ix, iy: self._show_cursor_immediate(
                            ix, iy, act_label, action_kind="drag"
                        )
                    if _supports_kwarg(swipe_fn, "failsafe"):
                        swipe_kwargs_mac["failsafe"] = self._failsafe
                    if _supports_kwarg(swipe_fn, "speed_profile"):
                        swipe_kwargs_mac["speed_profile"] = effective_profile
                    with self._failsafe.suppress_human_yield(grace_ms=(req.duration_ms or 280) + 200):
                        swipe_fn(px, py, ex, ey, **swipe_kwargs_mac)
                    self._record_agent_cursor_pos(ex, ey)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")
            else:
                click_sp = (
                    {"speed_profile": effective_profile}
                    if _supports_kwarg(click_physical, "speed_profile")
                    else {}
                )
                if act == "move":
                    move_physical(px, py)
                elif act == "click":
                    click_physical(px, py, button="left", clicks=1, **click_sp)
                elif act == "double_click":
                    click_physical(px, py, button="left", clicks=2, **click_sp)
                elif act == "right_click":
                    click_physical(px, py, button="right", clicks=1, **click_sp)
                elif act == "middle_click":
                    click_physical(px, py, button="middle", clicks=1, **click_sp)
                elif act == "long_press":
                    lp_kwargs: dict = {"duration_ms": req.duration_ms or 650}
                    if _supports_kwarg(long_press_physical, "failsafe"):
                        lp_kwargs["failsafe"] = self._failsafe
                    with self._failsafe.suppress_human_yield(grace_ms=(req.duration_ms or 650) + 200):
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
                    if _supports_kwarg(drag_physical, "speed_profile"):
                        drag_kwargs["speed_profile"] = effective_profile
                    with self._failsafe.suppress_human_yield():
                        drag_physical(px, py, ex, ey, **drag_kwargs)
                    self._record_agent_cursor_pos(ex, ey)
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
                    if _supports_kwarg(swipe_physical, "speed_profile"):
                        swipe_kwargs["speed_profile"] = effective_profile
                    with self._failsafe.suppress_human_yield(grace_ms=(req.duration_ms or 280) + 200):
                        swipe_physical(px, py, ex, ey, **swipe_kwargs)
                    self._record_agent_cursor_pos(ex, ey)
                    self._show_cursor_immediate(ex, ey, act_label, action_kind="drag")

            res_fg: dict[str, Any] = {"ok": True, "action": act, "at": [px, py], "mode": "fg"}
            if matched_meta is not None:
                res_fg["matched_node"] = matched_meta
            return res_fg

        if act == "type":
            if req.text is None:
                raise ValueError("type 动作必须提供 text 参数。")
            node: UiaNode | None = None
            click_pt: tuple[int, int] | None = None
            used_selector = self._has_dynamic_selector(req)
            if req.ref_id:
                node = snap.nodes.get(req.ref_id)
                if node is None:
                    raise ValueError(f"在观测 {snap.observation_id} 中未找到 ref_id={req.ref_id}")
                click_pt = (
                    (node.physical_rect.left + node.physical_rect.right) // 2,
                    (node.physical_rect.top + node.physical_rect.bottom) // 2,
                )
            elif used_selector:
                self._precheck_selector_target(snap, "type", tool_name, safety_acknowledgement)
                node = self._resolve_dynamic_selector(req, snap)
                click_pt = (
                    (node.physical_rect.left + node.physical_rect.right) // 2,
                    (node.physical_rect.top + node.physical_rect.bottom) // 2,
                )
            elif req.x is not None and req.y is not None:
                if req.coord_space == "physical":
                    click_pt = (int(round(req.x)), int(round(req.y)))
                else:
                    click_pt = norm_to_physical(req.x, req.y, snap.target_rect)

            matched_meta = (
                {"role": node.role, "name": node.name, "center": node.center}
                if (used_selector and node is not None)
                else None
            )
            type_confirm_rect = (
                node.physical_rect
                if node is not None
                else (self._box_around_point(*click_pt) if click_pt is not None else None)
            )
            type_ctrl_name = (
                node.name if (node is not None and node.name) else (req.match_name or None)
            )
            effective_profile = self._resolve_speed_profile(req)
            pwd_tag = ", masked=true" if (node is not None and node.is_password) else ""
            type_audit_detail = f"len={len(req.text)}, method={req.input_method}{pwd_tag}"
            audited_hwnd = 0
            effective_type_bg = is_bg and not (
                used_selector
                and click_pt is not None
                and self._should_route_popup_to_foreground(bound_win, is_bg, click_pt[0], click_pt[1])
            )

            ax_value_written = False
            if effective_type_bg and bound_win is not None:
                self._check_window_and_audit(
                    bound_win,
                    "type",
                    tool_name,
                    detail=type_audit_detail,
                    safety_acknowledgement=safety_acknowledgement,
                    target_rect=type_confirm_rect or bound_win.rect,
                    target_node_name=type_ctrl_name,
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
                        if node is not None:
                            try:
                                macos_ax = _resolve_macos_submod("macos_ax")

                                set_fn = macos_ax.try_ax_set_value
                                set_kw: dict[str, Any] = {
                                    "text": req.text,
                                    "ref_node": node,
                                    "target_hwnd": bound_win.hwnd,
                                    "clear_before_typing": req.clear_before_typing,
                                }
                                supports_enter = _supports_kwarg(set_fn, "press_enter")
                                if supports_enter:
                                    set_kw["press_enter"] = req.press_enter
                                ax_res = set_fn(**set_kw)
                                ok_val = bool(ax_res[0]) if isinstance(ax_res, tuple) else bool(ax_res)
                                if ok_val:
                                    ax_value_written = True
                                    if not req.press_enter or supports_enter:
                                        ok_bg = True
                                        used_bg = "ax_value"
                                    else:
                                        confirm_fn = getattr(macos_ax, "try_ax_confirm", None) or getattr(
                                            macos_ax, "background_confirm_ax", None
                                        )
                                        if callable(confirm_fn) and confirm_fn(bound_win.hwnd, node):
                                            ok_bg = True
                                            used_bg = "ax_value_confirm"
                                        elif background_mode == "background":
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
                        res_tbg: dict[str, Any] = {"ok": True, "action": "type", "method": used_bg, "mode": "bg"}
                        if matched_meta is not None:
                            res_tbg["matched_node"] = matched_meta
                        return res_tbg
                    if background_mode == "background":
                        raise RuntimeError(f"后台无焦点输入失败 ({used_bg})。")

                self._try_auto_focus(bound_win)
                recal_pt = self._recalibrate_norm_point_after_focus(
                    req, snap, bound_win, used_selector
                )
                if recal_pt is not None:
                    click_pt = recal_pt
                    type_confirm_rect = self._box_around_point(*click_pt)

            fg = get_foreground_window_info()
            if click_pt is not None:
                px, py, hit_win = self._clamp_foreground_point_and_window(
                    click_pt[0], click_pt[1], req.coord_space
                )
                click_pt = (px, py)
                if hit_win is None:
                    hit_win = fg
                self._check_window_and_audit(
                    hit_win,
                    "type",
                    tool_name,
                    detail=type_audit_detail,
                    safety_acknowledgement=safety_acknowledgement,
                    record_audit=(not audited_hwnd or (hit_win is not None and hit_win.hwnd != audited_hwnd)),
                    target_rect=type_confirm_rect,
                    target_node_name=type_ctrl_name,
                )
                self._notify_hud(
                    hit_win.process if hit_win else snap.target_process,
                    target_hwnd=hit_win.hwnd if hit_win else snap.target_hwnd,
                )
                type_label = _format_type_cursor_label(
                    req.text, node, hit_win, self._policy.config.confirm_title_keywords
                )
                self._show_cursor(px, py, type_label, action_kind="type", pulse=True)
                self._record_agent_cursor_pos(px, py)
                if sys.platform == "darwin":
                    macos_quartz = _resolve_macos_submod("macos_quartz")

                    _call_macos_click(
                        macos_quartz, px, py, button="left", clicks=1, speed_profile=effective_profile
                    )
                else:
                    click_sp_t = (
                        {"speed_profile": effective_profile}
                        if _supports_kwarg(click_physical, "speed_profile")
                        else {}
                    )
                    click_physical(px, py, button="left", clicks=1, **click_sp_t)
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
                    target_node_name=type_ctrl_name,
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

            # O2：前台键盘输入前开启抑制窗口，避免自注入字符/热键误触发人类键盘接管
            key_grace_ms = max(350, min(2000, len(req.text) * 8 + 350))
            self._mark_agent_key_activity(grace_ms=key_grace_ms)
            if sys.platform == "darwin":
                macos_quartz = _resolve_macos_submod("macos_quartz")

                if ax_value_written:
                    used = "ax_value"
                    if req.press_enter:
                        time.sleep(0.008)
                        _call_macos_send_hotkey(macos_quartz, ["enter"], self._failsafe)
                else:
                    if req.clear_before_typing:
                        if click_pt is not None:
                            time.sleep(0.025)
                        _call_macos_send_hotkey(macos_quartz, ["cmd", "a"], self._failsafe)
                        time.sleep(0.008)
                        _call_macos_send_hotkey(macos_quartz, ["backspace"], self._failsafe)
                        time.sleep(0.008)

                    type_mac_kw: dict[str, Any] = {
                        "text": req.text,
                        "method": req.input_method,
                        "target_hwnd": target_win.hwnd if target_win else 0,
                        "ref_node": node,
                        "clear_before_typing": req.clear_before_typing,
                    }
                    if _supports_kwarg(macos_quartz.type_text_macos, "failsafe"):
                        type_mac_kw["failsafe"] = self._failsafe
                    if _supports_kwarg(macos_quartz.type_text_macos, "speed_profile"):
                        type_mac_kw["speed_profile"] = effective_profile
                    used = macos_quartz.type_text_macos(**type_mac_kw)
                    if req.press_enter:
                        time.sleep(0.008)
                        _call_macos_send_hotkey(macos_quartz, ["enter"], self._failsafe)
            else:
                uia_written = False
                if req.input_method in ("auto", "uia") and node is not None:
                    uia_set_fn = try_uia_set_value
                    if uia_set_fn is None and _input_win32_mod is not None:
                        uia_set_fn = getattr(_input_win32_mod, "try_uia_set_value", None)
                    if callable(uia_set_fn):
                        try:
                            uia_written = bool(
                                uia_set_fn(
                                    target_win.hwnd if target_win else 0,
                                    node,
                                    req.text,
                                    clear_before_typing=req.clear_before_typing,
                                )
                            )
                        except Exception:
                            uia_written = False

                if uia_written:
                    used = "uia"
                    if req.press_enter:
                        time.sleep(0.008)
                        send_hotkey(["enter"], failsafe=self._failsafe)
                else:
                    if req.clear_before_typing:
                        if click_pt is not None:
                            time.sleep(0.025)
                        send_hotkey(["ctrl", "a"], failsafe=self._failsafe)
                        time.sleep(0.008)
                        send_hotkey(["backspace"], failsafe=self._failsafe)
                        time.sleep(0.008)

                    type_kw: dict[str, Any] = {
                        "text": req.text,
                        "method": req.input_method,
                        "target_hwnd": target_win.hwnd if target_win else 0,
                        "ref_node": node,
                        "clear_before_typing": req.clear_before_typing,
                    }
                    if _supports_kwarg(type_text, "failsafe"):
                        type_kw["failsafe"] = self._failsafe
                    if _supports_kwarg(type_text, "speed_profile"):
                        type_kw["speed_profile"] = effective_profile
                    used = type_text(**type_kw)
                    if req.press_enter:
                        time.sleep(0.008)
                        send_hotkey(["enter"], failsafe=self._failsafe)
            self._mark_agent_key_activity(grace_ms=350)
            res_tfg: dict[str, Any] = {"ok": True, "action": "type", "method": used, "mode": "fg"}
            if matched_meta is not None:
                res_tfg["matched_node"] = matched_meta
            return res_tfg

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
                recal_pt = self._recalibrate_norm_point_after_focus(
                    req, snap, bound_win, used_selector
                )
                if recal_pt is not None:
                    click_pt = recal_pt
                    type_confirm_rect = self._box_around_point(*click_pt)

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
            self._mark_agent_key_activity(grace_ms=350)
            if sys.platform == "darwin":
                macos_quartz = _resolve_macos_submod("macos_quartz")

                _call_macos_send_hotkey(macos_quartz, nav_keys, self._failsafe)
            else:
                send_hotkey(nav_keys, failsafe=self._failsafe)
            self._mark_agent_key_activity(grace_ms=350)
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
                recal_pt = self._recalibrate_norm_point_after_focus(
                    req, snap, bound_win, used_selector
                )
                if recal_pt is not None:
                    click_pt = recal_pt
                    type_confirm_rect = self._box_around_point(*click_pt)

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
            self._mark_agent_key_activity(grace_ms=350)
            if sys.platform == "darwin":
                macos_quartz = _resolve_macos_submod("macos_quartz")

                _call_macos_send_hotkey(macos_quartz, keys, self._failsafe)
            else:
                send_hotkey(keys, failsafe=self._failsafe)
            self._mark_agent_key_activity(grace_ms=350)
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
            exempt = self._is_lease_exempt_action(req)
            snap, err = self._validate_lease(
                observation_id,
                allow_focus_change,
                exempt_lease=exempt,
                fallback_req=req,
            )
            if err or snap is None:
                return {"ok": False, "error": err}, None

            with self._failsafe.execution_session(grace_sec=2.5):
                self._failsafe.clear_human_yield()
                self._failsafe.clear_soft_interrupt()
                t0 = time.perf_counter()
                try:
                    res = self._execute_single_step(
                        req,
                        snap,
                        tool_name="computer_act",
                        background_mode=background_mode,
                        safety_acknowledgement=safety_acknowledgement,
                    )
                except _HumanYieldInterrupt as exc:
                    self._hide_cursor_only()
                    self._show_or_update_hud(
                        "检测到手动接管 · 已自动让出鼠标", target_hwnd=snap.target_hwnd or None
                    )
                    return {
                        "ok": False,
                        "action": req.action,
                        "status": "yielded_to_user",
                        "yielded": True,
                        "completed_steps": 0,
                        "message": str(exc),
                    }, None
                except _SoftInterrupt as exc:
                    self._hide_cursor_only()
                    self._show_or_update_hud(
                        "已暂停当前操作 · 双击 Esc 全局锁定", target_hwnd=snap.target_hwnd or None
                    )
                    return {
                        "ok": False,
                        "action": req.action,
                        "status": "soft_interrupted",
                        "completed_steps": 0,
                        "message": str(exc),
                    }, None
                except AssertionFailedError as exc:
                    self._release_hud()
                    self._record_act_telemetry((time.perf_counter() - t0) * 1000.0, action_count=1)
                    return {
                        "ok": False,
                        "action": req.action,
                        "error": "assertion_failed",
                        "message": str(exc),
                    }, None
                except SelectorNotFoundError as exc:
                    self._release_hud()
                    return {
                        "ok": False,
                        "action": req.action,
                        "error": "selector_not_found",
                        "message": str(exc),
                        "selector": exc.selector,
                    }, None
                except SafetyDecisionError as exc:
                    if exc.safety_decision == "require_confirmation":
                        self._handle_require_confirmation_visual(exc, snap)
                    else:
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
                finally:
                    self._failsafe.clear_agent_cursor()

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self._record_act_telemetry(elapsed_ms, action_count=1)
            compact_res: dict = {
                "ok": True,
                "action": res.get("action", req.action),
                "ms": int(round(elapsed_ms)),
            }
            if "mode" in res:
                compact_res["mode"] = res["mode"]
            if "matched_node" in res:
                compact_res["matched_node"] = res["matched_node"]
            if "style" in res:
                compact_res["style"] = res["style"]
            if "rect" in res:
                compact_res["rect"] = res["rect"]

            jpeg_bytes: bytes | None = None
            if observe_after:
                observe_target = snap.target
                if res.get("action") == "focus_window" and res.get("hwnd"):
                    t_lower = (snap.target or "").strip().lower()
                    if t_lower.startswith(("hwnd:", "process:")) or t_lower in {
                        "active_window",
                        "foreground",
                    }:
                        observe_target = f"hwnd:{int(res['hwnd'])}"
                had_write = (
                    str(res.get("action", req.action)).strip().lower() not in _VISUAL_ONLY_STEP_ACTIONS
                )
                self._settle_before_observe(
                    snap, had_write, speed_profile=self._resolve_speed_profile(req)
                )
                obs_payload, jpeg_bytes = self._observer.observe(
                    target=observe_target,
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
            exempt = self._has_explicit_focus_target(steps[0])
            existing_snap = self._store.get(observation_id) if observation_id else None
            was_expired_or_missing = exempt and (
                existing_snap is None or existing_snap.is_expired()
            )
            snap, err = self._validate_lease(
                observation_id,
                allow_focus_change,
                exempt_lease=exempt,
                fallback_req=steps[0],
            )
            if err or snap is None:
                return {"ok": False, "error": err}, None

            self._failsafe.clear_human_yield()
            self._failsafe.clear_soft_interrupt()
            t0 = time.perf_counter()
            completed = 0
            failed_step: dict | None = None
            safety_decision: str | None = None
            yield_result: dict | None = None
            soft_interrupt_result: dict | None = None
            selector_error_msg: str | None = None
            assertion_error_msg: str | None = None
            matched_nodes_by_step: list[dict[str, Any]] = []
            had_write = False
            last_speed_profile: str | None = None
            n_steps = len(steps)

            with self._failsafe.execution_session(grace_sec=2.5):
                try:
                    for idx, step in enumerate(steps):
                        try:
                            # 每步执行前强制复检 Failsafe、柔性让权、单击软中断与前台系统安全边界
                            if self._failsafe.is_tripped():
                                raise SafetyDecisionError(
                                    f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                                    safety_decision="blocked",
                                    tier="failsafe",
                                )
                            if self._failsafe.check_human_yield():
                                raise _HumanYieldInterrupt(self._human_yield_message())
                            if self._failsafe.is_soft_interrupted():
                                self._failsafe.consume_soft_interrupt()
                                raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")

                            fg_check = get_foreground_window_info()
                            if fg_check is not None:
                                fg_tier = self._policy.classify_process(fg_check.process, fg_check.is_elevated)
                                if fg_tier == "hard_block":
                                    raise SafetyDecisionError(
                                        f"检测到前台窗口切换至系统安全边界 {fg_check.process}（UAC/锁屏），批处理已立即中止。",
                                        safety_decision="blocked",
                                        tier="hard_block",
                                    )

                            last_speed_profile = self._resolve_speed_profile(step)
                            step_res = self._execute_single_step(
                                step,
                                snap,
                                tool_name="computer_batch",
                                background_mode=background_mode,
                                safety_acknowledgement=safety_acknowledgement,
                            )
                            completed += 1
                            if (
                                str(step_res.get("action", step.action)).strip().lower()
                                not in _VISUAL_ONLY_STEP_ACTIONS
                            ):
                                had_write = True
                            if "matched_node" in step_res:
                                matched_nodes_by_step.append(
                                    {"i": idx, "action": step.action, "matched_node": step_res["matched_node"]}
                                )
                            if step_res.get("action") == "focus_window" and step_res.get("hwnd"):
                                new_win = get_window_info(int(step_res["hwnd"]))
                                if new_win is not None:
                                    if new_win.hwnd != snap.target_hwnd:
                                        self._failsafe.clear_agent_cursor()
                                    t_lower = (snap.target or "").strip().lower()
                                    is_win_scoped = t_lower.startswith(("hwnd:", "process:"))
                                    use_new_rect = (
                                        t_lower in {"active_window", "foreground"}
                                        or is_win_scoped
                                    ) and new_win.rect.width > 0 and new_win.rect.height > 0
                                    snap = replace(
                                        snap,
                                        target=f"hwnd:{new_win.hwnd}" if is_win_scoped else snap.target,
                                        target_rect=new_win.rect if use_new_rect else snap.target_rect,
                                        foreground_hwnd=new_win.hwnd,
                                        foreground_process=new_win.process,
                                        foreground_title=new_win.title,
                                        target_hwnd=new_win.hwnd,
                                        target_pid=new_win.pid,
                                        target_process=new_win.process,
                                        target_title=new_win.title,
                                        nodes=(
                                            {}
                                            if (was_expired_or_missing or new_win.hwnd != snap.target_hwnd)
                                            else snap.nodes
                                        ),
                                    )
                            if idx + 1 < n_steps:
                                inter_sec = self._resolve_inter_step_sec(step)
                                slice_val = min(0.025, max(0.002, inter_sec))
                                state = self._failsafe.sleep_with_interrupts(
                                    inter_sec, slice_sec=slice_val
                                )
                                if state == "tripped":
                                    raise SafetyDecisionError(
                                        f"Failsafe 急停已激活: {self._failsafe.status()['reason']}",
                                        safety_decision="blocked",
                                        tier="failsafe",
                                    )
                                if state == "yielded":
                                    raise _HumanYieldInterrupt(self._human_yield_message())
                                if state == "soft_interrupted":
                                    self._failsafe.consume_soft_interrupt()
                                    raise _SoftInterrupt("已暂停当前操作 · 双击 Esc 全局锁定")
                        except _HumanYieldInterrupt as exc:
                            self._hide_cursor_only()
                            self._show_or_update_hud(
                                "检测到手动接管 · 已自动让出鼠标", target_hwnd=snap.target_hwnd or None
                            )
                            yield_result = {
                                "ok": False,
                                "status": "yielded_to_user",
                                "yielded": True,
                                "done": completed,
                                "completed_steps": completed,
                                "total": n_steps,
                                "halted_at_index": idx,
                                "ms": int(round((time.perf_counter() - t0) * 1000)),
                                "message": str(exc),
                            }
                            break
                        except _SoftInterrupt as exc:
                            self._hide_cursor_only()
                            self._show_or_update_hud(
                                "已暂停当前操作 · 双击 Esc 全局锁定", target_hwnd=snap.target_hwnd or None
                            )
                            soft_interrupt_result = {
                                "ok": False,
                                "status": "soft_interrupted",
                                "done": completed,
                                "completed_steps": completed,
                                "total": n_steps,
                                "halted_at_index": idx,
                                "ms": int(round((time.perf_counter() - t0) * 1000)),
                                "message": str(exc),
                            }
                            break
                        except AssertionFailedError as exc:
                            self._release_hud()
                            if step.action.strip().lower() not in _VISUAL_ONLY_STEP_ACTIONS:
                                had_write = True
                            assertion_error_msg = str(exc)
                            failed_step = {
                                "i": idx,
                                "action": step.action,
                                "error": "assertion_failed",
                                "message": str(exc),
                            }
                            break
                        except SelectorNotFoundError as exc:
                            self._release_hud()
                            selector_error_msg = str(exc)
                            failed_step = {
                                "i": idx,
                                "action": step.action,
                                "error": "selector_not_found",
                                "message": str(exc),
                                "selector": exc.selector,
                            }
                            break
                        except SafetyDecisionError as exc:
                            if exc.safety_decision == "require_confirmation":
                                self._handle_require_confirmation_visual(exc, snap)
                            else:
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
                finally:
                    self._failsafe.clear_agent_cursor()

            if yield_result is not None:
                if matched_nodes_by_step:
                    yield_result["matched_nodes"] = matched_nodes_by_step
                return yield_result, None

            if soft_interrupt_result is not None:
                if matched_nodes_by_step:
                    soft_interrupt_result["matched_nodes"] = matched_nodes_by_step
                return soft_interrupt_result, None

            elapsed_batch_ms = (time.perf_counter() - t0) * 1000.0
            if completed > 0:
                self._record_act_telemetry(elapsed_batch_ms, action_count=completed)
            ok = failed_step is None
            out: dict = {
                "ok": ok,
                "done": completed,
                "total": n_steps,
                "ms": int(round(elapsed_batch_ms)),
            }
            if matched_nodes_by_step:
                out["matched_nodes"] = matched_nodes_by_step
            if failed_step is not None:
                out["failed_step"] = failed_step
                out["halted_at_index"] = failed_step["i"]
                if assertion_error_msg is not None:
                    out["error"] = "assertion_failed"
                    out["message"] = assertion_error_msg
                elif selector_error_msg is not None:
                    out["error"] = "selector_not_found"
                    out["message"] = selector_error_msg
            if safety_decision is not None:
                out["safety_decision"] = safety_decision

            jpeg_bytes: bytes | None = None
            if observe_after:
                self._settle_before_observe(snap, had_write, speed_profile=last_speed_profile)
                obs_payload, jpeg_bytes = self._observer.observe(
                    target=snap.target,
                    include_screenshot=include_screenshot,
                    compact=True,
                    diff=True,
                )
                out["observation"] = obs_payload
            return out, jpeg_bytes
