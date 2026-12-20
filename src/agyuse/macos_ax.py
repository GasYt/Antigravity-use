"""macOS (Darwin) AXUIElement 无障碍树采集、密码脱敏与后台无焦点操控模块。

所有 PyObjC 导入均采用惰性/受保护方式，确保在 Windows/Linux 下导入本模块不报错，
并支持跨平台 Mock 单元测试。
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import Any

from agyuse.dpi import Rect, rect_to_norm
from agyuse.uia import UiaNode

try:
    import ApplicationServices  # type: ignore[import-not-found]
except Exception:
    ApplicationServices = None  # type: ignore[assignment]

try:
    import Quartz  # type: ignore[import-not-found]
except Exception:
    Quartz = None  # type: ignore[assignment]

_AX_TIMEOUT_SEC = 1.5
_PASSWORD_HINT_RE = re.compile(r"(password|passwd|密码|口令|secret|token)", re.IGNORECASE)

# AXRole 到跨平台统一可读角色名的映射
_AX_ROLE_MAP: dict[str, str] = {
    "AXButton": "Button",
    "AXTextField": "Edit",
    "AXTextArea": "Edit",
    "AXSearchField": "Edit",
    "AXSecureTextField": "Edit",
    "AXComboBox": "ComboBox",
    "AXCheckBox": "CheckBox",
    "AXRadioButton": "RadioButton",
    "AXMenu": "Menu",
    "AXMenuBar": "MenuBar",
    "AXMenuBarItem": "MenuItem",
    "AXMenuButton": "Button",
    "AXMenuItem": "MenuItem",
    "AXStaticText": "Text",
    "AXLink": "Hyperlink",
    "AXTab": "TabItem",
    "AXTabGroup": "Tab",
    "AXSlider": "Slider",
    "AXImage": "Image",
    "AXWindow": "Window",
    "AXSheet": "Window",
    "AXDialog": "Window",
    "AXFloatingWindow": "Window",
    "AXPopover": "Pane",
    "AXDrawer": "Pane",
    "AXGroup": "Group",
    "AXScrollArea": "Pane",
    "AXSplitGroup": "Pane",
    "AXToolbar": "ToolBar",
    "AXList": "List",
    "AXTable": "Table",
    "AXRow": "ListItem",
    "AXOutline": "Tree",
    "AXPopUpButton": "ComboBox",
}

_INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "Button",
        "Edit",
        "ComboBox",
        "CheckBox",
        "RadioButton",
        "TabItem",
        "MenuItem",
        "ListItem",
        "Hyperlink",
        "Slider",
    }
)

_CONTAINER_ROLES: frozenset[str] = frozenset(
    {
        "Window",
        "Group",
        "Pane",
        "Tab",
        "ToolBar",
        "List",
        "Table",
        "Tree",
        "ScrollBar",
        "Application",
        "Menu",
        "MenuBar",
    }
)

_POPUP_AX_ROLES: frozenset[str] = frozenset(
    {
        "AXMenu",
        "AXPopover",
        "AXSheet",
        "AXDialog",
        "AXDrawer",
        "AXFloatingWindow",
    }
)

_POPUP_SUBROLES: frozenset[str] = frozenset(
    {
        "AXDialog",
        "AXSystemDialog",
        "AXFloatingWindow",
        "AXSheet",
    }
)

_VALUE_ROLES: frozenset[str] = frozenset({"Edit", "ComboBox", "Slider"})


def _app_services() -> Any | None:
    """获取 ApplicationServices 模块（支持测试 monkeypatch 或惰性导入）。"""
    global ApplicationServices
    if ApplicationServices is not None:
        return ApplicationServices
    try:
        import ApplicationServices as aps  # type: ignore[import-not-found]

        ApplicationServices = aps
        return aps
    except Exception:
        return None


def _ax_const(aps: Any, name: str, default: str) -> str:
    return getattr(aps, name, default) if aps is not None else default


def _map_ax_role(ax_role: str) -> str:
    if not ax_role:
        return "Unknown"
    if ax_role in _AX_ROLE_MAP:
        return _AX_ROLE_MAP[ax_role]
    return ax_role.removeprefix("AX") or "Unknown"


def _ax_copy_attr(aps: Any, elem: Any, attr: str) -> Any:
    """安全读取 AXUIElement 属性值，兼容 PyObjC 返回 (err, value) 或直接返回 value。"""
    copy_fn = getattr(aps, "AXUIElementCopyAttributeValue", None)
    if not callable(copy_fn):
        return None
    try:
        res = copy_fn(elem, attr, None)
    except TypeError:
        try:
            res = copy_fn(elem, attr)
        except Exception:
            return None
    except Exception:
        return None

    if isinstance(res, tuple) and len(res) == 2:
        err, val = res
        if err not in (0, None):
            return None
        return val
    return res


def _extract_ax_point(aps: Any, val: Any) -> tuple[int, int] | None:
    if val is None:
        return None
    if hasattr(val, "x") and hasattr(val, "y"):
        return int(round(float(val.x))), int(round(float(val.y)))
    if isinstance(val, (tuple, list)) and len(val) == 2:
        return int(round(float(val[0]))), int(round(float(val[1])))
    if isinstance(val, Mapping):
        return int(round(float(val.get("x", 0)))), int(round(float(val.get("y", 0))))
    get_val = getattr(aps, "AXValueGetValue", None)
    cg_point_type = getattr(aps, "kAXValueCGPointType", 1)
    if callable(get_val):
        try:
            res = get_val(val, cg_point_type, None)
            if isinstance(res, tuple) and len(res) == 2 and res[0]:
                pt = res[1]
                return int(round(float(getattr(pt, "x", 0)))), int(round(float(getattr(pt, "y", 0))))
        except Exception:
            pass
    return None


def _extract_ax_size(aps: Any, val: Any) -> tuple[int, int] | None:
    if val is None:
        return None
    if hasattr(val, "width") and hasattr(val, "height"):
        return int(round(float(val.width))), int(round(float(val.height)))
    if isinstance(val, (tuple, list)) and len(val) == 2:
        return int(round(float(val[0]))), int(round(float(val[1])))
    if isinstance(val, Mapping):
        return int(round(float(val.get("width", 0)))), int(round(float(val.get("height", 0))))
    get_val = getattr(aps, "AXValueGetValue", None)
    cg_size_type = getattr(aps, "kAXValueCGSizeType", 2)
    if callable(get_val):
        try:
            res = get_val(val, cg_size_type, None)
            if isinstance(res, tuple) and len(res) == 2 and res[0]:
                sz = res[1]
                return int(round(float(getattr(sz, "width", 0)))), int(round(float(getattr(sz, "height", 0))))
        except Exception:
            pass
    return None


def _get_ax_rect(aps: Any, elem: Any) -> Rect | None:
    pos_attr = _ax_const(aps, "kAXPositionAttribute", "AXPosition")
    size_attr = _ax_const(aps, "kAXSizeAttribute", "AXSize")
    pos = _extract_ax_point(aps, _ax_copy_attr(aps, elem, pos_attr))
    sz = _extract_ax_size(aps, _ax_copy_attr(aps, elem, size_attr))
    if pos is None or sz is None:
        return None
    w, h = sz
    if w <= 0 or h <= 0:
        return None
    return Rect(pos[0], pos[1], pos[0] + w, pos[1] + h)


def _intersects(a: Rect, b: Rect) -> bool:
    return not (a.right <= b.left or a.left >= b.right or a.bottom <= b.top or a.top >= b.bottom)


def _mark_ax_visited(
    elem: Any,
    visited_ids: set[int],
    visited_hashable: set[Any],
    keepalive: list[Any] | None = None,
) -> bool:
    """标记 AX 节点已访问以防止环引用死循环；若此前已访问则返回 True。

    真实 PyObjC ``AXUIElementRef`` 实现了 ``CFHash``/``CFEqual``，可跨不同包装实例精确判重；
    单元测试中的 ``SimpleNamespace`` 等不可哈希 Mock 对象自动回退到对象 ``id``。
    """
    try:
        if elem in visited_hashable:
            return True
        visited_hashable.add(elem)
        return False
    except TypeError:
        eid = id(elem)
        if eid in visited_ids:
            return True
        visited_ids.add(eid)
        if keepalive is not None:
            keepalive.append(elem)
        return False


def _get_ax_window_id(aps: Any, elem: Any) -> int:
    """安全获取 AXUIElement 关联的 CGWindowID，不可用时返回 0。"""
    get_wid = getattr(aps, "_AXUIElementGetWindow", None)
    if not callable(get_wid):
        return 0
    try:
        res = get_wid(elem, None)
    except TypeError:
        try:
            res = get_wid(elem)
        except Exception:
            return 0
    except Exception:
        return 0
    try:
        if isinstance(res, tuple) and len(res) == 2:
            err, wid = res
            if err not in (0, None):
                return 0
            return int(wid or 0)
        return int(res or 0)
    except Exception:
        return 0


def _get_virtual_screen_rect_safe() -> Rect | None:
    """安全获取跨显示器虚拟屏幕物理矩形，不可用或为空时返回 None。"""
    try:
        from agyuse import macos_quartz

        vrect = macos_quartz.get_virtual_screen_rect_macos()
        if vrect.width > 0 and vrect.height > 0:
            return vrect
    except Exception:
        pass
    return None


def _is_ax_elem_visible(
    aps: Any,
    elem: Any,
    phys: Rect | None,
    screen_rect: Rect | None,
) -> bool:
    """校验 AX 节点尺寸非零、未被隐藏且在屏幕可见区域内。"""
    if phys is None or phys.width <= 0 or phys.height <= 0:
        return False
    hidden_attr = _ax_const(aps, "kAXHiddenAttribute", "AXHidden")
    if bool(_ax_copy_attr(aps, elem, hidden_attr) or False):
        return False
    if screen_rect is not None and screen_rect.width > 0 and screen_rect.height > 0:
        if not _intersects(phys, screen_rect):
            return False
    return True


def _find_ax_app_and_window_for_pid(
    aps: Any,
    pid: int,
    target_hwnd: int | None,
    target_rect: Rect | None,
) -> tuple[Any | None, Any | None]:
    create_app = getattr(aps, "AXUIElementCreateApplication", None)
    if not callable(create_app) or pid <= 0:
        return None, None
    app_elem = create_app(int(pid))
    if app_elem is None:
        return None, None

    win_attr = _ax_const(aps, "kAXWindowsAttribute", "AXWindows")
    windows = _ax_copy_attr(aps, app_elem, win_attr)
    if not windows:
        return app_elem, app_elem

    win_list = list(windows)
    if target_hwnd:
        for w in win_list:
            if _get_ax_window_id(aps, w) == int(target_hwnd):
                return app_elem, w

    if target_rect is not None and target_rect.width > 0 and target_rect.height > 0:
        best_win = None
        best_dist = 10**12
        for w in win_list:
            r = _get_ax_rect(aps, w)
            if r is None:
                continue
            dist = (
                abs(r.left - target_rect.left)
                + abs(r.top - target_rect.top)
                + abs(r.width - target_rect.width)
                + abs(r.height - target_rect.height)
            )
            if dist < best_dist:
                best_dist = dist
                best_win = w
        if best_win is not None:
            return app_elem, best_win

    return app_elem, (win_list[0] if win_list else app_elem)


def _find_ax_window_for_pid(
    aps: Any,
    pid: int,
    target_hwnd: int | None,
    target_rect: Rect | None,
) -> Any | None:
    _, win_elem = _find_ax_app_and_window_for_pid(aps, pid, target_hwnd, target_rect)
    return win_elem


def _collect_open_popup_roots(
    aps: Any,
    app_elem: Any,
    *,
    root_win_elem: Any | None = None,
    exclude_hwnd: int = 0,
    include_other_windows: bool = False,
    screen_rect: Rect | None = None,
) -> list[tuple[Any, Rect]]:
    """收集应用下所有已展开的菜单（AXMenuBar/AXExtrasMenuBar/顶层 AXMenu）及弹出层根节点。"""
    role_attr = _ax_const(aps, "kAXRoleAttribute", "AXRole")
    subrole_attr = _ax_const(aps, "kAXSubroleAttribute", "AXSubrole")
    children_attr = _ax_const(aps, "kAXChildrenAttribute", "AXChildren")
    menubar_attr = _ax_const(aps, "kAXMenuBarAttribute", "AXMenuBar")
    extras_mb_attr = _ax_const(aps, "kAXExtrasMenuBarAttribute", "AXExtrasMenuBar")
    windows_attr = _ax_const(aps, "kAXWindowsAttribute", "AXWindows")
    focused_win_attr = _ax_const(aps, "kAXFocusedWindowAttribute", "AXFocusedWindow")

    roots: list[tuple[Any, Rect]] = []
    seen_ids: set[int] = set()
    seen_hashable: set[Any] = set()
    seen_keepalive: list[Any] = []
    seen_sigs: set[tuple[str, int, int, int, int]] = set()
    scanned_ids: set[int] = set()
    scanned_hashable: set[Any] = set()
    scanned_keepalive: list[Any] = []

    def _add_root(elem: Any, rect: Rect, role_hint: str) -> None:
        sig = (role_hint, rect.left, rect.top, rect.right, rect.bottom)
        if sig in seen_sigs:
            return
        if _mark_ax_visited(elem, seen_ids, seen_hashable, seen_keepalive):
            return
        seen_sigs.add(sig)
        roots.append((elem, rect))

    def _scan_direct_popup_children(parent_elem: Any, roles: frozenset[str]) -> None:
        if _mark_ax_visited(parent_elem, scanned_ids, scanned_hashable, scanned_keepalive):
            return
        children = _ax_copy_attr(aps, parent_elem, children_attr) or []
        for ch in children:
            try:
                ch_role = str(_ax_copy_attr(aps, ch, role_attr) or "")
                if ch_role not in roles:
                    continue
                ch_rect = _get_ax_rect(aps, ch)
                if _is_ax_elem_visible(aps, ch, ch_rect, screen_rect):
                    assert ch_rect is not None
                    _add_root(ch, ch_rect, ch_role)
            except Exception:
                continue

    # 1. 遍历 AXMenuBar 与 AXExtrasMenuBar 下已展开且拥有可见非零尺寸子 AXMenu 的菜单项
    for mb_attr in (menubar_attr, extras_mb_attr):
        try:
            mb = _ax_copy_attr(aps, app_elem, mb_attr)
            if mb is None:
                continue
            if _mark_ax_visited(mb, scanned_ids, scanned_hashable, scanned_keepalive):
                continue
            mb_items = _ax_copy_attr(aps, mb, children_attr) or []
            for item in mb_items:
                _scan_direct_popup_children(item, frozenset({"AXMenu"}))
        except Exception:
            continue

    # 2. 扫描应用顶层直接挂载的弹出层（右键上下文菜单 AXMenu / AXPopover / AXSheet 等）
    try:
        _scan_direct_popup_children(app_elem, _POPUP_AX_ROLES)
    except Exception:
        pass

    # 3. 扫描指定主窗口直属挂载的 AXSheet / AXPopover / AXMenu
    if root_win_elem is not None and root_win_elem is not app_elem:
        try:
            _scan_direct_popup_children(root_win_elem, frozenset({"AXSheet", "AXPopover", "AXMenu"}))
        except Exception:
            pass

    # 4. 按需扫描同 PID 其他窗口（对话框 / Sheet / 浮动面板）
    if include_other_windows:
        win_candidates: list[Any] = []
        try:
            wins = _ax_copy_attr(aps, app_elem, windows_attr) or []
            win_candidates.extend(list(wins))
        except Exception:
            pass
        try:
            fwin = _ax_copy_attr(aps, app_elem, focused_win_attr)
            if fwin is not None:
                win_candidates.append(fwin)
        except Exception:
            pass

        for w in win_candidates:
            try:
                if root_win_elem is not None and w is root_win_elem:
                    continue
                wid = _get_ax_window_id(aps, w)
                if exclude_hwnd > 0 and wid == exclude_hwnd:
                    _scan_direct_popup_children(w, frozenset({"AXSheet", "AXPopover", "AXMenu"}))
                    continue

                w_role = str(_ax_copy_attr(aps, w, role_attr) or "")
                w_subrole = str(_ax_copy_attr(aps, w, subrole_attr) or "")
                is_popup_win = (w_role in _POPUP_AX_ROLES) or (w_subrole in _POPUP_SUBROLES)

                # 当 exclude_hwnd > 0 且无法读取 CGWindowID (wid == 0) 时，仅采信显式弹出/对话框角色窗口
                if wid > 0 or exclude_hwnd <= 0 or is_popup_win:
                    w_rect = _get_ax_rect(aps, w)
                    if _is_ax_elem_visible(aps, w, w_rect, screen_rect):
                        assert w_rect is not None
                        _add_root(w, w_rect, w_role or "AXWindow")
                        continue

                _scan_direct_popup_children(w, frozenset({"AXSheet", "AXPopover", "AXMenu"}))
            except Exception:
                continue

    return roots


def _walk_ax_tree(
    aps: Any,
    root_elem: Any,
    target_rect: Rect,
    max_nodes: int,
    max_depth: int,
    deadline: float,
    cancel_event: threading.Event,
    raw_items: list[dict[str, Any]],
    *,
    clip_rect: Rect | None = None,
    screen_rect: Rect | None = None,
    seen_sigs: set[tuple[str, str, str, int, int, int, int]] | None = None,
    truncated_flag: list[bool] | None = None,
) -> None:
    role_attr = _ax_const(aps, "kAXRoleAttribute", "AXRole")
    title_attr = _ax_const(aps, "kAXTitleAttribute", "AXTitle")
    desc_attr = _ax_const(aps, "kAXDescriptionAttribute", "AXDescription")
    label_attr = _ax_const(aps, "kAXLabelValueAttribute", "AXLabelValue")
    id_attr = _ax_const(aps, "kAXIdentifierAttribute", "AXIdentifier")
    enabled_attr = _ax_const(aps, "kAXEnabledAttribute", "AXEnabled")
    focused_attr = _ax_const(aps, "kAXFocusedAttribute", "AXFocused")
    value_attr = _ax_const(aps, "kAXValueAttribute", "AXValue")
    children_attr = _ax_const(aps, "kAXChildrenAttribute", "AXChildren")

    active_clip = clip_rect
    local_seen = seen_sigs if seen_sigs is not None else set()
    visited_ids: set[int] = set()
    visited_hashable: set[Any] = set()
    visited_keepalive: list[Any] = []
    queue_nodes: deque[tuple[Any, int]] = deque([(root_elem, 0)])
    visited = 0
    hard_visit_limit = max(500, max_nodes * 10)

    while queue_nodes:
        if (
            cancel_event.is_set()
            or visited >= hard_visit_limit
            or len(raw_items) >= max_nodes * 2
            or time.monotonic() >= deadline
        ):
            if truncated_flag is not None:
                truncated_flag[0] = True
            break
        elem, depth = queue_nodes.popleft()
        if _mark_ax_visited(elem, visited_ids, visited_hashable, visited_keepalive):
            continue
        visited += 1
        try:
            ax_role = str(_ax_copy_attr(aps, elem, role_attr) or "")
            role = _map_ax_role(ax_role)
            phys = _get_ax_rect(aps, elem)
            if phys is None:
                # 未展开的 AXMenu 无有效尺寸，禁止向其未显示的子项递归
                if ax_role == "AXMenu":
                    continue
                if depth < max_depth:
                    children = _ax_copy_attr(aps, elem, children_attr) or []
                    for ch in children:
                        queue_nodes.append((ch, depth + 1))
                continue

            if not _is_ax_elem_visible(aps, elem, phys, screen_rect):
                continue

            if active_clip is not None and ax_role not in _POPUP_AX_ROLES and not _intersects(phys, active_clip):
                continue

            is_interactive = role in _INTERACTIVE_ROLES
            if not is_interactive and role in _CONTAINER_ROLES:
                if depth < max_depth:
                    children = _ax_copy_attr(aps, elem, children_attr) or []
                    for ch in children:
                        queue_nodes.append((ch, depth + 1))
                continue

            name_raw = (
                _ax_copy_attr(aps, elem, title_attr)
                or _ax_copy_attr(aps, elem, label_attr)
                or _ax_copy_attr(aps, elem, desc_attr)
                or ""
            )
            name = str(name_raw).strip()
            aid = str(_ax_copy_attr(aps, elem, id_attr) or "").strip()
            focused = bool(_ax_copy_attr(aps, elem, focused_attr) or False)
            has_semantic = bool(name or aid or focused)

            if is_interactive or has_semantic:
                item_sig = (
                    role,
                    name[:100],
                    aid[:64],
                    phys.left,
                    phys.top,
                    phys.right,
                    phys.bottom,
                )
                if item_sig not in local_seen:
                    local_seen.add(item_sig)
                    enabled_val = _ax_copy_attr(aps, elem, enabled_attr)
                    enabled = True if enabled_val is None else bool(enabled_val)

                    is_pwd = ax_role == "AXSecureTextField" or (
                        role in _VALUE_ROLES
                        and bool(_PASSWORD_HINT_RE.search(name) or _PASSWORD_HINT_RE.search(aid))
                    )
                    if is_pwd:
                        val = "[REDACTED_PASSWORD]"
                        ro = True
                    elif role in _VALUE_ROLES or role == "Text":
                        raw_val = _ax_copy_attr(aps, elem, value_attr)
                        val = str(raw_val) if raw_val is not None else ""
                        if len(val) > 120:
                            val = val[:117] + "..."
                        ro = False
                    else:
                        val = ""
                        ro = False

                    bbox = rect_to_norm(phys, target_rect)
                    cx = round((bbox[0] + bbox[2]) / 2.0, 1)
                    cy = round((bbox[1] + bbox[3]) / 2.0, 1)
                    priority = 0 if (is_interactive and enabled) else (1 if is_interactive else 2)
                    raw_items.append(
                        {
                            "priority": priority,
                            "role": role,
                            "name": name[:100],
                            "automation_id": aid[:64],
                            "bbox": bbox,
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
                children = _ax_copy_attr(aps, elem, children_attr) or []
                for ch in children:
                    queue_nodes.append((ch, depth + 1))
        except Exception:
            continue


def _finalize_ax_nodes(raw_items: list[dict[str, Any]], max_nodes: int) -> list[UiaNode]:
    items = list(raw_items)
    items.sort(key=lambda it: it["priority"])
    if len(items) > max_nodes:
        items = items[:max_nodes]

    nodes: list[UiaNode] = []
    for idx, it in enumerate(items, start=1):
        nodes.append(
            UiaNode(
                ref_id=f"e{idx}",
                role=it["role"],
                name=it["name"],
                automation_id=it["automation_id"],
                bbox=it["bbox"],
                center=it["center"],
                physical_rect=it["physical_rect"],
                enabled=it["enabled"],
                focused=it["focused"],
                readonly=it["readonly"],
                is_password=it["is_password"],
                value=it["value"],
            )
        )
    return nodes


def capture_ax_tree_with_truncation(
    target_rect: Rect,
    root_hwnd: int | None = None,
    max_nodes: int = 50,
    max_depth: int = 8,
    *,
    target_hwnd: int | None = None,
    time_budget_sec: float | None = None,
) -> tuple[list[UiaNode], bool]:
    """采集并剪枝 macOS AXUIElement 无障碍树，返回 ``(nodes, truncated)``。"""
    aps = _app_services()
    if aps is None:
        return [], False

    from agyuse import macos_quartz

    effective_hwnd = root_hwnd if root_hwnd is not None else target_hwnd
    pid = 0
    win_rect = target_rect
    if effective_hwnd is not None and effective_hwnd > 0:
        win = macos_quartz.get_window_info_macos(effective_hwnd)
        if win is not None:
            pid = win.pid
            win_rect = win.rect
    else:
        win = macos_quartz.get_foreground_window_info_macos()
        if win is not None:
            pid = win.pid
            effective_hwnd = win.hwnd
            win_rect = win.rect

    if pid <= 0:
        return [], False

    budget = max(0.05, float(time_budget_sec)) if time_budget_sec is not None else float(_AX_TIMEOUT_SEC)
    raw_items: list[dict[str, Any]] = []
    truncated_flag = [False]
    cancel_event = threading.Event()
    deadline = time.monotonic() + budget
    screen_rect = _get_virtual_screen_rect_safe()

    def _worker() -> None:
        app_elem, root_elem = _find_ax_app_and_window_for_pid(aps, pid, effective_hwnd, win_rect)
        if root_elem is None:
            return
        seen_sigs: set[tuple[str, str, str, int, int, int, int]] = set()
        _walk_ax_tree(
            aps=aps,
            root_elem=root_elem,
            target_rect=target_rect,
            max_nodes=max_nodes,
            max_depth=max_depth,
            deadline=deadline,
            cancel_event=cancel_event,
            raw_items=raw_items,
            clip_rect=target_rect,
            screen_rect=screen_rect,
            seen_sigs=seen_sigs,
            truncated_flag=truncated_flag,
        )
        if app_elem is not None and not cancel_event.is_set() and time.monotonic() < deadline:
            popup_roots = _collect_open_popup_roots(
                aps,
                app_elem,
                root_win_elem=root_elem,
                include_other_windows=False,
                screen_rect=screen_rect,
            )
            for p_elem, p_rect in popup_roots:
                if cancel_event.is_set() or time.monotonic() >= deadline or len(raw_items) >= max_nodes * 2:
                    truncated_flag[0] = True
                    break
                norm_rect = target_rect if (target_rect.width > 0 and target_rect.height > 0) else p_rect
                _walk_ax_tree(
                    aps=aps,
                    root_elem=p_elem,
                    target_rect=norm_rect,
                    max_nodes=max_nodes,
                    max_depth=max_depth,
                    deadline=deadline,
                    cancel_event=cancel_event,
                    raw_items=raw_items,
                    clip_rect=None,
                    screen_rect=screen_rect,
                    seen_sigs=seen_sigs,
                    truncated_flag=truncated_flag,
                )
        elif app_elem is not None and (cancel_event.is_set() or time.monotonic() >= deadline):
            truncated_flag[0] = True

    t = threading.Thread(target=_worker, name="AGYUseMacOSAxWorker", daemon=True)
    t.start()
    t.join(timeout=budget)
    if t.is_alive():
        cancel_event.set()
        return [], True

    was_truncated = bool(truncated_flag[0] or len(raw_items) > max_nodes)
    return _finalize_ax_nodes(raw_items, max_nodes=max_nodes), was_truncated


def capture_ax_tree(
    target_rect: Rect,
    root_hwnd: int | None = None,
    max_nodes: int = 50,
    max_depth: int = 8,
    *,
    target_hwnd: int | None = None,
    time_budget_sec: float | None = None,
) -> list[UiaNode]:
    """采集并剪枝 macOS AXUIElement 无障碍树（含菜单栏与弹出层穿透，带超时熔断）。"""
    nodes, _ = capture_ax_tree_with_truncation(
        target_rect,
        root_hwnd=root_hwnd,
        max_nodes=max_nodes,
        max_depth=max_depth,
        target_hwnd=target_hwnd,
        time_budget_sec=time_budget_sec,
    )
    return nodes


capture_ax_tree_macos = capture_ax_tree


def capture_same_pid_popup_nodes_macos(
    target_pid: int = 0,
    exclude_hwnd: int = 0,
    max_nodes: int = 80,
    time_budget_sec: float = 0.35,
    target_rect: Rect | None = None,
    *,
    pid: int | None = None,
) -> list[UiaNode]:
    """快速采集同一 PID 下已展开的菜单项（AXMenuBar/右键菜单）及新弹出窗口/Sheet/浮动面板节点。"""
    if pid is not None and not target_pid:
        target_pid = int(pid)
    if not isinstance(target_pid, int) or target_pid <= 0:
        return []
    try:
        aps = _app_services()
        if aps is None:
            return []
        create_app = getattr(aps, "AXUIElementCreateApplication", None)
        if not callable(create_app):
            return []

        budget = max(0.05, float(time_budget_sec))
        raw_items: list[dict[str, Any]] = []
        cancel_event = threading.Event()
        deadline = time.monotonic() + budget
        screen_rect = _get_virtual_screen_rect_safe()

        def _worker() -> None:
            try:
                app_elem = create_app(int(target_pid))
                if app_elem is None:
                    return
                popup_roots = _collect_open_popup_roots(
                    aps,
                    app_elem,
                    root_win_elem=None,
                    exclude_hwnd=int(exclude_hwnd or 0),
                    include_other_windows=True,
                    screen_rect=screen_rect,
                )
                seen_sigs: set[tuple[str, str, str, int, int, int, int]] = set()
                for p_elem, p_rect in popup_roots:
                    if cancel_event.is_set() or time.monotonic() >= deadline or len(raw_items) >= max_nodes * 2:
                        break
                    norm_rect = (
                        target_rect
                        if (target_rect is not None and target_rect.width > 0 and target_rect.height > 0)
                        else (screen_rect if screen_rect is not None else p_rect)
                    )
                    _walk_ax_tree(
                        aps=aps,
                        root_elem=p_elem,
                        target_rect=norm_rect,
                        max_nodes=max_nodes,
                        max_depth=8,
                        deadline=deadline,
                        cancel_event=cancel_event,
                        raw_items=raw_items,
                        clip_rect=None,
                        screen_rect=screen_rect,
                        seen_sigs=seen_sigs,
                    )
            except Exception:
                return

        t = threading.Thread(target=_worker, name="AGYUseMacOSPopupAxWorker", daemon=True)
        t.start()
        t.join(timeout=budget)
        if t.is_alive():
            cancel_event.set()
            return []

        return _finalize_ax_nodes(raw_items, max_nodes=max_nodes)
    except Exception:
        return []


def _find_ax_element_in_window(
    aps: Any,
    pid: int,
    hwnd: int | None,
    ref_node: UiaNode | None,
    phys_x: int | None = None,
    phys_y: int | None = None,
) -> Any | None:
    """在目标窗口 AX 树或屏幕坐标中定位匹配的 AXUIElement。"""
    if pid > 0:
        root_elem = _find_ax_window_for_pid(aps, pid, hwnd, None)
        if root_elem is not None:
            role_attr = _ax_const(aps, "kAXRoleAttribute", "AXRole")
            title_attr = _ax_const(aps, "kAXTitleAttribute", "AXTitle")
            id_attr = _ax_const(aps, "kAXIdentifierAttribute", "AXIdentifier")
            children_attr = _ax_const(aps, "kAXChildrenAttribute", "AXChildren")

            target_role = ref_node.role if ref_node else ""
            target_name = ref_node.name if ref_node else ""
            target_aid = ref_node.automation_id if ref_node else ""
            cx = (
                (ref_node.physical_rect.left + ref_node.physical_rect.right) // 2
                if ref_node is not None
                else phys_x
            )
            cy = (
                (ref_node.physical_rect.top + ref_node.physical_rect.bottom) // 2
                if ref_node is not None
                else phys_y
            )

            best_elem = None
            best_score = 0
            visited_ids: set[int] = set()
            visited_hashable: set[Any] = set()
            visited_keepalive: list[Any] = []
            queue_nodes: deque[tuple[Any, int]] = deque([(root_elem, 0)])
            visited = 0
            deadline = time.monotonic() + 1.0

            while queue_nodes and visited < 500 and time.monotonic() < deadline:
                elem, depth = queue_nodes.popleft()
                if _mark_ax_visited(elem, visited_ids, visited_hashable, visited_keepalive):
                    continue
                visited += 1
                try:
                    role = _map_ax_role(str(_ax_copy_attr(aps, elem, role_attr) or ""))
                    name = str(_ax_copy_attr(aps, elem, title_attr) or "").strip()
                    aid = str(_ax_copy_attr(aps, elem, id_attr) or "").strip()

                    score = 0
                    if target_role and role == target_role:
                        score += 20
                    if target_aid and aid == target_aid:
                        score += 100
                    if target_name and name == target_name:
                        score += 60

                    if cx is not None and cy is not None:
                        r = _get_ax_rect(aps, elem)
                        if r is not None:
                            if r.left <= cx < r.right and r.top <= cy < r.bottom:
                                score += 50
                            else:
                                ecx = (r.left + r.right) // 2
                                ecy = (r.top + r.bottom) // 2
                                if abs(ecx - cx) + abs(ecy - cy) <= 12:
                                    score += 40

                    if score > best_score:
                        best_score = score
                        best_elem = elem
                        if score >= 150 or (target_aid and score >= 120):
                            return best_elem

                    if depth < 10:
                        for ch in _ax_copy_attr(aps, elem, children_attr) or []:
                            queue_nodes.append((ch, depth + 1))
                except Exception:
                    continue

            if best_score >= 50 and best_elem is not None:
                return best_elem

    # 回退到系统级坐标命中
    sys_wide_fn = getattr(aps, "AXUIElementCreateSystemWide", None)
    at_pos_fn = getattr(aps, "AXUIElementCopyElementAtPosition", None)
    if callable(sys_wide_fn) and callable(at_pos_fn):
        px = (
            (ref_node.physical_rect.left + ref_node.physical_rect.right) // 2
            if ref_node is not None
            else phys_x
        )
        py = (
            (ref_node.physical_rect.top + ref_node.physical_rect.bottom) // 2
            if ref_node is not None
            else phys_y
        )
        if px is not None and py is not None:
            try:
                sys_elem = sys_wide_fn()
                res = at_pos_fn(sys_elem, float(px), float(py), None)
                if isinstance(res, tuple) and len(res) == 2:
                    err, hit = res
                    if err in (0, None) and hit is not None:
                        return hit
                elif res is not None:
                    return res
            except Exception:
                pass

    return None


def try_ax_set_value(
    text: str | int = "",
    ref_node: UiaNode | None = None,
    target_hwnd: int | str | None = None,
    clear_before_typing: bool = False,
) -> bool:
    """无焦点通过 AXUIElementSetAttributeValue 写入 kAXValueAttribute。

    同时兼容位置传参 ``(text, ref_node, target_hwnd, clear_before_typing)``
    与上层位置传参 ``(target_hwnd, ref_node, text, clear_before_typing)``；
    当 clear_before_typing=False 且当前输入框非空时禁止直接覆盖，返回 False。
    """
    if isinstance(text, int) and not isinstance(text, bool) and isinstance(target_hwnd, str):
        real_hwnd: int | None = int(text)
        real_text: str = target_hwnd
    else:
        if not isinstance(text, str):
            return False
        real_text = text
        real_hwnd = (
            int(target_hwnd)
            if isinstance(target_hwnd, int) and not isinstance(target_hwnd, bool)
            else None
        )

    if ref_node is not None and (ref_node.is_password or ref_node.readonly):
        return False
    if ref_node is not None and not clear_before_typing and ref_node.value:
        return False

    aps = _app_services()
    if aps is None:
        return False

    set_fn = getattr(aps, "AXUIElementSetAttributeValue", None)
    if not callable(set_fn):
        return False

    pid = 0
    if real_hwnd is not None and real_hwnd > 0:
        from agyuse import macos_quartz

        win = macos_quartz.get_window_info_macos(real_hwnd)
        if win is not None:
            pid = win.pid

    elem = _find_ax_element_in_window(aps, pid, real_hwnd, ref_node)
    if elem is None:
        return False

    role_attr = _ax_const(aps, "kAXRoleAttribute", "AXRole")
    if str(_ax_copy_attr(aps, elem, role_attr) or "") == "AXSecureTextField":
        return False

    val_attr = _ax_const(aps, "kAXValueAttribute", "AXValue")
    if not clear_before_typing:
        cur_val = _ax_copy_attr(aps, elem, val_attr)
        if cur_val is not None and str(cur_val) != "":
            return False

    try:
        err = set_fn(elem, val_attr, real_text)
        return err in (0, None, True)
    except Exception:
        return False


def background_click_ax(
    hwnd: int,
    ref_node: UiaNode | None,
    phys_x: int | None = None,
    phys_y: int | None = None,
) -> tuple[bool, str]:
    """优先在目标窗口 AX 树或坐标位置执行 kAXPressAction 无焦点点击。"""
    aps = _app_services()
    if aps is None:
        return False, "ax_unavailable"

    perform_fn = getattr(aps, "AXUIElementPerformAction", None)
    if not callable(perform_fn):
        return False, "ax_perform_unavailable"

    if (phys_x is None or phys_y is None) and ref_node is not None:
        pr = getattr(ref_node, "physical_rect", None)
        if pr is not None:
            if phys_x is None:
                phys_x = (pr.left + pr.right) // 2
            if phys_y is None:
                phys_y = (pr.top + pr.bottom) // 2

    pid = 0
    if hwnd > 0:
        from agyuse import macos_quartz

        win = macos_quartz.get_window_info_macos(hwnd)
        if win is not None:
            pid = win.pid

    elem = _find_ax_element_in_window(aps, pid, hwnd, ref_node, phys_x=phys_x, phys_y=phys_y)
    if elem is None:
        return False, "element_not_found"

    press_action = _ax_const(aps, "kAXPressAction", "AXPress")
    try:
        err = perform_fn(elem, press_action)
        if err in (0, None, True):
            return True, "ax_press"
        return False, f"ax_press_error:{err}"
    except Exception as exc:
        return False, f"ax_press_exception:{exc}"


def raise_ax_window(pid: int, hwnd: int, target_rect: Rect | None = None) -> bool:
    """通过 kAXRaiseAction 置顶目标窗口（若窗口已最小化则先取消最小化）。"""
    aps = _app_services()
    if aps is None or pid <= 0:
        return False
    perform_fn = getattr(aps, "AXUIElementPerformAction", None)
    if not callable(perform_fn):
        return False
    win_elem = _find_ax_window_for_pid(aps, pid, hwnd, target_rect)
    if win_elem is None:
        return False

    min_attr = _ax_const(aps, "kAXMinimizedAttribute", "AXMinimized")
    is_minimized = _ax_copy_attr(aps, win_elem, min_attr)
    if bool(is_minimized):
        set_fn = getattr(aps, "AXUIElementSetAttributeValue", None)
        if callable(set_fn):
            try:
                set_fn(win_elem, min_attr, False)
            except Exception:
                pass

    raise_action = _ax_const(aps, "kAXRaiseAction", "AXRaise")
    try:
        err = perform_fn(win_elem, raise_action)
        return err in (0, None, True)
    except Exception:
        return False
