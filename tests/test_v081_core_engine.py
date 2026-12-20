"""AGYUse v0.8.1 阶段一核心感知、UIA/AX、后台操控、输入安全、OCR 与多屏坐标修复单元测试。"""

from __future__ import annotations

import base64
import concurrent.futures
import ctypes
import io
import json
import sys
import threading
import time
import types
from typing import Any

import pytest
from PIL import Image

from agyuse import background_win32, dpi, hot_state, input_win32, ocr, uia
from agyuse.dpi import MonitorInfo, Rect
from agyuse.uia import UiaNode


def _make_node(
    ref_id: str,
    *,
    role: str = "Button",
    name: str = "OK",
    rect: Rect | None = None,
) -> UiaNode:
    r = rect or Rect(10, 20, 110, 60)
    return UiaNode(
        ref_id=ref_id,
        role=role,
        name=name,
        automation_id="",
        bbox=[10.0, 20.0, 110.0, 60.0],
        center=[60.0, 40.0],
        physical_rect=r,
        enabled=True,
        focused=False,
        readonly=False,
        is_password=False,
        value="",
    )


# ---------------------------------------------------------------------------
# 1. uia.py 修复测试
# ---------------------------------------------------------------------------


def test_uia_darwin_capture_and_monkeypatch_compat(monkeypatch: pytest.MonkeyPatch) -> None:
    nodes = [_make_node("e1", name="保存")]

    fake_mod_trunc = types.SimpleNamespace(
        capture_ax_tree=lambda **kwargs: nodes,
        capture_ax_tree_with_truncation=lambda **kwargs: (nodes, True),
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "agyuse.macos_ax", fake_mod_trunc)

    res_nodes, truncated = uia.capture_uia_tree(None, Rect(0, 0, 1000, 800), max_nodes=10)
    assert res_nodes == nodes
    assert truncated is True

    # 测试 monkeypatch 了真实模块风格下的 capture_ax_tree（仅返回 list 时自动包装为二元组）
    fake_mod_real = types.ModuleType("agyuse.macos_ax")

    def _orig_capture_ax_tree(**kwargs: Any) -> list[UiaNode]:
        return []

    def _orig_capture_ax_tree_with_truncation(**kwargs: Any) -> tuple[list[UiaNode], bool]:
        return [], False

    _orig_capture_ax_tree.__module__ = "agyuse.macos_ax"
    _orig_capture_ax_tree_with_truncation.__module__ = "agyuse.macos_ax"
    fake_mod_real.capture_ax_tree = _orig_capture_ax_tree  # type: ignore[attr-defined]
    fake_mod_real.capture_ax_tree_with_truncation = _orig_capture_ax_tree_with_truncation  # type: ignore[attr-defined]

    def _patched_capture_ax_tree(**kwargs: Any) -> list[UiaNode]:
        return nodes

    monkeypatch.setitem(sys.modules, "agyuse.macos_ax", fake_mod_real)
    monkeypatch.setattr(fake_mod_real, "capture_ax_tree", _patched_capture_ax_tree)

    res_nodes2, truncated2 = uia.capture_uia_tree(None, Rect(0, 0, 1000, 800), max_nodes=1)
    assert res_nodes2 == nodes
    assert truncated2 is True

    # 若被 patch 的函数直接返回 tuple，也直接兼容返回
    monkeypatch.setattr(fake_mod_real, "capture_ax_tree", lambda **kwargs: (nodes, False))
    res_nodes3, truncated3 = uia.capture_uia_tree(None, Rect(0, 0, 1000, 800), max_nodes=1)
    assert res_nodes3 == nodes
    assert truncated3 is False


