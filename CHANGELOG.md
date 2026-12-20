# 更新日志 (Changelog)

## [v0.8.0] - 2026-12-20

### 双平台真机深度优化：macOS Helper 渲染、ScreenCaptureKit/Menu 穿透与 Windows 热管道 OCR/Chromium/GPU 抓屏兜底
- **macOS 常驻无 Dock 图标 GUI Helper 渲染子进程与 Retina `2x` 高清纹理（`macos_hud_helper.py`, `macos_overlay.py`, `pip_overlay.py`）**：
  - 彻底解决 macOS MCP Stdio `asyncio` 事件循环下 `AppHelper.callAfter` 无法驱动 AppKit 窗口刷新与不渲染的问题，将极光柔雾 HUD、极光圈注（`annotate`）、虚拟小鼠标与画中画（PiP）预览托管至独立无 Dock 图标（`NSApplicationActivationPolicyProhibited`）常驻 GUI Helper 子进程；
  - 升级 Retina `2x` 高清纹理渲染，消除高分屏下的字体与描边发虚。
- **macOS 原生感知补齐与窗口栈热缓存驱动（`pyproject.toml`, `macos_backend.py`, `ocr.py`, `hot_state.py`）**：
  - 在 `pyproject.toml` 的 `darwin` 依赖中补齐 `pyobjc-framework-Vision>=10.0`，修复 `./install.sh` 漏装 `Vision` 框架导致原生离线 OCR 空转的问题；
  - 优先采用 `ScreenCaptureKit`（`SCScreenshotManager`）执行无感后台窗口截图（按需回退 `Quartz CGWindow`）；
  - 增强应用级顶部菜单栏与右键菜单（`AXMenu` / `AXPopover` / `AXSheet`）动态选择器穿透能力，并引入 `_MacOSWindowStateDriver` 窗口栈实时脏缓存驱动，实现与 Windows `SetWinEventHook` 对等的低开销热缓存失效。
- **Windows WinRT OCR 常驻热管道内存流 Worker（`ocr.py`）**：
  - 将 Windows 原生 `Windows.Media.Ocr` 从每次冷启动隐藏 PowerShell + 磁盘临时图片重构为常驻热管道内存流 Worker（零磁盘临时文件、直接通过内存流解码），实测第 2 次起 OCR 耗时从 `~800ms` 降至 `~12.5ms`，空闲 `30s` 自动退出零常驻占用。
- **Windows Chromium / Electron / WebView2 惰性无障碍树自动唤醒（`uia.py`）**：
  - 针对 Chromium / Electron / WebView2 默认惰性关闭 UIA 树的问题，自动探测并发送 `WM_GETOBJECT` 唤醒无障碍树，配合 `60s` 进程/窗口级唤醒缓存避免重复发送消息开销。
- **Windows GPU 硬件合成窗口 `PrintWindow` 坏帧极速检测与多级回退（`background_win32.py`）**：
  - 针对 GPU 硬件加速/DirectComposition 合成窗口 `PrintWindow(PW_RENDERFULLCONTENT)` 偶发返回全黑或全透明坏帧的问题，加入极速坏帧像素抽样检测，命中后自动按 `PW_DEFAULT` → 前台 `mss` 多级回退，保障后台/自绘窗口观测可靠性。

## [v0.7.0] - 2026-12-20

### 零依赖原生感知提速、后台画中画工作台与原生 MCP App 控制台
- **零重型依赖原生离线 OCR 兜底（`ocr.py`, `observer.py`, `executor.py`, `server.py`）**：
  - Windows 端基于 WinRT `Windows.Media.Ocr`（经隐藏窗口 PowerShell 5.1 异步调度，零第三方模型体积），macOS 端基于原生 `Vision.VNRecognizeTextRequest`；
  - `computer_observe` 新增 `ocr_fallback` 参数（`"auto"` | `"always"` | `"off"`，默认读取策略 `"auto"`）：当目标界面无 UIA 节点（`len(nodes) == 0` 纯自绘场景）或显式指定 `"always"` 时自动抓取目标图像提取文本节点并经 IoU + 中心点包含去重融入 UIA 树；
  - `ActionExecutor._collect_live_nodes_for_selector` 在常规 UIA 树为空且 `ocr_fallback != "off"` 时同步触发离线 OCR 兜底，让 `match_name` 动态选择器可直接命中自绘 Canvas 按钮。
