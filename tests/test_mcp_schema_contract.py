"""T-08: MCP instructions、ToolAnnotations 与强约束 Schema 契约测试。"""

from __future__ import annotations

import asyncio

import pytest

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
    assert len(policy_props["op"]["enum"]) == 13
    assert "release_hud" in policy_props["op"]["enum"]
    assert "reset_failsafe" in policy_props["op"]["enum"]
