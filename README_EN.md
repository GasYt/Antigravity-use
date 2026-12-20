<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>Antigravity-use (AGYUse)</h1>
  <p><strong>Native Windows &amp; macOS Computer Use Plugin for Google Antigravity</strong></p>
  <p>Incremental UIA Diff (94%+ Smaller Context) · Native Offline OCR Fallback · WinEvent Hot Cache · Background PiP Workbench · @App Scope Pinning · MCP App Console</p>

  <p>
    <a href="https://github.com/GasYt/Antigravity-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/Antigravity-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Tests-269%20passed-10B981?style=flat-square&logo=pytest&logoColor=white" alt="Tests 269 passed" />
    <img src="https://img.shields.io/badge/Version-v0.8.0-6366F1?style=flat-square" alt="Version v0.8.0" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20%7C%20macOS%2013%2B-0078D6?style=flat-square" alt="Windows 10/11 | macOS 13+" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="https://github.com/GasYt/Antigravity-use/stargazers"><img src="https://img.shields.io/github/stars/GasYt/Antigravity-use?style=flat-square&logo=github" alt="GitHub Stars" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square&logo=opensourceinitiative&logoColor=white" alt="MIT License" /></a>
  </p>

  <p>
    <a href="README.md">简体中文</a> | <strong>English</strong>
  </p>

  <p>
    <a href="#why-agyuse">Why AGYUse</a> ·
    <a href="#incremental-uia-diff">Context Savings</a> ·
    <a href="#end-to-end-workflow--technical-deep-dive">Architecture</a> ·
    <a href="#quick-start">Quick Start</a> ·
    <a href="#usage-examples">Examples</a> ·
    <a href="#core-mcp-tools">MCP Tools</a> ·
    <a href="#4-layer-security-architecture">Security</a> ·
    <a href="#faq">FAQ</a>
  </p>

  <p>
    <img src="assets/hud-preview-en.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="480" />
    <br />
    <sub>Antigravity 4-color aurora vignette + obsidian glass HUD with native-refresh-rate virtual cursor &amp; millisecond <code>Esc</code> failsafe</sub>
  </p>

  <table>
    <tr>
      <td align="center"><strong>94%+</strong><br /><sub>Multi-Turn Context Savings</sub></td>
      <td align="center"><strong>12 steps/call</strong><br /><sub>Millisecond Batching</sub></td>
      <td align="center"><strong>1.5s Timeout</strong><br /><sub>Resident UIA STA Pool</sub></td>
      <td align="center"><strong>4 Guardrails</strong><br /><sub>Hook + Policy + Failsafe</sub></td>
      <td align="center"><strong>0 Build Deps</strong><br /><sub>Pure Python + Win32 / Quartz</sub></td>
    </tr>
  </table>
</div>

> [!NOTE]
> - **Platform Support**: Now natively supports both **Windows 10/11** and **macOS (Apple Silicon / Intel)**; **Linux** support is still in development.
> - **Languages**: Currently available in **Simplified Chinese** and **English**; additional languages are being synced.

---

## Why AGYUse?

**AGYUse** brings OpenAI Codex / Google AI Studio-grade Computer Use capabilities natively to **Google Antigravity** on **Windows 10/11** and **macOS 13+**. Built purely with Python 3.12, `uv`, MCP 2.x (Stdio), Win32 UIA / `ctypes` on Windows, and native `Quartz CGWindow` + `AXUIElement` + `CGEvent` + Retina `norm_1000` on macOS, it requires **zero C++ compilation** and ships **no unsigned binaries** (no Windows Defender false positives).

