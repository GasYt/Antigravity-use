<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>Antigravity-use (AGYUse)</h1>
  <p><strong>Native Windows Computer Use Plugin for Google Antigravity</strong></p>
  <p>Incremental UIA Diff (94%+ Smaller Multi-Turn Context) · Millisecond Batching · Background Control · Google/Claude Computer Use Alignment · Antigravity Aurora HUD</p>

  <p>
    <a href="https://github.com/GasYt/Antigravity-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/Antigravity-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Version-v0.5.0-6366F1?style=flat-square" alt="Version v0.5.0" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square&logo=opensourceinitiative&logoColor=white" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md">简体中文</a> | <strong>English</strong>
  </p>

  <p>
    <a href="#why-agyuse">Why AGYUse</a> ·
    <a href="#incremental-uia-diff">Context Savings</a> ·
    <a href="#quick-start">Quick Start</a> ·
    <a href="#usage-examples">Examples</a> ·
    <a href="#core-mcp-tools">MCP Tools</a> ·
    <a href="#4-layer-security-architecture">Security</a> ·
    <a href="#development--testing">Development</a>
  </p>

  <p>
    <img src="assets/hud-preview-en.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="440" />
    <br />
    <sub>Antigravity 4-color aurora vignette + obsidian glass HUD with native-refresh-rate virtual cursor &amp; <code>Esc</code> failsafe</sub>
  </p>
</div>

> [!NOTE]
> - **Platform Support**: Currently built for **Windows 10/11** only. **Linux** and **macOS** versions are in development and coming soon.
> - **Languages**: Currently available in **Simplified Chinese** and **English**; additional languages are being synced.

---

## Why AGYUse?

**AGYUse** brings OpenAI Codex / Google AI Studio-grade Computer Use capabilities natively to **Google Antigravity** on Windows 10/11. Built purely with Python 3.12, `uv`, MCP 2.x (Stdio), and Win32 UIA / `ctypes`, it requires **zero C++ compilation** and ships **no unsigned `.exe` binaries** (no Windows Defender false positives).

| Dimension | Traditional Screenshot GUI Agents | AGYUse |
| :--- | :--- | :--- |
| **Perception & Context** | Full-res screenshots + verbose JSON every turn, bloating context | **Compact UIA DSL + Incremental Diff (94%+ smaller multi-turn context) + on-demand HD `crop_box`** |
| **Background / Occluded Windows** | Switching back to chat causes focus drift and action failures | **`PrintWindow` background capture + focus-free UIA Pattern / `PostMessageW`**, smooth-focusing allowlisted windows only when needed |
| **Desktop + Mobile Mirroring** | Basic clicks only; typing takes 3–4 round trips | **Aligned with Google Computer Use**: atomic `type_text_at` (`clear_before_typing`/`press_enter`), `long_press`, `swipe`, `go_back`/`go_forward` |
| **High-DPI & CJK Input** | Click offsets at 150%+ scaling; dropped characters in IMEs | `PER_MONITOR_AWARE_V2` + `norm_1000` mapping; **UIA `ValuePattern` → `KEYEVENTF_UNICODE` → non-text-safe clipboard restore** |
| **Visual Feedback & Guardrails** | No status visibility or brittle hard blocks | **Aurora vignette + Obsidian Glass HUD + native-Hz virtual cursor**; physical `Esc` Failsafe + sensitive title/hotkey gating + `safety_decision` |

---

## Incremental UIA Diff

Instead of sending full-resolution screenshots or hundreds of JSON lines on every turn, **AGYUse** enables `compact=true` and `diff=true` by default—emitting a concise single-line DSL on the first capture, minimal deltas on subsequent turns, and automatic password redaction (`[REDACTED_PASSWORD]`):

```text
# Turn 1 (Initial compact UIA DSL)
hwnd:132450 "Notepad" [0,0,1000,1000]
e1 Edit "Text Editor" [12,84,988,960] #focused
e2 MenuItem "File(F)" [14,32,58,56]
...

# Turn 2 (Same window, no structural changes)
unchanged (42 nodes)

# Turn 3 (Partial UI update emits diff only)
~ e1 Edit "Text Editor" [12,84,988,960] val="Hello, AGYUse!" #focused
+ e9 Button "Save(S)" [420,580,500,620]
```

---

## Quick Start

