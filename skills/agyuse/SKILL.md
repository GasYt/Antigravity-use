---
name: agyuse
description: >-
  Windows 10/11 与 macOS 13+ 双平台桌面级 GUI 自动化与视觉交互技能（AGYUse Computer Use）。
  当用户需要操控本地桌面应用、传统 Win32/WPF/AppKit/SwiftUI/Electron 客户端窗口、
  或通过 UIA / AXUIElement 树与高 DPI / Retina 归一化坐标执行批量桌面操作时激活本技能。
---

# AGYUse 桌面操控指南（v0.8.1）

## 核心工作流

> **适用边界**：本技能用于本地 **Windows 10/11**（Win32/WPF/Electron）与 **macOS 13+**（AppKit/SwiftUI/Electron）原生桌面应用。网页浏览与 Web 应用操作请优先使用内置 `/browser`，命令行/文件操作请优先使用 Shell/文件工具。

1. **增量差分紧凑观测（UIA Tree-first，默认极简模式）**
   - 可先调用 `computer_windows` 枚举显示器与可见顶层窗口（含 `hwnd`、`process` 与策略分级），再调用 `computer_observe(target="hwnd:N" / "process:notepad.exe" / "active_window" / "screen")`。
   - 默认 `compact=true` 与 `diff=true`：首次返回单行紧凑 UIA DSL（如 `e1 Button "保存" [420,880] #focused`），连续同窗观测无变化仅返回 `unchanged (N nodes)`，有变化仅输出 `+新增 / ~变更 / -移除` 差分行（多轮累计省 94%+ 上下文）。
   - 默认不附带截图（仅 `include_screenshot=true` 或节点数为 0 时附带 960px 压缩图）；密集小控件可传 `crop_box=[x1, y1, x2, y2]`（`norm_1000`，兼容 Windows 高 DPI 与 macOS Retina）获取局部原图高清裁剪。
   - **原生离线 OCR 兜底与热感知缓存**：`computer_observe` 支持 `ocr_fallback`（默认 `"auto"`，UIA 节点数为 `0` 时自动调用 Windows WinRT OCR 常驻热管道内存流 Worker 或 macOS `Vision` 提取文本节点并融合；可选 `"always"` / `"off"`）；`HotObservationCache` 在活跃租约期内通过 Windows WinEvent / macOS `_MacOSWindowStateDriver` 脏事件驱动跳过冗余遍历，写入操作后自动失效并触发轻量 `wait_for_ui_settle` 稳态等待；Windows 端自动唤醒 Chromium/Electron/WebView2 惰性无障碍树（`WM_GETOBJECT` + 60s 缓存）。
   - 指定 `hwnd:N` 或 `process:xxx` 时优先通过后台抓屏（Windows `PrintWindow` 含 GPU 全黑/全透明坏帧自动回退 `PW_DEFAULT`/前台 `mss`；macOS 优先 `ScreenCaptureKit` `SCScreenshotManager` / `Quartz CGWindow`）与原生可访问性树（Windows UIA / macOS `AXUIElement`，含 `AXMenu`/`AXPopover`/`AXSheet` 菜单穿透），即使窗口被遮挡也能观测。
