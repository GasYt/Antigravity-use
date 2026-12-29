"""AGYUse 路线 B：模型无关 Live 实时流多后端适配器与增量动作解析器。

仅依赖 Python 3.12 标准库，提供：
1. ``LiveProviderConfig`` 与内置多厂商预设表 ``PROVIDER_PRESETS``；
2. ``IncrementalActionParser``：支持任意碎片化流式 delta 的 NDJSON/多行 JSON 状态机解析器；
3. ``LiveModelClient``：支持 ``openai_compat`` 与 ``gemini`` SSE 流式协议的异步事件客户端。
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, Literal, cast

ProviderKind = Literal["openai_compat", "gemini"]
LiveEventType = Literal["thought", "action", "zoom", "done", "error", "raw"]
StreamTransport = Callable[[str, dict[str, str], dict[str, Any], float], Iterator[str]]

# 已知规范化事件类型集合
_KNOWN_EVENT_TYPES: frozenset[str] = frozenset({"thought", "action", "zoom", "done", "error"})

# 可自动指数退避重试的瞬时 HTTP 状态码集合
_RETRYABLE_HTTP_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})

# 需给出 API Key / 权限排查提示的 HTTP 鉴权状态码集合
_AUTH_HTTP_STATUS_CODES: frozenset[int] = frozenset({401, 403})

# 匹配外部 Markdown 代码围栏标记（仅用于 JSON 对象之外的文本缓冲）
_FENCE_PATTERN = re.compile(r"```[a-zA-Z0-9_-]*")

DEFAULT_LIVE_SYSTEM_PROMPT: str = """你是 AGYUse 桌面控制视觉智能体。请分析当前屏幕截图与任务目标，严格以 NDJSON 格式输出（每行一个独立 JSON 对象，禁止输出任何 Markdown 代码块围栏或额外解释文字）。

坐标规范：
- 所有屏幕坐标均使用 0..1000 归一化坐标（norm_1000），左上角为 (0, 0)，右下角为 (1000, 1000)。

实战规则：
1. 当界面处于 `zoom` 局部特写帧时，输出坐标依然以当前所见画面的 `0..1000` 为准（运行时会自动重映射回全屏）。
2. 每轮最多连续输出 2–4 个高确定性动作后等待最新画面，禁止盲目长连招。
3. 若上一步提示 `screen unchanged`，不要重复盲点同一坐标，先尝试 `zoom` 或换用快捷键/相邻位置。

允许输出的 JSON 对象格式：
1. 简短意图（可选，执行前先说明一步意图）：
   {"type":"thought","text":"简短意图"}
2. 桌面动作（支持 action: click | double_click | right_click | move | drag | scroll | type | type_text_at | key | hotkey | wait | focus_window）：
   {"type":"action","action":"click","x":500,"y":300}
   {"type":"action","action":"type_text_at","x":400,"y":200,"text":"hello","press_enter":true,"clear_before_typing":false}
   {"type":"action","action":"hotkey","keys":["ctrl","f"]}
   {"type":"action","action":"scroll","x":500,"y":500,"direction":"down","magnitude":3}
   {"type":"action","action":"drag","x":100,"y":100,"to_x":400,"to_y":400}
3. 局部高清放大（当目标图标或小字模糊看不清时使用，范围同样为 norm_1000）：
   {"type":"zoom","crop_box":[x1,y1,x2,y2]}
4. 任务完成：
   {"type":"done","summary":"任务完成总结"}
