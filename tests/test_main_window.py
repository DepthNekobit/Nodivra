from __future__ import annotations

import csv
import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QImage, QResizeEvent
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from nodivra.core.config import ConfigManager
from nodivra.core.models import (
    AppConfig,
    FileHit,
    IndexSettings,
    NameBackend,
    NameTarget,
    RootEntry,
    SearchSettings,
)
from nodivra.search.query import parse_query
from nodivra.services.control import CancelToken
from nodivra.services.duplicates import DuplicateDetectionResult, DuplicateGroup
from nodivra.services.indexer import Indexer
from nodivra.services.tags import file_tag_names, replace_tags
from nodivra.storage.db import open_connection
from nodivra.ui import main_window, window_presets, workers
from nodivra.ui import sidebar as sidebar_module


class _ConfigManager:
    def __init__(self) -> None:
        self.config = AppConfig()

    def load(self) -> AppConfig:
        return self.config

    def save(self, config: AppConfig) -> None:
        self.config = config


class _Worker:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


class _Token:
    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True

    def is_cancelled(self) -> bool:
        return self.cancelled


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _dispose(widget, qt_app) -> None:
    """閉じたウィンドウを破棄する。残すと、以後の配色の適用が全部のウィンドウに及んで遅くなる。"""
    _drain(widget, qt_app)  # 状態の再取得は連鎖するので、残りの結果が届き終わるのを待つ
    widget.deleteLater()
    qt_app.sendPostedEvents(None, QEvent.DeferredDelete)


@pytest.fixture
def window(qt_app, monkeypatch, tmp_path):
    manager = _ConfigManager()
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    widget = main_window.MainWindow()
    yield widget
    widget.pool.waitForDone(5000)
    qt_app.processEvents()
    widget.close()
    qt_app.processEvents()
    _dispose(widget, qt_app)


def _hit(name: str = "current.txt") -> FileHit:
    return FileHit(
        path=f"C:/data/{name}",
        name=name,
        ext="txt",
        parent="C:/data",
        size=10,
        mtime=0,
    )


def test_stale_live_terminal_callbacks_do_not_change_active_search(window) -> None:
    active_worker = _Worker()
    active_token = _Token()
    stale_worker = _Worker()
    summary = SimpleNamespace(elapsed_sec=1.0, truncated=False, cancelled=True)

    window._search_gen = 2
    window._live_worker = active_worker
    window._live_token = active_token
    window.cancel_btn.setEnabled(True)
    window.search_btn.setEnabled(False)

    window._on_live_finished(1, stale_worker, summary)
    window._on_search_error(1, stale_worker, "old failure")

    assert window._live_worker is active_worker
    assert window._live_token is active_token
    assert window.cancel_btn.isEnabled()
    assert not window.search_btn.isEnabled()
    assert window.error_label.text() != "検索エラー: old failure"


def test_live_scan_errors_remain_visible_after_completion(window) -> None:
    worker = _Worker()
    token = _Token()
    window._search_gen = 1
    window._live_worker = worker
    window._live_token = token
    summary = SimpleNamespace(
        elapsed_sec=1.0,
        truncated=False,
        cancelled=False,
        error_count=3,
    )

    window._on_live_finished(1, worker, summary)

    assert not window.error_label.isHidden()
    assert "3 個" in window.error_label.text()
    assert "不完全" in window.error_label.text()


def test_partial_index_scan_remains_visible_after_results_arrive(window) -> None:
    worker = _Worker()
    worker.incomplete_scan_roots = {"C:/partial"}
    worker.incomplete_content_roots = set()
    window._search_gen = 1
    window._index_worker = worker

    window._on_index_results(1, worker, [_hit()])

    assert not window.error_label.isHidden()
    assert "読み切れていない検索対象が 1 件" in window.error_label.text()
    assert "結果は不完全" in window.error_label.text()


def test_index_results_wires_incomplete_content_into_its_own_link(window) -> None:
    """W5: 内容索引の未完了は専用のクリック可能リンクへ出す（error_label には出さない）。"""
    worker = _Worker()
    worker.incomplete_scan_roots = set()
    worker.incomplete_content_roots = {"C:/partial"}
    window._search_gen = 1
    window._index_worker = worker

    window._on_index_results(1, worker, [_hit()])

    assert not window.incomplete_content_link.isHidden()
    assert "1 件" in window.incomplete_content_link.text()
    assert "内容索引が未完了" not in window.error_label.text()


def test_set_incomplete_content_roots_shows_and_hides_the_link(window) -> None:
    window._set_incomplete_content_roots({"C:/a", "C:/b"})

    assert not window.incomplete_content_link.isHidden()
    assert "2 件" in window.incomplete_content_link.text()

    window._set_incomplete_content_roots(set())

    assert window.incomplete_content_link.isHidden()


def test_incomplete_content_link_activation_opens_the_dialog(window, monkeypatch) -> None:
    called = []
    monkeypatch.setattr(window, "_open_incomplete_dialog", lambda roots=None: called.append(roots))
    window._set_incomplete_content_roots({"C:/a"})

    window.incomplete_content_link.linkActivated.emit("open")

    assert called == [["C:/a"]]


def test_invalidate_search_clears_the_incomplete_content_link(window) -> None:
    window._set_incomplete_content_roots({"C:/a"})

    window._invalidate_search(clear_results=True)

    assert window.incomplete_content_link.isHidden()


def test_tools_menu_has_incomplete_content_action(window) -> None:
    assert window.act_show_incomplete_content.text() == "内容索引の未完了一覧..."


def test_tools_menu_incomplete_content_action_ignores_checked_argument(window, monkeypatch) -> None:
    called = []
    monkeypatch.setattr(
        window,
        "_open_incomplete_dialog",
        lambda *, roots=None: called.append(roots),
    )

    window.act_show_incomplete_content.trigger()

    assert called == [None]


def test_open_incomplete_dialog_with_no_roots_shows_info(window, dialogs) -> None:
    window.config.roots = []
    window.sidebar.reload_roots()

    window._open_incomplete_dialog()

    assert dialogs.informed


def test_open_incomplete_dialog_reports_when_nothing_found(window, dialogs, monkeypatch) -> None:
    window.config.roots = [RootEntry(path="C:/alpha", enabled=True)]
    window.sidebar.reload_roots()

    class _Service:
        def __init__(self, _db_path) -> None:
            pass

        def incomplete_content(self, _roots, *, limit):
            return {"FAILED": ([], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}

    monkeypatch.setattr(workers, "IndexSearchService", _Service)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())

    window._open_incomplete_dialog()

    assert dialogs.informed
    assert window._incomplete_worker is None


def test_open_incomplete_dialog_opens_with_the_service_results(window, monkeypatch) -> None:
    """W3: 列挙はバックグラウンドワーカー（`IncompleteContentWorker`）で行う（UIスレッドを塞がない）。"""
    window.config.roots = [RootEntry(path="C:/alpha", enabled=True)]
    window.sidebar.reload_roots()
    hit = FileHit(
        path="C:/alpha/a.pdf", name="a.pdf", ext="pdf", parent="C:/alpha", size=1, mtime=1.0,
        content_status="FAILED",
    )
    seen_roots = []

    class _Service:
        def __init__(self, _db_path) -> None:
            pass

        def incomplete_content(self, roots, *, limit):
            seen_roots.append(list(roots))
            return {"FAILED": ([hit], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}

    monkeypatch.setattr(workers, "IndexSearchService", _Service)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    opened = []

    class _FakeDialog:
        def __init__(self, results, *, on_open, on_reveal, on_export, parent=None):
            opened.append(results)

        def exec(self):
            return None

    monkeypatch.setattr(main_window, "IncompleteContentDialog", _FakeDialog)

    window._open_incomplete_dialog()

    assert seen_roots == [["C:/alpha"]]
    assert opened and opened[0]["FAILED"] == ([hit], False)
    assert window._incomplete_worker is None


def test_incomplete_content_link_keeps_the_completed_search_roots(window, monkeypatch) -> None:
    window.config.roots = [
        RootEntry(path="C:/was-searched", enabled=False),
        RootEntry(path="C:/now-selected", enabled=True),
    ]
    window.sidebar.reload_roots()
    window._set_incomplete_content_roots({"C:/was-searched"})
    seen_roots = []

    class _Service:
        def __init__(self, _db_path) -> None:
            pass

        def incomplete_content(self, roots, *, limit):
            seen_roots.append(list(roots))
            return {"FAILED": ([], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}

    monkeypatch.setattr(workers, "IndexSearchService", _Service)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    monkeypatch.setattr(QMessageBox, "information", lambda *_args, **_kwargs: None)
    window.incomplete_content_link.linkActivated.emit("open")

    assert seen_roots == [["C:/was-searched"]]


def test_incomplete_content_worker_cancellation_interrupts_its_query(monkeypatch, tmp_path) -> None:
    interrupted = []

    class _Service:
        def __init__(self, _db_path) -> None:
            pass

        def interrupt(self) -> None:
            interrupted.append(True)

        def incomplete_content(self, _roots, *, limit):
            pytest.fail("cancel済みのワーカーは列挙を開始してはいけません")

    monkeypatch.setattr(workers, "IndexSearchService", _Service)
    worker = workers.IncompleteContentWorker(tmp_path / "index.sqlite", ["C:/alpha"], limit=10)
    cancelled = []
    worker.signals.cancelled.connect(lambda: cancelled.append(True))

    worker.cancel()
    worker.run()

    assert interrupted == [True]
    assert cancelled == [True]


def test_incomplete_content_completion_does_not_open_a_modal_while_closing(
    window, monkeypatch
) -> None:
    worker = _Worker()
    window._incomplete_worker = worker
    window._close_requested = True
    finished = []
    monkeypatch.setattr(window, "_finish_deferred_close", lambda: finished.append(True))
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *_args, **_kwargs: pytest.fail("close中に未完了一覧のモーダルを表示してはいけません"),
    )

    window._on_incomplete_content_ready(
        worker, {"FAILED": ([], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}
    )

    assert window._incomplete_worker is None
    assert finished == [True]
    window._close_requested = False


def test_close_cancels_incomplete_content_enumeration(window) -> None:
    worker = _Worker()
    window._incomplete_worker = worker

    class _Event:
        ignored = False

        def ignore(self) -> None:
            self.ignored = True

    event = _Event()
    window.closeEvent(event)

    assert worker.cancelled
    assert event.ignored


def test_orphan_dry_run_completion_does_not_prompt_while_closing(window, monkeypatch) -> None:
    worker = _Worker()
    window._orphan_worker = worker
    window._close_requested = True
    finished = []
    monkeypatch.setattr(window, "_finish_deferred_close", lambda: finished.append(True))
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: pytest.fail("close中に孤児削除の確認を表示してはいけません"),
    )

    window._on_orphan_dry_run_finished({"cancelled": False, "orphans": 1})

    assert window._orphan_worker is None
    assert finished == [True]
    window._close_requested = False


def test_stale_index_terminal_callbacks_do_not_replace_results(window) -> None:
    active_worker = _Worker()
    stale_worker = _Worker()
    current_hit = _hit()

    window._search_gen = 4
    window._index_worker = active_worker
    window.model.set_hits([current_hit])
    window.cancel_btn.setEnabled(True)

    window._on_index_results(3, stale_worker, [_hit("stale.txt")])
    window._on_index_cancelled(3, stale_worker)
    window._on_search_error(3, stale_worker, "old failure")

    assert window._index_worker is active_worker
    assert window.model.all_hits() == [current_hit]
    assert window.cancel_btn.isEnabled()


def test_empty_incremental_edit_cancels_and_invalidates_old_results(window) -> None:
    index = window.engine_combo.findData(NameBackend.INDEX.value)
    window.engine_combo.setCurrentIndex(index)
    old_worker = _Worker()
    window._search_gen = 7
    window._index_worker = old_worker
    window.model.set_hits([_hit("old.txt")])

    window._on_query_edited()

    assert old_worker.cancelled
    assert window._search_gen == 8
    assert window._index_worker is None
    assert window.model.rowCount() == 0
    assert not window._debounce.isActive()

    window._on_index_results(7, old_worker, [_hit("late.txt")])
    assert window.model.rowCount() == 0


def test_enter_stops_pending_incremental_debounce(window) -> None:
    index = window.engine_combo.findData(NameBackend.INDEX.value)
    window.engine_combo.setCurrentIndex(index)
    old_worker = _Worker()
    window._index_worker = old_worker
    window.name_query_edit.setText("term")

    window._on_query_edited("term")
    assert window._debounce.isActive()
    assert old_worker.cancelled

    window._execute_search()

    assert not window._debounce.isActive()


def test_invalid_query_cancels_and_detaches_the_previous_search(window) -> None:
    previous = _Worker()
    window._index_worker = previous
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window.name_query_edit.setText('"unterminated')

    window._execute_search()

    assert previous.cancelled
    assert window._index_worker is None
    assert previous in window._retired_search_workers
    assert not window.error_label.isHidden()
    window._retired_search_workers.clear()


def test_missing_roots_cancel_and_detach_the_previous_search(window) -> None:
    previous = _Worker()
    window._index_worker = previous
    window.config.roots = []
    window.sidebar.reload_roots()
    window.name_query_edit.setText("valid")

    window._execute_search()

    assert previous.cancelled
    assert window._index_worker is None
    assert previous in window._retired_search_workers
    assert "検索フォルダがありません" in window.error_label.text()
    window._retired_search_workers.clear()


def test_incremental_search_uses_the_validated_index_search_path(
    window, monkeypatch
) -> None:
    index = window.engine_combo.findData(NameBackend.INDEX.value)
    window.engine_combo.setCurrentIndex(index)
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window.name_query_edit.setText("report")
    started = []
    monkeypatch.setattr(
        window,
        "_start_index_search",
        lambda gen, roots, *, name_parsed, content_parsed, name_target: started.append(
            (gen, roots, name_parsed.terms if name_parsed else None, content_parsed)
        ),
    )

    window._incremental_fire()

    assert started == [
        (window._search_gen, ["C:/registered"], ["report"], None),
    ]


def test_short_content_term_is_not_run_incrementally(window, monkeypatch) -> None:
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window.content_query_edit.setText("ab")
    window.model.set_hits([_hit("old-result.txt")])
    started = []
    monkeypatch.setattr(
        window,
        "_start_index_search",
        lambda gen, roots, *, name_parsed, content_parsed, name_target: started.append(
            (gen, roots, content_parsed.terms if content_parsed else None)
        ),
    )

    window._incremental_fire()

    assert started == []
    assert window.model.rowCount() == 0
    assert "Enter" in window.statusBar().currentMessage()


def test_combined_name_and_content_query_runs_as_a_single_and_search(
    window, monkeypatch
) -> None:
    """W3c: 両方の入力欄を埋めると AND 検索（`search_combined`）を1回だけ呼ぶ。"""
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window._update_content_search_availability(
        {"C:/registered": {"indexed": True, "content_available": True}}
    )
    window.name_query_edit.setText("report")
    window.content_query_edit.setText("売上")
    started = []
    monkeypatch.setattr(
        window,
        "_start_index_search",
        lambda gen, roots, *, name_parsed, content_parsed, name_target: started.append(
            (roots, name_parsed.terms, content_parsed.terms, name_target)
        ),
    )
    monkeypatch.setattr(
        window,
        "_start_live_search",
        lambda *a, **k: pytest.fail("内容検索が入力されている以上、ライブ検索を使ってはいけない"),
    )

    window._execute_search()

    assert started == [
        (["C:/registered"], ["report"], ["売上"], NameTarget.BOTH.value),
    ]


def test_name_only_query_still_honors_the_engine_combo_for_live_search(
    window, monkeypatch
) -> None:
    live = window.engine_combo.findData(NameBackend.LIVE.value)
    window.engine_combo.setCurrentIndex(live)
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window.name_query_edit.setText("report")
    started = []
    monkeypatch.setattr(
        window,
        "_start_live_search",
        lambda gen, roots, parsed, name_target: started.append(
            (roots, parsed.terms, name_target)
        ),
    )

    window._execute_search()

    assert started == [(["C:/registered"], ["report"], NameTarget.BOTH.value)]


def test_name_target_combo_is_passed_through_to_index_search(window, monkeypatch) -> None:
    index = window.engine_combo.findData(NameBackend.INDEX.value)
    window.engine_combo.setCurrentIndex(index)
    folder = window.name_target_combo.findData(NameTarget.FOLDER.value)
    window.name_target_combo.setCurrentIndex(folder)
    window.config.roots = [RootEntry(path="C:/registered", enabled=True)]
    window.sidebar.reload_roots()
    window.name_query_edit.setText("report")
    started = []
    monkeypatch.setattr(
        window,
        "_start_index_search",
        lambda gen, roots, *, name_parsed, content_parsed, name_target: started.append(
            name_target
        ),
    )

    window._execute_search()

    assert started == [NameTarget.FOLDER.value]


def test_content_query_is_disabled_without_any_indexed_root(window) -> None:
    """W3c 受け入れ条件: 内容索引未作成時、内容検索欄が無効化され理由が表示される。"""
    assert not window.content_query_edit.isEnabled()
    assert "インデックスが必要" in window.content_query_edit.toolTip()


def test_content_query_is_enabled_once_a_root_is_indexed(window) -> None:
    window.config.roots = [RootEntry(path="C:/a", enabled=True)]
    window.sidebar.reload_roots()
    window._update_content_search_availability(
        {"C:/a": {"indexed": True, "file_count": 1, "content_available": True}}
    )

    assert window.content_query_edit.isEnabled()
    assert "インデックスが必要" not in window.content_query_edit.toolTip()


def test_content_query_is_disabled_again_when_no_root_is_indexed(window) -> None:
    window.config.roots = [RootEntry(path="C:/a", enabled=True)]
    window.sidebar.reload_roots()
    window._update_content_search_availability(
        {"C:/a": {"indexed": True, "content_available": True}}
    )
    assert window.content_query_edit.isEnabled()

    window._update_content_search_availability({"C:/a": {"indexed": False}})

    assert not window.content_query_edit.isEnabled()


def test_disabling_content_query_clears_an_invisible_search_condition(window) -> None:
    window.config.roots = [RootEntry(path="C:/a", enabled=True)]
    window.sidebar.reload_roots()
    window._update_content_search_availability(
        {"C:/a": {"indexed": True, "content_available": True}}
    )
    window.content_query_edit.setText("secret")

    window._update_content_search_availability({"C:/a": {"indexed": False}})

    assert not window.content_query_edit.isEnabled()
    assert window.content_query_edit.text() == ""
    assert window._current_backend() == NameBackend.LIVE


def test_content_query_ignores_indexed_but_disabled_roots(window) -> None:
    window.config.roots = [
        RootEntry(path="C:/enabled", enabled=True),
        RootEntry(path="C:/disabled", enabled=False),
    ]
    window.sidebar.reload_roots()

    window._update_content_search_availability(
        {"C:/enabled": {"indexed": False}, "C:/disabled": {"indexed": True}}
    )

    assert not window.content_query_edit.isEnabled()


def test_csv_export_neutralizes_spreadsheet_formula_prefixes(window, monkeypatch, tmp_path) -> None:
    output = tmp_path / "results.csv"
    hit = FileHit(
        path="@dangerous-path",
        name="=1+1",
        ext="-dangerous-ext",
        parent="+dangerous-parent",
        size=1,
        mtime=0,
    )
    window.model.set_hits([hit])
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(output), "CSV Files (*.csv)"),
    )

    window._export_csv()

    with output.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    assert rows[1][:4] == [
        "'=1+1",
        "'+dangerous-parent",
        "'@dangerous-path",
        "'-dangerous-ext",
    ]


