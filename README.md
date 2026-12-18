<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>Antigravity-use (AGYUse)</h1>
  <p><strong>原生 Google Antigravity Windows 桌面 Computer Use 插件</strong></p>
  <p>增量 UIA 差分（多轮省 94%+ 上下文）· 毫秒级批处理 · 后台无焦点操控 · Google/Claude Computer Use 对齐 · Antigravity 极光 HUD</p>

  <p>
    <a href="https://github.com/GasYt/Antigravity-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/Antigravity-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Version-v0.5.0-6366F1?style=flat-square" alt="Version v0.5.0" />
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square&logo=opensourceinitiative&logoColor=white" alt="MIT License" /></a>
  </p>

  <p>
    <strong>简体中文</strong> | <a href="README_EN.md">English</a>
  </p>

  <p>
    <a href="#为什么选择-agyuse">核心优势</a> ·
    <a href="#增量-uia-差分效果">上下文瘦身</a> ·
    <a href="#快速安装">快速安装</a> ·
    <a href="#使用示例">使用示例</a> ·
    <a href="#核心-mcp-工具">MCP 工具</a> ·
    <a href="#四层安全架构">安全架构</a> ·
    <a href="#本地开发与测试">本地开发</a>
  </p>

  <p>
    <img src="assets/hud-preview.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="440" />
    <br />
    <sub>Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃 HUD（支持原生刷新率虚拟小鼠标与 <code>Esc</code> 急停）</sub>
  </p>
</div>

> [!NOTE]
> - **平台支持**：当前版本仅完成 **Windows 10/11** 平台开发，**Linux** 与 **macOS** 适配版本正在开发中，即将推出。
> - **多语言支持**：当前提供 **简体中文** 与 **English** 文档，更多语言正在同步中。

---

## 为什么选择 AGYUse？

**AGYUse** 对标 OpenAI Codex / Google AI Studio Computer Use，专为 **Google Antigravity** 与 Windows 10/11 桌面环境深度打磨。全部采用纯 Python 3.12 + `uv` + MCP 2.x (Stdio) + Win32 UIA / `ctypes` 实现，**零 C++ 编译依赖、零未签名 `.exe` 二进制分发**（无 Defender 误报困扰）。

| 能力维度 | 传统截图型 GUI 工具 | AGYUse |
| :--- | :--- | :--- |
| **桌面感知与上下文** | 每次全屏高分截图 + 冗余 JSON，上下文迅速撑爆 | **紧凑 UIA DSL + 增量差分（多轮省 94%+）+ 按需 `crop_box` 局部高清裁剪** |
| **后台/遮挡窗口** | 切回聊天窗就报前台漂移，操作频繁中断 | **`PrintWindow` 后台抓屏 + UIA Pattern / `PostMessage` 无焦点操控**，必要时平滑聚焦白名单窗口 |
| **桌面 + 移动端投屏** | 仅支持基础鼠标点击，输入需 3–4 轮往返 | **对齐 Google Computer Use**：原子 `type_text_at`（`clear_before_typing`/`press_enter`）、`long_press`、`swipe`、`go_back`/`go_forward` |
| **高 DPI 与中文输入** | 150%+ 缩放点击偏位，微软拼音漏字串码 | `PER_MONITOR_AWARE_V2` + `norm_1000` 坐标系；**UIA `ValuePattern` → `KEYEVENTF_UNICODE` → 剪贴板无损恢复** |
| **视觉反馈与安全护栏** | 无状态感知或硬阻断缺乏协议 | **极光柔雾 + 黑曜石毛玻璃 HUD + 原生刷新率虚拟小鼠标**；物理 `Esc` Failsafe + 敏感标题/热键 + `safety_decision` 协议 |

---

## 增量 UIA 差分效果

传统 GUI Agent 每轮交互都附带全屏高分辨率截图或数百行完整控件树；**AGYUse** 默认开启 `compact=true` 与 `diff=true`，首轮输出极简单行 DSL，后续轮次仅返回增量变更或极短状态行，并自动对密码框脱敏（`[REDACTED_PASSWORD]`）：

