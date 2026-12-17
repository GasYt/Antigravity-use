# AGYUse 桌面自动化规范

1. **工具优先级**：能通过 CLI (`run_command`)、文件读写或内置浏览器子代理完成的工作，严禁绕道使用 `computer_act` / `computer_batch` 进行桌面模拟点击。
2. **先观测后操作**：执行任何点击、输入或快捷键前，必须先调用 `computer_observe` 获取最新 `observation_id`；优先使用 UIA 返回的 `ref_id`（如 `e12`）定位控件，仅在 UIA 缺失或自绘界面时开启 `include_screenshot=true`。
3. **批处理降延迟**：连续多步确定性操作优先合并为单次 `computer_batch`（如点击输入框 -> 输入文本 -> 回车 -> 等待），并开启 `observe_after=true`。
4. **安全边界**：遇到 Windows UAC 提权弹窗、锁屏、密码/2FA/支付确认或 Failsafe 急停触发时，立即停止并交还用户处理，严禁尝试绕过安全护栏或修改策略文件自解锁定。
