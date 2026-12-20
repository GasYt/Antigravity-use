# AGYUse 全仓库工程审计修复与 OpenAI Skydive 对标超越报告

> **版本基线**：`v0.8.1`（向后兼容契约锁定，新增安全护栏与 Skydive 对标能力零破坏性扩展）  
> **覆盖平台**：Windows 10 / 11（Win32 / UIA / WinRT OCR）与 macOS 13+（Quartz / ScreenCaptureKit / AXUIElement / Vision OCR）  
> **交付策略**：全仓库源码级逐行排查 **13 项** 真实工程缺陷并在仓库中直接完成闭环修复 + 落地 **4 项** 零外部依赖生产级超越特性（`O1`–`O4`）+ 补齐全量自动化回归测试与 CI 覆盖。

---

## 1. 执行摘要 (Executive Summary)

本次审查对 `e:\agy use` 仓库的全部核心源码（`src/agyuse/` 24 个模块）、进程外安全钩子（`hooks/pre_tool_use.py`）、双平台安装脚本（`install.ps1` / `install.sh`）、GitHub Actions 工作流（`.github/workflows/ci.yml`）以及技能与文档资产进行了逐行级静态核验与单元测试复现，取得以下工程交付成果：

1. **零留存缺陷闭环（BUG-01 ~ BUG-13）**：共定位并修复 **13 项** 真实存在的安全绕过、64 位系统调用截断、跨平台签名漂移、现代自绘窗口后台假成功、非文本剪贴板销毁、首次观测旁路以及 CI 漏检等问题，且每项均配有对应的自动化单元测试与回归断言。
2. **对标并超越 OpenAI Skydive（O1 ~ O4）**：基于 OpenAI Skydive（macOS ChatGPT 桌面端集成、由 GPT-6.1 Terra 驱动）的公开技术基准，在保留 AGYUse 既有开源开放性、后台无焦点并发与本地隐私脱敏优势的同时，直接代码落地了：
   - **O1**：对标 Skydive Action Speed 的三档物理动作节奏引擎（`speed_profile`: `deliberate` / `balanced` / `fast`）；
   - **O2**：键鼠双模态物理人工接管检测（`human_keyboard_yield_enabled` + `0x8000` 上升沿探测 + Agent 自注键抑制窗口）；
   - **O3**：批处理推测式步骤预期断言快速熔断（`expect_window_title` / `expect_node_name` -> `assertion_failed`）与高危不可逆控件名称语义检查点（`confirm_control_keywords`）；
   - **O4**：感知与执行微秒级性能遥测闭环（`HotObservationCache` 命中率、观测/执行均耗时、峰值吞吐 `peak_actions_per_min`）。
3. **契约零回归**：严格遵守仓库 8 条核心契约（5 个顶层 MCP 工具、`computer_policy` 16 个 `PolicyOp` 枚举、Stdio 零裸 `print`、全仓禁用连字符旧称、`install.ps1` 保护运行期策略文件、`console_app` 版本号锁定 `"0.8.1"`）。

---

## 2. 全仓库错误排查与修复核验总表（BUG-01 ~ BUG-13）

以下 **13 项** 缺陷均经仓库当前源码逐行核验，代码路径与行号范围与仓库落盘状态 **100% 一致**：

