"""Windows UIA 控件树采集、剪枝排序、密码脱敏与 ValuePattern 注入模块。"""

from __future__ import annotations

import concurrent.futures
import contextlib
import ctypes
import fnmatch
import importlib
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

# Chromium / Electron / WebView2 惰性无障碍树唤醒常量与缓存
WM_GETOBJECT = 0x003D
OBJID_CLIENT = -4
OBJID_CLIENT_DWORD = 0xFFFFFFFC
SMTO_ABORTIFHUNG = 0x0002
_CHROMIUM_WAKE_TTL_SEC = 60.0
_CHROMIUM_WAKE_WAIT_SEC = 0.075
_FRAME_AUTOMATION_IDS: frozenset[str] = frozenset(
    {"minimize", "maximize", "restore", "close", "system", "minimize-restore"}
)
_WOKEN_CHROMIUM_HWNDS: dict[int, float] = {}
_WOKEN_CHROMIUM_LOCK = threading.Lock()

_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_WNDENUMPROC = _WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


_IID_IACCESSIBLE = _GUID(
    0x618736E0,
    0x3C3D,
    0x11CF,
    (ctypes.c_ubyte * 8)(0x81, 0x0C, 0x00, 0xAA, 0x00, 0x38, 0x9B, 0x71),
)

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
        client_cls = getattr(auto, "_AutomationClient", None)
        if client_cls is None:
            client_cls = getattr(getattr(auto, "uiautomation", None), "_AutomationClient", None)
        client = getattr(client_cls, "instance", None)
        inst = client() if callable(client) else None
        uia = getattr(inst, "IUIAutomation", None)
        if uia is None:
            return False

        target = uia
        if not hasattr(target, "ConnectionTimeout") and not hasattr(target, "TransactionTimeout"):
            qi = getattr(uia, "QueryInterface", None)
            if not callable(qi):
                return False
            target = None
            candidates: list[Any] = []
            for mod in (
                auto,
                getattr(auto, "uiautomation", None),
                getattr(auto, "UIAutomationClient", None),
            ):
                iface = getattr(mod, "IUIAutomation2", None)
                if iface is not None:
                    candidates.append(iface)
            try:
                import comtypes  # type: ignore[import-not-found]
                import comtypes.gen.UIAutomationClient as uac  # type: ignore[import-not-found]

                iface = getattr(uac, "IUIAutomation2", None)
                if iface is not None:
                    candidates.append(iface)
            except Exception:
                pass
            try:
                import comtypes  # type: ignore[import-not-found]

                candidates.append(comtypes.GUID("{34723AFF-0C9D-49D0-9896-7AB52DF8CD8A}"))
            except Exception:
                pass

            for cand in candidates:
                try:
                    queried = qi(cand)
                    if queried is not None:
                        target = queried
                        break
                except Exception:
                    continue
            if target is None:
                return False

        updated = False
        if hasattr(target, "ConnectionTimeout"):
            target.ConnectionTimeout = int(connection_ms)
            updated = True
        if hasattr(target, "TransactionTimeout"):
            target.TransactionTimeout = int(transaction_ms)
            updated = True
        return updated
    except Exception:
        return False

try:
    _user32 = ctypes.windll.user32
    _user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetAncestor.restype = wintypes.HWND
except Exception:  # pragma: no cover
    _user32 = None