def test_uia_darwin_try_set_value_and_popup_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, Any] = {}

    def _fake_try_ax_set_value(
        *,
        text: str,
        ref_node: UiaNode,
        target_hwnd: int = 0,
        clear_before_typing: bool = False,
    ) -> bool:
        recorded["set_value"] = (text, ref_node.ref_id, target_hwnd, clear_before_typing)
        return True

    def _fake_popup(
        target_pid: int,
        exclude_hwnd: int = 0,
        max_nodes: int = 80,
        time_budget_sec: float = 0.45,
    ) -> list[UiaNode]:
        recorded["popup"] = (target_pid, exclude_hwnd, max_nodes, time_budget_sec)
        return [_make_node("e1", name="Menu")]

    fake_mod = types.SimpleNamespace(
        try_ax_set_value=_fake_try_ax_set_value,
        capture_same_pid_popup_nodes_macos=_fake_popup,
    )
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "agyuse.macos_ax", fake_mod)

    edit_node = _make_node("e2", role="Edit", name="Input")
    ok = uia.try_uia_set_value(123, edit_node, "hello", clear_before_typing=True)
    assert ok is True
    assert recorded["set_value"] == ("hello", "e2", 123, True)

    popups = uia.capture_same_pid_popup_nodes(456, exclude_hwnd=789, max_nodes=25, time_budget_sec=0.3)
    assert len(popups) == 1
    assert recorded["popup"] == (456, 789, 25, 0.3)


def test_configure_uia2_timeouts_via_submodule_and_query_interface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeUia2:
        ConnectionTimeout = 0
        TransactionTimeout = 0

    fake_uia2 = _FakeUia2()

    class _FakeUia1:
        def QueryInterface(self, iface: Any) -> Any:
            return fake_uia2

    fake_client_cls = types.SimpleNamespace(
        instance=lambda: types.SimpleNamespace(IUIAutomation=_FakeUia1())
    )
    fake_auto = types.SimpleNamespace(
        uiautomation=types.SimpleNamespace(_AutomationClient=fake_client_cls),
        IUIAutomation2=object(),
    )
    monkeypatch.setattr(uia, "auto", fake_auto)

    assert uia._configure_uia2_timeouts(connection_ms=900, transaction_ms=2500) is True
    assert fake_uia2.ConnectionTimeout == 900
    assert fake_uia2.TransactionTimeout == 2500


def test_uia_sta_worker_recovers_from_hung_task_and_caps_inflight() -> None:
    worker = uia._UiaStaWorker(max_workers_inflight=4)
    release_hung = threading.Event()
    entered_hung = threading.Event()

    def _hung_task() -> str:
        entered_hung.set()
        release_hung.wait(timeout=3.0)
        return "late"

    fut1 = worker.submit(_hung_task)
    assert entered_hung.wait(timeout=1.0)
    fut_queued = worker.submit(lambda: "migrated_ok")

    with pytest.raises(concurrent.futures.TimeoutError):
        fut1.result(timeout=0.05)

    assert worker.on_timeout(fut1) is True
    # 被迁移的任务和后续新任务都应在替代 STA 线程上毫秒级完成
    assert fut_queued.result(timeout=1.0) == "migrated_ok"
    fut_next = worker.submit(lambda: "fresh_ok")
    assert fut_next.result(timeout=1.0) == "fresh_ok"

    # 验证 max_workers_inflight=4 上限保护：第 1 个已在残留中，继续塞 3 个共 4 个后第 5 次 on_timeout 被拒
    for _ in range(3):
        ev = threading.Event()
        f = worker.submit(lambda e=ev: (e.set(), release_hung.wait(timeout=3.0)))
        assert ev.wait(timeout=1.0)
        assert worker.on_timeout(f) is True

    ev_cap = threading.Event()
    f_cap = worker.submit(lambda: (ev_cap.set(), release_hung.wait(timeout=3.0)))
    assert ev_cap.wait(timeout=1.0)
    assert worker.on_timeout(f_cap) is False

    release_hung.set()


