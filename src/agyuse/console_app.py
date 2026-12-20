"""原生 Antigravity MCP App 侧边栏可视化控制台状态构建器与单文件 HTML 应用。"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from agyuse.config import get_audit_log_path, normalize_process_name
from agyuse.policy import redact_sensitive_text

CONSOLE_APP_URI = "ui://agyuse/console.html"
CONSOLE_MIME_TYPE = "text/html;profile=mcp-app"

CONSOLE_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": CONSOLE_APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "AGYUse 控制台", "hideFloatingComposer": False},
            {"type": "global", "title": "AGYUse 控制台"},
        ]
    },
}

_TAIL_READ_MAX_BYTES = 256 * 1024
_MAX_WINDOWS_COUNT = 50


def _safe_int(value: Any, default: int = 0) -> int:
    """安全将值转换为整数。"""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    """安全将值转换为浮点数。"""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _read_tail_audit_entries(
    audit_log_path: Path | None,
    max_audit_entries: int = 25,
) -> list[dict[str, Any]]:
    """安全读取 JSONL 审计日志末尾记录（倒序最新在前，自动跳过损坏行并执行二次脱敏）。"""
    try:
        limit = max(0, min(100, int(max_audit_entries)))
    except (TypeError, ValueError):
        limit = 25
    if limit == 0:
        return []

    target = Path(audit_log_path) if audit_log_path is not None else get_audit_log_path()
    try:
        if not target.exists() or not target.is_file():
            return []
        file_size = target.stat().st_size
        if file_size <= 0:
            return []
        with target.open("rb") as fh:
            truncated_head = False
            if file_size > _TAIL_READ_MAX_BYTES:
                fh.seek(file_size - _TAIL_READ_MAX_BYTES)
                truncated_head = True
            raw_bytes = fh.read()
    except OSError:
        return []

    text = raw_bytes.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if truncated_head and lines:
        # 跳过从文件中间截断的首行残片
        lines = lines[1:]

    entries: list[dict[str, Any]] = []
    for raw_line in reversed(lines):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue

        entries.append(
            {
                "ts": str(obj.get("ts", ""))[:48],
                "tool": str(obj.get("tool", ""))[:48],
                "action": str(obj.get("action", ""))[:48],
                "process": normalize_process_name(str(obj.get("process", "")))[:64],
                "hwnd": _safe_int(obj.get("hwnd", 0)),
                "title": redact_sensitive_text(str(obj.get("title", "")))[:80],
                "allowed": bool(obj.get("allowed", False)),
                "tier": str(obj.get("tier", ""))[:48],
                "detail": redact_sensitive_text(str(obj.get("detail", "")))[:120],
            }
        )
        if len(entries) >= limit:
            break

    return entries


def _sanitize_windows(windows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """精简并脱敏可见窗口列表，控制负载体积远低于 1 MiB 限制。"""
    cleaned: list[dict[str, Any]] = []
    for item in windows[:_MAX_WINDOWS_COUNT]:
        if not isinstance(item, dict):
            continue
        cleaned.append(
            {
                "hwnd": _safe_int(item.get("hwnd", 0)),
                "pid": _safe_int(item.get("pid", 0)),
                "process": normalize_process_name(str(item.get("process", "")))[:64],
                "title": redact_sensitive_text(str(item.get("title", "")))[:120],
                "is_foreground": bool(item.get("is_foreground", False)),
                "is_minimized": bool(item.get("is_minimized", False)),
                "is_elevated": bool(item.get("is_elevated", False)),
                "policy_tier": str(item.get("policy_tier", "unknown"))[:32],
            }
        )
    return cleaned


def _sanitize_policy(policy_data: dict[str, Any]) -> dict[str, Any]:
    """提取控制台展示所需的精简策略配置字典。"""
    raw = policy_data if isinstance(policy_data, dict) else {}
    allowlist_raw = raw.get("allowlist", [])
    confirm_req_raw = raw.get("confirm_required", [])
    host_proc_raw = raw.get("host_processes", [])

    allowlist = [
        normalize_process_name(str(p))
        for p in (allowlist_raw if isinstance(allowlist_raw, list) else [])
        if normalize_process_name(str(p))
    ][:200]
    confirm_required = [
        normalize_process_name(str(p))
        for p in (confirm_req_raw if isinstance(confirm_req_raw, list) else [])
        if normalize_process_name(str(p))
    ][:200]
    host_processes = [
        normalize_process_name(str(p))
        for p in (host_proc_raw if isinstance(host_proc_raw, list) else [])
        if normalize_process_name(str(p))
    ][:50]

    confirm_mode = raw.get("confirm_mode", "balanced")
    if confirm_mode not in ("balanced", "strict"):
        confirm_mode = "balanced"

    speed_profile = str(raw.get("speed_profile", "balanced") or "balanced").strip().lower()
    if speed_profile not in ("deliberate", "balanced", "fast"):
        speed_profile = "balanced"

    result = {
        "platform": str(raw.get("platform", ""))[:32],
        "allowlist": allowlist,
        "confirm_required": confirm_required,
        "host_processes": host_processes,
        "protect_host_app": bool(raw.get("protect_host_app", True)),
        "auto_approve_confirm_tier": bool(raw.get("auto_approve_confirm_tier", False)),
        "confirm_mode": confirm_mode,
        "speed_profile": speed_profile,
        "visual_indicator": bool(raw.get("visual_indicator", True)),
        "ambient_hud": bool(raw.get("ambient_hud", True)),
        "pip_preview": bool(raw.get("pip_preview", True)),
        "auto_focus_target": bool(raw.get("auto_focus_target", True)),
        "failsafe_hotkey": str(raw.get("failsafe_hotkey", "esc"))[:32],
        "failsafe_corner": bool(raw.get("failsafe_corner", True)),
        "human_yield_enabled": bool(raw.get("human_yield_enabled", True)),
        "human_keyboard_yield_enabled": bool(raw.get("human_keyboard_yield_enabled", True)),
        "human_yield_threshold_px": _safe_int(raw.get("human_yield_threshold_px", 32), 32),
        "human_yield_grace_ms": _safe_int(raw.get("human_yield_grace_ms", 280), 280),
        "failsafe_esc_mode": str(raw.get("failsafe_esc_mode", "double_lock"))[:32],
    }
    macos_perms = raw.get("macos_permissions")
    if isinstance(macos_perms, dict):
        result["macos_permissions"] = {
            str(k)[:32]: bool(v) for k, v in macos_perms.items()
        }
    return result


def _sanitize_failsafe(failsafe_status: dict[str, Any]) -> dict[str, Any]:
    """清洗 Failsafe 与人机共驾让权状态。"""
    raw = failsafe_status if isinstance(failsafe_status, dict) else {}
    return {
        "tripped": bool(raw.get("tripped", False)),
        "reason": redact_sensitive_text(str(raw.get("reason", "")))[:120],
        "tripped_at": str(raw.get("tripped_at", ""))[:48],
        "soft_interrupted": bool(raw.get("soft_interrupted", False)),
        "human_yield_active": bool(raw.get("human_yield_active", False)),
        "human_yield_reason": redact_sensitive_text(str(raw.get("human_yield_reason", "")))[:120],
    }


def _sanitize_pin(pin_status: dict[str, Any]) -> dict[str, Any]:
    """清洗 @App 会话靶向围栏状态。"""
    raw = pin_status if isinstance(pin_status, dict) else {}
    return {
        "pinned": bool(raw.get("pinned", False)),
        "target_hwnd": _safe_int(raw.get("target_hwnd", 0)),
        "target_pid": _safe_int(raw.get("target_pid", 0)),
        "target_process": normalize_process_name(str(raw.get("target_process", "")))[:64],
        "target_title": redact_sensitive_text(str(raw.get("target_title", "")))[:120],
        "pinned_at": str(raw.get("pinned_at", ""))[:48],
        "summary": redact_sensitive_text(str(raw.get("summary", "")))[:140],
    }


def _sanitize_telemetry(telemetry_data: Any) -> dict[str, Any]:
    """清洗感知/执行耗时与热缓存命中率遥测摘要。"""
    raw = telemetry_data if isinstance(telemetry_data, dict) else {}
    hc_raw = raw.get("hot_cache") if isinstance(raw.get("hot_cache"), dict) else {}
    return {
        "observe_count": max(0, _safe_int(raw.get("observe_count", 0))),
        "last_observe_ms": round(max(0.0, _safe_float(raw.get("last_observe_ms", 0.0))), 3),
        "avg_observe_ms": round(max(0.0, _safe_float(raw.get("avg_observe_ms", 0.0))), 3),
        "act_count": max(0, _safe_int(raw.get("act_count", 0))),
        "last_act_ms": round(max(0.0, _safe_float(raw.get("last_act_ms", 0.0))), 3),
        "avg_act_ms": round(max(0.0, _safe_float(raw.get("avg_act_ms", 0.0))), 3),
        "peak_actions_per_min": round(
            max(0.0, _safe_float(raw.get("peak_actions_per_min", 0.0))), 1
        ),
        "hot_cache": {
            "hits": max(0, _safe_int(hc_raw.get("hits", 0))),
            "misses": max(0, _safe_int(hc_raw.get("misses", 0))),
            "invalidations": max(0, _safe_int(hc_raw.get("invalidations", 0))),
            "hit_rate": round(max(0.0, min(1.0, _safe_float(hc_raw.get("hit_rate", 0.0)))), 4),
            "entries": max(0, _safe_int(hc_raw.get("entries", 0))),
        },
    }


def build_console_state(
    *,
    policy_data: dict[str, Any],
    failsafe_status: dict[str, Any],
    pin_status: dict[str, Any],
    windows: list[dict[str, Any]],
    audit_log_path: Path | None = None,
    max_audit_entries: int = 25,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装供 MCP App 控制台渲染的结构化状态载荷（严格控制体积并二次脱敏）。"""
    audit_entries = _read_tail_audit_entries(
        audit_log_path=audit_log_path,
        max_audit_entries=max_audit_entries,
    )
    clean_windows = _sanitize_windows(windows if isinstance(windows, list) else [])
    return {
        "version": "0.8.1",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "policy": _sanitize_policy(policy_data),
        "failsafe": _sanitize_failsafe(failsafe_status),
        "pin": _sanitize_pin(pin_status),
        "windows": clean_windows,
        "audit_entries": audit_entries,
        "audit_count": len(audit_entries),
        "telemetry": _sanitize_telemetry(telemetry),
    }