def test_csv_export_keeps_existing_file_when_writing_fails(window, monkeypatch, tmp_path) -> None:
    output = tmp_path / "results.csv"
    output.write_text("previous export", encoding="utf-8")
    window.model.set_hits([_hit()])
    monkeypatch.setattr(
        QFileDialog,
        "getSaveFileName",
        lambda *args, **kwargs: (str(output), "CSV Files (*.csv)"),
    )

    class _BrokenWriter:
        def __init__(self) -> None:
            self.rows = 0

        def writerow(self, _row) -> None:
            self.rows += 1
            if self.rows > 1:
                raise OSError("simulated write failure")

    messages = []
    monkeypatch.setattr(main_window.csv, "writer", lambda _stream: _BrokenWriter())
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *_args: messages.append(_args),
    )

    window._export_csv()

    assert output.read_text(encoding="utf-8") == "previous export"
    assert messages
    assert list(tmp_path.glob(".results.csv.*.tmp")) == []


def test_image_preview_worker_decodes_at_display_size(qt_app, tmp_path) -> None:
    path = tmp_path / "large.png"
    source = QImage(1800, 900, QImage.Format_RGB32)
    source.fill(Qt.red)
    assert source.save(str(path))
    worker = workers.ImagePreviewWorker(7, str(path), max_size=QSize(900, 480))
    received = []
    worker.signals.finished.connect(lambda request_id, image: received.append((request_id, image)))

    worker.run()

    assert len(received) == 1
    request_id, image = received[0]
    assert request_id == 7
    assert image.width() <= 900
    assert image.height() <= 480


def test_duplicate_completion_does_not_open_modal_while_closing(window, monkeypatch) -> None:
    worker = _Worker()
    window._duplicate_worker = worker
    window._close_requested = True
    finished = []
    monkeypatch.setattr(window, "_finish_deferred_close", lambda: finished.append(True))
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda *_args, **_kwargs: pytest.fail("close中に重複検出のモーダルを表示してはいけません"),
    )

    window._on_duplicates(worker, [])

    assert window._duplicate_worker is None
    assert finished == [True]
    window._close_requested = False


def test_index_search_stops_when_any_enabled_root_is_not_indexed(window, monkeypatch) -> None:
    roots = ["C:/indexed", "C:/missing", "D:/also-missing"]

    class _PartialSearchService:
        def __init__(self, _db_path) -> None:
            self.last_missing_roots: list[str] = []
            self.last_incomplete_content_roots: set[str] = set()
            self.last_incomplete_scan_roots: set[str] = set()

        def interrupt(self) -> None:
            pass

        def search_names(self, _parsed, root_paths: list[str], **_kwargs):
            assert root_paths == roots
            self.last_missing_roots = roots[1:]
            return []

    monkeypatch.setattr(workers, "IndexSearchService", _PartialSearchService)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    window._search_gen = 1
    window._index_worker = None

    window._start_index_search(
        1, roots, name_parsed=parse_query("report"), content_parsed=None
    )

    assert window._index_worker is None
    assert "未索引の検索フォルダが 2 件" in window.error_label.text()
    assert roots[1] in window.error_label.text()
    assert "ライブ走査" in window.error_label.text()
    assert "インデックス更新" in window.error_label.text()


def test_index_search_remove_commit_before_snapshot_emits_missing(
    qt_app, tmp_path, monkeypatch
) -> None:
    db = tmp_path / "remove-race.sqlite"
    root = "C:/indexed"
    conn = open_connection(db)
    try:
        conn.execute(
            "INSERT INTO roots(path, last_indexed_at) VALUES(?, ?)",
            (root, 1),
        )
        conn.commit()
    finally:
        conn.close()

    worker = workers.IndexSearchWorker(
        db,
        [root],
        name_parsed=parse_query("anything"),
        ext_filter=None,
        limit=10,
    )
    original_open = worker._service._open

    def remove_then_open():
        writer = open_connection(db)
        try:
            writer.execute("DELETE FROM roots WHERE path=?", (root,))
            writer.commit()
        finally:
            writer.close()
        return original_open()

    monkeypatch.setattr(worker._service, "_open", remove_then_open)
    finished: list[list[FileHit]] = []
    missing: list[list[str]] = []
    worker.signals.finished.connect(finished.append)
    worker.signals.missing_roots.connect(missing.append)

    worker.run()

    assert missing == [[root]]
    assert finished == []


def test_index_search_refresh_commit_before_snapshot_does_not_emit_missing(
    qt_app, tmp_path, monkeypatch
) -> None:
    db = tmp_path / "refresh-race.sqlite"
    root = "C:/newly-indexed"
    conn = open_connection(db)
    conn.close()
    worker = workers.IndexSearchWorker(
        db,
        [root],
        name_parsed=parse_query("anything"),
        ext_filter=None,
        limit=10,
    )
    original_open = worker._service._open

    def publish_then_open():
        writer = open_connection(db)
        try:
            writer.execute(
                "INSERT INTO roots(path, last_indexed_at) VALUES(?, ?)",
                (root, 1),
            )
            writer.commit()
        finally:
            writer.close()
        return original_open()

    monkeypatch.setattr(worker._service, "_open", publish_then_open)
    finished: list[list[FileHit]] = []
    missing: list[list[str]] = []
    worker.signals.finished.connect(finished.append)
    worker.signals.missing_roots.connect(missing.append)

    worker.run()

    assert missing == []
    assert finished == [[]]


def test_late_refresh_cancellation_request_reports_that_work_completed(window) -> None:
    token = _Token()
    token.cancel()
    window._refresh_token = token
    worker = _Worker()
    worker.token = token
    worker.roots = ["C:/registered"]
    window._refresh_worker = worker
    summary = SimpleNamespace(status="done", file_count=10, message="")

    window._on_refresh_finished(worker, [summary])

    assert window._refresh_token is None
    assert "完了していました" in window.statusBar().currentMessage()


def test_late_refresh_cancellation_keeps_the_summary_notices(window) -> None:
    token = _Token()
    token.cancel()
    worker = _Worker()
    worker.token = token
    worker.roots = ["C:/registered"]
    window._refresh_token = token
    window._refresh_worker = worker
    summary = SimpleNamespace(
        status="done", file_count=10, message="内容ハッシュを計算できなかったファイルが 2 件"
    )

    window._on_refresh_finished(worker, [summary])

    message = window.statusBar().currentMessage()
    assert "完了していました" in message
    assert "計算できなかったファイルが 2 件" in message


def test_refresh_cancelled_before_all_roots_does_not_report_completion(window) -> None:
    token = _Token()
    token.cancel()
    worker = _Worker()
    worker.token = token
    worker.roots = ["C:/first", "C:/second"]
    window._refresh_token = token
    window._refresh_worker = worker
    summary = SimpleNamespace(status="done", file_count=10, message="")

    window._on_refresh_finished(worker, [summary])

    message = window.statusBar().currentMessage()
    assert "中止しました" in message
    assert "1/2" in message
    assert "完了していました" not in message


def test_index_progress_shows_registered_root_and_current_directory(window) -> None:
    window.sidebar.show_index_progress(
        {
            "phase": "scan",
            "root": "C:/registered",
            "current": "C:/registered/current",
            "files": 12,
            "dirs": 3,
        }
    )

    detail = window.sidebar.progress_panel.detail_text("scan")
    assert "登録フォルダ: C:/registered" in detail
    assert "現在のディレクトリ: C:/registered/current" in detail
    assert "12 / 前回なし（3 フォルダ）" in detail  # Q-25: 前回の件数を目安に x / y
    # 走査は総数が事前に分からないため、誤解を招く無限バーは表示しない。
    assert window.sidebar.progress_panel.bar("scan") is None


def test_index_progress_distinguishes_metadata_and_database_write_stages(window) -> None:
    """`W1`: 段階ごとに専用の行を持つため、write の更新で metadata の表示が消えない。"""
    panel = window.sidebar.progress_panel
    window.sidebar.show_index_progress(
        {
            "phase": "metadata",
            "root": "C:/registered",
            "files": 12,
            "current": "メタデータの差分を確認中...",
        }
    )
    assert "メタデータを比較中: 0 / 12" in panel.detail_text("metadata")  # Q-25: x / y

    window.sidebar.show_index_progress(
        {
            "phase": "write",
            "root": "C:/registered",
            "done": 5,
            "total": 12,
            "current": "ファイル一覧をDBへ反映中...",
        }
    )
    assert "DBへ反映中: 5 / 12" in panel.detail_text("write")
    assert panel.bar("write").value() == 5
    assert panel.bar("write").maximum() == 12
    # metadata の表示は write の更新で上書きされず残っている（旧実装のバグ）。
    assert "メタデータを比較中: 0 / 12" in panel.detail_text("metadata")  # Q-25: x / y


def test_root_status_exposes_partial_scan_warning(window) -> None:
    window.config.roots = [RootEntry(path="C:/partial", enabled=True)]
    window.sidebar.reload_roots()

    window.sidebar.show_root_status(
        {
            "C:/partial": {
                "indexed": True,
                "file_count": 12,
                "content_count": 3,
                "last_indexed_at": 1,
                "scan_partial": True,
                "content_complete": False,
            }
        }
    )

    assert "走査が未完了: 1 フォルダ" in window.sidebar.index_status.text()
    assert "検索結果が欠ける可能性あり" in window.sidebar.root_list.item(0).toolTip()


def test_root_status_does_not_show_contradictory_notes_for_a_deliberately_disabled_content_index(
    window,
) -> None:
    """コードレビュー指摘の再現: 内容索引を意図的に無効化したルートは
    `content_available=False`かつ`content_complete=False`になる
    （`indexer._refresh_snapshot`）。集計をそのまま両方足すと、「内容索引は
    無効」と「内容索引が未完了（名前検索は利用可）」という矛盾する2つの
    注記が同じルートに対して同時に出てしまっていた。一覧側の各項目ツール
    チップは元々`if/elif`で排他しており、集計もそれに合わせる。"""
    window.config.roots = [RootEntry(path="C:/disabled", enabled=True)]
    window.sidebar.reload_roots()

    window.sidebar.show_root_status(
        {
            "C:/disabled": {
                "indexed": True,
                "file_count": 12,
                "content_count": 0,
                "last_indexed_at": 1,
                "content_available": False,
                "content_complete": False,
            }
        }
    )

    text = window.sidebar.index_status.text()
    assert "内容索引は無効: 1 フォルダ" in text
    assert "内容索引が未完了" not in text