"""

# 内置多厂商 Live 后端预设表
PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "openai": {
        "kind": "openai_compat",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "api_key_envs": ("OPENAI_API_KEY",),
    },
    "gemini": {
        "kind": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "model": "gemini-2.5-flash",
        "api_key_envs": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    },
    "glm": {
        "kind": "openai_compat",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "api_key_envs": ("ZHIPU_API_KEY", "GLM_API_KEY"),
    },
    "kimi": {
        "kind": "openai_compat",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k-vision-preview",
        "api_key_envs": ("MOONSHOT_API_KEY", "KIMI_API_KEY"),
    },
    "qwen": {
        "kind": "openai_compat",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-plus",
        "api_key_envs": ("DASHSCOPE_API_KEY", "QWEN_API_KEY"),
    },
    "deepseek": {
        "kind": "openai_compat",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "api_key_envs": ("DEEPSEEK_API_KEY",),
    },
    "openrouter": {
        "kind": "openai_compat",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "openai/gpt-4o-mini",
        "api_key_envs": ("OPENROUTER_API_KEY",),
    },
    "ollama": {
        "kind": "openai_compat",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:7b",
        "api_key_envs": ("OLLAMA_API_KEY",),
    },
}


@dataclass(frozen=True, slots=True)
class LiveProviderConfig:
    """Live 实时流模型后端连接配置。"""

    kind: ProviderKind = "openai_compat"
    model: str = "gpt-4o-mini"
    base_url: str = "https://api.openai.com/v1"
    api_key: str = ""
    timeout_sec: float = 45.0
    temperature: float = 0.2
    max_tokens: int = 1024
    extra_headers: dict[str, str] = field(default_factory=dict)
    max_retries: int = 2
    retry_backoff_sec: float = 0.6

    @classmethod
    def from_env(cls, preset: str | None = None) -> LiveProviderConfig:
        """从环境变量与内置预设表加载配置。

        优先级：显式参数 ``preset`` 与显式环境变量 ``AGYUSE_LIVE_*`` 优先；
        未设置时按对应预设的常见 API Key 环境变量与默认 URL/模型填充。
        """
        env_provider = os.environ.get("AGYUSE_LIVE_PROVIDER", "").strip()
        env_provider_lower = env_provider.lower()

        if preset is not None:
            preset_key = preset.strip().lower()
            if preset_key not in PROVIDER_PRESETS:
                raise ValueError(f"未知的 Live Provider 预设: {preset}")
            spec = PROVIDER_PRESETS[preset_key]
            kind: ProviderKind = cast(ProviderKind, spec["kind"])
            # 若显式设置 AGYUSE_LIVE_PROVIDER，则覆盖协议类型（或切换预设）
            if env_provider_lower:
                if env_provider_lower in ("openai_compat", "gemini"):
                    kind = cast(ProviderKind, env_provider_lower)
                elif env_provider_lower in PROVIDER_PRESETS:
                    spec = PROVIDER_PRESETS[env_provider_lower]
                    kind = cast(ProviderKind, spec["kind"])
                else:
                    raise ValueError(f"不支持的 AGYUSE_LIVE_PROVIDER: {env_provider}")
        else:
            if env_provider_lower:
                if env_provider_lower in PROVIDER_PRESETS:
                    spec = PROVIDER_PRESETS[env_provider_lower]
                    kind = cast(ProviderKind, spec["kind"])
                elif env_provider_lower == "openai_compat":
                    spec = PROVIDER_PRESETS["openai"]
                    kind = "openai_compat"
                else:
                    raise ValueError(f"不支持的 AGYUSE_LIVE_PROVIDER: {env_provider}")
            else:
                spec = PROVIDER_PRESETS["openai"]
                kind = cast(ProviderKind, spec["kind"])

        base_url = os.environ.get("AGYUSE_LIVE_BASE_URL", "").strip() or str(spec["base_url"])
        model = os.environ.get("AGYUSE_LIVE_MODEL", "").strip() or str(spec["model"])
        api_key = os.environ.get("AGYUSE_LIVE_API_KEY", "").strip()
        if not api_key:
            for key_env in spec["api_key_envs"]:
                candidate = os.environ.get(key_env, "").strip()
                if candidate:
                    api_key = candidate
                    break

        return cls(
            kind=kind,
            model=model,
            base_url=base_url,
            api_key=api_key,
        )


@dataclass(frozen=True, slots=True)
class LiveEvent:
    """增量动作解析器或流式传输产出的结构化事件。"""

    type: LiveEventType
    payload: dict[str, Any]


def _classify_json_payload(obj: dict[str, Any]) -> LiveEvent:
    """将已解析的 JSON 字典归类为标准 LiveEvent。"""
    raw_type = obj.get("type")
    if isinstance(raw_type, str) and raw_type in _KNOWN_EVENT_TYPES:
        return LiveEvent(type=cast(LiveEventType, raw_type), payload=obj)
    if "action" in obj:
        return LiveEvent(type="action", payload=obj)
    return LiveEvent(type="raw", payload=obj)


def _strip_external_fences(text: str) -> str:
    """剥离 JSON 对象外部的 Markdown 代码围栏及首尾空白。"""
    return _FENCE_PATTERN.sub("", text).strip()


class IncrementalActionParser:
    """基于花括号深度与字符串转义状态机的增量 JSON/NDJSON 解析器。

    支持任意碎片化 delta 输入、跨行格式化 JSON、单行 NDJSON 以及混合
    `````json`` / ````` `` 代码块围栏，并在每个完整 JSON 对象闭合瞬间立即产出事件。
    """

    def __init__(self) -> None:
        self._depth: int = 0
        self._in_string: bool = False
        self._escape: bool = False
        self._json_buf: list[str] = []
        self._outside_buf: list[str] = []
        self._emitted_json_count: int = 0

    def feed(self, chunk: str) -> list[LiveEvent]:
        """喂入一段流式文本碎片，立即返回所有新闭合的 LiveEvent。"""
        if not chunk:
            return []

        events: list[LiveEvent] = []
        for ch in chunk:
            if self._depth == 0:
                if ch == "{":
                    # 丢弃前置空白与代码围栏碎片，正式进入 JSON 对象
                    self._outside_buf.clear()
                    self._depth = 1
                    self._in_string = False
                    self._escape = False
                    self._json_buf.append(ch)
                else:
                    self._outside_buf.append(ch)
                continue

            # 当前位于 JSON 对象内部，严格追踪字符串与转义状态
            self._json_buf.append(ch)
            if self._in_string:
                if self._escape:
                    self._escape = False
                elif ch == "\\":
                    self._escape = True
                elif ch == '"':
                    self._in_string = False
            else:
                if ch == '"':
                    self._in_string = True
                elif ch == "{":
                    self._depth += 1
                elif ch == "}":
                    self._depth -= 1
                    if self._depth == 0:
                        raw_obj = "".join(self._json_buf)
                        self._json_buf.clear()
                        events.append(self._parse_complete_object(raw_obj))

        return events

    def flush(self) -> list[LiveEvent]:
        """流结束时清理残余缓冲；若有完整可解析 JSON 则输出，否则丢弃空白或输出 raw。"""
        events: list[LiveEvent] = []

        if self._json_buf:
            residual_json = "".join(self._json_buf).strip()
            self._json_buf.clear()
            if residual_json:
                try:
                    parsed = json.loads(residual_json)
                    if isinstance(parsed, dict):
                        events.append(_classify_json_payload(parsed))
                    else:
                        events.append(LiveEvent(type="raw", payload={"text": residual_json}))
                except json.JSONDecodeError:
                    events.append(LiveEvent(type="raw", payload={"text": residual_json}))

        if self._outside_buf:
            residual_outside = _strip_external_fences("".join(self._outside_buf))
            self._outside_buf.clear()
            # 若流本身曾产出 JSON（如外层被模型包成 JSON 数组），忽略尾部的孤立数组关闭符
            if residual_outside and not (
                self._emitted_json_count > 0 and residual_outside in {"]", ",", "],"}
            ):
                events.append(LiveEvent(type="raw", payload={"text": residual_outside}))

        self._depth = 0
        self._in_string = False
        self._escape = False
        self._emitted_json_count = 0
        return events

    def _parse_complete_object(self, raw_obj: str) -> LiveEvent:
        """解析状态机闭合的单个 JSON 对象文本。"""
        try:
            parsed = json.loads(raw_obj)
        except json.JSONDecodeError as exc:
            return LiveEvent(type="raw", payload={"text": raw_obj, "error": str(exc)})

        if not isinstance(parsed, dict):
            return LiveEvent(type="raw", payload={"text": raw_obj})

        self._emitted_json_count += 1
        return _classify_json_payload(parsed)


def _split_data_uri(value: str, default_mime: str = "image/jpeg") -> tuple[str, str]:
    """拆分 data URI（如 ``data:image/jpeg;base64,xxx``）为 ``(mime_type, base64_data)``。"""
    if value.startswith("data:") and ";base64," in value:
        header, b64_data = value.split(";base64,", 1)
        mime = header[5:] or default_mime
        return mime, b64_data
    return default_mime, value


def _to_data_url(frame_jpeg_b64: str) -> str:
    """将裸 base64 字符串或完整 data URL 标准化为 ``data:image/jpeg;base64,...``。"""
    if frame_jpeg_b64.startswith("data:"):
        return frame_jpeg_b64
    return f"data:image/jpeg;base64,{frame_jpeg_b64}"


def _default_stream_transport(
    url: str,
    headers: dict[str, str],
    body: dict[str, Any],
    timeout_sec: float,
) -> Iterator[str]:
    """默认基于标准库 ``urllib.request.urlopen`` 的 SSE 行流传输实现。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        for raw_line in resp:
            yield raw_line.decode("utf-8", errors="replace").rstrip("\r\n")


