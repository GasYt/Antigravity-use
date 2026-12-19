"""T-12: README、SKILL 与 MCP Schema 工具契约及紧凑 UIA DSL 示例防漂移测试。"""

from __future__ import annotations

import ast
import asyncio
import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# 匹配文档中错误出现的 4 元坐标框 UIA 节点行（真实输出为 2 元中心点 [cx,cy]）
_FOUR_TUPLE_UIA_NODE_RE = re.compile(
    r"\be\d+\s+[A-Za-z]+[^\n\[]*\[\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\]"
)
# 匹配文档中伪造的 hwnd:... [0,0,1000,1000] 首行
_FAKE_HWND_HEADER_RE = re.compile(
    r"^hwnd:\d+\s+\"[^\"]*\"\s+\[\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\]",
    re.MULTILINE,
)
# 匹配真实紧凑 UIA DSL 行中的 2 元中心点 [cx,cy]
_TWO_TUPLE_UIA_NODE_RE = re.compile(
    r"e\d+\s+[A-Za-z]+\s+(?:\\?\"[^\"\\]+\\?\"\s+)?\[\d+,\d+\]"
)


def _extract_mcp_tools_from_ast() -> set[str]:
    """从 server.py AST 中提取 @mcp.tool 装饰的工具名（支持 Linux 无 Win32 环境下运行）。"""
    server_src = (REPO_ROOT / "src" / "agyuse" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(server_src, filename="server.py")
    names: set[str] = set()
    for node in tree.body:
        if not isinstance(node, ast.FunctionDef):
            continue
        for dec in node.decorator_list:
            target = dec.func if isinstance(dec, ast.Call) else dec
            if (
                isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "mcp"
                and target.attr == "tool"
            ):
                names.add(node.name)
    return names


@pytest.mark.contract
def test_docs_reference_all_exposed_mcp_tools() -> None:
    tool_names = _extract_mcp_tools_from_ast()
    assert len(tool_names) == 5

    if sys.platform == "win32":
        from agyuse.server import mcp

        runtime_names = {t.name for t in asyncio.run(mcp.list_tools())}
        assert runtime_names == tool_names

    for rel_path in ("README.md", "README_EN.md", "skills/agyuse/SKILL.md"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        missing = sorted(name for name in tool_names if name not in text)
        assert not missing, f"{rel_path} 缺少 MCP 工具说明: {missing}"


@pytest.mark.contract
def test_docs_uia_dsl_uses_two_tuple_center_coords() -> None:
    for rel_path in ("README.md", "README_EN.md"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert not _FOUR_TUPLE_UIA_NODE_RE.search(text), (
            f"{rel_path} 不应包含 4 元坐标框 UIA DSL 示例（应为 2 元中心点 [cx,cy]）"
        )
        assert not _FAKE_HWND_HEADER_RE.search(text), (
            f"{rel_path} 不应包含伪造的 hwnd:... [0,0,1000,1000] 首行（窗口标题位于外层 JSON 的 window 字段）"
        )
        assert _TWO_TUPLE_UIA_NODE_RE.search(text), (
            f"{rel_path} 缺少 2 元中心点 [cx,cy] 紧凑 UIA DSL 示例"
        )
        for field_name in ('"window"', '"uia"', '"uia_diff"', "unchanged (42 nodes)"):
            assert field_name in text, f"{rel_path} 缺少紧凑观测关键字段或示例: {field_name}"

    skill_text = (REPO_ROOT / "skills" / "agyuse" / "SKILL.md").read_text(encoding="utf-8")
    assert not _FOUR_TUPLE_UIA_NODE_RE.search(skill_text)
    assert _TWO_TUPLE_UIA_NODE_RE.search(skill_text)

    if sys.platform == "win32":
        from agyuse.dpi import Rect
        from agyuse.uia import UiaNode

        sample = UiaNode(
            ref_id="e1",
            role="Edit",
            name="文本编辑器",
            automation_id="",
            bbox=[12.0, 84.0, 988.0, 960.0],
            center=[500.0, 522.0],
            physical_rect=Rect(0, 0, 100, 100),
            enabled=True,
            focused=True,
            readonly=False,
            is_password=False,
            value="",
        )
        line = sample.to_compact_line()
        assert line == 'e1 Edit "文本编辑器" [500,522] #focused'
        assert _TWO_TUPLE_UIA_NODE_RE.search(line)
        assert not _FOUR_TUPLE_UIA_NODE_RE.search(line)


@pytest.mark.contract
def test_ci_workflow_covers_windows_and_linux() -> None:
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "windows-latest" in ci_text
    assert "ubuntu-latest" in ci_text
    assert "macos-latest" in ci_text
    assert "ruff check" in ci_text
    assert "tests/test_docs_sync.py" in ci_text


@pytest.mark.contract
def test_docs_include_macos_install_and_stack() -> None:
    for rel_path in ("README.md", "README_EN.md"):
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        assert "./install.sh" in text, f"{rel_path} 缺少 macOS ./install.sh 安装说明"
        assert "Quartz CGWindow" in text, f"{rel_path} 缺少 macOS Quartz CGWindow 技术栈说明"
        assert "AXUIElement" in text, f"{rel_path} 缺少 macOS AXUIElement 技术栈说明"
        assert "CGEvent" in text, f"{rel_path} 缺少 macOS CGEvent 技术栈说明"
        assert "norm_1000" in text, f"{rel_path} 缺少 norm_1000 坐标系说明"
