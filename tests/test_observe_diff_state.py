"""T-11: computer_observe 增量差分状态机与租约淘汰测试。"""

from __future__ import annotations

import pytest

from agyuse.dpi import Rect
from agyuse.observer import ObservationStore, compute_uia_diff
from agyuse.uia import UiaNode


def _make_node(ref_id: str, name: str, value: str = "", focused: bool = False) -> UiaNode:
    return UiaNode(
        ref_id=ref_id,
        role="Button",
        name=name,
        automation_id=f"id_{name}",
        bbox=[0.0, 0.0, 100.0, 40.0],
        center=[50.0, 20.0],
        physical_rect=Rect(0, 0, 100, 40),
        enabled=True,
        focused=focused,
        readonly=False,
        is_password=False,
        value=value,
    )


@pytest.mark.unit
def test_compute_uia_diff_unchanged_and_incremental() -> None:
    prev = {
        "e1": _make_node("e1", "确定"),
        "e2": _make_node("e2", "取消"),
        "e3": _make_node("e3", "应用"),
        "e4": _make_node("e4", "帮助"),
    }
    same_curr = list(prev.values())
    text, used_diff = compute_uia_diff(prev, same_curr)
    assert used_diff is True
    assert text == "unchanged (4 nodes)"

    changed_curr = [
        _make_node("e1", "确定", focused=True),
        _make_node("e2", "取消"),
        _make_node("e3", "应用"),
        _make_node("e4", "帮助"),
    ]
    diff_text, used_diff = compute_uia_diff(prev, changed_curr)
    assert used_diff is True
    assert diff_text.startswith("~ e1 Button")


@pytest.mark.unit
def test_observation_store_lru_eviction() -> None:
    store = ObservationStore(max_entries=2, default_ttl_sec=30.0)
    s1 = store.create("screen", Rect(0, 0, 800, 600), None, [])
    s2 = store.create("screen", Rect(0, 0, 800, 600), None, [])
    s3 = store.create("screen", Rect(0, 0, 800, 600), None, [])
    assert store.get(s1.observation_id) is None
    assert store.get(s2.observation_id) is not None
    assert store.get(s3.observation_id) is not None
