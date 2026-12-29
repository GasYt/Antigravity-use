"""AGYUse 配置管理、数据目录解析与安全策略持久化模块。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

# 不可通过配置覆盖的绝对系统级高危进程（Windows UAC/锁屏、macOS 系统鉴权弹窗）
HARD_BLOCK_PROCESSES: frozenset[str] = frozenset(
    {
        "consent.exe",
        "logonui.exe",
        "securityagent",
        "coreautha",
        "loginwindow",
        "universalaccessauthwarn",
        "authorizationhost",
        "coreauthui",
        "coreauthd",
    }
)

DEFAULT_ALLOWLIST: list[str] = [
    # Windows 常用应用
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
    # macOS 常用应用
    "textedit",
    "calculator",
    "preview",
    "finder",
    "notes",
    "safari",
    "google chrome",
    "firefox",
    "microsoft edge",
    "访达",
    "文本编辑",
    "预览",
    "计算器",
    "备忘录",
    "microsoft word",
    "microsoft excel",
    "microsoft powerpoint",
    "pages",
    "numbers",
    "keynote",
]

DEFAULT_CONFIRM_REQUIRED: list[str] = [
    # Windows 需确认应用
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
    # macOS 需确认应用
    "terminal",
    "iterm2",
    "code",
    "cursor",
    "system settings",
    "system preferences",
    "activity monitor",
    "keychain access",
    "终端",
    "系统设置",
    "活动监视器",
    "钥匙串访问",
    "visual studio code",
]

DEFAULT_HOST_PROCESSES: list[str] = ["antigravity.exe", "antigravity"]

DEFAULT_CONFIRM_TITLE_KEYWORDS: list[str] = [
    "支付",
    "收银台",
    "付款",
    "checkout",
    "payment",
    "billing",
    "2fa",
    "两步验证",
    "双因素",
    "授权登录",
]

DEFAULT_CONFIRM_CONTROL_KEYWORDS: list[str] = [
    "永久删除",
    "清空回收站",
    "格式化磁盘",
    "确认支付",
    "立即转账",
    "permanently delete",
    "empty recycle bin",
    "format disk",
    "confirm payment",
]

SpeedProfile = Literal["deliberate", "balanced", "fast"]
VALID_SPEED_PROFILES: frozenset[str] = frozenset({"deliberate", "balanced", "fast"})
SPEED_PROFILE_PARAMS: dict[str, dict[str, float | int]] = {
    "deliberate": {
        "drag_steps": 18,
        "swipe_steps": 24,
        "step_sleep_sec": 0.008,
        "double_click_gap_sec": 0.030,
        "inter_step_sec": 0.140,
        "settle_scale": 1.5,
    },
    "balanced": {
        "drag_steps": 10,
        "swipe_steps": 16,
        "step_sleep_sec": 0.004,
        "double_click_gap_sec": 0.015,
        "inter_step_sec": 0.050,
        "settle_scale": 1.0,
    },
    "fast": {
        "drag_steps": 4,
        "swipe_steps": 8,
        "step_sleep_sec": 0.002,
        "double_click_gap_sec": 0.008,
        "inter_step_sec": 0.008,
        "settle_scale": 0.4,
    },
}


def get_speed_profile_params(profile: str | None) -> dict[str, float | int]:
    """根据调速档位名称返回对应的物理动作节奏参数表（非法值安全回退 balanced）。"""
    key = profile.strip().lower() if isinstance(profile, str) else ""
    if key not in VALID_SPEED_PROFILES:
        key = "balanced"
    return dict(SPEED_PROFILE_PARAMS[key])


def normalize_process_name(name: str) -> str:
    """将进程名或完整可执行文件路径归一化为纯基名小写（兼容 Windows .exe 与 macOS .app）。"""
    raw = (name or "").strip().replace("\\", "/").rstrip("/")
    if not raw:
        return ""
    base = raw.rsplit("/", 1)[-1].strip().lower()
    if base.endswith(".app"):
        base = base[:-4]
    return base


def get_data_dir(ensure_exists: bool = False) -> Path:
    """获取 AGYUse 持久化数据目录，优先使用插件环境变量 PLUGIN_DATA。

    默认不创建目录，仅在显式传 ensure_exists=True 或实际写入文件时创建。
    """
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        path = Path(plugin_data)
    else:
        path = Path.home() / ".agyuse"
    if ensure_exists:
        path.mkdir(parents=True, exist_ok=True)
    return path


def get_policy_path(ensure_exists: bool = False) -> Path:
    """返回策略配置文件路径。"""
    return get_data_dir(ensure_exists=ensure_exists) / "policy.json"


def get_failsafe_lock_path(ensure_exists: bool = False) -> Path:
    """返回 Failsafe 急停锁文件路径。"""
    return get_data_dir(ensure_exists=ensure_exists) / "failsafe.lock"


def get_audit_log_path(ensure_exists: bool = False) -> Path:
    """返回 JSONL 安全审计日志文件路径。"""
    return get_data_dir(ensure_exists=ensure_exists) / "audit.jsonl"


def get_recent_observations_path(ensure_exists: bool = False) -> Path:
    """返回最近观测窗口绑定缓存文件路径（recent_observations.json）。"""
    return get_data_dir(ensure_exists=ensure_exists) / "recent_observations.json"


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
    confirm_title_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIRM_TITLE_KEYWORDS)
    )
    visual_indicator: bool = True
    ambient_hud: bool = True
    cursor_smooth_move: bool = True
    cursor_idle_sec: float = 2.0
    auto_focus_target: bool = True
    failsafe_hotkey: Literal["esc", "ctrl+alt+esc", "none"] = "esc"
    failsafe_corner: bool = True
    # v0.6.0：Skydive 同款人机共驾柔性让权与单/双击 Esc 分级控制
    human_yield_enabled: bool = True
    human_yield_threshold_px: int = 150
    human_yield_grace_ms: int = 280
    human_yield_confirm_ms: int = 120
    failsafe_esc_mode: Literal["single_lock", "double_lock"] = "double_lock"
    esc_double_tap_ms: int = 450
    # v0.7.0：原生离线 OCR 兜底、WinEvent 热感知缓存与 UI 稳态等待
    ocr_fallback: Literal["auto", "always", "off"] = "auto"
    hot_cache_enabled: bool = True
    hot_cache_max_age_sec: float = 2.0
    ui_settle_enabled: bool = True
    ui_settle_max_ms: int = 320
    # v0.8.2：Skydive Action Speed 三档调速、高危控件语义检查点与物理键盘接管让权
    speed_profile: str = "balanced"
    confirm_control_keywords: list[str] = field(
        default_factory=lambda: list(DEFAULT_CONFIRM_CONTROL_KEYWORDS)
    )
    human_keyboard_yield_enabled: bool = True
    # v0.9.0：指针短暂借用、点击前像素防漂移与纯内存历史帧归档
    pointer_lease_enabled: bool = True
    pre_click_drift_guard: bool = True
    frame_history_enabled: bool = True

    def normalized(self) -> PolicyConfig:
        """统一小写基名规范化进程名列表与热键名称。"""
        self.allowlist = sorted(
            {normalize_process_name(p) for p in self.allowlist if normalize_process_name(p)}
        )
        self.confirm_required = sorted(
            {normalize_process_name(p) for p in self.confirm_required if normalize_process_name(p)}
        )
        self.host_processes = sorted(
            {normalize_process_name(p) for p in self.host_processes if normalize_process_name(p)}
        )
        self.confirm_hotkeys = [h.strip().lower() for h in self.confirm_hotkeys if h.strip()]
        self.confirm_title_keywords = [
            k.strip().lower() for k in self.confirm_title_keywords if k.strip()
        ]
        if self.confirm_mode not in ("balanced", "strict"):
            self.confirm_mode = "balanced"
        if self.failsafe_hotkey not in ("esc", "ctrl+alt+esc", "none"):
            self.failsafe_hotkey = "esc"
        self.cursor_smooth_move = bool(self.cursor_smooth_move)
        try:
            self.cursor_idle_sec = max(0.2, min(60.0, float(self.cursor_idle_sec)))
        except (TypeError, ValueError):
            self.cursor_idle_sec = 2.0
        self.human_yield_enabled = bool(self.human_yield_enabled)
        try:
            self.human_yield_threshold_px = max(8, min(800, int(self.human_yield_threshold_px)))
        except (TypeError, ValueError):
            self.human_yield_threshold_px = 150
        try:
            self.human_yield_grace_ms = max(0, min(5000, int(self.human_yield_grace_ms)))
        except (TypeError, ValueError):
            self.human_yield_grace_ms = 280
        try:
            self.human_yield_confirm_ms = max(0, min(2000, int(self.human_yield_confirm_ms)))
        except (TypeError, ValueError):
            self.human_yield_confirm_ms = 120
        if self.failsafe_esc_mode not in ("single_lock", "double_lock"):
            self.failsafe_esc_mode = "double_lock"
        try:
            self.esc_double_tap_ms = max(150, min(2000, int(self.esc_double_tap_ms)))
        except (TypeError, ValueError):
            self.esc_double_tap_ms = 450
        if self.ocr_fallback not in ("auto", "always", "off"):
            self.ocr_fallback = "auto"
        self.hot_cache_enabled = bool(self.hot_cache_enabled)
        try:
            self.hot_cache_max_age_sec = max(0.1, min(30.0, float(self.hot_cache_max_age_sec)))
        except (TypeError, ValueError):
            self.hot_cache_max_age_sec = 2.0
        self.ui_settle_enabled = bool(self.ui_settle_enabled)
        try:
            self.ui_settle_max_ms = max(50, min(2000, int(self.ui_settle_max_ms)))
        except (TypeError, ValueError):
            self.ui_settle_max_ms = 320
        norm_profile = (
            self.speed_profile.strip().lower() if isinstance(self.speed_profile, str) else ""
        )
        self.speed_profile = norm_profile if norm_profile in VALID_SPEED_PROFILES else "balanced"
        self.confirm_control_keywords = [
            str(k).strip().lower() for k in self.confirm_control_keywords if str(k).strip()
        ]
        self.human_keyboard_yield_enabled = bool(self.human_keyboard_yield_enabled)
        self.pointer_lease_enabled = bool(self.pointer_lease_enabled)
        self.pre_click_drift_guard = bool(self.pre_click_drift_guard)
        self.frame_history_enabled = bool(self.frame_history_enabled)
        return self

    def to_dict(self) -> dict[str, Any]:
        """转换为可 JSON 序列化的字典副本。"""
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PolicyConfig:
        """从字典安全反序列化为 PolicyConfig（缺省字段自动回退默认值）。"""
        if not isinstance(raw, dict):
            return cls().normalized()
        raw_ctrl = raw.get("confirm_control_keywords", DEFAULT_CONFIRM_CONTROL_KEYWORDS)
        ctrl_list = (
            list(raw_ctrl)
            if isinstance(raw_ctrl, (list, tuple, set))
            else list(DEFAULT_CONFIRM_CONTROL_KEYWORDS)
        )
        raw_speed = raw.get("speed_profile", "balanced")
        speed_profile = raw_speed if isinstance(raw_speed, str) else "balanced"
        return cls(
            allowlist=list(raw.get("allowlist", DEFAULT_ALLOWLIST)),
            confirm_required=list(raw.get("confirm_required", DEFAULT_CONFIRM_REQUIRED)),
            host_processes=list(raw.get("host_processes", DEFAULT_HOST_PROCESSES)),
            protect_host_app=bool(raw.get("protect_host_app", True)),
            auto_approve_confirm_tier=bool(raw.get("auto_approve_confirm_tier", False)),
            confirm_mode=raw.get("confirm_mode", "balanced"),
            confirm_hotkeys=list(raw.get("confirm_hotkeys", [])),
            confirm_title_keywords=list(
                raw.get("confirm_title_keywords", DEFAULT_CONFIRM_TITLE_KEYWORDS)
            ),
            visual_indicator=bool(raw.get("visual_indicator", True)),
            ambient_hud=bool(raw.get("ambient_hud", True)),
            cursor_smooth_move=bool(raw.get("cursor_smooth_move", True)),
            cursor_idle_sec=float(raw.get("cursor_idle_sec", 2.0)),
            auto_focus_target=bool(raw.get("auto_focus_target", True)),
            failsafe_hotkey=raw.get("failsafe_hotkey", "esc"),
            failsafe_corner=bool(raw.get("failsafe_corner", True)),
            human_yield_enabled=bool(raw.get("human_yield_enabled", True)),
            human_yield_threshold_px=int(raw.get("human_yield_threshold_px", 150)),
            human_yield_grace_ms=int(raw.get("human_yield_grace_ms", 280)),
            human_yield_confirm_ms=int(raw.get("human_yield_confirm_ms", 120)),
            failsafe_esc_mode=raw.get("failsafe_esc_mode", "double_lock"),
            esc_double_tap_ms=int(raw.get("esc_double_tap_ms", 450)),
            ocr_fallback=raw.get("ocr_fallback", "auto"),
            hot_cache_enabled=bool(raw.get("hot_cache_enabled", True)),
            hot_cache_max_age_sec=float(raw.get("hot_cache_max_age_sec", 2.0)),
            ui_settle_enabled=bool(raw.get("ui_settle_enabled", True)),
            ui_settle_max_ms=int(raw.get("ui_settle_max_ms", 320)),
            speed_profile=speed_profile,
            confirm_control_keywords=ctrl_list,
            human_keyboard_yield_enabled=bool(raw.get("human_keyboard_yield_enabled", True)),
            pointer_lease_enabled=bool(raw.get("pointer_lease_enabled", True)),
            pre_click_drift_guard=bool(raw.get("pre_click_drift_guard", True)),
            frame_history_enabled=bool(raw.get("frame_history_enabled", True)),
        ).normalized()


DEFAULT_POLICY: dict[str, Any] = asdict(PolicyConfig().normalized())


_POLICY_CACHE_TTL_SEC = 0.5
_POLICY_CACHE_LOCK = threading.Lock()
_POLICY_WRITE_LOCK = threading.Lock()
_POLICY_CACHE: dict[Path, tuple[float, tuple[bool, int, int], PolicyConfig]] = {}


def clear_policy_cache() -> None:
    """清空策略配置内存缓存（主要用于测试隔离）。"""
    with _POLICY_CACHE_LOCK:
        _POLICY_CACHE.clear()


def _clone_policy(cfg: PolicyConfig) -> PolicyConfig:
    return copy.deepcopy(cfg)


def load_policy_config(path: Path | None = None) -> PolicyConfig:
    """从磁盘加载策略配置（带 0.5s TTL + mtime_ns/size 缓存，避免高频 stat/I/O）。"""
    target = (path or get_policy_path()).resolve()
    now = time.monotonic()

    with _POLICY_CACHE_LOCK:
        cached = _POLICY_CACHE.get(target)
        if cached is not None and (now - cached[0]) < _POLICY_CACHE_TTL_SEC:
            return _clone_policy(cached[2])

    try:
        st = target.stat()
        sig = (True, int(st.st_mtime_ns), int(st.st_size))
    except FileNotFoundError:
        sig = (False, 0, 0)
    except OSError:
        sig = (False, -1, -1)

    with _POLICY_CACHE_LOCK:
        cached = _POLICY_CACHE.get(target)
        if cached is not None and cached[1] == sig and sig[1] >= 0:
            _POLICY_CACHE[target] = (now, sig, cached[2])
            return _clone_policy(cached[2])

    if not sig[0]:
        cfg = PolicyConfig().normalized()
    else:
        try:
            with _POLICY_WRITE_LOCK:
                raw = json.loads(target.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                cfg = PolicyConfig().normalized()
            else:
                cfg = PolicyConfig.from_dict(raw)
        except Exception:
            cfg = PolicyConfig().normalized()

    if sig[1] >= 0:
        with _POLICY_CACHE_LOCK:
            _POLICY_CACHE[target] = (now, sig, _clone_policy(cfg))
    return cfg


def _atomic_replace_with_retry(src: str, dst: Path, retries: int = 6) -> None:
    """Windows 下 os.replace 遇跨进程/杀软短暂占用时退避重试。"""
    for attempt in range(retries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == retries - 1:
                raise
            time.sleep(0.005 * (attempt + 1))


def save_policy_config(cfg: PolicyConfig, path: Path | None = None) -> Path:
    """将策略配置加锁并通过同目录临时文件 + fsync + os.replace 原子写入磁盘并刷新缓存。"""
    target = (path or get_policy_path()).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    cfg.normalized()
    payload = json.dumps(asdict(cfg), ensure_ascii=False, indent=2)

    with _POLICY_WRITE_LOCK:
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(target.parent),
                prefix=f"{target.stem}_",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            _atomic_replace_with_retry(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

        with _POLICY_CACHE_LOCK:
            _POLICY_CACHE.pop(target, None)
        try:
            st = target.stat()
            sig = (True, int(st.st_mtime_ns), int(st.st_size))
            with _POLICY_CACHE_LOCK:
                _POLICY_CACHE[target] = (time.monotonic(), sig, _clone_policy(cfg))
        except OSError:
            clear_policy_cache()
    return target
