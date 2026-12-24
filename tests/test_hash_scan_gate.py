"""ハッシュ検証と走査が同じ接続先のゲートを取り合うときの回帰テスト（ac5）。"""

from __future__ import annotations

import os
import queue
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from nodivra.core.models import IndexSettings, SearchSettings
from nodivra.services import indexer, network_throttle
from nodivra.services import walker as walker_module
from nodivra.services.control import CancelToken
from nodivra.services.network_throttle import AdaptiveGate, GateUnresponsiveError


class _SpyGate(AdaptiveGate):
    """上限 1 に固定し、スレッドごとの保持数と「応答なし」の回数を記録するゲート。"""

    def __init__(self) -> None:
        # stall は健全な 1 回の stat/hash より十分長く、直す前の待ち合いは数秒で終わる長さ。
        super().__init__(ceiling=1, stall_seconds=2.0)
        self._mine = threading.local()
        self.unresponsive = 0

    def acquire(self, **kwargs) -> bool:
        try:
            acquired = super().acquire(**kwargs)
        except GateUnresponsiveError:
            self.unresponsive += 1
            raise
        if acquired:
            self._mine.count = self.held() + 1
        return acquired

    def release(self) -> None:
        self._mine.count = self.held() - 1
        super().release()

    def held(self) -> int:
        return getattr(self._mine, "count", 0)


@pytest.fixture
def small_batches(monkeypatch):
    monkeypatch.setattr(walker_module, "_SCAN_BATCH_SIZE", 4)
    monkeypatch.setattr(indexer, "FILE_BATCH", 4)


@pytest.fixture
def handoff(monkeypatch):
    """走査結果の受け渡しを監視する（満杯の発生と、許可を持ったままの受け渡し）。"""
    spy = SimpleNamespace(gate=_SpyGate(), full=threading.Event(), held_puts=0)

    class SpyQueue(queue.Queue):
        def put(self, item, block=True, timeout=None):
            if isinstance(item, walker_module.ScanBatch) and spy.gate.held():
                spy.held_puts += 1
            try:
                super().put(item, block, timeout)
            except queue.Full:
                if isinstance(item, walker_module.ScanBatch):
                    spy.full.set()
                raise

    monkeypatch.setattr(
        walker_module, "queue",
        SimpleNamespace(Queue=SpyQueue, Full=queue.Full, Empty=queue.Empty),
    )
    monkeypatch.setattr(network_throttle, "get_gate", lambda path: spy.gate)
    return spy


def _flat_folder(base: Path, count: int, suffix: str = ".bin") -> Path:
    root = base / "root"
    root.mkdir()
    for index in range(count):
        (root / f"f{index:03}{suffix}").write_bytes(b"x")
    return root


def _nested_tree(base: Path) -> tuple[Path, set[str]]:
    root = base / "root"
    root.mkdir()
    expected: set[str] = set()
    for d in range(8):
        sub = root / f"d{d}"
        (sub / "inner").mkdir(parents=True)
        expected.update({str(sub), str(sub / "inner")})
        for parent in (sub, sub / "inner"):
            for f in range(5):
                path = parent / f"f{f}.txt"
                path.write_text("x")
                expected.add(str(path))
    for f in range(9):
        path = root / f"top{f}.txt"
        path.write_text("x")
        expected.add(str(path))
    return root, expected


def _scan(root: Path, *, workers: int, cancel: CancelToken | None = None):
    return walker_module.iter_scan_batches(
        [str(root)], excluded_dirs=[], include_hidden=True, workers=workers,
        cancel=cancel or CancelToken(),
    )


def _refresh(tmp_path: Path, root: Path, *, workers: int = 1, verify: bool = True,
             content: bool = False, cancel: CancelToken | None = None):
    return indexer.Indexer(tmp_path / "index.sqlite").refresh(
        [str(root)], SearchSettings(),
        IndexSettings(scan_workers=workers, verify_content_hashes=verify),
        content_enabled=content, cancel=cancel or CancelToken(),
        on_progress=lambda payload: None,
    )[0]


def _query(tmp_path: Path, sql: str) -> int:
    conn = sqlite3.connect(tmp_path / "index.sqlite")
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("workers", [1, 4])
def test_hash_verification_does_not_wait_on_the_blocked_scan(
    tmp_path, monkeypatch, small_batches, handoff, workers
):
    root = _flat_folder(tmp_path, 80)
    real_hash = indexer._gated_file_hash
    first = threading.Event()

    def hash_after_queue_is_full(path, **kwargs):
        # 走査が受け渡し待ちになってからハッシュを始め、待ち合いを必ず起こす。
        if not first.is_set():
            handoff.full.wait(10)
            first.set()
        return real_hash(path, **kwargs)

    monkeypatch.setattr(indexer, "_gated_file_hash", hash_after_queue_is_full)

    summary = _refresh(tmp_path, root, workers=workers)

    assert handoff.full.is_set()
    assert handoff.gate.unresponsive == 0
    assert _query(tmp_path, "SELECT COUNT(*) FROM files WHERE content_hash IS NULL") == 0
    assert _query(tmp_path, "SELECT COUNT(*) FROM files") == 80
    assert summary.status == "done"
    assert "ハッシュ" not in summary.message
    assert "応答していません" not in summary.message


