from __future__ import annotations

import threading
import time
from pathlib import Path

from nodivra.services import network_throttle
from nodivra.services import walker as walker_module
from nodivra.services.control import CancelToken
from nodivra.services.walker import iter_scan_batches


class _BoundedRecordingGate:
    """A fake gate that both records calls and truly enforces its limit,
    so a test using it can prove the walker never exceeds the bound rather
    than merely trusting that ``acquire``/``release`` were called somewhere.
    """

    def __init__(self, limit: int) -> None:
        self._semaphore = threading.Semaphore(limit)
        self._lock = threading.Lock()
        self._in_flight = 0
        self.max_in_flight = 0
        self.success_count = 0
        self.error_count = 0
        self.acquire_count = 0
        self.release_count = 0

    def acquire(self, *, should_stop=None, poll_interval=0.05) -> bool:
        self._semaphore.acquire()
        with self._lock:
            self.acquire_count += 1
            self._in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self._in_flight)
        return True

    def release(self) -> None:
        with self._lock:
            self.release_count += 1
            self._in_flight -= 1
        self._semaphore.release()

    def record_success(self, elapsed: float) -> None:
        with self._lock:
            self.success_count += 1

    def record_error(self) -> None:
        with self._lock:
            self.error_count += 1


def _make_tree(base: Path, *, dirs: int, files_per_dir: int) -> int:
    total_entries = 0
    for d in range(dirs):
        sub = base / f"dir{d}"
        sub.mkdir()
        total_entries += 1
        for f in range(files_per_dir):
            (sub / f"file{f}.txt").write_text("x")
            total_entries += 1
    return total_entries


def _run_scan(root: str, *, workers: int) -> list:
    cancel = CancelToken()
    return list(
        iter_scan_batches(
            [root],
            excluded_dirs=[],
            include_hidden=True,
            workers=workers,
            cancel=cancel,
        )
    )


def test_local_root_never_touches_any_gate(tmp_path, monkeypatch):
    calls: list[str] = []
    real_get_gate = network_throttle.get_gate

    def spying_get_gate(path: str):
        calls.append(path)
        return real_get_gate(path)

    monkeypatch.setattr(walker_module.network_throttle, "get_gate", spying_get_gate)
    _make_tree(tmp_path, dirs=2, files_per_dir=3)

    batches = _run_scan(str(tmp_path), workers=4)

    assert calls == [str(tmp_path)]  # looked up once, for the root itself
    total_files = sum(len(b.files) for b in batches)
    assert total_files == 2 * (1 + 3)  # each dir entry plus its files


def test_network_classified_root_routes_every_entry_through_its_gate(tmp_path, monkeypatch):
    gate = _BoundedRecordingGate(limit=100)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)
    _make_tree(tmp_path, dirs=3, files_per_dir=4)

    batches = _run_scan(str(tmp_path), workers=8)

    total_files = sum(len(b.files) for b in batches)
    assert total_files == 3 * (1 + 4)
    directories_opened = 4  # root + 3 subdirs, none of which have children
    assert gate.acquire_count == gate.release_count
    # Each opened directory is gated twice: once for push_directory()'s
    # scandir() call, once for the next() call that hits its StopIteration
    # once exhausted. Every discovered entry (dir-entry or file-entry) is
    # gated once, covering the next() that yielded it plus its processing.
    assert gate.success_count == total_files + 2 * directories_opened
    assert gate.error_count == 0


def test_network_gate_concurrency_limit_is_actually_enforced(tmp_path, monkeypatch):
    gate = _BoundedRecordingGate(limit=1)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)
    _make_tree(tmp_path, dirs=6, files_per_dir=6)

    _run_scan(str(tmp_path), workers=16)

    assert gate.max_in_flight <= 1
    assert gate.acquire_count == gate.release_count


def test_real_adaptive_gate_integrates_end_to_end(tmp_path, monkeypatch):
    """A real (non-stub) AdaptiveGate wired into a concurrent scan finishes
    correctly and never reports a limit outside its configured bounds.

    This deliberately does not assert that the gate ramped: local-disk
    latency is fast enough that ordinary thread-scheduling jitter can look
    like a multiple of the near-zero baseline, which would make a
    ramp-happened assertion flaky under real wall-clock timing and
    concurrent workers. The ramp/back-off *logic* itself is covered
    deterministically (fake clock, no real I/O) in test_network_throttle.py;
    this test's job is only to prove the walker's wiring into a real gate
    doesn't deadlock or corrupt its state under concurrency.
    """
    real_gate = network_throttle.AdaptiveGate(floor=1, ceiling=4, window_size=5, cooldown_seconds=0)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: real_gate)
    _make_tree(tmp_path, dirs=4, files_per_dir=10)

    batches = _run_scan(str(tmp_path), workers=8)

    total_files = sum(len(b.files) for b in batches)
    assert total_files == 4 * (1 + 10)
    assert 1 <= real_gate.current_limit <= 4


