---
name: agyuse
description: >-
  Windows 10/11 与 macOS 13+ 极速桌面级 GUI 自动化与视觉交互技能（AGYUse Computer Use）。
  操控本地桌面应用（Win32/WPF/Qt/Electron/AppKit/SwiftUI），通过同回合并行感知、UIA+OCR 融合、
  键盘搜索导航与 `computer_batch` 单批连招在 2-3 轮内精准完成任务。
---

# AGYUse 极速桌面操控 SOP

> **回合预算目标**：常规单应用任务（唤起 → 定位对象 → 输入/点击执行 → 验证收尾）控制在 **2–3 个工具回合**内完成。

## 1. 标准 3 轮极速工作流

### Turn 1：同回合并行感知（O(1) 起手）
- **已知应用名时**（如微信 `Weixin.exe`/`WeChat.exe`、记事本 `notepad.exe`）：在同一回合**并行发出**：
  1. `computer_windows(include_minimized=true)` —— 获取全局窗口 `hwnd`、`policy_tier` 与 `failsafe` 状态；
  2. `computer_observe(target="process:<app>", ocr_fallback="auto", include_screenshot=true)` —— 若窗口在屏直接拿到首帧快照与 `observation_id`（节点数为 `0` 或仅返回外框按钮时自动触发原生离线 OCR 融合），省去二次往返。
- **权限预判**：若已知或查得目标窗口 `policy_tier == "unlisted"` 且任务含点击/输入，**立即先调（或与下一次观测并行调）** `computer_policy(op="allow_process", process_name="<proc>", reason="...")`，避免动作被拒浪费回合。

### Turn 2：`computer_batch` 单批推测式连招
- **严禁碎步拆包**：禁止将“点击列表/搜索框 → 输入文字 → 按回车”拆成多次 `computer_act`。一律合并进单次 `computer_batch(..., observe_after=true, include_screenshot=true)`，常规操作设步骤 `speed_profile="fast"`。
- **双轨高精度定位（彻底告别盲猜坐标）**：
  1. **语义节点直点（首选）**：优先用 `ref_id`（含 UIA `e*` 如 `e1 Button "发送" [420,880]` 与 OCR `o*` 节点），或跨弹窗步骤用动态选择器 `match_name`（支持 `*` 通配符如 `"文件传输助手*"`、`wait_appear_ms=1200`）。
  2. **键盘与搜索优先（Keyboard-First，IM/编辑器/长列表利器）**：当目标会话可能不在首屏或界面为自绘列表（微信/飞书/钉钉/QQ/Slack/IDE）时，无需滚轮翻找，直接在 `computer_batch` 中置前并走快捷键流：
     - `focus_window(target_hwnd=N)` → `hotkey(keys=["ctrl","f"])`（macOS 用 `["cmd","f"]`）→ `wait(wait_ms=150)` → `type(text="目标名", clear_before_typing=true)` → `wait(wait_ms=300)` → `key(keys=["enter"])` → `wait(wait_ms=150)` → `type(text="发送内容", press_enter=true)`。
     - 可在关键步骤附加 `expect_window_title` 或 `expect_node_name` 断言：若中途未命中立即短路返回 `assertion_failed`，防止误发到错误会话！
- **自绘客户端模式选择**：对 Qt/微信/游戏/自绘 Canvas 窗口，显式传 `background_mode="foreground"`（或依赖 `auto` 自动置前），切勿强行后台盲点；若首次观测仅见外框按钮（`最小化/最大化/关闭`）而无内容节点，必须传 `ocr_fallback="always", include_screenshot=true`。

### Turn 3：零幻觉核验 + 并行收尾
- 检查 `computer_batch` 返回的新观测与截图：
  - 若截图内联返回：直接目视核验关键证据（如右侧会话标题确为目标联系人、底部已出现新发出的消息气泡、输入框已清空），随后调 `computer_policy(op="release_hud")`。
  - 若截图被宿主卸载为本地文件（`[Resource offloaded to file:///...]`）：**严禁不看图直接宣布完成**！在同一回合**并行调用** `read_file(截图路径)` + `computer_policy(op="release_hud")`：若图片确认成功则直接回复用户结束（省 1 轮）；若未成功则基于最新 `observation_id` 立即修正补执行。

---

## 2. 最小化与系统托盘极速唤起范式

1. **常规最小化窗口**（`computer_windows(include_minimized=true)` 中可见 `hwnd` 且 `is_minimized=true`）：
   - 直接在动作首步调用 `focus_window(target_hwnd=N)` 恢复并置前（无需去点任务栏）。
2. **隐藏至系统托盘**（进程在运行但无顶层 `hwnd`，如微信/QQ 最小化到托盘）：
   - **禁止**调用 `computer_observe(target="process:explorer.exe")`（任务栏非普通文档窗口）。
   - **1 批唤起法**：先 `computer_observe(target="screen", crop_box=[750, 750, 1000, 1000], include_screenshot=true)` 观测右下角；若图标已露出一键 `click`；若在溢出区，单次 `computer_batch` 连发 `[click(托盘展开箭头), click(match_name="*微信*", wait_appear_ms=1000)]`，1 轮唤起主窗口。

---

## 3. 应用启动与 IDE 协同规范

- **启动桌面应用防假死**：桌面有快捷方式时优先 `computer_observe(target="screen")` + `double_click` 原生启动；若用 Shell 启动 Windows GUI 程序，须用 `explorer.exe "路径"` 并确认 `computer_windows` 出现真实 `hwnd`，严禁凭 `Start-Process` 返回 `exit 0` 假定已打开。
- **GUI + 文件混合协同**：遇“在 IDE/编辑器编写并运行代码”任务，长代码一律先用 `write_file`/`edit_file` 写盘，再用 `computer_batch` 刷新（`F5`）与运行，禁止往 IDE 粘贴长代码。

---

## 4. 安全策略与中断处理速查（免查子文档）

- **Failsafe 硬锁恢复**：见 `failsafe.tripped == true` 时先告知用户触发原因并请求解锁确认；用户同意后调 `computer_policy(op="reset_failsafe", reason="用户确认恢复")`（可与后续观测同回合并行）。
- **柔性让权与软中断**：返回 `status="yielded_to_user"`（用户移动鼠标/敲键盘接管）或 `soft_interrupted`（单击 `Esc`）时未写死锁文件，礼貌询问用户是否继续即可。
- **高危确认与硬阻断**：返回 `safety_decision="require_confirmation"` 时屏幕已亮起琥珀金框，向用户说明具体操作并获批后再带 `safety_acknowledgement=true` 重试；遇 `safety_decision="blocked"` / UAC / 锁屏 / 密码支付框立即停止。
- **扩展参考**：`@App` 会话靶向围栏（`pin_target` / `unpin_target`）及完整 15 项策略参数详见 [security-policy.md](./references/security-policy.md)。
