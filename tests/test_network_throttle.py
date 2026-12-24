from __future__ import annotations

import threading

import pytest

from nodivra.services import network_throttle
from nodivra.services.network_throttle import AdaptiveGate


@pytest.fixture(autouse=True)
def _clean_gate_registry():
    network_throttle.reset_gates()
    yield
    network_throttle.reset_gates()


class _FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self._now = start

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def __call__(self) -> float:
        return self._now


def _fill_healthy_window(gate: AdaptiveGate, *, count: int, latency: float = 0.01) -> None:
    for _ in range(count):
        gate.record_success(latency)


def test_starts_at_floor():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=5)
    assert gate.current_limit == 1


def test_stays_at_floor_until_window_is_full():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=5)
    _fill_healthy_window(gate, count=4)
    assert gate.current_limit == 1


def test_ramps_up_by_one_step_once_window_is_healthy():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=5, ramp_step=1)
    _fill_healthy_window(gate, count=5)
    assert gate.current_limit == 2


def test_does_not_exceed_ceiling():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=4, window_size=3, ramp_step=2, cooldown_seconds=0, now=clock)
    for _ in range(20):
        _fill_healthy_window(gate, count=3)
    assert gate.current_limit == 4


def test_backs_off_on_slow_latency_relative_to_baseline():
    clock = _FakeClock()
    gate = AdaptiveGate(
        floor=1, ceiling=8, window_size=5, latency_threshold_multiplier=2.5,
        backoff_divisor=2, cooldown_seconds=0, now=clock,
    )
    _fill_healthy_window(gate, count=5, latency=0.01)
    assert gate.current_limit == 2
    _fill_healthy_window(gate, count=5, latency=0.01)
    assert gate.current_limit == 3
    # Far slower than the ~0.01s baseline: should trigger a multiplicative cut.
    gate.record_success(1.0)
    assert gate.current_limit == 1


def test_backs_off_never_drops_below_floor():
    gate = AdaptiveGate(floor=2, ceiling=8, window_size=3, backoff_divisor=2)
    _fill_healthy_window(gate, count=3, latency=0.01)
    gate.record_success(10.0)
    assert gate.current_limit == 2
    gate.record_error()
    assert gate.current_limit == 2


def test_record_error_backs_off_regardless_of_latency_history():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=3, backoff_divisor=2)
    _fill_healthy_window(gate, count=3, latency=0.01)
    _fill_healthy_window(gate, count=3, latency=0.01)
    limit_before = gate.current_limit
    assert limit_before > 1
    gate.record_error()
    assert gate.current_limit == max(1, limit_before // 2)


def test_backoff_clears_history_so_ramp_needs_a_fresh_full_window():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=5, cooldown_seconds=0)
    _fill_healthy_window(gate, count=5, latency=0.01)
    assert gate.current_limit == 2
    gate.record_error()
    assert gate.current_limit == 1
    # Only 4 fresh samples: window was cleared by the backoff, so this must
    # not be enough to ramp again yet.
    _fill_healthy_window(gate, count=4, latency=0.01)
    assert gate.current_limit == 1
    gate.record_success(0.01)
    assert gate.current_limit == 2


def test_cooldown_blocks_ramp_immediately_after_backoff():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=3, cooldown_seconds=5.0, now=clock)
    _fill_healthy_window(gate, count=3, latency=0.01)
    gate.record_error()
    assert gate.current_limit == 1
    clock.advance(1.0)  # well short of the 5s cooldown
    _fill_healthy_window(gate, count=3, latency=0.01)
    assert gate.current_limit == 1
    clock.advance(10.0)  # cooldown elapsed now
    gate.record_success(0.01)
    assert gate.current_limit == 2


def test_acquire_blocks_at_limit_and_release_wakes_a_waiter():
    gate = AdaptiveGate(floor=1, ceiling=8, window_size=100)
    gate.acquire()  # limit is 1, so this is the only permit available
    acquired = threading.Event()

    def waiter() -> None:
        gate.acquire()
        acquired.set()

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    try:
        assert not acquired.wait(timeout=0.2)
        gate.release()
        assert acquired.wait(timeout=2.0)
    finally:
        thread.join(timeout=2.0)
        if acquired.is_set():
            gate.release()