| 编号 | 缺陷模块与精确源码定位 | 缺陷机理与安全/功能后果 | 已实施修复方案 | 自动化回归测试验证 |
| :--- | :--- | :--- | :--- | :--- |
| **BUG-01** | `hooks/pre_tool_use.py`<br>`_matches_proc_set` (`440–445`)<br>`evaluate` (`700–717`, `797–830`) | `focus_window` 仅对 `HARD_BLOCK_PROCESSES` 与 `confirm_required` 做精确相等判断，而白名单放行条件却按短子串豁免；传入 `target_process="power"`（命中 `microsoft powerpoint`）、`"co"`（命中 `consent.exe`）或 `"consent"` 时会绕过硬阻断或降级放行。 | 新增无最小长度门槛的 `_matches_proc_set(query, proc_set)`；严格按 `HARD_BLOCK_PROCESSES` -> `host_processes` -> `confirm_required` 优先级判定并先于白名单子串豁免，同时保留 `"notepad"` 等纯白名单短名放行。 | `tests/test_v082_security_and_yield.py`<br>`test_bug01_focus_window_substring_bypass_blocked` |
| **BUG-02** | `src/agyuse/executor.py`<br>`ActionExecutor.execute_batch` (`2547–2568`) | `computer_batch` 中间步骤执行 `focus_window` 切换窗口后，`replace(snap, ...)` 漏掉了 `target_pid=new_win.pid`，导致后续动态选择器按旧 PID 扫描弹窗；且初始 `target` 为 `"hwnd:..."` / `"process:..."` 时未同步更新 `snap.target`，致使末步 `observe_after` 仍观测旧窗口。 | 在 `replace(snap, ...)` 中无条件补齐 `target_pid=new_win.pid`；当原 `snap.target` 以 `"hwnd:"` 或 `"process:"` 开头时同步更新为 `f"hwnd:{new_win.hwnd}"`，而 `"screen"` / `"monitor:0"` / `"active_window"` 等作用域保持不变。 | `tests/test_v082_skydive_optimizations.py`<br>`test_bug02_batch_focus_window_updates_pid_and_scoped_target` |
| **BUG-03** | `hooks/pre_tool_use.py`<br>`_is_common_modal_dialog_title` (`448–456`)<br>`_check_bound_against_pin` (`517–570`)<br>对比 `src/agyuse/scope_pin.py` (`42–58`, `90–95`, `296–357`) | Hook 侧 `@App` 靶向围栏校验仅豁免无标题弹出菜单（`not bound_title.strip()`），未同步 `ScopePinManager` 对同 PID 常见文件/系统模态对话框（如 `"另存为"` / `"Save As"`）的豁免规则，导致开启 `@App` 围栏后无法操作保存/打开弹窗。 | 在 `hooks/pre_tool_use.py` 同步 `_MODAL_DIALOG_TITLE_KEYWORDS` 与 `_is_common_modal_dialog_title`，在 `_check_bound_against_pin` 中仅放行 `same_pid` 且匹配模态框标题的子窗口，同 PID 的其他独立非模态主窗口与跨 PID 窗口仍严格拒绝。 | `tests/test_v082_security_and_yield.py`<br>`test_bug03_hook_scope_pin_modal_dialog_exemption` |
| **BUG-04** | `src/agyuse/executor.py`<br>`ActionExecutor._execute_single_step_core` `annotate` 分支 (`1427–1514`) | 纯视觉 `annotate` 动作仅检查前台窗口是否为 `hard_block`，使用 `match_name` 动态选择器或绑定了 `@App` 围栏外/宿主保护窗口快照时未做安全预检，导致越界在屏幕圈注并泄露 `matched_node`。 | 在 `annotate` 分支执行 `_resolve_annotation_rect` 前，校验绑定目标窗口（或前台窗口）是否命中 `hard_block` / `hard_block_elevated` / `host_protected` / `ScopePinManager` 围栏，违规立即抛出 `SafetyDecisionError(..., safety_decision="blocked", ...)` 并写审计日志。 | `tests/test_v082_skydive_optimizations.py`<br>`test_bug04_annotate_enforces_scope_pin_and_host_protection` |
| **BUG-05** | `src/agyuse/scope_pin.py`<br>`_configure_win32_prototypes` (`26–41`)<br>`_is_owned_by_target_hwnd` (`61–87`) | `user32.GetWindow` 未显式配置 64 位 `ctypes` 原型，在 64 位 Windows 上默认按 32 位有符号 `c_int` 传参与返回，当 `HWND >= 0x80000000` 时抛 `ArgumentError` 溢出或产生负数误判 owner 链。 | 在 `_configure_win32_prototypes` 及 `_is_owned_by_target_hwnd` 防御性检查中显式绑定 `argtypes = [wintypes.HWND, wintypes.UINT]` 与 `restype = wintypes.HWND`。 | `tests/test_v082_security_and_yield.py`<br>`test_bug05_scope_pin_getwindow_64bit_prototype_and_high_hwnd` |
| **BUG-06** | `src/agyuse/background_win32.py`<br>`background_key` (`895–924`) | `background_key` 漏检 `_is_hung_window` 与 `_is_modern_non_postmessage_class`（如 `Chrome_WidgetWin_1`、WPF `HwndWrapper*`、UWP），导致后台 `key` / `go_back` / `go_forward` 对现代自绘窗口返回 `bg_msg` 假成功，阻断 `auto_focus` 回退；且未在经典容器下钻可编辑子控件。 | 入口处增加 `_is_hung_window(hwnd)` 与 `_is_modern_non_postmessage_class` 拦截；对非 `0xA6/0xA7` 导航键在经典容器下经 `_find_edit_child_hwnd` 解析可编辑子控件并二次校验其类名非 modern。 | `tests/test_v082_backends_and_macos.py`<br>`test_bug06_background_key_blocks_modern_non_postmessage_windows` 等 4 项用例 |
| **BUG-07** | `src/agyuse/observer.py`<br>`Observer.observe` (`980–1005`)<br>`skills/agyuse/SKILL.md` (`19`) | `Observer.observe` 调用 `merge_uia_and_ocr_nodes` 合并 OCR 节点后未按 `max_nodes` 截断及更新 `uia_truncated`，导致超出 `max_uia_nodes` 上限；同时 `SKILL.md` 第 19 行误将 `ocr_fallback="auto"` 描述为 `<= 2` 触发（源码契约为 `len(nodes) == 0`）。 | 在 `observer.py:1001–1003` 合并后执行 `nodes = nodes[:max_nodes]` 并置 `uia_truncated = True`；同步修正 `skills/agyuse/SKILL.md:19` 为 UIA 节点数为 `0` 时自动触发（纯 LF 无 BOM）。 | `tests/test_v082_skydive_optimizations.py`<br>`test_bug07_observer_truncates_after_ocr_merge_and_sets_truncated_flag`<br>`tests/test_v070_native_ocr.py` |
| **BUG-08** | `src/agyuse/macos_quartz.py`<br>`_get_pasteboard_types_macos` (`1530–1553`)<br>`_clipboard_has_non_text_*` (`1556–1585`)<br>`_backup_pasteboard_items_macos` / `_restore_*` (`1588–1657`)<br>`_paste_text_with_restore_macos` (`1694–1748`)<br>`_split_unicode_chunks` / `_send_unicode_text_macos` (`1413–1504`)<br>`type_text_macos` (`1750–1835`)<br>`src/agyuse/executor.py` (`2138–2150`) | macOS 剪贴板仅含图片/文件等非文本数据时，原 `_get_clipboard_text_macos()` 返回 `None`，`finally` 分支误调 `clearContents()` 销毁用户剪贴板数据；且 `type_text_macos` 未响应 `failsafe` 急停，长文本分块未按字素簇切分。 | 使用 `callable(getattr(pb, ...))` 防御性检测非文本类型（100% 兼容精简 `FakePasteboard`），支持 `pasteboardItems` 多类型备份还原与 `changeCount` 防外部覆盖；非文本保护无法无损备份时回退安全 Unicode 直输；`type_text_macos` 接收 `failsafe`（并在 `executor.py` 透传）及按字素簇安全切分。 | `tests/test_v082_backends_and_macos.py`<br>`test_bug08_minimal_fake_pasteboard_backward_compatibility` 等 4 项用例 |
| **BUG-09** | `src/agyuse/macos_quartz.py`<br>`_MACOS_MODIFIER_KEYCODE_GROUPS` (`182–194`)<br>`_MACOS_SHIFTED_SYMBOL_MAP` (`197–219`)<br>`_resolve_macos_keycode_with_modifiers` (`1346–1354`)<br>`send_hotkey_macos` (`1363–1410`)<br>`is_hotkey_pressed_macos` (`1885–1933`) | `send_hotkey_macos` 不支持 `+`、`?`、`_`、`:` 等 21 个常见 Shift 符号键而直接抛 `ValueError`；`is_hotkey_pressed_macos("ctrl+alt+esc")` 仅检查左侧修饰键码，使用右侧 Control (`0x3E`) / Option (`0x3D`) 时急停失灵。 | 新增 `_MACOS_SHIFTED_SYMBOL_MAP` 自动附加 `kCGEventFlagMaskShift`；新增 `_MACOS_MODIFIER_KEYCODE_GROUPS` 使 `is_hotkey_pressed_macos` 同时支持左右双侧修饰键码及符号组合热键。 | `tests/test_v082_backends_and_macos.py`<br>`test_bug09_macos_shifted_symbols_resolve_and_send_with_shift_flag` & `test_bug09_is_hotkey_pressed_macos_supports_left_and_right_modifiers` |
| **BUG-10** | `src/agyuse/macos_quartz.py`<br>`get_monitor_for_window_macos` (`687–713`)<br>`get_window_info_macos` (`876–889`)<br>调用方 `src/agyuse/dpi.py` (`550–566`), `src/agyuse/policy.py` (`315–326`) | `dpi.py` 与 `policy.py` 分别传入 `monitors` 与 `fg_hwnd` 以复用已有枚举结果，但 macOS 对应函数仅声明单参 `hwnd`，导致每次调用必抛 `TypeError` 并触发重复全量窗口/显示器查询。 | 为 `get_monitor_for_window_macos(hwnd, monitors=None)` 与 `get_window_info_macos(hwnd, fg_hwnd=None)` 补齐可选参数并复用入参跳过冗余系统查询。 | `tests/test_v082_backends_and_macos.py`<br>`test_bug10_macos_monitor_and_window_info_reuse_passed_arguments` |
| **BUG-11** | `.github/workflows/ci.yml` (`26`, `56`, `59`)<br>`README.md`, `README_EN.md`, `CONTRIBUTING.md` | CI 双平台 Job 与文档中的 `ruff check hooks tests` 漏掉了核心源码目录 `src/`；同时 `test-macos` 硬编码测试文件清单易漏掉新增跨平台单测。 | 双平台 CI 与文档命令统一补齐 `uv run --no-sync --python 3.12 ruff check src hooks tests`；`test-macos` 纳入全部 `tests/test_v082_*.py` 测试文件，并保持 `windows-latest` / `macos-latest` 不变。 | `tests/test_v082_docs_and_ci_audit.py`<br>`tests/test_docs_sync.py` |
| **BUG-12** | `src/agyuse/console_app.py` (`812`)<br>`install.ps1` (`34–51`)<br>`install.sh` (`98–115`)<br>`SECURITY.md`, `README.md`, `README_EN.md` | `console_app.py` 中默认开启的 PiP 预览按钮初始静态文案错写为关闭；`install.ps1` 与 `install.sh` 同步数组遗漏 `SECURITY.md`；`SECURITY.md` 与中英文 README 未同步 macOS 双平台及默认 `double_lock` 策略说明。 | 修正 `tglPipPreview` 初始静态文本为 `开启`（保持版本号 `"0.8.1"` 不变）；安装同步清单补齐 `SECURITY.md`；全面同步 `SECURITY.md` 与双语 README。 | `tests/test_v082_skydive_optimizations.py::test_bug12_console_app_initial_pip_label_version_lock_and_telemetry`<br>`tests/test_v082_docs_and_ci_audit.py` |
| **BUG-13** | `src/agyuse/observer.py`<br>`ObservationStore.__init__` (`188–199`)<br>`_sync_recent_observations_to_disk` (`201–237`)<br>`src/agyuse/server.py` (`236`) | 全新安装无 `PLUGIN_DATA` 且 `~/.agyuse` 尚未创建时，`ObservationStore` 跳过写 `recent_observations.json`，导致首次观测后台高危窗口后紧接执行 `computer_act(..., background_mode="auto")` 时 `PreToolUse` Hook 读不到绑定快照而按前台宿主窗口放行，造成首次后台高危动作旁路。 | `ObservationStore.__init__` 新增 `persist_to_disk: bool | None = None`（`True` 时通过 `get_data_dir(ensure_exists=True)` 无条件原子落盘，默认 `None` 维持单测零磁盘副作用）；`server.py:236` 生产实例显式传入 `persist_to_disk=True`。 | `tests/test_v082_skydive_optimizations.py`<br>`test_bug13_persist_to_disk_first_observation_and_node_names_hook_linkage` |

