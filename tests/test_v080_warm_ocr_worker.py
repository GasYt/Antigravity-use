"""v0.8.0 Windows 常驻热管道 WinRT OCR Worker 单元测试（跨平台 Mock 验证）。"""

from __future__ import annotations

import base64
import io
import json
import queue
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from PIL import Image

import agyuse.ocr as ocr_mod
from agyuse.ocr import (
    _WINRT_OCR_WARM_PS_SCRIPT,
    CREATE_NO_WINDOW,
    _cleanup_warm_winrt_ocr_worker,
    _PersistentWinRtOcrWorker,
    _run_windows_winrt_ocr,
)


class _FakePipeWriter:
    """模拟子进程 stdin 管道，将每行写入转交回调处理。"""

    def __init__(self, on_line: Callable[[str], None]) -> None:
        self._on_line = on_line
        self._buf = ""
        self.closed = False
        self.written_lines: list[str] = []

    def write(self, data: str) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed file.")
        self._buf += data
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.written_lines.append(line)
            self._on_line(line)
        return len(data)

    def flush(self) -> None:
        if self.closed:
            raise ValueError("I/O operation on closed file.")

    def close(self) -> None:
        self.closed = True


class _FakePipeReader:
    """模拟子进程 stdout 管道，支持按行阻塞读取与 EOF 通知。"""

    def __init__(self) -> None:
        self._q: queue.Queue[str | None] = queue.Queue()
        self.closed = False

    def push_line(self, line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        self._q.put(line)

    def push_eof(self) -> None:
        self._q.put(None)

    def readline(self) -> str:
        item = self._q.get()
        if item is None:
            return ""
        return item

    def close(self) -> None:
        self.closed = True
        self._q.put(None)


class _FakeWarmPopen:
    """可编程模拟常驻 PowerShell Popen 实例，用于验证生命周期、超时强杀与协议细节。"""

    def __init__(
        self,
        cmd: list[str],
        handler: Callable[[_FakeWarmPopen, str], None],
        **kwargs: Any,
    ) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self._handler = handler
        self._returncode: int | None = None
        self._exit_event = threading.Event()
        self.killed = False
        self.stdout = _FakePipeReader()
        self.stdin = _FakePipeWriter(self._on_stdin_line)

    def _on_stdin_line(self, line: str) -> None:
        if line.strip() == "quit":
            self.finish(0)
            return
        self._handler(self, line)

    def finish(self, code: int = 0) -> None:
        if self._returncode is None:
            self._returncode = code
            self.stdout.push_eof()
            self._exit_event.set()

    def poll(self) -> int | None:
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._exit_event.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(cmd=self.cmd, timeout=timeout or 0.0)
        return self._returncode if self._returncode is not None else 0

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)


