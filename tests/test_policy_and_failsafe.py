"""安全策略分级、宿主保护开关、UAC 拦截与 Failsafe 急停闭环测试。"""

from agyuse.config import (
    PolicyConfig,
    clear_policy_cache,
    load_policy_config,
    save_policy_config,
)
from agyuse.dpi import Rect
from agyuse.failsafe import FailsafeMonitor
from agyuse.policy import PolicyEngine, WindowInfo


def _win(process: str, elevated: bool = False) -> WindowInfo:
    return WindowInfo(
        hwnd=1001,
        pid=999,
        process=process,
        title="Test Window",
        rect=Rect(0, 0, 800, 600),
        is_foreground=True,
        is_minimized=False,
        is_elevated=elevated,
    )


def test_policy_tiers_and_host_toggle(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))

    engine = PolicyEngine(config_path=cfg_path, audit_path=audit_path)

    # 白名单允许
    ok, tier, _ = engine.check_write_permission(_win("notepad.exe"), "click")
    assert ok is True and tier == "allow"

    # confirm_required 在进程内允许放行（由 PreToolUse 负责 ask）
    ok, tier, _ = engine.check_write_permission(_win("pwsh.exe"), "type")
    assert ok is True and tier == "confirm_required"

    # UAC 硬拦截
    ok, tier, _ = engine.check_write_permission(_win("consent.exe"), "click")
    assert ok is False and tier == "hard_block"

    # 宿主保护默认开启
    ok, tier, _ = engine.check_write_permission(_win("Antigravity.exe"), "click")
    assert ok is False and tier == "host_protected"

    # 关闭宿主保护后允许进入 confirm_required
    cfg = PolicyConfig(protect_host_app=False)
    save_policy_config(cfg, path=cfg_path)
    ok, tier, _ = engine.check_write_permission(_win("Antigravity.exe"), "click")
    assert ok is True and tier == "confirm_required"

    # 未列出进程默认拒绝
    ok, tier, _ = engine.check_write_permission(_win("unknown_app.exe"), "click")
    assert ok is False and tier == "unlisted"


def test_failsafe_trip_and_reset(tmp_path):
    released = {"count": 0}
    lock_path = tmp_path / "failsafe.lock"
    fs = FailsafeMonitor(
        lock_path=lock_path,
        on_trip_release_inputs=lambda: released.__setitem__("count", released["count"] + 1),
    )
    assert fs.is_tripped() is False

    fs.trip("test physical esc")
    assert fs.is_tripped() is True
    assert lock_path.exists()
    assert released["count"] == 1

    # 模拟重启后从锁文件恢复锁定状态
    fs2 = FailsafeMonitor(lock_path=lock_path)
    assert fs2.is_tripped() is True

    fs2.reset("user approved")
    assert fs2.is_tripped() is False
    assert not lock_path.exists()


def test_policy_config_cache_and_invalidation(tmp_path):
    clear_policy_cache()
    cfg_path = tmp_path / "policy.json"

    c1 = load_policy_config(cfg_path)
    c2 = load_policy_config(cfg_path)
    assert c1.protect_host_app is True
    assert c1.visual_indicator is True
    assert c1.ambient_hud is True
    assert c1.auto_focus_target is True
    # 返回副本，外部修改不污染缓存
    c1.allowlist.append("mutated.exe")
    assert "mutated.exe" not in load_policy_config(cfg_path).allowlist

    save_policy_config(PolicyConfig(protect_host_app=False), path=cfg_path)
    c3 = load_policy_config(cfg_path)
    assert c3.protect_host_app is False
    assert c2.protect_host_app is True

    save_policy_config(
        PolicyConfig(
            visual_indicator=True,
            ambient_hud=False,
            auto_focus_target=False,
            confirm_title_keywords=["Pay", "支付"],
        ),
        path=cfg_path,
    )
    c4 = load_policy_config(cfg_path)
    assert c4.visual_indicator is True
    assert c4.ambient_hud is False
    assert c4.auto_focus_target is False
    assert c4.confirm_title_keywords == ["pay", "支付"]


def test_plugin_json_valid_and_version_matches():
    import json
    import tomllib
    from pathlib import Path

    import agyuse

    repo_root = Path(__file__).resolve().parent.parent
    manifest = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8"))
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    assert manifest["name"] == "agyuse"
    assert manifest["version"] == agyuse.__version__
    assert pyproject["project"]["version"] == agyuse.__version__