def test_wake_chromium_accessibility_respects_budget_and_single_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = {"send": 0, "mark": 0}

    class _FakeUser32:
        def GetClassNameW(self, hwnd: int, buf: Any, size: int) -> int:
            buf.value = "Chrome_WidgetWin_1"
            return len("Chrome_WidgetWin_1")

        def EnumChildWindows(self, hwnd: int, cb: Any, lparam: int) -> int:
            for cid in range(100, 110):
                if not cb(cid, lparam):
                    break
            return 1

        def SendMessageTimeoutW(self, *args: Any) -> int:
            calls["send"] += 1
            time.sleep(0.03)
            return 1

        def GetForegroundWindow(self) -> int:
            return 1001

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(uia, "_get_win32_wake_libs", lambda: (_FakeUser32(), None))
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})

    orig_mark = uia._mark_chromium_woken

    def _spy_mark(hwnd: int) -> None:
        calls["mark"] += 1
        orig_mark(hwnd)

    monkeypatch.setattr(uia, "_mark_chromium_woken", _spy_mark)

    ok = uia.wake_chromium_accessibility(1001, max_total_ms=45)
    assert ok is True
    assert calls["send"] <= 3
    assert calls["mark"] == 1

    # capture_uia_tree 触发唤醒时不应重复调用 _mark_chromium_woken
    calls["mark"] = 0
    monkeypatch.setattr(uia, "_WOKEN_CHROMIUM_HWNDS", {})
    monkeypatch.setattr(uia, "auto", object())
    monkeypatch.setattr(uia, "enable_dpi_awareness", lambda: "ok")

    class _DummyWorker:
        def __init__(self) -> None:
            self.n = 0

        def submit(self, fn: Any, *args: Any, **kwargs: Any) -> concurrent.futures.Future:
            self.n += 1
            fut: concurrent.futures.Future = concurrent.futures.Future()
            raw_items = args[6]
            items_lock = args[7]
            with items_lock:
                if self.n == 1:
                    raw_items.append(
                        {
                            "priority": 0,
                            "role": "Button",
                            "name": "Min",
                            "automation_id": "minimize",
                            "bbox": [0.0, 0.0, 10.0, 10.0],
                            "center": [5.0, 5.0],
                            "physical_rect": Rect(0, 0, 10, 10),
                            "enabled": True,
                            "focused": False,
                            "readonly": False,
                            "is_password": False,
                            "value": "",
                        }
                    )
                else:
                    raw_items.append(
                        {
                            "priority": 0,
                            "role": "Document",
                            "name": "Page",
                            "automation_id": "",
                            "bbox": [0.0, 0.0, 100.0, 100.0],
                            "center": [50.0, 50.0],
                            "physical_rect": Rect(0, 0, 100, 100),
                            "enabled": True,
                            "focused": True,
                            "readonly": False,
                            "is_password": False,
                            "value": "",
                        }
                    )
            fut.set_result(False)
            return fut

        def on_timeout(self, fut: Any = None) -> bool:
            return True

    monkeypatch.setattr(uia, "_UIA_WORKER", _DummyWorker())
    nodes, _trunc = uia.capture_uia_tree(1001, Rect(0, 0, 800, 600), time_budget_sec=1.0)
    assert any(n.role == "Document" for n in nodes)
    assert calls["mark"] == 1


# ---------------------------------------------------------------------------
# 2. background_win32.py 修复测试
# ---------------------------------------------------------------------------


