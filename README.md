<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>Antigravity-use (AGYUse)</h1>
  <p><strong>原生 Google Antigravity Windows &amp; macOS 双平台桌面 Computer Use 插件</strong></p>
  <p>增量 UIA 差分（多轮省 94%+ 上下文）· 原生离线 OCR 兜底 · WinEvent 热缓存 · 后台 PiP 工作台 · @App 靶向围栏 · MCP App 控制台</p>

  <p>
    <a href="https://github.com/GasYt/Antigravity-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/Antigravity-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Tests-314%20passed-10B981?style=flat-square&logo=pytest&logoColor=white" alt="Tests 314 passed" />
    <img src="https://img.shields.io/badge/Version-v0.8.1-6366F1?style=flat-square" alt="Version v0.8.1" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11%20%7C%20macOS%2013%2B-0078D6?style=flat-square" alt="Windows 10/11 | macOS 13+" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="https://github.com/GasYt/Antigravity-use/stargazers"><img src="https://img.shields.io/github/stars/GasYt/Antigravity-use?style=flat-square&logo=github" alt="GitHub Stars" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square&logo=opensourceinitiative&logoColor=white" alt="MIT License" /></a>
  </p>

  <p>
    <strong>简体中文</strong> | <a href="README_EN.md">English</a>
  </p>

  <p>
    <a href="#为什么选择-agyuse">核心优势</a> ·
    <a href="#增量-uia-差分效果">上下文瘦身</a> ·
    <a href="#端到端工作流与技术深潜">架构与技术</a> ·
    <a href="#快速安装">快速安装</a> ·
    <a href="#使用示例">使用示例</a> ·
    <a href="#核心-mcp-工具">MCP 工具</a> ·
    <a href="#四层安全架构">安全架构</a> ·
    <a href="#常见问题-faq">FAQ</a>
  </p>

  <p>
    <img src="assets/hud-preview.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="480" />
    <br />
    <sub>Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃 HUD（支持原生刷新率虚拟小鼠标与物理 <code>Esc</code> 毫秒级急停）</sub>
  </p>

  <table>
    <tr>
      <td align="center"><strong>94%+</strong><br /><sub>多轮上下文压缩</sub></td>
      <td align="center"><strong>12 步/次</strong><br /><sub>毫秒级批量编排</sub></td>
      <td align="center"><strong>1.5s 熔断</strong><br /><sub>常驻 STA 防卡死</sub></td>
      <td align="center"><strong>4 层防线</strong><br /><sub>Hook + 策略 + 急停</sub></td>
      <td align="center"><strong>0 编译依赖</strong><br /><sub>纯 Python + Win32 / Quartz</sub></td>
    </tr>
  </table>
</div>

> [!NOTE]
> - **平台支持**：原生支持 **Windows 10/11** 与 **macOS 13+ (Apple Silicon / Intel)** 双平台。
> - **多语言支持**：当前提供 **简体中文** 与 **English** 文档。

---

## 为什么选择 AGYUse？

**AGYUse** 对标 OpenAI Codex / Google AI Studio Computer Use，专为 **Google Antigravity** 与 **Windows 10/11 + macOS 13+** 桌面环境深度打磨。Windows 端基于纯 Python 3.12 + `uv` + MCP 2.x (Stdio) + Win32 UIA / `ctypes`，macOS 端基于原生 `Quartz CGWindow` + `AXUIElement` + `CGEvent` + Retina `norm_1000`，**零 C++ 编译依赖、零未签名二进制分发**（无 Defender 误报困扰）。