def test_policy_confirm_title_hotkey_allow_validation_and_audit_rotation(monkeypatch, tmp_path):
    from agyuse import policy as policy_mod

    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    save_policy_config(
        PolicyConfig(
            confirm_mode="balanced",
            confirm_hotkeys=["ctrl+shift+q"],
            confirm_title_keywords=["支付", "checkout"],
        ),
        path=cfg_path,
    )
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    engine = PolicyEngine(config_path=cfg_path, audit_path=audit_path)

    # 1. matches_confirm_title & matches_confirm_hotkey
    assert engine.matches_confirm_title("Stripe Checkout Page") == "checkout"
    assert engine.matches_confirm_title("记事本") is None
    assert engine.matches_confirm_hotkey(["Shift", "Ctrl", "Q"]) == "ctrl+shift+q"
    assert engine.matches_confirm_hotkey(["ctrl", "c"]) is None

    # 2. validate_allow_process
    assert engine.validate_allow_process("")[0] is False
    assert engine.validate_allow_process("   ")[0] is False
    assert engine.validate_allow_process("consent.exe")[0] is False
    assert engine.validate_allow_process("antigravity.exe")[0] is False
    assert engine.validate_allow_process("wechat.exe")[0] is True

    # 3. requires_confirmation（白名单静默放行，敏感标题/热键/confirm_required 均要求确认）
    note_win = _win("notepad.exe")
    assert engine.requires_confirmation(note_win, "click")[0] is False
    assert engine.requires_confirmation(note_win, "hotkey", keys=["ctrl", "shift", "q"])[0] is True
    pay_win = WindowInfo(1002, 999, "msedge.exe", "支付宝收银台", Rect(0, 0, 800, 600), True, False, False)
    assert engine.requires_confirmation(pay_win, "click")[0] is True
    assert engine.requires_confirmation(_win("pwsh.exe"), "type")[0] is True

    # 4. write_audit_log 超过阈值自动轮转至 audit.jsonl.1
    monkeypatch.setattr(policy_mod, "_AUDIT_LOG_MAX_BYTES", 256)
    audit_path.write_text("x" * 500, encoding="utf-8")
    engine.write_audit_log("computer_act", "click", note_win, True, "allow", "ok")
    rotated = audit_path.with_name(audit_path.name + ".1")
    assert rotated.exists() and rotated.stat().st_size >= 500
    assert audit_path.exists() and audit_path.stat().st_size < 500


def test_failsafe_edge_detection_0x8001_and_virtual_screen_corner(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")

    # 1. 0x8001 短按低位（0x0001）即可触发 Esc 检测
    fake_user32 = SimpleNamespace(GetAsyncKeyState=lambda vk: 0x0001 if vk == 0x1B else 0)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr("ctypes.windll", SimpleNamespace(user32=fake_user32), raising=False)
    assert fs._is_hotkey_pressed("esc") is True

    # 2. 虚拟桌面外角检测：左侧有扩展屏 [-1920, 0, 2560, 1600] 时，主屏 (0,0) 不误触，虚拟外角 (-1920,0) 离开再进入触发
    monkeypatch.setattr("agyuse.failsafe.get_virtual_screen_rect", lambda: Rect(-1920, 0, 2560, 1600))
    pos = {"xy": (100, 100)}
    monkeypatch.setattr("agyuse.failsafe.get_cursor_pos", lambda: pos["xy"])
    assert fs._is_in_corner() is False  # arm corner
    pos["xy"] = (0, 0)
    assert fs._is_in_corner() is False  # 主屏左上角不是虚拟桌面外角，绝不误触
    pos["xy"] = (-1918, 2)
    assert fs._is_in_corner() is True


def test_requires_confirmation_enforces_strict_mode_on_allowlist(monkeypatch, tmp_path):
    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "Default"))
    engine = PolicyEngine(config_path=cfg_path, audit_path=audit_path)
    note_win = _win("notepad.exe")

    # balanced 模式下白名单静默放行
    save_policy_config(PolicyConfig(confirm_mode="balanced"), path=cfg_path)
    assert engine.requires_confirmation(note_win, "click")[0] is False

    # strict 模式下即便窗口在 allowlist 中也必须要求 safety_acknowledgement=true
    save_policy_config(PolicyConfig(confirm_mode="strict"), path=cfg_path)
    need_confirm, reason = engine.requires_confirmation(note_win, "click")
    assert need_confirm is True
    assert "strict" in reason.lower()
    assert "safety_acknowledgement=true" in reason

    # 即便 auto_approve_confirm_tier=True，strict 模式下仍要求确认（与 PreToolUse 对齐）
    save_policy_config(
        PolicyConfig(confirm_mode="strict", auto_approve_confirm_tier=True), path=cfg_path
    )
    assert engine.requires_confirmation(note_win, "click")[0] is True
    assert engine.requires_confirmation(_win("pwsh.exe"), "type")[0] is True