```text
# 第 1 轮（完整紧凑 UIA DSL）
hwnd:132450 "记事本" [0,0,1000,1000]
e1 Edit "文本编辑器" [12,84,988,960] #focused
e2 MenuItem "文件(F)" [14,32,58,56]
...

# 第 2 轮（同窗口无结构变化）
unchanged (42 nodes)

# 第 3 轮（窗口局部更新时仅输出差分）
~ e1 Edit "文本编辑器" [12,84,988,960] val="你好，AGYUse！" #focused
+ e9 Button "保存(S)" [420,580,500,620]
```

---

## 快速安装

### 前置要求
- **操作系统**：Windows 10 / Windows 11（64 位）
- **Python**：3.12+
- **包管理器**：[`uv`](https://docs.astral.sh/uv/)

### 一键部署到 Google Antigravity

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
.\install.ps1
```

安装脚本会自动完成：
1. 将插件清单、规则（`rules/AGENTS.md`）、技能（`skills/agyuse/SKILL.md`）与源码部署至 `%USERPROFILE%\.gemini\config\plugins\agyuse\`；
2. 使用 `uv sync --python 3.12 --no-dev` 创建独立虚拟环境；
3. 生成锁定安装目录路径的 `mcp_config.json`（5 个核心工具默认启用 `"eager": true`）。

重启或刷新 **Google Antigravity** 后，即可在 **Plugins** 中看到 **AGYUse Computer Use**。

### 卸载

```powershell
.\install.ps1 -Uninstall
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
| **`computer_observe`** | 采集增量差分紧凑 UIA DSL（多轮省 94%+ 上下文）并按需 `PrintWindow` / `crop_box` 局部高清截屏 | `target`, `compact`, `diff`, `include_screenshot`, `auto_screenshot_on_sparse_uia`, `annotate_uia`, `crop_box` |
| **`computer_act`** | 单步受控交互：原子输入（`type_text_at` 含 `clear_before_typing`/`press_enter`）、`long_press`/`swipe`/`scroll`/`go_back`/`go_forward`、后台无焦点与 `safety_decision` | `observation_id`, `action`, `ref_id` 或 `(x, y)`, `background_mode`, `safety_acknowledgement` |
| **`computer_batch`** | 顺序执行最多 12 步动作，遇安全拦截立即中止，末步统一返回增量差分观测 | `observation_id`, `steps[]`, `observe_after`, `background_mode`, `safety_acknowledgement` |
| **`computer_windows`** | 纯只读枚举显示器物理参数（分辨率、DPI 缩放、刷新率）与可见顶层窗口 | `include_minimized`, `process_filter` |
| **`computer_policy`** | 13 项策略与覆盖层管理：白名单（`allow_process`/`remove_process`）、宿主保护、确认模式/标题关键词、虚拟小鼠标与 HUD（含免确认 `release_hud`）、自动聚焦、Failsafe 热键与解锁 | `op`, `process_name`, `enabled`, `confirm_mode`, `keywords`, `failsafe_hotkey`, `reason` |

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
- **Failsafe 急停**：默认按下物理 **`Esc` 键** 或将鼠标移入主屏左上角 4px 热区立即触发锁定（AGYUse 自身执行 `key("esc")` 时自动屏蔽防误触）。
- **宿主保护**：`protect_host_app` 默认开启，防止 Agent 操控 `Antigravity.exe` 自己点击权限确认按钮；可按需手动关闭。
- **需确认层**：终端与 IDE 不再硬阻断，写入时默认唤醒 Antigravity `ask` 确认（支持一次允许或“始终允许”），也可配置 `auto_approve_confirm_tier: true`。

<details>
<summary>点击展开默认安全策略配置（<code>policy.json</code>）</summary>

策略持久化存储在 `%PLUGIN_DATA%\policy.json`（独立运行时为 `%USERPROFILE%\.agyuse\policy.json`）：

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
├── plugin.json            # Google Antigravity 插件清单
└── pyproject.toml         # Python 3.12+ 项目与测试配置
```

---

## 本地开发与测试

```powershell
# 安装开发依赖（含 pytest）
uv sync --python 3.12 --extra dev

# 运行全部无副作用单元测试与契约测试
uv run --no-sync --python 3.12 pytest -v

# 运行含本机桌面交互（DPI 校验 + notepad.exe 中文输入）的端到端测试
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

欢迎阅读 [贡献指南](CONTRIBUTING.md)、[更新日志](CHANGELOG.md) 与 [安全政策](SECURITY.md)。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