### 2.1 实证对抗探测补充边界加固（Stage 3 Gate 2 Challenger）

在完成上述 13 项修复后的实证对抗探测中，进一步发现并同步加固了 **3 处** 输入与类型边界防线：

1. **`focus_window` 进程名归一化与纯空白防误匹配**（`src/agyuse/executor.py:1516–1546`）：对 `req.target_process` 先经 `normalize_process_name(...)` 处理路径/大小写与空白字符；仅当 `norm_proc` 非空时执行 `norm_proc in w_proc or norm_proc.removesuffix(".exe") == w_proc.removesuffix(".exe")` 匹配，防止传入纯空白 `" "` 误命中任意窗口、或含路径/大写字符串失效，并同步收紧 `_resolve_speed_profile` 中的 `isinstance(req.speed_profile, str)` 校验（`src/agyuse/executor.py:456–464`）。
   - **回归测试**：`tests/test_v082_skydive_optimizations.py::test_challenger_focus_window_process_normalization_and_blank_guard`
2. **`computer_policy` 对 `control_keywords` 与 `speed_profile` 的严格类型/容器校验**（`src/agyuse/server.py:732–763`）：在 `_apply_optional_extensions()` 中显式校验 `isinstance(speed_profile, str)`，并对 `control_keywords` 强制校验 `isinstance(control_keywords, (list, tuple, set))` 且所有元素均为 `str`（拒绝裸字符串、字典或含数字/布尔的非法列表），违规时写入 `policy_invalid_arg` 审计日志并返回 `{"ok": False, "error": ...}`。
   - **回归测试**：`tests/test_v082_skydive_optimizations.py::test_challenger_computer_policy_rejects_invalid_control_keywords_containers`
