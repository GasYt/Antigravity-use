"""UIA 控件树密码脱敏与可写性判定测试。"""

from agyuse.dpi import Rect
from agyuse.uia import UiaNode, _extract_value_and_readonly, try_uia_set_value


class _FakeControl:
    def __init__(self, value="secret123", readonly=False):
        self._val = value
        self._ro = readonly

    def GetValuePattern(self):
        class _VP:
            def __init__(self, v, r):
                self.Value = v
                self.IsReadOnly = r

        return _VP(self._val, self._ro)


def test_password_control_redaction():
    ctrl = _FakeControl(value="MySuperSecret!@#")
    val, ro = _extract_value_and_readonly(ctrl, is_password=True)
    assert val == "[REDACTED_PASSWORD]"
    assert ro is True


def test_normal_edit_value_truncation():
    ctrl = _FakeControl(value="a" * 200, readonly=False)
    val, ro = _extract_value_and_readonly(ctrl, is_password=False)
    assert len(val) == 120
    assert val.endswith("...")
    assert ro is False


def test_try_uia_set_value_skips_password_and_readonly():
    pwd_node = UiaNode(
        ref_id="e1",
        role="Edit",
        name="Password",
        automation_id="pwd",
        bbox=[10, 10, 100, 30],
        center=[55, 20],
        physical_rect=Rect(10, 10, 100, 30),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=True,
        value="[REDACTED_PASSWORD]",
    )
    assert try_uia_set_value(0, pwd_node, "123456") is False

    ro_node = UiaNode(
        ref_id="e2",
        role="Edit",
        name="Info",
        automation_id="info",
        bbox=[10, 10, 100, 30],
        center=[55, 20],
        physical_rect=Rect(10, 10, 100, 30),
        enabled=True,
        focused=True,
        readonly=True,
        is_password=False,
        value="abc",
    )
    assert try_uia_set_value(0, ro_node, "xyz") is False


def test_uia_compact_line_and_size_reduction():
    import json

    normal = UiaNode(
        ref_id="e1",
        role="Button",
        name="保存",
        automation_id="",
        bbox=[380.2, 860.4, 460.8, 900.1],
        center=[420.5, 880.2],
        physical_rect=Rect(380, 860, 461, 900),
        enabled=True,
        focused=True,
        readonly=False,
        is_password=False,
        value="",
    )
    line = normal.to_compact_line()
    assert line == 'e1 Button "保存" [420,880] #focused'
    full_len = len(json.dumps(normal.to_dict(), ensure_ascii=False))
    assert len(line) < full_len * 0.25

    pwd_disabled = UiaNode(
        ref_id="e2",
        role="Edit",
        name="密码",
        automation_id="pwdBox",
        bbox=[10, 10, 100, 30],
        center=[55, 20],
        physical_rect=Rect(10, 10, 100, 30),
        enabled=False,
        focused=False,
        readonly=True,
        is_password=True,
        value="[REDACTED_PASSWORD]",
    )
    line2 = pwd_disabled.to_compact_line()
    assert "#disabled" in line2
    assert "#ro" in line2
    assert "#pwd" in line2
    assert "id=pwdBox" in line2
    assert 'val="[REDACTED_PASSWORD]"' in line2


def test_try_uia_set_value_root_hwnd_ownership_check(monkeypatch):
    from types import SimpleNamespace

    from agyuse import uia

    # 控件归属不同顶层窗口时拒绝写入
    ctrl = SimpleNamespace(NativeWindowHandle=222)
    monkeypatch.setattr(uia, "_user32", SimpleNamespace(GetAncestor=lambda hwnd, flag: 999))
    assert uia._control_belongs_to_hwnd(ctrl, target_hwnd=100) is False

    # 归属同一顶层窗口时通过
    monkeypatch.setattr(uia, "_user32", SimpleNamespace(GetAncestor=lambda hwnd, flag: 100))
    assert uia._control_belongs_to_hwnd(ctrl, target_hwnd=100) is True


def test_capture_uia_tree_timeout_degradation(monkeypatch):
    import concurrent.futures

    from agyuse import uia

    class _SlowFuture:
        def result(self, timeout=None):
            raise concurrent.futures.TimeoutError()

        def cancel(self):
            return True

    monkeypatch.setattr(uia._UIA_WORKER, "submit", lambda *a, **kw: _SlowFuture())
    nodes, truncated = uia.capture_uia_tree(
        target_hwnd=123,
        target_rect=Rect(0, 0, 800, 600),
        time_budget_sec=0.05,
    )
    assert nodes == []
    assert truncated is True


def test_compute_uia_diff_semantic_key_matching():
    from agyuse.observer import compute_uia_diff

    prev_list = [
        UiaNode(f"e{i}", "Button", f"Action {i}", f"btn{i}", [10 * i, 10, 10 * i + 40, 40], [10 * i + 20, 25], Rect(10 * i, 10, 10 * i + 40, 40), True, False, False, False, "")
        for i in range(1, 7)
    ]
    prev_list.append(
        UiaNode("e7", "Edit", "Title", "txtTitle", [10, 50, 200, 80], [105, 65], Rect(10, 50, 200, 80), True, False, False, False, "old")
    )
    # 插入新节点 e7 导致原 Title 输入框 ref_id 顺延为 e8 且值变化：语义键将其识别为 ~ e8（而非 - e7 + e8）
    curr_list = list(prev_list[:6]) + [
        UiaNode("e7", "Button", "NewBtn", "btnNew", [300, 10, 360, 40], [330, 25], Rect(300, 10, 360, 40), True, False, False, False, ""),
        UiaNode("e8", "Edit", "Title", "txtTitle", [10, 50, 200, 80], [105, 65], Rect(10, 50, 200, 80), True, True, False, False, "new"),
    ]

    diff_text, used = compute_uia_diff({n.ref_id: n for n in prev_list}, curr_list)
    assert used is True
    assert "+ e7 Button" in diff_text
    assert "~ e8 Edit" in diff_text
    assert "- e7 Edit" not in diff_text


def test_observer_target_failure_no_primary_fallback_and_password_masking(monkeypatch, tmp_path):
    from PIL import Image

    from agyuse.failsafe import FailsafeMonitor
    from agyuse.observer import ObservationStore, Observer, _mask_password_regions

    # 1. 显式 hwnd: 不存在时不再静默回退主屏，返回 target_resolved=False
    monkeypatch.setattr("agyuse.observer.get_window_info", lambda hwnd: None)
    obs = Observer(store=ObservationStore(), failsafe=FailsafeMonitor(lock_path=tmp_path / "fs.lock"))
    payload, shot = obs.observe(target="hwnd:999999")
    assert payload["ok"] is False
    assert payload["target_resolved"] is False
    assert shot is None

    # 2. 密码框在截屏上绘制实心黑框遮罩
    img = Image.new("RGB", (200, 100), (240, 240, 240))
    pwd_node = UiaNode(
        "e1", "Edit", "Password", "pwd",
        bbox=[100.0, 200.0, 500.0, 600.0],
        center=[300.0, 400.0],
        physical_rect=Rect(20, 20, 100, 60),
        enabled=True, focused=True, readonly=False, is_password=True, value="[REDACTED_PASSWORD]",
    )
    masked = _mask_password_regions(img, [pwd_node])
    # 密码框内部像素被涂黑，外部保持浅灰白
    assert masked.getpixel((60, 40)) == (0, 0, 0)
    assert masked.getpixel((5, 5)) == (240, 240, 240)
