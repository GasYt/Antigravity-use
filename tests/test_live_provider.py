"""路线 B：多后端 Live 流式适配器与增量动作解析器单元测试。"""

from __future__ import annotations

import asyncio
import io
import json
import threading
import urllib.error
from collections.abc import Iterator
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from agyuse.live_provider import (
    DEFAULT_LIVE_SYSTEM_PROMPT,
    PROVIDER_PRESETS,
    IncrementalActionParser,
    LiveEvent,
    LiveModelClient,
    LiveProviderConfig,
)


@pytest.mark.unit
def test_default_prompt_and_presets_contract() -> None:
    """验证系统提示词实战规则、配置默认值与 8 大内置预设表完整存在。"""
    assert "NDJSON" in DEFAULT_LIVE_SYSTEM_PROMPT
    assert "norm_1000" in DEFAULT_LIVE_SYSTEM_PROMPT
    assert "crop_box" in DEFAULT_LIVE_SYSTEM_PROMPT
    assert "zoom" in DEFAULT_LIVE_SYSTEM_PROMPT
    assert "2–4" in DEFAULT_LIVE_SYSTEM_PROMPT
    assert "screen unchanged" in DEFAULT_LIVE_SYSTEM_PROMPT

    default_cfg = LiveProviderConfig()
    assert default_cfg.max_retries == 2
    assert default_cfg.retry_backoff_sec == pytest.approx(0.6)

    expected_presets = {
        "openai",
        "gemini",
        "glm",
        "kimi",
        "qwen",
        "deepseek",
        "openrouter",
        "ollama",
    }
    assert expected_presets.issubset(set(PROVIDER_PRESETS.keys()))
    assert PROVIDER_PRESETS["ollama"]["base_url"] == "http://127.0.0.1:11434/v1"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("preset", "env_key", "expected_kind", "expected_url_part"),
    [
        ("openai", "OPENAI_API_KEY", "openai_compat", "api.openai.com/v1"),
        ("gemini", "GEMINI_API_KEY", "gemini", "generativelanguage.googleapis.com"),
        ("gemini", "GOOGLE_API_KEY", "gemini", "generativelanguage.googleapis.com"),
        ("glm", "ZHIPU_API_KEY", "openai_compat", "open.bigmodel.cn/api/paas/v4"),
        ("kimi", "MOONSHOT_API_KEY", "openai_compat", "api.moonshot.cn/v1"),
        ("qwen", "DASHSCOPE_API_KEY", "openai_compat", "dashscope.aliyuncs.com/compatible-mode/v1"),
        ("deepseek", "DEEPSEEK_API_KEY", "openai_compat", "api.deepseek.com/v1"),
        ("openrouter", "OPENROUTER_API_KEY", "openai_compat", "openrouter.ai/api/v1"),
        ("ollama", "OLLAMA_API_KEY", "openai_compat", "127.0.0.1:11434/v1"),
    ],
)
def test_from_env_presets_and_api_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
    preset: str,
    env_key: str,
    expected_kind: str,
    expected_url_part: str,
) -> None:
    """验证各预设对应的默认 URL、协议类型及常见 API Key 环境变量回退逻辑。"""
    for name in (
        "AGYUSE_LIVE_PROVIDER",
        "AGYUSE_LIVE_BASE_URL",
        "AGYUSE_LIVE_API_KEY",
        "AGYUSE_LIVE_MODEL",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "ZHIPU_API_KEY",
        "GLM_API_KEY",
        "MOONSHOT_API_KEY",
        "KIMI_API_KEY",
        "DASHSCOPE_API_KEY",
        "QWEN_API_KEY",
        "DEEPSEEK_API_KEY",
        "OPENROUTER_API_KEY",
        "OLLAMA_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.setenv(env_key, f"secret-{preset}")
    cfg = LiveProviderConfig.from_env(preset=preset)
    assert cfg.kind == expected_kind
    assert expected_url_part in cfg.base_url
    assert cfg.api_key == f"secret-{preset}"
    assert cfg.model


@pytest.mark.unit
def test_from_env_explicit_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证 AGYUSE_LIVE_* 显式环境变量优先覆盖预设与厂商 Key。"""
    monkeypatch.setenv("ZHIPU_API_KEY", "zhipu-fallback")
    monkeypatch.setenv("AGYUSE_LIVE_PROVIDER", "gemini")
    monkeypatch.setenv("AGYUSE_LIVE_BASE_URL", "https://proxy.example.com/v1beta")
    monkeypatch.setenv("AGYUSE_LIVE_API_KEY", "explicit-key")
    monkeypatch.setenv("AGYUSE_LIVE_MODEL", "gemini-2.5-pro")

    cfg = LiveProviderConfig.from_env(preset="glm")
    assert cfg.kind == "gemini"
    assert cfg.base_url == "https://proxy.example.com/v1beta"
    assert cfg.api_key == "explicit-key"
    assert cfg.model == "gemini-2.5-pro"

    monkeypatch.delenv("AGYUSE_LIVE_PROVIDER")
    with pytest.raises(ValueError, match="未知的 Live Provider 预设"):
        LiveProviderConfig.from_env(preset="unknown_vendor")


@pytest.mark.unit
def test_incremental_parser_fragmented_ndjson_fences_and_escapes() -> None:
    """验证任意碎片化输入、代码块围栏、跨行 JSON、字符串转义及隐式 action 分类。"""
    parser = IncrementalActionParser()
    stream_text = (
        "```json\n"
        '{"type":"thought","text":"准备点击 {图标} \\"保存\\""}\n'
        "{\n"
        '  "action": "type_text_at",\n'
        '  "x": 320,\n'
        '  "y": 480,\n'
        '  "text": "```inline_fence``` \\\\ path"\n'
        "}\n"
        '{"type":"zoom","crop_box":[100,200,300,400]}\n'
        '{"type":"done","summary":"已完成"}\n'
        "```\n"
    )

    # 每次只喂 3 个字符，极端测试碎片化重组与立即闭合产出
    collected: list[LiveEvent] = []
    for idx in range(0, len(stream_text), 3):
        collected.extend(parser.feed(stream_text[idx : idx + 3]))

    # 最后一个闭合花括号结束后应已产出 4 个事件，flush 应丢弃尾部围栏与空白
    assert len(collected) == 4
    assert parser.flush() == []

    assert collected[0].type == "thought"
    assert collected[0].payload["text"] == '准备点击 {图标} "保存"'

    # 省略 type 但包含 action 时自动归类为 action
    assert collected[1].type == "action"
    assert collected[1].payload["action"] == "type_text_at"
    assert collected[1].payload["text"] == "```inline_fence``` \\ path"

    assert collected[2] == LiveEvent(type="zoom", payload={"type": "zoom", "crop_box": [100, 200, 300, 400]})
    assert collected[3] == LiveEvent(type="done", payload={"type": "done", "summary": "已完成"})


@pytest.mark.unit
def test_incremental_parser_flush_residual_behaviors() -> None:
    """验证流结束 flush 对残余未闭合 JSON、纯空白及纯文本 raw 的处理。"""
    parser = IncrementalActionParser()
    assert parser.feed('{"type":"thought","text":"断掉的') == []
    flushed = parser.flush()
    assert len(flushed) == 1
    assert flushed[0].type == "raw"
    assert "断掉的" in flushed[0].payload["text"]

    # flush 后状态已重置，可继续复用
    assert parser.feed("   \n```  \n") == []
    assert parser.flush() == []

    assert parser.feed("纯文本无法解析响应") == []
    raw_events = parser.flush()
    assert raw_events == [LiveEvent(type="raw", payload={"text": "纯文本无法解析响应"})]


@pytest.mark.unit
def test_build_request_openai_and_gemini() -> None:
    """验证 OpenAI 兼容端点与 Gemini 端点的请求 URL、请求头及多模态图片载荷。"""
    openai_cfg = LiveProviderConfig(
        kind="openai_compat",
        model="gpt-4o",
        base_url="https://api.openai.com/v1/",
        api_key="sk-test",
        extra_headers={"X-Custom": "1"},
    )
    openai_client = LiveModelClient(openai_cfg)
    history = [
        {"role": "user", "content": "第一步"},
        {"role": "assistant", "content": '{"type":"done","summary":"ok"}'},
        {"role": "user", "content": "第二步"},
    ]
    url, headers, body = openai_client.build_request(
        system_prompt="SYS",
        messages=history,
        frame_jpeg_b64="QUJD",
    )
    assert url == "https://api.openai.com/v1/chat/completions"
    assert headers["Authorization"] == "Bearer sk-test"
    assert headers["X-Custom"] == "1"
    assert body["stream"] is True
    assert body["messages"][0] == {"role": "system", "content": "SYS"}
    # 第一条历史 user 消息不变，仅最后一条 user 消息附带图片
    assert body["messages"][1]["content"] == "第一步"
    assert body["messages"][3]["content"] == [
        {"type": "text", "text": "第二步"},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}},
    ]

    # 无 api_key（如 Ollama）不应设置 Authorization 头
    ollama_client = LiveModelClient(LiveProviderConfig(kind="openai_compat", base_url="http://127.0.0.1:11434/v1"))
    _, ollama_headers, _ = ollama_client.build_request(system_prompt="", messages=[{"role": "user", "content": "hi"}])
    assert "Authorization" not in ollama_headers

    gemini_cfg = LiveProviderConfig(
        kind="gemini",
        model="gemini-2.5-flash",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="gk-test",
    )
    gemini_client = LiveModelClient(gemini_cfg)
    g_url, g_headers, g_body = gemini_client.build_request(
        system_prompt="G-SYS",
        messages=history,
        frame_jpeg_b64="QUJD",
    )
    assert (
        g_url
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
    )
    assert g_headers["x-goog-api-key"] == "gk-test"
    assert g_body["systemInstruction"] == {"parts": [{"text": "G-SYS"}]}
    assert g_body["contents"][1]["role"] == "model"
    assert g_body["contents"][2]["parts"] == [
        {"text": "第二步"},
        {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}},
    ]


@pytest.mark.unit
def test_stream_events_openai_and_gemini_sse_mock() -> None:
    """验证 OpenAI 与 Gemini SSE 流式 delta 实时解析产出顺序。"""
    openai_chunks = [
        '{"type":"thought","t',
        'ext":"看屏幕"}\n{"action":"cl',
        'ick","x":123,"y":456}\n{"type":"done","summary":"ok"}',
    ]

    def fake_openai_transport(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        yield ": keep-alive"
        for text in openai_chunks:
            yield "data: " + json.dumps({"choices": [{"delta": {"content": text}}]})
        yield "data: [DONE]"

    async def collect_openai() -> list[LiveEvent]:
        client = LiveModelClient(
            LiveProviderConfig(kind="openai_compat", api_key="k"),
            stream_transport=fake_openai_transport,
        )
        return [
            ev
            async for ev in client.stream_events(
                system_prompt="sys",
                messages=[{"role": "user", "content": "go"}],
            )
        ]

    o_events = asyncio.run(collect_openai())
    assert [e.type for e in o_events] == ["thought", "action", "done"]
    assert o_events[1].payload == {"action": "click", "x": 123, "y": 456}

    def fake_gemini_transport(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        # 含 Gemini 原生 thought 摘要片段，应自动跳过以免干扰 NDJSON
        yield "data: " + json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "internal thinking...", "thought": True},
                                {"text": '```json\n{"type":"zoom","crop_box":[10,10,200,200]}\n'},
                            ]
                        }
                    }
                ]
            }
        )
        yield "data: " + json.dumps(
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": '{"type":"done","summary":"done"}\n```'},
                            ]
                        }
                    }
                ]
            }
        )

    async def collect_gemini() -> list[LiveEvent]:
        client = LiveModelClient(
            LiveProviderConfig(kind="gemini", api_key="gk"),
            stream_transport=fake_gemini_transport,
        )
        return [
            ev
            async for ev in client.stream_events(
                system_prompt="sys",
                messages=[{"role": "user", "content": "go"}],
            )
        ]

    g_events = asyncio.run(collect_gemini())
    assert [e.type for e in g_events] == ["zoom", "done"]


@pytest.mark.unit
def test_stream_events_error_handling() -> None:
    """验证网络异常与 SSE 内嵌 error 均转换为 error 事件而非抛出崩溃。"""

    def failing_transport(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        raise urllib.error.URLError("connection refused")
        yield ""  # pragma: no cover

    async def run_fail() -> list[LiveEvent]:
        client = LiveModelClient(
            LiveProviderConfig(max_retries=0),
            stream_transport=failing_transport,
        )
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    events = asyncio.run(run_fail())
    assert len(events) == 1
    assert events[0].type == "error"
    assert "connection refused" in events[0].payload["message"]


@pytest.mark.unit
def test_sse_relay_compat_and_reasoning_content_isolation() -> None:
    """验证中转站无空格/多空格 data:、心跳注释行及国产思考模型 reasoning_content 隔离。"""

    def relay_transport(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        yield "\ufeff: keep-alive"
        yield ": OPENROUTER PROCESSING"
        yield "event: message"
        # 思考型模型（DeepSeek / GLM / Qwen / Kimi）先输出大量含特殊花括号的 reasoning_content
        yield "data:" + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": '{"broken_thought": "内部推理不应该进入状态机',
                            "content": None,
                        }
                    }
                ]
            }
        )
        yield "data:   " + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": "继续长段落推理，包含 } 括号也不应影响后续解析",
                            "content": "",
                        }
                    }
                ]
            }
        )
        # data: 后无空格且仅包含纯净 delta.content
        yield "data:" + json.dumps(
            {"choices": [{"delta": {"content": '{"type":"thought","text":"定位按钮"}\n'}}]}
        )
        # data: 后多空格且同时携带 reasoning_content 与 content
        yield "data:    " + json.dumps(
            {
                "choices": [
                    {
                        "delta": {
                            "reasoning_content": "多余思考片段",
                            "content": '{"type":"action","action":"click","x":250,"y":600}\n',
                        }
                    }
                ]
            }
        )
        yield "data:" + json.dumps(
            {"choices": [{"delta": {"content": '{"type":"done","summary":"完成"}'}}]}
        )
        yield "data:[DONE]"

    async def collect() -> list[LiveEvent]:
        client = LiveModelClient(
            LiveProviderConfig(kind="openai_compat", base_url="https://api.deepseek.com/v1"),
            stream_transport=relay_transport,
        )
        return [
            ev
            async for ev in client.stream_events(
                system_prompt="sys",
                messages=[{"role": "user", "content": "click"}],
            )
        ]

    events = asyncio.run(collect())
    assert events == [
        LiveEvent(type="thought", payload={"type": "thought", "text": "定位按钮"}),
        LiveEvent(type="action", payload={"type": "action", "action": "click", "x": 250, "y": 600}),
        LiveEvent(type="done", payload={"type": "done", "summary": "完成"}),
    ]


@pytest.mark.unit
def test_stream_events_retry_on_transient_errors_and_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证未产出事件前的瞬时错误自动指数退避重试成功与耗尽报错逻辑。"""
    sleep_calls: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleep_calls.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    def make_http_error(code: int, reason: str, body: str) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            url="https://api.openai.com/v1/chat/completions",
            code=code,
            msg=reason,
            hdrs=Message(),
            fp=io.BytesIO(body.encode("utf-8")),
        )

    # 场景 1：前两次分别遇到 HTTP 429 与 TimeoutError，第三次成功产出事件
    attempt_count = 0

    def flaky_then_ok(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        nonlocal attempt_count
        attempt_count += 1
        if attempt_count == 1:
            raise make_http_error(429, "Too Many Requests", "rate limit")
        if attempt_count == 2:
            raise TimeoutError("read timed out")
        yield ": keep-alive"
        yield 'data: {"choices":[{"delta":{"content":"{\\"type\\":\\"done\\",\\"summary\\":\\"recovered\\"}"}}]}'
        yield "data: [DONE]"

    async def run_recover() -> list[LiveEvent]:
        cfg = LiveProviderConfig(api_key="sk-ok", max_retries=2, retry_backoff_sec=0.5)
        client = LiveModelClient(cfg, stream_transport=flaky_then_ok)
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    recovered_events = asyncio.run(run_recover())
    assert attempt_count == 3
    assert sleep_calls == [pytest.approx(0.5), pytest.approx(1.0)]
    assert recovered_events == [LiveEvent(type="done", payload={"type": "done", "summary": "recovered"})]

    # 场景 2：持续返回 HTTP 503，重试耗尽后返回 error 事件
    sleep_calls.clear()
    exhausted_attempts = 0

    def always_503(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        nonlocal exhausted_attempts
        exhausted_attempts += 1
        raise make_http_error(503, "Service Unavailable", "upstream busy")
        yield ""  # pragma: no cover

    async def run_exhausted() -> list[LiveEvent]:
        cfg = LiveProviderConfig(api_key="sk-ok", max_retries=2, retry_backoff_sec=0.25)
        client = LiveModelClient(cfg, stream_transport=always_503)
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    exhausted_events = asyncio.run(run_exhausted())
    assert exhausted_attempts == 3
    assert sleep_calls == [pytest.approx(0.25), pytest.approx(0.5)]
    assert len(exhausted_events) == 1
    assert exhausted_events[0].type == "error"
    assert "HTTP 503" in exhausted_events[0].payload["message"]

    # 场景 3：已经产出业务事件后断流，不再触发重试（防止重复执行动作）
    sleep_calls.clear()
    partial_attempts = 0

    def emit_then_drop(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        nonlocal partial_attempts
        partial_attempts += 1
        yield 'data: {"choices":[{"delta":{"content":"{\\"type\\":\\"thought\\",\\"text\\":\\"step1\\"}\\n"}}]}'
        raise urllib.error.URLError("stream reset")

    async def run_partial() -> list[LiveEvent]:
        cfg = LiveProviderConfig(api_key="sk-ok", max_retries=2, retry_backoff_sec=0.5)
        client = LiveModelClient(cfg, stream_transport=emit_then_drop)
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    partial_events = asyncio.run(run_partial())
    assert partial_attempts == 1
    assert sleep_calls == []
    assert [e.type for e in partial_events] == ["thought", "error"]
    assert "stream reset" in partial_events[1].payload["message"]


@pytest.mark.unit
def test_missing_api_key_precheck_and_auth_error_hints() -> None:
    """验证缺失 API Key 提前中文提示，同时不阻断自定义传输与本地端点，并加强 401/403 提示。"""
    # 1. 非本地预设 + 默认真实网络传输 + 空 api_key -> 提前友好报错
    remote_no_key = LiveModelClient(
        LiveProviderConfig(
            kind="openai_compat",
            base_url="https://api.deepseek.com/v1",
            model="deepseek-chat",
            api_key="",
        )
    )

    async def run_precheck() -> list[LiveEvent]:
        return [ev async for ev in remote_no_key.stream_events(system_prompt="s", messages=[])]

    precheck_events = asyncio.run(run_precheck())
    assert len(precheck_events) == 1
    assert precheck_events[0].type == "error"
    msg = precheck_events[0].payload["message"]
    assert "AGYUSE_LIVE_API_KEY" in msg
    assert "DEEPSEEK_API_KEY" in msg

    # 2. HTTP 401/403 不可重试且返回清晰中文排查提示
    auth_attempts = 0

    def transport_401(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        nonlocal auth_attempts
        auth_attempts += 1
        raise urllib.error.HTTPError(
            url="https://openrouter.ai/api/v1/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=Message(),
            fp=io.BytesIO(b"invalid key"),
        )
        yield ""  # pragma: no cover

    async def run_401() -> list[LiveEvent]:
        cfg = LiveProviderConfig(
            kind="openai_compat",
            base_url="https://openrouter.ai/api/v1",
            api_key="",
            max_retries=2,
            retry_backoff_sec=0.1,
        )
        client = LiveModelClient(cfg, stream_transport=transport_401)
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    auth_events = asyncio.run(run_401())
    assert auth_attempts == 1
    assert len(auth_events) == 1
    assert auth_events[0].type == "error"
    assert "HTTP 401" in auth_events[0].payload["message"]
    assert "AGYUSE_LIVE_API_KEY" in auth_events[0].payload["message"]
    assert "OPENROUTER_API_KEY" in auth_events[0].payload["message"]

    # 3. 本地端点（localhost / 127.0.0.1）即使 api_key 为空也不会被提前拦截
    def transport_403(
        _url: str,
        _headers: dict[str, str],
        _body: dict[str, Any],
        _timeout: float,
    ) -> Iterator[str]:
        raise urllib.error.HTTPError(
            url="https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse",
            code=403,
            msg="Forbidden",
            hdrs=Message(),
            fp=io.BytesIO(b"permission denied"),
        )
        yield ""  # pragma: no cover

    async def run_403() -> list[LiveEvent]:
        cfg = LiveProviderConfig(
            kind="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            api_key="bad-key",
            max_retries=2,
            retry_backoff_sec=0.1,
        )
        client = LiveModelClient(cfg, stream_transport=transport_403)
        return [ev async for ev in client.stream_events(system_prompt="s", messages=[])]

    auth_403_events = asyncio.run(run_403())
    assert len(auth_403_events) == 1
    assert auth_403_events[0].type == "error"
    assert "HTTP 403" in auth_403_events[0].payload["message"]
    assert "GEMINI_API_KEY" in auth_403_events[0].payload["message"]


@pytest.mark.unit
def test_default_urllib_transport_against_local_sse_server() -> None:
    """使用本地临时 SSE HTTP 服务验证默认 urllib.request 传输闭环。"""

    class _SSEHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            lines = [
                'data: {"choices":[{"delta":{"content":"{\\"type\\":\\"thought\\",\\"text\\":\\"hi\\"}\\n"}}]}\n\n',
                'data: {"choices":[{"delta":{"content":"{\\"type\\":\\"done\\",\\"summary\\":\\"ok\\"}"}}]}\n\n',
                "data: [DONE]\n\n",
            ]
            for line in lines:
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _SSEHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        cfg = LiveProviderConfig(
            kind="openai_compat",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="local-key",
            timeout_sec=5.0,
        )
        client = LiveModelClient(cfg)

        async def collect() -> list[LiveEvent]:
            return [
                ev
                async for ev in client.stream_events(
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "test"}],
                    frame_jpeg_b64="AAAA",
                )
            ]

        events = asyncio.run(collect())
        assert events == [
            LiveEvent(type="thought", payload={"type": "thought", "text": "hi"}),
            LiveEvent(type="done", payload={"type": "done", "summary": "ok"}),
        ]

        # 验证本地端点即使 api_key 为空，使用默认真实网络传输也不会被提前拦截
        local_no_key_client = LiveModelClient(
            LiveProviderConfig(
                kind="openai_compat",
                base_url=f"http://127.0.0.1:{port}/v1",
                api_key="",
                timeout_sec=5.0,
            )
        )

        async def collect_no_key() -> list[LiveEvent]:
            return [
                ev
                async for ev in local_no_key_client.stream_events(
                    system_prompt="sys",
                    messages=[{"role": "user", "content": "test"}],
                )
            ]

        assert asyncio.run(collect_no_key()) == events
    finally:
        server.shutdown()
        server.server_close()