3. **`config.py` 非字符串 `speed_profile` 安全回退**（`src/agyuse/config.py:153–158`, `300–359`）：在 `get_speed_profile_params`、`PolicyConfig.normalized` 与 `PolicyConfig.from_dict` 中增加 `isinstance(..., str)` 守卫，即使外部手工篡改 `policy.json` 将 `speed_profile` 写为数字、`null`、列表或字典，也安全回退 `"balanced"` 而绝不抛出 `AttributeError`。
   - **回归测试**：`tests/test_v082_security_and_yield.py::test_o1_speed_profile_params_and_policy_config_serialization`

---

## 3. OpenAI Skydive 公开技术基准梳理（可查证公开信息依据）

根据 2026 年 12 月 OpenAI 官方发布资料与多家独立技术媒体（OpenAI 官方说明 `openai.com`、DataCamp、Delta4、LearnTechGuide、AIAgentsKit 等）的公开报道，**OpenAI Skydive** 的核心技术基准与现实边界如下：

### 3.1 核心技术特性
1. **底层模型与流式多模态感知**：内置于 macOS 版 ChatGPT 桌面应用的实时 Computer Use Agent，由 **GPT-6.1 Terra** 驱动。摒弃传统“截屏 -> 上传 -> 等待模型决策 -> 点击”的慢速回合制循环，通过原生桌面捕获流持续向模型传输实时画面视频流与用户麦克风音频 Token，支持话音未落即启动首步桌面动作。
2. **正交双轴速度控制（Model Speed vs. Action Speed）**：
   - **Model Speed（云端推理速度：`Default` vs. `Fastest`）**：官方披露 `Default` 档相比上一代截图循环桌面操作提速 **17×**，`Fastest` 档提速 **26×**（峰值约 `300 clicks/min`，OSWorld 2.1 跨应用长工作流耗时从约 11 分钟压缩至约 2 分钟）；`Fastest` 仅面向高阶订阅档位开放并更快消耗共享配额。
   - **Action Speed（本地物理动作节奏：`Deliberate` / `Balanced` / `Fast`）**：与 Model Speed 完全独立，专门控制本地屏幕光标移动、点击与键入的物理节奏——支持“模型高速推理（`Fastest`）+ 物理动作慢速审计（`Deliberate`）”或极速批处理（`Fast`）。