- **WinEvent 热感知 UIA 缓存 + 自适应画面稳态等待器（`hot_state.py`, `observer.py`, `executor.py`, `config.py`）**：
  - `HotObservationCache` 在 Windows 活跃租约期（`30s`）按需挂载 `SetWinEventHook` + `MsgWaitForMultipleObjects` 监听脏事件，空闲到期自动 `UnhookWinEvent` 休眠实现 `0% CPU`；`Observer.observe` 在 `hot_cache_enabled=true`（默认 `2.0s` TTL）下直接复用新鲜快照，`ActionExecutor` 执行写操作后立即主动失效关联缓存；
  - `wait_for_ui_settle` 在真实写操作且 `observe_after=true` 之前执行轻量稳态等待（`ui_settle_enabled=true`，`ui_settle_max_ms=320`，受 `FailsafeMonitor` 毫秒级可中断保护），消除动画未落定导致的残影观测。
- **后台无焦点工作台画中画（PiP）实时预览浮窗（`pip_overlay.py`, `observer.py`, `executor.py`, `server.py`）**：
  - 新增点击穿透、默认截屏排除（`WDA_EXCLUDEFROMCAPTURE` / `NSWindowSharingNone`）的右下角画中画预览卡（`DesktopPiPOverlay` / `MacOSPiPOverlay` / `_NoopPiPOverlay`）；
  - 后台无焦点操控（`bg_ax`/`bg_uia`/`bg_msg`）且 `pip_preview=true` 时自动点亮并标记最新落点与动作状态，支持 `computer_policy(op="set_pip_preview")` 开关与 `release_hud` / Failsafe 同步收起，且已接入 `_suspend_overlays_if_needed` 防截屏自污染。
- **会话级 `@App` 靶向围栏 & 原生 Antigravity MCP App 侧边栏控制台（`scope_pin.py`, `console_app.py`, `policy.py`, `hooks/pre_tool_use.py`, `server.py`）**：
  - 新增 `ScopePinManager`（持久化于 `scope_pin.json`）：支持按 `target_hwnd` / `pid` / `process_name` / `target_title` 锁定目标应用并自动豁免同进程无标题弹出菜单；`PolicyEngine.check_write_permission` 在 `host_protected` 之后、白名单放行之前硬阻断越界目标（`tier="scope_pinned_out"`），`PreToolUse` Hook 对前台越界操作直接 `deny`；
  - 严守 5 个顶层 `@mcp.tool` 契约不变，注册 `ui://agyuse/console.html`（`text/html;profile=mcp-app`，零外部 CDN 单文件 HTML）并在 `computer_policy` 上挂载 `CONSOLE_PANE_META`（`op` 默认 `"get"`，扩展至 16 项操作：新增 `pin_target` 免确认、`unpin_target` `force_ask`、`set_pip_preview` `force_ask`），实时聚合策略、Failsafe、围栏状态、可见窗口列表与脱敏审计日志。

## [v0.6.0] - 2026-12-20

### 对标 OpenAI Skydive & Codex Computer Use 的三大核心升级
- **人机共驾柔性让权（Soft Yield）+ 单/双击 Esc 分级控制**（`config.py`, `failsafe.py`, `executor.py`, `server.py`）：
  - 新增 `human_yield_enabled`（默认 `True`）、`human_yield_threshold_px`（默认 `32px`）与 `human_yield_grace_ms`（默认 `280ms`）；Agent 执行前台鼠标操作时登记预期落点与宽限期，一旦检测到用户主动移动物理鼠标偏离达阈值，立即优雅中止当前批处理（返回 `status: "yielded_to_user"`, `yielded: True`），HUD 更新为 `"检测到手动接管 · 已自动让出鼠标"`，**绝不写入 `failsafe.lock` 死锁文件**，可随时继续下一轮操作；
  - 新增 `failsafe_esc_mode`（默认 `"double_lock"`，兼容 `"single_lock"`）与 `esc_double_tap_ms`（默认 `450ms`）：单击 `Esc` 触发轻量软中断（`soft_interrupted`，仅暂停当前批次/等待并提示 `"已暂停当前操作 · 双击 Esc 全局锁定"`），`450ms` 内双击 `Esc` 方才触发全局 `failsafe.lock` 急停锁定。
- **屏幕极光圈注高亮层（On-Screen Aurora Annotations）与高危动作琥珀预确认**（`annotation_overlay.py`, `macos_overlay.py`, `observer.py`, `executor.py`, `server.py`）：
  - 新增透明点击穿透的屏幕极光圈注图层（Windows `UpdateLayeredWindow` 32-bit Premultiplied BGRA + 常驻单 UI 线程；macOS `MacOSAnnotationOverlay` 原生 `NSWindow` + 非目标平台 `_NoopOverlay` 安全降级），默认启用 `WDA_EXCLUDEFROMCAPTURE` / `NSWindowSharingNone` 并接入 `observer.py` 截屏挂起恢复兜底；
  - 支持 `aurora`（四色极光框 + 自适应边缘翻转黑曜石微胶囊）、`step`（多步教学导览：同画布累积步骤序号徽章与引导连线）、`confirm`（琥珀金 `#F59E0B` 双层警示框 + `"⚠ 待确认点击"`）、`laser_ring`（Skydive 风格双圈流光椭圆）4 种渲染风格；
  - `ActionType` 新增 `annotate` 与 `clear_annotations`（支持 `annotate_box`、`ref_id`、`(x, y)` 与动态选择器），`computer_policy(op="release_hud")` 同步释放圈注层；任意动作触发 `safety_decision="require_confirmation"` 时自动在目标区域渲染 `confirm` 琥珀金预警框并将 HUD 更新为 `"AGYUse 等待安全确认 · Esc 退出"`。