def test_stale_root_status_worker_cannot_overwrite_the_latest_status(
    window, monkeypatch
) -> None:
    shown = []
    monkeypatch.setattr(window.sidebar, "show_root_status", shown.append)
    stale = _Worker()
    current = _Worker()
    window._status_gen = 2
    window._status_worker = current
    window._status_workers = {stale, current}

    latest_status = {"C:/new": {"indexed": True}}
    stale_status = {"C:/old": {"indexed": True}}
    window._on_root_status(2, current, latest_status)
    window._on_root_status(1, stale, stale_status)

    assert shown == [latest_status]
    assert not window._status_workers


def test_retired_search_worker_is_still_counted_as_blocking(window) -> None:
    retired = _Worker()
    window._retired_search_workers.add(retired)

    assert window._has_blocking_work()

    window._on_index_cancelled(window._search_gen - 1, retired)

    assert retired not in window._retired_search_workers


def test_remove_with_index_keeps_registration_until_worker_succeeds(
    window, monkeypatch
) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    started = []
    monkeypatch.setattr(window.pool, "start", started.append)

    window._on_root_removed(path, True)

    assert len(started) == 1
    assert window._remove_worker is started[0]
    assert [entry.path for entry in window.config.roots] == [path]
    assert not window.sidebar.refresh_btn.isEnabled()
    assert not window.sidebar.optimize_btn.isEnabled()
    assert window.sidebar.cancel_btn.isEnabled()
    assert not window.sidebar.root_list.isEnabled()
    window._remove_worker = None
    window.sidebar.set_removing(False)


def test_remove_success_updates_registration_and_reports_reclaimable_space(
    window, monkeypatch
) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    window.model.set_hits([_hit("stale.txt")])
    search_worker = _Worker()
    window._index_worker = search_worker
    active_worker = _Worker()
    window._remove_worker = active_worker
    messages = []
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, title, message: messages.append((title, message)),
    )

    window._on_remove_finished(
        path,
        active_worker,
        {
            "removed": True,
            "files": 12,
            "contents": 4,
            "reclaimable_bytes": 4096,
        },
    )

    assert window.config.roots == []
    assert window._remove_worker is None
    assert search_worker.cancelled
    assert window.model.rowCount() == 0
    assert messages
    assert "12 件" in messages[0][1]
    assert "内容索引 4 件" in messages[0][1]
    assert "少なくとも" in messages[0][1]
    assert "DB 最適化" in messages[0][1]


def test_remove_failure_keeps_registration_and_notifies_user(window, monkeypatch) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    active_worker = _Worker()
    window._remove_worker = active_worker
    messages = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, message: messages.append((title, message)),
    )

    window._on_remove_error(path, active_worker, "database busy")

    assert [entry.path for entry in window.config.roots] == [path]
    assert window._remove_worker is None
    assert "設定に残しています" in messages[0][1]


def test_remove_config_save_failure_keeps_registration_and_reports_partial_success(
    window, monkeypatch
) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    active_worker = _Worker()
    window._remove_worker = active_worker
    warnings = []
    information = []
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(
        window.config_manager,
        "save",
        lambda _config: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    monkeypatch.setattr(
        QMessageBox,
        "information",
        lambda _parent, title, message: information.append((title, message)),
    )

    window._on_remove_finished(
        path,
        active_worker,
        {
            "removed": True,
            "files": 12,
            "contents": 4,
            "reclaimable_bytes": 4096,
        },
    )

    assert [entry.path for entry in window.config.roots] == [path]
    assert warnings
    assert "索引データの削除は完了" in warnings[0][1]
    assert "設定に残しています" in warnings[0][1]
    assert not information


def test_remove_rolls_back_registration_when_config_contains_lone_surrogate(
    window, monkeypatch, tmp_path
) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.config.search_history = ["\ud800"]
    window.sidebar.reload_roots()
    active_worker = _Worker()
    window._remove_worker = active_worker
    original_manager = window.config_manager
    warnings = []
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )
    window.config_manager = ConfigManager(tmp_path / "surrogate-config.json")

    try:
        window._on_remove_finished(
            path,
            active_worker,
            {
                "removed": True,
                "files": 12,
                "contents": 4,
                "reclaimable_bytes": 4096,
            },
        )

        assert [entry.path for entry in window.config.roots] == [path]
        assert warnings
        assert "索引データの削除は完了" in warnings[0][1]
        assert "設定に残しています" in warnings[0][1]
    finally:
        window.config.search_history = []
        window.config_manager = original_manager


def test_remove_config_save_failure_during_close_avoids_dialog_and_finishes(
    window, monkeypatch
) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    active_worker = _Worker()
    window._remove_worker = active_worker
    window._close_requested = True
    finished = []
    warnings = []
    monkeypatch.setattr(
        window.config_manager,
        "save",
        lambda _config: (_ for _ in ()).throw(OSError("disk full")),
    )
    monkeypatch.setattr(
        window,
        "_finish_deferred_close",
        lambda: finished.append(True) or True,
    )
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *_args, **_kwargs: warnings.append(True),
    )

    window._on_remove_finished(
        path,
        active_worker,
        {
            "removed": True,
            "files": 12,
            "contents": 4,
            "reclaimable_bytes": 4096,
        },
    )

    assert [entry.path for entry in window.config.roots] == [path]
    assert finished == [True]
    assert not warnings


def test_cancel_button_dispatches_to_active_optimize_worker(window) -> None:
    worker = _Worker()
    window._optimize_worker = worker
    window.sidebar.set_optimizing(True)

    window._cancel_index_operation()

    assert worker.cancelled
    assert not window.sidebar.cancel_btn.isEnabled()
    assert "中止を要求しました" in window.sidebar.index_detail.text()
    requested_text = window.sidebar.index_detail.text()
    window.sidebar.show_optimize_progress({"step": "空き領域を回収中"})
    assert window.sidebar.index_detail.text() == requested_text
    window._optimize_worker = None
    window.sidebar.set_optimizing(False)


def test_cancel_button_dispatches_to_active_remove_worker(window) -> None:
    worker = _Worker()
    window._remove_worker = worker
    window.sidebar.set_removing(True, "C:/registered")

    window._cancel_index_operation()

    assert worker.cancelled
    assert not window.sidebar.cancel_btn.isEnabled()
    assert "索引データの削除" in window.sidebar.index_detail.text()
    window._remove_worker = None
    window.sidebar.set_removing(False)


def test_cancel_button_dispatches_to_duplicate_worker(window) -> None:
    worker = _Worker()
    window._duplicate_worker = worker
    window.sidebar.set_detecting_duplicates(True)

    window._cancel_index_operation()

    assert worker.cancelled
    assert not window.sidebar.cancel_btn.isEnabled()
    assert "重複ファイルの照合" in window.sidebar.index_detail.text()
    window._duplicate_worker = None
    window.sidebar.set_detecting_duplicates(False)


def test_cancel_button_dispatches_to_active_orphan_worker(window) -> None:
    worker = _Worker()
    window._orphan_worker = worker
    window.sidebar.set_removing_orphans(True)

    window._cancel_index_operation()

    assert worker.cancelled
    assert not window.sidebar.cancel_btn.isEnabled()
    assert "存在しない項目の索引削除" in window.sidebar.index_detail.text()
    window._orphan_worker = None
    window.sidebar.set_removing_orphans(False)


def test_orphan_removal_is_blocked_while_another_operation_is_active(window, dialogs) -> None:
    window._refresh_token = _Token()

    window._start_orphan_removal()

    assert window._orphan_worker is None
    assert dialogs.informed
    window._refresh_token = None


def test_orphan_removal_shows_count_and_deletes_on_confirmation(
    window, dialogs, monkeypatch
) -> None:
    calls = []

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            calls.append(dry_run)
            if dry_run:
                return {"cancelled": False, "dry_run": True, "orphans": 3, "skipped_roots": []}
            return {"cancelled": False, "dry_run": False, "deleted": 3}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    dialogs.question_result = QMessageBox.Yes

    window._start_orphan_removal()

    assert calls == [True, False]  # dry-run が先、確認後に本実行
    assert "3 件削除しました" in window.statusBar().currentMessage()
    assert window._orphan_worker is None


def test_orphan_removal_passes_the_confirmed_count_to_the_real_run(
    window, dialogs, monkeypatch
) -> None:
    """Q-37/R1: 本実行は、利用者が確認した件数（dry-run の orphans）を上限として受け取る。"""
    seen = []

    class _Indexer:
        confirmed_orphans = None

        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            seen.append((dry_run, self.confirmed_orphans))
            if dry_run:
                return {"cancelled": False, "dry_run": True, "orphans": 7, "skipped_roots": []}
            return {"cancelled": False, "dry_run": False, "deleted": 7}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    dialogs.question_result = QMessageBox.Yes

    window._start_orphan_removal()

    assert seen == [(True, None), (False, 7)]


def test_orphan_removal_warns_when_more_items_were_found_than_confirmed(
    window, dialogs, monkeypatch
) -> None:
    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            if dry_run:
                return {"cancelled": False, "dry_run": True, "orphans": 3, "skipped_roots": []}
            return {
                "cancelled": False, "dry_run": False, "deleted": 3, "orphans": 9,
                "exceeded_confirmed": True, "interrupted_roots": [],
            }

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    dialogs.question_result = QMessageBox.Yes

    window._start_orphan_removal()

    assert any("確認時より多く" in message for message in dialogs.warned), dialogs.warned
    assert "もう一度確認" in dialogs.warned[-1]


def test_orphan_removal_reports_a_root_that_vanished_during_the_run(
    window, dialogs, monkeypatch
) -> None:
    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            if dry_run:
                return {"cancelled": False, "dry_run": True, "orphans": 3, "skipped_roots": []}
            return {
                "cancelled": False, "dry_run": False, "deleted": 1, "orphans": 1,
                "exceeded_confirmed": False, "interrupted_roots": ["//nas/share"],
            }

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    dialogs.question_result = QMessageBox.Yes

    window._start_orphan_removal()

    assert any("見えなくなった" in message and "//nas/share" in message for message in dialogs.warned), (
        dialogs.warned
    )


def test_orphan_dry_run_mentions_a_root_that_vanished_while_checking(
    window, dialogs, monkeypatch
) -> None:
    asked = []

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            return {
                "cancelled": False, "dry_run": True, "orphans": 2, "skipped_roots": [],
                "interrupted_roots": ["//nas/share"],
            }

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    monkeypatch.setattr(dialogs, "question", lambda *args, **_kwargs: asked.append(args[2]) or QMessageBox.No)

    window._start_orphan_removal()

    assert asked and "見えなくなった" in asked[0] and "//nas/share" in asked[0], asked


def test_orphan_removal_skips_deletion_when_user_declines(window, dialogs, monkeypatch) -> None:
    calls = []

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            calls.append(dry_run)
            return {"cancelled": False, "dry_run": dry_run, "orphans": 3, "skipped_roots": []}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())
    dialogs.question_result = QMessageBox.No

    window._start_orphan_removal()

    assert calls == [True]  # 本実行（dry_run=False）は呼ばれない


def test_orphan_removal_with_no_orphans_skips_the_confirmation_dialog(
    window, dialogs, monkeypatch
) -> None:
    calls = []

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            calls.append(dry_run)
            return {"cancelled": False, "dry_run": dry_run, "orphans": 0, "skipped_roots": []}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    monkeypatch.setattr(window.pool, "start", lambda worker: worker.run())

    def fail_if_asked(*_args, **_kwargs):
        raise AssertionError("0件のときは確認ダイアログを出すべきではない")

    monkeypatch.setattr(dialogs, "question", fail_if_asked)

    window._start_orphan_removal()

    assert calls == [True]
    assert "見つかりませんでした" in window.statusBar().currentMessage()


def test_cancelled_remove_keeps_registration(window, monkeypatch) -> None:
    path = "C:/registered"
    window.config.roots = [RootEntry(path=path, enabled=True)]
    window.sidebar.reload_roots()
    worker = _Worker()
    window._remove_worker = worker
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)

    window._on_remove_cancelled(
        path,
        worker,
        {"cancelled": True, "removed": False, "files": 12},
    )

    assert [entry.path for entry in window.config.roots] == [path]
    assert window._remove_worker is None
    assert "中止しました" in window.statusBar().currentMessage()


def test_optimize_cancelled_reports_space_reclaimed_before_cancellation(
    window, monkeypatch
) -> None:
    window._optimize_worker = _Worker()
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)

    window._on_optimize_cancelled(
        {"cancelled": True, "size_before": 10_000, "size_after": 4_000}
    )

    message = window.statusBar().currentMessage()
    assert "中止しました" in message
    assert "回収しました" in message
    assert window._optimize_worker is None


def test_sidebar_remove_with_index_does_not_mutate_config_before_success(
    qt_app, monkeypatch
) -> None:
    config = AppConfig(roots=[RootEntry(path="C:/registered", enabled=True)])
    sidebar = sidebar_module.Sidebar(config)
    sidebar.root_list.setCurrentRow(0)
    emitted = []
    sidebar.remove_root_requested.connect(lambda path, delete: emitted.append((path, delete)))

    class _FakeMessageBox:
        DestructiveRole = QMessageBox.DestructiveRole
        AcceptRole = QMessageBox.AcceptRole
        RejectRole = QMessageBox.RejectRole

        def __init__(self, _parent) -> None:
            self.both = object()

        def setWindowTitle(self, _title) -> None:  # noqa: N802
            pass

        def setText(self, _text) -> None:  # noqa: N802
            pass

        def addButton(self, text, _role):  # noqa: N802
            if text == "インデックスも削除":
                return self.both
            return object()

        def exec(self) -> None:
            pass

        def clickedButton(self):  # noqa: N802
            return self.both

    monkeypatch.setattr(sidebar_module, "QMessageBox", _FakeMessageBox)

    sidebar._remove_selected()

    assert [entry.path for entry in config.roots] == ["C:/registered"]
    assert emitted == [("C:/registered", True)]
    sidebar.close()
    qt_app.processEvents()


def test_optimize_worker_uses_cancel_token_and_emits_cancelled(monkeypatch) -> None:
    captured = {}

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def optimize_database(self, *, on_progress, cancel):
            captured["cancel"] = cancel
            on_progress({"phase": "optimize", "step": "waiting"})
            return {"cancelled": cancel.is_cancelled(), "size_before": 10, "size_after": 10}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexOptimizeWorker("index.sqlite")
    cancelled = []
    worker.signals.cancelled.connect(cancelled.append)

    worker.cancel()
    worker.run()

    assert captured["cancel"].is_cancelled()
    assert cancelled == [{"cancelled": True, "size_before": 10, "size_after": 10}]