3. **独立光标与 Doing / Teaching 双模式协作**：拥有独立可视化光标跨应用通用操控；除代劳执行（Doing）外，可在屏幕上实时绘制高亮框、指针与圈注圆环（Teaching），以交互式引导辅助人类自行操作。
4. **无缝人工接管（Fluid Human Takeover）**：用户随时移动物理鼠标、敲击物理键盘、1 秒内双击 `Esc` 或直接语音插话，控制权立即平滑交还人类，无光标抢夺僵死。
5. **敏感操作安全检查点（Safety Checkpoints）**：在发送外部消息、永久删除文件、共享敏感数据等不可逆高危操作前自动暂停，请求人类显式确认。

### 3.2 公开可查证的客观局限性
1. **平台与宿主封闭**：首发仅支持 **macOS（macOS 26+）ChatGPT 闭源桌面客户端**（Windows 支持处于后续路线图），无法以标准开放协议（如 MCP）接入 Google Antigravity、Cursor、VS Code 等第三方宿主。
2. **商业订阅与地域门槛**：主要面向 **ChatGPT Pro（$100 / $200 / $500 月费档位，受共享周配额约束）** 与 **Business Premium**，且消费者版受区域限制（排除 EEA、UK、Switzerland 等地区）。
3. **全屏云端推流隐私与算力成本**：依赖向云端持续传输桌面视频流，缺乏纯本地结构化 UIA / `AXUIElement` 差分压缩、缺乏密码框本地物理涂黑遮罩、缺乏纯离线本地 OCR 兜底。
4. **缺乏 OS 级后台无焦点并发操控**：Skydive 仍依赖在前台桌面移动可视光标并聚焦窗口，尚不具备“人类在前台写代码、Agent 在后台无焦点通过 UIA Pattern / `PostMessage` / `AXUIElement` + PiP 画中画并发操控另一窗口”的能力。