_CONSOLE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>AGYUse 控制台</title>
<style>
  :root {
    --color-background-primary: #0b0e14;
    --color-background-secondary: #131822;
    --color-background-tertiary: #1b2230;
    --color-background-success: rgba(16, 185, 129, 0.14);
    --color-background-warning: rgba(245, 158, 11, 0.15);
    --color-background-danger: rgba(239, 68, 68, 0.16);
    --color-background-info: rgba(56, 189, 248, 0.14);
    --color-text-primary: #e6edf7;
    --color-text-secondary: #9aa7bd;
    --color-text-tertiary: #6d7b93;
    --color-text-success: #34d399;
    --color-text-warning: #fbbf24;
    --color-text-danger: #f87171;
    --color-text-info: #38bdf8;
    --color-border-primary: #273145;
    --color-border-secondary: #1e2636;
    --color-border-success: rgba(52, 211, 153, 0.38);
    --color-border-warning: rgba(251, 191, 36, 0.4);
    --color-border-danger: rgba(248, 113, 113, 0.45);
    --color-ring-primary: #38bdf8;
    --font-sans: system-ui, -apple-system, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif;
    --aurora-accent: #38bdf8;
    --aurora-glow: linear-gradient(135deg, rgba(56, 189, 248, 0.16), rgba(16, 185, 129, 0.12));
  }

  @media (prefers-color-scheme: light) {
    :root:not([data-theme="dark"]) {
      --color-background-primary: #f6f8fc;
      --color-background-secondary: #ffffff;
      --color-background-tertiary: #edf1f7;
      --color-background-success: rgba(16, 185, 129, 0.12);
      --color-background-warning: rgba(217, 119, 6, 0.12);
      --color-background-danger: rgba(220, 38, 38, 0.12);
      --color-background-info: rgba(2, 132, 199, 0.12);
      --color-text-primary: #111827;
      --color-text-secondary: #4b5563;
      --color-text-tertiary: #6b7280;
      --color-text-success: #047857;
      --color-text-warning: #b45309;
      --color-text-danger: #b91c1c;
      --color-text-info: #0369a1;
      --color-border-primary: #d1d9e6;
      --color-border-secondary: #e5eaf2;
      --color-border-success: rgba(4, 120, 87, 0.35);
      --color-border-warning: rgba(180, 83, 9, 0.35);
      --color-border-danger: rgba(185, 28, 28, 0.4);
      --color-ring-primary: #0284c7;
      --aurora-accent: #0284c7;
    }
  }

  :root[data-theme="light"] {
    --color-background-primary: #f6f8fc;
    --color-background-secondary: #ffffff;
    --color-background-tertiary: #edf1f7;
    --color-background-success: rgba(16, 185, 129, 0.12);
    --color-background-warning: rgba(217, 119, 6, 0.12);
    --color-background-danger: rgba(220, 38, 38, 0.12);
    --color-background-info: rgba(2, 132, 199, 0.12);
    --color-text-primary: #111827;
    --color-text-secondary: #4b5563;
    --color-text-tertiary: #6b7280;
    --color-text-success: #047857;
    --color-text-warning: #b45309;
    --color-text-danger: #b91c1c;
    --color-text-info: #0369a1;
    --color-border-primary: #d1d9e6;
    --color-border-secondary: #e5eaf2;
    --color-border-success: rgba(4, 120, 87, 0.35);
    --color-border-warning: rgba(180, 83, 9, 0.35);
    --color-border-danger: rgba(185, 28, 28, 0.4);
    --color-ring-primary: #0284c7;
    --aurora-accent: #0284c7;
  }

  * {
    box-sizing: border-box;
  }

  body {
    margin: 0;
    padding: 12px;
    background: var(--color-background-primary);
    color: var(--color-text-primary);
    font-family: var(--font-sans);
    font-size: 13px;
    line-height: 1.45;
  }

  .shell {
    max-width: 960px;
    margin: 0 auto;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }

  .banner {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 12px 14px;
    border-radius: 12px;
    border: 1px solid var(--color-border-primary);
    background: var(--color-background-secondary);
    background-image: var(--aurora-glow);
  }

  .banner.tripped {
    border-color: var(--color-border-danger);
    background: var(--color-background-danger);
  }

  .banner-left {
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 220px;
    flex: 1;
  }

  .status-dot {
    width: 10px;
    height: 10px;
    border-radius: 999px;
    flex-shrink: 0;
    background: var(--color-text-success);
    box-shadow: 0 0 0 4px var(--color-background-success);
  }

  .status-dot.tripped {
    background: var(--color-text-danger);
    box-shadow: 0 0 0 4px var(--color-background-danger);
  }

  .banner-title {
    font-weight: 700;
    font-size: 14px;
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }

  .banner-sub {
    color: var(--color-text-secondary);
    font-size: 12px;
    margin-top: 2px;
  }

  .actions-row {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }

  .card {
    border-radius: 12px;
    border: 1px solid var(--color-border-primary);
    background: var(--color-background-secondary);
    padding: 12px 14px;
    display: flex;
    flex-direction: column;
    gap: 10px;
  }

  .card-header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    flex-wrap: wrap;
  }

  .card-title {
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.01em;
    display: flex;
    align-items: center;
    gap: 6px;
  }

  .badge {
    display: inline-flex;
    align-items: center;
    gap: 4px;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    border: 1px solid var(--color-border-primary);
    background: var(--color-background-tertiary);
    color: var(--color-text-secondary);
    white-space: nowrap;
  }

  .badge.ok {
    background: var(--color-background-success);
    border-color: var(--color-border-success);
    color: var(--color-text-success);
  }

  .badge.warn {
    background: var(--color-background-warning);
    border-color: var(--color-border-warning);
    color: var(--color-text-warning);
  }

  .badge.danger {
    background: var(--color-background-danger);
    border-color: var(--color-border-danger);
    color: var(--color-text-danger);
  }

  .badge.info {
    background: var(--color-background-info);
    border-color: var(--color-ring-primary);
    color: var(--color-text-info);
  }

  button {
    appearance: none;
    border: 1px solid var(--color-border-primary);
    background: var(--color-background-tertiary);
    color: var(--color-text-primary);
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 600;
    font-family: inherit;
    cursor: pointer;
    transition: border-color 0.15s ease, opacity 0.15s ease, transform 0.1s ease;
    display: inline-flex;
    align-items: center;
    gap: 4px;
  }

  button:hover:not(:disabled) {
    border-color: var(--color-ring-primary);
  }

  button:active:not(:disabled) {
    transform: translateY(1px);
  }

  button:disabled {
    opacity: 0.5;
    cursor: not-allowed;
  }

  button.primary {
    background: var(--color-background-info);
    border-color: var(--color-ring-primary);
    color: var(--color-text-info);
  }

  button.danger {
    background: var(--color-background-danger);
    border-color: var(--color-border-danger);
    color: var(--color-text-danger);
  }

  .pin-box {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    flex-wrap: wrap;
    padding: 9px 11px;
    border-radius: 9px;
    border: 1px dashed var(--color-border-primary);
    background: var(--color-background-tertiary);
  }

  .pin-box.active {
    border-style: solid;
    border-color: var(--color-ring-primary);
    background: var(--color-background-info);
  }

  .list {
    display: flex;
    flex-direction: column;
    gap: 6px;
  }

  .win-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border-secondary);
    background: var(--color-background-tertiary);
    flex-wrap: wrap;
  }

  .win-main {
    min-width: 180px;
    flex: 1;
  }

  .win-title {
    font-weight: 600;
    word-break: break-word;
  }

  .win-meta {
    font-size: 11px;
    color: var(--color-text-secondary);
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    margin-top: 2px;
  }

  .toggles-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(185px, 1fr));
    gap: 8px;
  }

  .toggle-item {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 8px 10px;
    border-radius: 8px;
    border: 1px solid var(--color-border-secondary);
    background: var(--color-background-tertiary);
  }

  .toggle-label {
    font-size: 12px;
    font-weight: 600;
  }

  .toggle-desc {
    font-size: 11px;
    color: var(--color-text-tertiary);
  }

  .segmented {
    display: inline-flex;
    border: 1px solid var(--color-border-primary);
    border-radius: 8px;
    overflow: hidden;
    background: var(--color-background-primary);
  }

  .segmented button {
    border: none;
    border-radius: 0;
    background: transparent;
    padding: 4px 8px;
    font-size: 11px;
  }

  .segmented button.active {
    background: var(--color-background-info);
    color: var(--color-text-info);
  }

  .audit-list {
    display: flex;
    flex-direction: column;
    gap: 6px;
    max-height: 300px;
    overflow-y: auto;
  }

  .audit-row {
    display: grid;
    grid-template-columns: auto 1fr auto;
    gap: 8px;
    align-items: start;
    padding: 7px 9px;
    border-radius: 8px;
    border: 1px solid var(--color-border-secondary);
    background: var(--color-background-tertiary);
    font-size: 12px;
  }

  .audit-time {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11px;
    color: var(--color-text-tertiary);
    white-space: nowrap;
  }

  .audit-detail {
    color: var(--color-text-secondary);
    font-size: 11px;
    margin-top: 2px;
    word-break: break-word;
  }

  .empty-hint {
    color: var(--color-text-tertiary);
    font-size: 12px;
    padding: 10px;
    text-align: center;
    border-radius: 8px;
    border: 1px dashed var(--color-border-secondary);
  }

  .toast {
    font-size: 11px;
    color: var(--color-text-secondary);
    min-height: 16px;
  }

  .chips-wrap {
    display: flex;
    flex-wrap: wrap;
    gap: 6px;
    align-items: center;
  }

  .chip {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    border: 1px solid var(--color-border-primary);
    background: var(--color-background-tertiary);
    color: var(--color-text-primary);
  }

  .chip-remove {
    border: none;
    background: transparent;
    color: var(--color-text-tertiary);
    padding: 0 2px;
    border-radius: 999px;
    font-size: 13px;
    line-height: 1;
    cursor: pointer;
  }

  .chip-remove:hover:not(:disabled) {
    color: var(--color-text-danger);
    border-color: transparent;
  }
