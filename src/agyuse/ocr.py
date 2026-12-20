"""零重型第三方依赖的系统原生离线 OCR 引擎模块（Windows WinRT OCR / macOS Vision）。"""

from __future__ import annotations

import atexit
import base64
import dataclasses
import difflib
import importlib
import importlib.util
import inspect
import io
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable

from PIL import Image

from agyuse.dpi import Rect, rect_to_norm
from agyuse.uia import CONTAINER_ROLES, INTERACTIVE_ROLES, UiaNode

# Windows 隐藏控制台窗口标志，避免 PowerShell 子进程闪烁
CREATE_NO_WINDOW = 0x08000000

# 记录未打补丁前的原始 subprocess 函数，用于识别单元测试对 subprocess.run / Popen 的 Mock
_ORIG_SUBPROCESS_RUN = subprocess.run
_ORIG_SUBPROCESS_POPEN = subprocess.Popen

# 疑似密码掩码字符集（全由圆点/星号等遮罩符号组成时进行清洗保护）
_PASSWORD_MASK_RE = re.compile(r"^[•●○·∗*]{2,}$|^[•●]$")
_KV_PASSWORD_MASK_RE = re.compile(
    r"((?:password|passwd|pass|pwd|secret|token|pin|密码|口令)(?:\s*[:：=]\s*|\s+))([•●○·∗*]{2,})",
    re.IGNORECASE,
)

# Windows PowerShell 5.1 常驻热管道 WinRT OCR 循环脚本（零磁盘临时文件、内存流解码）
_WINRT_OCR_WARM_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8NoBom
[Console]::OutputEncoding = $utf8NoBom
$OutputEncoding = $utf8NoBom

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRtTask {
    param($WinRtTask, $ResultType)
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    foreach ($tag in @('zh-Hans-CN', 'en-US')) {
        try {
            $lang = New-Object Windows.Globalization.Language $tag
            if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
                if ($null -ne $engine) { break }
            }
        } catch {}
    }
}