| 能力维度 | 传统截图型 GUI 工具 | AGYUse |
| :--- | :--- | :--- |
| **桌面感知与上下文** | 每次全屏高分截图 + 冗余 JSON，上下文迅速撑爆 | **紧凑 UIA / `AXUIElement` DSL（含 Chromium/Electron `WM_GETOBJECT` 唤醒与 macOS 菜单穿透）+ 增量差分（多轮省 94%+）+ WinEvent / macOS 窗口栈热缓存 + 热管道离线 OCR（WinRT ~12.5ms / Vision）+ 按需 `crop_box`** |
| **后台/遮挡窗口** | 切回聊天窗就报前台漂移，操作频繁中断 | **Windows `PrintWindow`（含 GPU 坏帧自动回退 `PW_DEFAULT`/`mss`）/ macOS `ScreenCaptureKit` & `Quartz CGWindow` 后台抓屏 + 无焦点操控 + 右下角 PiP 画中画实时预览浮窗** |
| **桌面 + 移动端投屏** | 仅支持基础鼠标点击，输入需 3–4 轮往返 | **对标超越 OpenAI Skydive / Codex / Google Computer Use**：原子 `type_text_at`、`long_press`、`swipe`、`go_back`/`go_forward`、**三档物理节奏引擎 `speed_profile`（`deliberate`/`balanced`/`fast`）**、**本地动态语义选择器** + **步骤级预期断言熔断（`expect_window_title`/`expect_node_name`）** |
| **高 DPI 与中文输入** | 150%+ 缩放或 Retina 屏点击偏位，输入法漏字串码 | Windows `PER_MONITOR_AWARE_V2` / macOS **Retina `norm_1000`** 坐标系；**UIA `ValuePattern` / `AXUIElement` → `KEYEVENTF_UNICODE` / `CGEvent` → 双平台非文本保护剪贴板无损恢复** |
| **视觉反馈与人机共驾** | 无状态感知或抢鼠标直接报错锁死 | **极光柔雾 HUD + 屏幕极光圈注（`aurora`/`step`/`confirm`/`laser_ring`）+ 虚拟小鼠标**（macOS 独立无 Dock GUI Helper + Retina 2x）；**键鼠双模态物理柔性让权**（鼠标偏离或前台打字均平滑 `yielded_to_user`，后台免打扰）+ **单/双击 `Esc` 分级控制** + `safety_decision` |

---

## 增量 UIA 差分效果

传统 GUI Agent 每轮交互都附带全屏高分辨率截图或数百行完整控件树；**AGYUse** 默认开启 `compact=true` 与 `diff=true`，首轮输出极简单行 DSL，后续轮次仅返回增量变更或极短状态行，并自动对密码框脱敏（`[REDACTED_PASSWORD]`）：

```text
# 第 1 轮（首次观测：窗口标题位于外层 JSON 的 "window" 字段，uia 为 2 元中心点 [cx,cy] 单行 DSL）
{
  "observation_id": "obs_0001_a1b2",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) 无标题 - 记事本",
  "uia": "e1 Edit \"文本编辑器\" [500,522] #focused\ne2 MenuItem \"文件(F)\" [36,44]"
}

# 第 2 轮（同窗口无结构变化）
{
  "observation_id": "obs_0002_c3d4",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) 无标题 - 记事本",
  "uia_diff": "unchanged (42 nodes)"
}

# 第 3 轮（窗口局部更新时仅输出差分）
{
  "observation_id": "obs_0003_e5f6",
  "target": "hwnd:132450",
  "window": "notepad.exe (hwnd:132450) 无标题 - 记事本",
  "uia_diff": "~ e1 Edit \"文本编辑器\" [500,522] val=\"你好，AGYUse！\" #focused\n+ e9 Button \"保存(S)\" [460,600]"
}
```

---

## 端到端工作流与技术深潜

```mermaid
flowchart LR
    Obs["1. 观测感知<br/>UIA / AXUIElement 紧凑树 + 增量 Diff<br/>按需 PrintWindow / CGWindow / crop_box"] --> Lease["2. 租约签发<br/>生成 observation_id<br/>绑定窗口状态与元素坐标"]
    Lease --> Guard["3. 双重门禁校验<br/>PreToolUse Hook + Failsafe<br/>PolicyEngine 白名单与敏感词"]
    Guard --> Exec["4. 混合执行引擎<br/>SendInput / CGEvent + 虚拟小鼠标<br/>后台 UIA STA / AXUIElement"]
    Exec --> Diff["5. 增量回执与审计<br/>自动返回 uia_diff<br/>写入 JSONL 审计日志"]
```

<details>
<summary>点击展开核心引擎技术细节（三段式中文输入、STA 超时隔离、高 DPI 映射）</summary>