</style>
</head>
<body>
  <div class="shell">
    <div id="statusBanner" class="banner">
      <div class="banner-left">
        <span id="statusDot" class="status-dot"></span>
        <div>
          <div class="banner-title">
            <span>AGYUse 安全与工作台控制中心</span>
            <span id="failsafeBadge" class="badge ok">护栏正常</span>
            <span id="yieldBadge" class="badge">人机共驾待命</span>
            <span id="speedProfileBadge" class="badge info">节奏: balanced</span>
          </div>
          <div id="bannerSub" class="banner-sub">正在等待宿主握手与初始状态...</div>
        </div>
      </div>
      <div class="actions-row">
        <button id="btnResetFailsafe" class="danger" type="button" style="display:none;">🔓 一键解除急停</button>
        <button id="btnReleaseHud" type="button">✨ 释放极光 HUD</button>
        <button id="btnRefresh" class="primary" type="button">↻ 刷新状态</button>
      </div>
    </div>

    <div id="macosPermBanner" class="banner tripped" style="display:none;">
      <div class="banner-left">
        <span class="status-dot tripped"></span>
        <div>
          <div class="banner-title">
            <span>⚠️ macOS 系统权限缺失</span>
            <span class="badge danger">需授权</span>
          </div>
          <div id="macosPermDesc" class="banner-sub">请前往系统设置 -> 隐私与安全性开启所需权限。</div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">📌 @App 会话靶向围栏</div>
        <div id="pinHeaderBadge" class="badge">未锁定</div>
      </div>
      <div id="pinBox" class="pin-box">
        <div>
          <div id="pinSummary" style="font-weight:600;">当前未启用靶向围栏，按白名单策略放行</div>
          <div id="pinMeta" class="banner-sub">点击下方任意窗口的「锁定此窗口」，即可将该会话物理锁死在目标应用内。</div>
        </div>
        <button id="btnUnpin" class="danger" type="button" style="display:none;">解除围栏</button>
      </div>
      <div id="windowsList" class="list">
        <div class="empty-hint">暂无可见桌面窗口数据</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">🎛️ 核心体验与护栏快捷开关</div>
        <span id="toastText" class="toast"></span>
      </div>
      <div class="toggles-grid">
        <div class="toggle-item">
          <div>
            <div class="toggle-label">极光氛围 HUD</div>
            <div class="toggle-desc">环境呼吸边框与状态浮层</div>
          </div>
          <button id="tglAmbientHud" type="button">开启</button>
        </div>
        <div class="toggle-item">
          <div>
            <div class="toggle-label">虚拟极光光标</div>
            <div class="toggle-desc">平滑移动轨迹与操作反馈</div>
          </div>
          <button id="tglVisualIndicator" type="button">开启</button>
        </div>
        <div class="toggle-item">
          <div>
            <div class="toggle-label">画中画后台小窗</div>
            <div class="toggle-desc">后台窗口操控实时缩略预览</div>
          </div>
          <button id="tglPipPreview" type="button">开启</button>
        </div>
        <div class="toggle-item">
          <div>
            <div class="toggle-label">宿主保护</div>
            <div class="toggle-desc">防止误触 Antigravity 宿主窗口</div>
          </div>
          <button id="tglProtectHost" type="button">开启</button>
        </div>
        <div class="toggle-item">
          <div>
            <div class="toggle-label">确认模式</div>
            <div class="toggle-desc">balanced / strict</div>
          </div>
          <div class="segmented">
            <button id="modeBalanced" type="button">balanced</button>
            <button id="modeStrict" type="button">strict</button>
          </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">✅ 进程白名单管理</div>
        <span id="allowlistCountBadge" class="badge">0 个</span>
      </div>
      <div id="allowlistChips" class="chips-wrap">
        <div class="empty-hint">白名单暂无进程</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">⚡ 感知与执行性能遥测</div>
        <span id="telemetrySpeedBadge" class="badge info">speed_profile: balanced</span>
      </div>
      <div id="telemetrySummary" class="win-meta">
        <span>观测均耗时: 0.0 ms (0 次)</span>
        <span>·</span>
        <span>热缓存命中率: 0.0%</span>
        <span>·</span>
        <span>动作均耗时: 0.0 ms (0 次)</span>
        <span>·</span>
        <span>峰值吞吐: 0.0 actions/min</span>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <div class="card-title">📜 实时脱敏审计轨迹流</div>
        <span id="auditCountBadge" class="badge">0 条</span>
      </div>
      <div id="auditList" class="audit-list">
        <div class="empty-hint">暂无桌面动作审计记录</div>
      </div>
    </div>
  </div>

