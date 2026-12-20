# AGYUse 安全策略参考

## 四层安全模型

1. **Failsafe 硬急停、软中断与柔性让权（Layer 1）**
   - 默认热键：`esc`（支持 `failsafe_esc_mode`: `"double_lock"` 默认 450ms 内双击硬锁 / 单击软中断暂停当前批次；或 `"single_lock"` 单击硬锁），可选 `ctrl+alt+esc` 或 `none`（程序自身注入 `VK_ESCAPE` 期间自动屏蔽防误触）。
   - 人机共驾柔性让权：`human_yield_enabled: true`（阈值 `32px`，宽限期 `280ms`），检测到用户物理移动鼠标时立即优雅中止并返还控制权（`status: "yielded_to_user"`），绝不写入 `failsafe.lock` 死锁文件。
   - 屏幕热区：虚拟桌面外角 `4x4` 物理像素区域（需鼠标先离开热区后再次移入触发）。
   - 硬锁定触发后立即写入 `failsafe.lock`、释放按键并收起 HUD、圈注层与虚拟小鼠标，阻断一切写入操作；需人工确认后调用 `computer_policy(op="reset_failsafe")` 解锁。

2. **进程分级、敏感标题/热键与 `safety_decision` 协议（Layer 2 & Layer 3）**
   - **`allowlist`（默认 10 个，自动放行）**：`notepad.exe`, `calc.exe`, `mspaint.exe`, `explorer.exe`, `msedge.exe`, `chrome.exe`, `firefox.exe`, `winword.exe`, `excel.exe`, `powerpnt.exe`。
   - **`confirm_required`（默认 13 个，写入需确认，支持始终允许或设 `auto_approve_confirm_tier: true`）**：`pwsh.exe`, `powershell.exe`, `cmd.exe`, `wt.exe`, `windowsterminal.exe`, `code.exe`, `cursor.exe`, `devenv.exe`, `regedit.exe`, `taskmgr.exe`, `mmc.exe`, `control.exe`, `systemsettings.exe`。
   - **`host_processes`（默认开启 `protect_host_app: true` 防自点确认按钮，可手动关闭）**：`antigravity.exe`。
   - **不可覆盖硬黑名单**：`consent.exe`（UAC）、`logonui.exe`（锁屏）、非默认输入桌面及未提权状态下跨 UIPI 的管理员窗口。
   - **敏感窗口标题与受控热键门控**：即使目标在白名单内，若窗口标题命中 `confirm_title_keywords`（默认含 `支付`/`收银台`/`付款`/`checkout`/`payment`/`billing`/`2fa`/`两步验证`/`双因素`/`授权登录`）或按键命中 `confirm_hotkeys`，将触发 `ask` / `require_confirmation`。
   - **结构化 `safety_decision`**：拦截时返回 `safety_decision`（`require_confirmation` / `blocked`）与 `tier`；仅 `require_confirmation` 可在用户明确确认后以 `safety_acknowledgement=true` 放行，`blocked` 永不可绕过。

3. **完整策略管理命令（`computer_policy` 全部 16 个 `op`）**
   - 查询当前策略、围栏、窗口与审计控制台状态：`computer_policy(op="get")`
   - 释放 HUD、PiP 画中画与虚拟小鼠标（免确认）：`computer_policy(op="release_hud")`
   - 锁定会话级 `@App` 靶向围栏（免确认收紧边界）：`computer_policy(op="pin_target", target_hwnd=12345, process_name="notepad.exe", target_title="Note")`
   - 解除会话级 `@App` 靶向围栏（`force_ask` 强确认）：`computer_policy(op="unpin_target")`
   - 添加白名单应用：`computer_policy(op="allow_process", process_name="wechat.exe")`
   - 移除白名单应用：`computer_policy(op="remove_process", process_name="wechat.exe")`
   - 切换确认模式（`balanced` / `strict`）：`computer_policy(op="set_confirm_mode", confirm_mode="strict")`
   - 开关宿主保护：`computer_policy(op="set_protect_host_app", enabled=false)`
   - 自动放行需确认应用层：`computer_policy(op="set_auto_approve_confirm_tier", enabled=true)`
   - 开关虚拟小鼠标视觉反馈：`computer_policy(op="set_visual_indicator", enabled=true)`
   - 开关桌面极光氛围光 HUD：`computer_policy(op="set_ambient_hud", enabled=true)`
   - 开关后台工作台 PiP 画中画预览：`computer_policy(op="set_pip_preview", enabled=true)`
   - 开关后台降级自动聚焦：`computer_policy(op="set_auto_focus_target", enabled=true)`
   - 配置敏感标题关键词：`computer_policy(op="set_confirm_title_keywords", keywords=["支付", "checkout", "2fa"])`
   - 配置 Failsafe 急停热键：`computer_policy(op="set_failsafe_hotkey", failsafe_hotkey="ctrl+alt+esc")`
   - 解除 Failsafe 急停锁：`computer_policy(op="reset_failsafe", reason="用户确认恢复")`
