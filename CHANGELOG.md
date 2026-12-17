# 更新日志 (Changelog)

## [v0.2.0] - 2026-12-17

### 新增与优化
- **窗口标题级敏感页面门控**（`hooks/pre_tool_use.py`, `config.py`, `server.py`）：即使处于白名单应用（如浏览器），若前台窗口标题命中支付、收银台、2FA、授权登录等敏感关键词（可配置 `confirm_title_keywords`），自动触发 `ask` 弹窗确认。
- **非文本剪贴板无损保护**（`input_win32.py`）：长文本自动输入前检测剪贴板是否含有图片（`CF_BITMAP`/`CF_DIB`）或文件（`CF_HDROP`），若有则跳过剪贴板粘贴改走 `KEYEVENTF_UNICODE`，绝不覆盖用户剪贴板内容。
- **可选点击视觉指示环**（`visual_indicator.py`, `executor.py`, `server.py`）：新增 `visual_indicator` 开关（默认 `false`），开启后在点击/拖拽坐标处异步闪烁 180ms 无焦点半透明极光圆环。

## [v0.1.0] - 2026-12-17

### 新增特性
- **原生 Antigravity 插件封装**：提供 `plugin.json`、`mcp_config.json`（5 个核心工具全部 `eager: true`）、`hooks.json`、`rules/AGENTS.md`、`skills/agyuse/SKILL.md` 与一键安装脚本 `install.ps1`。
- **高 DPI 坐标映射引擎 (`dpi.py`)**：启动期锁定 `PER_MONITOR_AWARE_V2`，支持 `norm_1000` 归一化坐标到 Win32 `SendInput` `0..65535` 虚拟桌面坐标精确换算（兼容 150%+ 缩放与多屏负坐标）。
- **双模态观测与感知租约 (`uia.py`, `observer.py`)**：UIA Tree-first 剪枝、密码控件自动脱敏、`mss.MSS` + Pillow 按需压缩内联截图与 SoM 标注，以及 30s `observation_id` 租约缓存。
- **中文 IME 三级输入与批处理 (`input_win32.py`, `executor.py`)**：支持 `UIA ValuePattern` → `KEYEVENTF_UNICODE`（含 Emoji 代理对）→ 原子剪贴板恢复；支持 `computer_batch` 单次最多 12 步执行与前台窗口漂移/穿窗检测。
- **四层可配置安全护栏 (`failsafe.py`, `policy.py`, `hooks/pre_tool_use.py`)**：物理 `Esc` 与屏幕角落 Failsafe 哨兵、分级白名单、可开关宿主保护、UAC/锁屏/跨 UIPI 硬拦截及脱敏 JSONL 审计日志。
