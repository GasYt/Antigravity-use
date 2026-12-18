"""T-12: README、SKILL 与 MCP Schema 工具契约防漂移测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from agyuse.server import mcp

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.contract
def test_docs_reference_all_exposed_mcp_tools() -> None:
    tool_names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert len(tool_names) == 5

    for rel_path in ("README.md", "README_EN.md", "skills/agyuse/SKILL.md"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        missing = sorted(name for name in tool_names if name not in text)
        assert not missing, f"{rel_path} 缺少 MCP 工具说明: {missing}"


@pytest.mark.contract
def test_ci_workflow_covers_windows_and_linux() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "windows-latest" in ci_text
    assert "ubuntu-latest" in ci_text