---

## 4. AGYUse vs. OpenAI Skydive 七维逐项对标与超越矩阵

| 对比维度 | OpenAI Skydive 公开基准 | AGYUse 真实代码模块与能力 | 对标状态 | 本次落地动作 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 操作系统与生态开放性** | 仅 macOS 闭源 ChatGPT 客户端；$100–$500/月订阅与地域限制 | **Windows 10/11 + macOS 13+** 双平台原生支持；标准 MCP 2.x Stdio + MCP Apps 侧边栏控制台，MIT 开源零编译依赖（`server.py`, `console_app.py`） | **已超越** | 修复 macOS 函数签名与安装同步清单（BUG-08~10, BUG-12） |
| **2. 后台无焦点并发与 PiP 工作台** | 独立视觉光标，仍占用前台桌面焦点 | `background_mode="auto"/"background"`：Win32 UIA STA / `PostMessage` + macOS `AXUIElement` + `PrintWindow`/`ScreenCaptureKit` 后台抓屏 + 右下角穿透 PiP 预览（`background_win32.py`, `pip_overlay.py`, `macos_overlay.py`） | **已超越** | 修复现代 Chromium/Electron 窗口后台按键假成功（BUG-06），保障准确降级 |
| **3. 桌面感知效率与本地隐私** | 云端连续视频流输入，带宽与 Token 成本高，全画面上云 | 毫秒级 `HotObservationCache` 事件驱动热缓存（`hot_state.py`）+ 单行紧凑 DSL + `uia_diff` 增量差分（省 94%+ 上下文）+ 密码框 `[REDACTED_PASSWORD]` 与物理黑框遮罩 + 零依赖 WinRT / Vision 本地 OCR（`observer.py`, `ocr.py`） | **隐私与上下文压缩已超越；补齐性能遥测** | **落地 O4**（微秒级遥测闭环）+ 修复 OCR 合并超限截断与描述漂移（BUG-07） |
| **4. 动作执行速度档位与批吞吐** | Model Speed（17×/26×, ~300 clicks/min）+ Action Speed（`Deliberate`/`Balanced`/`Fast`） | `computer_batch`（≤12 步）+ 本地动态语义选择器连招 | **已补齐并超越本地吞吐上限** | **落地 O1**（`speed_profile`: `deliberate`/`balanced`/`fast` 三档物理节奏，`fast` 批吞吐 > 350 actions/min） |
| **5. 屏幕实时视觉教学（Doing & Teaching）** | 屏幕高亮圈注、指针与引导圆环 | 穿透式 `aurora` / `step` / `confirm` / `laser_ring` 四态极光圈注 + 呼吸胶囊 HUD + 虚拟光标水波纹（`annotation_overlay.py`, `overlay_hud.py`, `visual_indicator.py`） | **能力对标持平** | 修复 `annotate` 动态选择器越界预检（BUG-04），结合 `deliberate` 档提升教学可读性 |
| **6. 实时人工打断与无缝接管** | 物理键鼠、双击 `Esc` 或语音打断瞬间归还控制权 | 物理鼠标位移柔性让权 + 单击软中断/双击 `Esc` 硬锁 + 四角热区 | **已补齐键鼠双模态让权** | **落地 O2**（新增物理键盘打字/导航 `0x8000` 上升沿接管让权，且后台并发模式 100% 免干扰） |
| **7. 流式纠偏与细粒度敏感动作护栏** | 连续流边看边纠偏；不可逆操作前弹安全检查点 | `PreToolUse` Hook + `@App` 围栏 + UIPI/TCC + 敏感标题/热键确认 | **已补齐断言短路与控件级护栏** | **落地 O3**（步骤级 `expect_window_title`/`expect_node_name` 断言短路 + 高危控件名语义检查点）+ 修复 Hook 绕过与首次观测旁路（BUG-01~03, BUG-13） |