@pytest.mark.unit
def test_warm_worker_reuses_single_popen_and_memory_png_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """多轮 OCR 应复用同一常驻 Popen 实例，并通过内存 Base64 PNG 与 NDJSON 协议通信。"""
    spawned: list[_FakeWarmPopen] = []
    received_reqs: list[dict[str, Any]] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        received_reqs.append(req)
        resp = {
            "id": req["id"],
            "ok": True,
            "items": [{"text": f"按钮{req['id']}", "x": 10, "y": 20, "w": 60, "h": 24}],
        }
        proc.stdout.push_line(json.dumps(resp, ensure_ascii=False))

    def fake_popen(cmd, **kwargs):
        proc = _FakeWarmPopen(cmd, handler, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(ocr_mod.subprocess, "Popen", fake_popen)
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")

    try:
        img_rgb = Image.new("RGB", (120, 60), color="white")
        img_rgba = Image.new("RGBA", (80, 40), color=(255, 255, 255, 255))
        # 非 RGB/RGBA 模式（调色板 P）应自动转为 RGBA 后编码为合法 PNG
        img_palette = Image.new("P", (50, 30))

        r1 = worker.recognize(img_rgb, timeout_sec=1.5)
        r2 = worker.recognize(img_rgba, timeout_sec=1.5)
        r3 = worker.recognize(img_palette, timeout_sec=1.5)

        assert len(spawned) == 1
        assert worker.is_running() is True
        assert [r1[0]["text"], r2[0]["text"], r3[0]["text"]] == ["按钮1", "按钮2", "按钮3"]
        assert [req["id"] for req in received_reqs] == [1, 2, 3]

        # 校验 Popen 启动参数与隐藏窗口标志
        proc = spawned[0]
        assert proc.cmd[:6] == [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
        ]
        assert proc.kwargs["bufsize"] == 1
        assert proc.kwargs["encoding"] == "utf-8"
        if sys.platform == "win32":
            assert proc.kwargs["creationflags"] == CREATE_NO_WINDOW

        # 验证内存中解码还原的 PNG 图像格式与尺寸完全正确
        for req, expected_size, expected_mode in zip(
            received_reqs,
            [(120, 60), (80, 40), (50, 30)],
            ["RGB", "RGBA", "RGBA"],
            strict=True,
        ):
            raw_png = base64.b64decode(req["png_b64"])
            decoded = Image.open(io.BytesIO(raw_png))
            assert decoded.format == "PNG"
            assert decoded.size == expected_size
            assert decoded.mode == expected_mode
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_tolerates_noise_single_dict_and_ok_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """读线程应容忍 BOM/前导噪声行、单对象 items 退化及 ok=False 非致命失败而不销毁进程。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        if req["id"] == 1:
            proc.stdout.push_line("\ufeffWARNING: noisy stdout line")
            proc.stdout.push_line("not-json-noise")
            proc.stdout.push_line(
                json.dumps({"id": 1, "ok": True, "items": {"text": "单项", "x": 1, "y": 2, "w": 30, "h": 15}})
            )
        else:
            proc.stdout.push_line(json.dumps({"id": 2, "ok": False, "error": "bad image", "items": []}))

    monkeypatch.setattr(ocr_mod.subprocess, "Popen", lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1])
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (100, 50), color="white")
        res1 = worker.recognize(img)
        res2 = worker.recognize(img)
        assert res1 == [{"text": "单项", "x": 1.0, "y": 2.0, "w": 30.0, "h": 15.0}]
        assert res2 == []
        assert len(spawned) == 1
        assert worker.is_running() is True
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_kills_hung_process_on_timeout_and_recovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """单次识别超时时应立即 kill 故障 Worker，并在下次调用时自动拉起全新实例恢复。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        # 第 1 个进程故意卡死不响应；第 2 个进程正常返回
        if len(spawned) == 1:
            return
        proc.stdout.push_line(
            json.dumps({"id": req["id"], "ok": True, "items": [{"text": "已恢复", "x": 5, "y": 6, "w": 40, "h": 20}]})
        )

    def fake_popen(cmd, **kwargs):
        proc = _FakeWarmPopen(cmd, handler, **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(ocr_mod.subprocess, "Popen", fake_popen)
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (100, 50), color="white")
        assert worker.recognize(img, timeout_sec=0.12) == []
        assert len(spawned) == 1
        assert spawned[0].killed is True
        assert worker.is_running() is False

        # 下次调用自动拉起全新实例并成功识别
        recovered = worker.recognize(img, timeout_sec=1.0)
        assert len(spawned) == 2
        assert spawned[1].killed is False
        assert worker.is_running() is True
        assert recovered == [{"text": "已恢复", "x": 5.0, "y": 6.0, "w": 40.0, "h": 20.0}]
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_recovers_immediately_on_unexpected_eof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """子进程异常退出（stdout EOF）时应立即唤醒返回 []（不死等超时）并下次自动重建。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        if len(spawned) == 1:
            # 模拟进程崩溃退出（无响应直接 EOF）
            proc.finish(1)
            return
        proc.stdout.push_line(
            json.dumps({"id": req["id"], "ok": True, "items": [{"text": "重启成功", "x": 0, "y": 0, "w": 50, "h": 20}]})
        )

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1],
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (100, 50), color="white")
        t0 = time.monotonic()
        res1 = worker.recognize(img, timeout_sec=5.0)
        elapsed = time.monotonic() - t0
        assert res1 == []
        assert elapsed < 1.0
        assert worker.is_running() is False

        res2 = worker.recognize(img, timeout_sec=1.0)
        assert len(spawned) == 2
        assert res2 == [{"text": "重启成功", "x": 0.0, "y": 0.0, "w": 50.0, "h": 20.0}]
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_idle_timeout_releases_process_and_respawns_on_next_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """超过 idle_timeout_sec 无新请求时应优雅发送 quit 休眠释放，再次请求时按需拉起。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        proc.stdout.push_line(
            json.dumps({"id": req["id"], "ok": True, "items": [{"text": "唤醒", "x": 2, "y": 3, "w": 20, "h": 10}]})
        )

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1],
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=0.06, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (60, 40), color="white")
        assert len(worker.recognize(img)) == 1
        assert worker.is_running() is True

        # 等待空闲看门狗触发休眠
        deadline = time.monotonic() + 1.5
        while worker.is_running() and time.monotonic() < deadline:
            time.sleep(0.02)

        assert worker.is_running() is False
        assert "quit" in spawned[0].stdin.written_lines
        assert spawned[0].killed is False

        # 空闲释放后再次请求应自动重新拉起第 2 个实例
        assert len(worker.recognize(img)) == 1
        assert len(spawned) == 2
        assert worker.is_running() is True
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_active_requests_extend_idle_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """连续活跃请求应延后空闲休眠时间，避免中途误杀热管道进程。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        proc.stdout.push_line(json.dumps({"id": req["id"], "ok": True, "items": []}))

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1],
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=0.14, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (60, 40), color="white")
        # 每次间隔 0.06s 连续 4 轮（总耗时 ~0.18s > 0.14s），不应中途触发休眠
        for _ in range(4):
            worker.recognize(img)
            assert len(spawned) == 1
            time.sleep(0.06)

        assert len(spawned) == 1
        assert worker.is_running() is True
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_atexit_cleanup_and_ps_script_eof_orphan_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """atexit 清理钩子应永久关闭全局 Worker，且 PowerShell 脚本内置 EOF/quit 防孤儿退出。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        proc.stdout.push_line(json.dumps({"id": req["id"], "ok": True, "items": []}))

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1],
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")
    monkeypatch.setattr(ocr_mod, "_WARM_WINRT_OCR_WORKER", worker)

    img = Image.new("RGB", (50, 30), color="white")
    assert _run_windows_winrt_ocr(img) == []
    assert worker.is_running() is True

    _cleanup_warm_winrt_ocr_worker()
    assert worker.is_running() is False
    assert "quit" in spawned[0].stdin.written_lines
    # 永久关闭后不再拉起新进程
    assert _run_windows_winrt_ocr(img) == []
    assert len(spawned) == 1

    # 验证 PowerShell 脚本包含关键的内存流与防孤儿退出指令
    assert "[Console]::In.ReadLine()" in _WINRT_OCR_WARM_PS_SCRIPT
    assert "if ($trimmed -eq 'quit') { break }" in _WINRT_OCR_WARM_PS_SCRIPT
    assert "exit 0" in _WINRT_OCR_WARM_PS_SCRIPT
    assert "System.IO.MemoryStream" in _WINRT_OCR_WARM_PS_SCRIPT
    assert "AsRandomAccessStream" in _WINRT_OCR_WARM_PS_SCRIPT