<script>
(function () {
  "use strict";

  var nextId = 2;
  var pendingCalls = {};
  var state = {
    policy: {
      platform: "",
      macos_permissions: null,
      allowlist: [],
      confirm_required: [],
      host_processes: [],
      protect_host_app: true,
      confirm_mode: "balanced",
      speed_profile: "balanced",
      visual_indicator: true,
      ambient_hud: true,
      pip_preview: true,
      human_yield_enabled: true,
      human_keyboard_yield_enabled: true
    },
    telemetry: {
      observe_count: 0,
      last_observe_ms: 0,
      avg_observe_ms: 0,
      act_count: 0,
      last_act_ms: 0,
      avg_act_ms: 0,
      peak_actions_per_min: 0,
      hot_cache: { hits: 0, misses: 0, invalidations: 0, hit_rate: 0, entries: 0 }
    },
    failsafe: {
      tripped: false,
      reason: "",
      soft_interrupted: false,
      human_yield_active: false,
      human_yield_reason: ""
    },
    pin: {
      pinned: false,
      target_hwnd: 0,
      target_pid: 0,
      target_process: "",
      target_title: "",
      summary: "未锁定"
    },
    windows: [],
    audit_entries: []
  };

  function el(id) {
    return document.getElementById(id);
  }

  function setToast(msg) {
    var node = el("toastText");
    if (node) node.textContent = msg || "";
  }

  function applyHostContext(ctx) {
    if (!ctx || typeof ctx !== "object") return;
    if (ctx.theme === "light" || ctx.theme === "dark") {
      document.documentElement.setAttribute("data-theme", ctx.theme);
    }
    var vars = ctx.styles && ctx.styles.variables;
    if (vars && typeof vars === "object") {
      Object.keys(vars).forEach(function (k) {
        if (k.indexOf("--") === 0 && typeof vars[k] === "string") {
          document.documentElement.style.setProperty(k, vars[k]);
        }
      });
    }
  }

  function postJsonRpc(payload) {
    if (window.parent && window.parent !== window) {
      window.parent.postMessage(payload, "*");
    }
  }

  function parseToolPayload(result) {
    if (!result || typeof result !== "object") return null;
    var sc = result.structuredContent;
    if (sc && typeof sc === "object") {
      var hasDirectState = (
        Object.prototype.hasOwnProperty.call(sc, "ok") ||
        Object.prototype.hasOwnProperty.call(sc, "policy") ||
        Object.prototype.hasOwnProperty.call(sc, "pin") ||
        Object.prototype.hasOwnProperty.call(sc, "windows") ||
        Object.prototype.hasOwnProperty.call(sc, "audit_entries")
      );
      if (hasDirectState) {
        return sc;
      }
      // 兼容 mcp 2.x 对返回 str 的工具自动封装 structuredContent = { result: "<json>" }
      if (typeof sc.result === "string") {
        try {
          var unwrapped = JSON.parse(sc.result);
          if (unwrapped && typeof unwrapped === "object") return unwrapped;
        } catch (_unwrapErr) {
          // 回退至 content[0].text 解析
        }
      } else {
        return sc;
      }
    }
    if (Array.isArray(result.content) && result.content.length > 0) {
      var first = result.content[0];
      if (first && typeof first.text === "string") {
        try {
          var parsed = JSON.parse(first.text);
          if (parsed && typeof parsed === "object") return parsed;
        } catch (_err) {
          return null;
        }
      }
    }
    return null;
  }

  function mergeConsolePayload(payload) {
    if (!payload || typeof payload !== "object") return;
    if (payload.policy && typeof payload.policy === "object") {
      state.policy = Object.assign({}, state.policy, payload.policy);
    } else {
      var directPolicyKeys = [
        "platform", "macos_permissions", "allowlist", "confirm_required", "host_processes",
        "protect_host_app", "confirm_mode", "speed_profile", "visual_indicator", "ambient_hud",
        "pip_preview", "human_yield_enabled", "human_keyboard_yield_enabled"
      ];
      directPolicyKeys.forEach(function (k) {
        if (Object.prototype.hasOwnProperty.call(payload, k)) {
          state.policy[k] = payload[k];
        }
      });
    }
    if (payload.telemetry && typeof payload.telemetry === "object") {
      state.telemetry = Object.assign({}, state.telemetry, payload.telemetry);
    }
    if (payload.failsafe && typeof payload.failsafe === "object") {
      state.failsafe = Object.assign({}, state.failsafe, payload.failsafe);
    }
    if (payload.pin && typeof payload.pin === "object") {
      state.pin = Object.assign({}, state.pin, payload.pin);
    }
    if (Array.isArray(payload.windows)) {
      state.windows = payload.windows;
    }
    if (Array.isArray(payload.audit_entries)) {
      state.audit_entries = payload.audit_entries;
    }
    render();
  }

  function callServerTool(name, args) {
    var id = nextId++;
    var req = {
      jsonrpc: "2.0",
      id: id,
      method: "tools/call",
      params: {
        name: name,
        arguments: args || {}
      }
    };
    return new Promise(function (resolve, reject) {
      var timer = setTimeout(function () {
        if (pendingCalls[id]) {
          delete pendingCalls[id];
          reject(new Error("tools/call timeout"));
        }
      }, 15000);
      pendingCalls[id] = {
        resolve: function (res) {
          clearTimeout(timer);
          resolve(res);
        },
        reject: function (err) {
          clearTimeout(timer);
          reject(err);
        }
      };
      postJsonRpc(req);
    }).then(function (res) {
      var payload = parseToolPayload(res);
      if (payload) {
        mergeConsolePayload(payload);
        if (payload.ok === false && payload.error) {
          setToast("操作失败: " + String(payload.error));
        }
      }
      var isGet = name === "computer_policy" && (!args || !args.op || args.op === "get");
      var hasFullState = Boolean(payload && payload.policy && Array.isArray(payload.windows));
      if (name === "computer_policy" && !isGet && (!payload || payload.ok !== false) && !hasFullState) {
        return callServerTool("computer_policy", { op: "get" }).catch(function () {
          return res;
        });
      }
      return res;
    }).catch(function (err) {
      setToast("调用失败: " + (err && err.message ? err.message : String(err)));
      throw err;
    });
  }

  function formatTime(isoStr) {
    if (!isoStr) return "--:--:--";
    var tIdx = isoStr.indexOf("T");
    if (tIdx >= 0) {
      return isoStr.slice(tIdx + 1, tIdx + 9);
    }
    return isoStr.slice(0, 8);
  }

  function renderBanner() {
    var fs = state.failsafe || {};
    var p = state.policy || {};
    var tripped = Boolean(fs.tripped);

    var banner = el("statusBanner");
    var dot = el("statusDot");
    var fsBadge = el("failsafeBadge");
    var yieldBadge = el("yieldBadge");
    var sub = el("bannerSub");
    var resetBtn = el("btnResetFailsafe");

    banner.className = tripped ? "banner tripped" : "banner";
    dot.className = tripped ? "status-dot tripped" : "status-dot";

    if (tripped) {
      fsBadge.className = "badge danger";
      fsBadge.textContent = "已急停锁定";
      sub.textContent = "原因: " + (fs.reason || "Failsafe 急停触发，已冻结所有桌面写入");
      resetBtn.style.display = "inline-flex";
    } else {
      fsBadge.className = "badge ok";
      fsBadge.textContent = "护栏正常";
      sub.textContent = "四层安全护栏在线 · 点击任意操作可实时同步策略与围栏";
      resetBtn.style.display = "none";
    }

    if (fs.human_yield_active) {
      yieldBadge.className = "badge warn";
      yieldBadge.textContent = "人机共驾: 人工接管让权中";
    } else if (p.human_yield_enabled !== false) {
      yieldBadge.className = "badge ok";
      yieldBadge.textContent = "人机共驾: 已启用";
    } else {
      yieldBadge.className = "badge";
      yieldBadge.textContent = "人机共驾: 已关闭";
    }

    var spBadge = el("speedProfileBadge");
    if (spBadge) {
      var spVal = String(p.speed_profile || "balanced");
      spBadge.textContent = "节奏: " + spVal;
    }
  }

  function renderTelemetry() {
    var p = state.policy || {};
    var t = state.telemetry || {};
    var hc = (t.hot_cache && typeof t.hot_cache === "object") ? t.hot_cache : {};
    var spVal = String(p.speed_profile || "balanced");
    var tBadge = el("telemetrySpeedBadge");
    if (tBadge) tBadge.textContent = "speed_profile: " + spVal;
    var box = el("telemetrySummary");
    if (!box) return;
    var avgObs = Number(t.avg_observe_ms || 0).toFixed(1);
    var obsCnt = Number(t.observe_count || 0);
    var hitPct = (Number(hc.hit_rate || 0) * 100).toFixed(1);
    var avgAct = Number(t.avg_act_ms || 0).toFixed(1);
    var actCnt = Number(t.act_count || 0);
    var peakApm = Number(t.peak_actions_per_min || 0).toFixed(1);
    box.textContent =
      "观测均耗时: " + avgObs + " ms (" + obsCnt + " 次) · " +
      "热缓存命中率: " + hitPct + "% · " +
      "动作均耗时: " + avgAct + " ms (" + actCnt + " 次) · " +
      "峰值吞吐: " + peakApm + " actions/min";
  }

  function renderPinAndWindows() {
    var pin = state.pin || {};
    var p = state.policy || {};
    var allowSet = {};
    (p.allowlist || []).forEach(function (name) {
      allowSet[String(name).toLowerCase()] = true;
    });

    var pinBox = el("pinBox");
    var headerBadge = el("pinHeaderBadge");
    var pinSummary = el("pinSummary");
    var pinMeta = el("pinMeta");
    var btnUnpin = el("btnUnpin");

    if (pin.pinned) {
      pinBox.className = "pin-box active";
      headerBadge.className = "badge info";
      headerBadge.textContent = "围栏已锁定";
      pinSummary.textContent = "已锁定目标: " + (pin.summary || pin.target_process || ("HWND=" + pin.target_hwnd));
      var parts = [];
      if (pin.target_process) parts.push("进程 " + pin.target_process);
      if (pin.target_hwnd > 0) parts.push("HWND=" + pin.target_hwnd);
      if (pin.target_pid > 0) parts.push("PID=" + pin.target_pid);
      if (pin.target_title) parts.push("标题约束: " + pin.target_title);
      pinMeta.textContent = parts.join(" · ") || "仅允许操作锁定窗口及同进程弹出菜单";
      btnUnpin.style.display = "inline-flex";
    } else {
      pinBox.className = "pin-box";
      headerBadge.className = "badge";
      headerBadge.textContent = "未锁定";
      pinSummary.textContent = "当前未启用靶向围栏，按白名单策略放行";
      pinMeta.textContent = "点击下方任意窗口的「锁定此窗口」，即可将该会话物理锁死在目标应用内。";
      btnUnpin.style.display = "none";
    }

    var list = el("windowsList");
    list.textContent = "";
    var wins = Array.isArray(state.windows) ? state.windows : [];
    if (wins.length === 0) {
      var empty = document.createElement("div");
      empty.className = "empty-hint";
      empty.textContent = "暂无可见桌面窗口数据，可点击右上角「刷新状态」";
      list.appendChild(empty);
      return;
    }

    wins.forEach(function (w) {
      var row = document.createElement("div");
      row.className = "win-row";

      var main = document.createElement("div");
      main.className = "win-main";

      var titleDiv = document.createElement("div");
      titleDiv.className = "win-title";
      titleDiv.textContent = w.title ? w.title : (w.process || "<无标题窗口>");
      main.appendChild(titleDiv);

      var metaDiv = document.createElement("div");
      metaDiv.className = "win-meta";

      var procSpan = document.createElement("span");
      procSpan.textContent = (w.process || "unknown") + " · HWND=" + (w.hwnd || 0) + " · PID=" + (w.pid || 0);
      metaDiv.appendChild(procSpan);

      if (w.is_foreground) {
        var fgBadge = document.createElement("span");
        fgBadge.className = "badge ok";
        fgBadge.textContent = "前台";
        metaDiv.appendChild(fgBadge);
      }
      if (w.is_elevated) {
        var elevBadge = document.createElement("span");
        elevBadge.className = "badge danger";
        elevBadge.textContent = "管理员提权";
        metaDiv.appendChild(elevBadge);
      }
      if (w.policy_tier) {
        var tierBadge = document.createElement("span");
        tierBadge.className = w.policy_tier === "allow" ? "badge ok" : (w.policy_tier === "confirm_required" ? "badge warn" : "badge");
        tierBadge.textContent = w.policy_tier;
        metaDiv.appendChild(tierBadge);
      }

      main.appendChild(metaDiv);
      row.appendChild(main);

      var btns = document.createElement("div");
      btns.className = "actions-row";

      var pinBtn = document.createElement("button");
      pinBtn.className = "primary";
      pinBtn.type = "button";
      var isThisPinned = Boolean(pin.pinned && ((pin.target_hwnd > 0 && pin.target_hwnd === w.hwnd) || (pin.target_hwnd === 0 && pin.target_process && pin.target_process === String(w.process || "").toLowerCase())));
      pinBtn.textContent = isThisPinned ? "📌 已锁定" : "📌 锁定此窗口";
      pinBtn.disabled = isThisPinned;
      pinBtn.addEventListener("click", function () {
        setToast("正在锁定 @App 围栏...");
        var pinArgs = {
          op: "pin_target",
          target_hwnd: w.hwnd || 0,
          process_name: w.process || ""
        };
        // 已有 hwnd 时省略前端脱敏/截断后的 title，交由服务端读取真实实时标题，避免锁定到 [REDACTED_SENSITIVE]
        var rawTitle = typeof w.title === "string" ? w.title : "";
        var titleLooksSanitized = (
          rawTitle === "[REDACTED_SENSITIVE]" ||
          (rawTitle.indexOf("...(") >= 0 && rawTitle.slice(-7) === " chars)")
        );
        if (!pinArgs.target_hwnd && rawTitle && !titleLooksSanitized) {
          pinArgs.target_title = rawTitle;
        }
        callServerTool("computer_policy", pinArgs);
      });
      btns.appendChild(pinBtn);

      var procKey = String(w.process || "").toLowerCase();
      var canAllow = procKey && !allowSet[procKey] && w.policy_tier !== "hard_block" && w.policy_tier !== "host_protected";
      if (canAllow) {
        var allowBtn = document.createElement("button");
        allowBtn.type = "button";
        allowBtn.textContent = "加入白名单";
        allowBtn.addEventListener("click", function () {
          setToast("正在将 " + procKey + " 加入白名单...");
          callServerTool("computer_policy", {
            op: "allow_process",
            process_name: procKey
          });
        });
        btns.appendChild(allowBtn);
      }

      row.appendChild(btns);
      list.appendChild(row);
    });
  }

  function setToggleButton(btn, enabled) {
    btn.textContent = enabled ? "已开启" : "已关闭";
    btn.className = enabled ? "primary" : "";
  }

  function renderToggles() {
    var p = state.policy || {};
    setToggleButton(el("tglAmbientHud"), Boolean(p.ambient_hud));
    setToggleButton(el("tglVisualIndicator"), Boolean(p.visual_indicator));
    setToggleButton(el("tglPipPreview"), Boolean(p.pip_preview));
    setToggleButton(el("tglProtectHost"), Boolean(p.protect_host_app));

    var isStrict = p.confirm_mode === "strict";
    el("modeBalanced").className = isStrict ? "" : "active";
    el("modeStrict").className = isStrict ? "active" : "";
  }

  function renderAudit() {
    var entries = Array.isArray(state.audit_entries) ? state.audit_entries : [];
    el("auditCountBadge").textContent = entries.length + " 条";
    var list = el("auditList");
    list.textContent = "";

    if (entries.length === 0) {
      var empty = document.createElement("div");
      empty.className = "empty-hint";
      empty.textContent = "暂无桌面动作审计记录";
      list.appendChild(empty);
      return;
    }

    entries.forEach(function (entry) {
      var row = document.createElement("div");
      row.className = "audit-row";

      var timeEl = document.createElement("div");
      timeEl.className = "audit-time";
      timeEl.textContent = formatTime(entry.ts);
      row.appendChild(timeEl);

      var bodyEl = document.createElement("div");
      var headEl = document.createElement("div");
      headEl.style.fontWeight = "600";
      var procLabel = entry.process ? entry.process + " · " : "";
      headEl.textContent = procLabel + (entry.tool || "action") + (entry.action ? " (" + entry.action + ")" : "");
      bodyEl.appendChild(headEl);

      var detailParts = [];
      if (entry.title) detailParts.push("窗口: " + entry.title);
      if (entry.detail) detailParts.push(entry.detail);
      if (detailParts.length > 0) {
        var detailEl = document.createElement("div");
        detailEl.className = "audit-detail";
        detailEl.textContent = detailParts.join(" · ");
        bodyEl.appendChild(detailEl);
      }
      row.appendChild(bodyEl);

      var badge = document.createElement("span");
      if (!entry.allowed) {
        badge.className = "badge danger";
        badge.textContent = "Blocked";
      } else if (entry.tier === "confirm_required") {
        badge.className = "badge warn";
        badge.textContent = "Confirm";
      } else {
        badge.className = "badge ok";
        badge.textContent = "Allowed";
      }
      row.appendChild(badge);

      list.appendChild(row);
    });
  }

  function renderMacosPermBanner() {
    var banner = el("macosPermBanner");
    var desc = el("macosPermDesc");
    if (!banner || !desc) return;
    var p = state.policy || {};
    var perms = p.macos_permissions;
    if (p.platform !== "darwin" || !perms || typeof perms !== "object") {
      banner.style.display = "none";
      return;
    }
    var labels = {
      accessibility: "辅助功能 (Accessibility)",
      screen_recording: "屏幕录制 (Screen Recording)"
    };
    var missing = [];
    Object.keys(perms).forEach(function (k) {
      if (perms[k] === false) {
        missing.push(labels[k] || k);
      }
    });
    if (missing.length === 0) {
      banner.style.display = "none";
      return;
    }
    desc.textContent = "缺失权限: " + missing.join("、") + "。请在系统设置 -> 隐私与安全性中授权后刷新状态。";
    banner.style.display = "flex";
  }

  function renderAllowlist() {
    var p = state.policy || {};
    var items = Array.isArray(p.allowlist) ? p.allowlist : [];
    var badge = el("allowlistCountBadge");
    var box = el("allowlistChips");
    if (badge) badge.textContent = items.length + " 个";
    if (!box) return;
    box.textContent = "";
    if (items.length === 0) {
      var empty = document.createElement("div");
      empty.className = "empty-hint";
      empty.textContent = "白名单暂无进程";
      box.appendChild(empty);
      return;
    }
    items.forEach(function (proc) {
      var procName = String(proc || "");
      if (!procName) return;
      var chip = document.createElement("span");
      chip.className = "chip";
      var nameSpan = document.createElement("span");
      nameSpan.textContent = procName;
      chip.appendChild(nameSpan);

      var rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "chip-remove";
      rmBtn.title = "从白名单移除 " + procName;
      rmBtn.textContent = "×";
      rmBtn.addEventListener("click", function () {
        rmBtn.disabled = true;
        setToast("正在将 " + procName + " 移出白名单...");
        callServerTool("computer_policy", {
          op: "remove_process",
          process_name: procName
        });
      });
      chip.appendChild(rmBtn);
      box.appendChild(chip);
    });
  }

  function render() {
    renderBanner();
    renderMacosPermBanner();
    renderPinAndWindows();
    renderToggles();
    renderTelemetry();
    renderAllowlist();
    renderAudit();
  }

  function bindEvents() {
    el("btnRefresh").addEventListener("click", function () {
      setToast("正在刷新状态...");
      callServerTool("computer_policy", { op: "get" }).then(function () {
        setToast("状态已同步");
      });
    });

    el("btnResetFailsafe").addEventListener("click", function () {
      setToast("正在解除急停...");
      callServerTool("computer_policy", {
        op: "reset_failsafe",
        reason: "console_app_reset"
      }).then(function () {
        setToast("急停已解除");
      });
    });

    el("btnReleaseHud").addEventListener("click", function () {
      setToast("正在释放极光 HUD...");
      callServerTool("computer_policy", { op: "release_hud" }).then(function () {
        setToast("HUD 已释放");
      });
    });

    el("btnUnpin").addEventListener("click", function () {
      setToast("正在解除 @App 围栏...");
      callServerTool("computer_policy", { op: "unpin_target" }).then(function () {
        setToast("围栏已解除");
      });
    });

    el("tglAmbientHud").addEventListener("click", function () {
      var nextVal = !Boolean(state.policy.ambient_hud);
      callServerTool("computer_policy", { op: "set_ambient_hud", enabled: nextVal });
    });

    el("tglVisualIndicator").addEventListener("click", function () {
      var nextVal = !Boolean(state.policy.visual_indicator);
      callServerTool("computer_policy", { op: "set_visual_indicator", enabled: nextVal });
    });

    el("tglPipPreview").addEventListener("click", function () {
      var nextVal = !Boolean(state.policy.pip_preview);
      callServerTool("computer_policy", { op: "set_pip_preview", enabled: nextVal });
    });

    el("tglProtectHost").addEventListener("click", function () {
      var nextVal = !Boolean(state.policy.protect_host_app);
      callServerTool("computer_policy", { op: "set_protect_host_app", enabled: nextVal });
    });

    el("modeBalanced").addEventListener("click", function () {
      callServerTool("computer_policy", { op: "set_confirm_mode", confirm_mode: "balanced" });
    });

    el("modeStrict").addEventListener("click", function () {
      callServerTool("computer_policy", { op: "set_confirm_mode", confirm_mode: "strict" });
    });
  }

  window.addEventListener("message", function (event) {
    if (window.parent && window.parent !== window && event.source !== window.parent) return;
    var msg = event.data;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

    if (msg.id !== undefined && msg.id !== null && !msg.method) {
      if (msg.id === 1) {
        if (msg.result && msg.result.hostContext) {
          applyHostContext(msg.result.hostContext);
        }
        postJsonRpc({
          jsonrpc: "2.0",
          method: "ui/notifications/initialized",
          params: {}
        });
        setToast("已连接宿主");
        return;
      }
      var pending = pendingCalls[msg.id];
      if (pending) {
        delete pendingCalls[msg.id];
        if (msg.error) {
          pending.reject(new Error(msg.error.message || "RPC error"));
        } else {
          pending.resolve(msg.result);
        }
      }
      return;
    }

    if (msg.method === "ping" && msg.id !== undefined) {
      postJsonRpc({ jsonrpc: "2.0", id: msg.id, result: {} });
      return;
    }

    if (msg.method === "ui/notifications/host-context-changed") {
      applyHostContext(msg.params);
      return;
    }

    if (msg.method === "ui/notifications/tool-input") {
      setToast("正在加载控制台数据...");
      return;
    }

    if (msg.method === "ui/notifications/tool-result") {
      var payload = parseToolPayload(msg.params);
      if (payload) {
        mergeConsolePayload(payload);
        setToast("实时状态已更新");
      }
      return;
    }

    if (msg.method === "ui/notifications/tool-cancelled") {
      setToast("工具调用已取消");
    }
  });

  bindEvents();
  render();
  postJsonRpc({
    jsonrpc: "2.0",
    id: 1,
    method: "ui/initialize",
    params: {
      protocolVersion: "2025-06-18",
      appInfo: { name: "AGYUse Console", version: "0.8.1" },
      appCapabilities: {}
    }
  });
})();
</script>
</body>
</html>
"""


def get_console_app_html() -> str:
    """返回零外部 CDN、严格符合 MCP Apps CSP 的单文件自包含控制台 HTML。"""
    return _CONSOLE_HTML
