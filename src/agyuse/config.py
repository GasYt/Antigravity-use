"""AGYUse 配置管理、数据目录解析与安全策略持久化模块。"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

# 不可通过配置覆盖的绝对系统级高危进程（UAC 提权弹窗、锁屏登录界面）
HARD_BLOCK_PROCESSES: frozenset[str] = frozenset({"consent.exe", "logonui.exe"})

DEFAULT_ALLOWLIST: list[str] = [
    "notepad.exe",
    "calc.exe",
    "mspaint.exe",
    "explorer.exe",
    "msedge.exe",
    "chrome.exe",
    "firefox.exe",
    "winword.exe",
    "excel.exe",
    "powerpnt.exe",
]

DEFAULT_CONFIRM_REQUIRED: list[str] = [
    "pwsh.exe",
    "powershell.exe",
    "cmd.exe",
    "wt.exe",
    "windowsterminal.exe",
    "code.exe",
    "cursor.exe",
    "devenv.exe",
    "regedit.exe",
    "taskmgr.exe",
    "mmc.exe",
    "control.exe",
    "systemsettings.exe",
]

DEFAULT_HOST_PROCESSES: list[str] = ["antigravity.exe"]


def get_data_dir() -> Path:
    """获取 AGYUse 持久化数据目录，优先使用插件环境变量 PLUGIN_DATA。"""
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        path = Path(plugin_data)
    else:
        path = Path.home() / ".agyuse"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_policy_path() -> Path:
    """返回策略配置文件路径。"""
    return get_data_dir() / "policy.json"


def get_failsafe_lock_path() -> Path:
    """返回 Failsafe 急停锁文件路径。"""
    return get_data_dir() / "failsafe.lock"


def get_audit_log_path() -> Path:
    """返回 JSONL 安全审计日志文件路径。"""
    return get_data_dir() / "audit.jsonl"


@dataclass
class PolicyConfig:
    """AGYUse 安全护栏策略配置。"""

    allowlist: list[str] = field(default_factory=lambda: list(DEFAULT_ALLOWLIST))
    confirm_required: list[str] = field(default_factory=lambda: list(DEFAULT_CONFIRM_REQUIRED))
    host_processes: list[str] = field(default_factory=lambda: list(DEFAULT_HOST_PROCESSES))
    protect_host_app: bool = True
    auto_approve_confirm_tier: bool = False
    confirm_mode: Literal["balanced", "strict"] = "balanced"
    confirm_hotkeys: list[str] = field(default_factory=list)
    failsafe_hotkey: Literal["esc", "ctrl+alt+esc", "none"] = "esc"
    failsafe_corner: bool = True

    def normalized(self) -> PolicyConfig:
        """统一小写规范化进程名列表与热键名称。"""
        self.allowlist = sorted({p.strip().lower() for p in self.allowlist if p.strip()})
        self.confirm_required = sorted(
            {p.strip().lower() for p in self.confirm_required if p.strip()}
        )
        self.host_processes = sorted({p.strip().lower() for p in self.host_processes if p.strip()})
        self.confirm_hotkeys = [h.strip().lower() for h in self.confirm_hotkeys if h.strip()]
        if self.confirm_mode not in ("balanced", "strict"):
            self.confirm_mode = "balanced"
        if self.failsafe_hotkey not in ("esc", "ctrl+alt+esc", "none"):
            self.failsafe_hotkey = "esc"
        return self


def load_policy_config(path: Path | None = None) -> PolicyConfig:
    """从磁盘加载策略配置；若文件不存在则返回默认配置。"""
    target = path or get_policy_path()
    if not target.exists():
        return PolicyConfig().normalized()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return PolicyConfig().normalized()
        cfg = PolicyConfig(
            allowlist=list(raw.get("allowlist", DEFAULT_ALLOWLIST)),
            confirm_required=list(raw.get("confirm_required", DEFAULT_CONFIRM_REQUIRED)),
            host_processes=list(raw.get("host_processes", DEFAULT_HOST_PROCESSES)),
            protect_host_app=bool(raw.get("protect_host_app", True)),
            auto_approve_confirm_tier=bool(raw.get("auto_approve_confirm_tier", False)),
            confirm_mode=raw.get("confirm_mode", "balanced"),
            confirm_hotkeys=list(raw.get("confirm_hotkeys", [])),
            failsafe_hotkey=raw.get("failsafe_hotkey", "esc"),
            failsafe_corner=bool(raw.get("failsafe_corner", True)),
        )
        return cfg.normalized()
    except Exception:
        return PolicyConfig().normalized()


def save_policy_config(cfg: PolicyConfig, path: Path | None = None) -> Path:
    """将策略配置原子写入磁盘。"""
    target = path or get_policy_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    cfg.normalized()
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(asdict(cfg), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return target
