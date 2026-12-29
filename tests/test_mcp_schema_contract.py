"""T-08: MCP instructions、ToolAnnotations 与强约束 Schema 契约测试。"""

from __future__ import annotations

import asyncio

import pytest

from agyuse.console_app import CONSOLE_APP_URI, CONSOLE_MIME_TYPE
from agyuse.server import mcp

EXPECTED_TOOLS = {
    "computer_observe",
    "computer_act",
    "computer_batch",
    "computer_windows",
    "computer_policy",
}


@pytest.mark.contract
def test_mcp_instructions_and_tool_annotations() -> None:
    assert "computer_observe" in (mcp.instructions or "")
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    assert set(by_name.keys()) == EXPECTED_TOOLS

    for name in ("computer_observe", "computer_windows"):
        ann = by_name[name].annotations
        assert ann is not None
        assert ann.read_only_hint is True
        assert ann.destructive_hint is False

    for name in ("computer_act", "computer_batch", "computer_policy"):
        ann = by_name[name].annotations
        assert ann is not None
        assert ann.read_only_hint is False
        assert ann.destructive_hint is True


@pytest.mark.contract
def test_mcp_tool_schemas_enforce_constraints() -> None:
    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}

    batch_props = by_name["computer_batch"].input_schema["properties"]
    assert batch_props["steps"]["minItems"] == 1
    assert batch_props["steps"]["maxItems"] == 12

    observe_props = by_name["computer_observe"].input_schema["properties"]
    assert "norm_1000" in (observe_props["crop_box"].get("description") or "")

    policy_props = by_name["computer_policy"].input_schema["properties"]
    assert len(policy_props["op"]["enum"]) == 15
    assert "release_hud" in policy_props["op"]["enum"]
    assert "reset_failsafe" in policy_props["op"]["enum"]
    assert "pin_target" in policy_props["op"]["enum"]
    assert "unpin_target" in policy_props["op"]["enum"]
    assert "set_pip_preview" not in policy_props["op"]["enum"]

    # Entrypoint 启动会以空对象 {} 调用 computer_policy，所有参数必须均为可选
    assert by_name["computer_policy"].input_schema.get("required", []) == []


@pytest.mark.contract
def test_mcp_app_console_meta_and_empty_call_contract() -> None:
    import json

    tools = asyncio.run(mcp.list_tools())
    by_name = {t.name: t for t in tools}
    cp_dump = by_name["computer_policy"].model_dump(by_alias=True)
    meta = cp_dump.get("_meta") or {}
    assert meta["ui"]["resourceUri"] == CONSOLE_APP_URI
    entrypoints = meta["com.google.antigravity/ui"]["entrypoints"]
    ep_types = {ep["type"] for ep in entrypoints}
    assert {"aux_pane", "global"} <= ep_types

    resources = asyncio.run(mcp.list_resources())
    by_uri = {str(r.uri): r for r in resources}
    assert CONSOLE_APP_URI in by_uri
    assert by_uri[CONSOLE_APP_URI].mime_type == CONSOLE_MIME_TYPE

    contents = asyncio.run(mcp.read_resource(CONSOLE_APP_URI))
    assert len(contents) == 1
    assert contents[0].mime_type == CONSOLE_MIME_TYPE
    html = contents[0].content
    assert isinstance(html, str) and 0 < len(html.encode("utf-8")) < 10 * 1024 * 1024

    # 验证空参数 {} 调用合法且返回完整 JSON 控制台状态
    result = asyncio.run(mcp.call_tool("computer_policy", {}))
    dumped = result.model_dump(by_alias=True)
    assert dumped["isError"] is False
    sc = dumped["structuredContent"]
    assert isinstance(sc, dict)
    raw_state = sc["result"] if isinstance(sc.get("result"), str) else json.dumps(sc)
    parsed = json.loads(raw_state)
    assert parsed["ok"] is True
    assert "policy" in parsed and "pin" in parsed and "windows" in parsed
