"""Windows UIA 控件树采集、剪枝排序、密码脱敏与 ValuePattern 注入模块。"""

from __future__ import annotations

import re
import time
from collections import deque
from dataclasses import dataclass

from agyuse.dpi import Rect, enable_dpi_awareness, rect_to_norm

# 必须先锁定 DPI 感知，再导入 uiautomation
enable_dpi_awareness()
import uiautomation as auto  # noqa: E402

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "Button",
        "Edit",
        "Document",
        "ComboBox",
        "CheckBox",
        "RadioButton",
        "TabItem",
        "MenuItem",
        "ListItem",
        "TreeItem",
        "Hyperlink",
        "Slider",
        "Spinner",
        "SplitButton",
    }
)

CONTAINER_ROLES: frozenset[str] = frozenset({"Pane", "Group", "Custom", "Window", "ScrollViewer"})
PASSWORD_HINT_RE = re.compile(r"(password|passwd|密码|口令|secret|token)", re.IGNORECASE)


@dataclass(frozen=True)
class UiaNode:
    """精简后的可交互/语义 UIA 控件节点。"""

    ref_id: str
    role: str
    name: str
    automation_id: str
    bbox: list[float]
    center: list[float]
    physical_rect: Rect
    enabled: bool
    focused: bool
    readonly: bool
    is_password: bool
    value: str

    def to_dict(self) -> dict:
        return {
            "ref_id": self.ref_id,
            "role": self.role,
            "name": self.name,
            "automation_id": self.automation_id,
            "bbox": self.bbox,
            "center": self.center,
            "enabled": self.enabled,
            "focused": self.focused,
            "readonly": self.readonly,
            "is_password": self.is_password,
            "value": self.value,
        }


def _short_role(control_type_name: str) -> str:
    return control_type_name.removesuffix("Control") if control_type_name else "Unknown"


def _extract_value_and_readonly(ctrl: auto.Control, is_password: bool) -> tuple[str, bool]:
    if is_password:
        return "[REDACTED_PASSWORD]", True
    try:
        vp = ctrl.GetValuePattern()
        if vp is not None:
            val = vp.Value or ""
            ro = bool(vp.IsReadOnly)
            if len(val) > 120:
                val = val[:117] + "..."
            return val, ro
    except Exception:
        pass
    return "", False


def _intersects(a: Rect, b: Rect) -> bool:
    return not (a.right <= b.left or a.left >= b.right or a.bottom <= b.top or a.top >= b.bottom)


def capture_uia_tree(
    target_hwnd: int | None,
    target_rect: Rect,
    max_nodes: int = 120,
    max_depth: int = 10,
    time_budget_sec: float = 2.0,
) -> tuple[list[UiaNode], bool]:
    """采集并剪枝目标窗口/桌面的 UIA 树，返回 (节点列表, 是否被截断)。"""
    enable_dpi_awareness()
    raw_items: list[dict] = []
    truncated = False
    deadline = time.monotonic() + max(0.2, time_budget_sec)

    with auto.UIAutomationInitializerInThread():
        if target_hwnd:
            root = auto.ControlFromHandle(target_hwnd)
        else:
            root = auto.GetRootControl()
        if root is None:
            return [], False

        queue: deque[tuple[auto.Control, int]] = deque([(root, 0)])
        visited = 0
        hard_visit_limit = max(600, max_nodes * 8)

        while queue:
            if (
                visited >= hard_visit_limit
                or len(raw_items) >= max_nodes * 2
                or time.monotonic() >= deadline
            ):
                truncated = True
                break
            ctrl, depth = queue.popleft()
            visited += 1
            try:
                if bool(ctrl.IsOffscreen):
                    continue
                br = ctrl.BoundingRectangle
                if br is None or br.width() <= 0 or br.height() <= 0:
                    if depth < max_depth:
                        for ch in ctrl.GetChildren():
                            queue.append((ch, depth + 1))
                    continue

                phys = Rect(int(br.left), int(br.top), int(br.right), int(br.bottom))
                if not _intersects(phys, target_rect):
                    continue

                role = _short_role(ctrl.ControlTypeName or "")
                name = (ctrl.Name or "").strip()
                aid = (ctrl.AutomationId or "").strip()
                enabled = bool(ctrl.IsEnabled)
                focused = bool(ctrl.HasKeyboardFocus)
                is_pwd = bool(ctrl.IsPassword) or bool(
                    PASSWORD_HINT_RE.search(name) or PASSWORD_HINT_RE.search(aid)
                )

                is_interactive = role in INTERACTIVE_ROLES
                has_semantic = bool(name or aid or focused)

                # 仅保留交互控件、带语义的非纯容器节点
                if is_interactive or (role not in CONTAINER_ROLES and has_semantic):
                    val, ro = _extract_value_and_readonly(ctrl, is_pwd)
                    norm_box = rect_to_norm(phys, target_rect)
                    cx = round((norm_box[0] + norm_box[2]) / 2.0, 1)
                    cy = round((norm_box[1] + norm_box[3]) / 2.0, 1)
                    priority = 0 if (is_interactive and enabled) else (1 if is_interactive else 2)
                    raw_items.append(
                        {
                            "priority": priority,
                            "role": role,
                            "name": name[:100],
                            "automation_id": aid[:64],
                            "bbox": norm_box,
                            "center": [cx, cy],
                            "physical_rect": phys,
                            "enabled": enabled,
                            "focused": focused,
                            "readonly": ro,
                            "is_password": is_pwd,
                            "value": val,
                        }
                    )

                if depth < max_depth:
                    for ch in ctrl.GetChildren():
                        queue.append((ch, depth + 1))
            except Exception:
                continue

    # 交互控件优先保留，超出 max_nodes 截断并标记
    raw_items.sort(key=lambda item: item["priority"])
    if len(raw_items) > max_nodes:
        raw_items = raw_items[:max_nodes]
        truncated = True

    nodes: list[UiaNode] = []
    for idx, item in enumerate(raw_items, start=1):
        nodes.append(
            UiaNode(
                ref_id=f"e{idx}",
                role=item["role"],
                name=item["name"],
                automation_id=item["automation_id"],
                bbox=item["bbox"],
                center=item["center"],
                physical_rect=item["physical_rect"],
                enabled=item["enabled"],
                focused=item["focused"],
                readonly=item["readonly"],
                is_password=item["is_password"],
                value=item["value"],
            )
        )
    return nodes, truncated


def try_uia_set_value(
    target_hwnd: int,
    ref_node: UiaNode | None,
    text: str,
) -> bool:
    """尝试通过 UIA ValuePattern 直接设置文本（Tier 1 中文无损输入）。"""
    if ref_node is None or ref_node.is_password or ref_node.readonly:
        return False
    if ref_node.role not in {"Edit", "Document", "ComboBox"}:
        return False
    try:
        with auto.UIAutomationInitializerInThread():
            cx = (ref_node.physical_rect.left + ref_node.physical_rect.right) // 2
            cy = (ref_node.physical_rect.top + ref_node.physical_rect.bottom) // 2
            ctrl = auto.ControlFromPoint(cx, cy)
            if ctrl is None:
                return False
            vp = ctrl.GetValuePattern()
            if vp is None or vp.IsReadOnly:
                return False
            vp.SetValue(text)
            return (vp.Value or "") == text
    except Exception:
        return False
