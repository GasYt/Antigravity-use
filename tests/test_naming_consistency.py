"""T-10: 全仓四层唯一命名一致性检查（禁止 AGY-use 混用）。"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
EXCLUDE_DIRS = {".git", ".venv", ".pytest_cache", "__pycache__"}
TEXT_EXTS = {".py", ".md", ".json", ".toml", ".yml", ".yaml", ".ps1", ".cmd"}


@pytest.mark.contract
def test_no_legacy_agy_hyphen_use_references() -> None:
    # CHANGELOG 可记录历史提交，跳过它
    offenders: list[str] = []
    for path in REPO_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in TEXT_EXTS:
            continue
        if any(part in EXCLUDE_DIRS for part in path.parts):
            continue
        if path.name in {"CHANGELOG.md", "test_naming_consistency.py"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"AGY-use", text, re.IGNORECASE):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"发现旧命名 AGY-use 残留: {offenders}"


@pytest.mark.contract
def test_four_layer_naming_matches_contract() -> None:
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    assert "GasYt/Antigravity-use" in plugin["homepage"]
    assert plugin["displayName"] == "AGYUse Computer Use"
    assert plugin["name"] == "agyuse"
    assert 'name = "agyuse"' in pyproject
    assert (REPO_ROOT / "src" / "agyuse").is_dir()