def test_config_data_dir_lazy_creation(monkeypatch, tmp_path):
    from agyuse import config as cfg_mod

    clear_policy_cache()
    missing_dir = tmp_path / "not_created_yet" / "agyuse_data"
    monkeypatch.setenv("PLUGIN_DATA", str(missing_dir))

    # 只读路径解析与加载默认配置不应创建空目录
    assert cfg_mod.get_data_dir() == missing_dir
    assert cfg_mod.get_policy_path() == missing_dir / "policy.json"
    assert cfg_mod.get_failsafe_lock_path() == missing_dir / "failsafe.lock"
    assert cfg_mod.get_audit_log_path() == missing_dir / "audit.jsonl"
    loaded = load_policy_config()
    assert loaded.confirm_mode == "balanced"
    assert not missing_dir.exists()

    # 显式 ensure_exists=True 或实际保存配置时才创建目录
    created = cfg_mod.get_data_dir(ensure_exists=True)
    assert created == missing_dir and missing_dir.exists()

    another_dir = tmp_path / "created_on_save"
    monkeypatch.setenv("PLUGIN_DATA", str(another_dir))
    assert not another_dir.exists()
    save_policy_config(PolicyConfig(confirm_mode="strict"))
    assert (another_dir / "policy.json").exists()


def test_macos_process_normalization_and_policy_tiers(monkeypatch, tmp_path):
    from agyuse.config import normalize_process_name

    # Windows .exe 行为保持不变
    assert normalize_process_name(r"C:\Windows\System32\notepad.exe") == "notepad.exe"
    assert normalize_process_name("Antigravity.exe") == "antigravity.exe"

    # macOS .app 与 Unix 路径归一化
    assert (
        normalize_process_name("/System/Applications/TextEdit.app/Contents/MacOS/TextEdit")
        == "textedit"
    )
    assert normalize_process_name("TextEdit.app") == "textedit"
    assert normalize_process_name("/Applications/Google Chrome.app/") == "google chrome"

    cfg_path = tmp_path / "policy.json"
    audit_path = tmp_path / "audit.jsonl"
    monkeypatch.setattr("agyuse.policy.is_default_input_desktop", lambda: (True, "macOS"))
    engine = PolicyEngine(config_path=cfg_path, audit_path=audit_path)

    # macOS 白名单 / confirm_required / 宿主 / 系统鉴权硬拦截
    ok, tier, _ = engine.check_write_permission(_win("TextEdit.app"), "click")
    assert ok is True and tier == "allow"

    ok, tier, _ = engine.check_write_permission(_win("Terminal.app"), "type")
    assert ok is True and tier == "confirm_required"

    ok, tier, _ = engine.check_write_permission(_win("Antigravity.app"), "click")
    assert ok is False and tier == "host_protected"

    for auth_proc in ("SecurityAgent", "CoreAuthA"):
        ok, tier, _ = engine.check_write_permission(_win(auth_proc), "click")
        assert ok is False and tier == "hard_block"


def test_macos_accessibility_permission_block_and_darwin_routing(monkeypatch, tmp_path):
    import sys
    from types import SimpleNamespace

    from agyuse import dpi, policy, uia

    called: list[str] = []
    fake_quartz = SimpleNamespace(
        check_macos_permissions=lambda: {"accessibility": False, "screen_recording": True},
        get_cursor_pos_macos=lambda: (called.append("cursor") or (123, 456)),
        list_top_windows_macos=lambda include_minimized=False, process_filter=None: (
            called.append("list_windows") or [_win("textedit")]
        ),
        is_hotkey_pressed_macos=lambda mode: (called.append(f"hotkey:{mode}") or True),
    )
    fake_ax = SimpleNamespace(
        capture_ax_tree=lambda **kwargs: (called.append("ax_tree") or ([], False)),
    )

    import agyuse

    monkeypatch.setitem(sys.modules, "agyuse.macos_quartz", fake_quartz)
    monkeypatch.setitem(sys.modules, "agyuse.macos_ax", fake_ax)
    monkeypatch.setattr(agyuse, "macos_quartz", fake_quartz, raising=False)
    monkeypatch.setattr(agyuse, "macos_ax", fake_ax, raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")

    # 1. Accessibility 权限缺失时拦截写入
    desk_ok, desk_msg = policy.is_default_input_desktop()
    assert desk_ok is False
    assert "Accessibility" in desk_msg

    engine = PolicyEngine(
        config_path=tmp_path / "policy.json",
        audit_path=tmp_path / "audit.jsonl",
    )
    ok, tier, reason = engine.check_write_permission(_win("textedit"), "click")
    assert ok is False and tier == "hard_block_desktop"
    assert "Accessibility" in reason

    # 2. dpi / policy / uia / failsafe 路由至 macOS 模块
    assert dpi.get_cursor_pos() == (123, 456)
    wins = policy.list_top_windows()
    assert len(wins) == 1 and wins[0].process == "textedit"
    nodes, truncated = uia.capture_uia_tree(1001, Rect(0, 0, 800, 600))
    assert nodes == [] and truncated is False

    fs = FailsafeMonitor(lock_path=tmp_path / "failsafe.lock")
    assert fs._is_hotkey_pressed("esc") is True
    assert called == ["cursor", "list_windows", "ax_tree", "hotkey:esc"]