def _extract_delta_text(kind: ProviderKind, sse_obj: dict[str, Any]) -> str:
    """从单个 SSE JSON 数据包中提取文本增量内容。"""
    if kind == "openai_compat":
        choices = sse_obj.get("choices")
        if not isinstance(choices, list) or not choices:
            return ""
        first = choices[0]
        if not isinstance(first, dict):
            return ""
        delta = first.get("delta")
        if not isinstance(delta, dict):
            return ""
        # 兼容 DeepSeek / GLM / Qwen / Kimi 等思考型模型的 delta.reasoning_content / reasoning：
        # 不将其拼入 NDJSON 状态机，仅在 delta.content 存在有效文本时提取，保持解析纯净。
        content = delta.get("content")
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            return "".join(parts)
        return ""

    # Gemini SSE: candidates[0].content.parts[*].text
    candidates = sse_obj.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return ""
    first = candidates[0]
    if not isinstance(first, dict):
        return ""
    content_obj = first.get("content")
    if not isinstance(content_obj, dict):
        return ""
    parts = content_obj.get("parts")
    if not isinstance(parts, list):
        return ""
    chunks: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        # 跳过 Gemini 内置思考摘要 part，避免非 JSON 思考文本污染 NDJSON 状态机
        if part.get("thought") is True:
            continue
        text = part.get("text")
        if isinstance(text, str):
            chunks.append(text)
    return "".join(chunks)


