"""内容索引が未完了の対象を、状態別に一覧表示する（W5-full）。

`content_status` は `FAILED`（抽出失敗）/ `TRUNCATED`（先頭のみ索引済み）/
`SKIPPED`（対象外）の3分類で、理由も併記する。理由はDBへ保存する際に長さを
制限しているため、破損文書の巨大な例外文字列で一覧やDBが肥大化しない。
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHeaderView,
    QLabel,
    QMenu,
    QPushButton,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nodivra.core.models import FileHit

STATUS_ORDER = ("FAILED", "TRUNCATED", "SKIPPED")

STATUS_LABELS: dict[str, tuple[str, str]] = {
    "FAILED": ("読み取れなかった", "抽出に失敗しました（破損・読み取り不可・タイムアウトなど）。"),
    "TRUNCATED": ("先頭のみ索引済み", "サイズ上限のため先頭部分だけ索引されています。全文は未索引です。"),
    "SKIPPED": ("対象外", "内容索引の対象外の拡張子、またはサイズ上限を超えています。"),
}

_COLUMNS = ("名前", "場所", "拡張子", "サイズ", "理由")


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024
    return f"{size} B"


class _IncompleteTableModel(QAbstractTableModel):
    def __init__(self, hits: list[FileHit], parent=None) -> None:
        super().__init__(parent)
        self._hits = hits

    def rowCount(self, parent=None) -> int:  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self._hits)

    def columnCount(self, parent=None) -> int:  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(_COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return _COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.DisplayRole):
        if not index.isValid():
            return None
        hit = self._hits[index.row()]
        column = index.column()
        if role == Qt.ToolTipRole and column == 4:
            return hit.content_error or "理由は記録されていません"
        if role != Qt.DisplayRole:
            return None
        if column == 0:
            return hit.name
        if column == 1:
            return hit.parent
        if column == 2:
            return hit.ext
        if column == 3:
            return _human_size(hit.size)
        if column == 4:
            return hit.content_error or "-"
        return None

    def hit_at(self, row: int) -> FileHit | None:
        return self._hits[row] if 0 <= row < len(self._hits) else None

    def all_hits(self) -> list[FileHit]:
        return list(self._hits)


class IncompleteContentDialog(QDialog):
    """状態別（FAILED/TRUNCATED/SKIPPED）タブで未完了の一覧を見せる。"""

    def __init__(
        self,
        results: dict[str, tuple[list[FileHit], bool]],
        *,
        on_open: Callable[[str], None],
        on_reveal: Callable[[str], None],
        on_export: Callable[[str, list[FileHit]], None],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("内容索引が未完了の項目")
        self.resize(760, 480)
        self._on_open = on_open
        self._on_reveal = on_reveal

        tabs = QTabWidget()
        for status in STATUS_ORDER:
            hits, truncated = results.get(status, ([], False))
            if not hits:
                continue
            label, description = STATUS_LABELS[status]
            title = f"{label}（{len(hits)}{'+' if truncated else ''}）"
            tabs.addTab(self._status_tab(description, hits, truncated, status, on_export), title)
        if tabs.count() == 0:
            empty = QLabel("内容索引が未完了の項目は見つかりませんでした。")
            empty.setContentsMargins(12, 12, 12, 12)
            tabs.addTab(empty, "完了")

        layout = QVBoxLayout(self)
        layout.addWidget(tabs)

    def _status_tab(
        self,
        description: str,
        hits: list[FileHit],
        truncated: bool,
        status: str,
        on_export: Callable[[str, list[FileHit]], None],
    ) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        desc = QLabel(description)
        desc.setWordWrap(True)
        layout.addWidget(desc)

        model = _IncompleteTableModel(hits, w)
        table = QTableView()
        table.setModel(model)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        # 折り返しが有効だと、長いパスが最初の区切り（`C:`）で改行され「C:…」しか見えない。
        table.setWordWrap(False)
        table.horizontalHeader().setStretchLastSection(True)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        table.doubleClicked.connect(lambda idx, m=model: self._open_row(m, idx.row()))
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(
            lambda pos, t=table, m=model: self._show_context_menu(t, m, pos)
        )
        layout.addWidget(table, 1)

        if truncated:
            note = QLabel(
                f"表示件数の上限に達したため、先頭 {len(hits)} 件だけを表示しています"
                "（他にも対象があります）。"
            )
            note.setWordWrap(True)
            note.setStyleSheet("font-size: 11px;")
            layout.addWidget(note)

        export_btn = QPushButton("CSV へ出力")
        export_btn.clicked.connect(lambda: on_export(status, model.all_hits()))
        layout.addWidget(export_btn)
        return w

    def _open_row(self, model: _IncompleteTableModel, row: int) -> None:
        hit = model.hit_at(row)
        if hit is not None:
            self._on_open(hit.path)

    def _show_context_menu(self, table: QTableView, model: _IncompleteTableModel, pos) -> None:
        index = table.indexAt(pos)
        if not index.isValid():
            return
        hit = model.hit_at(index.row())
        if hit is None:
            return
        menu = QMenu(table)
        menu.addAction("開く", lambda: self._on_open(hit.path))
        menu.addAction("フォルダで表示", lambda: self._on_reveal(hit.path))
        menu.exec(table.viewport().mapToGlobal(pos))
