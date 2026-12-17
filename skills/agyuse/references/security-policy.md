# AGYUse 安全策略参考

## 四层安全模型

1. **Failsafe 硬急停**
   - 默认热键：`esc`（物理 `Esc` 键，程序自身注入 `VK_ESCAPE` 期间自动屏蔽防误触），可选 `ctrl+alt+esc` 或 `none`。
   - 屏幕热区：主屏左上角 `4x4` 物理像素区域（需鼠标离开过角落后再次移入触发）。
   - 触发后写入 `failsafe.lock`，阻断一切写入操作，需人工确认后调用 `computer_policy(op="reset_failsafe")` 解锁。

2. **进程分级**
   - `allowlist`（自动放行）：`notepad.exe`, `calc.exe`, `mspaint.exe`, `explorer.exe`, `msedge.exe`, `chrome.exe`, `firefox.exe`, `winword.exe`, `excel.exe`, `powerpnt.exe`。
   - `confirm_required`（默认经 `PreToolUse` `ask` 确认，支持始终允许或设 `auto_approve_confirm_tier: true`）：`pwsh.exe`, `powershell.exe`, `cmd.exe`, `wt.exe`, `windowsterminal.exe`, `code.exe`, `cursor.exe`, `devenv.exe`, `regedit.exe`, `taskmgr.exe`, `mmc.exe`, `control.exe`, `systemsettings.exe`。
   - `host_processes`（默认开启 `protect_host_app: true` 防自点确认按钮，可手动关闭）：`antigravity.exe`。
   - 不可覆盖硬黑名单：`consent.exe`（UAC）、`logonui.exe`（锁屏）及未提权状态下跨 UIPI 的管理员窗口。

3. **常用策略管理命令**
   - 查看状态：`computer_policy(op="get")`
   - 允许新应用：`computer_policy(op="allow_process", process_name="wechat.exe")`
   - 开关宿主保护：`computer_policy(op="set_protect_host_app", enabled=false)`
   - 自动放行需确认应用：`computer_policy(op="set_auto_approve_confirm_tier", enabled=true)`