@pytest.mark.unit
def test_run_windows_winrt_ocr_compat_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """use_warm_worker=False 或 subprocess.run 被 Mock 时走 oneshot；Mock Popen 失败不穿透到真实 run。"""
    img = Image.new("RGB", (100, 40), color="white")
    oneshot_calls: list[float] = []

    def fake_oneshot(_img: Image.Image, *, timeout_sec: float = 2.0) -> list[dict[str, Any]]:
        oneshot_calls.append(timeout_sec)
        return [{"text": "oneshot", "x": 1.0, "y": 2.0, "w": 20.0, "h": 10.0}]

    monkeypatch.setattr(ocr_mod, "_run_windows_winrt_ocr_oneshot", fake_oneshot)

    # 1) 显式 use_warm_worker=False -> 走 oneshot
    res = _run_windows_winrt_ocr(img, timeout_sec=1.2, use_warm_worker=False)
    assert res == [{"text": "oneshot", "x": 1.0, "y": 2.0, "w": 20.0, "h": 10.0}]
    assert oneshot_calls == [1.2]

    # 2) 当 Popen 被外部 Mock 且启动失败时，绝不穿透回退到真实 oneshot
    def broken_popen(*_a, **_kw):
        raise OSError("mock popen boom")

    monkeypatch.setattr(ocr_mod.subprocess, "Popen", broken_popen)
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0)
    monkeypatch.setattr(ocr_mod, "_WARM_WINRT_OCR_WORKER", worker)
    assert _run_windows_winrt_ocr(img, timeout_sec=1.0) == []
    assert oneshot_calls == [1.2]

    # 3) 当 subprocess.run 被外部 monkeypatch 替换时，自动兼容走 oneshot
    monkeypatch.setattr(
        ocr_mod.subprocess,
        "run",
        lambda *_a, **_kw: SimpleNamespace(returncode=0, stdout="[]", stderr=""),
    )
    assert _run_windows_winrt_ocr(img, timeout_sec=0.9)[0]["text"] == "oneshot"
    assert oneshot_calls == [1.2, 0.9]


