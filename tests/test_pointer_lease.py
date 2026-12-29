"""``agyuse.pointer_lease`` 非独占鼠标指针借用与位移补偿单元测试。"""

from __future__ import annotations

import threading

import pytest

from agyuse.pointer_lease import LeaseState, LeaseVerdict, PointerLease


@pytest.mark.unit
def test_basic_borrow_and_end_restore() -> None:
    """验证正常借用、查询 home 与显式结束归位流程。"""
    lease = PointerLease()
    assert lease.state == LeaseState.FREE
    assert lease.home() is None
    assert lease.end() is None

    home = lease.begin(lambda: (320, 480), max_duration_sec=0.8, now=100.0)
    assert home == (320, 480)
    assert lease.state == LeaseState.BORROWED
    assert lease.home() == (320, 480)

    restored = lease.end()
    assert restored == (320, 480)
    assert lease.state == LeaseState.FREE
    assert lease.home() is None
    assert lease.end() is None


@pytest.mark.unit
def test_user_move_compensation_and_in_use_window() -> None:
    """验证借用期间用户移动累加位移补偿及 ``in_use`` 活跃窗口判定。"""
    lease = PointerLease()
    assert lease.in_use(0.5, now=10.0) is False

    # FREE 状态下的用户移动直接放行并刷新活跃时间
    free_verdict = lease.on_user_move(5, -3, now=10.0)
    assert free_verdict == LeaseVerdict(hide=False, warp_to=None)
    assert lease.in_use(0.5, now=10.2) is True
    assert lease.in_use(0.5, now=10.6) is False
    assert lease.in_use(0.0, now=10.0) is False

    lease.begin(lambda: (500, 600), max_duration_sec=0.8, now=20.0)
    v1 = lease.on_user_move(15, -10, now=20.2)
    v2 = lease.on_user_move(-5, 25, now=20.5)
    assert v1 == LeaseVerdict(hide=True, warp_to=None)
    assert v2 == LeaseVerdict(hide=True, warp_to=None)
    assert lease.home() == (510, 615)
    assert lease.in_use(0.4, now=20.8) is True

    assert lease.end() == (510, 615)
    assert lease.state == LeaseState.FREE


@pytest.mark.unit
def test_timeout_auto_release_on_move_and_press() -> None:
    """验证借用超时后用户移动或点击会自动释放租约并指示立即归位。"""
    lease = PointerLease()
    lease.begin(lambda: (100, 200), max_duration_sec=0.8, now=50.0)
    lease.on_user_move(10, 20, now=50.3)
    assert lease.home() == (110, 220)

    # 超时后（now >= 50.8）用户移动立即触发释放与归位
    verdict_move = lease.on_user_move(99, 99, now=50.8)
    assert verdict_move == LeaseVerdict(hide=True, warp_to=(110, 220))
    assert lease.state == LeaseState.FREE
    assert lease.home() is None

    # 再次借用并测试超时后用户点击释放归位
    lease.begin(lambda: (300, 400), max_duration_sec=0.5, now=60.0)
    verdict_press = lease.on_user_press(now=60.6)
    assert verdict_press == LeaseVerdict(hide=True, warp_to=(300, 400))
    assert lease.state == LeaseState.FREE


@pytest.mark.unit
def test_extend_prolongs_borrowed_only() -> None:
    """验证 ``extend`` 仅在 ``BORROWED`` 态延长截止时间。"""
    lease = PointerLease()
    # FREE 态调用无副作用
    lease.extend(2.0, now=1.0)
    assert lease.state == LeaseState.FREE

    lease.begin(lambda: (400, 400), max_duration_sec=0.5, now=10.0)
    lease.extend(1.0, now=10.4)  # 延长至 11.4
    assert lease.on_user_move(4, 6, now=11.0) == LeaseVerdict(hide=True, warp_to=None)
    assert lease.home() == (404, 406)

    # 超过延长后截止时间才释放
    assert lease.on_user_move(1, 1, now=11.5) == LeaseVerdict(hide=True, warp_to=(404, 406))
    assert lease.state == LeaseState.FREE