def test_background_hung_window_skips_focus_and_printwindow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = {"show": 0, "attach": 0, "setpos": 0, "print": 0}

    class _FakeUser32:
        def IsWindow(self, hwnd: int) -> int:
            return 1

        def IsHungAppWindow(self, hwnd: int) -> int:
            return 1 if hwnd == 9001 else 0

        def IsWindowVisible(self, hwnd: int) -> int:
            return 1

        def IsIconic(self, hwnd: int) -> int:
            return 0

        def GetForegroundWindow(self) -> int:
            return 9001

        def ShowWindow(self, *args: Any) -> int:
            called["show"] += 1
            return 1

        def AllowSetForegroundWindow(self, *args: Any) -> int:
            return 1

        def SetForegroundWindow(self, *args: Any) -> int:
            return 0

        def GetWindowThreadProcessId(self, hwnd: int, pid: Any) -> int:
            return 100 if hwnd == 9001 else 200

        def AttachThreadInput(self, *args: Any) -> int:
            called["attach"] += 1
            return 1

        def SetWindowPos(self, *args: Any) -> int:
            called["setpos"] += 1
            return 1

        def PrintWindow(self, *args: Any) -> int:
            called["print"] += 1
            return 1

    fake_kernel32 = types.SimpleNamespace(GetCurrentThreadId=lambda: 999)
    fake_windll = types.SimpleNamespace(
        user32=_FakeUser32(),
        gdi32=types.SimpleNamespace(),
        kernel32=fake_kernel32,
    )
    monkeypatch.setattr(ctypes, "windll", fake_windll, raising=False)
    monkeypatch.setattr(background_win32, "enable_dpi_awareness", lambda: "ok")

    # 目标窗口挂起 -> 直接拒绝 focus 与 capture_window_image
    assert background_win32.focus_window_smooth(9001) is False
    assert background_win32.capture_window_image(9001) is None
    assert called == {"show": 0, "attach": 0, "setpos": 0, "print": 0}

    # 目标窗口正常，但前台窗口 9001 挂起 -> 绝不调用 AttachThreadInput / SetWindowPos
    assert background_win32.focus_window_smooth(9002) is False
    assert called["attach"] == 0
    assert called["setpos"] == 0


def test_background_scroll_postmessage_sends_screen_coords_and_blocks_modern(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    posted: list[tuple[int, int, int, int]] = []

    class _FakeUser32:
        def __init__(self, cls_map: dict[int, str]) -> None:
            self.cls_map = cls_map

        def IsWindow(self, hwnd: int) -> int:
            return 1

        def IsHungAppWindow(self, hwnd: int) -> int:
            return 0

        def GetClassNameW(self, hwnd: int, buf: Any, size: int) -> int:
            name = self.cls_map.get(hwnd, "Notepad")
            buf.value = name
            return len(name)

        def ScreenToClient(self, hwnd: int, pt_ptr: Any) -> int:
            return 1

        def ChildWindowFromPointEx(self, hwnd: int, pt: Any, flags: int) -> int:
            return 222 if hwnd == 111 else hwnd

        def PostMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            posted.append((hwnd, msg, wparam, lparam))
            return 1

    fake_u32 = _FakeUser32({111: "Notepad", 222: "Edit"})
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=fake_u32), raising=False)
    monkeypatch.setattr(background_win32, "enable_dpi_awareness", lambda: "ok")

    ok = background_win32.background_scroll_postmessage(111, -100, 250, dy=-2, dx=1)
    assert ok is True
    assert len(posted) == 2

    expected_lparam = ((250 & 0xFFFF) << 16) | (-100 & 0xFFFF)
    assert posted[0] == (222, 0x020A, ((-240) & 0xFFFF) << 16, expected_lparam)
    assert posted[1] == (222, 0x020E, (120 & 0xFFFF) << 16, expected_lparam)

    # 现代屏蔽类窗口禁止 PostMessage
    fake_u32.cls_map[333] = "Chrome_WidgetWin_1"
    assert background_win32.background_scroll_postmessage(333, 50, 50, dy=1) is False


# ---------------------------------------------------------------------------
# 3. input_win32.py 修复测试
# ---------------------------------------------------------------------------