def _extract_sse_error(sse_obj: dict[str, Any]) -> str | None:
    """检测 SSE JSON 数据包内嵌的错误对象并提取可读错误信息。"""
    err = sse_obj.get("error")
    if err is None:
        return None
    if isinstance(err, dict):
        msg = err.get("message")
        if isinstance(msg, str) and msg:
            return msg
    return str(err)


def _is_local_base_url(base_url: str) -> bool:
    """判断 base_url 是否指向本机回环地址（如 Ollama / 本地推理服务）。"""
    lower = base_url.strip().lower()
    if not lower:
        return False
    parsed = urllib.parse.urlparse(lower)
    host = (parsed.hostname or "").lower()
    if host in {"127.0.0.1", "localhost", "::1"}:
        return True
    return "127.0.0.1" in lower or "localhost" in lower


def _suggest_api_key_envs(config: LiveProviderConfig) -> tuple[str, ...]:
    """根据当前配置推断建议检查的 API Key 环境变量名列表。"""
    base_lower = config.base_url.strip().lower().rstrip("/")
    for spec in PROVIDER_PRESETS.values():
        preset_url = str(spec["base_url"]).strip().lower().rstrip("/")
        if preset_url and preset_url in base_lower:
            return ("AGYUSE_LIVE_API_KEY", *tuple(str(k) for k in spec["api_key_envs"]))
    if config.kind == "gemini":
        return ("AGYUSE_LIVE_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY")
    return ("AGYUSE_LIVE_API_KEY", "OPENAI_API_KEY")