def test_acquire_refuses_cancelled_waiter_after_permit_is_released():
    """Cancellation wins even when the final permit becomes free concurrently."""
    gate = AdaptiveGate(floor=1, ceiling=1, window_size=100)
    assert gate.acquire() is True
    cancelled = threading.Event()
    entered_wait = threading.Event()
    result: list[bool] = []

    def should_stop() -> bool:
        entered_wait.set()
        return cancelled.is_set()

    thread = threading.Thread(
        target=lambda: result.append(gate.acquire(should_stop=should_stop, poll_interval=1.0)),
        daemon=True,
    )
    thread.start()
    try:
        assert entered_wait.wait(timeout=1.0)
        cancelled.set()
        gate.release()
        thread.join(timeout=2.0)
        assert not thread.is_alive()
        assert result == [False]
    finally:
        if result == [True]:
            gate.release()


def test_unc_path_is_network_and_local_path_is_not():
    assert network_throttle.is_network_root(r"\\nas01\share\folder") is True
    assert network_throttle.is_network_root("/home/user/documents") is False
    assert network_throttle.is_network_root(r"C:\Users\me\Documents") is False


def test_unc_grouping_key_is_case_insensitive_and_share_independent():
    key1 = network_throttle.target_host_key(r"\\NAS01\ShareA\x")
    key2 = network_throttle.target_host_key(r"\\nas01\ShareB\y\z")
    assert key1 is not None
    assert key1 == key2


def test_unc_grouping_key_differs_across_servers():
    key1 = network_throttle.target_host_key(r"\\nas01\share")
    key2 = network_throttle.target_host_key(r"\\nas02\share")
    assert key1 != key2


def test_extended_windows_paths_preserve_their_real_network_identity():
    assert network_throttle.target_host_key(r"\\?\C:\data") is None
    assert network_throttle.target_host_key(r"\\?\UNC\nas01\share") == "unc:nas01"
    assert network_throttle.target_host_key(r"\\?\UNC\nas02\share") == "unc:nas02"


def test_posix_double_slash_path_is_not_treated_as_a_windows_unc(monkeypatch):
    monkeypatch.setattr(network_throttle.sys, "platform", "linux")
    assert network_throttle.target_host_key("//tmp/local") is None


def test_mapped_drives_to_the_same_unc_host_share_a_gate(monkeypatch):
    remote_names = {
        "X:": r"\\nas01\share-a",
        "Z:": r"\\nas01\share-b",
    }
    monkeypatch.setattr(
        network_throttle,
        "_mapped_drive_remote_name",
        lambda drive: remote_names.get(drive.upper()),
    )

    assert network_throttle.target_host_key(r"X:\docs") == "unc:nas01"
    assert network_throttle.target_host_key(r"Z:\media") == "unc:nas01"


def test_get_gate_returns_none_for_local_path():
    assert network_throttle.get_gate("/home/user/documents") is None


def test_get_gate_shares_one_instance_per_target_host():
    gate_a = network_throttle.get_gate(r"\\nas01\share1\x")
    gate_b = network_throttle.get_gate(r"\\nas01\share2\y")
    gate_c = network_throttle.get_gate(r"\\nas02\share1\x")
    assert gate_a is gate_b
    assert gate_a is not gate_c


def test_gate_state_persists_across_get_gate_calls():
    gate = network_throttle.get_gate(r"\\nas01\share")
    _fill_healthy_window(gate, count=network_throttle.WINDOW_SIZE, latency=0.01)
    limit_after_ramp = gate.current_limit
    assert limit_after_ramp > network_throttle.FLOOR
    same_gate = network_throttle.get_gate(r"\\nas01\other-share")
    assert same_gate.current_limit == limit_after_ramp


# --- Q-38 / R2: 固まった保持者がいるゲートは、待ち続けずに失敗として扱う -----------------


