<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>Antigravity-use (AGYUse)</h1>
  <p><strong>Native Windows Computer Use Plugin for Google Antigravity</strong></p>
  <p>Incremental UIA Diff (94%+ Smaller Multi-Turn Context) · Millisecond Batching · Background Control · Antigravity Aurora HUD</p>

  <p>
    <a href="https://github.com/GasYt/Antigravity-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/Antigravity-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Version-v0.5.0-6366F1?style=flat-square" alt="Version v0.5.0" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md">简体中文</a> | <strong>English</strong> · <em>More languages syncing...</em>
  </p>

  <p>
    <img src="assets/hud-preview.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="420" />
  </p>
</div>

> [!NOTE]
> - **Platform Support**: Currently built for **Windows 10/11** only. **Linux** and **macOS** versions are in development and coming soon.
> - **Languages**: Currently available in **Simplified Chinese** and **English** only; additional languages are being synced.

---

## Overview

**AGYUse** is a native **Google Antigravity** plugin bringing OpenAI Codex-grade Computer Use capabilities to Windows 10/11. Built purely on Python 3.12, `uv`, MCP 2.x (Stdio), and Win32 UIA / `ctypes`, it requires **zero C++ compilation** and ships **no unsigned `.exe` binaries**.

### Key Features (v0.5.0)
- **Incremental UIA Diff (94%+ Smaller Multi-Turn Context) & On-Demand HD `crop_box`**: Default `compact=true` + `diff=true` emits single-line UIA DSL (`e1 Button "Save" [420,880] #focused`) on first capture and concise `unchanged (N nodes)` / `+ / ~ / -` diffs on subsequent turns, with automatic password redaction (`[REDACTED_PASSWORD]`). Screenshots are strictly on-demand (960px JPEG Q72) with optional `crop_box: [x1, y1, x2, y2]` (`norm_1000`) for native-resolution crops of dense UI regions.
- **Background / Occluded Window Control**: `computer_observe(target="hwnd:N" | "process:app.exe")` captures occluded windows via Win32 `PrintWindow`. `computer_act` / `computer_batch` default to `background_mode="auto"`, attempting focus-free UIA Patterns (`Invoke`/`Toggle`/`SelectionItem`/`ValuePattern`) and classic Win32 `PostMessageW` first, then smoothly focusing whitelisted windows (`auto_focus_target=true`) only when needed.
- **Google Computer Use Alignment (Desktop + Mobile Mirroring / Emulators)**:
  - Atomic `type` / `type_text_at` with optional `(x, y)` click-to-focus, `clear_before_typing`, and `press_enter` (1 call instead of 3–4 turns).
  - Mobile & touch gestures: `long_press` / `long_press_at`, eased `swipe` (end coords or `direction` + `magnitude`), directional `scroll` (including `MOUSEEVENTF_HWHEEL`), and `go_back` / `go_forward`.
  - Structured `safety_decision` (`allowed` / `require_confirmation` / `blocked`) with explicit `safety_acknowledgement` (never bypasses hard `blocked` rules).
- **Native-Refresh-Rate Virtual Agent Cursor & Antigravity Aurora HUD**: Pure ctypes Win32 `UpdateLayeredWindow` Premultiplied BGRA overlays featuring a 4-color Antigravity aurora vignette glow, obsidian glass top HUD (`AGYUse 正在控制 · Esc 退出`), VSync (`DwmFlush` / native `refresh_hz`) smooth-gliding virtual agent cursor with action micro-badges (`visual_indicator=true`, password-redacted, 4-quadrant edge flip), `WDA_EXCLUDEFROMCAPTURE` screenshot isolation, and zero-prompt `computer_policy(op="release_hud")`.
- **First-Class High-DPI & 3-Tier Chinese IME Input**: `PER_MONITOR_AWARE_V2` + unified `[0, 1000]` `norm_1000` coordinate mapping across multi-monitor/mixed-DPI setups, plus `UIA ValuePattern` → `KEYEVENTF_UNICODE` (with UTF-16 surrogate pairs) → non-text-safe clipboard restore.
- **4-Layer Configurable Safety Guardrails**: Physical `Esc` / virtual-screen corner Failsafe monitor, 10-app default `allowlist` + 13-app `confirm_required` + `protect_host_app`, sensitive title keywords & hotkey gating (`PreToolUse` + in-process `PolicyEngine`), and 30s `observation_id` lease with JSONL audit logging.

---

## Quick Start

### Prerequisites
- Windows 10 / 11 (64-bit)
- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/)

### Install

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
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
| `computer_observe` | Capture incremental-diff (`diff=true`) compact UIA DSL + optional `PrintWindow` / `crop_box` HD JPEG screenshot, issuing an `observation_id` |
| `computer_act` | Execute atomic `type_text_at`, `long_press`, `swipe`, `scroll`, `go_back`/`go_forward`, click/drag/hotkey with background mode & `safety_decision` |
| `computer_batch` | Execute up to 12 steps atomically with a unified compact incremental-diff post-batch observation |
| `computer_windows` | Read-only enumeration of monitors (resolution, DPI scale, refresh rate) and visible top-level windows |
| `computer_policy` | Manage 13 policy & overlay ops: allowlist (`allow_process`/`remove_process`), host protection, confirm mode/title keywords, virtual cursor & Aurora HUD (`release_hud`), auto-focus, and Failsafe hotkey/reset |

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
