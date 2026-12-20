"""活跃期 WinEvent 热感知 UIA 缓存与自适应画面稳态等待器。"""

from __future__ import annotations

import atexit
import copy
import ctypes
import sys
import threading
import time
import weakref
from collections.abc import Mapping
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from PIL import Image

from agyuse import win32_ctypes
from agyuse.dpi import Rect
from agyuse.uia import UiaNode

# WinEvent 关键脏事件常量
EVENT_SYSTEM_FOREGROUND = 0x0003
EVENT_SYSTEM_MENUPOPUPSTART = 0x0006
EVENT_SYSTEM_MENUPOPUPEND = 0x0007
EVENT_OBJECT_CREATE = 0x8000
EVENT_OBJECT_DESTROY = 0x8001
EVENT_OBJECT_SHOW = 0x8002
EVENT_OBJECT_HIDE = 0x8003
EVENT_OBJECT_FOCUS = 0x8005
EVENT_OBJECT_LOCATIONCHANGE = 0x800B
EVENT_OBJECT_NAMECHANGE = 0x800C
EVENT_OBJECT_VALUECHANGE = 0x800E

WINEVENT_OUTOFCONTEXT = 0x0000
WINEVENT_SKIPOWNPROCESS = 0x0002
WINEVENT_FLAGS = WINEVENT_OUTOFCONTEXT | WINEVENT_SKIPOWNPROCESS

TRACKED_WIN_EVENTS: frozenset[int] = frozenset(
    {
        EVENT_SYSTEM_FOREGROUND,
        EVENT_SYSTEM_MENUPOPUPSTART,
        EVENT_SYSTEM_MENUPOPUPEND,
        EVENT_OBJECT_CREATE,
        EVENT_OBJECT_DESTROY,
        EVENT_OBJECT_SHOW,
        EVENT_OBJECT_HIDE,
        EVENT_OBJECT_FOCUS,
        EVENT_OBJECT_LOCATIONCHANGE,
        EVENT_OBJECT_NAMECHANGE,
        EVENT_OBJECT_VALUECHANGE,
    }
)

_GA_ROOT = 2
_PM_REMOVE = 0x0001
_WM_QUIT = 0x0012
_QS_ALLINPUT = 0x04FF
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_WAIT_FAILED = 0xFFFFFFFF

_WINEVENTPROC = win32_ctypes.WINFUNCTYPE(
    None,
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.HWND,
    wintypes.LONG,
    wintypes.LONG,
    wintypes.DWORD,
    wintypes.DWORD,
)

_RESAMPLING_BILINEAR = getattr(getattr(Image, "Resampling", Image), "BILINEAR")


class _HookDriverProtocol(Protocol):
    """WinEvent 底层监听驱动协议，便于测试替身注入与跨平台安全隔离。"""

    def run_loop(
        self,
        *,
        on_event: Callable[[int, int, int], None],
        is_stopped: Callable[[], bool],
        get_lease_until: Callable[[], float],
        on_ready: Callable[[], None],
    ) -> None: ...

    def wake(self) -> None: ...