@pytest.mark.parametrize("workers", [1, 4])
def test_scan_holds_no_permit_while_handing_over_results(
    tmp_path, monkeypatch, small_batches, handoff, workers
):
    root, expected = _nested_tree(tmp_path)
    broken = root / "broken"
    broken.mkdir()
    expected.add(str(broken))
    real_scandir = os.scandir

    def scandir(path):
        if str(path) == str(broken):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", scandir)

    batches = list(_scan(root, workers=workers))

    assert handoff.held_puts == 0
    paths = [hit.path for batch in batches for hit in batch.files]
    assert sorted(paths) == sorted(expected)
    assert max(len(batch.files) for batch in batches) <= 4
    assert [path for batch in batches for path in batch.error_paths] == [str(broken)]


def test_scan_releases_the_permit_when_listing_fails_unexpectedly(
    tmp_path, monkeypatch, handoff
):
    root = _flat_folder(tmp_path, 3)

    class Broken:
        def __next__(self):
            raise RuntimeError("boom")

        def close(self):
            pass

    monkeypatch.setattr(walker_module.os, "scandir", lambda path: Broken())

    batches = list(_scan(root, workers=1))

    assert handoff.held_puts == 0
    assert sum(batch.error_count for batch in batches) == 1
    assert handoff.gate._in_flight == 0


def test_cancel_while_the_scan_waits_for_the_consumer(tmp_path, small_batches, handoff):
    root = _flat_folder(tmp_path, 60)
    cancel = CancelToken()
    batches = _scan(root, workers=1, cancel=cancel)
    next(batches)
    assert handoff.full.wait(10)

    cancel.cancel()

    assert list(batches) == []
    assert handoff.gate._in_flight == 0


def test_cancel_during_hash_verification_does_not_hang(
    tmp_path, monkeypatch, small_batches, handoff
):
    root = _flat_folder(tmp_path, 60)
    cancel = CancelToken()
    real_hash = indexer._gated_file_hash

    def cancel_after_queue_is_full(path, **kwargs):
        handoff.full.wait(10)
        cancel.cancel()
        return real_hash(path, **kwargs)

    monkeypatch.setattr(indexer, "_gated_file_hash", cancel_after_queue_is_full)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(_refresh(tmp_path, root, cancel=cancel)), daemon=True
    )
    thread.start()
    thread.join(30)

    assert not thread.is_alive()
    assert result[0].status == "cancelled"


def test_unreadable_hashes_are_counted_in_the_summary(tmp_path, monkeypatch):
    root = _flat_folder(tmp_path, 3, suffix=".txt")
    real_hash = indexer._file_hash
    locked: set[str] = set()

    def file_hash(path, **kwargs):
        return None if os.path.basename(path) in locked else real_hash(path, **kwargs)

    monkeypatch.setattr(indexer, "_file_hash", file_hash)
    monkeypatch.setattr(indexer, "FILE_BATCH", 1)  # 複数回の書き出しにまたがって数える
    first = _refresh(tmp_path, root, content=True)
    assert "ハッシュ" not in first.message

    locked.update({"f000.txt", "f002.txt"})
    summary = _refresh(tmp_path, root, content=True)

    assert "内容ハッシュを計算できなかったファイルが 2 件" in summary.message
    assert "更新日時とサイズ" in summary.message
    assert summary.status == "done"
    assert summary.error_count == 0
    assert summary.content_complete
    assert _query(tmp_path, "SELECT COUNT(*) FROM files WHERE content_hash IS NOT NULL") == 3


def test_hashes_refused_by_an_unresponsive_host_are_counted_in_the_summary(
    tmp_path, monkeypatch, handoff
):
    """許可の保持者が固まり、ゲートが応答なしと判断したファイルも件数に入る。"""
    root = _flat_folder(tmp_path, 3)
    real_hash = indexer._file_hash
    refused = threading.Event()
    real_warning = indexer.logger.warning

    def stuck_hash(path, **kwargs):
        refused.wait(10)  # 他の2件が断られるまで、生存の合図を出さずに許可を持ち続ける
        return real_hash(path, **kwargs)

    def warning(*args, **kwargs):
        if handoff.gate.unresponsive >= 2:
            refused.set()
        real_warning(*args, **kwargs)

    monkeypatch.setattr(indexer, "_file_hash", stuck_hash)
    monkeypatch.setattr(indexer.logger, "warning", warning)

    summary = _refresh(tmp_path, root, workers=4)

    assert handoff.gate.unresponsive == 2
    assert "内容ハッシュを計算できなかったファイルが 2 件" in summary.message


def test_no_hash_notice_when_verification_is_off(tmp_path, monkeypatch):
    root = _flat_folder(tmp_path, 3, suffix=".txt")
    calls: list[str] = []
    monkeypatch.setattr(indexer, "_file_hash", lambda path, **kwargs: calls.append(path))

    summary = _refresh(tmp_path, root, verify=False)

    assert calls == []
    assert "ハッシュ" not in summary.message