| Dimension | Traditional Screenshot GUI Agents | AGYUse |
| :--- | :--- | :--- |
| **Perception & Context** | Full-res screenshots + verbose JSON every turn, bloating context | **Compact UIA / `AXUIElement` DSL (with Chromium/Electron `WM_GETOBJECT` wake-up & macOS menu traversal) + Incremental Diff (94%+ smaller) + WinEvent / macOS Window-Stack Hot Cache + Warm-Pipe Offline OCR (WinRT ~12.5ms / Vision) + HD `crop_box`** |
| **Background / Occluded Windows** | Switching back to chat causes focus drift and action failures | **Windows `PrintWindow` (with GPU black/transparent frame fallback to `PW_DEFAULT`/`mss`) / macOS `ScreenCaptureKit` & `Quartz CGWindow` capture + focus-free control + bottom-right PiP live preview workbench** |
| **Desktop + Mobile Mirroring** | Basic clicks only; typing takes 3–4 round trips | **Aligned with Skydive / Codex / Google Computer Use**: atomic `type_text_at`, `long_press`, `swipe`, `go_back`/`go_forward`, plus **local dynamic semantic selectors** (`match_name`/`match_role`) for millisecond popup-menu combos |
| **High-DPI & CJK Input** | Click offsets at 150%+ scaling or Retina displays; dropped characters in IMEs | Windows `PER_MONITOR_AWARE_V2` / macOS **Retina `norm_1000`** mapping; **UIA `ValuePattern` / `AXUIElement` → `KEYEVENTF_UNICODE` / `CGEvent` → non-text-safe clipboard restore** |
| **Visuals & Human-AI Co-Driving** | No status visibility or brittle lockouts on mouse movement | **Aurora vignette HUD + On-Screen Aurora Annotations (`aurora`/`step`/`confirm`/`laser_ring`) + virtual cursor** (dockless macOS GUI Helper + Retina 2x); **Soft Yield** on physical mouse move (no deadlock) + **Single/Double `Esc` graded control** + `safety_decision` |

---

## Incremental UIA Diff

Instead of sending full-resolution screenshots or hundreds of JSON lines on every turn, **AGYUse** enables `compact=true` and `diff=true` by default—emitting a concise single-line DSL on the first capture, minimal deltas on subsequent turns, and automatic password redaction (`[REDACTED_PASSWORD]`):

```text
# Turn 1 (Initial capture: window title is in top-level "window"; "uia" emits 2-tuple [cx,cy] center DSL)
{
  "observation_id": "obs_0001_a1b2",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) Untitled - Notepad",
  "uia": "e1 Edit \"Text Editor\" [500,522] #focused\ne2 MenuItem \"File(F)\" [36,44]"
}

# Turn 2 (Same window, no structural changes)
{
  "observation_id": "obs_0002_c3d4",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) Untitled - Notepad",
  "uia_diff": "unchanged (42 nodes)"
}

# Turn 3 (Partial UI update emits incremental diff only)
{
  "observation_id": "obs_0003_e5f6",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) Untitled - Notepad",
  "uia_diff": "~ e1 Edit \"Text Editor\" [500,522] val=\"Hello, AGYUse!\" #focused\n+ e9 Button \"Save(S)\" [460,600]"
}
```

---

## End-to-End Workflow & Technical Deep-Dive

```mermaid
flowchart LR
    Obs["1. Observe<br/>Compact UIA / AXUIElement DSL + Diff<br/>On-demand PrintWindow / CGWindow / crop_box"] --> Lease["2. Lease Issue<br/>Bind observation_id<br/>Window state & element coords"]
    Lease --> Guard["3. Dual Guardrails<br/>PreToolUse Hook + Failsafe<br/>PolicyEngine & Title Keywords"]
    Guard --> Exec["4. Hybrid Execution<br/>SendInput / CGEvent + Virtual Cursor<br/>Background UIA STA / AXUIElement"]
    Exec --> Diff["5. Delta Receipt & Audit<br/>Auto uia_diff return<br/>JSONL audit trail"]
```

<details>
<summary>Click to expand engine internals (3-tier CJK/Unicode input, STA timeout isolation, High-DPI mapping)</summary>

1. **3-Tier Lossless CJK / Unicode Input Pipeline**:
   - **Tier 1 (UIA `ValuePattern`)**: Only writes directly when `clear_before_typing=True` or the target control is currently empty, preventing accidental text overwrite;
   - **Tier 2 (`KEYEVENTF_UNICODE`)**: Dispatches hardware-level Unicode scan codes per character, bypassing IME candidate composition drops;
   - **Tier 3 (Clipboard Safe Fallback)**: Restores the user's original clipboard payload (including non-text formats) after multi-line or fallback paste.
2. **Background Control, GPU Frame Fallback & RTL Anti-Mirror Guard**:
   - `background_click_uia` and background text assignment run on a resident single-thread **UIA STA Worker** with a strict `1.5s` timeout circuit breaker and automatic `WM_GETOBJECT` wake-up (60s cache) for lazy Chromium/Electron/WebView2 accessibility trees;
   - `PrintWindow` capture automatically detects `WS_EX_LAYOUTRTL` windows as well as GPU-composited all-black/all-transparent bad frames, falling back through `PW_DEFAULT` → foreground `mss`; Windows WinRT OCR runs via a resident warm-pipe in-memory Worker (`~12.5ms` from the 2nd call, zero temp files).