class _Win32EventHookDriver:
    """Windows 原生 SetWinEventHook + MsgWaitForMultipleObjects 轻量事件循环驱动。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._user32: Any | None = None
        self._kernel32: Any | None = None
        self._stop_event_handle: int = 0
        self._thread_id: int = 0
        self._prototypes_bound = False
        # ctypes 回调实例不可哈希，使用 dict[id, cb] 持有强引用
        self._active_callbacks: dict[int, Any] = {}

    def _ensure_dlls(self) -> tuple[Any, Any] | None:
        if sys.platform != "win32":
            return None
        with self._lock:
            if self._user32 is None:
                self._user32 = win32_ctypes.try_load_windll("user32")
            if self._kernel32 is None:
                self._kernel32 = win32_ctypes.try_load_windll("kernel32")
            if self._user32 is None or self._kernel32 is None:
                return None
            if not self._prototypes_bound:
                if not self._bind_prototypes(self._user32, self._kernel32):
                    return None
                self._prototypes_bound = True
            return self._user32, self._kernel32

    @staticmethod
    def _bind_fn(dll: Any, name: str, argtypes: list[Any], restype: Any) -> bool:
        try:
            fn = getattr(dll, name)
            fn.argtypes = argtypes
            fn.restype = restype
            return True
        except Exception:
            return False

    @classmethod
    def _bind_prototypes(cls, user32: Any, kernel32: Any) -> bool:
        """逐个显式绑定 64 位安全的 Win32 API 原型，任一关键函数失败即 fail-closed 返回 False。"""
        bindings = (
            (
                user32,
                "SetWinEventHook",
                [
                    wintypes.DWORD,
                    wintypes.DWORD,
                    wintypes.HMODULE,
                    _WINEVENTPROC,
                    wintypes.DWORD,
                    wintypes.DWORD,
                    wintypes.DWORD,
                ],
                wintypes.HANDLE,
            ),
            (user32, "UnhookWinEvent", [wintypes.HANDLE], wintypes.BOOL),
            (
                user32,
                "PeekMessageW",
                [
                    ctypes.POINTER(wintypes.MSG),
                    wintypes.HWND,
                    wintypes.UINT,
                    wintypes.UINT,
                    wintypes.UINT,
                ],
                wintypes.BOOL,
            ),
            (user32, "TranslateMessage", [ctypes.POINTER(wintypes.MSG)], wintypes.BOOL),
            (user32, "DispatchMessageW", [ctypes.POINTER(wintypes.MSG)], ctypes.c_ssize_t),
            (
                user32,
                "MsgWaitForMultipleObjects",
                [
                    wintypes.DWORD,
                    ctypes.POINTER(wintypes.HANDLE),
                    wintypes.BOOL,
                    wintypes.DWORD,
                    wintypes.DWORD,
                ],
                wintypes.DWORD,
            ),
            (
                user32,
                "PostThreadMessageW",
                [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM],
                wintypes.BOOL,
            ),
            (user32, "GetAncestor", [wintypes.HWND, wintypes.UINT], wintypes.HWND),
            (
                kernel32,
                "CreateEventW",
                [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR],
                wintypes.HANDLE,
            ),
            (kernel32, "SetEvent", [wintypes.HANDLE], wintypes.BOOL),
            (kernel32, "CloseHandle", [wintypes.HANDLE], wintypes.BOOL),
            (kernel32, "GetCurrentThreadId", [], wintypes.DWORD),
        )
        return all(cls._bind_fn(dll, name, argtypes, restype) for dll, name, argtypes, restype in bindings)

    def wake(self) -> None:
        # 持锁调用快速非阻塞 SetEvent/PostThreadMessageW，避免与 finally 中的 CloseHandle 产生句柄复用竞态
        with self._lock:
            user32 = self._user32
            kernel32 = self._kernel32
            stop_handle = self._stop_event_handle
            tid = self._thread_id
            if kernel32 is not None and stop_handle:
                try:
                    kernel32.SetEvent(wintypes.HANDLE(stop_handle))
                except Exception:
                    pass
            if user32 is not None and tid:
                try:
                    user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
                except Exception:
                    pass

    def run_loop(
        self,
        *,
        on_event: Callable[[int, int, int], None],
        is_stopped: Callable[[], bool],
        get_lease_until: Callable[[], float],
        on_ready: Callable[[], None],
    ) -> None:
        dlls = self._ensure_dlls()
        if dlls is None:
            on_ready()
            return
        user32, kernel32 = dlls

        stop_handle = 0
        try:
            stop_handle = int(kernel32.CreateEventW(None, True, False, None) or 0)
        except Exception:
            stop_handle = 0

        try:
            tid = int(kernel32.GetCurrentThreadId() or 0)
        except Exception:
            tid = 0

        with self._lock:
            self._stop_event_handle = stop_handle
            self._thread_id = tid

        # 保持回调强引用，防止在 Hook 存活期间被 GC 回收
        def _win_event_cb(
            _hook: Any,
            event: int,
            hwnd: int,
            _id_obj: int,
            _id_child: int,
            _id_thread: int,
            _time_ms: int,
        ) -> None:
            try:
                ev = int(event)
                if ev not in TRACKED_WIN_EVENTS:
                    return
                hwnd_int = int(hwnd) if hwnd else 0
                root_int = 0
                if hwnd_int:
                    try:
                        root_val = user32.GetAncestor(wintypes.HWND(hwnd_int), _GA_ROOT)
                        root_int = int(root_val) if root_val else 0
                    except Exception:
                        root_int = 0
                on_event(ev, hwnd_int, root_int)
            except Exception:
                return

        cb_ref = _WINEVENTPROC(_win_event_cb)
        cb_key = id(cb_ref)
        with self._lock:
            self._active_callbacks[cb_key] = cb_ref
        hooks: list[int] = []
        try:
            # 预先创建线程消息队列
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

            for ev_min, ev_max in (
                (EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_MENUPOPUPEND),
                (EVENT_OBJECT_CREATE, EVENT_OBJECT_VALUECHANGE),
            ):
                hook = user32.SetWinEventHook(
                    ev_min,
                    ev_max,
                    None,
                    cb_ref,
                    0,
                    0,
                    WINEVENT_FLAGS,
                )
                if hook:
                    hooks.append(int(hook))

            on_ready()
            if not hooks:
                return

            handles_arr = (wintypes.HANDLE * 1)(wintypes.HANDLE(stop_handle)) if stop_handle else None
            while not is_stopped():
                remaining_sec = get_lease_until() - time.monotonic()
                if remaining_sec <= 0.0:
                    break
                timeout_ms = max(1, min(5000, int(remaining_sec * 1000.0)))

                if handles_arr is not None:
                    wait_res = int(
                        user32.MsgWaitForMultipleObjects(
                            1,
                            handles_arr,
                            False,
                            timeout_ms,
                            _QS_ALLINPUT,
                        )
                    )
                else:
                    wait_res = int(
                        user32.MsgWaitForMultipleObjects(
                            0,
                            None,
                            False,
                            timeout_ms,
                            _QS_ALLINPUT,
                        )
                    )

                if wait_res == _WAIT_FAILED:
                    break
                if handles_arr is not None and wait_res == _WAIT_OBJECT_0:
                    break

                # 排空消息队列并分发 WinEvent 回调
                quit_received = False
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, _PM_REMOVE):
                    if msg.message == _WM_QUIT:
                        quit_received = True
                        break
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
                if quit_received:
                    break
        finally:
            for hook in hooks:
                try:
                    user32.UnhookWinEvent(wintypes.HANDLE(hook))
                except Exception:
                    pass
            with self._lock:
                self._stop_event_handle = 0
                self._thread_id = 0
                if stop_handle:
                    try:
                        kernel32.CloseHandle(wintypes.HANDLE(stop_handle))
                    except Exception:
                        pass
                # 仅在全部 Hook 卸载完成后释放回调强引用，杜绝悬挂指针
                self._active_callbacks.pop(cb_key, None)
            del cb_ref


class _MacOSWindowStateDriver:
    """macOS (Darwin) 轻量窗口栈与弹出层热感知脏检测驱动（租约期按 120ms 间隔采样，到期自动休眠）。"""

    def __init__(self, poll_interval_sec: float = 0.12) -> None:
        self._poll_interval_sec = max(0.01, float(poll_interval_sec))
        self._wake_event = threading.Event()

    @staticmethod
    def _get_quartz() -> Any | None:
        try:
            from agyuse import macos_quartz

            q = macos_quartz._quartz()
            if q is None or not callable(getattr(q, "CGWindowListCopyWindowInfo", None)):
                return None
            return q
        except Exception:
            return None

    def is_available(self) -> bool:
        """检查 Quartz 窗口信息采集接口是否可用。"""
        return self._get_quartz() is not None

    def wake(self) -> None:
        """立即唤醒阻塞中的采样循环以便退出。"""
        self._wake_event.set()

    def _snapshot_windows(
        self,
    ) -> tuple[tuple[int, int] | None, dict[int, tuple[int, int]]] | None:
        """读取可见顶层窗口轻量快照签名：返回 (最前窗口(pid, wid), {wid: (layer, 哈希)})。"""
        q = self._get_quartz()
        if q is None:
            return None

        try:
            from agyuse import macos_quartz

            copy_fn = getattr(q, "CGWindowListCopyWindowInfo", None)
            if not callable(copy_fn):
                return None
            opt_onscreen = getattr(q, "kCGWindowListOptionOnScreenOnly", 1)
            null_wid = getattr(q, "kCGNullWindowID", 0)
            raw_list = copy_fn(opt_onscreen, null_wid)
        except Exception:
            return None

        if raw_list is None:
            return None

        k_num = getattr(q, "kCGWindowNumber", "kCGWindowNumber")
        k_pid = getattr(q, "kCGWindowOwnerPID", "kCGWindowOwnerPID")
        k_name = getattr(q, "kCGWindowName", "kCGWindowName")
        k_bounds = getattr(q, "kCGWindowBounds", "kCGWindowBounds")
        k_layer = getattr(q, "kCGWindowLayer", "kCGWindowLayer")
        k_onscreen = getattr(q, "kCGWindowIsOnscreen", "kCGWindowIsOnscreen")

        try:
            fg_pid = macos_quartz._get_frontmost_pid()
        except Exception:
            fg_pid = 0

        win_sigs: dict[int, tuple[int, int]] = {}
        first_fg_layer0: tuple[int, int] | None = None
        first_fg_any: tuple[int, int] | None = None
        first_layer0: tuple[int, int] | None = None
        first_any: tuple[int, int] | None = None

        for entry in raw_list:
            if not isinstance(entry, Mapping):
                continue
            try:
                wid = int(entry.get(k_num, 0) or 0)
                pid = int(entry.get(k_pid, 0) or 0)
                if wid <= 0 or pid <= 0:
                    continue
                if not bool(entry.get(k_onscreen, True)):
                    continue
                layer = int(entry.get(k_layer, 0) or 0)
                bounds = macos_quartz._extract_rect_coords(entry.get(k_bounds))
                if bounds[2] <= 0 or bounds[3] <= 0:
                    continue
                name = str(entry.get(k_name, "") or "")
            except Exception:
                continue

            sig_hash = hash((bounds, layer, name))
            win_sigs[wid] = (layer, sig_hash)

            pair = (pid, wid)
            if first_any is None:
                first_any = pair
            if layer == 0 and first_layer0 is None:
                first_layer0 = pair
            if fg_pid > 0 and pid == fg_pid:
                if first_fg_any is None:
                    first_fg_any = pair
                if layer == 0 and first_fg_layer0 is None:
                    first_fg_layer0 = pair

        fg_pair = first_fg_layer0 or first_fg_any or first_layer0 or first_any
        return fg_pair, win_sigs

    def run_loop(
        self,
        *,
        on_event: Callable[[int, int, int], None],
        is_stopped: Callable[[], bool],
        get_lease_until: Callable[[], float],
        on_ready: Callable[[], None],
    ) -> None:
        self._wake_event.clear()
        baseline = self._snapshot_windows()
        if baseline is None:
            return
        prev_fg, prev_wins = baseline
        on_ready()

        while not is_stopped():
            remaining_sec = get_lease_until() - time.monotonic()
            if remaining_sec <= 0.0:
                break
            wait_sec = min(self._poll_interval_sec, remaining_sec)
            if self._wake_event.wait(timeout=wait_sec):
                break
            if is_stopped() or time.monotonic() >= get_lease_until():
                break

            cur = self._snapshot_windows()
            if cur is None:
                break
            cur_fg, cur_wins = cur

            if cur_fg != prev_fg:
                fg_wid = cur_fg[1] if cur_fg is not None else 0
                on_event(EVENT_SYSTEM_FOREGROUND, fg_wid, fg_wid)

            dirty_wids: list[int] = []
            for wid, sig in cur_wins.items():
                prev_sig = prev_wins.get(wid)
                if prev_sig is None or prev_sig != sig:
                    dirty_wids.append(wid)
            for wid in prev_wins:
                if wid not in cur_wins:
                    dirty_wids.append(wid)

            for wid in dirty_wids:
                on_event(EVENT_OBJECT_LOCATIONCHANGE, wid, wid)

            prev_fg, prev_wins = cur_fg, cur_wins


@dataclass
class _CacheEntry:
    """单条热感知 UIA 观测缓存记录。"""

    target_key: str
    hwnd: int | None
    target_rect: Rect
    nodes: list[UiaNode]
    truncated: bool
    created_mono: float
    dirty_generation: int
    foreground_generation: int
    hwnd_generation: int


def _clone_rect(rect: Rect) -> Rect:
    return Rect(
        left=int(rect.left),
        top=int(rect.top),
        right=int(rect.right),
        bottom=int(rect.bottom),
    )


def _clone_nodes(nodes: list[UiaNode]) -> list[UiaNode]:
    """返回节点列表的安全副本，隔离调用方对 bbox/center 列表的后续修改。"""
    cloned: list[UiaNode] = []
    for node in nodes:
        if isinstance(node, UiaNode):
            cloned.append(
                UiaNode(
                    ref_id=node.ref_id,
                    role=node.role,
                    name=node.name,
                    automation_id=node.automation_id,
                    bbox=list(node.bbox),
                    center=list(node.center),
                    physical_rect=_clone_rect(node.physical_rect),
                    enabled=node.enabled,
                    focused=node.focused,
                    readonly=node.readonly,
                    is_password=node.is_password,
                    value=node.value,
                )
            )
        else:
            cloned.append(copy.deepcopy(node))
    return cloned


def _atexit_close_cache(ref: weakref.ReferenceType[HotObservationCache]) -> None:
    inst = ref()
    if inst is not None:
        inst.close()


class HotObservationCache:
    """活跃期 WinEvent 事件驱动 UIA 热缓存，空闲超期后自动 Unhook 休眠实现 0% CPU。"""

    def __init__(
        self,
        *,
        enable_win_events: bool | None = None,
        max_entries: int = 64,
        hook_driver: _HookDriverProtocol | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _CacheEntry] = {}
        self._max_entries = max(1, int(max_entries))

        self._dirty_generation: int = 0
        self._foreground_generation: int = 0
        self._hwnd_generations: dict[int, int] = {}
        self._last_event_mono: float = 0.0
        # O4：线程安全热感知缓存性能遥测计数
        self._hits: int = 0
        self._misses: int = 0
        self._invalidations: int = 0

        self._lease_until: float = 0.0
        self._closed: bool = False
        self._stop_requested: bool = False
        self._listener_thread: threading.Thread | None = None
        self._listener_active: bool = False

        if enable_win_events is None:
            self._enable_win_events = sys.platform in ("win32", "darwin")
        else:
            self._enable_win_events = bool(enable_win_events)

        if hook_driver is not None:
            self._driver: _HookDriverProtocol | None = hook_driver
        elif self._enable_win_events and sys.platform == "win32":
            self._driver = _Win32EventHookDriver()
        elif self._enable_win_events and sys.platform == "darwin":
            macos_driver = _MacOSWindowStateDriver()
            self._driver = macos_driver if macos_driver.is_available() else None
        else:
            self._driver = None

        self._self_ref = weakref.ref(self)
        atexit.register(_atexit_close_cache, self._self_ref)

    @property
    def dirty_generation(self) -> int:
        with self._lock:
            return self._dirty_generation

    @property
    def foreground_generation(self) -> int:
        with self._lock:
            return self._foreground_generation

    @property
    def last_event_mono(self) -> float:
        with self._lock:
            return self._last_event_mono

    @property
    def is_listener_active(self) -> bool:
        with self._lock:
            t = self._listener_thread
            return self._listener_active and t is not None and t.is_alive()

    @property
    def lease_remaining_sec(self) -> float:
        with self._lock:
            return max(0.0, self._lease_until - time.monotonic())

    @property
    def hits(self) -> int:
        """返回热缓存命中总次数。"""
        with self._lock:
            return self._hits

    @property
    def misses(self) -> int:
        """返回热缓存未命中总次数。"""
        with self._lock:
            return self._misses

    @property
    def invalidations(self) -> int:
        """返回热缓存主动失效总次数。"""
        with self._lock:
            return self._invalidations

    @property
    def hit_rate(self) -> float:
        """返回热缓存命中率（0.0..1.0）。"""
        with self._lock:
            total = self._hits + self._misses
            return round(self._hits / total, 4) if total > 0 else 0.0

    def telemetry(self) -> dict[str, Any]:
        """返回热感知缓存的线程安全遥测统计快照。"""
        with self._lock:
            total = self._hits + self._misses
            rate = round(self._hits / total, 4) if total > 0 else 0.0
            return {
                "hits": self._hits,
                "misses": self._misses,
                "invalidations": self._invalidations,
                "hit_rate": rate,
                "entries": len(self._entries),
            }

    def get_hwnd_generation(self, hwnd: int) -> int:
        with self._lock:
            return self._hwnd_generations.get(int(hwnd), 0)

    def _prune_hwnd_generations_locked(self) -> None:
        if len(self._hwnd_generations) <= 512:
            return
        active_hwnds = {entry.hwnd for entry in self._entries.values() if entry.hwnd is not None}
        self._hwnd_generations = {
            k: v for k, v in self._hwnd_generations.items() if k in active_hwnds
        }

    def record_dirty_event(
        self,
        event: int,
        hwnd: int | None = None,
        *,
        root_hwnd: int | None = None,
    ) -> None:
        """记录一次 UI 脏事件，递增全局/前台/窗口局部代数并更新最后事件时间戳。"""
        now = time.monotonic()
        ev = int(event)
        hwnd_int = int(hwnd) if hwnd else 0
        root_int = int(root_hwnd) if root_hwnd else 0

        with self._lock:
            self._dirty_generation += 1
            self._last_event_mono = now
            if ev == EVENT_SYSTEM_FOREGROUND:
                self._foreground_generation += 1
            if hwnd_int:
                self._hwnd_generations[hwnd_int] = self._hwnd_generations.get(hwnd_int, 0) + 1
            if root_int and root_int != hwnd_int:
                self._hwnd_generations[root_int] = self._hwnd_generations.get(root_int, 0) + 1
            self._prune_hwnd_generations_locked()

    def touch_lease(self, lease_sec: float = 30.0) -> None:
        """刷新活跃租约期，并在支持 WinEvent 的平台上按需启动后台监听线程。"""
        duration = max(0.0, float(lease_sec))
        if duration <= 0.0:
            return

        ready_event: threading.Event | None = None
        with self._lock:
            if self._closed:
                return
            self._lease_until = max(self._lease_until, time.monotonic() + duration)
            if not self._enable_win_events or self._driver is None:
                return
            if self._listener_thread is not None and self._listener_thread.is_alive():
                return
            self._stop_requested = False
            self._listener_active = True
            ready_event = threading.Event()
            thread = threading.Thread(
                target=self._run_listener,
                args=(ready_event,),
                name="AGYUseHotStateWinEvent",
                daemon=True,
            )
            self._listener_thread = thread
            thread.start()

        if ready_event is not None:
            ready_event.wait(timeout=1.0)

    def _run_listener(self, ready_event: threading.Event) -> None:
        driver = self._driver
        if driver is None:
            with self._lock:
                self._listener_active = False
            ready_event.set()
            return

        def _on_event(ev: int, hwnd: int, root_hwnd: int) -> None:
            self.record_dirty_event(ev, hwnd, root_hwnd=root_hwnd)

        def _is_stopped() -> bool:
            with self._lock:
                return self._closed or self._stop_requested

        def _get_lease_until() -> float:
            with self._lock:
                return self._lease_until

        try:
            driver.run_loop(
                on_event=_on_event,
                is_stopped=_is_stopped,
                get_lease_until=_get_lease_until,
                on_ready=ready_event.set,
            )
        except Exception:
            ready_event.set()
        finally:
            with self._lock:
                self._listener_active = False
                if self._listener_thread is threading.current_thread():
                    self._listener_thread = None
            ready_event.set()

    def put(
        self,
        target_key: str,
        *,
        hwnd: int | None,
        target_rect: Rect,
        nodes: list[UiaNode],
        truncated: bool = False,
    ) -> None:
        """写入一条 UIA 观测缓存，绑定当前的全局/前台/窗口代数快照。"""
        now = time.monotonic()
        norm_hwnd = int(hwnd) if hwnd is not None else None
        rect_copy = _clone_rect(target_rect)
        nodes_copy = _clone_nodes(nodes)

        with self._lock:
            hwnd_gen = self._hwnd_generations.get(norm_hwnd, 0) if norm_hwnd is not None else 0
            entry = _CacheEntry(
                target_key=str(target_key),
                hwnd=norm_hwnd,
                target_rect=rect_copy,
                nodes=nodes_copy,
                truncated=bool(truncated),
                created_mono=now,
                dirty_generation=self._dirty_generation,
                foreground_generation=self._foreground_generation,
                hwnd_generation=hwnd_gen,
            )
            if entry.target_key in self._entries:
                del self._entries[entry.target_key]
            elif len(self._entries) >= self._max_entries:
                oldest_key = next(iter(self._entries))
                del self._entries[oldest_key]
            self._entries[entry.target_key] = entry

    def get_if_fresh(
        self,
        target_key: str,
        *,
        hwnd: int | None,
        target_rect: Rect,
        max_age_sec: float = 2.0,
    ) -> tuple[list[UiaNode], bool] | None:
        """若缓存未过期、矩形一致且自写入以来未发生前台切换或关联脏事件，则返回安全副本。"""
        if max_age_sec <= 0.0:
            with self._lock:
                self._misses += 1
            return None
        now = time.monotonic()
        norm_hwnd = int(hwnd) if hwnd is not None else None
        rect_norm = _clone_rect(target_rect)

        with self._lock:
            entry = self._entries.get(str(target_key))
            if entry is None:
                self._misses += 1
                return None
            if (now - entry.created_mono) > float(max_age_sec):
                del self._entries[entry.target_key]
                self._misses += 1
                return None
            if entry.hwnd != norm_hwnd or entry.target_rect != rect_norm:
                self._misses += 1
                return None
            if self._foreground_generation != entry.foreground_generation:
                self._misses += 1
                return None
            if norm_hwnd is not None:
                if self._hwnd_generations.get(norm_hwnd, 0) != entry.hwnd_generation:
                    self._misses += 1
                    return None
            else:
                if self._dirty_generation != entry.dirty_generation:
                    self._misses += 1
                    return None
            self._hits += 1
            nodes_snapshot = entry.nodes
            truncated = entry.truncated

        return _clone_nodes(nodes_snapshot), truncated

    def invalidate(self, hwnd: int | None = None) -> None:
        """主动失效指定 hwnd 或全部缓存（通常在执行器点击/输入后立即调用）。"""
        norm_hwnd = int(hwnd) if hwnd is not None else None
        with self._lock:
            self._invalidations += 1
            self._dirty_generation += 1
            if norm_hwnd is None:
                self._entries.clear()
                self._prune_hwnd_generations_locked()
                return
            self._hwnd_generations[norm_hwnd] = self._hwnd_generations.get(norm_hwnd, 0) + 1
            stale_keys = [
                k for k, v in self._entries.items() if v.hwnd == norm_hwnd or v.hwnd is None
            ]
            for key in stale_keys:
                del self._entries[key]
            self._prune_hwnd_generations_locked()

    def close(self) -> None:
        """安全停止 WinEvent 后台监听线程并释放缓存资源（幂等）。"""
        with self._lock:
            self._closed = True
            self._stop_requested = True
            self._entries.clear()
            thread = self._listener_thread
            driver = self._driver

        if driver is not None:
            try:
                driver.wake()
            except Exception:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        with self._lock:
            self._listener_active = False
            if self._listener_thread is not None and not self._listener_thread.is_alive():
                self._listener_thread = None


def compute_frame_luma_grid(
    img: Image.Image,
    grid_size: tuple[int, int] = (32, 18),
) -> list[float]:
    """将截图快速缩放到灰度网格并提取亮度均值序列（0.0..255.0）。"""
    width, height = int(grid_size[0]), int(grid_size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"grid_size 必须为正整数二元组，收到: {grid_size}")
    gray = img.convert("L")
    resized: Image.Image | None = None
    try:
        resized = gray.resize((width, height), resample=_RESAMPLING_BILINEAR)
        return [float(px) for px in resized.tobytes()]
    finally:
        if resized is not None and resized is not gray:
            resized.close()
        if gray is not img:
            gray.close()


def mean_grid_diff(g1: list[float], g2: list[float]) -> float:
    """计算两帧亮度网格的平均绝对亮度差（0.0..255.0）。"""
    if len(g1) != len(g2):
        raise ValueError(f"亮度网格长度不一致: {len(g1)} != {len(g2)}")
    if not g1:
        return 0.0
    total = sum(abs(a - b) for a, b in zip(g1, g2))
    return total / len(g1)


def _check_failsafe_state(failsafe: Any | None) -> str | None:
    if failsafe is None:
        return None
    is_tripped = getattr(failsafe, "is_tripped", None)
    if callable(is_tripped) and is_tripped():
        return "tripped"
    check_yield = getattr(failsafe, "check_human_yield", None)
    if callable(check_yield) and check_yield():
        return "yielded"
    is_soft = getattr(failsafe, "is_soft_interrupted", None)
    if callable(is_soft) and is_soft():
        return "soft_interrupted"
    return None


def _sleep_with_failsafe(duration_sec: float, failsafe: Any | None) -> str | None:
    """优先委托 FailsafeMonitor.sleep_with_interrupts 进行可中断休眠。"""
    pre_state = _check_failsafe_state(failsafe)
    if pre_state is not None:
        return pre_state
    if duration_sec <= 0.0:
        return None

    sleep_fn = getattr(failsafe, "sleep_with_interrupts", None) if failsafe is not None else None
    if callable(sleep_fn):
        state = str(sleep_fn(duration_sec))
        if state != "ok":
            return state
        return None

    time.sleep(duration_sec)
    return _check_failsafe_state(failsafe)


def _extract_probe_signature(sample: Image.Image | str | None) -> tuple[str, Any] | None:
    if sample is None:
        return None
    if isinstance(sample, str):
        return ("str", sample)
    if isinstance(sample, Image.Image):
        return ("img", compute_frame_luma_grid(sample))
    return ("str", str(sample))


def wait_for_ui_settle(
    *,
    probe_fn: Callable[[], Image.Image | str | None],
    failsafe: Any | None = None,
    min_wait_ms: int = 35,
    max_wait_ms: int = 380,
    poll_interval_ms: int = 65,
    stable_streak: int = 2,
    luma_threshold: float = 1.8,
) -> dict[str, Any]:
    """自适应等待 UI 过渡动画或骨架屏稳定落地，支持图形帧差分与状态签名双重判稳。"""
    min_ms = max(0, int(min_wait_ms))
    max_ms = max(min_ms, int(max_wait_ms))
    poll_ms = max(1, int(poll_interval_ms))
    req_streak = max(1, int(stable_streak))
    threshold = max(0.0, float(luma_threshold))

    start_mono = time.monotonic()
    deadline_mono = start_mono + (max_ms / 1000.0)
    polls = 0

    def _result(settled: bool, interrupted: str | None) -> dict[str, Any]:
        return {
            "settled": settled,
            "interrupted": interrupted,
            "elapsed_ms": round((time.monotonic() - start_mono) * 1000.0, 2),
            "polls": polls,
        }

    # 1. 最小前置等待（允许应用刚接收输入后开始触发 UI 渲染）
    interrupted = _sleep_with_failsafe(min_ms / 1000.0, failsafe)
    if interrupted is not None:
        return _result(False, interrupted)

    prev_sig: tuple[str, Any] | None = None
    streak = 0

    while True:
        interrupted = _check_failsafe_state(failsafe)
        if interrupted is not None:
            return _result(False, interrupted)

        sample = probe_fn()
        polls += 1
        cur_sig = _extract_probe_signature(sample)

        if cur_sig is None:
            prev_sig = None
            streak = 0
        elif prev_sig is None or prev_sig[0] != cur_sig[0]:
            prev_sig = cur_sig
            streak = 0
        else:
            if cur_sig[0] == "img":
                is_same = mean_grid_diff(prev_sig[1], cur_sig[1]) <= threshold
            else:
                is_same = prev_sig[1] == cur_sig[1]

            if is_same:
                streak += 1
                if streak >= req_streak:
                    return _result(True, None)
            else:
                streak = 0
            prev_sig = cur_sig

        remaining_sec = deadline_mono - time.monotonic()
        if remaining_sec <= 0.0:
            return _result(False, None)

        sleep_sec = min(poll_ms / 1000.0, remaining_sec)
        interrupted = _sleep_with_failsafe(sleep_sec, failsafe)
        if interrupted is not None:
            return _result(False, interrupted)
