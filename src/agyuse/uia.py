"""Windows UIA 控件树采集、剪枝排序、密码脱敏与 ValuePattern 注入模块。"""

from __future__ import annotations

import concurrent.futures
import ctypes
import fnmatch
import os
import queue
import re
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable

from agyuse.dpi import Rect, enable_dpi_awareness, rect_to_norm

# 必须先锁定 DPI 感知，再导入 uiautomation（仅在 Windows 平台导入）
enable_dpi_awareness()
if sys.platform == "win32":
    import uiautomation as auto  # noqa: E402
else:
    auto = None  # type: ignore[assignment]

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

CONTAINER_ROLES: frozenset[str] = frozenset(
    {
        "Pane",
        "Group",
        "Custom",
        "Window",
        "ScrollViewer",
        "Table",
        "DataGrid",
        "List",
        "Tree",
        "ToolBar",
        "StatusBar",
        "MenuBar",
        "Tab",
        "Header",
        "ScrollBar",
        "TitleBar",
    }
)
VALUE_ROLES: frozenset[str] = frozenset({"Edit", "Document", "ComboBox", "Spinner", "Slider"})
PASSWORD_HINT_RE = re.compile(r"(password|passwd|密码|口令|secret|token)", re.IGNORECASE)
GA_ROOT = 2

# 6 类常见 UIA COM HRESULT 错误码归一化映射（含无符号 32 位表示）
UIA_ERROR_CODES: dict[int, str] = {
    0x80040201: "UIA_E_ELEMENTNOTAVAILABLE",
    0x80040200: "UIA_E_ELEMENTNOTENABLED",
    0x80040202: "UIA_E_NOCLICKABLEPOINT",
    0x80040204: "UIA_E_PROXYASSEMBLYNOTLOADED",
    0x80131509: "UIA_E_INVALIDOPERATION",
    0x80131505: "UIA_E_TIMEOUT",
}


def normalize_hresult(code: int) -> int:
    """将有符号或无符号 HRESULT 统一归一化为 32 位无符号整数。"""
    return int(code) & 0xFFFFFFFF


def classify_uia_hresult(exc_or_code: BaseException | int | None) -> str | None:
    """识别并归一化 6 类 UIA_E_* 错误码，未命中则返回 None。"""
    if exc_or_code is None:
        return None
    if isinstance(exc_or_code, int):
        return UIA_ERROR_CODES.get(normalize_hresult(exc_or_code))
    hresult = getattr(exc_or_code, "hresult", None)
    if isinstance(hresult, int):
        hit = UIA_ERROR_CODES.get(normalize_hresult(hresult))
        if hit:
            return hit
    args = getattr(exc_or_code, "args", ())
    if args and isinstance(args[0], int):
        hit = UIA_ERROR_CODES.get(normalize_hresult(args[0]))
        if hit:
            return hit
    text = str(exc_or_code).lower()
    for code, name in UIA_ERROR_CODES.items():
        if f"0x{code:08x}" in text or name.lower() in text:
            return name
    return None


def _configure_uia2_timeouts(connection_ms: int = 1500, transaction_ms: int = 4000) -> bool:
    """尝试通过 IUIAutomation2 收紧连接/事务超时（默认系统值高达 2s / 20s）。"""
    try:
        client = getattr(getattr(auto, "_AutomationClient", None), "instance", None)
        inst = client() if callable(client) else None
        uia = getattr(inst, "IUIAutomation", None)
        if uia is None:
            return False
        if hasattr(uia, "ConnectionTimeout"):
            uia.ConnectionTimeout = int(connection_ms)
        if hasattr(uia, "TransactionTimeout"):
            uia.TransactionTimeout = int(transaction_ms)
        return True
    except Exception:
        return False

try:
    _user32 = ctypes.windll.user32
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
except Exception:  # pragma: no cover
    _user32 = None