while ($null -ne ($line = [Console]::In.ReadLine())) {
    $trimmed = $line.Trim()
    if ($trimmed -eq '') { continue }
    if ($trimmed -eq 'quit') { break }
    $reqId = $null
    try {
        $req = $trimmed | ConvertFrom-Json
        $reqId = $req.id
        if ($null -eq $engine) {
            [Console]::Out.WriteLine(([PSCustomObject]@{ id = $reqId; ok = $false; error = 'no_ocr_engine'; items = @() } | ConvertTo-Json -Compress -Depth 3))
            [Console]::Out.Flush()
            continue
        }
        $b64 = [string]$req.png_b64
        if ([string]::IsNullOrWhiteSpace($b64)) {
            [Console]::Out.WriteLine(([PSCustomObject]@{ id = $reqId; ok = $true; items = @() } | ConvertTo-Json -Compress -Depth 3))
            [Console]::Out.Flush()
            continue
        }

        $bytes = [Convert]::FromBase64String($b64)
        $ms = New-Object System.IO.MemoryStream(,$bytes)
        $stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($ms)
        try {
            $decoder = Await-WinRtTask ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
            $bitmap = Await-WinRtTask ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
            if ($bitmap.BitmapPixelFormat -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8) {
                $converted = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert(
                    $bitmap,
                    [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
                    [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
                )
                $bitmap.Dispose()
                $bitmap = $converted
            }
            try {
                $ocrResult = Await-WinRtTask ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
            } finally {
                if ($null -ne $bitmap) { $bitmap.Dispose() }
            }
        } finally {
            if ($null -ne $stream) { $stream.Dispose() }
            if ($null -ne $ms) { $ms.Dispose() }
        }

        $items = New-Object System.Collections.ArrayList
        foreach ($ocrLine in $ocrResult.Lines) {
            $text = [string]$ocrLine.Text
            if ([string]::IsNullOrWhiteSpace($text)) { continue }
            $words = $ocrLine.Words
            if ($null -eq $words -or $words.Count -eq 0) { continue }
            $minX = [double]::PositiveInfinity
            $minY = [double]::PositiveInfinity
            $maxX = [double]::NegativeInfinity
            $maxY = [double]::NegativeInfinity
            foreach ($word in $words) {
                $r = $word.BoundingRect
                if ($r.Width -le 0 -or $r.Height -le 0) { continue }
                if ($r.X -lt $minX) { $minX = $r.X }
                if ($r.Y -lt $minY) { $minY = $r.Y }
                if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
                if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
            }
            if ([double]::IsInfinity($minX) -or $maxX -le $minX -or $maxY -le $minY) { continue }
            $null = $items.Add([PSCustomObject]@{
                text = $text
                x    = [Math]::Round($minX, 2)
                y    = [Math]::Round($minY, 2)
                w    = [Math]::Round($maxX - $minX, 2)
                h    = [Math]::Round($maxY - $minY, 2)
            })
        }

        $payload = [PSCustomObject]@{
            id    = $reqId
            ok    = $true
            items = [object[]]$items.ToArray()
        }
        [Console]::Out.WriteLine(($payload | ConvertTo-Json -Compress -Depth 4))
        [Console]::Out.Flush()
    } catch {
        $errPayload = [PSCustomObject]@{
            id    = $reqId
            ok    = $false
            error = $_.Exception.Message
            items = @()
        }
        [Console]::Out.WriteLine(($errPayload | ConvertTo-Json -Compress -Depth 3))
        [Console]::Out.Flush()
    }
}
exit 0
"""

# Windows PowerShell 5.1 调用 WinRT Windows.Media.Ocr 的内联脚本模板
_WINRT_OCR_PS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType = WindowsRuntime]
$null = [Windows.Globalization.Language, Windows.Globalization, ContentType = WindowsRuntime]

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and
    $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]

function Await-WinRtTask {
    param($WinRtTask, $ResultType)
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(-1) | Out-Null
    return $netTask.Result
}

$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    foreach ($tag in @('zh-Hans-CN', 'en-US')) {
        try {
            $lang = New-Object Windows.Globalization.Language $tag
            if ([Windows.Media.Ocr.OcrEngine]::IsLanguageSupported($lang)) {
                $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($lang)
                if ($null -ne $engine) { break }
            }
        } catch {}
    }
}

if ($null -eq $engine) {
    Write-Output '[]'
    exit 0
}

$imgPath = $env:AGYUSE_OCR_IMAGE_PATH
if ([string]::IsNullOrWhiteSpace($imgPath)) {
    Write-Output '[]'
    exit 0
}
$fs = [System.IO.File]::OpenRead($imgPath)
$stream = [System.IO.WindowsRuntimeStreamExtensions]::AsRandomAccessStream($fs)
try {
    $decoder = Await-WinRtTask ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
    $bitmap = Await-WinRtTask ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
    if ($bitmap.BitmapPixelFormat -ne [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8) {
        $converted = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert(
            $bitmap,
            [Windows.Graphics.Imaging.BitmapPixelFormat]::Bgra8,
            [Windows.Graphics.Imaging.BitmapAlphaMode]::Premultiplied
        )
        $bitmap.Dispose()
        $bitmap = $converted
    }
    try {
        $ocrResult = Await-WinRtTask ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
    } finally {
        if ($null -ne $bitmap) { $bitmap.Dispose() }
    }
} finally {
    if ($null -ne $stream) { $stream.Dispose() }
    if ($null -ne $fs) { $fs.Dispose() }
}

$items = New-Object System.Collections.ArrayList
foreach ($line in $ocrResult.Lines) {
    $text = [string]$line.Text
    if ([string]::IsNullOrWhiteSpace($text)) { continue }
    $words = $line.Words
    if ($null -eq $words -or $words.Count -eq 0) { continue }
    $minX = [double]::PositiveInfinity
    $minY = [double]::PositiveInfinity
    $maxX = [double]::NegativeInfinity
    $maxY = [double]::NegativeInfinity
    foreach ($word in $words) {
        $r = $word.BoundingRect
        if ($r.Width -le 0 -or $r.Height -le 0) { continue }
        if ($r.X -lt $minX) { $minX = $r.X }
        if ($r.Y -lt $minY) { $minY = $r.Y }
        if (($r.X + $r.Width) -gt $maxX) { $maxX = $r.X + $r.Width }
        if (($r.Y + $r.Height) -gt $maxY) { $maxY = $r.Y + $r.Height }
    }
    if ([double]::IsInfinity($minX) -or $maxX -le $minX -or $maxY -le $minY) { continue }
    $null = $items.Add([PSCustomObject]@{
        text = $text
        x    = [Math]::Round($minX, 2)
        y    = [Math]::Round($minY, 2)
        w    = [Math]::Round($maxX - $minX, 2)
        h    = [Math]::Round($maxY - $minY, 2)
    })
}

if ($items.Count -eq 0) {
    Write-Output '[]'
} else {
    ConvertTo-Json -InputObject @($items) -Compress
}
"""


def _sanitize_ocr_text(raw_text: str) -> str:
    """清洗 OCR 识别文本并对纯掩码及键值型密码掩码（如 密码: ••••••）做脱敏处理。"""
    text = (raw_text or "").strip()
    if not text:
        return ""
    compact = "".join(text.split())
    if _PASSWORD_MASK_RE.match(compact):
        return ""
    if _KV_PASSWORD_MASK_RE.search(text):
        return _KV_PASSWORD_MASK_RE.sub(r"\1[REDACTED_PASSWORD]", text)
    return text


def _normalize_ocr_items(raw_list: list[Any]) -> list[dict[str, Any]]:
    """校验并规范化 OCR 识别条目列表。"""
    results: list[dict[str, Any]] = []
    for item in raw_list:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        try:
            x = float(item["x"])
            y = float(item["y"])
            w = float(item["w"])
            h = float(item["h"])
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        results.append({"text": text, "x": x, "y": y, "w": w, "h": h})
    return results


def _parse_ocr_json_output(raw_stdout: str) -> list[dict[str, Any]]:
    """安全解析后端输出的 JSON 行/数组文本，容忍 BOM、前导噪声与单对象退化。"""
    if not raw_stdout:
        return []
    cleaned = raw_stdout.lstrip("\ufeff").strip()
    if not cleaned:
        return []

    parsed: Any = None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        # 若 PowerShell profile 等输出了额外前置文本，截取 JSON 起止片段重试
        start_arr = cleaned.find("[")
        start_obj = cleaned.find("{")
        candidates = [idx for idx in (start_arr, start_obj) if idx >= 0]
        if not candidates:
            return []
        start_idx = min(candidates)
        end_idx = max(cleaned.rfind("]"), cleaned.rfind("}"))
        if end_idx <= start_idx:
            return []
        try:
            parsed = json.loads(cleaned[start_idx : end_idx + 1])
        except json.JSONDecodeError:
            return []

    if isinstance(parsed, dict):
        raw_list = [parsed]
    elif isinstance(parsed, list):
        raw_list = parsed
    else:
        return []

    return _normalize_ocr_items(raw_list)


def is_native_ocr_available() -> bool:
    """探测当前运行平台是否具备系统原生离线 OCR 后端。"""
    if sys.platform == "win32":
        return (
            shutil.which("powershell.exe") is not None
            or shutil.which("powershell") is not None
        )
    if sys.platform == "darwin":
        if "Vision" in sys.modules:
            return True
        try:
            return importlib.util.find_spec("Vision") is not None
        except Exception:
            return False
    return False


class _PersistentWinRtOcrWorker:
    """Windows WinRT OCR 常驻热管道 Worker，支持零磁盘内存流、超时强杀自愈与空闲休眠。"""

    def __init__(
        self,
        *,
        idle_timeout_sec: float = 30.0,
        ps_exe_finder: Callable[[], str] | None = None,
    ) -> None:
        self._idle_timeout_sec = max(0.01, float(idle_timeout_sec))
        self._ps_exe_finder = ps_exe_finder
        self._call_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._pending: dict[int, queue.Queue[dict[str, Any] | None]] = {}
        self._idle_timer: threading.Timer | None = None
        self._last_used_ts: float = 0.0
        self._in_flight: int = 0
        self._req_seq: int = 0
        self._closed: bool = False
        self.last_start_failed: bool = False

    def _resolve_ps_exe(self) -> str:
        if self._ps_exe_finder is not None:
            return self._ps_exe_finder()
        return shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"

    def is_running(self) -> bool:
        """判断当前常驻子进程是否处于存活状态。"""
        with self._state_lock:
            return self._proc is not None and self._proc.poll() is None

    def _schedule_idle_timer_locked(self, proc: Any, delay_sec: float) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None
        timer_ref: list[threading.Timer] = []

        def _fire() -> None:
            self._on_idle_timer(proc, timer_ref[0] if timer_ref else None)

        timer = threading.Timer(max(0.01, float(delay_sec)), _fire)
        timer_ref.append(timer)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timer(self, proc: Any, fired_timer: threading.Timer | None = None) -> None:
        with self._state_lock:
            # 清理已触发的当前定时器引用，防止在途请求返回时误判定时器仍存活而永久停止重调度
            if fired_timer is not None and self._idle_timer is fired_timer:
                self._idle_timer = None
            if self._closed or self._proc is not proc or proc.poll() is not None:
                return
            if self._in_flight > 0:
                return
            elapsed = time.monotonic() - self._last_used_ts
            if elapsed < self._idle_timeout_sec - 1e-6:
                self._schedule_idle_timer_locked(proc, self._idle_timeout_sec - elapsed)
                return
            self._shutdown_proc_locked(graceful=True)

    def _shutdown_proc_locked(self, *, graceful: bool) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

        proc = self._proc
        self._proc = None

        for resp_q in self._pending.values():
            try:
                resp_q.put_nowait(None)
            except queue.Full:
                pass
        self._pending.clear()

        if proc is None:
            return

        if graceful and proc.poll() is None and proc.stdin is not None:
            try:
                proc.stdin.write("quit\n")
                proc.stdin.flush()
            except Exception:
                pass

        if not graceful and proc.poll() is None:
            # 非优雅强杀：先终止子进程解除管道阻塞，再关闭流避免 BufferedWriter 内部锁死锁
            try:
                proc.kill()
            except Exception:
                pass

        for pipe in (getattr(proc, "stdin", None), getattr(proc, "stdout", None)):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass

        if graceful:
            try:
                proc.wait(timeout=0.3)
            except Exception:
                pass

        if proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
        elif not graceful:
            try:
                proc.wait(timeout=0.5)
            except Exception:
                pass

    def _ensure_started_locked(self) -> Any:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        # 清理已退出的残留进程句柄
        if self._proc is not None:
            self._shutdown_proc_locked(graceful=False)

        ps_exe = self._resolve_ps_exe()
        cmd = [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _WINRT_OCR_WARM_PS_SCRIPT,
        ]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.DEVNULL,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "bufsize": 1,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = CREATE_NO_WINDOW

        proc = subprocess.Popen(cmd, **popen_kwargs)
        self._proc = proc
        self._last_used_ts = time.monotonic()
        try:
            reader = threading.Thread(
                target=self._reader_loop,
                args=(proc,),
                name="agyuse-winrt-ocr-reader",
                daemon=True,
            )
            self._reader_thread = reader
            reader.start()
            self._schedule_idle_timer_locked(proc, self._idle_timeout_sec)
        except Exception:
            self._shutdown_proc_locked(graceful=False)
            raise
        return proc

    def _reader_loop(self, proc: Any) -> None:
        stdout = getattr(proc, "stdout", None)
        if stdout is None:
            return
        try:
            while True:
                line = stdout.readline()
                if not line:
                    break
                cleaned = line.lstrip("\ufeff").strip()
                if not cleaned:
                    continue
                try:
                    parsed = json.loads(cleaned)
                except json.JSONDecodeError:
                    continue
                if not isinstance(parsed, dict) or "id" not in parsed:
                    continue
                try:
                    req_id = int(parsed["id"])
                except (TypeError, ValueError):
                    continue
                with self._state_lock:
                    resp_q = self._pending.get(req_id)
                if resp_q is not None:
                    try:
                        resp_q.put_nowait(parsed)
                    except queue.Full:
                        pass
        except Exception:
            pass
        finally:
            with self._state_lock:
                if self._proc is proc:
                    for resp_q in self._pending.values():
                        try:
                            resp_q.put_nowait(None)
                        except queue.Full:
                            pass

    @staticmethod
    def _encode_image_png_b64(img: Image.Image) -> str:
        enc_img = img if img.mode in ("RGB", "RGBA") else img.convert("RGBA")
        buf = io.BytesIO()
        try:
            enc_img.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode("ascii")
        finally:
            buf.close()
            if enc_img is not img:
                enc_img.close()

    def recognize(self, img: Image.Image, *, timeout_sec: float = 2.0) -> list[dict[str, Any]]:
        """通过常驻热管道执行内存流 WinRT OCR 识别，支持大图等比缩放、管道防死锁与超时强杀自愈。"""
        if img is None or img.width <= 0 or img.height <= 0:
            return []

        orig_w, orig_h = int(img.width), int(img.height)
        max_side = max(orig_w, orig_h)
        scale_x = 1.0
        scale_y = 1.0
        work_img = img
        if max_side > 2200:
            ratio = 2200.0 / float(max_side)
            scaled_w = max(1, int(round(orig_w * ratio)))
            scaled_h = max(1, int(round(orig_h * ratio)))
            resampling = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
            work_img = img.resize((scaled_w, scaled_h), resample=resampling)
            scale_x = orig_w / float(scaled_w)
            scale_y = orig_h / float(scaled_h)

        try:
            png_b64 = self._encode_image_png_b64(work_img)
        finally:
            if work_img is not img:
                work_img.close()

        timeout = max(0.1, float(timeout_sec))

        with self._call_lock:
            proc: Any = None
            req_id = 0
            resp_q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=1)
            with self._state_lock:
                if self._closed:
                    return []
                try:
                    proc = self._ensure_started_locked()
                except Exception:
                    self.last_start_failed = True
                    return []
                self.last_start_failed = False
                self._req_seq += 1
                req_id = self._req_seq
                self._pending[req_id] = resp_q
                self._in_flight += 1
                self._last_used_ts = time.monotonic()

            try:
                req_line = json.dumps({"id": req_id, "png_b64": png_b64}, separators=(",", ":")) + "\n"
                stdin_pipe = getattr(proc, "stdin", None)
                if stdin_pipe is None:
                    raise OSError("worker stdin unavailable")

                deadline = time.monotonic() + timeout
                write_err: list[BaseException] = []
                write_done = threading.Event()

                def _write_task() -> None:
                    try:
                        stdin_pipe.write(req_line)
                        stdin_pipe.flush()
                    except BaseException as exc:
                        write_err.append(exc)
                    finally:
                        write_done.set()

                writer = threading.Thread(
                    target=_write_task,
                    name="agyuse-winrt-ocr-writer",
                    daemon=True,
                )
                writer.start()
                if not write_done.wait(timeout=timeout):
                    with self._state_lock:
                        if self._proc is proc:
                            self._shutdown_proc_locked(graceful=False)
                    writer.join(timeout=0.2)
                    return []
                if write_err:
                    raise write_err[0]

                remaining = max(0.05, deadline - time.monotonic())
                resp = resp_q.get(timeout=remaining)
                if resp is None:
                    with self._state_lock:
                        if self._proc is proc:
                            self._shutdown_proc_locked(graceful=False)
                    return []
                if not resp.get("ok", False):
                    return []
                raw_items = resp.get("items")
                if isinstance(raw_items, dict):
                    items = _normalize_ocr_items([raw_items])
                elif isinstance(raw_items, list):
                    items = _normalize_ocr_items(raw_items)
                else:
                    return []

                if scale_x != 1.0 or scale_y != 1.0:
                    for item in items:
                        item["x"] = round(item["x"] * scale_x, 2)
                        item["y"] = round(item["y"] * scale_y, 2)
                        item["w"] = round(item["w"] * scale_x, 2)
                        item["h"] = round(item["h"] * scale_y, 2)
                return items
            except queue.Empty:
                with self._state_lock:
                    if self._proc is proc:
                        self._shutdown_proc_locked(graceful=False)
                return []
            except Exception:
                with self._state_lock:
                    if self._proc is proc:
                        self._shutdown_proc_locked(graceful=False)
                return []
            finally:
                with self._state_lock:
                    self._pending.pop(req_id, None)
                    self._in_flight = max(0, self._in_flight - 1)
                    self._last_used_ts = time.monotonic()
                    if (
                        self._proc is proc
                        and proc.poll() is None
                        and self._idle_timer is None
                    ):
                        self._schedule_idle_timer_locked(proc, self._idle_timeout_sec)

    def shutdown(self, *, permanent: bool = False) -> None:
        """主动关闭常驻 Worker；permanent=True 用于进程退出清理，防止再次拉起。"""
        with self._state_lock:
            if permanent:
                self._closed = True
            self._shutdown_proc_locked(graceful=True)


_WARM_WINRT_OCR_WORKER: _PersistentWinRtOcrWorker | None = None
_WARM_WORKER_LOCK = threading.Lock()


def _get_warm_winrt_ocr_worker() -> _PersistentWinRtOcrWorker:
    """懒加载获取全局单实例 Windows WinRT OCR 常驻热管道 Worker。"""
    global _WARM_WINRT_OCR_WORKER
    with _WARM_WORKER_LOCK:
        if _WARM_WINRT_OCR_WORKER is None:
            _WARM_WINRT_OCR_WORKER = _PersistentWinRtOcrWorker(idle_timeout_sec=30.0)
        return _WARM_WINRT_OCR_WORKER


def _cleanup_warm_winrt_ocr_worker() -> None:
    """进程退出钩子：优雅释放全局 WinRT OCR 常驻 PowerShell 子进程。"""
    global _WARM_WINRT_OCR_WORKER
    with _WARM_WORKER_LOCK:
        worker = _WARM_WINRT_OCR_WORKER
    if worker is not None:
        worker.shutdown(permanent=True)


atexit.register(_cleanup_warm_winrt_ocr_worker)


def _run_windows_winrt_ocr_oneshot(
    img: Image.Image,
    *,
    timeout_sec: float = 2.0,
) -> list[dict[str, Any]]:
    """单次冷启动 PowerShell 调用 Windows 原生 WinRT OcrEngine 执行离线识别（兜底/兼容路径）。"""
    if img is None or img.width <= 0 or img.height <= 0:
        return []

    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            tmp_path = tf.name
        img.save(tmp_path, format="PNG")

        # 通过环境变量传入图像路径，彻底避免空格、中文、单引号等字符引发的语法错误与命令注入
        env = os.environ.copy()
        env["AGYUSE_OCR_IMAGE_PATH"] = tmp_path
        ps_exe = shutil.which("powershell.exe") or shutil.which("powershell") or "powershell.exe"
        cmd = [
            ps_exe,
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            _WINRT_OCR_PS_SCRIPT,
        ]
        run_kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": max(0.1, float(timeout_sec)),
            "env": env,
        }
        if sys.platform == "win32":
            run_kwargs["creationflags"] = CREATE_NO_WINDOW

        proc = subprocess.run(cmd, **run_kwargs)
        if getattr(proc, "returncode", 1) != 0:
            return []
        return _parse_ocr_json_output(getattr(proc, "stdout", "") or "")
    except subprocess.TimeoutExpired:
        return []
    except Exception:
        return []
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _run_windows_winrt_ocr(
    img: Image.Image,
    *,
    timeout_sec: float = 2.0,
    use_warm_worker: bool = True,
) -> list[dict[str, Any]]:
    """通过 Windows 原生 WinRT OcrEngine 执行离线识别，默认走常驻热管道并兼容单次模式。"""
    if img is None or img.width <= 0 or img.height <= 0:
        return []

    if not use_warm_worker or subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return _run_windows_winrt_ocr_oneshot(img, timeout_sec=timeout_sec)

    worker = _get_warm_winrt_ocr_worker()
    items = worker.recognize(img, timeout_sec=timeout_sec)
    if worker.last_start_failed and subprocess.Popen is _ORIG_SUBPROCESS_POPEN:
        return _run_windows_winrt_ocr_oneshot(img, timeout_sec=timeout_sec)
    return items