3. **High-DPI & Retina `norm_1000` Coordinate System**:
   - Process-wide `PER_MONITOR_AWARE_V2` on Windows and native **Retina `norm_1000`** logical/physical scaling on macOS normalize any single or mixed-DPI multi-monitor setup (`100%`, `150%`, `200%`) into `[0..1000]` coordinates, paired with `crop_box` for crisp local HD inspection.
4. **macOS Native Backend & GUI Helper Stack**:
   - Prefers `ScreenCaptureKit` (`SCScreenshotManager`) and `Quartz CGWindow` for window enumeration and background capture, uses `AXUIElement` for accessibility tree traversal (including `AXMenu`/`AXPopover`/`AXSheet` menu traversal and `_MacOSWindowStateDriver` hot cache invalidation) and focus-free semantic actions, and injects high-precision pointer/keyboard & Unicode input via `CGEvent`; HUD/annotations/PiP render in Retina 2x via a resident dockless GUI Helper (`macos_hud_helper.py`).

</details>

---

## Quick Start

### Prerequisites
- **OS**: Windows 10 / Windows 11 (64-bit) or **macOS 13+ (Apple Silicon / Intel)**
- **Python**: 3.12+
- **Package Manager**: [`uv`](https://docs.astral.sh/uv/)

### One-Command Install for Google Antigravity

#### Windows (PowerShell)

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
.\install.ps1
```

#### macOS (Terminal)

```bash
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
chmod +x install.sh && ./install.sh
```

> [!IMPORTANT]
> **macOS Permissions**: Before running desktop observation or input actions on macOS, open **System Settings → Privacy & Security** and grant **Accessibility** and **Screen Recording** permissions to your terminal app (e.g., Terminal / iTerm2) and **Google Antigravity**.

The installer automatically:
1. Deploys the plugin manifest, rules (`rules/AGENTS.md`), skills (`skills/agyuse/SKILL.md`), and source code to `%USERPROFILE%\.gemini\config\plugins\agyuse\` (Windows) or `~/.gemini/config/plugins/agyuse/` (macOS);
2. Creates an isolated virtual environment via `uv sync --python 3.12 --no-dev`;
3. Generates `mcp_config.json` locked to the install path (with all 5 core tools marked `"eager": true`).

Restart or refresh **Google Antigravity**, and **AGYUse Computer Use** will appear under **Plugins**.

### Uninstall

- **Windows**:
  ```powershell
  .\install.ps1 -Uninstall
  ```
- **macOS**:
  ```bash
  ./install.sh --uninstall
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
| **`computer_observe`** | Capture incremental-diff (`diff=true`) compact UIA DSL (with WinEvent hot cache & native offline OCR fallback) + optional `PrintWindow` / `crop_box` HD JPEG screenshot | `target`, `compact`, `diff`, `ocr_fallback`, `include_screenshot`, `auto_screenshot_on_sparse_uia`, `annotate_uia`, `crop_box` |
| **`computer_act`** | Execute atomic `type_text_at`, `long_press`, `swipe`, `scroll`, `go_back`/`go_forward`, On-Screen Aurora Annotations (`annotate`/`clear_annotations`), dynamic selectors, & `safety_decision` | `observation_id`, `action`, `ref_id`/`(x, y)`/`match_name`, `annotate_style`, `background_mode`, `safety_acknowledgement` |
| **`computer_batch`** | Execute up to 12 steps atomically with local dynamic semantic selectors (`match_name`/`match_role`/`wait_appear_ms` + OCR fallback), soft yield, UI settle wait, & post-batch diff observation | `observation_id`, `steps[]`, `observe_after`, `background_mode`, `safety_acknowledgement` |
| **`computer_windows`** | Read-only enumeration of monitors (resolution, DPI scale, refresh rate) and visible top-level windows | `include_minimized`, `process_filter` |
| **`computer_policy`** | Manage 16 policy, `@App` Scope Pinning & MCP App sidebar console (`ui://agyuse/console.html`) ops: allowlist, host protection, confirm mode/keywords, HUD/cursor/PiP preview (`release_hud`, `pin_target`, `unpin_target`), auto-focus, & Failsafe | `op`, `process_name`, `target_hwnd`, `target_title`, `enabled`, `confirm_mode`, `keywords`, `failsafe_hotkey`, `reason` |

<details>
<summary>Click to expand all 21 <code>computer_act</code> actions &amp; 16 <code>computer_policy</code> operations</summary>

- **`computer_act` Actions (`action`)**:
  - **Mouse**: `click`, `double_click`, `right_click`, `middle_click`, `move`, `drag`, `scroll`
  - **Text & Keyboard**: `type`, `type_text_at` (atomic `clear_before_typing` & `press_enter`), `key`, `hotkey`
  - **Mobile / Touch Semantics**: `long_press`, `long_press_at`, `swipe`, `go_back`, `go_forward`
  - **On-Screen Aurora Annotations**: `annotate` (`aurora` / `step` / `confirm` / `laser_ring` with `annotate_box`), `clear_annotations`
  - **Window & Flow**: `focus_window`, `wait` (interruptible in milliseconds via soft yield or single/double `Esc`)
- **`computer_policy` Operations (`op`)**:
  - **Query, Scope Pin & Allowlist**: `get`, `pin_target`, `unpin_target`, `allow_process`, `remove_process`
  - **Safety Gating**: `set_confirm_mode` (`balanced` / `strict`), `set_protect_host_app`, `set_auto_approve_confirm_tier`, `set_confirm_title_keywords`
  - **HUD & UX**: `set_visual_indicator`, `set_ambient_hud`, `set_pip_preview`, `set_auto_focus_target`, `release_hud`
  - **Failsafe**: `set_failsafe_hotkey`, `reset_failsafe`

</details>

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
- **Soft Human Yield & Single/Double `Esc` Graded Control**: When the user moves the physical mouse away from the agent's registered point (`human_yield_threshold_px: 32`, `human_yield_grace_ms: 280`), AGYUse gracefully yields control (`status: "yielded_to_user"`) without writing a deadlock file. Under the default `failsafe_esc_mode: "double_lock"`, a single `Esc` triggers a lightweight soft interrupt (`soft_interrupted`), while a double-tap `Esc` within `450ms` (or moving into the top-left 4px corner) engages the hard `failsafe.lock` (`"single_lock"` mode is also supported).
- **Automatic Amber Confirm Pre-Highlight**: Any action returning `safety_decision: "require_confirmation"` automatically highlights the target region with an amber `confirm` overlay (`"⚠ 待确认操作"`) and updates the HUD status.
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
  "failsafe_corner": true,
  "human_yield_enabled": true,
  "human_yield_threshold_px": 32,
  "human_yield_grace_ms": 280,
  "failsafe_esc_mode": "double_lock",
  "esc_double_tap_ms": 450,
  "ocr_fallback": "auto",
  "hot_cache_enabled": true,
  "hot_cache_max_age_sec": 2.0,
  "ui_settle_enabled": true,
  "ui_settle_max_ms": 320,
  "pip_preview": true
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
├── install.sh             # macOS one-command installer/uninstaller
├── plugin.json            # Google Antigravity plugin manifest
└── pyproject.toml         # Python 3.12+ & pytest configuration
```

---

## Development & Testing

```powershell
# Install dev dependencies (including pytest, ruff, pytest-cov)
uv sync --python 3.12 --extra dev

# Run static lint check
uv run --no-sync --python 3.12 ruff check hooks tests

# Run all unit and contract tests
uv run --no-sync --python 3.12 pytest -v

# Run live desktop tests (DPI verification + notepad.exe Chinese input)
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

See [Contributing](CONTRIBUTING.md), [Changelog](CHANGELOG.md), and [Security Policy](SECURITY.md).

---

## FAQ

<details>
<summary>1. How do I recover after triggering the Failsafe lock, or after Soft Yield / single Esc?</summary>

- **Moving the mouse (Soft Yield) or single-tapping `Esc` (Soft Interrupt)**: Does NOT write a lock file; the HUD shows that control was yielded or paused, and you can immediately continue instructing the agent.
- **Double-tapping `Esc` or moving into the top-left 4px corner (Hard Lock)**: Halts all write actions and writes `failsafe.lock`. Ask the agent to invoke (or approve) `computer_policy(op="reset_failsafe")` to unlock.

</details>

<details>
<summary>2. Why are Task Manager, Registry Editor, or elevated admin windows blocked?</summary>

Due to Windows **UIPI (User Interface Privilege Isolation)** and AGYUse guardrails, standard-privilege processes cannot inject input into `consent.exe` (UAC) or elevated windows. AGYUse returns `safety_decision: "blocked"` upfront so the agent does not get stuck retrying.

</details>

<details>
<summary>3. How do I dismiss the Aurora HUD border after a task finishes?</summary>

The agent automatically calls the confirmation-free `computer_policy(op="release_hud")` at the end of a desktop workflow to fade out the HUD and virtual cursor. You can also toggle `set_ambient_hud` or `set_visual_indicator` permanently.

</details>

## License

Released under the [MIT License](LICENSE).