def test_orphan_worker_passes_dry_run_flag_and_reports_progress(monkeypatch) -> None:
    captured = {}

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            captured["dry_run"] = dry_run
            captured["cancel"] = cancel
            on_progress({"phase": "orphan", "root": "C:/a", "done": 1, "total": 2, "current": "x"})
            return {"cancelled": False, "dry_run": dry_run, "checked": 2, "orphans": 1, "deleted": 0}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexOrphanRemoveWorker("index.sqlite", dry_run=True)
    progress = []
    finished = []
    worker.signals.progress.connect(progress.append)
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert captured["dry_run"] is True
    assert captured["cancel"] is worker.token
    assert progress == [
        {"phase": "orphan", "root": "C:/a", "done": 1, "total": 2, "current": "x"}
    ]
    assert finished == [
        {"cancelled": False, "dry_run": True, "checked": 2, "orphans": 1, "deleted": 0}
    ]


def test_orphan_worker_cancel_reaches_the_indexer(monkeypatch) -> None:
    captured = {}

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            captured["cancel"] = cancel
            return {"cancelled": cancel.is_cancelled(), "dry_run": dry_run, "deleted": 0}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexOrphanRemoveWorker("index.sqlite")
    finished = []
    worker.signals.finished.connect(finished.append)

    worker.cancel()
    worker.run()

    assert captured["cancel"].is_cancelled()
    assert finished == [{"cancelled": True, "dry_run": False, "deleted": 0}]


def test_orphan_worker_emits_error_on_exception(monkeypatch) -> None:
    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_orphans(self, *, dry_run, cancel, on_progress):
            raise RuntimeError("boom")

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexOrphanRemoveWorker("index.sqlite")
    errors = []
    worker.signals.error.connect(errors.append)

    worker.run()

    assert errors == ["boom"]


def test_remove_worker_reports_indexer_result(monkeypatch) -> None:
    result = {
        "removed": True,
        "files": 3,
        "contents": 2,
        "size_before": 100,
        "size_after": 90,
        "reclaimable_bytes": 10,
    }

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_root(self, path, *, cancel, on_progress):
            assert path == "C:/registered"
            assert cancel is not None
            on_progress({"phase": "remove", "root": path, "current": "deleting"})
            return result

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexRemoveWorker("index.sqlite", "C:/registered")
    finished = []
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert finished == [result]


def test_bulk_remove_worker_removes_selected_roots_in_order(monkeypatch) -> None:
    calls = []

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def remove_root(self, path, *, cancel, on_progress):
            calls.append(path)
            on_progress({"phase": "remove", "root": path, "current": "deleting"})
            return {"removed": True, "files": 2, "contents": 1}

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexBulkRemoveWorker("index.sqlite", ["C:/alpha", "C:/beta"])
    progress = []
    finished = []
    worker.signals.progress.connect(progress.append)
    worker.signals.finished.connect(finished.append)

    worker.run()

    assert calls == ["C:/alpha", "C:/beta"]
    assert [item["root_index"] for item in progress] == [1, 2]
    assert all(item["root_total"] == 2 for item in progress)
    assert finished == [[
        {"removed": True, "files": 2, "contents": 1},
        {"removed": True, "files": 2, "contents": 1},
    ]]


def test_bulk_index_data_deletion_keeps_registered_roots(window, monkeypatch) -> None:
    window.config.roots = [RootEntry(path="C:/alpha"), RootEntry(path="C:/beta")]
    worker = _Worker()
    window._remove_worker = worker
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(window, "_invalidate_search", lambda **_kwargs: None)
    monkeypatch.setattr(main_window.QMessageBox, "information", lambda *_args: None)

    window._on_index_data_delete_finished(
        worker,
        [{"removed": True, "files": 3, "contents": 2, "reclaimable_bytes": 10}],
    )

    assert [entry.path for entry in window.config.roots] == ["C:/alpha", "C:/beta"]
    assert window._remove_worker is None
    assert "登録フォルダの設定と実際のファイル・フォルダは残っています" in window.statusBar().currentMessage()


def test_live_search_worker_snapshots_mutable_settings(monkeypatch) -> None:
    config = AppConfig()
    config.search.ext_filter_enabled = True
    config.search.ext_filter = ["txt"]
    config.search.max_results = 123
    config.search.live_workers = 2
    config.search.include_hidden = False
    config.search.excluded_dirs = ["old-excluded"]
    roots = ["C:/registered"]
    captured = {}

    class _LiveSearchService:
        def search(
            self,
            service_roots,
            _predicate,
            *,
            ext_filter,
            max_results,
            workers,
            include_hidden,
            excluded_dirs,
            name_target,
            cancel,
            on_batch,
            on_progress,
        ):
            captured.update(
                {
                    "roots": list(service_roots),
                    "ext_filter": ext_filter,
                    "max_results": max_results,
                    "workers": workers,
                    "include_hidden": include_hidden,
                    "excluded_dirs": list(excluded_dirs),
                }
            )
            return SimpleNamespace()

    monkeypatch.setattr(workers, "LiveSearchService", _LiveSearchService)
    worker = workers.LiveSearchWorker(roots, lambda _name: True, config, _Token())
    roots.append("C:/late-root")
    config.search.ext_filter.append("pdf")
    config.search.max_results = 999
    config.search.live_workers = 8
    config.search.include_hidden = True
    config.search.excluded_dirs.append("new-excluded")

    worker.run()

    assert captured == {
        "roots": ["C:/registered"],
        "ext_filter": {"txt"},
        "max_results": 123,
        "workers": 2,
        "include_hidden": False,
        "excluded_dirs": ["old-excluded"],
    }


def test_refresh_worker_snapshots_mutable_settings(monkeypatch) -> None:
    config = AppConfig()
    config.search.excluded_dirs = ["old-excluded"]
    config.index.content_extensions = ["txt"]
    captured = {}

    class _Indexer:
        def __init__(self, _db_path) -> None:
            pass

        def refresh(
            self,
            roots,
            search_settings,
            index_settings,
            *,
            content_enabled,
            cancel,
            on_progress,
        ):
            captured["roots"] = roots
            captured["excluded"] = list(search_settings.excluded_dirs)
            captured["extensions"] = list(index_settings.content_extensions)
            captured["optimize_fts"] = index_settings.optimize_fts_after_update
            return []

    monkeypatch.setattr(workers, "Indexer", _Indexer)
    worker = workers.IndexRefreshWorker(
        "index.sqlite",
        ["C:/registered"],
        config,
        content_enabled=True,
        token=_Token(),
    )
    config.search.excluded_dirs = ["new-excluded"]
    config.index.content_extensions = ["pdf"]
    config.index.optimize_fts_after_update = True

    worker.run()

    assert captured == {
        "roots": ["C:/registered"],
        "excluded": ["old-excluded"],
        "extensions": ["txt"],
        "optimize_fts": False,
    }


def test_snippet_worker_uses_the_exact_index_hit(monkeypatch) -> None:
    hit = _hit("overlap.txt")
    hit.source_root_id = 12
    hit.source_file_id = 34
    captured = []

    class _SearchService:
        def __init__(self, _db_path) -> None:
            pass

        def content_text(self, source):
            captured.append(source)
            return "matching text"

    monkeypatch.setattr(workers, "IndexSearchService", _SearchService)
    worker = workers.SnippetWorker(1, "index.sqlite", hit, ["matching"], 20)

    worker.run()

    assert captured == [hit]


def test_clearing_selection_invalidates_late_snippet_result(window) -> None:
    window._current_content_parsed = parse_query("matching")
    worker = _Worker()
    request_id = window._snippet_req
    window._snippet_worker = worker
    window._snippet_workers.add(worker)
    window.snippet_host.setVisible(True)

    window._on_selection_changed()

    assert window._snippet_req == request_id + 1
    assert window._snippet_worker is None
    assert worker in window._snippet_workers
    assert window.snippet_host.isHidden()

    window._on_snippets(
        worker,
        request_id,
        [SimpleNamespace(html="<mark>stale</mark>")],
    )

    assert window.snippet_host.isHidden()
    assert worker not in window._snippet_workers


def test_clearing_content_query_and_researching_invalidates_late_snippet_result(
    window,
) -> None:
    """W3c: モード切替の廃止後も、内容欄をクリアして再検索するとスニペットは無効化される。"""
    window._current_content_parsed = parse_query("matching")
    worker = _Worker()
    request_id = window._snippet_req
    window._snippet_worker = worker
    window._snippet_workers.add(worker)
    window.snippet_host.setVisible(True)

    window._execute_search()

    assert window._snippet_req == request_id + 1
    assert window._snippet_worker is None
    assert worker in window._snippet_workers
    assert window.snippet_host.isHidden()

    window._on_snippets(
        worker,
        request_id,
        [SimpleNamespace(html="<mark>stale</mark>")],
    )

    assert window.snippet_host.isHidden()
    assert worker not in window._snippet_workers


def test_close_is_deferred_while_remove_or_optimize_is_active(window) -> None:
    class _CloseEvent:
        def __init__(self) -> None:
            self.ignored = False

        def ignore(self) -> None:
            self.ignored = True

    remove_event = _CloseEvent()
    window._remove_worker = _Worker()
    window.closeEvent(remove_event)
    assert remove_event.ignored
    assert window._remove_worker.cancelled
    assert "安全な終了後" in window.statusBar().currentMessage()

    window._remove_worker = None
    optimize_worker = _Worker()
    window._optimize_worker = optimize_worker
    optimize_event = _CloseEvent()
    window.closeEvent(optimize_event)
    assert optimize_event.ignored
    assert optimize_worker.cancelled
    assert "安全な終了後" in window.statusBar().currentMessage()
    window._optimize_worker = None
    window.sidebar.set_optimizing(False)


# --------------------------------------------------- 登録フォルダの並べ替え --
def _reorder_sidebar(qt_app, paths: list[str]):
    config = AppConfig(roots=[RootEntry(path=p, enabled=True) for p in paths])
    return sidebar_module.Sidebar(config), config


def test_add_root_rejects_noncanonical_legacy_duplicate(
    qt_app, tmp_path, monkeypatch
) -> None:
    canonical = os.path.normpath(str(tmp_path / "legacy-root"))
    legacy = os.path.join(canonical, ".")
    sidebar, config = _reorder_sidebar(qt_app, [legacy])
    changed = []
    sidebar.roots_changed.connect(lambda: changed.append(True))
    monkeypatch.setattr(
        sidebar_module.QFileDialog,
        "getExistingDirectory",
        lambda *_args, **_kwargs: canonical,
    )

    sidebar._add_root()

    assert [entry.path for entry in config.roots] == [legacy]
    assert changed == []
    sidebar.close()
    qt_app.processEvents()


def test_edit_root_rejects_noncanonical_legacy_duplicate(
    qt_app, tmp_path, monkeypatch
) -> None:
    canonical = os.path.normpath(str(tmp_path / "legacy-root"))
    legacy = os.path.join(canonical, ".")
    other = os.path.normpath(str(tmp_path / "other-root"))
    sidebar, config = _reorder_sidebar(qt_app, [legacy, other])
    sidebar.root_list.setCurrentRow(1)
    warnings = []
    removed = []
    changed = []
    sidebar.remove_root_requested.connect(
        lambda path, delete_index: removed.append((path, delete_index))
    )
    sidebar.roots_changed.connect(lambda: changed.append(True))

    class _AcceptedRootEditDialog:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def exec(self) -> int:
            return sidebar_module.QDialog.Accepted

        def values(self) -> tuple[str, str]:
            return "", canonical

    monkeypatch.setattr(sidebar_module, "RootEditDialog", _AcceptedRootEditDialog)
    monkeypatch.setattr(
        sidebar_module.QMessageBox,
        "warning",
        lambda *_args, **_kwargs: warnings.append(True),
    )

    sidebar._edit_selected()

    assert [entry.path for entry in config.roots] == [legacy, other]
    assert warnings == [True]
    assert removed == []
    assert changed == []
    sidebar.close()
    qt_app.processEvents()


