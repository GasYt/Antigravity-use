"""T-02: mcp SDK 版本锁定与 Stdio stdout 纯净度契约测试。"""

from __future__ import annotations

import ast
import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.contract
def test_mcp_sdk_version_pinned_to_2_x() -> None:
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"mcp>=2.3.0,<3"' in pyproject
    version = importlib.metadata.version("mcp")
    major, minor = (int(x) for x in version.split(".")[:2])
    assert major == 2 and minor >= 3, f"当前 mcp 版本不满足 >=2.3.0,<3: {version}"


@pytest.mark.contract
def test_no_bare_print_calls_in_src() -> None:
    offenders: list[str] = []
    for path in (REPO_ROOT / "src").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, f"src 中存在可能污染 Stdio stdout 的 print 调用: {offenders}"


@pytest.mark.contract
def test_stdio_initialize_emits_only_valid_jsonrpc() -> None:
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "pytest-purity", "version": "1.0.0"},
        },
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "agyuse.server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
    )
    try:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        assert line.strip(), "MCP server 未返回 initialize 响应"
        msg = json.loads(line)
        assert msg.get("jsonrpc") == "2.0"
        assert msg.get("id") == 1
        assert "result" in msg
        assert msg["result"]["serverInfo"]["name"] == "agyuse_mcp"
        assert "AGYUse" in (msg["result"].get("instructions") or "")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
