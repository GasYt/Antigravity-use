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
    <strong>简体中文</strong> | <a href="README_EN.md">English</a> · <em>更多语言正在同步中</em>
  </p>

  <p>
    <img src="assets/hud-preview.png" alt="AGYUse Antigravity Obsidian Glass HUD Preview" width="420" />
  </p>
</div>

> [!NOTE]
> - **平台支持**：当前版本仅完成 **Windows 10/11** 平台开发，**Linux** 与 **macOS** 适配版本正在开发中，即将推出。
> - **多语言支持**：当前暂时仅提供 **简体中文** 与 **English**，更多语言正在同步中。

---

## 为什么选择 AGYUse？

**AGYUse** 对标 OpenAI Codex Computer Use，专为 **Google Antigravity** 与 Windows 10/11 桌面环境深度打磨。全部采用纯 Python 3.12 + `uv` + MCP (Stdio) + Win32 UIA / `ctypes` 实现，**零 C++ 编译依赖、零未签名 `.exe` 二进制分发**（无 Defender 误报困扰）。

| 能力维度 | 传统截图型 GUI 工具 | AGYUse |
| :--- | :--- | :--- |
| **桌面感知与上下文** | 每次全屏高分截图 + 冗余 JSON，上下文迅速撑爆 | **紧凑 UIA DSL（实测瘦身 79%+）+ 按需 `crop_box` 局部高清裁剪**（默认不附带隐式大图） |
| **后台/遮挡窗口** | 切回聊天窗就报前台漂移，操作频繁中断 | **`PrintWindow` 后台抓屏 + UIA Pattern / `PostMessage` 无焦点操控**，必要时平滑聚焦白名单窗口 |
| **桌面 + 移动端投屏** | 仅支持基础鼠标点击，输入需 3–4 轮往返 | **对齐 Google Computer Use**：原子 `type_text_at`（`clear_before_typing`/`press_enter`）、`long_press`、`swipe`、`go_back`/`go_forward` |
| **高 DPI 与中文输入** | 150%+ 缩放点击偏位，微软拼音漏字串码 | `PER_MONITOR_AWARE_V2` + `norm_1000` 坐标系；**UIA `ValuePattern` → `KEYEVENTF_UNICODE` → 剪贴板无损恢复** |
| **视觉反馈与安全护栏** | 无状态感知或硬阻断缺乏协议 | **Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃 HUD + 原生刷新率（VSync）虚拟小鼠标与动作微标签**；物理 `Esc` Failsafe + 敏感标题/热键 + `safety_decision` 确认协议 |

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

---

## 快速安装

### 前置要求
- Windows 10 / Windows 11（64 位）
- Python 3.12+
- [`uv`](https://docs.astral.sh/uv/) 包管理器

### 一键部署到 Google Antigravity

```powershell
git clone https://github.com/GasYt/Antigravity-use.git
cd Antigravity-use
.\install.ps1
```

安装脚本会自动完成：
1. 将插件清单、规则、技能与源码部署至 `%USERPROFILE%\.gemini\config\plugins\agyuse\`；
2. 使用 `uv sync --python 3.12 --no-dev` 创建独立虚拟环境；
3. 生成锁定安装目录路径的 `mcp_config.json`（5 个核心工具默认启用 `"eager": true`）。

重启或刷新 Google Antigravity 后，即可在 **Plugins** 中看到 **AGYUse Computer Use**。

### 卸载

```powershell
.\install.ps1 -Uninstall
```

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

## 安全策略配置（`policy.json`）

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

- **Failsafe 急停**：默认按下物理 **`Esc` 键** 或将鼠标移入主屏左上角 4px 热区立即触发锁定（AGYUse 自身执行 `key("esc")` 时自动屏蔽防误触）。
- **宿主保护**：`protect_host_app` 默认开启，防止 Agent 操控 `Antigravity.exe` 自己点击权限确认按钮；可按需手动关闭。
- **需确认层**：终端与 IDE 不再硬阻断，写入时默认唤醒 Antigravity `ask` 确认（支持一次允许或“始终允许”），也可配置 `auto_approve_confirm_tier: true`。

---

## 本地开发与测试

```powershell
# 安装开发依赖（含 pytest）
uv sync --python 3.12 --extra dev

# 运行全部无副作用单元测试
uv run --no-sync --python 3.12 pytest -v

# 运行含本机桌面交互（DPI 校验 + notepad.exe 中文输入）的端到端测试
$env:AGYUSE_RUN_LIVE_TESTS = "1"
uv run --no-sync --python 3.12 pytest -v
```

欢迎阅读 [贡献指南](CONTRIBUTING.md) 与 [更新日志](CHANGELOG.md)。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。