def test_move_buttons_reorder_registered_roots_and_keep_selection(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b", "C:/c"])
    changed = []
    sidebar.roots_changed.connect(lambda: changed.append(True))

    sidebar.root_list.setCurrentRow(2)
    sidebar._move_selected(-1)

    assert [e.path for e in config.roots] == ["C:/a", "C:/c", "C:/b"]
    assert sidebar.root_list.currentRow() == 1
    assert [
        sidebar.root_list.item(i).data(sidebar_module.PATH_ROLE)
        for i in range(sidebar.root_list.count())
    ] == ["C:/a", "C:/c", "C:/b"]
    assert changed  # 設定保存のために通知される
    sidebar.close()
    qt_app.processEvents()


def test_move_at_the_list_boundaries_changes_nothing(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b"])

    sidebar.root_list.setCurrentRow(0)
    sidebar._move_selected(-1)
    sidebar.root_list.setCurrentRow(1)
    sidebar._move_selected(1)

    assert [e.path for e in config.roots] == ["C:/a", "C:/b"]
    sidebar.close()
    qt_app.processEvents()


def test_move_without_selection_is_ignored(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b"])
    sidebar.root_list.setCurrentRow(-1)

    sidebar._move_selected(1)

    assert [e.path for e in config.roots] == ["C:/a", "C:/b"]
    sidebar.close()
    qt_app.processEvents()


def test_dragged_list_order_is_written_back_to_the_config(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b", "C:/c"])

    moved = sidebar.root_list.takeItem(0)  # QListWidget の内部移動と同じ操作
    sidebar.root_list.insertItem(2, moved)
    sidebar.root_list.order_changed.emit()

    assert [e.path for e in config.roots] == ["C:/b", "C:/c", "C:/a"]
    sidebar.close()
    qt_app.processEvents()


def test_cancelled_drag_does_not_emit_a_config_change(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b"])
    changed = []
    sidebar.roots_changed.connect(lambda: changed.append(True))

    sidebar.root_list.order_changed.emit()  # 並びが変わらないドロップ

    assert changed == []
    assert [e.path for e in config.roots] == ["C:/a", "C:/b"]
    sidebar.close()
    qt_app.processEvents()


def test_reordering_keeps_each_check_state_with_its_own_folder(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b", "C:/c"])
    config.roots[0].enabled = False
    sidebar.reload_roots()

    sidebar.root_list.setCurrentRow(0)
    sidebar._move_selected(1)

    assert [(e.path, e.enabled) for e in config.roots] == [
        ("C:/b", True),
        ("C:/a", False),
        ("C:/c", True),
    ]
    states = {
        sidebar.root_list.item(i).data(sidebar_module.PATH_ROLE):
            sidebar.root_list.item(i).checkState()
        for i in range(sidebar.root_list.count())
    }
    assert states["C:/a"] == Qt.Unchecked
    assert states["C:/b"] == Qt.Checked
    sidebar.close()
    qt_app.processEvents()


def test_toggling_after_a_reorder_updates_the_folder_that_was_clicked(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b", "C:/c"])
    sidebar.root_list.setCurrentRow(0)
    sidebar._move_selected(1)  # -> b, a, c

    sidebar.root_list.item(0).setCheckState(Qt.Unchecked)

    assert [(e.path, e.enabled) for e in config.roots] == [
        ("C:/b", False),
        ("C:/a", True),
        ("C:/c", True),
    ]
    sidebar.close()
    qt_app.processEvents()


def test_scan_order_follows_the_saved_folder_order(qt_app) -> None:
    sidebar, config = _reorder_sidebar(qt_app, ["C:/a", "C:/b", "C:/c"])
    config.roots[1].enabled = False
    sidebar.reload_roots()
    sidebar.root_list.setCurrentRow(2)
    sidebar._move_selected(-1)  # -> a, c, b(無効)

    requested = []
    sidebar.index_refresh_requested.connect(
        lambda roots, content: requested.append(list(roots))
    )
    sidebar.request_refresh()

    assert sidebar.enabled_roots() == ["C:/a", "C:/c"]
    assert requested == [["C:/a", "C:/c"]]
    sidebar.close()
    qt_app.processEvents()


def test_reordering_is_disabled_while_the_index_is_busy(qt_app) -> None:
    sidebar, _config = _reorder_sidebar(qt_app, ["C:/a", "C:/b"])

    sidebar.set_index_operation("refresh")
    assert not sidebar.move_up_btn.isEnabled()
    assert not sidebar.move_down_btn.isEnabled()

    sidebar.set_index_operation(None)
    assert sidebar.move_up_btn.isEnabled()
    assert sidebar.move_down_btn.isEnabled()
    sidebar.close()
    qt_app.processEvents()


def test_refresh_hides_maintenance_actions_until_it_finishes(qt_app) -> None:
    sidebar, _config = _reorder_sidebar(qt_app, ["C:/a"])

    assert not sidebar.maintenance_actions.isHidden()
    sidebar.set_index_operation("refresh")
    assert sidebar.maintenance_actions.isHidden()
    sidebar.set_index_operation(None)
    assert not sidebar.maintenance_actions.isHidden()

    sidebar.close()
    qt_app.processEvents()


# ------------------------------------------- メインメニュー・ウィンドウサイズ --
def test_main_menu_exposes_the_expected_top_level_menus(window) -> None:
    titles = [action.text() for action in window.menuBar().actions()]
    assert titles == ["ファイル(&F)", "編集(&E)", "表示(&V)", "ツール(&T)", "ヘルプ(&H)"]
    assert [action.text() for action in window.edit_menu.actions()] == ["選択した索引データを削除..."]


def test_window_size_menu_lists_every_preset(window) -> None:
    labels = [action.text() for action in window.window_size_menu.actions()]
    assert len(labels) == len(window_presets.WINDOW_PRESETS)
    assert labels == [preset.label for preset in window_presets.WINDOW_PRESETS]


def test_sidebar_toggle_button_and_menu_action_stay_in_sync(window) -> None:
    assert window.act_toggle_sidebar.isChecked()

    window.sidebar_toggle.click()
    assert not window.act_toggle_sidebar.isChecked()
    assert window.sidebar.isHidden()

    window.sidebar_toggle.click()
    assert window.act_toggle_sidebar.isChecked()
    assert not window.sidebar.isHidden()


def test_applying_a_preset_resizes_within_the_screen_and_persists(window, monkeypatch) -> None:
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (1920, 1080))
    preset = window_presets.preset_by_key("16x9_small")

    window._apply_window_preset(preset)

    assert (window.size().width(), window.size().height()) == (1280, 720)
    assert (window.config.ui.window_width, window.config.ui.window_height) == (1280, 720)
    assert "1280×720" in window.statusBar().currentMessage()


def test_preset_larger_than_the_screen_is_shrunk_to_fit(window, monkeypatch) -> None:
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (1366, 768))
    preset = window_presets.preset_by_key("16x9_large")

    window._apply_window_preset(preset)

    assert window.size().width() <= 1366
    assert window.size().height() <= 768
    assert "調整" in window.statusBar().currentMessage()


def test_saved_window_size_is_restored_within_the_current_screen(
    qt_app, monkeypatch, tmp_path
) -> None:
    manager = _ConfigManager()
    manager.config.ui.window_width = 1600
    manager.config.ui.window_height = 900
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (1920, 1080))

    widget = main_window.MainWindow()

    assert (widget.size().width(), widget.size().height()) == (1600, 900)
    widget.close()
    qt_app.processEvents()


def test_saved_arbitrary_window_size_is_normalized_to_an_allowed_aspect(
    qt_app, monkeypatch, tmp_path
) -> None:
    manager = _ConfigManager()
    manager.config.ui.window_width = 1280
    manager.config.ui.window_height = 820
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (1920, 1080))

    widget = main_window.MainWindow()

    assert (widget.size().width(), widget.size().height()) == (1280, 720)
    widget.close()
    qt_app.processEvents()


def test_manual_resize_keeps_the_current_allowed_aspect(window) -> None:
    window.resize(1100, 780)

    window._save_config_silent()

    assert (window.config.ui.window_width, window.config.ui.window_height) == (1100, 619)


def test_manual_resize_keeps_a_4x3_preset_aspect(window, monkeypatch) -> None:
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (1920, 1080))
    window._apply_window_preset(window_presets.preset_by_key("4x3_small"))

    window.resize(1100, 760)

    assert (window.size().width(), window.size().height()) == (1100, 825)


def test_dragging_only_the_height_handle_resizes_instead_of_snapping_back(window) -> None:
    """レビュー指摘の再現（P2）: 上下の枠だけをドラッグすると幅は変わらず
    高さだけが変化する。幅基準の丸めは常に元の高さを再計算してしまうため、
    このケースでは高さを基準に幅を導く必要がある。"""
    window._window_aspect = "16:9"
    window.resize(1280, 720)
    old_size = window.size()
    assert (old_size.width(), old_size.height()) == (1280, 720)

    new_size = QSize(old_size.width(), 900)  # 幅は不変、高さだけドラッグで変更
    window.resizeEvent(QResizeEvent(new_size, old_size))

    assert window.size().height() == 900
    assert window.size().width() == round(900 * 16 / 9)


def test_menu_refresh_without_enabled_roots_explains_instead_of_starting(
    window, monkeypatch
) -> None:
    shown = []
    monkeypatch.setattr(
        main_window.QMessageBox,
        "information",
        lambda *args, **kwargs: shown.append(args[2]),
    )
    started = []
    monkeypatch.setattr(window.sidebar, "request_refresh", lambda: started.append(True))

    window._menu_refresh_index()

    assert started == []
    assert shown and "チェック" in shown[0]


def test_quit_action_closes_the_window(qt_app, monkeypatch, tmp_path) -> None:
    manager = _ConfigManager()
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    widget = main_window.MainWindow()
    widget.show()
    qt_app.processEvents()
    assert widget.isVisible()

    widget.act_quit.trigger()
    qt_app.processEvents()

    assert not widget.isVisible()


def test_preset_shrinks_without_distorting_aspect_ratio_at_the_screen_edge(
    window, monkeypatch
) -> None:
    """レビュー指摘の再現: 800x600 の作業領域に 16:9 小(1280x720)を適用する。"""
    monkeypatch.setattr(main_window.MainWindow, "_available_screen_size", lambda _self: (800, 600))
    preset = window_presets.preset_by_key("16x9_small")

    window._apply_window_preset(preset)

    assert (window.size().width(), window.size().height()) == (800, 450)


def test_applying_a_preset_repositions_a_window_that_would_go_off_screen(
    window, monkeypatch
) -> None:
    """右下寄りに置かれたウィンドウへ大きいプリセットを適用しても画面内に収まる。"""
    available = QRect(0, 0, 1920, 1080)
    monkeypatch.setattr(
        main_window.MainWindow, "_available_geometry", lambda _self: available
    )
    monkeypatch.setattr(
        main_window.MainWindow,
        "_available_screen_size",
        lambda _self: (available.width(), available.height()),
    )
    window.resize(400, 300)
    window.move(1800, 1000)  # 右下の隅、大きいプリセットを当てると画面外へはみ出す位置
    preset = window_presets.preset_by_key("16x9_large")

    window._apply_window_preset(preset)

    frame = window.frameGeometry()
    assert available.contains(frame), (frame, available)


# ----------------------------------------------- 保存検索・お気に入り (D-16/17) --
class _FakeInputDialog:
    text_result = ("", False)

    @staticmethod
    def getText(*_args, **_kwargs):  # noqa: N802
        return _FakeInputDialog.text_result


class _FakeMessageBox:
    Yes, No = QMessageBox.Yes, QMessageBox.No
    question_result = QMessageBox.Yes

    def __init__(self) -> None:
        raise AssertionError("instantiation is not expected in these tests")

    @staticmethod
    def question(*_args, **_kwargs):
        return _FakeMessageBox.question_result

    @staticmethod
    def information(*args, **_kwargs):
        _FakeMessageBox.informed.append(args[2])

    @staticmethod
    def warning(*args, **_kwargs):
        _FakeMessageBox.warned.append(args[2])


@pytest.fixture
def dialogs(monkeypatch):
    """確認・入力ダイアログを、決まった答えで置き換える。

    `QInputDialog` は `sidebar.py` では使われなくなった（`W10` で保存検索を
    削除した際にその唯一の利用箇所も消えた）ため、`main_window` にだけ当てる。
    `QMessageBox` は両方のモジュールが使うため両方に当てる。
    """
    _FakeMessageBox.informed = []
    _FakeMessageBox.warned = []
    _FakeMessageBox.question_result = QMessageBox.Yes
    _FakeInputDialog.text_result = ("", False)
    monkeypatch.setattr(main_window, "QInputDialog", _FakeInputDialog)
    for module in (sidebar_module, main_window):
        monkeypatch.setattr(module, "QMessageBox", _FakeMessageBox)
    return _FakeMessageBox


def test_fts_optimize_after_refresh_is_opt_in_and_persisted(window) -> None:
    sidebar = window.sidebar

    assert not sidebar.fts_optimize_check.isChecked()
    sidebar.fts_optimize_check.click()

    assert window.config.index.optimize_fts_after_update is True


def test_stored_extension_filter_is_not_wiped_when_the_sidebar_loads(qt_app) -> None:
    """復元中の toggled が、保存済みの拡張子を設定から消さないこと。"""
    config = AppConfig()
    config.search.ext_filter_enabled = True
    config.search.ext_filter = ["txt", "pdf"]

    sidebar = sidebar_module.Sidebar(config)

    assert config.search.ext_filter == ["txt", "pdf"]
    assert config.search.ext_filter_enabled is True
    assert sidebar.filter_buttons["txt"].isChecked()
    assert sidebar.filter_buttons["pdf"].isChecked()
    sidebar.close()
    qt_app.processEvents()


def test_extension_filter_buttons_toggle_and_clear_the_filter(qt_app) -> None:
    sidebar = sidebar_module.Sidebar(AppConfig())

    sidebar.filter_buttons["pdf"].click()
    sidebar.filter_buttons["txt"].click()

    assert sidebar.config.search.ext_filter_enabled is True
    assert sidebar.current_ext_filter() == {"pdf", "txt"}

    sidebar.filter_all_off_btn.click()

    assert sidebar.config.search.ext_filter_enabled is False
    assert sidebar.current_ext_filter() is None
    assert not sidebar.filter_buttons["pdf"].isChecked()
    assert not sidebar.filter_buttons["txt"].isChecked()
    sidebar.close()
    qt_app.processEvents()


def test_index_data_delete_dialog_selects_and_clears_every_root(qt_app) -> None:
    roots = [RootEntry(path="C:/alpha"), RootEntry(path="C:/beta")]
    dialog = main_window.IndexDataDeleteDialog(roots)

    assert dialog.selected_paths() == []
    assert not dialog.delete_button.isEnabled()

    dialog._set_all_checked(True)
    assert dialog.selected_paths() == ["C:/alpha", "C:/beta"]
    assert dialog.delete_button.isEnabled()

    dialog._set_all_checked(False)
    assert dialog.selected_paths() == []
    assert not dialog.delete_button.isEnabled()
    dialog.close()
    qt_app.processEvents()


def test_lone_surrogate_save_failure_is_reported_without_escaping_ui(
    window, tmp_path
) -> None:
    original_manager = window.config_manager
    window.config_manager = ConfigManager(tmp_path / "surrogate-config.json")
    window.config.search_history = ["\ud800"]

    try:
        assert window._save_config_silent() is False
        assert window._last_config_save_ok is False
        assert "設定を保存できませんでした" in window.error_label.text()
    finally:
        window.config.search_history = []
        window.config_manager = original_manager


def test_a_failed_open_is_reported_instead_of_being_swallowed(window, monkeypatch) -> None:
    monkeypatch.setattr(main_window.QDesktopServices, "openUrl", lambda _url: False)

    window._open_path("C:/gone/missing.txt")

    assert "開けませんでした" in window.statusBar().currentMessage()


def test_incompleteness_notices_reach_the_status_bar(window) -> None:
    """`status=="done"` の summary.message を捨てると、不完全さが利用者に届かない。"""
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/registered"]
    window._refresh_worker = worker
    summary = SimpleNamespace(
        status="done",
        file_count=10,
        error_count=0,
        message="タグの補完に未処理が残りました（タグ絞り込みの結果は不完全な可能性があります）",
    )

    window._on_refresh_finished(worker, [summary])

    message = window.statusBar().currentMessage()
    assert "インデックス更新完了" in message
    assert "タグの補完に未処理が残りました" in message


def test_notice_from_a_completed_root_is_not_hidden_by_another_root_error(window) -> None:
    """混在結果でも、完了ルートの不完全なタグ絞り込みを隠さない。"""
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/done", "C:/error"]
    window._refresh_worker = worker
    summaries = [
        SimpleNamespace(
            status="done", file_count=10, error_count=0,
            message="タグの補完に未処理が残りました（タグ絞り込みの結果は不完全な可能性があります）",
        ),
        SimpleNamespace(status="error", file_count=0, error_count=0, message="disk full"),
    ]

    window._on_refresh_finished(worker, summaries)

    message = window.statusBar().currentMessage()
    assert "インデックス更新でエラー: disk full" in message
    assert "タグの補完に未処理が残りました" in message


def test_identical_notices_from_multiple_roots_are_not_repeated(window) -> None:
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/a", "C:/b"]
    window._refresh_worker = worker
    note = "内容索引に未処理が残りました（内容検索の結果は不完全な可能性があります）"
    summaries = [
        SimpleNamespace(status="done", file_count=5, error_count=0, message=note),
        SimpleNamespace(status="done", file_count=5, error_count=0, message=note),
    ]

    window._on_refresh_finished(worker, summaries)

    assert window.statusBar().currentMessage().count("内容索引に未処理") == 1


def test_multiple_root_errors_are_counted_in_the_status_bar(window) -> None:
    """Q-41/R5: エラーが複数あっても先頭の1件だけにせず、ほかの件数も知らせる。"""
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/a", "C:/b", "C:/c"]
    window._refresh_worker = worker
    summaries = [
        SimpleNamespace(status="error", file_count=0, error_count=0, message="disk full"),
        SimpleNamespace(status="error", file_count=0, error_count=0, message="locked"),
        SimpleNamespace(status="done", file_count=3, error_count=0, message=""),
    ]

    window._on_refresh_finished(worker, summaries)

    message = window.statusBar().currentMessage()
    assert "インデックス更新でエラー: disk full" in message
    assert "ほか 1 件" in message


def test_unprocessed_roots_are_reported_when_the_refresh_was_not_cancelled(window) -> None:
    """Q-41/R5: 中止でないのに結果が要求より少ないときは、処理されなかったフォルダ数を知らせる。"""
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/a", "C:/b", "C:/c"]
    window._refresh_worker = worker
    summaries = [SimpleNamespace(status="done", file_count=3, error_count=0, message="")]

    window._on_refresh_finished(worker, summaries)

    message = window.statusBar().currentMessage()
    assert "2 フォルダは処理されませんでした" in message


def test_clean_refresh_reports_no_notice(window) -> None:
    worker = _Worker()
    worker.token = _Token()
    worker.roots = ["C:/registered"]
    window._refresh_worker = worker
    summary = SimpleNamespace(status="done", file_count=10, error_count=0, message="")

    window._on_refresh_finished(worker, [summary])

    message = window.statusBar().currentMessage()
    assert "インデックス更新完了: 1 フォルダ / 10 ファイル" in message
    assert "（" not in message


def test_sidebar_renders_the_tag_backfill_phase(window) -> None:
    """`phase="tag"` を描画できないと、進捗を出しても UI は停止して見えたまま。"""
    panel = window.sidebar.progress_panel
    window.sidebar.show_index_progress(
        {"phase": "write", "root": "C:/data", "done": 10, "total": 10,
         "current": "ファイル一覧をDBへ反映中..."}
    )
    window.sidebar.show_index_progress(
        {"phase": "tag", "root": "C:/data", "done": 20_000, "total": 30_000,
         "current": "タグを補完中..."}
    )

    tag_detail = panel.detail_text("tag")
    assert "タグを補完中" in tag_detail
    assert "20,000 / 30,000" in tag_detail
    # write フェーズは自分専用の行を持つため、tag の更新後も表示が残る（W1）。
    assert "DBへ反映中: 10 / 10" in panel.detail_text("write")


def test_open_log_folder_opens_the_configured_directory(window, monkeypatch, tmp_path) -> None:
    log_folder = tmp_path / "log"
    log_folder.mkdir()
    monkeypatch.setattr(main_window, "log_dir", lambda: log_folder)
    opened = []
    monkeypatch.setattr(
        main_window.QDesktopServices, "openUrl", lambda url: opened.append(url) or True
    )

    window._open_log_folder()

    assert len(opened) == 1
    assert os.path.normcase(opened[0].toLocalFile()) == os.path.normcase(str(log_folder))


def test_open_log_folder_prefers_the_actual_log_file_over_a_recomputed_preferred_dir(
    window, monkeypatch, tmp_path
) -> None:
    """フォールバック発生時に開くべきは実際に使われた場所で、log_dir()の再計算先ではない。"""
    preferred = tmp_path / "preferred"
    preferred.mkdir()
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    monkeypatch.setattr(main_window, "log_dir", lambda: preferred)
    window._log_file_path = fallback / "20260101_000000.log"
    opened = []
    monkeypatch.setattr(
        main_window.QDesktopServices, "openUrl", lambda url: opened.append(url) or True
    )

    window._open_log_folder()

    assert len(opened) == 1
    assert os.path.normcase(opened[0].toLocalFile()) == os.path.normcase(str(fallback))


def test_open_log_folder_reports_when_missing_instead_of_silently_failing(
    window, monkeypatch, tmp_path
) -> None:
    """ログフォルダがまだ作られていない場合に、黙って何もしないのではなく伝える。"""
    missing = tmp_path / "not-created-yet"
    monkeypatch.setattr(main_window, "log_dir", lambda: missing)

    window._open_log_folder()

    message = window.statusBar().currentMessage()
    assert "ログフォルダを開けませんでした" in message
    assert str(missing) in message


def test_help_opens_modeless_and_does_not_block_the_window(window) -> None:
    """`.exec()` はモーダルループへ入り本体を止める。`.show()` を使うこと。"""
    window._open_help()

    assert window._help_dialog is not None
    assert not window._help_dialog.isModal()
    # モーダルなら isEnabled() は本体側で False になる（Qt のモーダル実装）。
    assert window.isEnabled()


def test_help_reuses_the_same_instance_instead_of_opening_twice(window) -> None:
    window._open_help()
    first = window._help_dialog

    window._open_help()

    assert window._help_dialog is first


def test_help_dialog_resets_after_being_closed(window) -> None:
    window._open_help()
    dialog = window._help_dialog

    dialog.close()

    assert window._help_dialog is None

    window._open_help()
    assert window._help_dialog is not None
    assert window._help_dialog is not dialog


def test_new_language_extensions_are_available_as_filter_buttons(qt_app) -> None:
    """COBOL/C/C++/C#/Java 等の新規拡張子ボタンが名前検索の絞り込みに使える。"""
    sidebar = sidebar_module.Sidebar(AppConfig())

    for extension in ("cob", "cbl", "c", "cpp", "cs", "java"):
        assert extension in sidebar.filter_buttons, extension

    sidebar.filter_buttons["java"].click()

    assert sidebar.current_ext_filter() == {"java"}
    sidebar.close()
    qt_app.processEvents()


def test_content_unsupported_extension_tooltip_says_so_without_disabling(qt_app) -> None:
    """`.doc` 等は内容検索非対応だが、無効化はせず名前検索では使えることを示す。"""
    sidebar = sidebar_module.Sidebar(AppConfig())

    doc_button = sidebar.filter_buttons["doc"]
    assert doc_button.isEnabled()
    assert "内容検索には対応していません" in doc_button.toolTip()

    java_button = sidebar.filter_buttons["java"]
    assert "内容検索には対応していません" not in java_button.toolTip()
    sidebar.close()
    qt_app.processEvents()


def test_new_extension_presets_apply_the_expected_filters(qt_app) -> None:
    sidebar = sidebar_module.Sidebar(AppConfig())

    sidebar._apply_preset(sidebar_module.EXT_PRESETS["COBOL"])
    assert sidebar.current_ext_filter() == {"cob", "cbl", "cpy"}

    sidebar._apply_preset(sidebar_module.EXT_PRESETS["C/C++"])
    assert sidebar.current_ext_filter() == {"c", "h", "cpp", "cc", "cxx", "hpp"}

    sidebar._apply_preset(sidebar_module.EXT_PRESETS[".NET/Java"])
    assert sidebar.current_ext_filter() == {"cs", "java"}
    sidebar.close()
    qt_app.processEvents()


def test_filter_tab_does_not_set_the_window_minimum_height(window, qt_app) -> None:
    """Q-23: 拡張子ボタンの格子（85 個、4 列）がフィルタタブの最小高を決め、
    ウィンドウ全体の高さの下限（925px）を押し上げていた。格子はスクロールさせ、
    フィルタタブの最小高をほかのタブ以下に収める。"""
    window.show()
    qt_app.processEvents()
    tabs = window.sidebar.tabs
    heights = {
        tabs.tabText(index): tabs.widget(index).minimumSizeHint().height()
        for index in range(tabs.count())
    }
    filter_height = heights.pop("フィルタ")

    assert filter_height <= max(heights.values()), (filter_height, heights)
    # 全ボタンは引き続きフィルタタブの中にあり、スクロールで届く。
    labels = [tabs.tabText(index) for index in range(tabs.count())]
    page = tabs.widget(labels.index("フィルタ"))
    assert all(page.isAncestorOf(button) for button in window.sidebar.filter_buttons.values())


def test_filter_presets_fit_their_labels_at_the_minimum_window_size(window, qt_app) -> None:
    """Q-46: プリセットのボタン 7 個を 1 行に並べると、サイドバーの幅では潰れてラベルが欠けた。"""
    window.show()
    window.resize(window.minimumSizeHint())
    tabs = window.sidebar.tabs
    labels = [tabs.tabText(index) for index in range(tabs.count())]
    tabs.setCurrentIndex(labels.index("フィルタ"))
    qt_app.processEvents()

    presets = [
        button
        for button in window.sidebar.findChildren(sidebar_module.QPushButton)
        if button.text() in sidebar_module.EXT_PRESETS
    ]
    assert len(presets) == len(sidebar_module.EXT_PRESETS)
    squeezed = {
        button.text(): (button.width(), button.minimumSizeHint().width())
        for button in presets
        if button.width() < button.minimumSizeHint().width()
    }
    assert not squeezed, squeezed


def test_scan_progress_shows_the_previous_count_as_an_estimate(window) -> None:
    """Q-25: 走査は総数が事前に分からないため、前回の件数を目安に x / y で示す。"""
    panel = window.sidebar.progress_panel
    window.sidebar.show_root_status(
        {"C:/data": {"indexed": True, "file_count": 50_000}, "C:/new": {"indexed": False}}
    )

    window.sidebar.show_index_progress(
        {"phase": "scan", "root": "C:/data", "files": 12_345, "dirs": 30, "current": "C:/data/a"}
    )
    assert "12,345 / 前回 50,000 件" in panel.detail_text("scan")
    assert panel.bar("scan") is None  # 目安で 100% を超えうるためバーは出さない

    window.sidebar.show_index_progress(
        {"phase": "scan", "root": "C:/new", "files": 7, "dirs": 1, "current": "C:/new/a"}
    )
    assert "7 / 前回なし" in panel.detail_text("scan")


def test_metadata_progress_shows_done_over_total(window) -> None:
    panel = window.sidebar.progress_panel

    window.sidebar.show_index_progress(
        {"phase": "metadata", "root": "C:/data", "files": 900, "done": 0, "total": 900,
         "current": ""}
    )
    assert "0 / 900" in panel.detail_text("metadata")
    window.sidebar.show_index_progress(
        {"phase": "metadata", "root": "C:/data", "files": 900, "done": 900, "total": 900,
         "current": ""}
    )
    assert "900 / 900" in panel.detail_text("metadata")
    assert panel.bar("metadata").value() == 900


# ------------------------------------------- 登録フォルダのパス編集（ac2） --
class _RelocateCloseEvent:
    def __init__(self) -> None:
        self.ignored = False

    def ignore(self) -> None:
        self.ignored = True


def _record_boxes(monkeypatch) -> list[tuple[str, str]]:
    """モーダルを出さずに、出そうとした (題名, 本文) を記録する。"""
    shown: list[tuple[str, str]] = []
    for kind in ("information", "warning"):
        monkeypatch.setattr(
            QMessageBox,
            kind,
            lambda _parent, title, message, *_args: shown.append((title, message)),
        )
    return shown


def _register_root(window, path: str, *, label: str = "") -> None:
    window.config.roots = [RootEntry(path=path, enabled=True, label=label)]
    window.sidebar.reload_roots()
    window.sidebar.root_list.setCurrentRow(0)


def _accept_root_edit(monkeypatch, label: str, path: str) -> None:
    class _Dialog:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def exec(self) -> int:
            return sidebar_module.QDialog.Accepted

        def values(self) -> tuple[str, str]:
            return label, path

    monkeypatch.setattr(sidebar_module, "RootEditDialog", _Dialog)


def _drain(window, qt_app) -> None:
    for _ in range(3):
        assert window.pool.waitForDone(5000)
        qt_app.processEvents()


def _indexed_rows(database) -> dict[str, list[str]]:
    """索引の各行のパスと、そのタグ名。"""
    conn = open_connection(database)
    try:
        return {
            row["path"]: file_tag_names(conn, row["file_id"])
            for row in conn.execute("SELECT file_id, path FROM files")
        }
    finally:
        conn.close()


def test_edit_root_path_carries_index_and_manual_tags_to_the_new_path(
    window, qt_app, monkeypatch, tmp_path
) -> None:
    old = tmp_path / "old-root"
    new = tmp_path / "new-root"
    old.mkdir()
    (old / "memo.txt").write_text("memo", encoding="utf-8")
    Indexer(window.db_path).refresh(
        [str(old)], SearchSettings(), IndexSettings(), content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )
    conn = open_connection(window.db_path)
    try:
        file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (str(old / "memo.txt"),)
        ).fetchone()["file_id"]
        replace_tags(conn, file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()
    old.rename(new)
    _register_root(window, str(old))
    window.model.set_hits([_hit("stale.txt")])
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "", str(new))

    window.sidebar._edit_selected()
    _drain(window, qt_app)

    assert _indexed_rows(window.db_path) == {str(new / "memo.txt"): ["重要"]}
    assert [entry.path for entry in window.config.roots] == [str(new)]
    assert [entry.path for entry in window.config_manager.config.roots] == [str(new)]
    assert window.model.rowCount() == 0
    assert "次の更新で新しいフォルダの内容を確認" in window.statusBar().currentMessage()
    assert window.sidebar.refresh_btn.isEnabled()
    assert window._refresh_token is None  # 更新は勝手に始めない
    assert not boxes


def test_edit_root_path_without_old_index_still_changes_the_path(
    window, qt_app, monkeypatch, tmp_path
) -> None:
    old, new = str(tmp_path / "old-root"), str(tmp_path / "new-root")
    _register_root(window, old)
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "", new)

    window.sidebar._edit_selected()
    _drain(window, qt_app)

    assert [entry.path for entry in window.config_manager.config.roots] == [new]
    assert "次の更新で新しいフォルダの内容を確認" in window.statusBar().currentMessage()
    assert not boxes