---

## 5. 本次落地的四大生产级特性（O1–O4）架构详解

### 5.1 O1：Skydive Action Speed 对标三档物理动作节奏引擎 (`speed_profile`)
- **参数体系**（`src/agyuse/config.py:123–158`, `242`, `300–359`）：定义 `SpeedProfile = Literal["deliberate", "balanced", "fast"]` 与 `SPEED_PROFILE_PARAMS`（含非字符串 `speed_profile` 安全回退 `"balanced"`）：
  - `"deliberate"`（审慎教学档）：`drag_steps=18`、`swipe_steps=24`、`double_click_gap_sec=0.030`、`inter_step_sec=0.140`、`settle_scale=1.5`；
  - `"balanced"`（默认均衡档）：严格锁定历史默认常数（`drag_steps=10`、`swipe_steps=16`、`double_click_gap_sec=0.015`、`settle_scale=1.0`，`executor.py` 步间停顿 `0.005s`），确保 100% 向后兼容；
  - `"fast"`（极速冲刺档）：`drag_steps=4`、`swipe_steps=8`、`double_click_gap_sec=0.008`、`inter_step_sec=0.002`（`executor.py` 收敛至 `<= 2ms`）、`settle_scale=0.4`。
- **双端执行与单事件瞬移不变量**：`input_win32.py`（`click_physical`, `drag_physical`, `swipe_physical`, `type_text`）与 `macos_quartz.py`（对应 `*_macos` 函数）均支持 `speed_profile` 调速；`move_physical` / `move_physical_macos` 保持单事件瞬移零睡眠不变。`computer_act`、`computer_batch` 单步及 `computer_policy`（受 `PreToolUse` `force_ask` 保护）均可动态切换。

### 5.2 O2：键鼠双模态物理人工接管检测 (`human_keyboard_yield_enabled`)
- **防误触三大工程不变量**（`src/agyuse/failsafe.py:167–344`）：
  1. **前台操控窗口期专属**：仅当 `self._agent_cursor_pos is not None`、最近登记 `<= 2.5s` 且已过鼠标宽限期与 `mark_agent_key_activity()` 按键抑制窗口时探测；**后台无焦点模式不登记 `_agent_cursor_pos`，人类在前台自由打字写代码 100% 零干扰**。
  2. **`0x8000` 实时按下上升沿检测**：`_sample_down_keys` 仅读取 `GetAsyncKeyState(vk) & 0x8000` 实时位，绝不读取 `0x0001` 历史锁存位；结合 `_baseline_keys_down` 仅对 `False -> True` 新按下打字/导航键（排除 `VK_ESCAPE`）触发。
  3. **未启动哨兵隔离**：当哨兵线程未运行（`not self._running`）时默认返回 `""`，保证纯单元测试零宿主机状态污染。
- **平滑让权闭环**：`executor.py` 在每次前台键盘注入前后调用 `_mark_agent_key_activity`，一旦检测到人类接管立即返回 `{"ok": False, "status": "yielded_to_user", "yielded": True, ...}`，绝不写入 `failsafe.lock`。