1. **三段式中文 / Unicode 无损输入引擎**：
   - **第一段（UIA `ValuePattern`）**：仅在 `clear_before_typing=True` 或目标控件当前为空时直接赋值，避免覆盖已有内容；
   - **第二段（`KEYEVENTF_UNICODE`）**：逐字符发送硬件级 Unicode 扫描码，彻底绕开微软拼音/搜狗输入法候选词截断与漏字问题；
   - **第三段（剪贴板无损回退）**：在长文本或多行文本兜底粘贴后自动恢复用户原剪贴板内容（含非文本格式保护）。
2. **后台无焦点操控、GPU 坏帧回退与 RTL 防镜像保护**：
   - `background_click_uia` 与后台文本赋值统一通过常驻单线程 **UIA STA Worker** 执行并强制 `1.5s` 超时熔断，自动发送 `WM_GETOBJECT`（60s 缓存）唤醒 Chromium/Electron/WebView2 惰性无障碍树；
   - `PrintWindow` 后台抓屏自动检测 `WS_EX_LAYOUTRTL` 镜像窗口与 GPU 硬件合成全黑/全透明坏帧，命中时自动多级回退至 `PW_DEFAULT` 或前台 `mss`；Windows WinRT OCR 采用常驻热管道内存流 Worker（零磁盘临时文件，第 2 次起 `~12.5ms`）。
3. **高 DPI 与 Retina `norm_1000` 统一坐标系**：
   - Windows 进程级启用 `PER_MONITOR_AWARE_V2`，macOS 原生适配 **Retina `norm_1000`** 逻辑/物理像素映射，无论单屏 100% 还是双屏异构 150%/200% 缩放，对外统一使用 `[0..1000]` 归一化坐标；支持 `crop_box` 局部高清原图裁剪，小图标与密集表格也能精准定位。
4. **macOS 原生后端与 GUI Helper 技术栈**：
   - 优先使用 `ScreenCaptureKit`（`SCScreenshotManager`）与 `Quartz CGWindow` 枚举窗口并后台捕获，`AXUIElement` 遍历可访问性控件树（支持 `AXMenu`/`AXPopover`/`AXSheet` 菜单穿透与 `_MacOSWindowStateDriver` 窗口栈热缓存）并执行无焦点语义操作，结合 `CGEvent` 注入高精度键鼠与 Unicode 文本事件；HUD/圈注/PiP 由独立无 Dock 图标常驻 GUI Helper（`macos_hud_helper.py`）以 Retina 2x 高清渲染。

</details>

---

## 快速安装

