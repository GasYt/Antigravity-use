---
name: agyuse
description: >-
  Windows 桌面级 GUI 自动化与视觉交互技能（AGYUse Computer Use）。
  当用户需要操控本地桌面应用、传统 Win32/WPF/Electron 客户端窗口、
  或通过 UIA 树与高 DPI 归一化坐标执行批量桌面操作时激活本技能。
---

# AGYUse 桌面操控指南

## 核心工作流

1. **首轮观测（UIA Tree-first）**
   - 调用 `computer_observe(target="screen", include_uia=true, include_screenshot=false)`。
   - 若目标界面为自绘/Canvas 或 UIA 节点过少（`< 5`），系统会自动附带压缩截图；也可显式传入 `include_screenshot=true, annotate_uia=true` 开启 SoM（Set-of-Mark）编号框辅助定位。
2. **精准交互与批处理**
   - 优先使用 `ref_id`（例如 `click(ref_id="e4")`），免去坐标换算。
   - 需要坐标定位时统一使用 **`[0, 1000]` 归一化坐标**（`coord_space="norm_1000"`），AGYUse 会自动完成 150%+ 高 DPI 物理像素与 `SendInput` 映射。
   - 连续操作使用 `computer_batch`（单批最多 12 步），例如：
     ```json
     {
       "observation_id": "obs_0001_a3f9",
       "steps": [
         {"action": "click", "ref_id": "e4"},
         {"action": "type", "text": "中文测试文本", "input_method": "auto"},
         {"action": "key", "keys": ["enter"]},
         {"action": "wait", "wait_ms": 500}
       ],
       "observe_after": true
     }
     ```
3. **中文 IME 无损输入**
   - `input_method="auto"` 会自动按 **UIA `ValuePattern` → `KEYEVENTF_UNICODE` → 原子剪贴板恢复粘贴** 降级执行，即使系统处于微软拼音中文模式也不会漏字或串入拼音。
4. **急停与安全策略**
   - 用户随时按下物理 `Esc` 键（或将鼠标移入屏幕左上角 4px 热区）即可立即触发 Failsafe 急停。
   - 详细白名单与确认策略说明见 [security-policy.md](./references/security-policy.md)。