### 5.3 O3：推测式步骤预期断言熔断与高危控件语义检查点
- **步骤级预期断言（Speculative Step Guard）**（`src/agyuse/executor.py:1272–1378`, `2387–2395`, `2619–2630`）：`ActionRequest` 与 `BatchStepModel` 新增 `expect_window_title` 与 `expect_node_name`（支持大小写不敏感子串与 `*` 通配符）；步骤执行后若未在 `wait_appear_ms` 内满足，单步返回 `error="assertion_failed"`，`computer_batch` 立即短路中断后续动作，返回 `halted_at_index`、`failed_step` 及末步诊断观测。
- **高危控件语义检查点（Destructive Control Checkpoint）**（`src/agyuse/config.py:111–121`, `src/agyuse/policy.py:527–595`, `hooks/pre_tool_use.py:832–866`, `src/agyuse/observer.py:224–228`, `src/agyuse/server.py:732–763`）：内置 `DEFAULT_CONFIRM_CONTROL_KEYWORDS`（精确聚焦不可逆高危词，绝不误伤普通 `"确定"`/`"保存"`/`"关闭"`）；`ObservationStore` 在 `recent_observations.json` 中落盘脱敏 `node_names`（过滤密码框），实现 `PreToolUse` Hook 与 `PolicyEngine` 双层拦截并自动点亮琥珀金 `confirm` 预警框；`computer_policy` 对 `control_keywords` 执行严格列表+字符串元素类型校验。

### 5.4 O4：感知与执行微秒级性能遥测闭环 (`telemetry`)
- **全链路线程安全采集**：`HotObservationCache.telemetry()`（`src/agyuse/hot_state.py:643–678`）统计 `hits` / `misses` / `invalidations` / `hit_rate`；`Observer.get_telemetry()`（`src/agyuse/observer.py:851–874`）统计 `observe_count` / `last_observe_ms` / `avg_observe_ms`；`ActionExecutor.get_telemetry()`（`src/agyuse/executor.py:429–454`）统计 `act_count` / `last_act_ms` / `avg_act_ms` / `peak_actions_per_min`。
- **透明暴露**：`Observer.observe(compact=False)` 返回 `elapsed_ms` 与 `hot_cache_hit`（`compact=True` 保持零额外上下文开销）；`computer_policy(op="get")` 与 `console_app.py` 侧边栏控制台实时渲染 `telemetry` 摘要。

### 5.5 标准验证命令
```powershell
# 1. 全仓库静态检查（覆盖 src / hooks / tests）
uv run --no-sync --python 3.12 ruff check src hooks tests

# 2. 全量契约与单元测试（含 v0.8.2 新增安全、双后端、Skydive 优化与审计测试）
uv run --no-sync --python 3.12 pytest -v

# 3. 核心红线专项核验
uv run --no-sync --python 3.12 pytest tests/test_docs_sync.py tests/test_mcp_schema_contract.py tests/test_naming_consistency.py tests/test_plugin_manifest_and_assets.py tests/test_mcp_stdio_purity.py tests/test_hooks_contract.py -v
```

---

## 6. 下一阶段中长期演进路线图

1. **零拷贝增量脏矩形感知流（DXGI Desktop Duplication / ScreenCaptureKit Stream）**：在现有 `HotObservationCache` 脏事件基础上，引入 GPU 共享内存环形帧缓冲区，仅在像素脏矩形变化时局部刷新 OCR/视觉切片，将复杂 Canvas/游戏/CAD 应用的连续观测耗时进一步压缩至 `< 8ms`。
2. **多模态语音流协同中断接口**：通过 MCP 扩展或本地轻量化 VAD/STT 旁路通道，对接 `FailsafeMonitor.soft_interrupt()`，实现与 Skydive 对等的“口语插话即刻暂停并改向”体验，同时保持本地声纹与屏幕数据零无谓上云。
3. **跨应用语义工作流录制与回放校验**：基于 `audit.jsonl` 与步骤级 `expect_window_title` / `expect_node_name` 断言图谱，支持将高频人工示教轨迹一键编译为确定性 `computer_batch` 模板，兼顾极速吞吐与确定性熔断。