- **`computer_batch` 动态语义选择器毫秒级连招（Local Dynamic Selector & Auto-Wait）**（`uia.py`, `executor.py`, `server.py`）：
  - `computer_act` 与 `computer_batch` 步骤新增 `match_name`（大小写不敏感精确 > `*` 通配符 > 包含匹配）、`match_role`、`match_automation_id` 与 `wait_appear_ms`（默认 `1200ms`，本地 ~70ms 轮询并实时响应 Failsafe 与柔性让权）；
  - 无需回传大模型 RTT 即可在本地自动穿透目标窗口与同进程新弹出的菜单/对话框窗口命中新出现控件（如点击 `"文件(F)"` 后直接动态命中 `"另存为*"`），回执附带 `matched_node`，超时未命中立即中止批次并返回 `error: "selector_not_found"`。

## [v0.5.0] - 2026-12-18

### 极致省上下文与毫秒级提速（借鉴 Gemini & Claude Computer Use 最新实践）
- **增量 UIA 差分观测（`diff=True`）**（`observer.py`, `server.py`）：
  - 连续观测同一目标窗口时自动对比上次快照，无变化直接返回 `unchanged (N nodes)`（<30 字符），有变化仅输出 `+新增 / ~变更 / -移除` 差分行；连续 5 轮同窗操作 UIA 字符累计再降 **70%+**（较 v0.2.0 原始 JSON 累计降幅 **94%+**）。
- **极简动作回执 & MCP Schema/规则瘦身**（`executor.py`, `server.py`, `rules/AGENTS.md`）：
  - `computer_act` / `computer_batch` 成功时仅返回超短紧凑 JSON（`separators=(",",":")`，单批回执 `< 60 chars`）；进一步压缩 `server.py` 工具描述与 `rules/AGENTS.md` 常驻提示词。
- **毫秒级控制提速**（`input_win32.py`, `executor.py`, `uia.py`）：
  - `click_physical` 与 `scroll_physical` 合并定位与动作单批 `SendInput`（消除固定空等），`send_unicode_text` 单批扩容至 256 事件，`send_hotkey` 与批处理步间等待压至 `5ms`；
  - `uia.py` 跨进程 COM 提前短路：纯容器跳过 `Name`/`AutomationId`/`IsEnabled`/`ValuePattern` 等高开销读取，仅值控件查询 `ValuePattern`/`IsPassword`，显著加速 `computer_observe`。
- **原生刷新率虚拟小鼠标与常驻 HUD 升级**（`visual_indicator.py`, `overlay_hud.py`, `dpi.py`, `executor.py`, `observer.py`）：
  - 基于 `PeekMessageW` + `dwmapi.DwmFlush()`（不可用时按显示器真实 `refresh_hz` 回退）的原生帧率动画引擎，支持 `easeOutCubic` 滑行、差异化点击波纹、拖拽/滑屏实时跟随与全动作脱敏微标签；
  - 虚拟小鼠标与极光 HUD 统一为常驻 `SW_HIDE` 单线程复用，消除销毁竞态与冷启动阻塞；支持多屏混合 DPI、4 象限边缘翻转及 `WDA_EXCLUDEFROMCAPTURE` 截屏防自污染兜底。
- **全量安全护栏、Hooks 与工程收口**（`policy.py`, `pre_tool_use.py`, `uia.py`, `background_win32.py`, `input_win32.py`, `failsafe.py`, `tests/`）：
  - 接入敏感标题关键词与高危热键拦截、`balanced` 确认策略、审计日志零明文密码与 10MB 轮转、64 位 Win32 ctypes 原型、UIA STA 强超时与根窗口防穿窗校验、现代框架跳过 `PostMessage` 假成功、剪贴板富文本保护及密码框黑框遮罩；
  - 修复 `PreToolUse` 对 `release_hud` 与后台无焦点模式的误拦截；同步 `pyproject.toml`/`uv.lock`/`SKILL.md`/`README`，全仓补齐至 76 项单元测试全部通过。

