# 安全政策 (Security Policy)

## 安全设计原则

**AGYUse** 是一个直接操控本地 **Windows 10/11** 与 **macOS 13+** 双平台桌面的 Computer Use 插件，内置四层纵深安全防线与双平台对等隐私保护：

1. **物理急停哨兵（Failsafe）与键鼠双模态柔性让权**：
   - **单/双击 `Esc` 分级控制**：默认 `failsafe_esc_mode: "double_lock"` 下，单击 `Esc` 触发轻量软中断暂停当前批次（不写死锁文件），`450ms` 内双击 `Esc` 或将鼠标移入虚拟桌面外角 `4px` 热区方才写入 `failsafe.lock` 触发全局硬锁定（也支持配置为 `"single_lock"` 或 `"ctrl+alt+esc"`）；
   - **键鼠双模态人工柔性让权**：前台物理操控窗口期内，一旦检测到用户主动移动物理鼠标偏离目标（默认 `150px` / `280ms` 宽限 / `120ms` 持续确认防误触）或敲击非 `Esc` 物理键盘打字/导航键（`human_keyboard_yield_enabled: true`，严格检测 `0x8000` 实时按下上升沿并带有 Agent 自注键抑制窗口），立即返回 `yielded_to_user` 平滑让出控制权；后台无焦点并发模式（`bg_uia` / `bg_ax` / `bg_msg`）天然免受前台打字干扰。
2. **进程内策略引擎（`PolicyEngine`）与 `@App` 靶向围栏**：
   - 默认启用 `protect_host_app`（防止自我点击确认窗）、跨平台（Windows + macOS）`allowlist` / `confirm_required` / `HARD_BLOCK_PROCESSES` 分级、Windows UAC/UIPI 与 macOS TCC 权限边界校验、以及 `@App` 会话级靶向围栏（`ScopePinManager`）；
   - **高危控件名称语义检查点（`confirm_control_keywords`）**：除 `confirm_title_keywords` 与 `confirm_hotkeys` 外，针对不可逆高危控件名称（默认含 `"永久删除"`, `"清空回收站"`, `"格式化磁盘"`, `"确认支付"`, `"立即转账"`, `"permanently delete"`, `"empty recycle bin"`, `"format disk"`, `"confirm payment"`）自动升级为 `require_confirmation` 并点亮琥珀金警示框，杜绝在白名单应用内误触不可逆操作；
   - **双平台非文本剪贴板保护与敏感脱敏**：Windows 与 macOS 三段式输入链均在粘贴降级前检测非纯文本载荷（图片/文件/富文本），优先回退 Unicode 直输或完整备份还原，绝不清空用户剪贴板中的图片或文件；观测阶段对密码框输出 `[REDACTED_PASSWORD]` 与图像物理涂黑遮罩。
3. **Antigravity `PreToolUse` 钩子（`hooks/pre_tool_use.py`）**：
   - 进程外独立拦截：同步校验 `HARD_BLOCK_PROCESSES`（含 `focus_window` 无短前缀绕过防线）、宿主保护、`@App` 靶向围栏（含同 PID 模态对话框豁免）、`recent_observations.json` 首次观测即落盘的窗口绑定与 `node_names` 高危控件名称检查，以及 `computer_policy(op="get")` 夹带写参数的 `force_ask` 拦截。
4. **行为约束规则（`rules/AGENTS.md`）**：
   - 引导 Agent 优先使用 CLI 与浏览器工具，仅在必要时使用桌面 GUI 操作，且严禁绕过 UAC、锁屏、2FA 与支付确认。

## 漏洞报告 (Reporting a Vulnerability)

如果你发现了以下安全问题：
- 绕过 `PolicyEngine`、`PreToolUse` 钩子或 Failsafe 锁定的方法；
- 审计日志、剪贴板恢复或密码框脱敏中的明文敏感信息泄露；
- `install.ps1` / `install.sh` 或插件加载链路中的路径注入/权限提升风险。

**请勿直接公开提交 Issue。** 请通过以下方式私密反馈：
- 在 GitHub 仓库的 **Security** 标签页提交 **Private vulnerability reporting (Security Advisory)**；
- 或通过仓库主页联系维护者。

我们会在确认问题后尽快发布修复补丁并在更新日志中致谢。