def _configure_chromium_win32_prototypes(user32: Any, oleacc: Any) -> None:
    """为 Chromium 唤醒涉及的 Win32 API 绑定 64 位安全 ctypes 签名。"""
    if user32 is not None and getattr(user32, "_agyuse_wake_configured", False) is not True:
        for attr, argtypes, restype in (
            ("GetClassNameW", [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int], ctypes.c_int),
            ("EnumChildWindows", [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM], wintypes.BOOL),
            (
                "SendMessageTimeoutW",
                [
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.WPARAM,
                    wintypes.LPARAM,
                    wintypes.UINT,
                    wintypes.UINT,
                    ctypes.POINTER(ctypes.c_size_t),
                ],
                wintypes.LPARAM,
            ),
            ("GetForegroundWindow", [], wintypes.HWND),
        ):
            try:
                fn = getattr(user32, attr, None)
                if fn is not None:
                    fn.argtypes = argtypes
                    fn.restype = restype
            except Exception:
                pass
        try:
            user32._agyuse_wake_configured = True
        except Exception:
            pass

    if oleacc is not None and getattr(oleacc, "_agyuse_wake_configured", False) is not True:
        try:
            fn = getattr(oleacc, "AccessibleObjectFromWindow", None)
            if fn is not None:
                fn.argtypes = [
                    wintypes.HWND,
                    wintypes.DWORD,
                    ctypes.POINTER(_GUID),
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                fn.restype = ctypes.c_long
            oleacc._agyuse_wake_configured = True
        except Exception:
            pass


def _get_win32_wake_libs() -> tuple[Any | None, Any | None]:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return None, None
    user32 = getattr(windll, "user32", None)
    try:
        oleacc = getattr(windll, "oleacc", None)
    except Exception:
        oleacc = None
    _configure_chromium_win32_prototypes(user32, oleacc)
    return user32, oleacc


def _get_class_name_win32(user32: Any, hwnd: int) -> str:
    try:
        buf = ctypes.create_unicode_buffer(256)
        length = user32.GetClassNameW(hwnd, buf, 256)
        if isinstance(length, int) and length > 0:
            return buf.value[:length]
        if isinstance(length, str):
            return length
    except Exception:
        pass
    return ""


def _release_com_ptr(ptr: ctypes.c_void_p) -> None:
    """安全释放通过 oleacc 获取的原始 COM IUnknown/IAccessible 接口引用（64 位防空解引用）。"""
    if ptr is None or not ptr.value:
        return
    try:
        vtbl_ptr = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
        if not bool(vtbl_ptr):
            return
        vtbl = vtbl_ptr.contents
        if not bool(vtbl):
            return
        release_addr = vtbl[2]
        if not release_addr:
            return
        release_fn = _WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(release_addr)
        release_fn(ptr)
    except Exception:
        pass
    finally:
        # 清空指针值避免悬垂指针重复 Release
        ptr.value = None


def _is_chromium_recently_woken(hwnd: int, ttl_sec: float = _CHROMIUM_WAKE_TTL_SEC) -> bool:
    now = time.monotonic()
    with _WOKEN_CHROMIUM_LOCK:
        ts = _WOKEN_CHROMIUM_HWNDS.get(hwnd)
        if ts is None:
            return False
        if (now - ts) < ttl_sec:
            return True
        _WOKEN_CHROMIUM_HWNDS.pop(hwnd, None)
        return False


def _mark_chromium_woken(hwnd: int) -> None:
    with _WOKEN_CHROMIUM_LOCK:
        _WOKEN_CHROMIUM_HWNDS[int(hwnd)] = time.monotonic()


def _get_foreground_hwnd_win32() -> int:
    user32, _ = _get_win32_wake_libs()
    if user32 is None:
        return 0
    try:
        fg = user32.GetForegroundWindow()
        return int(fg) if isinstance(fg, int) and fg > 0 else 0
    except Exception:
        return 0


def _needs_chromium_wake(raw_items: list[dict]) -> bool:
    """判断首次遍历得到的非外框交互节点是否极少（如缺少 Document 且非外框节点数 <= 5）。"""
    if any(item.get("role") == "Document" for item in raw_items):
        return False
    non_frame_count = sum(
        1
        for item in raw_items
        if (item.get("automation_id") or "").strip().lower() not in _FRAME_AUTOMATION_IDS
    )
    return non_frame_count <= 5


def wake_chromium_accessibility(hwnd: int, max_total_ms: int = 180) -> bool:
    """向 Chromium/Electron/WebView2 窗口发送 WM_GETOBJECT 并请求 IAccessible 以唤醒惰性 UIA 树。"""
    if sys.platform != "win32" or not isinstance(hwnd, int) or hwnd <= 0:
        return False
    user32, oleacc = _get_win32_wake_libs()
    if user32 is None:
        return False

    deadline = time.monotonic() + max(0.01, float(max_total_ms) / 1000.0)
    top_cls = _get_class_name_win32(user32, hwnd).strip().lower()
    is_chromium = top_cls.startswith("chrome_widgetwin_") or top_cls == "chrome_renderwidgethosthwnd"
    child_targets: list[int] = []

    def _enum_cb(child_hwnd: int, _lparam: int) -> bool:
        try:
            if time.monotonic() >= deadline:
                return False
            if not child_hwnd:
                return True
            cid = int(child_hwnd)
            if cid <= 0:
                return True
            c_cls = _get_class_name_win32(user32, cid).strip().lower()
            if c_cls == "chrome_renderwidgethosthwnd" or c_cls.startswith("chrome_widgetwin_"):
                if cid not in child_targets:
                    child_targets.append(cid)
                if len(child_targets) >= 16:
                    return False
        except Exception:
            pass
        return True

    try:
        cb = _WNDENUMPROC(_enum_cb)
        user32.EnumChildWindows(hwnd, cb, 0)
    except Exception:
        pass

    if child_targets:
        is_chromium = True
    if not is_chromium:
        return False

    targets: list[int] = [hwnd]
    for cid in child_targets:
        if cid not in targets:
            targets.append(cid)

    woke = False
    for target in targets:
        remaining_ms = int((deadline - time.monotonic()) * 1000.0)
        if remaining_ms <= 0:
            break
        try:
            res = ctypes.c_size_t(0)
            sent = user32.SendMessageTimeoutW(
                target,
                WM_GETOBJECT,
                0,
                OBJID_CLIENT,
                SMTO_ABORTIFHUNG,
                min(60, max(1, remaining_ms)),
                ctypes.byref(res),
            )
            if sent:
                woke = True
        except Exception:
            pass

        if time.monotonic() >= deadline:
            break

        if oleacc is not None:
            try:
                p_acc = ctypes.c_void_p()
                hr = oleacc.AccessibleObjectFromWindow(
                    target,
                    OBJID_CLIENT_DWORD,
                    ctypes.byref(_IID_IACCESSIBLE),
                    ctypes.byref(p_acc),
                )
                if hr == 0:
                    woke = True
                    if p_acc.value and hasattr(ctypes, "WinDLL") and isinstance(oleacc, ctypes.WinDLL):
                        _release_com_ptr(p_acc)
            except Exception:
                pass

    if woke:
        _mark_chromium_woken(hwnd)
    return woke


class _UiaStaWorker:
    """专用单线程 STA Worker，复用 COM 初始化并配合 Future 实现强超时保护与卡死自愈。"""

    def __init__(self, max_workers_inflight: int = 4) -> None:
        self._lock = threading.Lock()
        self._max_workers_inflight = max(1, int(max_workers_inflight))
        self._queue: queue.Queue[
            tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], concurrent.futures.Future]
        ] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._gen: int = 0
        self._abandoned_threads: list[threading.Thread] = []
        self._fut_gens: dict[int, int] = {}

    def _prune_abandoned_locked(self) -> None:
        self._abandoned_threads = [t for t in self._abandoned_threads if t.is_alive()]

    def _ensure_started_locked(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        task_queue = self._queue
        worker_gen = self._gen
        t = threading.Thread(
            target=self._run,
            args=(task_queue, worker_gen),
            name=f"AGYUseUiaStaWorker-{worker_gen}",
            daemon=True,
        )
        self._thread = t
        t.start()

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            self._ensure_started_locked()

    def _run(
        self,
        task_queue: queue.Queue[
            tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], concurrent.futures.Future]
        ],
        worker_gen: int,
    ) -> None:
        init_ctx = (
            auto.UIAutomationInitializerInThread()
            if auto is not None and hasattr(auto, "UIAutomationInitializerInThread")
            else contextlib.nullcontext()
        )
        with init_ctx:
            if auto is not None:
                _configure_uia2_timeouts()
            while True:
                with self._lock:
                    if worker_gen != self._gen:
                        break
                try:
                    fn, args, kwargs, fut = task_queue.get(timeout=0.2)
                except queue.Empty:
                    continue
                with self._lock:
                    self._fut_gens.pop(id(fut), None)
                    stale = worker_gen != self._gen
                if stale:
                    # 世代已切换，将尚未执行的任务放回新队列由替代线程消费
                    if not fut.done():
                        with self._lock:
                            self._fut_gens[id(fut)] = self._gen
                            self._queue.put((fn, args, kwargs, fut))
                            self._ensure_started_locked()
                    break
                if fut.set_running_or_notify_cancel():
                    try:
                        res = fn(*args, **kwargs)
                    except Exception as exc:
                        fut.set_exception(exc)
                    else:
                        fut.set_result(res)

    def on_timeout(self, fut: concurrent.futures.Future | None = None) -> bool:
        """当 STA 任务超时卡死时废弃当前阻塞线程，迁移排队任务并拉起替代 STA 线程。"""
        with self._lock:
            if fut is not None:
                fut_gen = self._fut_gens.pop(id(fut), None)
                if fut_gen is not None and fut_gen != self._gen:
                    return False

            self._prune_abandoned_locked()
            cur_thread = self._thread
            if cur_thread is not None and cur_thread.is_alive():
                if len(self._abandoned_threads) >= self._max_workers_inflight:
                    return False
                self._abandoned_threads.append(cur_thread)

            old_queue = self._queue
            new_queue: queue.Queue[
                tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], concurrent.futures.Future]
            ] = queue.Queue()
            self._gen += 1
            new_gen = self._gen
            self._thread = None
            self._queue = new_queue

            migrated = 0
            while True:
                try:
                    item = old_queue.get_nowait()
                except queue.Empty:
                    break
                _fn, _args, _kwargs, pending_fut = item
                if pending_fut is fut or pending_fut.done():
                    self._fut_gens.pop(id(pending_fut), None)
                    continue
                self._fut_gens[id(pending_fut)] = new_gen
                new_queue.put(item)
                migrated += 1

            if migrated > 0:
                self._ensure_started_locked()
            return True

    def submit(
        self, fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> concurrent.futures.Future:
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            self._ensure_started_locked()
            self._fut_gens[id(fut)] = self._gen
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
        _UIA_WORKER.on_timeout(fut)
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
    items_lock: threading.Lock | None = None,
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
        if items_lock is not None:
            with items_lock:
                raw_count = len(raw_items)
        else:
            raw_count = len(raw_items)
        if (
            cancel_event.is_set()
            or visited >= hard_visit_limit
            or raw_count >= max_nodes * 2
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
                item_dict = {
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
                if items_lock is not None:
                    with items_lock:
                        raw_items.append(item_dict)
                else:
                    raw_items.append(item_dict)

            if depth < max_depth:
                for ch in ctrl.GetChildren():
                    queue_nodes.append((ch, depth + 1))
        except Exception:
            continue

    return truncated


def _resolve_macos_ax() -> Any:
    """动态解析 agyuse.macos_ax，同时兼容 setattr(agyuse, ...) 与 setitem(sys.modules, ...) 测试替身。"""
    import agyuse as _pkg

    attr_mod = getattr(_pkg, "macos_ax", None)
    sys_mod = sys.modules.get("agyuse.macos_ax")
    if attr_mod is not None and getattr(attr_mod, "__file__", None) is None:
        return attr_mod
    if sys_mod is not None and getattr(sys_mod, "__file__", None) is None:
        return sys_mod
    if sys_mod is not None:
        return sys_mod
    if attr_mod is not None:
        return attr_mod
    return importlib.import_module("agyuse.macos_ax")


def _normalize_darwin_ax_result(res: Any, max_nodes: int) -> tuple[list[UiaNode], bool]:
    """统一将 macOS AX 返回的 list 或 (nodes, truncated) 兼容转换为二元组。"""
    if isinstance(res, tuple) and len(res) == 2:
        return list(res[0]), bool(res[1])
    if isinstance(res, list):
        return res, len(res) >= max_nodes
    return list(res) if res else [], False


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
            macos_ax = _resolve_macos_ax()

            ax_fn = getattr(macos_ax, "capture_ax_tree", None)
            ax_trunc_fn = getattr(macos_ax, "capture_ax_tree_with_truncation", None)
            mod_name = getattr(macos_ax, "__name__", None)
            ax_patched = (
                callable(ax_fn)
                and mod_name is not None
                and getattr(ax_fn, "__module__", None) != mod_name
            )
            if callable(ax_trunc_fn) and not ax_patched:
                res = ax_trunc_fn(
                    target_rect=target_rect,
                    target_hwnd=target_hwnd,
                    max_nodes=max_nodes,
                    max_depth=max_depth,
                    time_budget_sec=time_budget_sec,
                )
                return _normalize_darwin_ax_result(res, max_nodes)
            if callable(ax_fn):
                res = ax_fn(
                    target_rect=target_rect,
                    target_hwnd=target_hwnd,
                    max_nodes=max_nodes,
                    max_depth=max_depth,
                    time_budget_sec=time_budget_sec,
                )
                return _normalize_darwin_ax_result(res, max_nodes)
            return [], False
        except ImportError:
            return [], False
    if sys.platform != "win32" or auto is None:
        return [], False
    enable_dpi_awareness()
    budget = max(0.2, float(time_budget_sec))
    deadline = time.monotonic() + budget
    raw_items: list[dict] = []
    items_lock = threading.Lock()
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
        items_lock,
    )
    timed_out = False
    failed = False
    try:
        truncated = bool(fut.result(timeout=budget + 0.15))
    except concurrent.futures.TimeoutError:
        cancel_event.set()
        fut.cancel()
        _UIA_WORKER.on_timeout(fut)
        truncated = True
        timed_out = True
    except Exception:
        cancel_event.set()
        truncated = False
        failed = True

    with items_lock:
        active_items = list(raw_items)
    active_lock = items_lock

    wake_hwnd = int(target_hwnd) if target_hwnd else _get_foreground_hwnd_win32()
    if (
        not timed_out
        and not failed
        and wake_hwnd > 0
        and _needs_chromium_wake(active_items)
        and not _is_chromium_recently_woken(wake_hwnd)
        and (deadline - time.monotonic()) > 0.10
    ):
        if wake_chromium_accessibility(wake_hwnd):
            if not _is_chromium_recently_woken(wake_hwnd):
                _mark_chromium_woken(wake_hwnd)
            wait_sec = min(_CHROMIUM_WAKE_WAIT_SEC, max(0.0, deadline - time.monotonic() - 0.04))
            if wait_sec > 0.0:
                time.sleep(wait_sec)
            if (deadline - time.monotonic()) > 0.03:
                retry_items: list[dict] = []
                retry_lock = threading.Lock()
                retry_cancel = threading.Event()
                retry_fut = _UIA_WORKER.submit(
                    _walk_uia_tree_in_sta,
                    target_hwnd,
                    target_rect,
                    max_nodes,
                    max_depth,
                    deadline,
                    retry_cancel,
                    retry_items,
                    retry_lock,
                )
                try:
                    retry_truncated = bool(
                        retry_fut.result(timeout=max(0.05, deadline - time.monotonic() + 0.10))
                    )
                    with retry_lock:
                        retry_snapshot = list(retry_items)
                    if len(retry_snapshot) > len(active_items) or (
                        retry_snapshot and any(item.get("role") == "Document" for item in retry_snapshot)
                    ):
                        active_items = retry_snapshot
                        active_lock = retry_lock
                        truncated = retry_truncated
                except concurrent.futures.TimeoutError:
                    retry_cancel.set()
                    retry_fut.cancel()
                    _UIA_WORKER.on_timeout(retry_fut)
                    with retry_lock:
                        retry_snapshot = list(retry_items)
                    if len(retry_snapshot) > len(active_items):
                        active_items = retry_snapshot
                        active_lock = retry_lock
                        truncated = True
                except Exception:
                    retry_cancel.set()

    if active_lock is items_lock and not timed_out:
        with items_lock:
            final_copy = list(raw_items)
    else:
        final_copy = list(active_items)
    return _finalize_raw_items(final_copy, max_nodes=max_nodes, truncated=truncated)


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
            macos_ax = _resolve_macos_ax()

            return bool(
                macos_ax.try_ax_set_value(
                    text=text,
                    ref_node=ref_node,
                    target_hwnd=int(target_hwnd or 0),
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
    items_lock: threading.Lock | None = None,
) -> None:
    root = auto.GetRootControl()
    if root is None:
        return
    try:
        top_children = root.GetChildren()
    except Exception:
        return

    for child in top_children:
        if items_lock is not None:
            with items_lock:
                raw_count = len(raw_items)
        else:
            raw_count = len(raw_items)
        if cancel_event.is_set() or time.monotonic() >= deadline or raw_count >= max_nodes:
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
                    items_lock,
                )
        except Exception:
            continue


def capture_same_pid_popup_nodes(
    pid: int,
    exclude_hwnd: int = 0,
    max_nodes: int = 80,
    time_budget_sec: float = 0.45,
) -> list[UiaNode]:
    """快速采集同一进程新弹出的顶层菜单/对话框窗口（如 Win32 #32768 菜单或 macOS 弹出菜单）的 UIA/AX 节点。"""
    if sys.platform == "darwin":
        try:
            macos_ax = _resolve_macos_ax()

            if hasattr(macos_ax, "capture_same_pid_popup_nodes_macos"):
                return macos_ax.capture_same_pid_popup_nodes_macos(
                    int(pid),
                    exclude_hwnd=exclude_hwnd,
                    max_nodes=max_nodes,
                    time_budget_sec=time_budget_sec,
                )
        except ImportError:
            return []
        return []
    if sys.platform != "win32" or auto is None or pid <= 0:
        return []
    enable_dpi_awareness()
    budget = max(0.15, float(time_budget_sec))
    deadline = time.monotonic() + budget
    raw_items: list[dict] = []
    items_lock = threading.Lock()
    cancel_event = threading.Event()
    fut = _UIA_WORKER.submit(
        _walk_same_pid_popups_in_sta,
        int(pid),
        int(exclude_hwnd or 0),
        max_nodes,
        deadline,
        cancel_event,
        raw_items,
        items_lock,
    )
    try:
        fut.result(timeout=budget + 0.15)
    except concurrent.futures.TimeoutError:
        cancel_event.set()
        fut.cancel()
        _UIA_WORKER.on_timeout(fut)
    except Exception:
        cancel_event.set()
    with items_lock:
        items_copy = list(raw_items)
    nodes, _ = _finalize_raw_items(items_copy, max_nodes=max_nodes, truncated=False)
    return nodes