def test_edit_root_path_keeps_the_old_path_while_another_operation_runs(
    window, monkeypatch, tmp_path
) -> None:
    old, new = str(tmp_path / "old-root"), str(tmp_path / "new-root")
    _register_root(window, old)
    window._refresh_token = _Token()
    monkeypatch.setattr(window.pool, "start", lambda _worker: None)
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "資料", new)

    window.sidebar._edit_selected()

    saved = window.config_manager.config.roots
    assert [(entry.path, entry.label) for entry in saved] == [(old, "資料")]
    assert len(boxes) == 1
    assert "パスは変更していません" in boxes[0][1]
    window._refresh_token = None
    window._status_worker = None
    window._status_workers.clear()


@pytest.mark.parametrize("outcome", ["error", "cancelled"])
def test_edit_root_path_keeps_the_old_path_when_the_move_does_not_complete(
    window, qt_app, monkeypatch, tmp_path, outcome
) -> None:
    def relocate(_self, _old, _new, **_kwargs):
        if outcome == "error":
            raise RuntimeError("database busy")
        return {"moved": False, "cancelled": True, "files": 0}

    monkeypatch.setattr(workers.Indexer, "relocate_root", relocate)
    old, new = str(tmp_path / "old-root"), str(tmp_path / "new-root")
    _register_root(window, old)
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "", new)

    window.sidebar._edit_selected()
    _drain(window, qt_app)

    assert [entry.path for entry in window.config.roots] == [old]
    assert window.sidebar.refresh_btn.isEnabled()
    if outcome == "error":
        assert len(boxes) == 1
        assert "database busy" in boxes[0][1]
    else:
        assert not boxes
        assert "中止しました" in window.statusBar().currentMessage()