def _build_missing_api_key_message(config: LiveProviderConfig) -> str:
    """生成非本地端点缺失 API Key 时的中文排查提示。"""
    env_hints = " 或 ".join(_suggest_api_key_envs(config))
    return (
        f"缺少 API Key（当前端点: {config.base_url}，模型: {config.model}）。"
        f"请检查环境变量 {env_hints}，或在 LiveProviderConfig.api_key 中配置有效密钥。"
    )


def _format_http_error(config: LiveProviderConfig, exc: urllib.error.HTTPError) -> tuple[str, bool]:
    """格式化 HTTPError 信息并判断该状态码是否可进行指数退避重试。"""
    err_detail = ""
    try:
        err_detail = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        err_detail = ""
    msg = f"HTTP {exc.code}: {exc.reason}"
    if err_detail:
        msg = f"{msg} - {err_detail}"

    if exc.code in _AUTH_HTTP_STATUS_CODES:
        env_hints = " 或 ".join(_suggest_api_key_envs(config))
        msg = (
            f"{msg}。鉴权失败，请检查环境变量 {env_hints} 或传入的 api_key 是否正确、"
            "未过期且具备该模型权限。"
        )
    return msg, exc.code in _RETRYABLE_HTTP_STATUS_CODES


def _is_retryable_exception(exc: Exception) -> bool:
    """判断非 HTTPError 的传输异常是否属于可重试的瞬时网络错误。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _RETRYABLE_HTTP_STATUS_CODES
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


class LiveModelClient:
    """模型无关的多后端 Live SSE 流式客户端。"""

    def __init__(
        self,
        config: LiveProviderConfig,
        *,
        stream_transport: StreamTransport | None = None,
    ) -> None:
        self.config = config
        self._uses_default_transport = stream_transport is None
        self._stream_transport: StreamTransport = stream_transport or _default_stream_transport

    def build_request(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        frame_jpeg_b64: str | None = None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """构造对应后端协议的 ``(url, headers, body)`` 请求三元组。"""
        if self.config.kind == "openai_compat":
            return self._build_openai_request(
                system_prompt=system_prompt,
                messages=messages,
                frame_jpeg_b64=frame_jpeg_b64,
            )
        if self.config.kind == "gemini":
            return self._build_gemini_request(
                system_prompt=system_prompt,
                messages=messages,
                frame_jpeg_b64=frame_jpeg_b64,
            )
        raise ValueError(f"不支持的 ProviderKind: {self.config.kind}")

    def _build_openai_request(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        frame_jpeg_b64: str | None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """构造 OpenAI Chat Completions 兼容流式请求。"""
        url = f"{self.config.base_url.rstrip('/')}/chat/completions"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self.config.api_key:
            headers["Authorization"] = f"Bearer {self.config.api_key}"
        if self.config.extra_headers:
            headers.update(self.config.extra_headers)

        req_messages: list[dict[str, Any]] = []
        if system_prompt:
            req_messages.append({"role": "system", "content": system_prompt})
        for msg in messages:
            req_messages.append(copy.deepcopy(msg))

        if frame_jpeg_b64:
            image_part = {
                "type": "image_url",
                "image_url": {"url": _to_data_url(frame_jpeg_b64)},
            }
            last_user_idx = self._find_last_user_index(req_messages)
            if last_user_idx is None:
                req_messages.append({"role": "user", "content": [image_part]})
            else:
                target_msg = req_messages[last_user_idx]
                content = target_msg.get("content")
                if isinstance(content, list):
                    content.append(image_part)
                elif isinstance(content, str):
                    parts: list[dict[str, Any]] = []
                    if content:
                        parts.append({"type": "text", "text": content})
                    parts.append(image_part)
                    target_msg["content"] = parts
                else:
                    target_msg["content"] = [image_part]

        body: dict[str, Any] = {
            "model": self.config.model,
            "messages": req_messages,
            "stream": True,
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
        }
        return url, headers, body

    def _build_gemini_request(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        frame_jpeg_b64: str | None,
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """构造 Gemini ``streamGenerateContent?alt=sse`` 流式请求。"""
        model_id = self.config.model.removeprefix("models/")
        url = f"{self.config.base_url.rstrip('/')}/models/{model_id}:streamGenerateContent?alt=sse"
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self.config.api_key:
            headers["x-goog-api-key"] = self.config.api_key
        if self.config.extra_headers:
            headers.update(self.config.extra_headers)

        system_texts: list[str] = [system_prompt] if system_prompt else []
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = str(msg.get("role", "user")).lower()
            if role == "system":
                sys_content = msg.get("content")
                if isinstance(sys_content, str) and sys_content:
                    system_texts.append(sys_content)
                continue

            gemini_role = "model" if role in {"assistant", "model"} else "user"
            if isinstance(msg.get("parts"), list):
                contents.append({"role": gemini_role, "parts": copy.deepcopy(msg["parts"])})
                continue

            parts = self._convert_openai_content_to_gemini_parts(msg.get("content"))
            contents.append({"role": gemini_role, "parts": parts})

        if frame_jpeg_b64:
            mime_type, pure_b64 = _split_data_uri(frame_jpeg_b64, default_mime="image/jpeg")
            inline_part = {"inlineData": {"mimeType": mime_type, "data": pure_b64}}
            last_user_idx = self._find_last_user_index(contents)
            if last_user_idx is None:
                contents.append({"role": "user", "parts": [inline_part]})
            else:
                contents[last_user_idx]["parts"].append(inline_part)

        body: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": self.config.temperature,
                "maxOutputTokens": self.config.max_tokens,
            },
        }
        if system_texts:
            body["systemInstruction"] = {
                "parts": [{"text": "\n".join(system_texts)}],
            }
        return url, headers, body

    @staticmethod
    def _find_last_user_index(messages: list[dict[str, Any]]) -> int | None:
        """查找消息列表中最后一条 ``user`` 角色消息的索引。"""
        for idx in range(len(messages) - 1, -1, -1):
            if str(messages[idx].get("role", "")).lower() == "user":
                return idx
        return None

    @staticmethod
    def _convert_openai_content_to_gemini_parts(content: Any) -> list[dict[str, Any]]:
        """将 OpenAI 风格的文本或多模态内容列表转换为 Gemini ``parts`` 列表。"""
        if isinstance(content, str):
            return [{"text": content}] if content else []
        if not isinstance(content, list):
            return []

        parts: list[dict[str, Any]] = []
        for item in content:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "text":
                text = item.get("text")
                if isinstance(text, str):
                    parts.append({"text": text})
            elif item_type == "image_url":
                img_obj = item.get("image_url")
                if isinstance(img_obj, dict) and isinstance(img_obj.get("url"), str):
                    mime_type, pure_b64 = _split_data_uri(img_obj["url"], default_mime="image/jpeg")
                    parts.append({"inlineData": {"mimeType": mime_type, "data": pure_b64}})
        return parts

    async def stream_events(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        frame_jpeg_b64: str | None = None,
    ) -> AsyncIterator[LiveEvent]:
        """异步发起请求并实时解析 SSE 增量文本，持续产出 ``LiveEvent``。"""
        if (
            self._uses_default_transport
            and not self.config.api_key.strip()
            and not _is_local_base_url(self.config.base_url)
        ):
            yield LiveEvent(
                type="error",
                payload={"message": _build_missing_api_key_message(self.config)},
            )
            return

        try:
            url, headers, body = self.build_request(
                system_prompt=system_prompt,
                messages=messages,
                frame_jpeg_b64=frame_jpeg_b64,
            )
        except Exception as exc:
            yield LiveEvent(type="error", payload={"message": f"构造请求失败: {exc}"})
            return

        loop = asyncio.get_running_loop()
        max_retries = max(0, int(self.config.max_retries))
        emitted_any_event = False

        for attempt in range(max_retries + 1):
            queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
            cancel_event = threading.Event()

            def _put_safe(
                item: tuple[str, Any],
                target_queue: asyncio.Queue[tuple[str, Any]] = queue,
            ) -> None:
                try:
                    loop.call_soon_threadsafe(target_queue.put_nowait, item)
                except RuntimeError:
                    # 事件循环已关闭时静默退出
                    pass

            def _worker(
                stop_event: threading.Event = cancel_event,
                emit: Callable[[tuple[str, Any]], None] = _put_safe,
            ) -> None:
                try:
                    for line in self._stream_transport(url, headers, body, self.config.timeout_sec):
                        if stop_event.is_set():
                            break
                        emit(("line", line))
                except urllib.error.HTTPError as exc:
                    msg, retryable = _format_http_error(self.config, exc)
                    emit(("error", (msg, retryable)))
                except Exception as exc:
                    msg = str(exc) or type(exc).__name__
                    emit(("error", (msg, _is_retryable_exception(exc))))
                finally:
                    emit(("eof", None))

            worker = threading.Thread(target=_worker, name="agyuse-live-sse", daemon=True)
            worker.start()

            parser = IncrementalActionParser()
            should_retry = False
            try:
                while True:
                    item_kind, item_val = await queue.get()
                    if item_kind == "error":
                        err_msg, retryable = item_val
                        if not emitted_any_event and retryable and attempt < max_retries:
                            should_retry = True
                            break
                        yield LiveEvent(type="error", payload={"message": str(err_msg)})
                        return
                    if item_kind == "eof":
                        break

                    # 剥离可能存在的 UTF-8 BOM 及首尾空白
                    line = str(item_val).lstrip("\ufeff").strip()
                    if not line:
                        continue
                    # 明确跳过 SSE 注释心跳行（如 `: keep-alive`、`: OPENROUTER PROCESSING`）
                    if line.startswith(":"):
                        continue
                    if not line.startswith("data:"):
                        continue

                    # 兼容 `data:{...}` 无空格及 `data:   {...}` 多空格格式
                    data_str = line[5:].lstrip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        cancel_event.set()
                        break

                    try:
                        sse_obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        emitted_any_event = True
                        yield LiveEvent(type="raw", payload={"text": data_str})
                        continue

                    if not isinstance(sse_obj, dict):
                        continue

                    sse_err = _extract_sse_error(sse_obj)
                    if sse_err is not None:
                        emitted_any_event = True
                        yield LiveEvent(type="error", payload={"message": sse_err, "raw": sse_obj})
                        cancel_event.set()
                        return

                    delta_text = _extract_delta_text(self.config.kind, sse_obj)
                    if delta_text:
                        for ev in parser.feed(delta_text):
                            emitted_any_event = True
                            yield ev

                if not should_retry:
                    for ev in parser.flush():
                        emitted_any_event = True
                        yield ev
                    return
            finally:
                cancel_event.set()

            if should_retry:
                backoff_sec = max(0.0, float(self.config.retry_backoff_sec)) * (2**attempt)
                if backoff_sec > 0:
                    await asyncio.sleep(backoff_sec)
                continue