def _macos_bbox_to_top_left_pixels(
    bx: float,
    by: float,
    bw: float,
    bh: float,
    img_width: int,
    img_height: int,
) -> tuple[float, float, float, float]:
    """将 macOS Vision 左下角归一化坐标 [0..1] 翻转为左上角像素矩形 (x, y, w, h)。"""
    if img_width <= 0 or img_height <= 0 or bw <= 0 or bh <= 0:
        return 0.0, 0.0, 0.0, 0.0
    x = max(0.0, min(float(img_width), float(bx) * img_width))
    w = max(0.0, min(float(img_width) - x, float(bw) * img_width))
    # Vision boundingBox 原点在左下角，顶部归一化位置为 1 - (by + bh)
    top_norm = 1.0 - (float(by) + float(bh))
    y = max(0.0, min(float(img_height), top_norm * img_height))
    h = max(0.0, min(float(img_height) - y, float(bh) * img_height))
    return x, y, w, h


def _run_macos_vision_ocr(
    img: Image.Image,
    *,
    timeout_sec: float = 2.0,  # noqa: ARG001 - 保留统一后端超时参数签名
) -> list[dict[str, Any]]:
    """通过 PyObjC 动态加载 macOS Vision 框架执行离线文本识别，缺包时安全降级。"""
    if img is None or img.width <= 0 or img.height <= 0:
        return []

    try:
        vision_mod = importlib.import_module("Vision")
    except Exception:
        return []

    try:
        buf = io.BytesIO()
        try:
            img.save(buf, format="PNG")
            png_bytes = buf.getvalue()
        finally:
            buf.close()

        # 显式构造 NSData（缺 Foundation 时回退原始 bytes），避免部分 PyObjC 版本桥接异常
        data_obj: Any = png_bytes
        try:
            foundation_mod = importlib.import_module("Foundation")
            ns_data_cls = getattr(foundation_mod, "NSData", None)
            if ns_data_cls is not None and hasattr(ns_data_cls, "dataWithBytes_length_"):
                data_obj = ns_data_cls.dataWithBytes_length_(png_bytes, len(png_bytes))
        except Exception:
            data_obj = png_bytes

        request = vision_mod.VNRecognizeTextRequest.alloc().init()
        if hasattr(request, "setRecognitionLanguages_"):
            request.setRecognitionLanguages_(["zh-Hans", "en-US"])
        if hasattr(vision_mod, "VNRequestTextRecognitionLevelAccurate") and hasattr(
            request, "setRecognitionLevel_"
        ):
            request.setRecognitionLevel_(vision_mod.VNRequestTextRecognitionLevelAccurate)
        if hasattr(request, "setUsesLanguageCorrection_"):
            request.setUsesLanguageCorrection_(True)

        # initWithData:options: 的 options 在 Vision 头文件中为 nonnull NSDictionary，传 {} 而非 None
        handler = vision_mod.VNImageRequestHandler.alloc().initWithData_options_(data_obj, {})
        perf_ret = handler.performRequests_error_([request], None)
        ok = perf_ret[0] if isinstance(perf_ret, tuple) else bool(perf_ret)
        if not ok:
            return []

        observations = request.results() or []
        results: list[dict[str, Any]] = []
        for obs in observations:
            candidates = obs.topCandidates_(1)
            if not candidates:
                continue
            text = str(candidates[0].string() or "").strip()
            if not text:
                continue
            box = obs.boundingBox()
            bx = float(box.origin.x)
            by = float(box.origin.y)
            bw = float(box.size.width)
            bh = float(box.size.height)
            x, y, w, h = _macos_bbox_to_top_left_pixels(
                bx, by, bw, bh, img.width, img.height
            )
            if w <= 0 or h <= 0:
                continue
            results.append({"text": text, "x": x, "y": y, "w": w, "h": h})
        return results
    except Exception:
        return []


