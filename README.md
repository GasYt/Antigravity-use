<div align="center">
  <img src="assets/logo.svg" width="112" height="112" alt="AGYUse Logo" />
  <h1>AGYUse</h1>
  <p><strong>原生 Google Antigravity Windows 桌面 Computer Use 插件</strong></p>
  <p>UIA Tree-first + 按需视觉双模态 · 150%+ 高 DPI 一等映射 · 中文 IME 三级无损输入 · 四层可配置安全护栏</p>

  <p>
    <a href="https://github.com/GasYt/AGY-use/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/GasYt/AGY-use/ci.yml?branch=main&style=flat-square&logo=github" alt="CI" /></a>
    <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
    <img src="https://img.shields.io/badge/Platform-Windows%2010%2F11-0078D6?style=flat-square&logo=windows&logoColor=white" alt="Windows 10/11" />
    <img src="https://img.shields.io/badge/MCP-2.x%20Stdio-6366F1?style=flat-square" alt="MCP 2.x" />
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-10B981?style=flat-square" alt="MIT License" /></a>
  </p>

  <p>
    <strong>简体中文</strong> | <a href="README_EN.md">English</a>
  </p>
</div>

---

## 为什么选择 AGYUse？

**AGYUse** 对标 OpenAI Codex Computer Use，专为 **Google Antigravity** 与 Windows 10/11 桌面环境深度打磨。全部采用纯 Python 3.12 + `uv` + MCP (Stdio) + Win32 UIA / `ctypes` 实现，**零 C++ 编译依赖、零未签名 `.exe` 二进制分发**（无 Defender 误报困扰）。

| 能力维度 | 传统截图型 GUI 工具 | AGYUse |
| :--- | :--- | :--- |
| **桌面感知模式** | 每次都全屏截图，Token 消耗大、文字识别易误判 | **UIA Tree-first + 按需内联截图**（支持 SoM `e1, e2...` 编号与自动密码脱敏） |
| **高 DPI 缩放（150%/200%）** | 常出现逻辑/物理像素混用导致的点击偏位 | 启动即锁定 `PER_MONITOR_AWARE_V2`，全链路 **`norm_1000` 统一坐标系** |
| **中文输入法（微软拼音）** | 直接模拟按键常漏字、吞字或变成英文拼音字母 | **三级降级**：UIA `ValuePattern` → `KEYEVENTF_UNICODE` → 原子剪贴板恢复 |
| **动作延迟** | 一动一截、每步多轮模型往返 | **`computer_batch` 单次最多 12 步原子执行**，末步统一返回最新观测 |
| **安全护栏** | 缺少进程边界或容易自我批准确认按钮 | **四层可控护栏**：物理 `Esc` Failsafe、进程分级、宿主保护与 `PreToolUse` 钩子 |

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
git clone https://github.com/GasYt/AGY-use.git
cd AGY-use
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
| **`computer_observe`** | 采集精简 UIA 树并按需内联回传压缩截图，签发 30s `observation_id` 租约 | `target`, `include_uia`, `include_screenshot`, `annotate_uia` |
| **`computer_act`** | 执行单步点击、双击、右键、拖拽、滚动、文本输入、按键或窗口置前 | `observation_id`, `action`, `ref_id` 或 `(x, y)`, `input_method` |
| **`computer_batch`** | 顺序执行最多 12 步动作，遇安全拦截立即中止，末步统一观测 | `observation_id`, `steps[]`, `observe_after`, `include_screenshot` |
| **`computer_windows`** | 纯只读枚举显示器物理参数（分辨率、DPI 缩放）与可见顶层窗口 | `include_minimized`, `process_filter` |
| **`computer_policy`** | 查询与管理白名单、宿主保护开关、确认层级与 Failsafe 急停解锁 | `op`, `process_name`, `enabled`, `confirm_mode`, `failsafe_hotkey` |

---

## 安全策略配置（`policy.json`）

策略持久化存储在 `%PLUGIN_DATA%\policy.json`（独立运行时为 `%USERPROFILE%\.agyuse\policy.json`）：

```json
{
  "allowlist": ["notepad.exe", "calc.exe", "mspaint.exe", "explorer.exe", "msedge.exe", "chrome.exe"],
  "confirm_required": ["pwsh.exe", "powershell.exe", "cmd.exe", "wt.exe", "code.exe", "regedit.exe"],
  "host_processes": ["antigravity.exe"],
  "protect_host_app": true,
  "auto_approve_confirm_tier": false,
  "confirm_mode": "balanced",
  "confirm_hotkeys": [],
  "confirm_title_keywords": ["支付", "收银台", "付款", "checkout", "payment", "billing", "2fa", "两步验证", "双因素", "授权登录"],
  "visual_indicator": false,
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
