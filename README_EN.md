<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>AGYUse</h1>
  <p><strong>Native Windows Computer Use Plugin for Google Antigravity</strong></p>
  <p>UIA Tree-first + On-Demand Vision · High-DPI <code>norm_1000</code> Mapping · 3-Tier Chinese IME Input · 4-Layer Safety Guardrails</p>

  <p>
    <a href="https://github.com/GasYt/AGY-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/AGY-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md">简体中文</a> | <strong>English</strong>
  </p>
</div>

---

## Overview

**AGYUse** is a native **Google Antigravity** plugin bringing OpenAI Codex-grade Computer Use capabilities to Windows 10/11. Built purely on Python 3.12, `uv`, MCP 2.x (Stdio), and Win32 UIA / `ctypes`, it requires **zero C++ compilation** and ships **no unsigned `.exe` binaries**.

### Key Features
- **UIA Tree-first + On-Demand Inline Vision**: Returns pruned Windows UIA trees with stable per-observation `ref_id` handles and automatic password redaction (`[REDACTED_PASSWORD]`). Captures compressed JPEG screenshots via `mss` + Pillow only when requested or when UIA nodes are sparse, optionally overlaid with Set-of-Mark (`e1, e2...`) annotations.
- **First-Class High-DPI Support**: Initializes `PER_MONITOR_AWARE_V2` at startup and exposes a unified `[0, 1000]` normalized coordinate space (`norm_1000`), accurately mapped to Win32 `SendInput` virtual desktop coordinates (`0..65535`) across 150%+ scaling and multi-monitor negative offsets.
- **3-Tier Chinese IME-Safe Text Input**: Automatically falls back across `UIA ValuePattern.SetValue` → `SendInput(KEYEVENTF_UNICODE)` with UTF-16 surrogate pair support → mutex-guarded clipboard backup/paste/restore.
- **Action Batching (`computer_batch`)**: Executes up to 12 deterministic steps in a single round-trip with fail-fast safety checks and a unified post-batch observation.
- **4-Layer Configurable Safety Guardrails**:
  1. **Background Failsafe Monitor**: Physical `Esc` key (ignoring self-injected `VK_ESCAPE`) + optional top-left 4px corner hot-zone.
  2. **Process Policy Tiers**: Default allowlist, configurable `confirm_required` tier (terminals/IDEs), toggleable `protect_host_app` (`antigravity.exe`), and non-overridable hard blocks (`consent.exe`, `logonui.exe`, cross-UIPI elevated windows).
  3. **Antigravity Native `hooks.json` (`PreToolUse`)**: Low-latency stdlib hook surfacing native `ask` / `force_ask` approval prompts.
  4. **Observation Lease & Hit-Testing**: 30-second `observation_id` TTL, foreground window drift detection, and `WindowFromPoint` pre-flight target checks.

---

## Quick Start

### Prerequisites
- Windows 10 / 11 (64-bit)
- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)

### Install

```powershell
git clone https://github.com/GasYt/AGY-use.git
cd AGY-use
.\install.ps1
```

### Uninstall

```powershell
.\install.ps1 -Uninstall
```

---

## MCP Tools

| Tool | Purpose |
| :--- | :--- |
| `computer_observe` | Capture pruned UIA tree + optional inline JPEG screenshot, issuing an `observation_id` |
| `computer_act` | Execute a single click, drag, scroll, text input, hotkey, wait, or focus action |
| `computer_batch` | Execute up to 12 steps atomically with a unified post-batch observation |
| `computer_windows` | Read-only enumeration of monitors (resolution, DPI scale) and visible top-level windows |
| `computer_policy` | Inspect and manage allowlist, host protection, confirmation tier, and Failsafe reset |

---

## Development & Testing

```powershell
uv sync --python 3.12 --extra dev
uv run --no-sync --python 3.12 pytest -v

# Run live desktop tests (DPI verification + notepad.exe Chinese input)
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

## License

[MIT](LICENSE)
