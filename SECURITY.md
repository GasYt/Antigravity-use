# 安全政策 (Security Policy)

## 安全设计原则

**AGYUse** 是一个直接操控本地 Windows 桌面的 Computer Use 插件，因此内置了四层纵深安全防线：

1. **物理急停哨兵（Failsafe）**：按下物理 `Esc` 键或将鼠标移入主屏左上角 4px 热区可立即锁定执行。
2. **进程内策略引擎（PolicyEngine）**：默认启用 `protect_host_app`（防止自我点击确认窗）、应用白名单/需确认分层、敏感窗口标题关键词检测与 UAC/UIPI 边界校验。
3. **Antigravity PreToolUse 钩子**：在工具执行前由宿主拉起原生确认弹窗或硬拦截。
4. **行为约束规则（`rules/AGENTS.md`）**：引导 Agent 优先使用 CLI 与浏览器工具，仅在必要时使用桌面 GUI 操作，且禁止绕过 UAC、锁屏、2FA 与支付确认。

## 漏洞报告 (Reporting a Vulnerability)

如果你发现了以下安全问题：
- 绕过 `PolicyEngine`、`PreToolUse` 钩子或 Failsafe 锁定的方法；
- 审计日志或密码框脱敏中的明文敏感信息泄露；
- `install.ps1` 或插件加载链路中的路径注入/权限提升风险。

**请勿直接公开提交 Issue。** 请通过以下方式私密反馈：
- 在 GitHub 仓库的 **Security** 标签页提交 **Private vulnerability reporting (Security Advisory)**；
- 或通过仓库主页联系维护者。

我们会在确认问题后尽快发布修复补丁并在更新日志中致谢。