## [v0.4.0] - 2026-12-17

### 新增与优化
- **Google AI Studio Computer Use 能力对齐（桌面 + 手机投屏/模拟器）**（`input_win32.py`, `background_win32.py`, `executor.py`, `server.py`）：
  - **原子文本输入（`type` / `type_text_at`）**：新增可选 `(x, y)` 定位点击、`clear_before_typing`（原子全选清空）与 `press_enter`（输入后回车），单次调用替代 3–4 轮往返（前后台均支持）；
  - **移动端/投屏高频手势与导航**：新增 `long_press` / `long_press_at`（默认 650ms 长按）、`swipe`（缓动插值滑屏，支持终点坐标或 `direction` + `magnitude`）、`scroll` 方向幅度模式（`direction` + `magnitude`，含水平滚轮）及 `go_back` / `go_forward` 导航动作；
  - **结构化 `safety_decision` 协议**：策略拦截返回统一携带 `safety_decision`（`blocked` / `require_confirmation`）与 `tier`，支持显式 `safety_acknowledgement=true` 仅对 `require_confirmation` 放行并写入审计日志（绝不绕过 `blocked` 硬阻断）。
- **Antigravity 专属四色极光柔雾、深空黑曜石毛玻璃 HUD 与克制光标光斑**（`overlay_hud.py`, `visual_indicator.py`, `config.py`）：
  - `DesktopOverlayHUD` 升级为 `75~95px` 自适应极简四色极光柔雾（Google 蓝 `#4285F4` → 星云紫 `#8B5CF6` → 暖金琥珀 `#F59E0B` → 翡翠青绿 `#34A853`，峰值 `alpha=84/255` 平滑高斯衰减至 `0`）+ 深空黑曜石毛玻璃顶部 HUD（`1.5px` 极光流光细描边 + 红黄绿三点 + `AGYUse 正在控制 · Esc 退出`），支持 `exclude_from_capture` 抓拍开关；
  - `visual_indicator` 默认开启（`true`），升级为 `UpdateLayeredWindow` Premultiplied BGRA 蓝紫金克制径向光标光斑（半径 `26px`）。

## [v0.3.0] - 2026-12-17

### 新增与优化
- **上下文极限瘦身（单次观测体积下降 75%+）**（`uia.py`, `observer.py`, `executor.py`, `server.py`, `rules/AGENTS.md`）：
  - `computer_observe` 默认开启 `compact=true`，以极简单行 DSL（如 `e1 Button "保存" [420,880] #focused`）替代冗余 JSON，默认 `max_uia_nodes` 降至 `50`；
  - 默认截图降为 `960px` / JPEG quality 72，默认 `auto_screenshot_on_sparse_uia=false`（仅显式请求或 UIA 节点为 0 时附带截图）；
  - `computer_act` / `computer_batch` 返回精简结果，去除重复的静态显示器与窗口元数据；精简 `rules/AGENTS.md` 与工具 docstring。
- **后台/被遮挡窗口感知与无焦点操控**（`background_win32.py`, `observer.py`, `executor.py`, `config.py`）：
  - `computer_observe(target="hwnd:N" / "process:app.exe")` 优先使用 Win32 `PrintWindow` 抓取被遮挡窗口画面；
  - `computer_act` / `computer_batch` 支持 `background_mode="auto"`（UIA Pattern / `PostMessage` 无焦点操作），并在不支持后台交互且 `auto_focus_target=true` 时平滑置前白名单窗口，消除用户切回聊天窗口导致的误报漂移中断。
- **按需局部原图高清裁剪与内存缓冲释放**（`observer.py`, `server.py`，借鉴 OpenAI Codex / Skydive `@oai/sky`）：
  - `computer_observe` 新增 `crop_box: [x1, y1, x2, y2]`（`norm_1000`），仅截取密集 UI 局部物理原图（不拉伸、更省视觉 Token），并在抓屏编码后显式 `img.close()` 释放 Pillow 图像缓冲防长会话内存上涨。
- **桌面极光羽化氛围光与顶部毛玻璃微胶囊 HUD**（`overlay_hud.py`, `config.py`, `executor.py`, `server.py`）：
  - 重构 `DesktopOverlayHUD` 为 Pillow 32-bit Premultiplied BGRA + Win32 `UpdateLayeredWindow(ULW_ALPHA, AC_SRC_ALPHA)`，呈现极淡无硬边高斯羽化氛围光（最大不透明度 ~33%）与 2x 超采样毛玻璃微胶囊；
  - 新增 `computer_policy(op="release_hud")` 显式释放防残留，执行异常/策略拦截或 Failsafe 触发时立即自动收起 HUD。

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