def test_edit_root_path_config_save_failure_keeps_the_new_path_and_warns(
    window, qt_app, monkeypatch, tmp_path
) -> None:
    old, new = str(tmp_path / "old-root"), str(tmp_path / "new-root")
    _register_root(window, old)
    monkeypatch.setattr(
        window.config_manager,
        "save",
        lambda _config: (_ for _ in ()).throw(OSError("disk full")),
    )
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "", new)

    window.sidebar._edit_selected()
    _drain(window, qt_app)

    assert [entry.path for entry in window.config.roots] == [new]
    assert window.sidebar.root_list.item(0).toolTip().startswith(new)
    assert len(boxes) == 1
    assert "保存できませんでした" in boxes[0][1]


@pytest.mark.parametrize("registered", [["new"], ["old", "new"], []])
def test_relocate_completion_tolerates_changed_registrations(
    window, monkeypatch, tmp_path, registered
) -> None:
    paths = {name: str(tmp_path / name) for name in ("old", "new")}
    window.config.roots = [RootEntry(path=paths[name]) for name in registered]
    window.sidebar.reload_roots()
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    active_worker = _Worker()
    window._relocate_worker = active_worker

    window._on_relocate_finished(
        paths["old"], paths["new"], active_worker,
        {"moved": True, "cancelled": False, "files": 1},
    )

    expected = [paths["new"]] if registered else []
    assert [entry.path for entry in window.config.roots] == expected
    assert window._relocate_worker is None


@pytest.mark.parametrize("fails", [False, True])
def test_close_waits_for_the_root_relocation(
    window, monkeypatch, tmp_path, fails
) -> None:
    if fails:
        monkeypatch.setattr(
            workers.Indexer,
            "relocate_root",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("busy")),
        )
    old, new = str(tmp_path / "old-root"), str(tmp_path / "new-root")
    _register_root(window, old)
    started = []
    finished = []
    monkeypatch.setattr(window.pool, "start", started.append)
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(
        window, "_finish_deferred_close", lambda: finished.append(True) or True
    )
    boxes = _record_boxes(monkeypatch)
    _accept_root_edit(monkeypatch, "", new)
    window.sidebar._edit_selected()
    assert len(started) == 1
    assert not window.sidebar.root_list.isEnabled()
    assert window.sidebar.cancel_btn.isEnabled()

    event = _RelocateCloseEvent()
    window.closeEvent(event)

    assert event.ignored
    assert started[0].token.is_cancelled()
    assert "索引の移動の中止を要求しました" in window.sidebar.index_detail.text()

    started[0].run()

    assert window._relocate_worker is None
    assert [entry.path for entry in window.config.roots] == [old]
    assert finished == [True]
    assert not boxes
    window._close_requested = False


@pytest.mark.parametrize("suffix", ["", os.sep + "."])
def test_edit_root_label_only_does_not_request_relocation(
    qt_app, tmp_path, monkeypatch, suffix
) -> None:
    path = os.path.normpath(str(tmp_path / "root")) + suffix
    sidebar, config = _reorder_sidebar(qt_app, [path])
    sidebar.root_list.setCurrentRow(0)
    requested = []
    changed = []
    sidebar.relocate_root_requested.connect(lambda old, new: requested.append((old, new)))
    sidebar.roots_changed.connect(lambda: changed.append(True))
    _accept_root_edit(monkeypatch, "資料", path)

    sidebar._edit_selected()

    assert [(entry.path, entry.label) for entry in config.roots] == [(path, "資料")]
    assert changed == [True]
    assert requested == []
    sidebar.close()
    qt_app.processEvents()


# ------------------------------------------------------- タグ編集を待たせない --
def _wait_for(qt_app, predicate, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "条件が満たされませんでした"
        qt_app.processEvents()
        time.sleep(0.01)


def _short_busy_timeout(monkeypatch, milliseconds: int = 50) -> None:
    def connect(path):
        conn = open_connection(path)
        conn.execute(f"PRAGMA busy_timeout={milliseconds}")
        return conn

    for module in (workers, main_window):
        monkeypatch.setattr(module, "open_connection", connect, raising=False)


def _indexed_hits(window, tmp_path, *names: str) -> list[FileHit]:
    root = tmp_path / "tag-root"
    root.mkdir()
    for name in names:
        (root / name).write_text(name, encoding="utf-8")
    Indexer(window.db_path).refresh(
        [str(root)], SearchSettings(), IndexSettings(), content_enabled=False,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )
    conn = open_connection(window.db_path)
    try:
        hits = []
        for name in names:
            path = str(root / name)
            file_id = conn.execute("SELECT file_id FROM files WHERE path=?", (path,)).fetchone()[0]
            replace_tags(conn, file_id, ["元"])
            hits.append(
                FileHit(
                    path=path, name=name, ext="txt", parent=str(root), size=1, mtime=0,
                    source_file_id=file_id,
                )
            )
        conn.commit()
    finally:
        conn.close()
    window.model.set_hits(hits)
    _select_hit(window, hits[0])
    return hits


def _select_hit(window, hit: FileHit) -> None:
    window.table.selectRow(window.model.all_hits().index(hit))  # 表示は並べ替わる


def _tags_of(window, hit: FileHit) -> list[str]:
    conn = open_connection(window.db_path)
    try:
        return file_tag_names(conn, hit.source_file_id)
    finally:
        conn.close()


def _script_tag_input(monkeypatch, *answers) -> list[str]:
    """入力ダイアログの答えを順に返す。関数の答えは表示時に呼ぶ。戻り値は初期値の記録。"""
    shown: list[str] = []

    class _Input:
        @staticmethod
        def getText(*_args, **kwargs):  # noqa: N802
            shown.append(kwargs.get("text", ""))
            assert len(shown) <= len(answers), "想定より多くダイアログが出ました"
            answer = answers[len(shown) - 1]
            return answer() if callable(answer) else answer

    monkeypatch.setattr(main_window, "QInputDialog", _Input)
    return shown


def _write_lock(database) -> sqlite3.Connection:
    conn = sqlite3.connect(database)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _tag_edit_done(window):
    return lambda: window._tag_worker is None


def test_tag_edit_saves_and_reports_success(window, qt_app, monkeypatch, tmp_path, dialogs) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch, ("甲, 乙", True))
    refreshed = []
    monkeypatch.setattr(window, "_refresh_root_status", lambda: refreshed.append(True))

    window._edit_selected_tags()
    _wait_for(qt_app, _tag_edit_done(window))

    assert shown == ["元"]
    assert _tags_of(window, hit) == sorted(["甲", "乙"])
    assert refreshed == [True]
    assert window.statusBar().currentMessage() == "タグを更新しました: a.txt"
    assert not dialogs.warned


def test_tag_edit_does_not_block_the_ui_while_the_database_is_locked(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch, ("甲", True))
    lock = _write_lock(window.db_path)
    ticks = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(True))
    try:
        started = time.monotonic()
        window._edit_selected_tags()
        assert time.monotonic() - started < 1.0
        _wait_for(qt_app, lambda: bool(shown))
        timer.start(10)
        _wait_for(qt_app, lambda: len(ticks) >= 5, timeout=2.0)
        assert window._tag_worker is not None  # 書き込みはまだロックを待っている
    finally:
        timer.stop()
        lock.close()
    _wait_for(qt_app, _tag_edit_done(window))

    assert _tags_of(window, hit) == ["甲"]
    assert not dialogs.warned


def test_tag_edit_reopens_with_the_typed_text_after_a_lock_failure(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    _short_busy_timeout(monkeypatch)
    lock = _write_lock(window.db_path)

    def unlock_and_retry():
        lock.close()
        return "甲, 乙", True

    shown = _script_tag_input(monkeypatch, ("甲, 乙", True), unlock_and_retry)
    try:
        window._edit_selected_tags()
        _wait_for(qt_app, lambda: len(shown) == 2)
        _wait_for(qt_app, _tag_edit_done(window))
    finally:
        lock.close()

    assert shown == ["元", "甲, 乙"]
    assert len(dialogs.warned) == 1
    assert "索引の更新などが終わってから" in dialogs.warned[0]
    assert _tags_of(window, hit) == sorted(["甲", "乙"])


def test_tag_edit_retry_can_be_cancelled(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    _short_busy_timeout(monkeypatch)
    shown = _script_tag_input(monkeypatch, ("甲", True), ("甲", False))
    lock = _write_lock(window.db_path)
    try:
        window._edit_selected_tags()
        _wait_for(qt_app, lambda: len(shown) == 2)
        _wait_for(qt_app, _tag_edit_done(window))
    finally:
        lock.close()

    assert _tags_of(window, hit) == ["元"]


def test_tag_edit_writes_to_the_file_it_started_with(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    first, second = _indexed_hits(window, tmp_path, "a.txt", "b.txt")

    def select_other_and_accept():
        _select_hit(window, second)
        assert window._selected_hit() is second
        return "甲", True

    _script_tag_input(monkeypatch, select_other_and_accept)

    window._edit_selected_tags()
    _wait_for(qt_app, _tag_edit_done(window))

    assert _tags_of(window, first) == ["甲"]
    assert _tags_of(window, second) == ["元"]


def test_tag_edit_does_not_write_when_the_file_id_now_belongs_to_another_path(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")

    def reindex_and_accept():
        conn = open_connection(window.db_path)
        try:
            conn.execute(
                "UPDATE files SET path=? WHERE file_id=?",
                (hit.path + ".other", hit.source_file_id),
            )
            conn.commit()
        finally:
            conn.close()
        return "甲", True

    shown = _script_tag_input(monkeypatch, reindex_and_accept)

    window._edit_selected_tags()
    _wait_for(qt_app, _tag_edit_done(window))

    assert len(shown) == 1
    assert _tags_of(window, hit) == ["元"]
    assert len(dialogs.warned) == 1
    assert "検索し直して" in dialogs.warned[0]
    assert "甲" in dialogs.warned[0]  # 入力を黙って失わない


@pytest.mark.parametrize("broken", ["moved", "read_error"])
def test_tag_edit_reports_a_load_failure_without_asking_for_input(
    window, qt_app, monkeypatch, tmp_path, dialogs, broken
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch)
    if broken == "moved":
        hit.path += ".other"
    else:
        def fail(*_args):
            raise sqlite3.OperationalError("disk I/O error")

        monkeypatch.setattr(workers, "file_tag_names", fail)

    window._edit_selected_tags()
    _wait_for(qt_app, _tag_edit_done(window))

    assert not shown
    assert len(dialogs.warned) == 1
    assert ("検索し直して" if broken == "moved" else "読み込め") in dialogs.warned[0]
    assert "読み込み中" not in window.statusBar().currentMessage()


def test_second_tag_edit_is_ignored_while_one_is_running(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")

    def reenter_and_accept():
        window._edit_selected_tags()  # ダイアログ表示中の再入
        return "甲", True

    shown = _script_tag_input(monkeypatch, reenter_and_accept)

    window._edit_selected_tags()
    window._edit_selected_tags()  # 読み込み中の再入
    _wait_for(qt_app, _tag_edit_done(window))
    _drain(window, qt_app)

    assert len(shown) == 1
    assert _tags_of(window, hit) == ["甲"]


def test_close_waits_for_the_tag_write(window, qt_app, monkeypatch, tmp_path, dialogs) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch, ("甲", True))
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    lock = _write_lock(window.db_path)
    try:
        window._edit_selected_tags()
        _wait_for(qt_app, lambda: bool(shown))
        event = _RelocateCloseEvent()
        window.closeEvent(event)
        assert event.ignored
        assert not closed
    finally:
        lock.close()
    _wait_for(qt_app, lambda: bool(closed))

    assert window._tag_worker is None
    assert _tags_of(window, hit) == ["甲"]
    assert not dialogs.warned
    window._close_requested = False


@pytest.mark.parametrize("accept", [True, False], ids=["retry", "cancel"])
def test_close_does_not_discard_typed_tags_when_the_save_fails(
    window, qt_app, monkeypatch, tmp_path, dialogs, accept
) -> None:
    """閉じる途中で保存に失敗しても入力を出し直し、決着してから閉じる。"""
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    _short_busy_timeout(monkeypatch, 500)
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    lock = _write_lock(window.db_path)

    def unlock_and_retry():
        qt_app.processEvents()
        assert not closed
        lock.close()
        return "甲", accept

    shown = _script_tag_input(monkeypatch, ("甲", True), unlock_and_retry)
    try:
        window._edit_selected_tags()
        _wait_for(qt_app, lambda: bool(shown))
        window.closeEvent(_RelocateCloseEvent())
        _wait_for(qt_app, lambda: bool(closed))
    finally:
        lock.close()

    assert shown == ["元", "甲"]
    assert len(dialogs.warned) == 1
    assert _tags_of(window, hit) == (["甲"] if accept else ["元"])
    assert window._tag_worker is None
    window._close_requested = False


def test_close_shows_typed_tags_when_the_index_changed_before_the_save(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    hit, = _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch, ("甲", True))
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    lock = _write_lock(window.db_path)
    try:
        window._edit_selected_tags()
        _wait_for(qt_app, lambda: bool(shown))
        window.closeEvent(_RelocateCloseEvent())
        lock.execute(
            "UPDATE files SET path=? WHERE file_id=?", (hit.path + ".other", hit.source_file_id)
        )
        lock.commit()
    finally:
        lock.close()
    _wait_for(qt_app, lambda: bool(closed))

    assert len(dialogs.warned) == 1
    assert "甲" in dialogs.warned[0]
    assert _tags_of(window, hit) == ["元"]
    window._close_requested = False


def test_close_after_tags_were_loaded_does_not_open_the_input_dialog(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    """読み込みは終わったが、結果がまだ画面に届いていない間に閉じた場合。"""
    _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch)
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))

    window._edit_selected_tags()
    assert window.pool.waitForDone(5000)
    window.closeEvent(_RelocateCloseEvent())
    _wait_for(qt_app, lambda: bool(closed))

    assert not shown
    assert window._tag_worker is None
    window._close_requested = False


def test_close_while_loading_tags_does_not_open_the_input_dialog(
    window, qt_app, monkeypatch, tmp_path, dialogs
) -> None:
    _indexed_hits(window, tmp_path, "a.txt")
    shown = _script_tag_input(monkeypatch)
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))

    window._edit_selected_tags()
    event = _RelocateCloseEvent()
    window.closeEvent(event)
    assert event.ignored
    _wait_for(qt_app, lambda: bool(closed))

    assert not shown
    assert window._tag_worker is None
    window._close_requested = False


# --- ac8: 画像プレビューの滞留 -------------------------------------------------


class _SlowPreviews:
    """画像の読み込みを、合図があるまで終わらせない。読み込みを始めたパスを順に記録する。"""

    def __init__(self, monkeypatch) -> None:
        self.release = threading.Event()
        self.started: list[str] = []

        def run(worker) -> None:
            self.started.append(worker.path)
            self.release.wait(20)
            worker.signals.finished.emit(worker.request_id, QImage(4, 4, QImage.Format_RGB32))

        monkeypatch.setattr(workers.ImagePreviewWorker, "run", run)


