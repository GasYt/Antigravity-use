"""路线 B：LiveRuntime 核心状态机、流式调度、安全护栏与 CLI 入口纯内存单元测试。"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import types
from dataclasses import dataclass
from typing import Any

from agyuse.executor import ActionRequest
from agyuse.live_runtime import (
    LiveRuntime,
    LiveSessionConfig,
    LiveSessionSummary,
    build_arg_parser,
    main,
)


@dataclass
class _StubFrame:
    """内存模拟屏幕帧，严格匹配 LiveFrame 契约。"""

    seq: int
    timestamp: float = 0.0
    target: str = "screen"
    jpeg_bytes: bytes = b"fake-jpeg"
    width: int = 1280
    height: int = 720
    diff_ratio: float = 0.1
    reason: str = "initial"
    title: str = "Desktop"
    crop_box: list[float] | None = None

    @property
    def base64_jpeg(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")


@dataclass
class _StubEvent:
    """内存模拟流式模型事件，匹配 LiveEvent 契约。"""

    type: str
    payload: dict[str, Any]


class _StubCapture:
    """内存模拟屏幕采帧流，匹配 LiveScreenStream 契约。"""

    def __init__(self) -> None:
        self.started = 0
        self.stopped = 0
        self.force_requests = 0
        self.capture_calls: list[tuple[str, list[float] | None]] = []
        self.next_calls: int = 0
        self._seq = 0
        self.latest: _StubFrame | None = None

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def capture_once(self, reason: str = "forced", crop_box: list[float] | None = None) -> _StubFrame:
        self._seq += 1
        self.capture_calls.append((reason, crop_box))
        frame = _StubFrame(
            seq=self._seq,
            reason=reason,
            crop_box=crop_box,
            jpeg_bytes=f"frame-{self._seq}-{reason}".encode("utf-8"),
        )
        self.latest = frame
        return frame

    def get_latest_frame(self) -> _StubFrame | None:
        return self.latest

    def request_force_frame(self) -> None:
        self.force_requests += 1

    async def next_frame(self, timeout: float | None = None) -> _StubFrame | None:
        self.next_calls += 1
        self._seq += 1
        frame = _StubFrame(
            seq=self._seq,
            reason="changed",
            jpeg_bytes=f"frame-{self._seq}-next".encode("utf-8"),
        )
        self.latest = frame
        return frame

    def stats(self) -> dict[str, Any]:
        return {"seq": self._seq, "force_requests": self.force_requests}


class _StubObserver:
    """内存模拟 Observer，返回新鲜 observation_id 与精简 UIA 摘要。"""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._seq = 0

    def observe(self, **kwargs: Any) -> tuple[dict[str, Any], None]:
        self._seq += 1
        self.calls.append(kwargs)
        return (
            {
                "observation_id": f"obs-{self._seq}",
                "target": kwargs.get("target", "screen"),
                "window": "notepad.exe (hwnd:101) Untitled",
                "uia": f"[n1] Button '确定' #(500,300) turn={self._seq}",
            },
            None,
        )


class _StubFailsafe:
    """内存模拟 Failsafe 监控器。"""

    def __init__(self, tripped: bool = False) -> None:
        self.tripped = tripped

    def is_tripped(self) -> bool:
        return self.tripped


class _StubHUD:
    """内存模拟桌面 HUD。"""

    def __init__(self) -> None:
        self.shown: list[str] = []
        self.updates: list[str] = []
        self.released = 0

    def show(self, text: str = "") -> None:
        self.shown.append(text)

    def update_status(self, text: str) -> None:
        self.updates.append(text)

    def release(self) -> None:
        self.released += 1


class _StubExecutor:
    """内存模拟执行器（同时支持 ActionExecutor 的 req 签名校验）。"""

    def __init__(self, handler: Any = None) -> None:
        self.calls: list[tuple[str, ActionRequest, str, bool]] = []
        self._handler = handler

    def execute_action(
        self,
        observation_id: str,
        req: ActionRequest,
        allow_focus_change: bool = False,
        observe_after: bool = False,
        include_screenshot: bool = False,
        background_mode: str = "auto",
        safety_acknowledgement: bool = False,
    ) -> tuple[dict[str, Any], None]:
        self.calls.append((observation_id, req, background_mode, allow_focus_change))
        if self._handler is not None:
            return self._handler(observation_id, req, len(self.calls)), None
        return {"ok": True, "action": req.action, "mode": "bg"}, None


class _ScriptedClient:
    """按轮次脚本化吐出流式事件的内存模型客户端。"""

    def __init__(self, turn_scripts: list[Any]) -> None:
        self._scripts = list(turn_scripts)
        self.requests: list[dict[str, Any]] = []

    async def stream_events(
        self,
        *,
        system_prompt: str,
        messages: list[dict[str, Any]],
        frame_jpeg_b64: str | None = None,
    ):
        turn_idx = len(self.requests)
        self.requests.append(
            {
                "system_prompt": system_prompt,
                "messages": [dict(m) for m in messages],
                "frame_jpeg_b64": frame_jpeg_b64,
            }
        )
        script = self._scripts[turn_idx]
        events = script(self.requests[-1]) if callable(script) else script
        for ev in events:
            await asyncio.sleep(0)
            yield ev


def test_stream_multiple_actions_and_done() -> None:
    """多步流式动作边收边执行，完成后触发 request_force_frame 并清理资源。"""
    capture = _StubCapture()
    observer = _StubObserver()
    hud = _StubHUD()
    failsafe = _StubFailsafe()
    executor = _StubExecutor()
    dispatched: list[dict[str, Any]] = []

    client = _ScriptedClient(
        [
            [
                _StubEvent("thought", {"text": "准备点击输入框并输入内容"}),
                _StubEvent("action", {"action": "click", "x": 320, "y": 240}),
                _StubEvent("action", {"action": "type", "text": "hello live", "press_enter": True}),
                _StubEvent("done", {"summary": "已完成文本输入"}),
            ]
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        failsafe=failsafe,
        hud=hud,
        session_config=LiveSessionConfig(goal="输入 hello live", post_action_settle_sec=0.0),
        on_event=dispatched.append,
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 1
    assert summary.actions_executed == 2
    assert summary.frames_sent == 1
    assert "已完成文本输入" in summary.summary
    assert len(executor.calls) == 2
    assert executor.calls[0][1].action == "click"
    assert executor.calls[0][1].speed_profile == "fast"
    assert executor.calls[1][1].action == "type"
    assert executor.calls[1][1].text == "hello live"
    assert capture.started == 1
    assert capture.stopped == 1
    assert capture.force_requests == 2
    assert capture.capture_calls == [("initial", None)]
    assert hud.released == 1
    assert any("准备点击输入框" in msg for msg in hud.updates)
    assert [ev["type"] for ev in dispatched] == ["thought", "action", "action", "done"]


def test_steer_interrupts_current_stream_and_carries_instruction() -> None:
    """steer() 实时插话应立即中断当前剩余动作并携带新指令进入下一轮。"""
    capture = _StubCapture()
    observer = _StubObserver()
    hud = _StubHUD()

    runtime_holder: dict[str, LiveRuntime] = {}

    def _on_exec(obs_id: str, req: ActionRequest, count: int) -> dict[str, Any]:
        if count == 1:
            # 在第 1 个动作执行期间模拟用户实时插话
            runtime_holder["rt"].steer("不要点保存，改点取消按钮")
        return {"ok": True, "action": req.action}

    executor = _StubExecutor(handler=_on_exec)
    client = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 100, "y": 100}),
                _StubEvent("action", {"action": "click", "x": 200, "y": 200}),
                _StubEvent("action", {"action": "key", "keys": ["Return"]}),
            ],
            [
                _StubEvent("action", {"action": "click", "x": 450, "y": 500}),
                _StubEvent("done", {"summary": "已按新指令点击取消按钮"}),
            ],
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        hud=hud,
        session_config=LiveSessionConfig(goal="保存文件", post_action_settle_sec=0.0),
    )
    runtime_holder["rt"] = runtime

    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 2
    # 第一轮只执行了第 1 个动作就被打断，第 2 个与第 3 个动作绝不被执行
    assert summary.actions_executed == 2
    assert len(executor.calls) == 2
    assert executor.calls[0][1].x == 100
    assert executor.calls[1][1].x == 450
    turn2_contents = "\n".join(m["content"] for m in client.requests[1]["messages"])
    assert "不要点保存，改点取消按钮" in turn2_contents


def test_zoom_triggers_crop_capture_on_next_turn() -> None:
    """zoom 事件应触发下一轮 capture_once(reason='crop', crop_box=...) 特写采帧。"""
    capture = _StubCapture()
    observer = _StubObserver()
    executor = _StubExecutor()

    client = _ScriptedClient(
        [
            [
                _StubEvent("thought", {"text": "按钮太小，申请局部放大"}),
                _StubEvent("zoom", {"crop_box": [120, 240, 480, 600]}),
                # zoom 后同流中的后续动作应被跳过，等待特写帧
                _StubEvent("action", {"action": "click", "x": 10, "y": 10}),
            ],
            [
                _StubEvent("action", {"action": "click", "x": 300, "y": 420}),
                _StubEvent("done", {"summary": "局部放大后点击成功"}),
            ],
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(goal="点击微小按钮", post_action_settle_sec=0.0),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 2
    assert summary.actions_executed == 1
    assert capture.capture_calls == [
        ("initial", None),
        ("crop", [120.0, 240.0, 480.0, 600.0]),
    ]


def test_yielded_to_user_exits_gracefully() -> None:
    """执行器返回 yielded_to_user 时应立即柔性让权退出并释放资源。"""
    capture = _StubCapture()
    observer = _StubObserver()
    hud = _StubHUD()

    def _yield_handler(obs_id: str, req: ActionRequest, count: int) -> dict[str, Any]:
        return {
            "ok": False,
            "action": req.action,
            "status": "yielded_to_user",
            "yielded": True,
            "message": "检测到用户移动鼠标，已让出控制权",
        }

    executor = _StubExecutor(handler=_yield_handler)
    client = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 500, "y": 500}),
                _StubEvent("action", {"action": "type", "text": "should_not_run"}),
            ]
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        hud=hud,
        session_config=LiveSessionConfig(goal="点击", post_action_settle_sec=0.0),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "yielded_to_user"
    assert summary.actions_executed == 0
    assert len(executor.calls) == 1
    assert capture.stopped == 1
    assert hud.released == 1


def test_failsafe_tripped_blocks_execution() -> None:
    """Failsafe 急停触发时应立即拦截并返回 failsafe_tripped。"""
    capture = _StubCapture()
    observer = _StubObserver()
    failsafe = _StubFailsafe(tripped=False)

    def _trip_on_first(obs_id: str, req: ActionRequest, count: int) -> dict[str, Any]:
        failsafe.tripped = True
        return {"ok": True, "action": req.action}

    executor = _StubExecutor(handler=_trip_on_first)
    client = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 100, "y": 100}),
                _StubEvent("action", {"action": "click", "x": 200, "y": 200}),
            ]
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        failsafe=failsafe,
        session_config=LiveSessionConfig(goal="测试急停", post_action_settle_sec=0.0),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "failsafe_tripped"
    assert len(executor.calls) == 1
    assert capture.stopped == 1


def test_safety_decision_require_confirmation_stops_immediately() -> None:
    """回执 safety_decision == 'require_confirmation' 时立即停手并说明需人工确认。"""
    capture = _StubCapture()
    observer = _StubObserver()

    def _confirm_handler(obs_id: str, req: ActionRequest, count: int) -> dict[str, Any]:
        return {
            "ok": False,
            "action": req.action,
            "error": "目标窗口命中高风险确认词",
            "safety_decision": "require_confirmation",
            "tier": "confirm",
        }

    executor = _StubExecutor(handler=_confirm_handler)
    client = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 600, "y": 600}),
                _StubEvent("action", {"action": "key", "keys": ["Return"]}),
            ]
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(goal="确认操作", post_action_settle_sec=0.0),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "stopped"
    assert summary.actions_executed == 0
    assert len(executor.calls) == 1
    assert "人工确认" in summary.summary
    assert "require_confirmation" in summary.summary


def test_safety_decision_blocked_and_dict_executor_stub() -> None:
    """验证 safety_decision == 'blocked' 停手逻辑及简化 dict 签名执行器 Stub 兼容。"""

    class _DictExecutor:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def execute_action(
            self,
            *,
            observation_id: str,
            action: dict[str, Any],
            speed_profile: str,
            background_mode: str,
        ) -> dict[str, Any]:
            self.calls.append(
                {
                    "observation_id": observation_id,
                    "action": action,
                    "speed_profile": speed_profile,
                    "background_mode": background_mode,
                }
            )
            return {
                "ok": False,
                "action": action.get("action"),
                "error": "命中硬拦截进程黑名单",
                "safety_decision": "blocked",
            }

    capture = _StubCapture()
    observer = _StubObserver()
    executor = _DictExecutor()
    client = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 50, "y": 50}),
                _StubEvent("done", {"summary": "不应到达"}),
            ]
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(
            goal="测试 blocked",
            speed_profile="fast",
            background_mode="background",
            post_action_settle_sec=0.0,
        ),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "stopped"
    assert summary.actions_executed == 0
    assert len(executor.calls) == 1
    assert executor.calls[0]["speed_profile"] == "fast"
    assert executor.calls[0]["background_mode"] == "background"
    assert "安全策略拦截" in summary.summary
    assert "blocked" in summary.summary


def test_sliding_window_prevents_context_bloat_and_no_image_history() -> None:
    """滑动窗口应严格限制消息条数不超过 max_history_messages，且不累积任何图片数据。"""
    capture = _StubCapture()
    observer = _StubObserver()
    executor = _StubExecutor()

    turn_scripts: list[list[_StubEvent]] = [
        [_StubEvent("action", {"action": "click", "x": 10 + i, "y": 20 + i})]
        for i in range(6)
    ]
    turn_scripts.append([_StubEvent("done", {"summary": "全部轮次完成"})])
    client = _ScriptedClient(turn_scripts)

    max_hist = 4
    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(
            goal="长流程测试",
            max_turns=10,
            max_history_messages=max_hist,
            post_action_settle_sec=0.0,
        ),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 7
    assert summary.frames_sent == 7
    assert len(client.requests) == 7

    for req in client.requests:
        msgs = req["messages"]
        assert len(msgs) <= max_hist
        assert "长流程测试" in msgs[0]["content"]
        for msg in msgs:
            content = msg["content"]
            assert "base64" not in content
            assert "fake-jpeg" not in content
            assert "frame-" in content or "任务目标" in content or "Turn" in content


def test_max_turns_and_error_and_stop() -> None:
    """覆盖达到 max_turns、model error 事件与外部 stop() 停止。"""
    # 1) max_turns
    cap1 = _StubCapture()
    cli1 = _ScriptedClient(
        [
            [_StubEvent("thought", {"text": "t1"})],
            [_StubEvent("thought", {"text": "t2"})],
        ]
    )
    rt1 = LiveRuntime(
        capture=cap1,
        client=cli1,
        observer=_StubObserver(),
        executor=_StubExecutor(),
        session_config=LiveSessionConfig(goal="g", max_turns=2, post_action_settle_sec=0.0),
    )
    s1 = asyncio.run(rt1.run())
    assert s1.status == "max_turns"
    assert s1.turns == 2

    # 2) error event
    cap2 = _StubCapture()
    cli2 = _ScriptedClient([[_StubEvent("error", {"error": "upstream timeout"})]])
    rt2 = LiveRuntime(
        capture=cap2,
        client=cli2,
        observer=_StubObserver(),
        executor=_StubExecutor(),
        session_config=LiveSessionConfig(goal="g", post_action_settle_sec=0.0),
    )
    s2 = asyncio.run(rt2.run())
    assert s2.status == "error"
    assert s2.last_error == "upstream timeout"

    # 3) external stop()
    cap3 = _StubCapture()
    rt3 = LiveRuntime(
        capture=cap3,
        client=_ScriptedClient([]),
        observer=_StubObserver(),
        executor=_StubExecutor(),
        session_config=LiveSessionConfig(goal="g", post_action_settle_sec=0.0),
    )
    rt3.stop()
    s3 = asyncio.run(rt3.run())
    assert s3.status == "stopped"
    assert s3.turns == 0


def test_cli_arg_parser_and_main_with_stubs(monkeypatch, capsys) -> None:
    """验证 CLI 参数解析与 main() 端到端装配运行。"""
    parser = build_arg_parser()
    args = parser.parse_args(
        [
            "--goal",
            "打开记事本",
            "--preset",
            "openai",
            "--model",
            "gpt-live",
            "--base-url",
            "https://api.example.com/v1",
            "--target",
            "active_window",
            "--monitor-fps",
            "15",
            "--max-emit-fps",
            "3",
            "--max-turns",
            "5",
        ]
    )
    assert args.goal == "打开记事本"
    assert args.preset == "openai"
    assert args.model == "gpt-live"
    assert args.base_url == "https://api.example.com/v1"
    assert args.target == "active_window"
    assert args.monitor_fps == 15.0
    assert args.max_emit_fps == 3.0
    assert args.max_turns == 5

    # 缺失 goal 应返回退出码 2
    assert main([]) == 2

    # 注入纯内存伪造依赖测试 main() 完整闭环
    fake_capture_mod = types.ModuleType("agyuse.live_capture")

    @dataclass
    class _FakeCaptureConfig:
        target: str = "screen"
        monitor_fps: float = 12.0
        max_emit_fps: float = 2.0

    class _FakeStream(_StubCapture):
        def __init__(self, config: _FakeCaptureConfig) -> None:
            super().__init__()
            self.config = config

    fake_capture_mod.LiveCaptureConfig = _FakeCaptureConfig  # type: ignore[attr-defined]
    fake_capture_mod.LiveFrame = _StubFrame  # type: ignore[attr-defined]
    fake_capture_mod.LiveScreenStream = _FakeStream  # type: ignore[attr-defined]

    fake_provider_mod = types.ModuleType("agyuse.live_provider")

    @dataclass
    class _FakeProviderConfig:
        preset: str | None = None
        model: str = "default-model"
        base_url: str = "https://default.invalid"

        @classmethod
        def from_env(cls, preset: str | None = None) -> "_FakeProviderConfig":
            return cls(preset=preset)

    class _FakeClient(_ScriptedClient):
        def __init__(self, config: _FakeProviderConfig) -> None:
            super().__init__([[_StubEvent("done", {"summary": f"CLI完成:{config.model}"})]])
            self.config = config

    fake_provider_mod.DEFAULT_LIVE_SYSTEM_PROMPT = "system"  # type: ignore[attr-defined]
    fake_provider_mod.LiveEvent = _StubEvent  # type: ignore[attr-defined]
    fake_provider_mod.LiveModelClient = _FakeClient  # type: ignore[attr-defined]
    fake_provider_mod.LiveProviderConfig = _FakeProviderConfig  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "agyuse.live_capture", fake_capture_mod)
    monkeypatch.setitem(sys.modules, "agyuse.live_provider", fake_provider_mod)
    monkeypatch.setattr("agyuse.live_runtime.LiveCaptureConfig", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveScreenStream", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveProviderConfig", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveModelClient", None)
    monkeypatch.setattr("agyuse.live_runtime.DesktopOverlayHUD", None)

    class _SafeFailsafe:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def is_tripped(self) -> bool:
            return False

    monkeypatch.setattr("agyuse.live_runtime.FailsafeMonitor", _SafeFailsafe)
    monkeypatch.setattr("agyuse.live_runtime.Observer", lambda **kw: _StubObserver())
    monkeypatch.setattr("agyuse.live_runtime.ActionExecutor", lambda **kw: _StubExecutor())

    exit_code = main(
        [
            "--goal",
            "CLI闭环测试",
            "--preset",
            "gemini",
            "--model",
            "gemini-live-test",
            "--base-url",
            "https://proxy.example.com/v1",
            "--target",
            "screen",
            "--monitor-fps",
            "10",
            "--max-emit-fps",
            "2",
            "--max-turns",
            "3",
        ]
    )
    assert exit_code == 0
    captured = capsys.readouterr()
    out = captured.out.strip().splitlines()[-1]
    data = json.loads(out)
    assert data["status"] == "completed"
    assert "gemini-live-test" in data["summary"]
    assert isinstance(data["elapsed_sec"], float)
    assert data["elapsed_sec"] >= 0.0
    assert isinstance(data["capture_stats"], dict)
    assert "[Turn 1] 完成: CLI完成:gemini-live-test" in captured.err


def test_zoom_coordinate_remapping_click_drag_and_nested_zoom() -> None:
    """zoom 局部特写后 click/drag 与嵌套 zoom 坐标应精确线性重映射回全屏 norm_1000。"""
    capture = _StubCapture()
    observer = _StubObserver()
    executor = _StubExecutor()

    client = _ScriptedClient(
        [
            # Turn 1: 初次申请局部放大 [100, 200, 500, 600]（宽 400、高 400）
            [
                _StubEvent("zoom", {"crop_box": [100, 200, 500, 600]}),
            ],
            # Turn 2: 局部特写中执行 click + drag + physical 豁免，然后嵌套 zoom
            [
                _StubEvent("action", {"action": "click", "x": 500, "y": 500}),
                _StubEvent(
                    "action",
                    {"action": "drag", "x": 250, "y": 250, "to_x": 750, "to_y": 750},
                ),
                _StubEvent(
                    "action",
                    {"action": "click", "x": 123, "y": 456, "coord_space": "physical"},
                ),
                _StubEvent("zoom", {"crop_box": [250, 250, 750, 750]}),
            ],
            # Turn 3: 在嵌套放大后的特写 [200, 300, 400, 500] 中点击 (500, 500) -> (300, 400)
            [
                _StubEvent("action", {"action": "swipe", "x": 0, "y": 1000, "to_x": 1000, "to_y": 0}),
                _StubEvent("done", {"summary": "嵌套局部特写精确重映射完成"}),
            ],
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(goal="精准点击微小控件", post_action_settle_sec=0.0),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 3
    assert summary.actions_executed == 4

    # 校验采帧裁剪框：嵌套 zoom 应被映射到全屏 [200.0, 300.0, 400.0, 500.0]
    assert capture.capture_calls == [
        ("initial", None),
        ("crop", [100.0, 200.0, 500.0, 600.0]),
        ("crop", [200.0, 300.0, 400.0, 500.0]),
    ]

    # 校验观测上下文显式注入 [ZOOM_VIEW crop_box=...]
    turn2_obs = client.requests[1]["messages"][-1]["content"]
    assert "[ZOOM_VIEW crop_box=[100, 200, 500, 600]]" in turn2_obs
    turn3_obs = client.requests[2]["messages"][-1]["content"]
    assert "[ZOOM_VIEW crop_box=[200, 300, 400, 500]]" in turn3_obs

    # 校验传入 ActionExecutor 的全屏映射坐标
    click_req = executor.calls[0][1]
    assert (click_req.x, click_req.y) == (300, 400)

    drag_req = executor.calls[1][1]
    assert (drag_req.x, drag_req.y) == (200, 300)
    assert (drag_req.to_x, drag_req.to_y) == (400, 500)

    phys_req = executor.calls[2][1]
    assert (phys_req.x, phys_req.y) == (123, 456)
    assert phys_req.coord_space == "physical"

    swipe_req = executor.calls[3][1]
    assert (swipe_req.x, swipe_req.y) == (200, 500)
    assert (swipe_req.to_x, swipe_req.to_y) == (400, 300)


def test_no_change_diff_hint_and_streak_reset() -> None:
    """动作后新帧 diff_ratio < 0.005 应触发防呆 [HINT] 并跟踪连续无变化计数。"""

    class _DiffScriptedCapture(_StubCapture):
        def __init__(self, next_diffs: list[float]) -> None:
            super().__init__()
            self._next_diffs = list(next_diffs)

        async def next_frame(self, timeout: float | None = None) -> _StubFrame | None:
            self.next_calls += 1
            self._seq += 1
            diff = self._next_diffs.pop(0) if self._next_diffs else 0.1
            frame = _StubFrame(
                seq=self._seq,
                reason="forced",
                diff_ratio=diff,
                jpeg_bytes=f"frame-{self._seq}-diff-{diff}".encode("utf-8"),
            )
            self.latest = frame
            return frame

        def capture_once(
            self, reason: str = "forced", crop_box: list[float] | None = None
        ) -> _StubFrame:
            self._seq += 1
            self.capture_calls.append((reason, crop_box))
            diff = 0.0 if reason == "crop" else 1.0
            frame = _StubFrame(
                seq=self._seq,
                reason=reason,
                diff_ratio=diff,
                crop_box=crop_box,
                jpeg_bytes=f"frame-{self._seq}-{reason}".encode("utf-8"),
            )
            self.latest = frame
            return frame

    # Turn 1 (initial) -> wait (非写操作)
    # Turn 2 (diff=0.001, 上一轮为 wait，不应提醒) -> click (写操作)
    # Turn 3 (diff=0.001 < 0.005, 应提醒 streak=1) -> click (写操作)
    # Turn 4 (diff=0.002 < 0.005, 应提醒 streak=2) -> zoom (不触发写操作)
    # Turn 5 (crop 帧 diff=0.0, 应忽略无变化提醒) -> click (写操作)
    # Turn 6 (diff=0.08 >= 0.005, 画面变化显著, 重置 streak=0) -> click (写操作)
    # Turn 7 (diff=0.001 < 0.005, 应从 streak=1 重新提醒) -> done
    capture = _DiffScriptedCapture([0.001, 0.001, 0.002, 0.08, 0.001])
    observer = _StubObserver()
    executor = _StubExecutor()

    client = _ScriptedClient(
        [
            [_StubEvent("action", {"action": "wait", "wait_ms": 50})],
            [_StubEvent("action", {"action": "click", "x": 200, "y": 200})],
            [_StubEvent("action", {"action": "click", "x": 200, "y": 200})],
            [_StubEvent("zoom", {"crop_box": [100, 100, 400, 400]})],
            [_StubEvent("action", {"action": "click", "x": 500, "y": 500})],
            [_StubEvent("action", {"action": "click", "x": 300, "y": 300})],
            [_StubEvent("done", {"summary": "验证防呆提示完成"})],
        ]
    )

    runtime = LiveRuntime(
        capture=capture,
        client=client,
        observer=observer,
        executor=executor,
        session_config=LiveSessionConfig(
            goal="自绘界面防呆测试",
            max_turns=10,
            post_action_settle_sec=0.0,
        ),
    )
    summary = asyncio.run(runtime.run())

    assert summary.status == "completed"
    assert summary.turns == 7

    turn2_obs = client.requests[1]["messages"][-1]["content"]
    assert "[HINT]" not in turn2_obs

    turn3_obs = client.requests[2]["messages"][-1]["content"]
    assert "[HINT] 上一轮动作后画面几乎无变化 (diff_ratio=0.0010)" in turn3_obs
    assert "请勿重复盲点同一位置，可尝试 zoom 放大核实或改用快捷键。" in turn3_obs
    assert "[连续无变化: 1]" in turn3_obs

    turn4_obs = client.requests[3]["messages"][-1]["content"]
    assert "[HINT] 上一轮动作后画面几乎无变化 (diff_ratio=0.0020)" in turn4_obs
    assert "[连续无变化: 2]" in turn4_obs

    turn5_obs = client.requests[4]["messages"][-1]["content"]
    assert "[HINT]" not in turn5_obs
    assert "[ZOOM_VIEW crop_box=[100, 100, 400, 400]]" in turn5_obs

    turn6_obs = client.requests[5]["messages"][-1]["content"]
    assert "[HINT]" not in turn6_obs

    turn7_obs = client.requests[6]["messages"][-1]["content"]
    assert "[HINT] 上一轮动作后画面几乎无变化 (diff_ratio=0.0010)" in turn7_obs
    assert "[连续无变化: 1]" in turn7_obs


def test_session_summary_telemetry_and_no_stats_stub_compat() -> None:
    """LiveSessionSummary 应填充 elapsed_sec 与 capture_stats，并兼容无 stats() 的 Stub。"""
    # 1) 完整 stats() 采集
    cap_with_stats = _StubCapture()
    client1 = _ScriptedClient(
        [
            [
                _StubEvent("action", {"action": "click", "x": 100, "y": 100}),
                _StubEvent("done", {"summary": "带 stats 完成"}),
            ]
        ]
    )
    rt1 = LiveRuntime(
        capture=cap_with_stats,
        client=client1,
        observer=_StubObserver(),
        executor=_StubExecutor(),
        session_config=LiveSessionConfig(goal="遥测", post_action_settle_sec=0.0),
    )
    s1 = asyncio.run(rt1.run())
    assert s1.status == "completed"
    assert isinstance(s1.elapsed_sec, float)
    assert s1.elapsed_sec >= 0.0
    assert s1.capture_stats == {"seq": 1, "force_requests": 1}

    # 2) 无 stats() 方法的极简 Capture Stub
    class _MinimalCapture:
        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def capture_once(self, reason: str = "forced", crop_box: Any = None) -> _StubFrame:
            return _StubFrame(seq=1, reason=reason, crop_box=crop_box)

        def get_latest_frame(self) -> None:
            return None

        def request_force_frame(self) -> None:
            pass

        async def next_frame(self, timeout: float | None = None) -> None:
            return None

    rt2 = LiveRuntime(
        capture=_MinimalCapture(),
        client=_ScriptedClient([[_StubEvent("done", {"summary": "无 stats 完成"})]]),
        observer=_StubObserver(),
        executor=_StubExecutor(),
        session_config=LiveSessionConfig(goal="兼容测试", post_action_settle_sec=0.0),
    )
    s2 = asyncio.run(rt2.run())
    assert s2.status == "completed"
    assert s2.elapsed_sec >= 0.0
    assert s2.capture_stats == {}

    # 3) LiveSessionSummary 默认值向后兼容
    legacy = LiveSessionSummary(
        status="completed",
        turns=1,
        actions_executed=0,
        frames_sent=1,
        summary="ok",
    )
    assert legacy.elapsed_sec == 0.0
    assert legacy.capture_stats == {}


def test_cli_realtime_event_stream_output(monkeypatch, capsys) -> None:
    """main() 挂载的默认 on_event 回调应向 stderr 打印思考/缩放/动作/完成进度行。"""
    fake_capture_mod = types.ModuleType("agyuse.live_capture")

    @dataclass
    class _FakeCaptureConfig:
        target: str = "screen"
        monitor_fps: float = 8.0
        max_emit_fps: float = 2.0

    class _FakeStream(_StubCapture):
        def __init__(self, config: _FakeCaptureConfig) -> None:
            super().__init__()
            self.config = config

    fake_capture_mod.LiveCaptureConfig = _FakeCaptureConfig  # type: ignore[attr-defined]
    fake_capture_mod.LiveFrame = _StubFrame  # type: ignore[attr-defined]
    fake_capture_mod.LiveScreenStream = _FakeStream  # type: ignore[attr-defined]

    fake_provider_mod = types.ModuleType("agyuse.live_provider")

    @dataclass
    class _FakeProviderConfig:
        preset: str | None = None
        model: str = "cli-stream-model"
        base_url: str = "https://default.invalid"

        @classmethod
        def from_env(cls, preset: str | None = None) -> "_FakeProviderConfig":
            return cls(preset=preset)

    class _FakeClient(_ScriptedClient):
        def __init__(self, config: _FakeProviderConfig) -> None:
            super().__init__(
                [
                    [
                        _StubEvent("thought", {"text": "发现图标较小，先放大"}),
                        _StubEvent("zoom", {"crop_box": [100, 100, 500, 500]}),
                    ],
                    [
                        _StubEvent("action", {"action": "click", "x": 500, "y": 500}),
                        _StubEvent("done", {"summary": "图标点击完毕"}),
                    ],
                ]
            )
            self.config = config

    fake_provider_mod.DEFAULT_LIVE_SYSTEM_PROMPT = "system"  # type: ignore[attr-defined]
    fake_provider_mod.LiveEvent = _StubEvent  # type: ignore[attr-defined]
    fake_provider_mod.LiveModelClient = _FakeClient  # type: ignore[attr-defined]
    fake_provider_mod.LiveProviderConfig = _FakeProviderConfig  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "agyuse.live_capture", fake_capture_mod)
    monkeypatch.setitem(sys.modules, "agyuse.live_provider", fake_provider_mod)
    monkeypatch.setattr("agyuse.live_runtime.LiveCaptureConfig", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveScreenStream", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveProviderConfig", None)
    monkeypatch.setattr("agyuse.live_runtime.LiveModelClient", None)
    monkeypatch.setattr("agyuse.live_runtime.DesktopOverlayHUD", None)

    class _SafeFailsafe:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

        def is_tripped(self) -> bool:
            return False

    monkeypatch.setattr("agyuse.live_runtime.FailsafeMonitor", _SafeFailsafe)
    monkeypatch.setattr("agyuse.live_runtime.Observer", lambda **kw: _StubObserver())
    monkeypatch.setattr("agyuse.live_runtime.ActionExecutor", lambda **kw: _StubExecutor())

    exit_code = main(["--goal", "实时事件流测试"])
    assert exit_code == 0

    captured = capsys.readouterr()
    assert "[Turn 1] 思考: 发现图标较小，先放大" in captured.err
    assert "[Turn 1] 缩放: crop_box=[100.0, 100.0, 500.0, 500.0]" in captured.err
    assert "[Turn 2] 动作: click@(300,300) -> ok[bg]" in captured.err
    assert "[Turn 2] 完成: 图标点击完毕" in captured.err

    data = json.loads(captured.out.strip())
    assert data["status"] == "completed"
    assert data["actions_executed"] == 1
    assert data["capture_stats"]["seq"] == 2
