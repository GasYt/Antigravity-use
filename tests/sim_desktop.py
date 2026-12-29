"""离线、确定性的 AGYUse 桌面仿真测试框架。

借鉴 SayHand `sim.rs` 状态机仿真思路，通过虚拟时钟、可控状态迁徙、
管理员 UIPI 遮罩拦截及 Pillow 动态像素渲染，在不依赖真实桌面窗口或二进制测试图片的情况下，
为桌面自动化测试提供可重复、无副作用的离线仿真环境。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageDraw, ImageFont

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 720

__all__ = [
    "DEFAULT_HEIGHT",
    "DEFAULT_WIDTH",
    "SimActionOutcome",
    "SimAutoTransition",
    "SimDesktop",
    "SimRect",
    "SimRule",
    "SimState",
    "build_standard_scenarios",
]


def _ensure_rgb(color: Sequence[int]) -> tuple[int, int, int]:
    """将颜色序列规范化为合法的 RGB 三元组。"""
    if len(color) != 3:
        raise ValueError(f"RGB 颜色必须包含 3 个分量，实际为 {len(color)}")
    r, g, b = (int(color[0]), int(color[1]), int(color[2]))
    for ch in (r, g, b):
        if not 0 <= ch <= 255:
            raise ValueError(f"RGB 分量必须在 [0, 255] 范围内，实际为 {color}")
    return (r, g, b)


@dataclass(frozen=True, slots=True)
class SimRect:
    """仿真屏幕上的二维矩形区域，采用半开区间 [x0, x1) x [y0, y1)。"""

    x0: int
    y0: int
    x1: int
    y1: int

    def __post_init__(self) -> None:
        if self.x1 < self.x0 or self.y1 < self.y0:
            raise ValueError(
                f"无效矩形坐标: ({self.x0}, {self.y0}, {self.x1}, {self.y1})"
            )

    def contains(self, x: int, y: int) -> bool:
        """判断给定坐标是否落在当前矩形区域内。"""
        return self.x0 <= x < self.x1 and self.y0 <= y < self.y1

    def to_dict(self) -> dict[str, int]:
        """序列化为字典格式。"""
        return {
            "x0": self.x0,
            "y0": self.y0,
            "x1": self.x1,
            "y1": self.y1,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | Sequence[int]) -> SimRect:
        """从字典或 4 元序列反序列化为 SimRect。"""
        if isinstance(data, Mapping):
            return cls(
                x0=int(data["x0"]),
                y0=int(data["y0"]),
                x1=int(data["x1"]),
                y1=int(data["y1"]),
            )
        if len(data) != 4:
            raise ValueError(f"矩形序列必须包含 4 个整数，实际为 {len(data)}")
        return cls(
            x0=int(data[0]),
            y0=int(data[1]),
            x1=int(data[2]),
            y1=int(data[3]),
        )


@dataclass(frozen=True, slots=True)
class SimRule:
    """描述输入动作触发状态迁徙的匹配规则。"""

    actions: tuple[str, ...]
    to_state: str
    box: SimRect | None = None
    text_pattern: str | None = None
    delay_ms: int = 0

    def __post_init__(self) -> None:
        if not self.actions:
            raise ValueError("SimRule.actions 不能为空")
        if self.delay_ms < 0:
            raise ValueError(f"delay_ms 不能为负数，实际为 {self.delay_ms}")
        if self.text_pattern is not None:
            re.compile(self.text_pattern)

    def matches(
        self,
        action: str,
        x: int | None = None,
        y: int | None = None,
        text: str | None = None,
    ) -> bool:
        """判断给定动作、坐标与输入文本是否命中当前规则。"""
        if action not in self.actions:
            return False
        if self.box is not None:
            if x is None or y is None or not self.box.contains(x, y):
                return False
        if self.text_pattern is not None:
            if text is None or re.search(self.text_pattern, text) is None:
                return False
        return True

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典格式。"""
        return {
            "actions": list(self.actions),
            "to_state": self.to_state,
            "box": self.box.to_dict() if self.box is not None else None,
            "text_pattern": self.text_pattern,
            "delay_ms": self.delay_ms,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimRule:
        """从字典反序列化为 SimRule。"""
        raw_box = data.get("box")
        box = SimRect.from_dict(raw_box) if raw_box is not None else None
        return cls(
            actions=tuple(str(item) for item in data["actions"]),
            to_state=str(data["to_state"]),
            box=box,
            text_pattern=(
                str(data["text_pattern"]) if data.get("text_pattern") is not None else None
            ),
            delay_ms=int(data.get("delay_ms", 0)),
        )


@dataclass(frozen=True, slots=True)
class SimAutoTransition:
    """虚拟时钟推进后自动触发的定时状态迁徙。"""

    to_state: str
    after_ms: int

    def __post_init__(self) -> None:
        if self.after_ms < 0:
            raise ValueError(f"after_ms 不能为负数，实际为 {self.after_ms}")

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典格式。"""
        return {
            "to_state": self.to_state,
            "after_ms": self.after_ms,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimAutoTransition:
        """从字典反序列化为 SimAutoTransition。"""
        return cls(
            to_state=str(data["to_state"]),
            after_ms=int(data["after_ms"]),
        )


@dataclass(slots=True)
class SimState:
    """仿真桌面的单个离散状态节点。"""

    name: str
    title: str
    process_name: str
    blocks: list[tuple[SimRect, tuple[int, int, int]]]
    rules: list[SimRule]
    admin_box: SimRect | None = None
    auto_then: SimAutoTransition | None = None
    block_labels: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """序列化为字典格式。"""
        payload: dict[str, Any] = {
            "name": self.name,
            "title": self.title,
            "process_name": self.process_name,
            "blocks": [
                {"rect": rect.to_dict(), "color": list(color)}
                for rect, color in self.blocks
            ],
            "rules": [rule.to_dict() for rule in self.rules],
            "admin_box": self.admin_box.to_dict() if self.admin_box is not None else None,
            "auto_then": self.auto_then.to_dict() if self.auto_then is not None else None,
        }
        if self.block_labels:
            payload["block_labels"] = list(self.block_labels)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimState:
        """从字典反序列化为 SimState。"""
        parsed_blocks: list[tuple[SimRect, tuple[int, int, int]]] = []
        for item in data.get("blocks", []):
            if isinstance(item, Mapping):
                rect_src = item["rect"] if "rect" in item else item
                rect = SimRect.from_dict(rect_src)
                color = _ensure_rgb(item["color"])
            else:
                rect = SimRect.from_dict(item[0])
                color = _ensure_rgb(item[1])
            parsed_blocks.append((rect, color))

        raw_admin = data.get("admin_box")
        admin_box = SimRect.from_dict(raw_admin) if raw_admin is not None else None

        raw_auto = data.get("auto_then")
        auto_then = SimAutoTransition.from_dict(raw_auto) if raw_auto is not None else None

        return cls(
            name=str(data["name"]),
            title=str(data["title"]),
            process_name=str(data["process_name"]),
            blocks=parsed_blocks,
            rules=[SimRule.from_dict(r) for r in data.get("rules", [])],
            admin_box=admin_box,
            auto_then=auto_then,
            block_labels=[str(lbl) for lbl in data.get("block_labels", [])],
        )


@dataclass(frozen=True, slots=True)
class SimActionOutcome:
    """动作分发结果的不可变反馈对象。"""

    ok: bool
    state: str
    error: str | None = None
    pending_to_state: str | None = None
    delay_ms: int = 0


@dataclass(frozen=True, slots=True)
class _PendingTransition:
    """内部挂起的延迟迁态记录。"""

    source_state: str
    to_state: str
    trigger_at_ms: int


class SimDesktop:
    """纯离线、确定性的桌面仿真状态机控制器。"""

    def __init__(
        self,
        states: Mapping[str, SimState] | Sequence[SimState],
        initial_state: str,
        width: int = DEFAULT_WIDTH,
        height: int = DEFAULT_HEIGHT,
    ) -> None:
        if width <= 0 or height <= 0:
            raise ValueError(f"画布尺寸必须为正整数，实际为 {width}x{height}")

        if isinstance(states, Mapping):
            state_map = dict(states)
        else:
            state_map = {}
            for st in states:
                if st.name in state_map:
                    raise ValueError(f"存在重复的状态名: {st.name}")
                state_map[st.name] = st

        if initial_state not in state_map:
            raise ValueError(f"初始状态不存在: {initial_state}")

        for st in state_map.values():
            for rule in st.rules:
                if rule.to_state not in state_map:
                    raise ValueError(
                        f"状态 {st.name!r} 的规则指向未知状态: {rule.to_state!r}"
                    )
            if st.auto_then is not None and st.auto_then.to_state not in state_map:
                raise ValueError(
                    f"状态 {st.name!r} 的 auto_then 指向未知状态: {st.auto_then.to_state!r}"
                )

        self._states: dict[str, SimState] = state_map
        self._initial_state = initial_state
        self.width = width
        self.height = height

        self._clock_ms: int = 0
        self._current_state_name: str = initial_state
        self._history: list[str] = [initial_state]
        self._pending: _PendingTransition | None = None
        self._auto_trigger_at_ms: int | None = None
        self._render_cache: dict[str, Image.Image] = {}
        self._font = ImageFont.load_default()

        self._schedule_auto_transition()

    @property
    def now_ms(self) -> int:
        """返回当前虚拟时钟时间戳（毫秒）。"""
        return self._clock_ms

    @property
    def current_state(self) -> SimState:
        """返回当前所处的仿真状态对象。"""
        return self._states[self._current_state_name]

    @property
    def state_history(self) -> list[str]:
        """返回从初始化至今依次进入的状态名称列表副本。"""
        return list(self._history)

    @property
    def states(self) -> dict[str, SimState]:
        """返回仿真场景中的所有状态映射副本。"""
        return dict(self._states)

    def _schedule_auto_transition(self) -> None:
        """根据当前状态的 auto_then 更新自动迁态触发时刻。"""
        auto = self.current_state.auto_then
        if auto is None:
            self._auto_trigger_at_ms = None
        else:
            self._auto_trigger_at_ms = self._clock_ms + auto.after_ms

    def _enter_state(self, to_state: str) -> None:
        """执行状态切换，清理旧挂起项并注册新状态的自动迁态。"""
        if to_state not in self._states:
            raise ValueError(f"目标状态不存在: {to_state}")
        self._current_state_name = to_state
        self._history.append(to_state)
        self._pending = None
        self._schedule_auto_transition()

    def advance_ms(self, ms: int) -> list[str]:
        """推进虚拟时钟并在确定性时间轴上触发到期的延迟/自动迁态。

        Args:
            ms: 要推进的非负毫秒数。

        Returns:
            本次推进过程中按触发顺序新进入的状态名列表。
        """
        if ms < 0:
            raise ValueError(f"advance_ms 参数不能为负数，实际为 {ms}")

        target_ms = self._clock_ms + ms
        entered: list[str] = []

        while True:
            candidates: list[tuple[int, int, str]] = []
            # 优先级约定：同一精确毫秒同时到期时，用户操作触发的 pending 优先于 auto_then。
            if (
                self._pending is not None
                and self._pending.source_state == self._current_state_name
                and self._pending.trigger_at_ms <= target_ms
            ):
                candidates.append((self._pending.trigger_at_ms, 0, self._pending.to_state))

            auto = self.current_state.auto_then
            if (
                auto is not None
                and self._auto_trigger_at_ms is not None
                and self._auto_trigger_at_ms <= target_ms
            ):
                candidates.append((self._auto_trigger_at_ms, 1, auto.to_state))

            if not candidates:
                break

            trigger_at, _, next_state = min(candidates, key=lambda item: (item[0], item[1]))
            self._clock_ms = trigger_at
            self._enter_state(next_state)
            entered.append(next_state)

        self._clock_ms = target_ms
        return entered

    def dispatch(
        self,
        action: str,
        x: int | None = None,
        y: int | None = None,
        text: str | None = None,
    ) -> SimActionOutcome:
        """向当前仿真状态分发一次桌面输入动作。

        优先校验坐标是否被管理员窗口（UIPI）遮罩拦截，再按规则顺序匹配；
        命中后根据规则 `delay_ms` 决定立即切换或挂起等待虚拟时钟推进。
        """
        state = self.current_state
        if (
            state.admin_box is not None
            and x is not None
            and y is not None
            and state.admin_box.contains(x, y)
        ):
            return SimActionOutcome(
                ok=False,
                error="uipi_admin_blocked",
                state=state.name,
            )

        for rule in state.rules:
            if not rule.matches(action=action, x=x, y=y, text=text):
                continue

            if rule.delay_ms == 0:
                self._enter_state(rule.to_state)
                return SimActionOutcome(
                    ok=True,
                    state=self._current_state_name,
                )

            self._pending = _PendingTransition(
                source_state=state.name,
                to_state=rule.to_state,
                trigger_at_ms=self._clock_ms + rule.delay_ms,
            )
            return SimActionOutcome(
                ok=True,
                state=state.name,
                pending_to_state=rule.to_state,
                delay_ms=rule.delay_ms,
            )

        return SimActionOutcome(
            ok=False,
            error="no_matching_rule",
            state=state.name,
        )

    def render(self) -> Image.Image:
        """渲染当前状态对应的 1280x720 仿真桌面图像（按状态名缓存）。

        注意：返回的是缓存图像实例，调用方请只读使用。
        """
        state = self.current_state
        cached = self._render_cache.get(state.name)
        if cached is not None:
            return cached

        image = self._render_state(state)
        self._render_cache[state.name] = image
        return image

    def _render_state(self, state: SimState) -> Image.Image:
        """根据状态定义动态绘制带色块、窗口标题栏、标签与管理员遮罩的画面。"""
        image = Image.new("RGB", (self.width, self.height), color=(28, 34, 44))
        draw = ImageDraw.Draw(image)

        # 绘制顶部窗口信息栏，保证不同状态标题/进程在像素层面稳定区分
        draw.rectangle([0, 0, self.width - 1, 44], fill=(18, 22, 30), outline=(70, 82, 102))
        header_text = f"[{state.name}] {state.title} | {state.process_name}"
        draw.text((16, 15), header_text, fill=(235, 240, 248), font=self._font)

        # 绘制状态定义的可控色块及标签
        for idx, (rect, color) in enumerate(state.blocks):
            x1 = max(rect.x0, rect.x1 - 1)
            y1 = max(rect.y0, rect.y1 - 1)
            outline = self._contrast_outline(color)
            draw.rectangle([rect.x0, rect.y0, x1, y1], fill=color, outline=outline, width=2)

            label = (
                state.block_labels[idx]
                if idx < len(state.block_labels)
                else f"block_{idx}"
            )
            text_color = self._contrast_text(color)
            draw.text((rect.x0 + 8, rect.y0 + 8), label, fill=text_color, font=self._font)

        # 绘制管理员权限区域（UIPI 隔离遮罩警示框）
        if state.admin_box is not None:
            ab = state.admin_box
            x1 = max(ab.x0, ab.x1 - 1)
            y1 = max(ab.y0, ab.y1 - 1)
            draw.rectangle([ab.x0, ab.y0, x1, y1], outline=(230, 57, 70), width=4)
            badge_x1 = min(x1, ab.x0 + 180)
            badge_y1 = min(y1, ab.y0 + 28)
            draw.rectangle([ab.x0, ab.y0, badge_x1, badge_y1], fill=(230, 57, 70))
            draw.text(
                (ab.x0 + 8, ab.y0 + 7),
                "ADMIN / UIPI PROTECTED",
                fill=(255, 255, 255),
                font=self._font,
            )

        return image

    @staticmethod
    def _contrast_text(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        """依据色块亮度选择高对比度的前景色文本。"""
        luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
        return (20, 24, 30) if luminance > 150 else (245, 248, 252)

    @staticmethod
    def _contrast_outline(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
        """依据色块亮度选择边框颜色，增强边缘辨识度。"""
        luminance = 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]
        return (60, 70, 85) if luminance > 150 else (200, 210, 225)

    def to_dict(self) -> dict[str, Any]:
        """导出完整场景配置为可 JSON 序列化的字典。"""
        return {
            "width": self.width,
            "height": self.height,
            "initial_state": self._initial_state,
            "states": [st.to_dict() for st in self._states.values()],
        }

    def to_json(self) -> str:
        """导出完整场景配置为 JSON 字符串。"""
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=2)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SimDesktop:
        """从字典构建 SimDesktop 实例。"""
        raw_states = data["states"]
        if isinstance(raw_states, Mapping):
            states = {
                str(name): SimState.from_dict(st_data)
                for name, st_data in raw_states.items()
            }
        else:
            states = [SimState.from_dict(st_data) for st_data in raw_states]

        return cls(
            states=states,
            initial_state=str(data["initial_state"]),
            width=int(data.get("width", DEFAULT_WIDTH)),
            height=int(data.get("height", DEFAULT_HEIGHT)),
        )

    @classmethod
    def from_json(cls, raw_json: str) -> SimDesktop:
        """从 JSON 字符串构建 SimDesktop 实例。"""
        return cls.from_dict(json.loads(raw_json))


def _build_notepad_workflow() -> SimDesktop:
    """构建场景 1：桌面 -> 打开记事本 -> 正则匹配输入文本 -> 点击保存 -> 已保存状态。"""
    icon_box = SimRect(80, 100, 190, 210)
    editor_box = SimRect(180, 140, 1100, 600)
    save_btn = SimRect(200, 84, 310, 124)
    saved_badge = SimRect(330, 84, 470, 124)

    states = [
        SimState(
            name="desktop",
            title="Desktop",
            process_name="explorer.exe",
            blocks=[
                (icon_box, (59, 130, 246)),
                (SimRect(0, 668, 1280, 720), (35, 42, 54)),
            ],
            block_labels=["Notepad Icon", "Taskbar"],
            rules=[
                SimRule(
                    actions=("click", "double_click"),
                    to_state="notepad_open",
                    box=icon_box,
                )
            ],
        ),
        SimState(
            name="notepad_open",
            title="Untitled - Notepad",
            process_name="notepad.exe",
            blocks=[
                (SimRect(160, 68, 1120, 620), (226, 232, 240)),
                (save_btn, (148, 163, 184)),
                (editor_box, (255, 255, 255)),
            ],
            block_labels=["Notepad Window", "Save (Disabled)", "Editor"],
            rules=[
                SimRule(
                    actions=("type_text_at",),
                    to_state="notepad_edited",
                    box=editor_box,
                    text_pattern=r"\S+",
                ),
                SimRule(
                    actions=("type",),
                    to_state="notepad_edited",
                    box=None,
                    text_pattern=r"\S+",
                ),
            ],
        ),
        SimState(
            name="notepad_edited",
            title="*Untitled - Notepad",
            process_name="notepad.exe",
            blocks=[
                (SimRect(160, 68, 1120, 620), (226, 232, 240)),
                (save_btn, (34, 197, 94)),
                (editor_box, (254, 249, 195)),
            ],
            block_labels=["Notepad Window*", "Save", "Editor (Dirty)"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="notepad_saved",
                    box=save_btn,
                )
            ],
        ),
        SimState(
            name="notepad_saved",
            title="notes.txt - Notepad",
            process_name="notepad.exe",
            blocks=[
                (SimRect(160, 68, 1120, 620), (226, 232, 240)),
                (save_btn, (148, 163, 184)),
                (saved_badge, (37, 99, 235)),
                (editor_box, (248, 250, 252)),
            ],
            block_labels=["Notepad Window", "Save", "Saved", "Editor (Clean)"],
            rules=[],
        ),
    ]
    return SimDesktop(states=states, initial_state="desktop")


def _build_popup_drift_scenario() -> SimDesktop:
    """构建场景 2：带定时 auto_then 遮挡弹窗的商品页，用于测试点击前画面漂移。"""
    buy_btn = SimRect(500, 420, 700, 490)
    popup_rect = SimRect(360, 200, 920, 540)
    close_btn = SimRect(860, 212, 908, 252)

    states = [
        SimState(
            name="product_page",
            title="Product Detail - Shop",
            process_name="msedge.exe",
            blocks=[
                (SimRect(120, 80, 1160, 640), (241, 245, 249)),
                (SimRect(180, 120, 460, 520), (147, 197, 253)),
                (buy_btn, (249, 115, 22)),
            ],
            block_labels=["Shop Page", "Product Image", "Buy Now"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="checkout",
                    box=buy_btn,
                )
            ],
            auto_then=SimAutoTransition(to_state="popup_overlay", after_ms=300),
        ),
        SimState(
            name="popup_overlay",
            title="Promo Popup - Shop",
            process_name="msedge.exe",
            blocks=[
                (SimRect(120, 80, 1160, 640), (100, 116, 139)),
                (popup_rect, (190, 18, 60)),
                (close_btn, (239, 68, 68)),
            ],
            block_labels=["Dimmed Page", "Promo Popup Overlay", "Close X"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="product_page_dismissed",
                    box=close_btn,
                )
            ],
        ),
        SimState(
            name="product_page_dismissed",
            title="Product Detail - Shop",
            process_name="msedge.exe",
            blocks=[
                (SimRect(120, 80, 1160, 640), (241, 245, 249)),
                (SimRect(180, 120, 460, 520), (147, 197, 253)),
                (buy_btn, (249, 115, 22)),
            ],
            block_labels=["Shop Page (Clean)", "Product Image", "Buy Now"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="checkout",
                    box=buy_btn,
                )
            ],
        ),
        SimState(
            name="checkout",
            title="Checkout - Shop",
            process_name="msedge.exe",
            blocks=[
                (SimRect(120, 80, 1160, 640), (220, 252, 231)),
                (SimRect(440, 260, 840, 420), (34, 197, 94)),
            ],
            block_labels=["Checkout Page", "Order Confirmed"],
            rules=[],
        ),
    ]
    return SimDesktop(states=states, initial_state="product_page")


def _build_admin_uipi_scenario() -> SimDesktop:
    """构建场景 3：含管理员任务管理器窗口与普通任务栏的 UIPI 隔离仿真场景。"""
    admin_window = SimRect(240, 80, 1040, 620)
    taskbar = SimRect(0, 660, 1280, 720)
    start_btn = SimRect(16, 668, 136, 712)

    states = [
        SimState(
            name="desktop_with_taskmgr",
            title="Task Manager (Administrator)",
            process_name="Taskmgr.exe",
            blocks=[
                (admin_window, (51, 65, 85)),
                (taskbar, (30, 41, 59)),
                (start_btn, (59, 130, 246)),
            ],
            block_labels=["Task Manager Window", "Normal Taskbar", "Start"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="taskbar_active",
                    box=taskbar,
                )
            ],
            admin_box=admin_window,
        ),
        SimState(
            name="taskbar_active",
            title="Start Menu - Windows Taskbar",
            process_name="explorer.exe",
            blocks=[
                (admin_window, (51, 65, 85)),
                (SimRect(16, 400, 360, 656), (71, 85, 105)),
                (taskbar, (30, 41, 59)),
                (start_btn, (37, 99, 235)),
            ],
            block_labels=["Task Manager Window", "Start Panel", "Normal Taskbar", "Start Active"],
            rules=[
                SimRule(
                    actions=("click",),
                    to_state="desktop_with_taskmgr",
                    box=taskbar,
                )
            ],
            admin_box=admin_window,
        ),
    ]
    return SimDesktop(states=states, initial_state="desktop_with_taskmgr")


def build_standard_scenarios() -> dict[str, SimDesktop]:
    """构建并返回 3 个内置标准桌面仿真场景。

    Returns:
        包含 `notepad_workflow`、`popup_drift_scenario` 和
        `admin_uipi_scenario` 的字典。
    """
    return {
        "notepad_workflow": _build_notepad_workflow(),
        "popup_drift_scenario": _build_popup_drift_scenario(),
        "admin_uipi_scenario": _build_admin_uipi_scenario(),
    }
