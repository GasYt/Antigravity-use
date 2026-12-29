# AGYUse 极速桌面操控准则 (Windows 10/11 & macOS 13+)
1. **领域路由**：网页用 `/browser`，文件与命令行用 Shell/文件工具；仅本地 GUI 客户端用 `computer_*`。
2. **同回合并行起手**：首次介入时，将 `computer_windows(include_minimized=true)` 与目标 `computer_observe(target="process:xxx")`（及必要的 `SKILL.md` 读取）在**同一回合并行调用**，严禁串行探路。
3. **`computer_batch` 铁律**：凡 ≥2 步连续动作（如 置前/点击 + 输入 + 回车发送）**必须合并为 1 次 `computer_batch`**，常规任务设 `speed_profile="fast"`，尾步开 `observe_after=true, include_screenshot=true`。
4. **自绘界面与搜索优先**：若 UIA 仅返回外框按钮而缺失内部列表/输入框（如微信/QQ/飞书/Qt/Canvas），严禁盲猜坐标——立即启用 `ocr_fallback="always", include_screenshot=true` 定位，或在 `computer_batch` 中用 `Ctrl+F`/`Cmd+F` 搜索直达目标。
5. **内联策略免查表**：遇 `failsafe.tripped` 经用户确认后调 `computer_policy(op="reset_failsafe", reason=...)`；遇目标进程 `unlisted` 需写入时提前调 `computer_policy(op="allow_process", process_name=..., reason=...)`。
6. **真实验证合并收尾**：汇报成功前必须核验最新截图/UIA 确认目标状态已达成（若截图被卸载为文件，将 `read_file` 与 `computer_policy(op="release_hud")` **同回合并行调用**，核实无误再回复，严禁凭 `ok:true` 臆断成功）。
7. **安全红线**：遇 UAC/锁屏/2FA/支付密码/`blocked` 立即停止交还用户；遇 `require_confirmation` 须向用户说明并获批后再传 `safety_acknowledgement=true`。
8. **启动桌面应用防假死**：桌面有快捷方式时优先 `computer_observe(target="screen")` + `double_click` 原生启动；若用 Shell 启动 Windows GUI 程序，须用 `explorer.exe "路径"` 并确认 `computer_windows` 出现真实 `hwnd`，严禁凭 `Start-Process` 返回 `exit 0` 假定已打开。
9. **GUI + 文件混合协同**：遇“在 IDE/编辑器编写并运行代码”任务，长代码一律先用 `write_file`/`edit_file` 写盘，再用 `computer_batch` 刷新（`F5`）与运行，禁止往 IDE 粘贴长代码。