def test_input_clipboard_protects_non_text_data(monkeypatch: pytest.MonkeyPatch) -> None:
    called = {"unicode": 0, "clear": 0, "set": 0}

    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: True)
    monkeypatch.setattr(
        input_win32,
        "send_unicode_text",
        lambda text, failsafe=None: called.__setitem__("unicode", called["unicode"] + 1),
    )
    monkeypatch.setattr(
        input_win32,
        "_clear_clipboard",
        lambda: called.__setitem__("clear", called["clear"] + 1) or True,
    )
    monkeypatch.setattr(
        input_win32,
        "_set_clipboard_text",
        lambda text: called.__setitem__("set", called["set"] + 1) or True,
    )

    # method="paste" 在剪贴板含图片/文件时自动降级走 unicode，不销毁非文本剪贴板
    used = input_win32.type_text("hello", method="paste")
    assert used == "unicode"
    assert called == {"unicode": 1, "clear": 0, "set": 0}

    # 直接调用 paste_text_with_restore 时拒绝覆盖并抛出异常
    with pytest.raises(RuntimeError):
        input_win32.paste_text_with_restore("hello")
    assert called["clear"] == 0
    assert called["set"] == 0


def test_send_unicode_text_preserves_surrogate_pair_and_stops_on_failsafe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batches: list[list[int]] = []

    def _fake_send_inputs(events: list[Any]) -> int:
        batches.append([int(ev.ki.wScan) for ev in events])
        return len(events)

    monkeypatch.setattr(input_win32, "_send_inputs", _fake_send_inputs)
    monkeypatch.setattr(time, "sleep", lambda _s: None)

    # 127 个 'a'（254 个事件）+ 1 个 '😀'（代理对 0xD83D, 0xDE00，4 个事件）+ 'b'（2 个事件）
    # 第 128 个 UTF-16 code unit 是 0xD83D (High Surrogate)，批次必须扩到 258 包含 0xDE00
    payload = ("a" * 127) + "😀b"
    input_win32.send_unicode_text(payload)
    assert len(batches) == 2
    assert len(batches[0]) == 258
    assert batches[0][-4:] == [0xD83D, 0xD83D, 0xDE00, 0xDE00]
    assert batches[1] == [ord("b"), ord("b")]

    # 测试 failsafe 急停在第 1 批后中断后续批次
    batches.clear()

    class _TripAfterOneBatch:
        def __init__(self) -> None:
            self.tripped = False

        def is_tripped(self) -> bool:
            return self.tripped

        def sleep_unless_tripped(self, _sec: float) -> bool:
            return not self.tripped

    fs = _TripAfterOneBatch()

    def _trip_send(events: list[Any]) -> int:
        batches.append([int(ev.ki.wScan) for ev in events])
        fs.tripped = True
        return len(events)

    monkeypatch.setattr(input_win32, "_send_inputs", _trip_send)
    with pytest.raises(RuntimeError, match="Failsafe"):
        input_win32.send_unicode_text("a" * 200, failsafe=fs)
    assert len(batches) == 1


# ---------------------------------------------------------------------------
# 4. ocr.py 修复测试
# ---------------------------------------------------------------------------


