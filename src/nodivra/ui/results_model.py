"""検索結果テーブルのモデル。

旧実装の QTableWidget（セルごとに QTableWidgetItem を生成）をやめ、
QAbstractTableModel にして数万件でも軽く保つ。
ストリーミング追加（ライブ検索）とカラムソートに対応。
"""

from __future__ import annotations

from datetime import datetime

from PySide6.QtCore import QAbstractTableModel, QFileInfo, QModelIndex, Qt
from PySide6.QtWidgets import QFileIconProvider

from nodivra.core.models import FileHit

COLUMNS = ("名前", "場所", "サイズ", "更新日時", "種類")
COL_NAME, COL_PARENT, COL_SIZE, COL_MTIME, COL_EXT = range(5)

_SORT_KEYS = {
    COL_NAME: lambda h: h.name.casefold(),
    COL_PARENT: lambda h: h.parent.casefold(),
    COL_SIZE: lambda h: h.size,
    COL_MTIME: lambda h: h.mtime,
    COL_EXT: lambda h: h.ext,
}


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:,.1f} {unit}"
        value /= 1024
    return f"{int(size)} B"


def format_mtime(mtime: float) -> str:
    try:
        return datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return "-"


class ResultsModel(QAbstractTableModel):
    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._hits: list[FileHit] = []
        self._sort_column: int | None = None
        self._sort_desc = False
        self._icon_provider = QFileIconProvider()
        self._icon_cache: dict[str, object] = {}

    # --- Qt model interface -------------------------------------------------
    def rowCount(self, parent=None) -> int:  # noqa: N802
        return 0 if parent is not None and parent.isValid() else len(self._hits)

    def columnCount(self, parent=None) -> int:  # noqa: N802
        return len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):  # noqa: N802
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return COLUMNS[section]
        return None

    def data(self, index: QModelIndex, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        hit = self._hits[index.row()]
        col = index.column()
        if role == Qt.DisplayRole:
            if col == COL_NAME:
                return hit.name
            if col == COL_PARENT:
                return hit.parent
            if col == COL_SIZE:
                return "" if hit.is_dir else human_size(hit.size)
            if col == COL_MTIME:
                return format_mtime(hit.mtime)
            return "フォルダ" if hit.is_dir else hit.ext
        if role == Qt.DecorationRole and col == COL_NAME:
            return self._icon_for(hit)
        if role == Qt.ToolTipRole:
            return hit.path
        if role == Qt.TextAlignmentRole and col == COL_SIZE:
            return int(Qt.AlignRight | Qt.AlignVCenter)
        return None

    def sort(self, column: int, order=Qt.AscendingOrder) -> None:
        self._sort_column = column
        self._sort_desc = order == Qt.DescendingOrder
        self._apply_sort()

    # --- 検索側インターフェース ---------------------------------------------
    def clear(self) -> None:
        self.beginResetModel()
        self._hits = []
        self.endResetModel()

    def append_hits(self, hits: list[FileHit]) -> None:
        """ストリーミング追加。ソート中でも追記し、最後に finalize() で整える。"""
        if not hits:
            return
        start = len(self._hits)
        self.beginInsertRows(QModelIndex(), start, start + len(hits) - 1)
        self._hits.extend(hits)
        self.endInsertRows()

    def set_hits(self, hits: list[FileHit]) -> None:
        self.beginResetModel()
        self._hits = list(hits)
        self.endResetModel()
        self._apply_sort()

    def finalize(self) -> None:
        """検索完了時に、選択中のソート順を反映し直す。"""
        self._apply_sort()

    def hit_at(self, row: int) -> FileHit | None:
        if 0 <= row < len(self._hits):
            return self._hits[row]
        return None

    def all_hits(self) -> list[FileHit]:
        return self._hits

    # --- 内部 ---------------------------------------------------------------
    def _apply_sort(self) -> None:
        if self._sort_column is None or not self._hits:
            return
        key = _SORT_KEYS[self._sort_column]
        self.layoutAboutToBeChanged.emit()
        old_hits = self._hits
        order = sorted(
            range(len(old_hits)), key=lambda row: key(old_hits[row]), reverse=self._sort_desc
        )
        self._hits = [old_hits[row] for row in order]
        # 選択・現在行は行番号で覚えられているので、同じファイルの新しい行へ付け替える
        # （しないと、選択中のファイルが別のファイルにすり替わる）。
        persistent = self.persistentIndexList()
        if persistent:
            new_rows = [0] * len(order)
            for new_row, old_row in enumerate(order):
                new_rows[old_row] = new_row
            self.changePersistentIndexList(
                persistent,
                [self.index(new_rows[index.row()], index.column()) for index in persistent],
            )
        self.layoutChanged.emit()

    def _icon_for(self, hit: FileHit):
        # フォルダは拡張子空のファイルとキャッシュキーが衝突しないよう分ける
        key = "\x00dir" if hit.is_dir else hit.ext
        icon = self._icon_cache.get(key)
        if icon is None:
            icon = self._icon_provider.icon(QFileInfo(hit.path))
            self._icon_cache[key] = icon
        return icon
