# AGYUse (Windows 10/11 & macOS 13+)
1. 优先 CLI/文件/浏览器；桌面操作先 `computer_observe`（默认紧凑差分无图，小控件用 `crop_box`）。
2. 多步合并 `computer_batch`；单步输入用 `type_text_at(x,y,clear_before_typing,press_enter)`；结束后 `computer_policy(op="release_hud")`。
3. 遇 UAC/锁屏/2FA/支付/Failsafe 或 macOS 辅助功能与屏幕录制权限未授权时立即停止交还用户。