def _acquire_in_thread(gate: AdaptiveGate, outcome: list, *, poll_interval: float = 0.02) -> threading.Thread:
    def run() -> None:
        try:
            outcome.append(gate.acquire(poll_interval=poll_interval))
        except network_throttle.GateUnresponsiveError as exc:
            outcome.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def _hold_in_thread(gate: AdaptiveGate) -> tuple[threading.Event, threading.Thread]:
    """別スレッドで許可を取って握り続ける（許可の取得と返却は同じスレッドで行う）。"""
    held = threading.Event()
    release = threading.Event()

    def run() -> None:
        assert gate.acquire()
        held.set()
        release.wait(timeout=10)
        gate.release()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert held.wait(timeout=2)
    return release, thread


def test_acquire_raises_when_every_holder_has_stalled_past_the_limit():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=1, window_size=1000, stall_seconds=120.0, now=clock)
    release, holder = _hold_in_thread(gate)
    try:
        clock.advance(121.0)
        outcome: list = []
        _acquire_in_thread(gate, outcome).join(timeout=2)
        assert len(outcome) == 1 and isinstance(outcome[0], network_throttle.GateUnresponsiveError)
        assert gate.current_limit == 1  # N4: 許可を増やして迂回しない
    finally:
        release.set()
        holder.join(timeout=2)


def test_acquire_keeps_waiting_while_the_holder_is_within_the_stall_limit():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=1, window_size=1000, stall_seconds=120.0, now=clock)
    release, holder = _hold_in_thread(gate)
    outcome: list = []
    try:
        clock.advance(119.0)
        waiter = _acquire_in_thread(gate, outcome)
        waiter.join(timeout=0.3)
        assert waiter.is_alive() and outcome == []  # 遅いだけ。まだ待つ
    finally:
        release.set()
        holder.join(timeout=2)
    waiter.join(timeout=2)
    assert outcome == [True]  # 保持者が返したので通常どおり取得できる


def test_a_stalled_holder_that_finally_releases_restores_normal_admission():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=1, window_size=1000, stall_seconds=120.0, now=clock)
    release, holder = _hold_in_thread(gate)
    clock.advance(500.0)
    outcome: list = []
    _acquire_in_thread(gate, outcome).join(timeout=2)
    assert isinstance(outcome[0], network_throttle.GateUnresponsiveError)

    release.set()
    holder.join(timeout=2)

    assert gate.acquire(poll_interval=0.02) is True
    gate.release()


def test_heartbeat_keeps_a_long_running_holder_alive():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=1, ceiling=1, window_size=1000, stall_seconds=120.0, now=clock)
    ready = threading.Event()
    beat = threading.Event()
    release = threading.Event()

    def holder() -> None:
        gate.acquire()
        ready.set()
        beat.wait(timeout=10)
        network_throttle.heartbeat()  # 読み取りが進んでいる（例: 巨大ファイルのハッシュ）
        release.wait(timeout=10)
        gate.release()

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert ready.wait(timeout=2)
    try:
        clock.advance(200.0)
        beat.set()
        deadline = threading.Event()
        deadline.wait(0.2)  # ハートビートが記録されるのを待つ
        clock.advance(50.0)  # 最後の生存確認から 50 秒しか経っていない
        outcome: list = []
        waiter = _acquire_in_thread(gate, outcome)
        waiter.join(timeout=0.3)
        assert waiter.is_alive() and outcome == []
        clock.advance(100.0)  # 最後の生存確認から 150 秒
        waiter.join(timeout=2)
        assert len(outcome) == 1 and isinstance(outcome[0], network_throttle.GateUnresponsiveError)
    finally:
        release.set()
        thread.join(timeout=2)


def test_acquire_keeps_waiting_when_only_some_holders_have_stalled():
    clock = _FakeClock()
    gate = AdaptiveGate(floor=2, ceiling=2, window_size=1000, stall_seconds=120.0, now=clock)
    stalled_release, stalled = _hold_in_thread(gate)
    clock.advance(200.0)
    fresh_release, fresh = _hold_in_thread(gate)  # 取得したばかり
    outcome: list = []
    try:
        waiter = _acquire_in_thread(gate, outcome)
        waiter.join(timeout=0.3)
        assert waiter.is_alive() and outcome == []  # 全員が固まっているわけではない
    finally:
        fresh_release.set()
        fresh.join(timeout=2)
    waiter.join(timeout=2)
    assert outcome == [True]
    gate.release()
    stalled_release.set()
    stalled.join(timeout=2)