def test_ocr_worker_scales_4k_image_and_restores_coords(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = ocr._PersistentWinRtOcrWorker()
    captured_sizes: list[tuple[int, int]] = []

    class _FakePipeProc:
        def __init__(self) -> None:
            self._q: io.StringIO = io.StringIO()
            self._alive = True
            self.stdin = self
            self.stdout = self
            self._resp_event = threading.Event()
            self._resp_line = ""

        def write(self, data: str) -> int:
            req = json.loads(data.strip())
            png_bytes = base64.b64decode(req["png_b64"])
            with Image.open(io.BytesIO(png_bytes)) as dec:
                captured_sizes.append(dec.size)
            # 在缩放坐标下返回 (110, 62, 220, 31)
            self._resp_line = (
                json.dumps(
                    {
                        "id": req["id"],
                        "ok": True,
                        "items": [{"text": "4K按钮", "x": 110.0, "y": 62.0, "w": 220.0, "h": 31.0}],
                    }
                )
                + "\n"
            )
            self._resp_event.set()
            return len(data)

        def flush(self) -> None:
            pass

        def readline(self) -> str:
            if not self._alive:
                return ""
            self._resp_event.wait(timeout=2.0)
            self._resp_event.clear()
            line = self._resp_line
            self._resp_line = ""
            return line

        def poll(self) -> int | None:
            return None if self._alive else 0

        def kill(self) -> None:
            self._alive = False
            self._resp_event.set()

        def wait(self, timeout: float = 0.5) -> int:
            return 0

        def close(self) -> None:
            self._alive = False
            self._resp_event.set()

    fake_proc = _FakePipeProc()
    monkeypatch.setattr(ocr.subprocess, "Popen", lambda *a, **kw: fake_proc)

    big_img = Image.new("RGB", (3840, 2160), (255, 255, 255))
    try:
        items = worker.recognize(big_img, timeout_sec=1.5)
    finally:
        big_img.close()
        worker.shutdown(permanent=True)

    assert len(captured_sizes) == 1
    sw, sh = captured_sizes[0]
    assert max(sw, sh) == 2200
    assert len(items) == 1
    sx = 3840.0 / sw
    sy = 2160.0 / sh
    assert items[0]["x"] == pytest.approx(round(110.0 * sx, 2), abs=0.02)
    assert items[0]["y"] == pytest.approx(round(62.0 * sy, 2), abs=0.02)
    assert items[0]["w"] == pytest.approx(round(220.0 * sx, 2), abs=0.02)
    assert items[0]["h"] == pytest.approx(round(31.0 * sy, 2), abs=0.02)


def test_ocr_worker_stdin_block_times_out_and_kills_proc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = ocr._PersistentWinRtOcrWorker()
    killed = {"flag": False}

    class _BlockedStdinProc:
        def __init__(self) -> None:
            self.unblock = threading.Event()
            self.alive = True
            self.stdin = self
            self.stdout = io.StringIO("")

        def write(self, data: str) -> int:
            self.unblock.wait(timeout=3.0)
            return len(data)

        def flush(self) -> None:
            pass

        def poll(self) -> int | None:
            return None if self.alive else 0

        def kill(self) -> None:
            killed["flag"] = True
            self.alive = False
            self.unblock.set()

        def wait(self, timeout: float = 0.5) -> int:
            return 0

        def close(self) -> None:
            self.unblock.set()

    proc = _BlockedStdinProc()
    monkeypatch.setattr(ocr.subprocess, "Popen", lambda *a, **kw: proc)

    img = Image.new("RGB", (100, 40), (0, 0, 0))
    t0 = time.monotonic()
    items = worker.recognize(img, timeout_sec=0.12)
    elapsed = time.monotonic() - t0
    img.close()
    worker.shutdown(permanent=True)

    assert items == []
    assert killed["flag"] is True
    assert elapsed < 0.8


def test_ocr_sanitize_kv_password_and_merge_max_nodes() -> None:
    assert ocr._sanitize_ocr_text("••••••") == ""
    assert ocr._sanitize_ocr_text("密码: ••••••") == "密码: [REDACTED_PASSWORD]"
    assert ocr._sanitize_ocr_text("Password: ******") == "Password: [REDACTED_PASSWORD]"
    assert ocr._sanitize_ocr_text("普通标签") == "普通标签"

    uia_nodes = [_make_node("e1", name="A"), _make_node("e2", name="B", rect=Rect(10, 80, 110, 120))]
    ocr_nodes = [_make_node("o1", role="Text", name="C", rect=Rect(200, 200, 300, 230))]
    merged = ocr.merge_uia_and_ocr_nodes(uia_nodes, ocr_nodes, max_nodes=3)
    assert [n.ref_id for n in merged] == ["e1", "e2", "e3"]

    truncated = ocr.merge_uia_and_ocr_nodes(uia_nodes, ocr_nodes, max_nodes=2)
    assert [n.ref_id for n in truncated] == ["e1", "e2"]


# ---------------------------------------------------------------------------
# 5. hot_state.py 修复测试
# ---------------------------------------------------------------------------


def test_hot_cache_prunes_hwnd_generations_and_closes_temp_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = hot_state.HotObservationCache(enable_win_events=False)
    cache.record_dirty_event(hot_state.EVENT_OBJECT_VALUECHANGE, 101)
    cache.put("k1", hwnd=101, target_rect=Rect(0, 0, 100, 100), nodes=[_make_node("e1")])
    for h in range(1000, 1600):
        cache.record_dirty_event(hot_state.EVENT_OBJECT_VALUECHANGE, h)

    assert len(cache._hwnd_generations) <= 512
    assert 101 in cache._hwnd_generations
    cache.close()

    # 验证 compute_frame_luma_grid 与 wait_for_ui_settle 释放临时 convert/resize 图像
    closed_imgs: list[str] = []

    class _TrackedImg:
        def __init__(self, real: Image.Image, tag: str) -> None:
            self._real = real
            self._tag = tag

        def convert(self, mode: str) -> _TrackedImg:
            return _TrackedImg(self._real.convert(mode), "converted")

        def resize(self, size: tuple[int, int], resample: Any = None) -> _TrackedImg:
            return _TrackedImg(self._real.resize(size, resample=resample), "resized")

        def tobytes(self) -> bytes:
            return self._real.tobytes()

        def close(self) -> None:
            closed_imgs.append(self._tag)
            self._real.close()

    base_real = Image.new("RGB", (64, 64), (120, 120, 120))
    tracked = _TrackedImg(base_real, "input")
    grid = hot_state.compute_frame_luma_grid(tracked)  # type: ignore[arg-type]
    assert len(grid) == 32 * 18
    assert "converted" in closed_imgs
    assert "resized" in closed_imgs
    assert "input" not in closed_imgs
    base_real.close()


# ---------------------------------------------------------------------------
# 6. dpi.py 增强测试
# ---------------------------------------------------------------------------


def test_clamp_point_to_monitors() -> None:
    mons = [
        MonitorInfo(0, "M1", True, Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1040), 96, 96),
        MonitorInfo(1, "M2", False, Rect(1920, 200, 3200, 1000), Rect(1920, 200, 3200, 1000), 96, 96),
    ]

    # 命中显示器内部原样返回
    assert dpi.clamp_point_to_monitors(500, 500, mons) == (500, 500)
    assert dpi.clamp_point_to_monitors(2500, 500, mons) == (2500, 500)

    # 落入右屏上方死区 -> 吸附到最近右屏顶边 y=200
    assert dpi.clamp_point_to_monitors(2500, 50, mons) == (2500, 200)

    # 落入右屏下方死区 -> 吸附到最近右屏底边 y=999
    assert dpi.clamp_point_to_monitors(2500, 1070, mons) == (2500, 999)

    # 落入左屏左上负坐标外部 -> 吸附到 (0, 0)
    assert dpi.clamp_point_to_monitors(-100, -50, mons) == (0, 0)

    # 空列表原样返回
    assert dpi.clamp_point_to_monitors(123, 456, []) == (123, 456)