@pytest.mark.unit
def test_warm_worker_in_flight_request_survives_idle_timer_and_reschedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """在途请求跨越 idle_timeout_sec 时绝不被误杀，且完成后看门狗必须重新调度释放进程。"""
    spawned: list[_FakeWarmPopen] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)

        def _delayed_reply() -> None:
            # 耗时 0.16s，故意跨越 idle_timeout_sec=0.06s
            time.sleep(0.16)
            proc.stdout.push_line(
                json.dumps(
                    {
                        "id": req["id"],
                        "ok": True,
                        "items": [{"text": "长图完成", "x": 10, "y": 20, "w": 80, "h": 24}],
                    }
                )
            )

        threading.Thread(target=_delayed_reply, daemon=True).start()

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: spawned.append(_FakeWarmPopen(cmd, handler, **kw)) or spawned[-1],
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=0.06, ps_exe_finder=lambda: "powershell.exe")

    try:
        img = Image.new("RGB", (64, 64), color="white")
        res = worker.recognize(img, timeout_sec=1.0)
        assert res == [{"text": "长图完成", "x": 10.0, "y": 20.0, "w": 80.0, "h": 24.0}]
        assert len(spawned) == 1
        assert worker.is_running() is True

        # 请求完成后必须重新调度看门狗并按时发送 quit 休眠释放
        deadline = time.monotonic() + 1.5
        while worker.is_running() and time.monotonic() < deadline:
            time.sleep(0.02)

        assert worker.is_running() is False
        assert "quit" in spawned[0].stdin.written_lines
        assert spawned[0].killed is False
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_warm_worker_large_png_b64_roundtrip(monkeypatch: pytest.MonkeyPatch) -> None:
    """1920x1080 高复杂度图像（PNG Base64 > 350KB）走热管道协议应零截断且完整解码。"""
    received_b64: list[str] = []

    def handler(proc: _FakeWarmPopen, line: str) -> None:
        req = json.loads(line)
        received_b64.append(req["png_b64"])
        proc.stdout.push_line(
            json.dumps({"id": req["id"], "ok": True, "items": [{"text": "HD", "x": 0, "y": 0, "w": 10, "h": 10}]})
        )

    monkeypatch.setattr(
        ocr_mod.subprocess,
        "Popen",
        lambda cmd, **kw: _FakeWarmPopen(cmd, handler, **kw),
    )
    worker = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0, ps_exe_finder=lambda: "powershell.exe")

    try:
        large_img = Image.effect_noise((1920, 1080), 80).convert("RGB")
        res = worker.recognize(large_img, timeout_sec=5.0)
        assert res == [{"text": "HD", "x": 0.0, "y": 0.0, "w": 10.0, "h": 10.0}]
        assert len(received_b64) == 1
        assert len(received_b64[0]) > 350_000
        decoded = Image.open(io.BytesIO(base64.b64decode(received_b64[0])))
        assert decoded.size == (1920, 1080)
        decoded.close()
        large_img.close()
    finally:
        worker.shutdown(permanent=True)


@pytest.mark.unit
def test_macos_vision_ocr_passes_nonnull_options_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    """PyObjC Vision.VNImageRequestHandler.initWithData_options_ 应接收 {} 而非 None 并优先封装 NSData。"""
    captured: dict[str, Any] = {}

    class FakeReq:
        def results(self):
            return []

    class FakeHandler:
        def performRequests_error_(self, _reqs, _err):
            return (True, None)

    def fake_init_with_data_options(data_obj, opts):
        captured["data"] = data_obj
        captured["opts"] = opts
        return FakeHandler()

    fake_vision = SimpleNamespace(
        VNRecognizeTextRequest=SimpleNamespace(alloc=lambda: SimpleNamespace(init=lambda: FakeReq())),
        VNImageRequestHandler=SimpleNamespace(
            alloc=lambda: SimpleNamespace(initWithData_options_=fake_init_with_data_options)
        ),
        VNRequestTextRecognitionLevelAccurate=0,
    )
    fake_foundation = SimpleNamespace(
        NSData=SimpleNamespace(dataWithBytes_length_=lambda raw, n: ("NSData", len(raw), n))
    )

    monkeypatch.setitem(sys.modules, "Vision", fake_vision)
    monkeypatch.setitem(sys.modules, "Foundation", fake_foundation)
    img = Image.new("RGB", (64, 32), color="white")
    assert ocr_mod._run_macos_vision_ocr(img) == []
    assert captured["opts"] == {}
    assert isinstance(captured["data"], tuple) and captured["data"][0] == "NSData"
    assert captured["data"][1] == captured["data"][2] > 0