### Prerequisites
- **OS**: Windows 10 / Windows 11 (64-bit)
- **Python**: 3.12+
- **Package Manager**: [`uv`](https://docs.astral.sh/uv/)

### One-Command Install for Google Antigravity

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
.\install.ps1
```

The installer automatically:
1. Deploys the plugin manifest, rules (`rules/AGENTS.md`), skills (`skills/agyuse/SKILL.md`), and source code to `%USERPROFILE%\.gemini\config\plugins\agyuse\`;
2. Creates an isolated virtual environment via `uv sync --python 3.12 --no-dev`;
3. Generates `mcp_config.json` locked to the install path (with all 5 core tools marked `"eager": true`).

Restart or refresh **Google Antigravity**, and **AGYUse Computer Use** will appear under **Plugins**.

### Uninstall

```powershell
.\install.ps1 -Uninstall
```

---

## Usage Examples

Once enabled in **Google Antigravity**, try natural-language desktop tasks such as:

- **CJK / Unicode Text Input**:
  > "Use AGYUse to observe the current desktop, open Notepad, and type a test paragraph with Chinese characters and punctuation."
- **Multi-Step Batch Execution**:
  > "Open Calculator and use `computer_batch` to perform a chained arithmetic calculation."
- **Policy & Safety Inspection**:
  > "Show my current AGYUse allowlist, host-app protection, and confirmation policy settings."

---

## Core MCP Tools

| Tool | Purpose | Key Parameters |
| :--- | :--- | :--- |
| **`computer_observe`** | Capture incremental-diff (`diff=true`) compact UIA DSL + optional `PrintWindow` / `crop_box` HD JPEG screenshot, issuing an `observation_id` | `target`, `compact`, `diff`, `include_screenshot`, `auto_screenshot_on_sparse_uia`, `annotate_uia`, `crop_box` |
| **`computer_act`** | Execute atomic `type_text_at` (`clear_before_typing`/`press_enter`), `long_press`, `swipe`, `scroll`, `go_back`/`go_forward`, click/drag/hotkey with background mode & `safety_decision` | `observation_id`, `action`, `ref_id` or `(x, y)`, `background_mode`, `safety_acknowledgement` |
| **`computer_batch`** | Execute up to 12 steps atomically, aborting immediately on safety blocks and returning a unified compact incremental-diff post-batch observation | `observation_id`, `steps[]`, `observe_after`, `background_mode`, `safety_acknowledgement` |
| **`computer_windows`** | Read-only enumeration of monitors (resolution, DPI scale, refresh rate) and visible top-level windows | `include_minimized`, `process_filter` |
| **`computer_policy`** | Manage 13 policy & overlay ops: allowlist (`allow_process`/`remove_process`), host protection, confirm mode/title keywords, virtual cursor & Aurora HUD (`release_hud`), auto-focus, and Failsafe hotkey/reset | `op`, `process_name`, `enabled`, `confirm_mode`, `keywords`, `failsafe_hotkey`, `reason` |

---

## 4-Layer Security Architecture

```mermaid
flowchart TD
    A["Agent initiates desktop action"] --> B["Layer 4: rules/AGENTS.md prefers CLI/Browser first"]
    B --> C["Layer 3: Antigravity hooks.json (PreToolUse)"]
    C -->|"confirm_required app / policy change"| D["Native confirmation prompt (ask / force_ask)"]
    C -->|"Failsafe locked / hard block"| E["Hard block (deny)"]
    C -->|"Allowlisted low-risk action"| F["In-process MCP Server guardrails"]
    D -->|"User approved"| F
    F --> G["Layer 1: Failsafe Sentinel (Physical Esc / Top-left corner)"]
    F --> H["Layer 2: PolicyEngine (Allowlist / Host protection / UAC & UIPI)"]
    G -->|"Not triggered"| H
    H -->|"Valid observation_id lease & bounds"| I["Win32 SendInput / UIA execution + JSONL audit"]
```

### Key Safeguards
- **Physical Failsafe**: Pressing physical **`Esc`** or moving the cursor into the primary screen's top-left 4px corner immediately locks execution (self-invoked `key("esc")` is masked to prevent false triggers).
- **Host Protection**: `protect_host_app` is enabled by default so the agent cannot click permission prompts inside `Antigravity.exe` itself.
- **Confirmation Tier**: Terminals and IDEs trigger Antigravity's native `ask` confirmation rather than hard-blocking, or can be tuned via `auto_approve_confirm_tier: true`.

<details>
<summary>Click to expand default security configuration (<code>policy.json</code>)</summary>

Persisted at `%PLUGIN_DATA%\policy.json` (or `%USERPROFILE%\.agyuse\policy.json` in standalone mode):

```json
{
  "allowlist": [
    "notepad.exe", "calc.exe", "mspaint.exe", "explorer.exe",
    "msedge.exe", "chrome.exe", "firefox.exe",
    "winword.exe", "excel.exe", "powerpnt.exe"
  ],
  "confirm_required": [
    "pwsh.exe", "powershell.exe", "cmd.exe", "wt.exe", "windowsterminal.exe",
    "code.exe", "cursor.exe", "devenv.exe",
    "regedit.exe", "taskmgr.exe", "mmc.exe", "control.exe", "systemsettings.exe"
  ],
  "host_processes": ["antigravity.exe"],
  "protect_host_app": true,
  "auto_approve_confirm_tier": false,
  "confirm_mode": "balanced",
  "confirm_hotkeys": [],
  "confirm_title_keywords": ["支付", "收银台", "付款", "checkout", "payment", "billing", "2fa", "两步验证", "双因素", "授权登录"],
  "visual_indicator": true,
  "ambient_hud": true,
  "cursor_smooth_move": true,
  "cursor_idle_sec": 2.0,
  "auto_focus_target": true,
  "failsafe_hotkey": "esc",
  "failsafe_corner": true
}
```

</details>

---

## Project Structure

```text
Antigravity-use/
├── assets/                # Logo & HUD preview assets
├── hooks/                 # Antigravity PreToolUse safety guard hook
├── rules/                 # AGENTS.md behavioral constraints
├── skills/agyuse/         # AGYUse skill instructions (SKILL.md)
├── src/agyuse/            # Core modules (MCP Server, UIA observer, background control, DPI, HUD, Failsafe, Policy)
├── tests/                 # Unit, contract, and live E2E tests
├── install.ps1            # Windows one-command installer/uninstaller
├── plugin.json            # Google Antigravity plugin manifest
└── pyproject.toml         # Python 3.12+ & pytest configuration
```

---

## Development & Testing

```powershell
# Install dev dependencies (including pytest)
uv sync --python 3.12 --extra dev

# Run all unit and contract tests
uv run --no-sync --python 3.12 pytest -v

# Run live desktop tests (DPI verification + notepad.exe Chinese input)
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

See [Contributing](CONTRIBUTING.md), [Changelog](CHANGELOG.md), and [Security Policy](SECURITY.md).

## License

Released under the [MIT License](LICENSE).
