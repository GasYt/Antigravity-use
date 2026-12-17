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
