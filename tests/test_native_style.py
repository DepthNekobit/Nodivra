"""OS標準の描画スタイルで、表とタブが正しく描かれることを、描いた画素で確かめる。

利用者の画面は Windows では ``windows11``（または ``windowsvista``）スタイルで描かれるが、
``offscreen`` で動く他のテストは Fusion になり、標準スタイルでだけ起きる崩れを見逃していた。
使えるスタイルを順に適用して調べる（Windows 以外では Fusion だけになる）。
"""

from __future__ import annotations

import os
from collections.abc import Iterator

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QStyleFactory, QTableView, QTabWidget, QWidget

from nodivra.core.models import FileHit
from nodivra.ui import main_window, theme
from nodivra.ui.incomplete_dialog import IncompleteContentDialog

_AVAILABLE_STYLES = QStyleFactory.keys()
STYLES = [
    key for key in _AVAILABLE_STYLES if key.lower() in {"windows11", "windowsvista", "fusion"}
]
LONG_PARENT = "C:\\" + "\\".join(f"folder{i:02}" for i in range(40))


@pytest.fixture(params=STYLES)
def styled_app(request) -> Iterator[QApplication]:
    app = QApplication.instance() or QApplication([])
    previous = (app.style().name(), app.styleSheet(), app.palette())
    app.setStyleSheet("")
    app.setStyle(request.param)
    yield app
    app.setStyleSheet("")
    app.setStyle(previous[0])
    app.setPalette(previous[2])
    app.setStyleSheet(previous[1])


def _hits() -> list[FileHit]:
    return [
        FileHit(f"{LONG_PARENT}\\f{i}.txt", f"f{i}.txt", "txt", LONG_PARENT, 1, 1.7e9,
                content_status="FAILED")
        for i in range(4)
    ]


def _main_window(tmp_path, monkeypatch) -> main_window.MainWindow:
    monkeypatch.setenv("NODIVRA_HOME", str(tmp_path / "home"))
    window = main_window.MainWindow()
    window.resize(1280, 720)
    window.model.set_hits(_hits())
    return window


def _image(app: QApplication, window: QWidget) -> QImage:
    window.show()
    for _ in range(3):
        app.processEvents()
    return window.grab().toImage()


def _cell(table: QTableView, window: QWidget, row: int, column: int) -> QRect:
    rect = table.visualRect(table.model().index(row, column))
    return QRect(table.viewport().mapTo(window, rect.topLeft()), rect.size())


def _assert_long_path_fills_its_column(image: QImage, cell: QRect) -> None:
    """長いパスの文字が、列の右寄りの範囲にも描かれていること（``C:…`` で終わらない）。"""
    colors = {
        image.pixel(x, y)
        for x in range(cell.left() + cell.width() * 6 // 10, cell.left() + cell.width() * 8 // 10)
        for y in range(cell.top() + 4, cell.bottom() - 4)
    }
    assert cell.width() > 150
    assert len(colors) > 1, "パスが列の途中で途切れている"


def test_long_path_is_not_cut_at_the_drive_letter(styled_app, tmp_path, monkeypatch) -> None:
    theme.apply_theme(styled_app, "dark")
    window = _main_window(tmp_path, monkeypatch)
    try:
        image = _image(styled_app, window)
        _assert_long_path_fills_its_column(
            image, _cell(window.table, window, 0, main_window.COL_PARENT)
        )
    finally:
        window.close()


def test_long_path_is_not_cut_in_the_incomplete_dialog(styled_app) -> None:
    theme.apply_theme(styled_app, "dark")
    dialog = IncompleteContentDialog(
        {"FAILED": (_hits(), False)},
        on_open=lambda *_: None, on_reveal=lambda *_: None, on_export=lambda *_: None,
    )
    try:
        dialog.resize(900, 500)
        table = dialog.findChild(QTableView)
        column = next(
            c for c in range(table.model().columnCount())
            if str(table.model().index(0, c).data()).startswith(LONG_PARENT)
        )
        table.setColumnWidth(column, 360)
        image = _image(styled_app, dialog)
        _assert_long_path_fills_its_column(image, _cell(table, dialog, 0, column))
    finally:
        dialog.close()


@pytest.mark.parametrize("name", ["dark", "light"])
def test_selected_row_is_filled_with_the_selection_color(
    name: str, styled_app, tmp_path, monkeypatch
) -> None:
    theme.apply_theme(styled_app, name)
    window = _main_window(tmp_path, monkeypatch)
    expected = QColor((theme.DARK if name == "dark" else theme.LIGHT)["selection"]).name()
    try:
        for row in (0, 1):  # 交互の地色のどちらの行でも
            window.table.selectRow(row)
            image = _image(styled_app, window)
            for column in range(window.model.columnCount()):
                cell = _cell(window.table, window, row, column)
                assert image.pixelColor(cell.center().x(), cell.top() + 3).name() == expected
    finally:
        window.close()


@pytest.mark.parametrize(("before", "after"), [("dark", "light"), ("light", "dark")])
def test_tab_bar_follows_a_theme_switch(
    before: str, after: str, styled_app, tmp_path, monkeypatch
) -> None:
    theme.apply_theme(styled_app, before)
    window = _main_window(tmp_path, monkeypatch)
    try:
        _image(styled_app, window)
        theme.apply_theme(styled_app, after)
        image = _image(styled_app, window)
        bar = window.sidebar.findChild(QTabWidget).tabBar()
        for index in range(bar.count()):
            point = bar.mapTo(window, bar.tabRect(index).topLeft() + QPoint(4, 4))
            assert (image.pixelColor(point).lightness() > 128) == (after == "light"), index
    finally:
        window.close()
