"""T-09: 插件清单、Rules/Skills Frontmatter 与 install.ps1 安全部署契约测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.contract
def test_plugin_json_and_hooks_json_valid() -> None:
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert plugin["name"] == "agyuse"
    assert plugin["displayName"] == "AGYUse Computer Use"
    assert plugin["version"]
    assert (REPO_ROOT / plugin["logo"]).exists()

    hooks = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    cmd = hooks["agyuse-safety-guard"]["PreToolUse"][0]["hooks"][0]["command"]
    assert not Path(cmd).is_absolute()
    assert (REPO_ROOT / cmd.replace("\\", "/")).exists()


@pytest.mark.contract
def test_rules_and_skills_assets_valid() -> None:
    rule_path = REPO_ROOT / "rules" / "AGENTS.md"
    raw = rule_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf"), "rules/AGENTS.md 不得包含 UTF-8 BOM"
    assert len(raw) < 24 * 1024

    skill_text = (REPO_ROOT / "skills" / "agyuse" / "SKILL.md").read_text(encoding="utf-8")
    assert skill_text.startswith("---\n")
    assert "name: agyuse" in skill_text
    assert "description:" in skill_text


@pytest.mark.contract
def test_install_ps1_uses_convertto_json_and_preserves_user_policy() -> None:
    script = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "ConvertTo-Json" in script
    assert "policy.json" not in script, "install.ps1 不应覆盖或删除用户运行期 policy.json"