2. **后台无焦点操控、动态选择器连招与原子输入**
   - 优先使用 `ref_id`（例如 `click(ref_id="e4")`）；坐标定位统一使用 `[0, 1000]` 归一化坐标（`norm_1000`）。
   - **`computer_batch` 动态语义选择器连招**：当第 1 步点击展开菜单/弹窗后第 2 步尚未取得新 `ref_id` 时，可直接在步骤中传 `match_name`（支持大小写不敏感精确匹配与 `*` 通配符如 `"另存为*"`）、`match_role`、`match_automation_id` 与 `wait_appear_ms`（默认 `1200ms`），本地毫秒级轮询并自动穿透同进程弹出窗口命中控件（若常规 UIA 树为空且 `ocr_fallback != "off"` 自动兜底原生 OCR 命中自绘 Canvas 按钮），无需额外 RTT 回传；超时未命中返回 `error: "selector_not_found"`。
   - `computer_act` / `computer_batch` 默认 `background_mode="auto"`：目标窗口不在前台时先尝试后台无焦点操控（Windows UIA Pattern / `PostMessage` 或 macOS `AXUIElement`）并在 `pip_preview=true` 时点亮右下角 **PiP 画中画实时预览**，若控件不支持且 `auto_focus_target=true` 则自动平滑置前白名单窗口执行（前台输入使用 `SendInput` / `CGEvent`）。
   - **单步原子输入**：优先使用 `type` / `type_text_at(x, y, text, clear_before_typing=true, press_enter=true)`，单次调用替代 3–4 轮往返；`input_method="auto"` 按 UIA `ValuePattern` / `AXUIElement` → `KEYEVENTF_UNICODE` / `CGEvent` → 非文本保护剪贴板恢复降级。
   - **移动端/投屏与导航动作**：支持 `long_press` / `long_press_at`（默认 650ms）、`swipe`（终点坐标或 `direction` + `magnitude`）、`scroll`（支持 `direction` + `magnitude` 与水平滚轮）、`go_back` / `go_forward`、`focus_window`。
   - 连续多步使用 `computer_batch`（单批最多 12 步，默认 `observe_after=true`）。支持按步传入 `speed_profile`（`"deliberate"` 审慎教学 / `"balanced"` 默认均衡 / `"fast"` 极速冲刺，对标 Skydive Action Speed 物理节奏），以及步骤级界面预期断言 `expect_window_title` / `expect_node_name`（支持大小写不敏感子串与 `*` 通配符，失败立即短路返回 `error: "assertion_failed"`，防止盲目连点）。
   - 遇 `safety_decision="require_confirmation"`（含命中 `confirm_title_keywords`、`confirm_hotkeys` 或不可逆高危控件名 `confirm_control_keywords` 如“永久删除”“清空回收站”“确认支付”）时自动在目标区域显示琥珀金 `confirm` 高亮框，需向用户说明并经确认后再传 `safety_acknowledgement=true`；遇 `safety_decision="blocked"` 立即停止，严禁绕过。
3. **屏幕极光圈注、虚拟小鼠标 & 人机共驾柔性让权**
   - 执行操作时默认点亮桌面四周 Antigravity 四色极光柔雾 + 深空黑曜石毛玻璃顶部 HUD（`ambient_hud=true`）与 VSync 平滑虚拟小鼠标（`visual_indicator=true`）。
   - **屏幕极光圈注（`annotate` / `clear_annotations`）**：支持 `annotate_style`（`"aurora"` 四色极光框、`"step"` 多步导览序号徽章+引导连线、`"confirm"` 琥珀金警示框、`"laser_ring"` 双圈流光椭圆）、`annotate_label`、`annotate_step`、`annotate_box`（或 `ref_id` / `(x, y)` / 动态选择器），截屏自动隐身防自污染。
   - **人机共驾键鼠双模态柔性让权与单/双击 `Esc` 分级控制**：前台操控窗口期内，当用户主动移动物理鼠标或敲击非 `Esc` 物理键盘打字/导航键接管时自动柔性让权并返回 `status="yielded_to_user"`（后台无焦点并发模式免受干扰，绝不写死锁文件，随时可继续）；默认 `double_lock` 模式下单击 `Esc` 触发软中断暂停当前批次，450ms 内双击 `Esc` 或移入虚拟桌面外角 4px 热区方才触发 `failsafe.lock` 硬锁定。
   - **会话级 `@App` 靶向围栏与侧边栏控制台**：支持 `computer_policy(op="pin_target", target_hwnd=..., process_name=..., target_title=...)`（免确认收紧围栏）将本会话物理锁定在目标窗口及同进程弹出菜单内，越界目标直接 `scope_pinned_out` 硬阻断；解锁 `unpin_target` 与 `set_pip_preview` 需用户显式确认；侧边栏可打开原生 MCP App 控制台（`ui://agyuse/console.html`）。
   - **任务结束务必收尾**：调用 `computer_policy(op="release_hud")` 立即收起 HUD、虚拟小鼠标、圈注高亮层与 PiP 画中画浮窗（该操作已豁免确认弹窗）。
   - 详细安全策略与全部 16 项 `computer_policy` 命令见 [security-policy.md](./references/security-policy.md)。