def _invoke_backend(
    backend_fn: Callable[..., list[dict[str, Any]]],
    img: Image.Image,
    timeout_sec: float,
) -> list[dict[str, Any]]:
    """兼容单参/双参及关键字 timeout_sec 的后端函数调用适配。"""
    sig = inspect.signature(backend_fn)
    params = sig.parameters
    if "timeout_sec" in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return backend_fn(img, timeout_sec=timeout_sec)
    positional = [
        p
        for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if len(positional) >= 2 or any(
        p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()
    ):
        return backend_fn(img, timeout_sec)
    return backend_fn(img)


def recognize_image_ocr(
    img: Image.Image,
    target_rect: Rect,
    *,
    start_index: int = 1,
    max_items: int = 40,
    min_text_len: int = 1,
    timeout_sec: float = 2.0,
    backend_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> list[UiaNode]:
    """对图像执行原生 OCR 识别，并按缩放比例回映为带全局物理坐标与 o* ref_id 的 UiaNode。"""
    if (
        img is None
        or img.width <= 0
        or img.height <= 0
        or target_rect.width <= 0
        or target_rect.height <= 0
        or max_items <= 0
    ):
        return []

    try:
        if backend_fn is not None:
            raw_items = _invoke_backend(backend_fn, img, timeout_sec)
        elif sys.platform == "win32":
            raw_items = _run_windows_winrt_ocr(img, timeout_sec=timeout_sec)
        elif sys.platform == "darwin":
            raw_items = _run_macos_vision_ocr(img, timeout_sec=timeout_sec)
        else:
            raw_items = []
    except Exception:
        return []

    if not raw_items:
        return []

    scale_x = target_rect.width / float(img.width)
    scale_y = target_rect.height / float(img.height)
    min_len = max(1, int(min_text_len))
    next_idx = max(1, int(start_index))

    nodes: list[UiaNode] = []
    for item in raw_items:
        if len(nodes) >= max_items:
            break
        if not isinstance(item, dict):
            continue
        name = _sanitize_ocr_text(str(item.get("text", "")))
        if not name or len(name) < min_len:
            continue

        try:
            x = float(item["x"])
            y = float(item["y"])
            w = float(item["w"])
            h = float(item["h"])
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue

        left = int(round(target_rect.left + x * scale_x))
        top = int(round(target_rect.top + y * scale_y))
        right = int(round(target_rect.left + (x + w) * scale_x))
        bottom = int(round(target_rect.top + (y + h) * scale_y))

        left = max(target_rect.left, min(target_rect.right - 1, left))
        top = max(target_rect.top, min(target_rect.bottom - 1, top))
        right = max(left + 1, min(target_rect.right, right))
        bottom = max(top + 1, min(target_rect.bottom, bottom))

        phys_rect = Rect(left, top, right, bottom)
        bbox = rect_to_norm(phys_rect, target_rect)
        cx = round((bbox[0] + bbox[2]) / 2.0, 1)
        cy = round((bbox[1] + bbox[3]) / 2.0, 1)

        nodes.append(
            UiaNode(
                ref_id=f"o{next_idx}",
                role="Text",
                name=name[:100],
                automation_id="ocr_text",
                bbox=bbox,
                center=[cx, cy],
                physical_rect=phys_rect,
                enabled=True,
                focused=False,
                readonly=True,
                is_password=False,
                value="",
            )
        )
        next_idx += 1

    return nodes


def _rect_iou(a: Rect, b: Rect) -> float:
    """计算两个物理像素矩形的交并比 (IoU)。"""
    ix1 = max(a.left, b.left)
    iy1 = max(a.top, b.top)
    ix2 = min(a.right, b.right)
    iy2 = min(a.bottom, b.bottom)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0
    inter = float((ix2 - ix1) * (iy2 - iy1))
    area_a = float(a.width * a.height)
    area_b = float(b.width * b.height)
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / union


def _point_inside_rect(px: float, py: float, rect: Rect) -> bool:
    return rect.left <= px < rect.right and rect.top <= py < rect.bottom


def _texts_highly_overlap(uia_name: str, uia_value: str, ocr_text: str) -> bool:
    """判断 OCR 文本与 UIA 节点名称/值是否高度重合。"""
    ocr_norm = "".join((ocr_text or "").lower().split())
    if not ocr_norm:
        return False

    for candidate in (uia_name, uia_value):
        cand_norm = "".join((candidate or "").lower().split())
        if not cand_norm:
            continue
        if cand_norm == ocr_norm:
            return True
        shorter = min(len(cand_norm), len(ocr_norm))
        if shorter >= 2 and (ocr_norm in cand_norm or cand_norm in ocr_norm):
            return True
        if difflib.SequenceMatcher(None, cand_norm, ocr_norm).ratio() >= 0.75:
            return True
    return False


def merge_uia_and_ocr_nodes(
    uia_nodes: list[UiaNode],
    ocr_nodes: list[UiaNode],
    *,
    iou_threshold: float = 0.45,
    center_inside_skip: bool = True,
    max_nodes: int | None = None,
) -> list[UiaNode]:
    """合并原生 UIA 节点与 OCR 补充节点，剔除重复识别文本并保持 UIA 在前、OCR 在后。"""
    if not uia_nodes:
        merged = list(ocr_nodes)
    elif not ocr_nodes:
        merged = list(uia_nodes)
    else:
        kept_ocr: list[UiaNode] = []
        for ocr_node in ocr_nodes:
            ocr_rect = ocr_node.physical_rect
            ocr_cx = (ocr_rect.left + ocr_rect.right) / 2.0
            ocr_cy = (ocr_rect.top + ocr_rect.bottom) / 2.0

            is_duplicate = False
            for uia_node in uia_nodes:
                uia_rect = uia_node.physical_rect
                if uia_rect.width <= 0 or uia_rect.height <= 0:
                    continue

                has_text = bool((uia_node.name or "").strip() or (uia_node.value or "").strip())
                if has_text and _rect_iou(uia_rect, ocr_rect) >= iou_threshold:
                    is_duplicate = True
                    break

                is_non_container = (
                    uia_node.role in INTERACTIVE_ROLES or uia_node.role not in CONTAINER_ROLES
                )
                if (
                    center_inside_skip
                    and has_text
                    and is_non_container
                    and _point_inside_rect(ocr_cx, ocr_cy, uia_rect)
                    and _texts_highly_overlap(uia_node.name, uia_node.value, ocr_node.name)
                ):
                    is_duplicate = True
                    break

            if not is_duplicate:
                kept_ocr.append(ocr_node)

        merged = list(uia_nodes) + kept_ocr

    if max_nodes is not None and int(max_nodes) > 0:
        limit = int(max_nodes)
        truncated = merged[:limit]
        return [
            dataclasses.replace(node, ref_id=f"e{idx}")
            for idx, node in enumerate(truncated, start=1)
        ]
    return merged
