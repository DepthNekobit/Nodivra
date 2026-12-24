"""内容索引が未完了の一覧（W5-min）を検証する。"""

import os

import pytest
from PySide6.QtWidgets import QApplication

from nodivra.core.models import FileHit
from nodivra.core.textnorm import normalize_text
from nodivra.services.index_search import _INCOMPLETE_CONTENT_SQL, IndexSearchService
from nodivra.storage.db import open_connection
from nodivra.ui.incomplete_dialog import IncompleteContentDialog, _IncompleteTableModel


def _add_root(conn, root_id: int, path: str) -> None:
    conn.execute(
        "INSERT INTO roots(root_id, path, last_indexed_at, content_complete) "
        "VALUES(?, ?, 1, 0)",
        (root_id, path),
    )


def _add_file(
    conn, file_id: int, root_id: int, path: str, *, status: str | None, error: str | None = None
) -> None:
    name = os.path.basename(path)
    ext = name.rpartition(".")[2].lower()
    conn.execute(
        "INSERT INTO files("
        "file_id, root_id, path, name_lower, ext, size, mtime, is_dir, content_status, content_error"
        ") VALUES(?, ?, ?, ?, ?, 100, 1, 0, ?, ?)",
        (file_id, root_id, path, normalize_text(name), ext, status, error),
    )


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_incomplete_content_groups_by_status(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_file(conn, 1, 1, f"{root}/ok.txt", status="OK")
        _add_file(
            conn, 2, 1, f"{root}/failed.txt", status="FAILED", error="破損した文書です"
        )
        _add_file(conn, 3, 1, f"{root}/truncated.txt", status="TRUNCATED")
        _add_file(conn, 4, 1, f"{root}/skipped.bin", status="SKIPPED")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    results = service.incomplete_content([root], limit=10)

    assert set(results) == {"FAILED", "TRUNCATED", "SKIPPED"}
    failed_hits, failed_truncated = results["FAILED"]
    assert [h.name for h in failed_hits] == ["failed.txt"]
    assert failed_truncated is False
    assert failed_hits[0].content_status == "FAILED"
    assert failed_hits[0].content_error == "破損した文書です"
    assert [h.name for h in results["TRUNCATED"][0]] == ["truncated.txt"]
    assert [h.name for h in results["SKIPPED"][0]] == ["skipped.bin"]
    # OK なファイルはどの状態にも出てこない。
    all_names = {h.name for hits, _t in results.values() for h in hits}
    assert "ok.txt" not in all_names


def test_incomplete_content_reports_truncation_per_status_independently(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        for i in range(5):
            _add_file(conn, i + 1, 1, f"{root}/failed{i}.txt", status="FAILED")
        _add_file(conn, 6, 1, f"{root}/truncated.txt", status="TRUNCATED")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    results = service.incomplete_content([root], limit=3)

    failed_hits, failed_truncated = results["FAILED"]
    assert len(failed_hits) == 3
    assert failed_truncated is True
    # 他の状態は件数が limit 未満なので打ち切られない。
    truncated_hits, truncated_truncated = results["TRUNCATED"]
    assert len(truncated_hits) == 1
    assert truncated_truncated is False

    results = service.incomplete_content([root], limit=5)
    assert len(results["FAILED"][0]) == 5
    assert results["FAILED"][1] is False


def test_incomplete_content_returns_empty_groups_for_unregistered_roots(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_file(conn, 1, 1, f"{root}/failed.txt", status="FAILED")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    empty = {"FAILED": ([], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}
    assert service.incomplete_content(["C:/never-registered"], limit=10) == empty
    assert service.incomplete_content([], limit=10) == empty


def test_incomplete_content_reads_all_statuses_from_one_snapshot(tmp_path, monkeypatch) -> None:
    """分類中に更新が入っても、同じ行を複数タブへ混在させない。"""
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_file(conn, 1, 1, f"{root}/failed.txt", status="FAILED")
        conn.commit()

        service = IndexSearchService(db)
        observed_transactions: list[bool] = []

        def trace(statement: str) -> None:
            if "SELECT root_id FROM roots" in statement:
                observed_transactions.append(conn.in_transaction)

        conn.set_trace_callback(trace)
        monkeypatch.setattr(service, "_open", lambda: conn)
        monkeypatch.setattr(service, "_close", lambda: None)
        service.incomplete_content([root], limit=10)
        assert observed_transactions == [True]
    finally:
        conn.close()


def test_incomplete_content_query_uses_the_incomplete_index(tmp_path) -> None:
    """W5 受け入れ条件: `idx_files_content_incomplete` が使われること。

    状態別の取得でも、部分インデックスの WHERE 句と完全一致する3値すべてを
    リテラルで含める。実装で使う SQL テンプレートそのものを検証する。
    """
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        # 現実的な比率（大半が OK、ごく一部が未完了）でないと、SQLite の
        # コスト見積りが小さなテーブルでは部分インデックスを選ばない
        # （空テーブルでは `sqlite_autoindex_files_1` が選ばれることを実測済み）。
        for i in range(2000):
            status = "OK" if i % 50 != 0 else "FAILED"
            _add_file(conn, i + 1, 1, f"{root}/f{i:05d}.txt", status=status)
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
        plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN " + _INCOMPLETE_CONTENT_SQL.format(root_ids="1"),
                ("FAILED", 501),
            )
        )
    finally:
        conn.close()
    assert "idx_files_content_incomplete" in plan
    assert "SCAN files" not in plan
    assert "USE TEMP B-TREE" not in plan


def test_incomplete_table_model_exposes_the_expected_columns(qt_app) -> None:
    hit = FileHit(
        path="C:/data/broken.pdf", name="broken.pdf", ext="pdf", parent="C:/data",
        size=2048, mtime=1.0, content_status="FAILED", content_error="PDF の構造が壊れています",
    )
    model = _IncompleteTableModel([hit])

    assert model.rowCount() == 1
    assert model.columnCount() == 5
    assert model.data(model.index(0, 0)) == "broken.pdf"
    assert model.data(model.index(0, 1)) == "C:/data"
    assert model.data(model.index(0, 2)) == "pdf"
    assert "KB" in model.data(model.index(0, 3))
    assert model.data(model.index(0, 4)) == "PDF の構造が壊れています"
    assert model.hit_at(0) is hit
    assert model.hit_at(1) is None
    assert model.all_hits() == [hit]


def test_dialog_only_shows_tabs_for_statuses_with_hits(qt_app) -> None:
    failed_hit = FileHit(
        path="C:/a.pdf", name="a.pdf", ext="pdf", parent="C:/", size=1, mtime=1.0,
        content_status="FAILED",
    )
    results = {
        "FAILED": ([failed_hit], False),
        "TRUNCATED": ([], False),
        "SKIPPED": ([], False),
    }
    dialog = IncompleteContentDialog(
        results, on_open=lambda _p: None, on_reveal=lambda _p: None, on_export=lambda _s, _h: None
    )
    from PySide6.QtWidgets import QTabWidget

    tab_widget = dialog.findChild(QTabWidget)
    assert tab_widget is not None
    assert tab_widget.count() == 1
    assert "読み取れなかった" in tab_widget.tabText(0)
    dialog.close()
    qt_app.processEvents()


def test_dialog_shows_a_single_completion_tab_when_nothing_is_incomplete(qt_app) -> None:
    from PySide6.QtWidgets import QTabWidget

    results = {"FAILED": ([], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}
    dialog = IncompleteContentDialog(
        results, on_open=lambda _p: None, on_reveal=lambda _p: None, on_export=lambda _s, _h: None
    )
    tab_widget = dialog.findChild(QTabWidget)
    assert tab_widget.count() == 1
    assert tab_widget.tabText(0) == "完了"
    dialog.close()
    qt_app.processEvents()


def test_dialog_open_action_uses_the_selected_rows_path(qt_app) -> None:
    hit = FileHit(
        path="C:/broken.pdf", name="broken.pdf", ext="pdf", parent="C:/", size=1, mtime=1.0,
        content_status="FAILED",
    )
    opened = []
    results = {"FAILED": ([hit], False), "TRUNCATED": ([], False), "SKIPPED": ([], False)}
    dialog = IncompleteContentDialog(
        results, on_open=opened.append, on_reveal=lambda _p: None, on_export=lambda _s, _h: None
    )

    from PySide6.QtWidgets import QTableView

    table = dialog.findChild(QTableView)
    dialog._open_row(table.model(), 0)

    assert opened == ["C:/broken.pdf"]
    dialog.close()
    qt_app.processEvents()
