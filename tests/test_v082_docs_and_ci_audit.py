"""v0.8.2 CI 盲区修复、安装脚本同步、文档契约与 Skydive 审计报告合规测试。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.contract

_REPO_PATH_RE = re.compile(
    r"`((?:src/agyuse|hooks|tests|skills/agyuse|docs|\.github/workflows)/[A-Za-z0-9_./-]+\.(?:py|md|yml)|install\.(?:ps1|sh)|README(?:_EN)?\.md|SECURITY\.md|CONTRIBUTING\.md)`"
)


def test_ci_workflow_lints_src_and_covers_v082_tests() -> None:
    """BUG-11：CI 双平台 Job 均须检查 src hooks tests，且 test-macos 纳入全部 v0.8.2 测试。"""
    ci_text = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "windows-latest" in ci_text
    assert "macos-latest" in ci_text
    assert "ubuntu-latest" not in ci_text

    lint_cmd = "uv run --no-sync --python 3.12 ruff check src hooks tests"
    assert ci_text.count(lint_cmd) >= 2, "test-windows 与 test-macos 均必须运行 ruff check src hooks tests"

    for test_rel in (
        "tests/test_v082_security_and_yield.py",
        "tests/test_v082_backends_and_macos.py",
        "tests/test_v082_skydive_optimizations.py",
        "tests/test_v082_docs_and_ci_audit.py",
        "tests/test_v082_blackbox_acceptance.py",
    ):
        assert test_rel in ci_text, f"ci.yml test-macos 遗漏新增测试文件: {test_rel}"


def test_install_scripts_sync_security_md_and_line_endings() -> None:
    """BUG-12：install.ps1 与 install.sh 均须同步 SECURITY.md，且 install.sh 保持纯 LF。"""
    ps1_text = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert '"SECURITY.md"' in ps1_text
    assert ("policy" + ".json") not in ps1_text

    sh_raw = (REPO_ROOT / "install.sh").read_bytes()
    assert b"\r\n" not in sh_raw
    assert not sh_raw.startswith(b"\xef\xbb\xbf")
    sh_text = sh_raw.decode("utf-8")
    assert '"SECURITY.md"' in sh_text


def test_docs_and_skill_alignment() -> None:
    """BUG-07/11/12：文档静态检查命令、双平台安全政策及 SKILL.md OCR 触发阈值与纯 LF 校验。"""
    for rel in ("README.md", "README_EN.md", "CONTRIBUTING.md"):
        txt = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "ruff check src hooks tests" in txt, f"{rel} 缺少 ruff check src hooks tests"

    sec_text = (REPO_ROOT / "SECURITY.md").read_text(encoding="utf-8")
    for keyword in ("macOS", "double_lock", "confirm_control_keywords", "human_keyboard_yield_enabled"):
        assert keyword in sec_text, f"SECURITY.md 缺少关键字: {keyword}"

    skill_raw = (REPO_ROOT / "skills" / "agyuse" / "SKILL.md").read_bytes()
    assert b"\r\n" not in skill_raw, "skills/agyuse/SKILL.md 必须采用纯 LF 换行"
    assert not skill_raw.startswith(b"\xef\xbb\xbf"), "skills/agyuse/SKILL.md 不得含 UTF-8 BOM"
    skill_text = skill_raw.decode("utf-8")
    assert skill_text.startswith("---\n")
    assert "<= 2" not in skill_text, "SKILL.md 不应残留过时的 OCR <= 2 阈值描述"
    assert "节点数为 `0`" in skill_text
    for param in ("speed_profile", "expect_window_title", "expect_node_name"):
        assert param in skill_text, f"SKILL.md 缺少新增参数说明: {param}"


def test_skydive_benchmark_and_audit_doc_completeness_and_paths() -> None:
    """审计与对标报告须覆盖 BUG-01~BUG-13 与 O1~O4，禁止旧连字符命名，且引用路径 100% 真实存在。"""
    doc_path = REPO_ROOT / "docs" / "SKYDIVE_BENCHMARK_AND_AUDIT.md"
    assert doc_path.exists()
    text = doc_path.read_text(encoding="utf-8")
    assert len(text.strip()) > 2000

    legacy_token = "AGY" + "-use"
    assert not re.search(legacy_token, text, re.IGNORECASE)

    for idx in range(1, 14):
        bug_id = f"BUG-{idx:02d}"
        assert bug_id in text, f"审计报告缺少 {bug_id}"

    for opt_id in ("O1", "O2", "O3", "O4"):
        assert opt_id in text, f"审计报告缺少 {opt_id}"

    for marker in ("Model Speed", "Action Speed", "GPT-6.1 Terra", "deliberate", "balanced", "fast"):
        assert marker in text, f"审计报告缺少关键基准术语: {marker}"

    referenced_paths = set(_REPO_PATH_RE.findall(text))
    assert len(referenced_paths) >= 15, "审计报告引用的源码路径过少"
    missing = sorted(p for p in referenced_paths if not (REPO_ROOT / p).exists())
    assert not missing, f"审计报告引用了不存在的仓库路径: {missing}"