def test_uia_raw_items_concurrent_snapshot_and_paste_failsafe_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. 验证 capture_uia_tree 超时后在锁保护下安全拷贝 raw_items，不发生并发遍历异常
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(uia, "auto", object())
    monkeypatch.setattr(uia, "enable_dpi_awareness", lambda: "ok")
    stop_writer = threading.Event()

    class _ConcurrentWorker:
        def submit(self, fn: Any, *args: Any, **kwargs: Any) -> concurrent.futures.Future:
            raw_items = args[6]
            items_lock = args[7]

            def _bg_append() -> None:
                idx = 0
                while not stop_writer.is_set() and idx < 200:
                    with items_lock:
                        raw_items.append(
                            {
                                "priority": 0,
                                "role": "Button",
                                "name": f"Btn{idx}",
                                "automation_id": "",
                                "bbox": [0.0, 0.0, 10.0, 10.0],
                                "center": [5.0, 5.0],
                                "physical_rect": Rect(0, 0, 10, 10),
                                "enabled": True,
                                "focused": False,
                                "readonly": False,
                                "is_password": False,
                                "value": "",
                            }
                        )
                    idx += 1
                    time.sleep(0.001)

            threading.Thread(target=_bg_append, daemon=True).start()
            fut: concurrent.futures.Future = concurrent.futures.Future()
            return fut

        def on_timeout(self, fut: Any = None) -> bool:
            return True

    monkeypatch.setattr(uia, "_UIA_WORKER", _ConcurrentWorker())
    nodes, truncated = uia.capture_uia_tree(100, Rect(0, 0, 800, 600), time_budget_sec=0.05)
    stop_writer.set()
    assert truncated is True
    assert isinstance(nodes, list)

    # 2. 验证 paste_text_with_restore 将 failsafe 透传给 send_hotkey
    seen_fs: list[Any] = []
    clip_state = {"val": "orig"}
    monkeypatch.setattr(input_win32, "_clipboard_has_non_text_data", lambda: False)
    monkeypatch.setattr(input_win32, "_get_clipboard_text", lambda: clip_state["val"])
    monkeypatch.setattr(
        input_win32, "_set_clipboard_text", lambda t: clip_state.__setitem__("val", t) or True
    )
    monkeypatch.setattr(input_win32, "release_all_inputs", lambda: None)
    monkeypatch.setattr(
        input_win32,
        "send_hotkey",
        lambda _keys, failsafe=None: seen_fs.append(failsafe),
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        types.SimpleNamespace(user32=types.SimpleNamespace(GetClipboardSequenceNumber=lambda: 7)),
        raising=False,
    )

    class _DummyFailsafe:
        def is_tripped(self) -> bool:
            return False

        def sleep_unless_tripped(self, _sec: float) -> bool:
            return True

    fs = _DummyFailsafe()
    assert input_win32.paste_text_with_restore("abc", failsafe=fs) is True  # type: ignore[arg-type]
    assert seen_fs == [fs]

    # 3. 验证 wait_for_ui_settle 内部通过 compute_frame_luma_grid 释放临时转换/缩放图像
    closed_tags: list[str] = []

    class _SettleTrackedImg:
        def __init__(self, real: Image.Image, tag: str) -> None:
            self._real = real
            self._tag = tag

        def convert(self, mode: str) -> _SettleTrackedImg:
            return _SettleTrackedImg(self._real.convert(mode), "converted")

        def resize(self, size: tuple[int, int], resample: Any = None) -> _SettleTrackedImg:
            return _SettleTrackedImg(self._real.resize(size, resample=resample), "resized")

        def tobytes(self) -> bytes:
            return self._real.tobytes()

        def close(self) -> None:
            closed_tags.append(self._tag)
            self._real.close()

    base_img = Image.new("RGB", (64, 64), (50, 50, 50))
    tracked_sample = _SettleTrackedImg(base_img, "sample")
    monkeypatch.setattr(hot_state, "Image", types.SimpleNamespace(Image=_SettleTrackedImg))
    res = hot_state.wait_for_ui_settle(
        probe_fn=lambda: tracked_sample,  # type: ignore[arg-type,return-value]
        min_wait_ms=0,
        max_wait_ms=100,
        poll_interval_ms=1,
        stable_streak=2,
    )
    assert res["settled"] is True
    assert closed_tags.count("converted") == 3
    assert closed_tags.count("resized") == 3
    assert "sample" not in closed_tags
    base_img.close()