class _UiaStaWorker:
    """专用单线程 STA Worker，复用 COM 初始化并配合 Future 实现强超时保护。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._queue: queue.Queue[
            tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], concurrent.futures.Future]
        ] = queue.Queue()
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._run, name="AGYUseUiaStaWorker", daemon=True)
            self._thread = t
            t.start()

    def _run(self) -> None:
        with auto.UIAutomationInitializerInThread():
            _configure_uia2_timeouts()
            while True:
                fn, args, kwargs, fut = self._queue.get()
                if fut.set_running_or_notify_cancel():
                    try:
                        res = fn(*args, **kwargs)
                    except Exception as exc:
                        fut.set_exception(exc)
                    else:
                        fut.set_result(res)

    def submit(
        self, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> concurrent.futures.Future:
        self._ensure_started()
        fut: concurrent.futures.Future = concurrent.futures.Future()
        self._queue.put((fn, args, kwargs, fut))
        return fut


_UIA_WORKER = _UiaStaWorker()


def submit_uia_sta(
    fn: Callable[..., Any],
    *args: Any,
    timeout: float = 1.5,
    **kwargs: Any,
) -> Any:
    """向常驻 UIA STA Worker 提交任务并附带强超时保护；非 win32 平台安全降级。"""
    if sys.platform != "win32":
        return fn(*args, **kwargs)
    wait_timeout = max(0.01, float(timeout))
    fut = _UIA_WORKER.submit(fn, *args, **kwargs)
    try:
        return fut.result(timeout=wait_timeout)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        raise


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

    def to_compact_line(self) -> str:
        """极简单行 DSL 表示，大幅压缩上下文 Token 占用。"""
        cx = int(round(self.center[0]))
        cy = int(round(self.center[1]))
        parts = [self.ref_id, self.role]
        if self.name:
            clean_name = " ".join(self.name.split()).replace('"', "'")[:60]
            parts.append(f'"{clean_name}"')
        parts.append(f"[{cx},{cy}]")
        if self.automation_id and self.automation_id != self.name:
            clean_aid = " ".join(self.automation_id.split())[:32]
            parts.append(f"id={clean_aid}")
        if self.value:
            clean_val = " ".join(self.value.split()).replace('"', "'")[:48]
            parts.append(f'val="{clean_val}"')
        if self.focused:
            parts.append("#focused")
        if not self.enabled:
            parts.append("#disabled")
        if self.readonly:
            parts.append("#ro")
        if self.is_password:
            parts.append("#pwd")
        return " ".join(parts)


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


def _finalize_raw_items(
    raw_items: list[dict], max_nodes: int, truncated: bool
) -> tuple[list[UiaNode], bool]:
    items = list(raw_items)
    items.sort(key=lambda item: item["priority"])
    if len(items) > max_nodes:
        items = items[:max_nodes]
        truncated = True

    nodes: list[UiaNode] = []
    for idx, item in enumerate(items, start=1):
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


def _walk_uia_tree_in_sta(
    target_hwnd: int | None,
    target_rect: Rect,
    max_nodes: int,
    max_depth: int,
    deadline: float,
    cancel_event: threading.Event,
    raw_items: list[dict],
) -> bool:
    truncated = False
    if target_hwnd:
        root = auto.ControlFromHandle(target_hwnd)
    else:
        root = auto.GetRootControl()
    if root is None:
        return False

    queue_nodes: deque[tuple[auto.Control, int]] = deque([(root, 0)])
    visited = 0
    hard_visit_limit = max(600, max_nodes * 8)
    self_pid = os.getpid()

    while queue_nodes:
        if (
            cancel_event.is_set()
            or visited >= hard_visit_limit
            or len(raw_items) >= max_nodes * 2
            or time.monotonic() >= deadline
        ):
            truncated = True
            break
        ctrl, depth = queue_nodes.popleft()
        visited += 1
        try:
            if not target_hwnd and depth == 1:
                if int(ctrl.ProcessId) == self_pid:
                    continue
            if bool(ctrl.IsOffscreen):
                continue
            br = ctrl.BoundingRectangle
            if br is None or br.width() <= 0 or br.height() <= 0:
                if depth < max_depth:
                    for ch in ctrl.GetChildren():
                        queue_nodes.append((ch, depth + 1))
                continue

            phys = Rect(int(br.left), int(br.top), int(br.right), int(br.bottom))
            if not _intersects(phys, target_rect):
                continue

            role = _short_role(ctrl.ControlTypeName or "")
            is_interactive = role in INTERACTIVE_ROLES

            # 跨进程 COM 提前短路：纯容器跳过 Name/AutomationId/IsEnabled/ValuePattern 等高开销读取
            if not is_interactive and role in CONTAINER_ROLES:
                if depth < max_depth:
                    for ch in ctrl.GetChildren():
                        queue_nodes.append((ch, depth + 1))
                continue

            name = (ctrl.Name or "").strip()
            aid = (ctrl.AutomationId or "").strip()
            focused = bool(ctrl.HasKeyboardFocus)
            has_semantic = bool(name or aid or focused)

            # 仅保留交互控件或带语义的非容器节点
            if is_interactive or has_semantic:
                enabled = bool(ctrl.IsEnabled)
                if role in VALUE_ROLES:
                    is_pwd = bool(ctrl.IsPassword) or bool(
                        PASSWORD_HINT_RE.search(name) or PASSWORD_HINT_RE.search(aid)
                    )
                    val, ro = _extract_value_and_readonly(ctrl, is_pwd)
                else:
                    is_pwd = False
                    val, ro = "", False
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
                    queue_nodes.append((ch, depth + 1))
        except Exception:
            continue

    return truncated


def capture_uia_tree(
    target_hwnd: int | None,
    target_rect: Rect,
    max_nodes: int = 50,
    max_depth: int = 10,
    time_budget_sec: float = 1.2,
) -> tuple[list[UiaNode], bool]:
    """采集并剪枝目标窗口/桌面的 UIA / AX 树，返回 (节点列表, 是否被截断)。"""
    if sys.platform == "darwin":
        try:
            from agyuse import macos_ax

            return macos_ax.capture_ax_tree(
                target_hwnd=target_hwnd,
                target_rect=target_rect,
                max_nodes=max_nodes,
                max_depth=max_depth,
                time_budget_sec=time_budget_sec,
            )
        except ImportError:
            return [], False
    if sys.platform != "win32" or auto is None:
        return [], False
    enable_dpi_awareness()
    budget = max(0.2, float(time_budget_sec))
    deadline = time.monotonic() + budget
    raw_items: list[dict] = []
    cancel_event = threading.Event()

    fut = _UIA_WORKER.submit(
        _walk_uia_tree_in_sta,
        target_hwnd,
        target_rect,
        max_nodes,
        max_depth,
        deadline,
        cancel_event,
        raw_items,
    )
    try:
        truncated = bool(fut.result(timeout=budget + 0.15))
    except concurrent.futures.TimeoutError:
        cancel_event.set()
        fut.cancel()
        truncated = True
    except Exception:
        cancel_event.set()
        truncated = False

    return _finalize_raw_items(raw_items, max_nodes=max_nodes, truncated=truncated)


def _control_belongs_to_hwnd(ctrl: Any, target_hwnd: int) -> bool:
    """通过 GetAncestor(NativeWindowHandle, GA_ROOT) 校验 UIA 控件归属目标顶层窗口。"""
    if target_hwnd <= 0:
        return True
    cur = ctrl
    for _ in range(12):
        if cur is None:
            break
        try:
            hwnd = int(cur.NativeWindowHandle or 0)
        except Exception:
            hwnd = 0
        if hwnd:
            if hwnd == target_hwnd:
                return True
            if _user32 is not None:
                try:
                    root = int(_user32.GetAncestor(hwnd, GA_ROOT) or hwnd)
                    return root == target_hwnd
                except Exception:
                    return hwnd == target_hwnd
            return hwnd == target_hwnd
        try:
            cur = cur.GetParentControl()
        except Exception:
            break
    return False


def _uia_set_value_in_sta(
    target_hwnd: int,
    ref_node: UiaNode,
    text: str,
    clear_before_typing: bool = False,
) -> bool:
    cx = (ref_node.physical_rect.left + ref_node.physical_rect.right) // 2
    cy = (ref_node.physical_rect.top + ref_node.physical_rect.bottom) // 2
    ctrl = auto.ControlFromPoint(cx, cy)
    if ctrl is None:
        return False
    if target_hwnd > 0 and not _control_belongs_to_hwnd(ctrl, int(target_hwnd)):
        return False
    try:
        if bool(ctrl.IsPassword):
            return False
    except Exception:
        pass
    vp = ctrl.GetValuePattern()
    if vp is None or vp.IsReadOnly:
        return False
    # ValuePattern.SetValue 为全量替换；未要求清空且控件当前非空时禁止覆盖原内容
    if not clear_before_typing and (vp.Value or ""):
        return False
    vp.SetValue(text)
    return (vp.Value or "") == text


def try_uia_set_value(
    target_hwnd: int,
    ref_node: UiaNode | None,
    text: str,
    clear_before_typing: bool = False,
) -> bool:
    """尝试通过 UIA ValuePattern 或 macOS AXValue 直接设置文本（校验归属、密码与非空防覆盖）。"""
    if ref_node is None or ref_node.is_password or ref_node.readonly:
        return False
    if ref_node.role not in {"Edit", "Document", "ComboBox"}:
        return False
    if not clear_before_typing and ref_node.value:
        return False
    if sys.platform == "darwin":
        try:
            from agyuse import macos_ax

            return bool(
                macos_ax.try_ax_set_value(
                    int(target_hwnd or 0),
                    ref_node,
                    text,
                    clear_before_typing=clear_before_typing,
                )
            )
        except ImportError:
            return False
    if sys.platform != "win32" or auto is None:
        return False
    try:
        return bool(
            submit_uia_sta(
                _uia_set_value_in_sta,
                int(target_hwnd or 0),
                ref_node,
                text,
                clear_before_typing,
                timeout=1.0,
            )
        )
    except Exception:
        return False


def _match_text_score(value: str, pattern: str) -> int | None:
    """大小写不敏感匹配：精确=0，通配符=1，包含=2，不匹配=None。"""
    val = (value or "").strip().lower()
    pat = (pattern or "").strip().lower()
    if not pat:
        return 0
    if val == pat:
        return 0
    if "*" in pat or "?" in pat:
        return 1 if fnmatch.fnmatchcase(val, pat) else None
    if pat in val:
        return 2
    return None


def find_matching_uia_node(
    nodes: list[UiaNode],
    *,
    match_name: str | None = None,
    match_role: str | None = None,
    match_automation_id: str | None = None,
) -> UiaNode | None:
    """从 UIA / AX 节点列表中按语义选择器筛选最佳可见启用控件（精确 > 通配符 > 包含）。"""
    role_pat = (match_role or "").strip().lower()
    name_pat = (match_name or "").strip()
    aid_pat = (match_automation_id or "").strip()
    if not role_pat and not name_pat and not aid_pat:
        return None

    best_key: tuple[int, int, int, int] | None = None
    best_node: UiaNode | None = None

    for idx, node in enumerate(nodes):
        if not node.enabled:
            continue
        if node.physical_rect.width <= 0 or node.physical_rect.height <= 0:
            continue
        if role_pat and node.role.strip().lower() != role_pat:
            continue

        aid_score = 0
        if aid_pat:
            sc = _match_text_score(node.automation_id, aid_pat)
            if sc is None or sc == 2:
                # AutomationId 默认要求精确或通配符匹配
                continue
            aid_score = sc

        name_score = 0
        if name_pat:
            sc = _match_text_score(node.name, name_pat)
            if sc is None:
                continue
            name_score = sc

        non_interactive_penalty = 0 if node.role in INTERACTIVE_ROLES else 1
        key = (name_score, aid_score, non_interactive_penalty, idx)
        if best_key is None or key < best_key:
            best_key = key
            best_node = node

    return best_node


def _walk_same_pid_popups_in_sta(
    pid: int,
    exclude_hwnd: int,
    max_nodes: int,
    deadline: float,
    cancel_event: threading.Event,
    raw_items: list[dict],
) -> None:
    root = auto.GetRootControl()
    if root is None:
        return
    try:
        top_children = root.GetChildren()
    except Exception:
        return

    for child in top_children:
        if cancel_event.is_set() or time.monotonic() >= deadline or len(raw_items) >= max_nodes:
            break
        try:
            if int(child.ProcessId or 0) != int(pid):
                continue
            hwnd = int(child.NativeWindowHandle or 0)
            if exclude_hwnd and hwnd == exclude_hwnd:
                continue
            if bool(child.IsOffscreen):
                continue
            br = child.BoundingRectangle
            if br is None or br.width() <= 0 or br.height() <= 0:
                continue
            popup_rect = Rect(int(br.left), int(br.top), int(br.right), int(br.bottom))
            if hwnd:
                _walk_uia_tree_in_sta(
                    hwnd,
                    popup_rect,
                    max_nodes,
                    8,
                    deadline,
                    cancel_event,
                    raw_items,
                )
        except Exception:
            continue


def capture_same_pid_popup_nodes(
    pid: int,
    exclude_hwnd: int = 0,
    max_nodes: int = 80,
    time_budget_sec: float = 0.45,
) -> list[UiaNode]:
    """快速采集同一进程新弹出的顶层菜单/对话框窗口（如 Win32 #32768 菜单）的 UIA 节点。"""
    if sys.platform != "win32" or auto is None or pid <= 0:
        return []
    enable_dpi_awareness()
    budget = max(0.15, float(time_budget_sec))
    deadline = time.monotonic() + budget
    raw_items: list[dict] = []
    cancel_event = threading.Event()
    fut = _UIA_WORKER.submit(
        _walk_same_pid_popups_in_sta,
        int(pid),
        int(exclude_hwnd or 0),
        max_nodes,
        deadline,
        cancel_event,
        raw_items,
    )
    try:
        fut.result(timeout=budget + 0.15)
    except concurrent.futures.TimeoutError:
        cancel_event.set()
        fut.cancel()
    except Exception:
        cancel_event.set()
    nodes, _ = _finalize_raw_items(raw_items, max_nodes=max_nodes, truncated=False)
    return nodes