def test_single_worker_many_subdirs_does_not_self_deadlock_on_gate(tmp_path, monkeypatch):
    """Regression: with a single worker and enough sibling subdirectories
    that the bounded task queue fills up, the 5th+ subdirectory falls back
    to an inline push_directory() call while the outer per-entry loop still
    holds its own gate permit. A real (non-reentrant) AdaptiveGate pinned at
    its floor (1) would previously have that inline acquire() wait on the
    very permit its own caller was still holding, forever. Uses a real gate
    (not a stub) so a regression here actually hangs instead of being
    masked by a fake that doesn't enforce reentrancy.
    """
    real_gate = network_throttle.AdaptiveGate(floor=1, ceiling=1, window_size=1000)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: real_gate)
    for i in range(8):  # more than _TASKS_PER_WORKER (4) for workers=1
        (tmp_path / f"dir{i}").mkdir()

    outcome: list[list] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            outcome.append(_run_scan(str(tmp_path), workers=1))
        except BaseException as exc:  # noqa: BLE001 - surfaced via the assertion below
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=10.0)

    assert not thread.is_alive(), "scan deadlocked (workers=1, 8 subdirs, gate floor=1)"
    assert not errors, f"scan raised: {errors}"
    total_dirs = sum(b.dir_count for b in outcome[0])
    assert total_dirs == 1 + 8  # root + 8 subdirs, each fully enumerated


def test_cancellation_lets_a_gate_starved_worker_actually_exit(tmp_path, monkeypatch):
    """A held-forever permit simulates one thread's I/O call hanging in a
    way the walker can never forcibly interrupt (Python cannot kill a
    blocked thread). ``iter_scan_batches()`` itself always returns promptly
    on cancellation regardless -- its own driving loop polls independently
    of worker completion -- so that alone can't prove the fix. The real,
    observable risk is a worker thread parked forever in gate.acquire(),
    never exiting and therefore never releasing its process-wide
    scan-thread permit; repeated across cancelled scans, that exhausts the
    capacity shared with unrelated (including local) scans. This checks
    that the worker thread itself actually terminates.
    """
    real_gate = network_throttle.AdaptiveGate(floor=1, ceiling=1, window_size=1000, cooldown_seconds=0)
    swallow_lock = threading.Lock()
    swallowed = False

    class _OneStuckHolderGate:
        """Delegates to a real gate, except the first release() is
        silently dropped -- standing in for a caller whose underlying I/O
        call never returns to make that release() call at all."""

        def acquire(self, *, should_stop=None, poll_interval=0.05):
            return real_gate.acquire(should_stop=should_stop, poll_interval=poll_interval)

        def release(self):
            nonlocal swallowed
            with swallow_lock:
                if not swallowed:
                    swallowed = True
                    return
            real_gate.release()

        def record_success(self, elapsed):
            real_gate.record_success(elapsed)

        def record_error(self):
            real_gate.record_error()

    stuck_gate = _OneStuckHolderGate()
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: stuck_gate)
    for i in range(6):
        (tmp_path / f"dir{i}").mkdir()

    before = {t.name for t in threading.enumerate() if t.name.startswith("scan_")}
    assert not before, f"leftover scan thread(s) from another test: {before}"

    cancel = CancelToken()

    def run() -> None:
        list(
            iter_scan_batches(
                [str(tmp_path)],
                excluded_dirs=[],
                include_hidden=True,
                workers=4,
                cancel=cancel,
            )
        )

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    time.sleep(0.3)  # let a worker get stuck on the swallowed-release permit
    cancel.cancel()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "iter_scan_batches() itself did not return"

    deadline = time.monotonic() + 3.0
    remaining = {t.name for t in threading.enumerate() if t.name.startswith("scan_")}
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        remaining = {t.name for t in threading.enumerate() if t.name.startswith("scan_")}
    assert not remaining, (
        f"worker thread(s) never exited, permanently holding scan-thread capacity: {remaining}"
    )


# --- Q-38 / R2: 応答しないホストは、待ち続けずにエラーとして記録して走査を終える ----------