@pytest.fixture
def slow_previews(window, qt_app, monkeypatch):
    previews = _SlowPreviews(monkeypatch)
    yield previews
    previews.release.set()
    _wait_for(qt_app, lambda: not window._preview_workers)


def _scroll_images(window, qt_app, count: int) -> list[str]:
    hits = [
        FileHit(path=f"C:/img/{n:03}.png", name=f"{n:03}.png", ext="png", parent="C:/img", size=1, mtime=0)
        for n in range(count)
    ]
    window.model.set_hits(hits)
    for hit in hits:
        _select_hit(window, hit)
        qt_app.processEvents()
    return [hit.path for hit in hits]


@pytest.fixture
def small_shared_pool(window):
    """共有プールを、プレビューだけで塞がり得る大きさにする（CPU 数に依存させない）。"""
    original = window.pool.maxThreadCount()
    window.pool.setMaxThreadCount(main_window.MAX_RUNNING_PREVIEWS)
    yield
    window.pool.setMaxThreadCount(original)


def test_search_does_not_wait_for_piled_up_image_previews(
    window, qt_app, tmp_path, small_shared_pool, slow_previews
) -> None:
    hit, = _indexed_hits(window, tmp_path, "needle.txt")
    _register_root(window, hit.parent)
    _scroll_images(window, qt_app, window.pool.maxThreadCount() + 20)
    _wait_for(qt_app, lambda: bool(slow_previews.started))

    window.engine_combo.setCurrentIndex(1)
    window.name_query_edit.setText("needle")
    window._execute_search()
    _wait_for(qt_app, lambda: window._index_worker is None)

    assert not slow_previews.release.is_set()
    assert [found.name for found in window.model.all_hits()] == ["needle.txt"]


def test_only_the_latest_image_is_read_after_scrolling_past_others(
    window, qt_app, slow_previews
) -> None:
    paths = _scroll_images(window, qt_app, 30)
    slow_previews.release.set()
    _wait_for(qt_app, lambda: window.snippet_title.text() == "画像プレビュー")
    _wait_for(qt_app, lambda: not window._preview_workers)

    assert slow_previews.started[-1] == paths[-1]
    assert len(slow_previews.started) <= main_window.MAX_RUNNING_PREVIEWS + 1
    assert not window.preview_label.pixmap().isNull()


def test_local_image_is_read_while_a_silent_server_holds_its_previews(window, qt_app, slow_previews) -> None:
    paths = [rf"\\nas\share\{n}.png" for n in range(3)] + ["C:/img/local.png"]
    hits = [FileHit(path=path, name=path[-5:], ext="png", parent="", size=1, mtime=0) for path in paths]
    window.model.set_hits(hits)
    for hit in hits:
        _select_hit(window, hit)
        qt_app.processEvents()

    _wait_for(qt_app, lambda: len(slow_previews.started) > main_window.MAX_RUNNING_PREVIEWS)

    assert sorted(slow_previews.started) == sorted([*paths[:main_window.MAX_RUNNING_PREVIEWS], paths[-1]])


def test_waiting_image_is_not_read_after_the_selection_is_cleared_or_the_window_closes(
    window, qt_app, monkeypatch, slow_previews
) -> None:
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    for abandon in (window.table.clearSelection, lambda: window.closeEvent(_RelocateCloseEvent())):
        slow_previews.release.clear()
        slow_previews.started.clear()
        paths = _scroll_images(window, qt_app, 5)
        _wait_for(qt_app, lambda: len(slow_previews.started) == main_window.MAX_RUNNING_PREVIEWS)

        abandon()
        slow_previews.release.set()
        _wait_for(qt_app, lambda: not window._preview_workers)

        assert paths[-1] not in slow_previews.started
    _wait_for(qt_app, lambda: bool(closed))
    window._close_requested = False


# --- ac9: 内容索引のオン・オフの保存 -------------------------------------------


@pytest.fixture
def open_window(qt_app, monkeypatch, tmp_path):
    """同じ設定ファイルでウィンドウを作り直す。戻り値は (ウィンドウ, 始まった更新の content_enabled)。"""
    config_path = tmp_path / "config.json"
    monkeypatch.setattr(main_window, "ConfigManager", lambda: ConfigManager(config_path))
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    started: list[bool] = []

    class _Refresh(workers.IndexRefreshWorker):
        def run(self) -> None:
            started.append(self.content_enabled)
            self.signals.finished.emit([])

    monkeypatch.setattr(main_window, "IndexRefreshWorker", _Refresh)
    windows = []

    def close(widget) -> None:
        _drain(widget, qt_app)
        widget.close()
        qt_app.processEvents()
        _dispose(widget, qt_app)

    def open_() -> tuple[object, list[bool]]:
        while windows:
            close(windows.pop())
        started.clear()
        windows.append(main_window.MainWindow())
        _drain(windows[-1], qt_app)
        return windows[-1], started

    yield open_
    while windows:
        close(windows.pop())


def _write_config(tmp_path, **index) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (tmp_path / "config.json").write_text(
        json.dumps({"config_version": 2, "roots": [{"path": str(root), "enabled": True}], "index": index}),
        encoding="utf-8",
    )


def test_content_index_choice_survives_a_restart_and_applies_to_the_launch_refresh(
    open_window, tmp_path
) -> None:
    _write_config(tmp_path, auto_refresh_on_launch=True)

    window, started = open_window()  # 項目の無い旧設定は、これまでどおりオン
    assert window.sidebar.content_check.isChecked()
    assert started == [True]

    window.sidebar.content_check.setChecked(False)
    saved = json.loads((tmp_path / "config.json").read_text(encoding="utf-8"))
    assert saved["index"]["content_enabled"] is False  # 終了を待たずに保存する
    window, started = open_window()
    assert not window.sidebar.content_check.isChecked()
    assert started == [False]

    window.sidebar.content_check.setChecked(True)
    window, started = open_window()
    assert window.sidebar.content_check.isChecked()
    assert started == [True]


def test_applying_the_settings_dialog_keeps_the_content_index_choice(
    open_window, qt_app, monkeypatch, tmp_path
) -> None:
    _write_config(tmp_path)
    window, _started = open_window()
    window.sidebar.content_check.setChecked(False)
    monkeypatch.setattr(main_window.SettingsDialog, "exec", lambda _self: main_window.QDialog.Accepted)

    window._open_settings()
    window, started = open_window()
    window.sidebar.request_refresh()
    _drain(window, qt_app)

    assert not window.sidebar.content_check.isChecked()
    assert started == [False]


# --- ac10: 索引の状態を取得できないとき ------------------------------------------


@pytest.fixture
def failing_status(monkeypatch):
    """状態の取得を失敗させる。`failing_status.clear()` で直り、`set()` でまた失敗する。"""
    broken = threading.Event()
    broken.set()
    real = Indexer.root_status

    def root_status(self, roots):
        if broken.is_set():
            raise sqlite3.OperationalError("database is locked")
        return real(self, roots)

    monkeypatch.setattr(Indexer, "root_status", root_status)
    monkeypatch.setattr(main_window, "STATUS_RETRY_MS", 10)
    return broken


def _content_indexed_window(window, qt_app, tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "a.txt").write_text("本文", encoding="utf-8")
    Indexer(window.db_path).refresh(
        [str(root)], SearchSettings(), IndexSettings(), content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )
    _register_root(window, str(root))


def test_status_failure_is_not_shown_as_a_missing_index_and_recovers(
    window, qt_app, tmp_path, failing_status
) -> None:
    _content_indexed_window(window, qt_app, tmp_path)
    failing_status.clear()
    window._refresh_root_status()
    _wait_for(qt_app, window.content_query_edit.isEnabled)
    window.content_query_edit.setText("本文")
    item_tip = window.sidebar.root_list.item(0).toolTip()
    assert "索引済み" in item_tip

    failing_status.set()
    window._refresh_root_status()
    _wait_for(qt_app, lambda: "取得できませんでした" in window.sidebar.index_status.text())

    assert "未作成" not in window.sidebar.index_status.text()
    assert window.content_query_edit.isEnabled()
    assert window.content_query_edit.text() == "本文"
    assert window.sidebar.root_list.item(0).toolTip() == item_tip

    failing_status.clear()
    _wait_for(qt_app, lambda: "1/1 フォルダ索引済み" in window.sidebar.index_status.text())
    assert window.content_query_edit.text() == "本文"


def test_status_retries_are_limited_and_the_disabled_field_explains_why(
    window, qt_app, monkeypatch, tmp_path, failing_status
) -> None:
    calls = []
    real_run = workers.RootStatusWorker.run
    monkeypatch.setattr(
        workers.RootStatusWorker, "run", lambda self: (calls.append(True), real_run(self))
    )
    _content_indexed_window(window, qt_app, tmp_path)
    calls.clear()
    window._refresh_root_status()
    limit = 1 + main_window.STATUS_RETRY_LIMIT
    _wait_for(qt_app, lambda: len(calls) >= limit and not window._status_workers)
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        qt_app.processEvents()

    assert len(calls) == limit
    assert not window.content_query_edit.isEnabled()
    assert "状態を取得できない" in window.content_query_edit.toolTip()

    failing_status.clear()
    window._refresh_root_status()
    _wait_for(qt_app, window.content_query_edit.isEnabled)


def test_status_failure_during_an_index_operation_is_shown_after_it_ends(window) -> None:
    window.sidebar.set_optimizing(True)
    before = window.sidebar.index_status.text()

    window.sidebar.show_root_status_error("database is locked", retrying=False)
    assert window.sidebar.index_status.text() == before
    window.sidebar.set_optimizing(False)

    assert "取得できませんでした" in window.sidebar.index_status.text()


def test_status_failure_while_closing_lets_the_window_close(
    window, qt_app, monkeypatch, tmp_path, failing_status
) -> None:
    closed = []
    monkeypatch.setattr(window, "close", lambda: closed.append(True))
    _content_indexed_window(window, qt_app, tmp_path)
    window._refresh_root_status()
    window.closeEvent(_RelocateCloseEvent())
    _wait_for(qt_app, lambda: bool(closed))

    assert not window._status_retry_timer.isActive()
    window._close_requested = False


def test_waiting_status_retry_does_not_run_after_closing(
    window, qt_app, monkeypatch, tmp_path, failing_status
) -> None:
    monkeypatch.setattr(main_window, "STATUS_RETRY_MS", 100)
    _content_indexed_window(window, qt_app, tmp_path)
    window._refresh_root_status()
    _wait_for(qt_app, lambda: window._status_retry_timer.isActive() and not window._status_workers)

    window.closeEvent(QCloseEvent())

    assert not window._status_retry_timer.isActive()


def test_duplicate_detection_is_limited_to_the_registered_folders(
    window, qt_app, tmp_path, monkeypatch
) -> None:
    """登録を外して索引だけ残したフォルダは、重複検出に出さない。"""
    found = []
    monkeypatch.setattr(window, "_on_duplicates", lambda _worker, groups: found.append(groups))
    for name in ("kept", "left"):
        (tmp_path / name).mkdir()
    for folder, name in (("kept", "a.txt"), ("kept", "b.txt"), ("left", "c.txt")):
        (tmp_path / folder / name).write_text("same", encoding="utf-8")
    indexer = Indexer(window.db_path)
    for name in ("kept", "left"):
        indexer.refresh(
            [str(tmp_path / name)], SearchSettings(), IndexSettings(), content_enabled=False,
            cancel=CancelToken(), on_progress=lambda _payload: None,
        )
    window.config.roots = [RootEntry(path=str(tmp_path / "kept"), enabled=False)]

    window._start_duplicate_detection()
    _wait_for(qt_app, lambda: bool(found))
    window._duplicate_worker = None
    window.sidebar.set_detecting_duplicates(False)

    assert [{os.path.basename(path) for path in group.paths} for group in found[0]] == [{"a.txt", "b.txt"}]


# --- ac11: 重複検出で読めなかった件数 --------------------------------------------


@pytest.mark.parametrize("found", [False, True], ids=["no-duplicates", "duplicates"])
@pytest.mark.parametrize("unreadable", [0, 1234])
def test_duplicate_result_tells_how_many_files_could_not_be_read(
    window, monkeypatch, found, unreadable
) -> None:
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **_kwargs: shown.append(args[2]))
    groups = [DuplicateGroup(4, "d", ("C:/a", "C:/b"), 2)] if found else []
    window._duplicate_worker = worker = _Worker()

    window._on_duplicates(worker, DuplicateDetectionResult(groups, len(groups), unreadable))

    text, = shown
    assert ("C:/a" in text) is found
    assert ("見つかりませんでした" in text) is not found
    assert text.startswith("1,234 件は読み取れなかった") is bool(unreadable)
    assert ("読み取れなかった" in text) is bool(unreadable)


def test_status_of_the_old_path_is_ignored_while_the_root_is_being_moved(window) -> None:
    """移動が反映された後、完了通知より先に届いた旧パスの「未索引」で入力を消さない。"""
    window.config.roots = [RootEntry(path="C:/old", enabled=True)]
    window.sidebar.reload_roots()
    indexed = {"C:/old": {"indexed": True, "file_count": 1, "content_available": True}}
    status_worker = _Worker()
    window._on_root_status(window._status_gen, status_worker, indexed)
    window.content_query_edit.setText("本文")
    text = window.sidebar.index_status.text()
    window._relocate_worker = _Worker()

    window._on_root_status(window._status_gen, status_worker, {"C:/old": {"indexed": False}})
    window._on_root_status_error(window._status_gen, status_worker, "database is locked")

    assert window.content_query_edit.isEnabled()
    assert window.content_query_edit.text() == "本文"
    assert window.sidebar.index_status.text() == text
    assert not window._status_retry_timer.isActive()
    window._relocate_worker = None


def test_status_of_the_old_path_is_ignored_after_the_move_even_if_saving_fails(
    window, monkeypatch
) -> None:
    """設定の保存失敗を知らせている間に旧パスの状態が届いても、入力を消さない。"""
    window.config.roots = [RootEntry(path="C:/old", enabled=True)]
    window.sidebar.reload_roots()
    window._on_root_status(
        window._status_gen, _Worker(), {"C:/old": {"indexed": True, "content_available": True}}
    )
    old_gen = window._status_gen
    window._relocate_worker = worker = _Worker()
    monkeypatch.setattr(window, "_save_config_silent", lambda: False)
    monkeypatch.setattr(window, "_refresh_root_status", lambda: None)
    monkeypatch.setattr(window, "_invalidate_search", lambda **_kwargs: None)
    window.content_query_edit.setText("本文")
    warned = []

    def warn(*_args) -> None:
        warned.append(True)
        window._on_root_status(old_gen, _Worker(), {"C:/old": {"indexed": False}})

    monkeypatch.setattr(QMessageBox, "warning", warn)
    window._on_relocate_finished("C:/old", "C:/new", worker, {"moved": True, "files": 1})

    assert warned
    assert window.content_query_edit.text() == "本文"
