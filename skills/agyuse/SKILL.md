---
name: agyuse
description: >-
  Windows 10/11 与 macOS 13+ 双平台桌面级 GUI 自动化与视觉交互技能（AGYUse Computer Use）。
  当用户需要操控本地桌面应用、传统 Win32/WPF/AppKit/SwiftUI/Electron 客户端窗口、
  或通过 UIA / AXUIElement 树与高 DPI / Retina 归一化坐标执行批量桌面操作时激活本技能。
---

# AGYUse 桌面操控指南（v0.5.0）

## 核心工作流

> **适用边界**：本技能用于本地 **Windows 10/11**（Win32/WPF/Electron）与 **macOS 13+**（AppKit/SwiftUI/Electron）原生桌面应用。网页浏览与 Web 应用操作请优先使用内置 `/browser`，命令行/文件操作请优先使用 Shell/文件工具。

1. **增量差分紧凑观测（UIA Tree-first，默认极简模式）**
   - 可先调用 `computer_windows` 枚举显示器与可见顶层窗口（含 `hwnd`、`process` 与策略分级），再调用 `computer_observe(target="hwnd:N" / "process:notepad.exe" / "active_window" / "screen")`。
   - 默认 `compact=true` 与 `diff=true`：首次返回单行紧凑 UIA DSL（如 `e1 Button "保存" [420,880] #focused`），连续同窗观测无变化仅返回 `unchanged (N nodes)`，有变化仅输出 `+新增 / ~变更 / -移除` 差分行（多轮累计省 94%+ 上下文）。
   - 默认不附带截图（仅 `include_screenshot=true` 或节点数为 0 时附带 960px 压缩图）；密集小控件可传 `crop_box=[x1, y1, x2, y2]`（`norm_1000`，兼容 Windows 高 DPI 与 macOS Retina）获取局部原图高清裁剪。
   - 指定 `hwnd:N` 或 `process:xxx` 时优先通过后台抓屏（Windows `PrintWindow` / macOS `Quartz CGWindow`）与原生可访问性树（Windows UIA / macOS `AXUIElement`），即使窗口被遮挡也能观测。
2. **后台无焦点操控、原子输入与全动作批处理**
   - 优先使用 `ref_id`（例如 `click(ref_id="e4")`）；坐标定位统一使用 `[0, 1000]` 归一化坐标（`norm_1000`）。
   - `computer_act` / `computer_batch` 默认 `background_mode="auto"`：目标窗口不在前台时先尝试后台无焦点操控（Windows UIA Pattern / `PostMessage` 或 macOS `AXUIElement`），若控件不支持且 `auto_focus_target=true` 则自动平滑置前白名单窗口执行（前台输入使用 `SendInput` / `CGEvent`）。
   - **单步原子输入**：优先使用 `type` / `type_text_at(x, y, text, clear_before_typing=true, press_enter=true)`，单次调用替代 3–4 轮往返；`input_method="auto"` 按 UIA `ValuePattern` / `AXUIElement` → `KEYEVENTF_UNICODE` / `CGEvent` → 非文本保护剪贴板恢复降级。
   - **移动端/投屏与导航动作**：支持 `long_press` / `long_press_at`（默认 650ms）、`swipe`（终点坐标或 `direction` + `magnitude`）、`scroll`（支持 `direction` + `magnitude` 与水平滚轮）、`go_back` / `go_forward`、`focus_window`。
   - 连续多步使用 `computer_batch`（单批最多 12 步，默认 `observe_after=true`）。
   - 遇 `safety_decision="require_confirmation"` 需向用户说明并经确认后再传 `safety_acknowledgement=true`；遇 `safety_decision="blocked"` 立即停止，严禁绕过。
3. **原生帧率虚拟小鼠标 & Antigravity 极光 HUD**
   - 执行操作时默认点亮桌面四周 Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃顶部 HUD（`ambient_hud=true`），并显示原生显示器刷新率（VSync `DwmFlush`）平滑滑行的虚拟小鼠标指针与动作微标签（`visual_indicator=true`，密码框自动脱敏为 `输入密码`）。
   - **任务结束务必收尾**：调用 `computer_policy(op="release_hud")` 立即收起 HUD 与虚拟小鼠标（该操作已豁免确认弹窗）。
   - 按物理 `Esc`（或配置的 `failsafe_hotkey`）或移至虚拟桌面外角 4px 热区立即触发 Failsafe 急停并隐藏全部覆盖层。
   - 详细安全策略与全部 13 项 `computer_policy` 命令见 [security-policy.md](./references/security-policy.md)。