@pytest.mark.unit
def test_parked_preserves_home_and_releases_on_user_action() -> None:
    """验证 ``PARKED`` 悬停态不覆盖原位，并在用户移动或点击后归位。"""
    lease = PointerLease()
    lease.park()
    assert lease.state == LeaseState.FREE

    lease.begin(lambda: (120, 240), max_duration_sec=0.8, now=10.0)
    lease.on_user_move(8, -4, now=10.2)
    lease.park()
    assert lease.state == LeaseState.PARKED
    assert lease.home() == (128, 236)

    # PARKED 态调用 extend 不生效
    lease.extend(5.0, now=10.3)
    assert lease.state == LeaseState.PARKED

    # 从 PARKED 再次 begin 不应调用 get_cursor 覆盖原用户 home
    get_cursor_calls = 0

    def _unexpected_get_cursor() -> tuple[int, int]:
        nonlocal get_cursor_calls
        get_cursor_calls += 1
        return (999, 999)

    reborrowed_home = lease.begin(_unexpected_get_cursor, max_duration_sec=0.8, now=10.5)
    assert get_cursor_calls == 0
    assert reborrowed_home == (128, 236)
    assert lease.state == LeaseState.BORROWED

    # 再次 park 并由用户移动触发归位
    lease.park()
    verdict = lease.on_user_move(30, 30, now=12.0)
    assert verdict == LeaseVerdict(hide=True, warp_to=(128, 236))
    assert lease.state == LeaseState.FREE

    # PARKED 下用户点击同样触发释放与归位
    lease.begin(lambda: (50, 60), max_duration_sec=0.8, now=20.0)
    lease.park()
    assert lease.on_user_press(now=20.1) == LeaseVerdict(hide=True, warp_to=(50, 60))
    assert lease.state == LeaseState.FREE


@pytest.mark.unit
def test_user_press_intercepted_while_borrowed_and_allowed_when_free() -> None:
    """验证借用期间拦截用户点击、空闲期间放行点击。"""
    lease = PointerLease()
    assert lease.on_user_press(now=1.0) == LeaseVerdict(hide=False, warp_to=None)

    lease.begin(lambda: (700, 800), max_duration_sec=1.0, now=10.0)
    assert lease.on_user_press(now=10.5) == LeaseVerdict(hide=True, warp_to=None)
    assert lease.state == LeaseState.BORROWED
    assert lease.end() == (700, 800)


@pytest.mark.unit
def test_borrow_context_manager_exception_safety_and_restore_flag() -> None:
    """验证 ``borrow`` 上下文管理器正常退出、异常退出与 ``restore_on_exit=False`` 行为。"""
    lease = PointerLease()
    cursor = [250, 350]

    def _get() -> tuple[int, int]:
        return (cursor[0], cursor[1])

    def _set(x: int, y: int) -> None:
        cursor[0], cursor[1] = x, y

    # 正常退出且期间模拟 Agent 移走光标 + 用户位移补偿
    with lease.borrow(_get, _set, max_duration_sec=5.0) as origin:
        assert origin == (250, 350)
        cursor[0], cursor[1] = 900, 900
        lease.on_user_move(10, -20)
    assert cursor == [260, 330]
    assert lease.state == LeaseState.FREE

    # 异常退出仍自动归位
    with pytest.raises(RuntimeError, match="boom"):
        with lease.borrow(_get, _set, max_duration_sec=5.0):
            cursor[0], cursor[1] = 10, 10
            raise RuntimeError("boom")
    assert cursor == [260, 330]
    assert lease.state == LeaseState.FREE

    # restore_on_exit=False（如悬停保持）不自动归位
    with lease.borrow(_get, _set, max_duration_sec=5.0, restore_on_exit=False):
        cursor[0], cursor[1] = 888, 777
        lease.park()
    assert cursor == [888, 777]
    assert lease.state == LeaseState.PARKED
    assert lease.end() == (260, 330)


@pytest.mark.unit
def test_keys_held_toggle_and_thread_safety() -> None:
    """验证 ``keys_held`` 状态切换及多线程并发访问一致性。"""
    lease = PointerLease()
    assert lease.keys_held() is False
    lease.set_keys_held(True)
    assert lease.keys_held() is True
    lease.set_keys_held(False)
    assert lease.keys_held() is False

    lease.begin(lambda: (0, 0), max_duration_sec=10.0, now=100.0)
    errors: list[Exception] = []

    def _worker() -> None:
        try:
            for _ in range(200):
                lease.on_user_move(1, 2, now=100.5)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert lease.end() == (800, 1600)
