"""検索結果モデル: 並べ替えても選択が同じファイルを指し続けること。"""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QItemSelectionModel, QPersistentModelIndex, Qt
from PySide6.QtWidgets import QApplication, QTableView

from nodivra.core.models import FileHit
from nodivra.ui.results_model import COL_NAME, COL_SIZE, ResultsModel


@pytest.fixture
def table(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    view = QTableView()
    view.setModel(ResultsModel(view))
    view.setSelectionBehavior(QTableView.SelectRows)
    yield view
    view.close()
    app.processEvents()


def _hits(*names: str) -> list[FileHit]:
    return [
        FileHit(f"/x/{name}", name, "txt", "/x", size, 0.0) for size, name in enumerate(names, start=1)
    ]


def _selected(view: QTableView) -> list[str]:
    model = view.model()
    return sorted(model.hit_at(index.row()).name for index in view.selectionModel().selectedRows())


@pytest.mark.parametrize("order", [Qt.AscendingOrder, Qt.DescendingOrder])
def test_sorting_keeps_the_same_file_selected_and_current(table, order) -> None:
    model = table.model()
    model.set_hits(_hits("c.txt", "a.txt", "b.txt"))
    table.selectRow(2)  # どちらの向きでも行が動くファイルを選ぶ

    model.sort(COL_NAME, order)

    names = [hit.name for hit in model.all_hits()]
    assert names == sorted(names, reverse=order == Qt.DescendingOrder)
    assert _selected(table) == ["b.txt"]
    assert model.hit_at(table.currentIndex().row()).name == "b.txt"


def test_sorting_keeps_every_file_of_a_multiple_selection(table) -> None:
    model = table.model()
    model.set_hits(_hits("d.txt", "a.txt", "c.txt", "b.txt"))
    for row in (0, 3):
        table.selectionModel().select(
            model.index(row, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows
        )

    model.sort(COL_NAME)

    assert _selected(table) == ["b.txt", "d.txt"]


def test_finalizing_a_live_search_keeps_the_selected_file(table) -> None:
    model = table.model()
    model.sort(COL_NAME)
    model.append_hits(_hits("m.txt"))
    table.selectRow(0)
    model.append_hits(_hits("a.txt", "z.txt"))

    model.finalize()

    assert [hit.name for hit in model.all_hits()] == ["a.txt", "m.txt", "z.txt"]
    assert _selected(table) == ["m.txt"]


def test_sorting_keeps_the_column_of_persistent_indexes(table) -> None:
    model = table.model()
    model.set_hits(_hits("b.txt", "a.txt"))
    index = QPersistentModelIndex(model.index(0, COL_SIZE))

    model.sort(COL_NAME)

    assert (index.row(), index.column()) == (1, COL_SIZE)