### 前置要求
- **操作系统**：Windows 10 / Windows 11（64 位）或 **macOS 13+（Apple Silicon / Intel）**
- **Python**：3.12+
- **包管理器**：[`uv`](https://docs.astral.sh/uv/)

### 一键部署到 Google Antigravity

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
> **macOS 系统权限开启说明**：首次在 macOS 上运行桌面观测或键鼠操控前，请前往 **系统设置 → 隐私与安全性**，为你的终端应用（如 Terminal / iTerm2）及 **Google Antigravity** 开启 **辅助功能 (Accessibility)** 与 **屏幕录制 (Screen Recording)** 权限。

安装脚本会自动完成：
1. 将插件清单、规则（`rules/AGENTS.md`）、技能（`skills/agyuse/SKILL.md`）与源码部署至 `%USERPROFILE%\.gemini\config\plugins\agyuse\`（Windows）或 `~/.gemini/config/plugins/agyuse/`（macOS）；
2. 使用 `uv sync --python 3.12 --no-dev` 创建独立虚拟环境；
3. 生成锁定安装目录路径的 `mcp_config.json`（5 个核心工具默认启用 `"eager": true`）。

重启或刷新 **Google Antigravity** 后，即可在 **Plugins** 中看到 **AGYUse Computer Use**。

### 卸载

- **Windows**：
  ```powershell
  .\install.ps1 -Uninstall
  ```
- **macOS**：
  ```bash
  ./install.sh --uninstall
  ```

---

## 使用示例

安装启用后，你可以直接在 **Google Antigravity** 对话中下达桌面任务指令：

- **中文输入与文档编辑**：
  > 「使用 AGYUse 观测当前桌面窗口，并在记事本中输入一段包含中文和符号的测试文本」
- **多步批处理操控**：
  > 「打开计算器并使用 `computer_batch` 完成一次连贯计算操作」
- **策略与权限自检**：
  > 「查看当前 AGYUse 安全白名单、宿主保护与确认策略配置」

---

## 核心 MCP 工具

| 工具 | 职责 | 关键参数 |
| :--- | :--- | :--- |
| **`computer_observe`** | 采集增量差分紧凑 UIA DSL（含 WinEvent 热缓存与原生离线 OCR 兜底）并按需 `PrintWindow` / `crop_box` 局部高清截屏 | `target`, `compact`, `diff`, `ocr_fallback`, `include_screenshot`, `auto_screenshot_on_sparse_uia`, `annotate_uia`, `crop_box` |
| **`computer_act`** | 单步受控交互：原子输入（`type_text_at`）、`long_press`/`swipe`/`scroll`/`go_back`/`go_forward`、屏幕极光圈注（`annotate`/`clear_annotations`）、动态选择器、三档调速与预期断言 | `observation_id`, `action`, `ref_id`/`(x, y)`/`match_name`, `speed_profile`, `expect_window_title`, `expect_node_name`, `annotate_style`, `background_mode`, `safety_acknowledgement` |
| **`computer_batch`** | 顺序执行最多 12 步动作，支持本地动态语义选择器（`match_name`/`match_role`/`wait_appear_ms` + OCR 兜底）、步骤级预期断言熔断、三档节奏调速、键鼠双模态柔性让权与末步增量差分观测 | `observation_id`, `steps[]`（含 `speed_profile`, `expect_window_title`, `expect_node_name`）, `observe_after`, `background_mode`, `safety_acknowledgement` |
| **`computer_windows`** | 纯只读枚举显示器物理参数（分辨率、DPI 缩放、刷新率）与可见顶层窗口 | `include_minimized`, `process_filter` |
| **`computer_policy`** | 16 项策略、`@App` 靶向围栏、性能遥测（`telemetry`）与侧边栏控制台（`ui://agyuse/console.html`）：白名单、宿主保护、确认模式/关键词、三档调速配置（可选 `speed_profile`/`control_keywords`）、HUD/虚拟小鼠标/PiP 预览、自动聚焦与 Failsafe 解锁 | `op`, `process_name`, `target_hwnd`, `target_title`, `enabled`, `confirm_mode`, `keywords`, `speed_profile`, `control_keywords`, `failsafe_hotkey`, `reason` |

<details>
<summary>点击展开 <code>computer_act</code> 全部 21 种动作与 <code>computer_policy</code> 16 项操作清单</summary>

- **`computer_act` 支持的动作（`action`）**：
  - **鼠标交互**：`click`、`double_click`、`right_click`、`middle_click`、`move`、`drag`、`scroll`
  - **文本与键盘**：`type`、`type_text_at`（支持 `clear_before_typing` 与 `press_enter` 原子组合）、`key`、`hotkey`
  - **移动端投屏 / 触控语义**：`long_press`、`long_press_at`、`swipe`、`go_back`、`go_forward`
  - **屏幕极光圈注**：`annotate`（支持 `aurora` / `step` / `confirm` / `laser_ring` 4 种风格与 `annotate_box`）、`clear_annotations`
  - **窗口与流控**：`focus_window`、`wait`（支持物理鼠标柔性让权与单/双击 `Esc` 毫秒级中断）
- **`computer_policy` 支持的操作（`op`）**：
  - **查询、围栏与白名单**：`get`、`pin_target`、`unpin_target`、`allow_process`、`remove_process`
  - **安全门控**：`set_confirm_mode`（`balanced` / `strict`）、`set_protect_host_app`、`set_auto_approve_confirm_tier`、`set_confirm_title_keywords`
  - **视觉与交互体验**：`set_visual_indicator`、`set_ambient_hud`、`set_pip_preview`、`set_auto_focus_target`、`release_hud`
  - **急停管理**：`set_failsafe_hotkey`、`reset_failsafe`

</details>

---

## 四层安全架构

```mermaid
flowchart TD
    A["Agent 发起桌面操作"] --> B["Layer 4: rules/AGENTS.md 约束优先使用 CLI/浏览器"]
    B --> C["Layer 3: Antigravity hooks.json (PreToolUse)"]
    C -->|"confirm_required 应用 / 策略变更"| D["原生确认弹窗 (ask / force_ask，可配置自动放行)"]
    C -->|"Failsafe 已锁定 / 绝对禁止"| E["硬拦截 (deny)"]
    C -->|"白名单低风险放行"| F["MCP Server 进程内执行前防线"]
    D -->|"用户允许"| F
    F --> G["Layer 1: Failsafe 后台哨兵 (物理 Esc / 左上角热区)"]
    F --> H["Layer 2: PolicyEngine (白名单 / 宿主保护 / UAC & UIPI 检测)"]
    G -->|"未触发"| H
    H -->|"通过 observation_id 租约与落点校验"| I["Win32 SendInput / UIA 执行 + JSONL 审计"]
```

### 核心安全机制
- **键鼠双模态柔性让权（Soft Yield）与单/双击 `Esc` 分级控制**：前台操控窗口期内，若用户主动移动物理鼠标偏离目标（默认阈值 `32px`、宽限期 `280ms`）或敲击非 `Esc` 物理键盘打字/导航键接管（`human_keyboard_yield_enabled: true`，严格检测 `0x8000` 上升沿并屏蔽 Agent 自注入按键），AGYUse 立即优雅让出控制权（`status: "yielded_to_user"`，绝不写死锁文件；后台无焦点并发模式免受前台打字干扰）；默认 `failsafe_esc_mode: "double_lock"` 下，单击 `Esc` 触发轻量软中断暂停当前批次，**`450ms` 内双击 `Esc`** 或移入虚拟桌面外角 4px 热区方才触发全局 `failsafe.lock` 硬锁定（也支持配置为 `"single_lock"`）。
- **高危控件语义检查点与自动琥珀圈注**：除窗口标题与受控热键外，点击/输入目标命中 `confirm_control_keywords`（如“永久删除”“清空回收站”“格式化磁盘”“确认支付”等不可逆控件）时同样在 `PreToolUse` Hook 与进程内双层拦截并返回 `safety_decision: "require_confirmation"`，自动在目标区域绘制 `confirm` 琥珀金警示框（`"⚠ 待确认操作"`）。
- **宿主保护**：`protect_host_app` 默认开启，防止 Agent 操控 `Antigravity.exe` / `antigravity` 自己点击权限确认按钮；可按需手动关闭。
- **需确认层**：双平台终端与 IDE（Windows `pwsh.exe`/`cmd.exe`/`code.exe`、macOS `terminal`/`iterm2`/`code` 等）写入时默认唤醒 Antigravity `ask` 确认（支持一次允许或“始终允许”），也可配置 `auto_approve_confirm_tier: true`。

<details>
<summary>点击展开跨平台默认安全策略配置（<code>policy.json</code>）</summary>

策略持久化存储在 `%PLUGIN_DATA%\policy.json`（独立运行时为 `%USERPROFILE%\.agyuse\policy.json` 或 `~/.agyuse/policy.json`），默认内置 Windows + macOS 双平台应用分级与 Skydive 对标调速/遥测参数：

```json
{
  "allowlist": [
    "notepad.exe", "calc.exe", "mspaint.exe", "explorer.exe",
    "msedge.exe", "chrome.exe", "firefox.exe", "winword.exe", "excel.exe", "powerpnt.exe",
    "textedit", "calculator", "preview", "finder", "notes", "safari",
    "google chrome", "firefox", "microsoft edge", "pages", "numbers", "keynote"
  ],
  "confirm_required": [
    "pwsh.exe", "powershell.exe", "cmd.exe", "wt.exe", "windowsterminal.exe",
    "code.exe", "cursor.exe", "devenv.exe", "regedit.exe", "taskmgr.exe",
    "terminal", "iterm2", "code", "cursor", "system settings", "activity monitor", "keychain access"
  ],
  "host_processes": ["antigravity", "antigravity.exe"],
  "protect_host_app": true,
  "auto_approve_confirm_tier": false,
  "confirm_mode": "balanced",
  "confirm_hotkeys": [],
  "confirm_title_keywords": ["支付", "收银台", "付款", "checkout", "payment", "billing", "2fa", "两步验证", "双因素", "授权登录"],
  "confirm_control_keywords": ["永久删除", "清空回收站", "格式化磁盘", "确认支付", "立即转账", "permanently delete", "empty recycle bin", "format disk", "confirm payment"],
  "speed_profile": "balanced",
  "visual_indicator": true,
  "ambient_hud": true,
  "cursor_smooth_move": true,
  "cursor_idle_sec": 2.0,
  "auto_focus_target": true,
  "failsafe_hotkey": "esc",
  "failsafe_corner": true,
  "human_yield_enabled": true,
  "human_keyboard_yield_enabled": true,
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

## 项目结构

```text
Antigravity-use/
├── assets/                # 图标与 HUD 预览素材
├── hooks/                 # Antigravity PreToolUse 安全守卫钩子
├── rules/                 # AGENTS.md 常驻行为约束规则
├── skills/agyuse/         # AGYUse 技能说明 (SKILL.md)
├── src/agyuse/            # 核心实现（MCP Server、UIA 观测、后台操控、DPI、HUD、Failsafe、Policy）
├── tests/                 # 单元测试、契约测试与实机 E2E 测试
├── install.ps1            # Windows 一键部署/卸载脚本
├── install.sh             # macOS 一键部署/卸载脚本
├── plugin.json            # Google Antigravity 插件清单
└── pyproject.toml         # Python 3.12+ 项目与测试配置
```

---

## 本地开发与测试

```powershell
# 安装开发依赖（含 pytest、ruff、pytest-cov）
uv sync --python 3.12 --extra dev

# 运行静态代码检查（覆盖核心源码 src、Hook 与测试）
uv run --no-sync --python 3.12 ruff check src hooks tests

# 运行全部无副作用单元测试与契约测试
uv run --no-sync --python 3.12 pytest -v

# 运行含本机桌面交互（DPI 校验 + notepad.exe 中文输入）的端到端测试
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

欢迎阅读 [OpenAI Skydive 对标与全仓库审计报告](docs/SKYDIVE_BENCHMARK_AND_AUDIT.md)、[贡献指南](CONTRIBUTING.md)、[更新日志](CHANGELOG.md) 与 [安全政策](SECURITY.md)。

---

## 常见问题 (FAQ)

<details>
<summary>1. 双击 Esc 触发 Failsafe 急停锁定后如何恢复？如果只是移动鼠标或单击 Esc 呢？</summary>

- **移动鼠标（柔性让权）或单击 `Esc`（软中断）**：不会写入死锁文件，HUD 会提示已自动让出控制权或暂停当前操作，你可直接继续对话让 Agent 执行下一轮操作。
- **双击 `Esc` 或移入主屏左上角 4px 热区（硬锁定）**：AGYUse 会熔断所有写操作并写入锁定文件。只需让 Agent 调用或由用户批准执行 `computer_policy(op="reset_failsafe")` 即可解除锁定。

</details>

<details>
<summary>2. 为什么任务管理器、注册表或管理员权限窗口无法操作？</summary>

受 Windows **UIPI（用户界面特权隔离）** 机制与 AGYUse 安全护栏保护，普通权限进程无法向 `consent.exe`（UAC）或高完整性级别进程注入输入，AGYUse 会在动作执行前直接返回 `safety_decision: "blocked"` 防止 Agent 陷入死循环。

</details>

<details>
<summary>3. 如何关闭任务结束后的极光 HUD 边框？</summary>

Agent 在桌面任务完成后会自动调用免确认的 `computer_policy(op="release_hud")` 优雅淡出 HUD 与虚拟小鼠标；你也可以随时通过 `set_ambient_hud` / `set_visual_indicator` 永久切换开关。

</details>

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