class _UnresponsiveGate:
    """`fail_on` 回目以降の acquire が「応答なし」になる偽のゲート（回数は 1 始まり）。"""

    def __init__(self, fail_on: int = 1) -> None:
        self._fail_on = fail_on
        self._lock = threading.Lock()
        self.acquire_count = 0
        self.held_count = 0
        self.release_count = 0

    def acquire(self, *, should_stop=None, poll_interval=0.05) -> bool:
        with self._lock:
            self.acquire_count += 1
            if self.acquire_count >= self._fail_on:
                raise network_throttle.GateUnresponsiveError("no response")
            self.held_count += 1
        return True

    def release(self) -> None:
        with self._lock:
            self.release_count += 1

    def record_success(self, elapsed: float) -> None:
        pass

    def record_error(self) -> None:
        pass


def _run_scan_with_deadline(root: str, *, workers: int, seconds: float = 10.0, **kwargs) -> list:
    """走査が終わらない場合に備えて、期限で中止して結果を返す（無限待ちのテストを防ぐ）。"""
    cancel = CancelToken()
    timer = threading.Timer(seconds, cancel.cancel)
    timer.start()
    try:
        return list(
            iter_scan_batches(
                [root], excluded_dirs=[], include_hidden=True, workers=workers, cancel=cancel, **kwargs
            )
        ), cancel.is_cancelled()
    finally:
        timer.cancel()


def test_unresponsive_host_at_the_root_is_recorded_as_an_error(tmp_path, monkeypatch):
    _make_tree(tmp_path, dirs=2, files_per_dir=2)
    gate = _UnresponsiveGate(fail_on=1)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)

    batches, hit_deadline = _run_scan_with_deadline(str(tmp_path), workers=2)

    assert not hit_deadline
    assert any(batch.unresponsive for batch in batches)
    assert any(str(tmp_path) in batch.error_paths for batch in batches)
    assert sum(batch.error_count for batch in batches) >= 1


def test_unresponsive_host_midway_keeps_what_was_read_and_flags_the_directory(tmp_path, monkeypatch):
    _make_tree(tmp_path, dirs=1, files_per_dir=6)
    sub = tmp_path / "dir0"
    gate = _UnresponsiveGate(fail_on=4)  # ルートの列挙を終え、dir0 の途中で応答がなくなる
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)

    batches, hit_deadline = _run_scan_with_deadline(str(tmp_path), workers=1)

    assert not hit_deadline
    flagged = [batch for batch in batches if batch.unresponsive]
    assert flagged, "応答なしの印が付いたバッチが無い"
    assert any(str(sub) in batch.error_paths for batch in flagged) or any(
        str(tmp_path) in batch.error_paths for batch in flagged
    )
    assert gate.held_count == gate.release_count  # 取得できた許可はすべて返している


def test_unresponsive_host_in_the_quick_update_check_is_recorded_as_an_error(tmp_path, monkeypatch):
    _make_tree(tmp_path, dirs=1, files_per_dir=2)
    known = {str(tmp_path): tmp_path.stat().st_mtime - 3600}
    gate = _UnresponsiveGate(fail_on=1)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)

    batches, hit_deadline = _run_scan_with_deadline(str(tmp_path), workers=1, known_dir_mtimes=known)

    assert not hit_deadline
    assert any(batch.unresponsive and str(tmp_path) in batch.error_paths for batch in batches)


def test_live_search_finishes_and_reports_errors_when_the_host_is_unresponsive(tmp_path, monkeypatch):
    """Q-38/R2 (b): ライブ検索も、応答しないホストで中止するまで待たず、読めなかった件数を返す。"""
    from nodivra.search.matcher import compile_matcher
    from nodivra.search.query import parse_query
    from nodivra.services.live_search import LiveSearchService

    _make_tree(tmp_path, dirs=2, files_per_dir=2)
    gate = _UnresponsiveGate(fail_on=1)
    monkeypatch.setattr(walker_module.network_throttle, "get_gate", lambda path: gate)
    cancel = CancelToken()
    timer = threading.Timer(10.0, cancel.cancel)
    timer.start()
    try:
        summary = LiveSearchService().search(
            [str(tmp_path)],
            compile_matcher(parse_query("file").ast),
            ext_filter=None,
            max_results=100,
            workers=2,
            include_hidden=True,
            excluded_dirs=[],
            cancel=cancel,
            on_batch=lambda _hits: None,
            on_progress=lambda _payload: None,
        )
    finally:
        timer.cancel()

    assert not cancel.is_cancelled(), "中止するまで終わらなかった"
    assert summary.error_count >= 1
