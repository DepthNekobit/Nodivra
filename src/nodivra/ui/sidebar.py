"""サイドバー: 検索フォルダの管理、インデックス操作、拡張子フィルタ。

v2.1 で 3 つのタブ（フォルダ / インデックス / フィルタ）に分割し、
フォルダ一覧に縦のスペースを最大限使えるようにした。
フォルダは「フォルダ名（太字）+ フルパス（中央省略）」の 2 行で表示するため、
深い階層のパスでも末尾のフォルダ名が読める。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime

from PySide6.QtCore import QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nodivra.core.models import (
    CONTENT_EXTRACTABLE_EXTENSIONS,
    AppConfig,
    RootEntry,
)
from nodivra.ui.progress_panel import ProgressPanel

logger = logging.getLogger(__name__)

EXT_PRESETS = {
    "文書": "txt, md, pdf, docx, xlsx, pptx",
    "画像": "png, jpg, jpeg, gif, webp, svg",
    "メディア": "mp3, mp4, wav, flac, mkv, mov",
    "コード": "py, js, ts, html, css, json, yaml",
    "COBOL": "cob, cbl, cpy",
    "C/C++": "c, h, cpp, cc, cxx, hpp",
    ".NET/Java": "cs, java",
}

# 入力欄へ任意文字列を打たせず、よく使う拡張子を個別に ON/OFF できるようにする。
# 旧設定にだけある拡張子も、_ensure_filter_button() で表示して失わない。
FILTER_EXTENSIONS = (
    "txt", "md", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "csv", "rtf",
    "odt", "ods", "odp", "jpg", "jpeg", "png", "gif", "webp", "svg", "bmp", "tiff",
    "mp3", "wav", "flac", "m4a", "mp4", "mkv", "mov", "avi", "py", "js", "ts",
    "tsx", "html", "css", "json", "yaml", "yml", "xml", "toml", "ini", "sql", "ps1",
    "zip", "7z", "rar", "tar", "gz",
    # COBOL / C / C++ / C# / Java とその他の主要言語（内容検索の対応可否は
    # `core.models.CONTENT_EXTRACTABLE_EXTENSIONS` を参照）。
    "cob", "cbl", "cpy", "pco",
    "c", "h", "cpp", "cc", "cxx", "hpp", "hh", "hxx", "inl",
    "cs", "csproj", "sln",
    "java", "jsp", "gradle", "properties",
    "go", "rs", "rb", "php", "swift", "kt", "scala", "sh", "pl", "vb", "vbs",
    "asm", "f90", "r", "lua", "dart",
)

PATH_ROLE = Qt.UserRole
NAME_ROLE = Qt.UserRole + 1  # 表示名（ラベル、無ければフォルダ名）
DETAIL_ROLE = PATH_ROLE      # 2 行目に出す補助テキスト（パス、条件の要約など）


def _path_key(path: str) -> str:
    """パスの重複判定キー（Windows の大小文字・区切り差を吸収する）。"""
    return os.path.normcase(os.path.normpath(path))


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:,.1f} {unit}"
        value /= 1024
    return f"{size} B"


class RootItemDelegate(QStyledItemDelegate):
    """一覧項目を「名前（太字）+ 補助テキスト」の 2 行で描画する。

    検索フォルダ一覧で使う。パスは中央省略（末尾のファイル名を残す）、
    それ以外は末尾省略が読みやすい。
    """

    def __init__(self, parent=None, *, detail_elide=Qt.ElideMiddle) -> None:
        super().__init__(parent)
        self._detail_elide = detail_elide

    def paint(self, painter, option, index) -> None:  # noqa: N802
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""  # テキストは自前で描くため、背景・選択・チェックボックスだけ任せる
        widget = opt.widget
        style = widget.style() if widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)

        rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, widget)
        path = index.data(PATH_ROLE) or ""
        name = index.data(NAME_ROLE) or os.path.basename(path.rstrip("\\/")) or path

        selected = bool(opt.state & QStyle.State_Selected)
        role = QPalette.HighlightedText if selected else QPalette.Text
        base = opt.palette.color(role)

        name_font = QFont(opt.font)
        name_font.setBold(True)
        path_font = QFont(opt.font)
        path_font.setPointSizeF(max(6.0, opt.font.pointSizeF() * 0.85))
        name_fm = QFontMetrics(name_font)
        path_fm = QFontMetrics(path_font)

        name_rect = QRect(rect.left(), rect.top() + 3, rect.width(), name_fm.height())
        path_rect = QRect(rect.left(), name_rect.bottom() + 1, rect.width(), path_fm.height())

        painter.save()
        painter.setFont(name_font)
        painter.setPen(base)
        painter.drawText(
            name_rect,
            int(Qt.AlignLeft | Qt.AlignVCenter),
            name_fm.elidedText(name, Qt.ElideRight, max(1, name_rect.width())),
        )
        dim = QColor(base)
        dim.setAlpha(150)
        painter.setFont(path_font)
        painter.setPen(dim)
        painter.drawText(
            path_rect,
            int(Qt.AlignLeft | Qt.AlignVCenter),
            path_fm.elidedText(path, self._detail_elide, max(1, path_rect.width())),
        )
        painter.restore()

    def sizeHint(self, option, index) -> QSize:  # noqa: N802
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        fm = QFontMetrics(opt.font)
        return QSize(super().sizeHint(option, index).width(), fm.height() * 2 + 10)


class RootListWidget(QListWidget):
    """ドラッグによる内部移動が完了したことを通知する検索フォルダ一覧。

    移動元の行が削除されるのは `startDrag()` 内の `drag->exec()` 復帰後になる
    ことがあるため、`dropEvent` ではなく `startDrag` の完了で並びを確定させる。
    """

    order_changed = Signal()

    def startDrag(self, supported_actions) -> None:  # noqa: N802
        super().startDrag(supported_actions)
        self.order_changed.emit()


class _ChipScrollArea(QScrollArea):
    """拡張子ボタンの格子を縦にだけスクロールさせる領域（Q-23）。

    `QScrollArea` の既定の最小幅は中身と無関係に小さいため、そのままでは格子が
    横に潰れて横スクロールが出る。最小幅だけは中身（格子）の最小幅＋縦スクロール
    バーの幅に合わせ、最小高は中身に連動させない（格子が何行あってもウィンドウの
    高さの下限を押し上げないため）。
    """

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        hint = super().minimumSizeHint()
        content = self.widget()
        if content is None:
            return hint
        width = (
            content.minimumSizeHint().width()
            + self.verticalScrollBar().sizeHint().width()
            + 2 * self.frameWidth()
        )
        return QSize(max(hint.width(), width), hint.height())


class RootEditDialog(QDialog):
    """検索フォルダの表示名・パスを編集するダイアログ。"""

    def __init__(self, label: str, path: str, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("フォルダの編集")
        self.resize(520, 150)

        form = QFormLayout()
        self.label_edit = QLineEdit(label)
        self.label_edit.setPlaceholderText("未入力ならフォルダ名を表示します")
        form.addRow("表示名", self.label_edit)

        path_row = QHBoxLayout()
        self.path_edit = QLineEdit(path)
        browse = QPushButton("参照...")
        browse.clicked.connect(self._browse)
        path_row.addWidget(self.path_edit, 1)
        path_row.addWidget(browse)
        form.addRow("パス", path_row)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def _browse(self) -> None:
        chosen = QFileDialog.getExistingDirectory(self, "フォルダを選択", self.path_edit.text())
        if chosen:
            self.path_edit.setText(chosen)

    def values(self) -> tuple[str, str]:
        return self.label_edit.text(), self.path_edit.text().strip()


class Sidebar(QFrame):
    roots_changed = Signal()
    filter_changed = Signal()
    index_settings_changed = Signal()
    index_refresh_requested = Signal(list, bool)  # roots, content_enabled
    index_cancel_requested = Signal()
    index_optimize_requested = Signal()
    remove_root_requested = Signal(str, bool)  # path, delete_index_data
    relocate_root_requested = Signal(str, str)  # old_path, new_path
    tag_filter_changed = Signal()
    duplicate_detection_requested = Signal()
    orphan_removal_requested = Signal()

    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.config = config
        self._loading = False
        self._active_index_operation: str | None = None
        self._cancel_requested_operation: str | None = None
        # 操作中に届いた状態更新は、進捗の行を押し下げないよう保留する（D-53 / S5）。
        self._pending_index_status_text: str | None = None
        # 登録フォルダごとの前回の索引件数（走査の進捗の目安、Q-25）。
        self._previous_file_counts: dict[str, int] = {}
        self._build_ui()
        self.reload_roots()
        self._load_filter()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(0)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        # 幅が足りないときは矢印で横スクロールする。ラベルを省略すると、
        # タブが区別できなくなるため省略しない。
        self.tabs.setElideMode(Qt.ElideNone)
        self.tabs.tabBar().setUsesScrollButtons(True)
        for page, label in (
            (self._folders_tab(), "フォルダ"),
            (self._index_tab(), "インデックス"),
            (self._filter_tab(), "フィルタ"),
            (self._tags_tab(), "タグ"),
        ):
            index = self.tabs.addTab(page, label)
            self.tabs.setTabToolTip(index, label)
        layout.addWidget(self.tabs)

    # --- タブ: フォルダ -------------------------------------------------------
    def _folders_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(6)

        head = QHBoxLayout()
        head.setSpacing(4)
        self.add_btn = QPushButton("＋ 追加")
        self.add_btn.setToolTip("検索対象フォルダを追加します")
        self.add_btn.clicked.connect(self._add_root)
        self.all_on_btn = QPushButton("すべて有効")
        self.all_on_btn.setToolTip("登録済みフォルダを全部チェックします")
        self.all_on_btn.clicked.connect(lambda: self._set_all_enabled(True))
        self.all_off_btn = QPushButton("すべて解除")
        self.all_off_btn.setToolTip("登録済みフォルダのチェックを全部外します")
        self.all_off_btn.clicked.connect(lambda: self._set_all_enabled(False))
        head.addWidget(self.add_btn)
        head.addStretch(1)
        head.addWidget(self.all_on_btn)
        head.addWidget(self.all_off_btn)
        layout.addLayout(head)

        self.root_list = RootListWidget()
        self.root_list.setToolTip(
            "チェックしたフォルダが検索対象になります\n"
            "ドラッグ、または「↑」「↓」で並べ替えると、この順序でインデックスを更新します"
        )
        self.root_list.setItemDelegate(RootItemDelegate(self.root_list))
        self.root_list.setUniformItemSizes(True)
        self.root_list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        # ドラッグで並べ替える（他アプリからのドロップは受け付けない）
        self.root_list.setDragDropMode(QAbstractItemView.InternalMove)
        self.root_list.setDefaultDropAction(Qt.MoveAction)
        self.root_list.setSelectionMode(QAbstractItemView.SingleSelection)
        self.root_list.itemChanged.connect(self._on_root_toggled)
        self.root_list.order_changed.connect(self._on_list_order_changed)
        layout.addWidget(self.root_list, 1)

        self.root_list.itemDoubleClicked.connect(lambda _i: self._edit_selected())

        self.roots_hint = QLabel("")
        self.roots_hint.setProperty("class", "sectionTitle")
        layout.addWidget(self.roots_hint)

        order_row = QHBoxLayout()
        order_row.setSpacing(4)
        self.move_up_btn = QPushButton("↑")
        self.move_up_btn.setToolTip("選択したフォルダを 1 つ上へ移動します（更新の走査順に反映）")
        self.move_up_btn.clicked.connect(lambda: self._move_selected(-1))
        self.move_down_btn = QPushButton("↓")
        self.move_down_btn.setToolTip("選択したフォルダを 1 つ下へ移動します（更新の走査順に反映）")
        self.move_down_btn.clicked.connect(lambda: self._move_selected(1))
        order_row.addWidget(QLabel("並べ替え"))
        order_row.addWidget(self.move_up_btn)
        order_row.addWidget(self.move_down_btn)
        order_row.addStretch(1)
        layout.addLayout(order_row)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(4)
        self.edit_btn = QPushButton("名前・パスを編集")
        self.edit_btn.setToolTip("選択したフォルダに表示名を付けたり、パスを変更できます")
        self.edit_btn.clicked.connect(self._edit_selected)
        self.remove_btn = QPushButton("外す")
        self.remove_btn.setObjectName("dangerBtn")
        self.remove_btn.clicked.connect(self._remove_selected)
        btn_row.addWidget(self.edit_btn, 1)
        btn_row.addWidget(self.remove_btn)
        layout.addLayout(btn_row)
        return w

    # --- タブ: インデックス ---------------------------------------------------
    def _index_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        self.index_status = QLabel("インデックスの状態を確認中...")
        self.index_status.setWordWrap(True)
        layout.addWidget(self.index_status)

        self.content_check = QCheckBox("ファイル内容も索引する（内容検索用）")
        self.content_check.setChecked(self.config.index.content_enabled)
        self.content_check.setToolTip(
            "オフにして更新すると、作成済みの内容索引は削除されます（タグは残ります）。\n"
            "オンに戻して更新すると作り直します。起動時の自動更新もこの選択に従います。"
        )
        self.content_check.toggled.connect(self._on_content_enabled_changed)
        layout.addWidget(self.content_check)

        self.fts_optimize_check = QCheckBox("更新後に全文インデックスを統合する")
        self.fts_optimize_check.setChecked(self.config.index.optimize_fts_after_update)
        self.fts_optimize_check.setToolTip(
            "大規模な内容更新の後に検索用インデックスを統合します。\n"
            "更新時間が長くなるため、通常はオフのままで問題ありません。"
        )
        self.fts_optimize_check.toggled.connect(self._on_fts_optimize_changed)
        layout.addWidget(self.fts_optimize_check)

        idx_row = QHBoxLayout()
        self.refresh_btn = QPushButton("インデックス更新")
        self.refresh_btn.setObjectName("primaryBtn")
        self.refresh_btn.clicked.connect(self._request_refresh)
        self.cancel_btn = QPushButton("中止")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self.index_cancel_requested.emit)
        idx_row.addWidget(self.refresh_btn, 1)
        idx_row.addWidget(self.cancel_btn)
        layout.addLayout(idx_row)

        # 中止要求など、特定の段階に属さない案内文。操作中は2行ぶんの高さを
        # 予約し（D-53 / S5）、文言が1行から2行へ変わっても進捗の行を押し下げない。
        self.index_detail = QLabel("")
        self.index_detail.setWordWrap(True)
        self.index_detail.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.index_detail)
        self._index_detail_reserved_heights: dict[str, int] = {}
        self._index_detail_default_max_height = self.index_detail.maximumHeight()

        # 総数が分からない段階は状態表示だけ、総数がある段階だけをバーで示す。
        # 開始時に固定高を予約するため、長いパスでもサイドバーが上下に揺れない。
        self.progress_panel = ProgressPanel()
        layout.addWidget(self.progress_panel)

        layout.addSpacing(6)
        maint_title = QLabel("メンテナンス")
        maint_title.setProperty("class", "sectionTitle")
        layout.addWidget(maint_title)

        self.db_size_label = QLabel("")
        self.db_size_label.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.db_size_label)

        # 更新中は進捗へ視線を集めるため、実行できないメンテナンス操作だけ隠す。
        # DBサイズ表示は残し、何が隠れたかを曖昧にしない。
        self.maintenance_actions = QWidget()
        maintenance_layout = QVBoxLayout(self.maintenance_actions)
        maintenance_layout.setContentsMargins(0, 0, 0, 0)
        maintenance_layout.setSpacing(8)

        self.optimize_btn = QPushButton("DB を最適化")
        self.optimize_btn.setToolTip(
            "全文インデックスの統合・断片化の解消・空き領域の回収を行います\n"
            "（削除や大量更新のあと、DB サイズを縮小できます）"
        )
        self.optimize_btn.clicked.connect(self.index_optimize_requested.emit)
        maintenance_layout.addWidget(self.optimize_btn)

        # DB最適化（索引の中身を変えない）とは性質が違う操作のため、
        # ボタンを分ける（W4）。実ファイル・実フォルダが無くなった索引行を
        # 検出して削除するが、実行前に必ず件数を確認できる。
        self.remove_orphans_btn = QPushButton("存在しない項目の索引を削除")
        self.remove_orphans_btn.setToolTip(
            "DB にはあるが実体（実ファイル・実フォルダ）が見つからない索引行を"
            "検出して削除します\n"
            "実ファイルは一切変更しません。実行前に件数を確認できます。"
        )
        self.remove_orphans_btn.clicked.connect(self.orphan_removal_requested.emit)
        maintenance_layout.addWidget(self.remove_orphans_btn)
        layout.addWidget(self.maintenance_actions)

        layout.addStretch(1)
        return w

    def _on_content_enabled_changed(self, enabled: bool) -> None:
        self.config.index.content_enabled = enabled
        self.index_settings_changed.emit()

    def _on_fts_optimize_changed(self, enabled: bool) -> None:
        self.config.index.optimize_fts_after_update = enabled
        self.index_settings_changed.emit()

    # --- タブ: フィルタ -------------------------------------------------------
    def _filter_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)

        hint = QLabel("拡張子ごとにボタンを ON/OFF して絞り込みます。\nすべて OFF のときは絞り込みません。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        control_row = QHBoxLayout()
        control_row.setSpacing(4)
        self.filter_all_on_btn = QPushButton("すべて ON")
        self.filter_all_on_btn.setToolTip("表示中の拡張子をすべて選択します")
        self.filter_all_on_btn.clicked.connect(lambda: self._set_all_filter_extensions(True))
        self.filter_all_off_btn = QPushButton("すべて OFF")
        self.filter_all_off_btn.setToolTip("拡張子の絞り込みを解除します")
        self.filter_all_off_btn.clicked.connect(lambda: self._set_all_filter_extensions(False))
        control_row.addWidget(self.filter_all_on_btn)
        control_row.addWidget(self.filter_all_off_btn)
        control_row.addStretch(1)
        layout.addLayout(control_row)

        self.filter_buttons: dict[str, QPushButton] = {}
        # 格子だけをスクロールさせる。ボタンが 85 個（4 列×22 行）あり、そのまま
        # 並べるとこのタブの最小高がウィンドウ全体の高さの下限を決めていた（Q-23）。
        chip_host = QWidget()
        chip_host.setObjectName("filterChipHost")
        self.filter_grid = QGridLayout(chip_host)
        self.filter_grid.setContentsMargins(0, 0, 0, 0)
        self.filter_grid.setHorizontalSpacing(4)
        self.filter_grid.setVerticalSpacing(4)
        self.filter_grid.setAlignment(Qt.AlignTop)
        for extension in FILTER_EXTENSIONS:
            self._ensure_filter_button(extension)
        self.filter_scroll = _ChipScrollArea()
        self.filter_scroll.setObjectName("filterChipScroll")
        self.filter_scroll.setFrameShape(QFrame.NoFrame)
        self.filter_scroll.setWidgetResizable(True)
        self.filter_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.filter_scroll.setWidget(chip_host)
        layout.addWidget(self.filter_scroll, 1)

        # プリセットは 4 列に折り返す。7 個を 1 行に並べると、サイドバーの幅では
        # ボタンが潰れてラベルが欠けた（Q-46）。
        preset_grid = QGridLayout()
        preset_grid.setHorizontalSpacing(4)
        preset_grid.setVerticalSpacing(4)
        for index, (label, exts) in enumerate(EXT_PRESETS.items()):
            btn = QPushButton(label)
            btn.setStyleSheet("padding: 4px 8px; font-size: 11px;")
            btn.clicked.connect(lambda _=False, e=exts: self._apply_preset(e))
            preset_grid.addWidget(btn, index // 4, index % 4)
        layout.addLayout(preset_grid)
        return w

    # --- タブ: タグ ---------------------------------------------------------
    def _tags_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(6, 8, 6, 6)
        layout.setSpacing(8)
        hint = QLabel("選んだタグを含む項目だけ、インデックス検索で表示します。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.tag_list = QListWidget()
        self.tag_list.setSelectionMode(QAbstractItemView.MultiSelection)
        self.tag_list.itemSelectionChanged.connect(self.tag_filter_changed.emit)
        layout.addWidget(self.tag_list, 1)
        clear = QPushButton("タグ絞り込みを解除")
        clear.clicked.connect(self.tag_list.clearSelection)
        layout.addWidget(clear)
        self.duplicates_btn = QPushButton("重複ファイルを検出")
        self.duplicates_btn.setToolTip("同サイズの候補だけをSHA-256で照合します。更新中は実行できません。")
        self.duplicates_btn.clicked.connect(self.duplicate_detection_requested.emit)
        layout.addWidget(self.duplicates_btn)
        return w

    def current_tag_filter(self) -> set[str] | None:
        names = {item.data(Qt.UserRole) for item in self.tag_list.selectedItems()}
        return {str(name) for name in names if name} or None

    def reload_tags(self, items: list[tuple[str, int]]) -> None:
        selected = self.current_tag_filter()
        self.tag_list.blockSignals(True)
        self.tag_list.clear()
        for name, count in items:
            item = QListWidgetItem(f"{name} ({count:,})")
            item.setData(Qt.UserRole, name)
            item.setSelected(name in (selected or set()))
            self.tag_list.addItem(item)
        self.tag_list.blockSignals(False)

    # --- 検索フォルダ ---------------------------------------------------------
    def reload_roots(self) -> None:
        self._loading = True
        self.root_list.clear()
        for entry in self.config.roots:
            item = QListWidgetItem()
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if entry.enabled else Qt.Unchecked)
            item.setData(PATH_ROLE, entry.path)
            item.setData(NAME_ROLE, entry.display_name())
            item.setText(entry.display_name())  # 補助（アクセシビリティ・型フォールバック用）
            item.setToolTip(entry.path)  # カーソルを合わせるとフルパスを表示
            self.root_list.addItem(item)
        self._loading = False
        self._update_roots_hint()

    def enabled_roots(self) -> list[str]:
        """検索・インデックス更新の対象を、利用者が並べた順序のまま返す。"""
        return [e.path for e in self.config.roots if e.enabled]

    # --- 並べ替え -------------------------------------------------------------
    def _entry_index_for_row(self, row: int) -> int:
        """一覧の行から `config.roots` の位置を引く（パス照合なので並べ替えに強い）。"""
        if row < 0 or row >= self.root_list.count():
            return -1
        path = self.root_list.item(row).data(PATH_ROLE)
        for index, entry in enumerate(self.config.roots):
            if entry.path == path:
                return index
        return -1

    def _on_list_order_changed(self) -> None:
        """ドラッグでの内部移動を `config.roots` へ反映する。"""
        if self._loading:
            return
        order = [
            self.root_list.item(i).data(PATH_ROLE) for i in range(self.root_list.count())
        ]
        by_path = {entry.path: entry for entry in self.config.roots}
        reordered = [by_path[path] for path in order if path in by_path]
        listed = set(order)
        # 一覧に現れなかった登録は末尾に残し、ドラッグ操作で登録が消えないようにする。
        reordered.extend(entry for entry in self.config.roots if entry.path not in listed)
        if [e.path for e in reordered] == [e.path for e in self.config.roots]:
            return  # ドロップが取り消された場合など、並びが変わっていなければ何もしない
        self.config.roots = reordered
        self.reload_roots()
        self.roots_changed.emit()

    def _move_selected(self, delta: int) -> None:
        """選択中のフォルダを 1 つ上下へ動かす（ドラッグが使いにくい場合の代替）。"""
        index = self._entry_index_for_row(self.root_list.currentRow())
        if index < 0:
            return
        target = index + delta
        if not 0 <= target < len(self.config.roots):
            return
        roots = self.config.roots
        roots[index], roots[target] = roots[target], roots[index]
        self.reload_roots()
        self.root_list.setCurrentRow(target)
        self.roots_changed.emit()

    def _update_roots_hint(self) -> None:
        total = len(self.config.roots)
        enabled = len(self.enabled_roots())
        self.roots_hint.setText(f"{enabled}/{total} フォルダが検索対象" if total else "")

    def _add_root(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "検索フォルダを選択")
        if not path:
            return
        norm = os.path.normpath(path)
        if any(_path_key(e.path) == _path_key(norm) for e in self.config.roots):
            return
        self.config.roots.append(RootEntry(path=norm, enabled=True))
        self.reload_roots()
        self.roots_changed.emit()

    def _set_all_enabled(self, enabled: bool) -> None:
        changed = False
        for entry in self.config.roots:
            if entry.enabled != enabled:
                entry.enabled = enabled
                changed = True
        if changed:
            self.reload_roots()
            self.roots_changed.emit()

    def _edit_selected(self) -> None:
        row = self._entry_index_for_row(self.root_list.currentRow())
        if row < 0:
            QMessageBox.information(self, "編集", "編集するフォルダを一覧から選んでください。")
            return
        entry = self.config.roots[row]
        dialog = RootEditDialog(entry.label, entry.path, self)
        if dialog.exec() != QDialog.Accepted:
            return
        new_label, new_path = dialog.values()
        # パス欄に触れていなければ、古い設定の非正規な綴りもそのままにする（表示名だけの変更）。
        if not new_path or new_path == entry.path:
            new_path = entry.path
        else:
            new_path = os.path.normpath(new_path)
        # 別のフォルダと同じパスにはできない
        if any(
            i != row and _path_key(e.path) == _path_key(new_path)
            for i, e in enumerate(self.config.roots)
        ):
            QMessageBox.warning(self, "編集", "同じパスのフォルダがすでに登録されています。")
            return
        old_path = entry.path
        entry.label = new_label.strip()
        self.reload_roots()
        self.roots_changed.emit()
        if new_path != old_path:
            # 設定のパスは、索引（手動タグを含む）の移動に成功してから変える（D-64）。
            self.relocate_root_requested.emit(old_path, new_path)

    def _remove_selected(self) -> None:
        row = self._entry_index_for_row(self.root_list.currentRow())
        if row < 0:
            return
        path = self.config.roots[row].path

        box = QMessageBox(self)
        box.setWindowTitle("フォルダを外す")
        box.setText(f"{path}\nを検索対象から外します。")
        both = box.addButton("インデックスも削除", QMessageBox.DestructiveRole)
        only = box.addButton("外すだけ", QMessageBox.AcceptRole)
        box.addButton("キャンセル", QMessageBox.RejectRole)
        box.exec()
        clicked = box.clickedButton()
        if clicked not in (both, only):
            return
        if clicked is both:
            # DB 削除に成功するまで登録を保持し、失敗時に復旧操作を不要にする。
            self.remove_root_requested.emit(path, True)
        else:
            self.config.roots = [e for e in self.config.roots if e.path != path]
            self.reload_roots()
            self.remove_root_requested.emit(path, False)
            self.roots_changed.emit()

    def _on_root_toggled(self, item: QListWidgetItem) -> None:
        if self._loading:
            return
        # ドラッグ移動の途中でも取り違えないよう、行番号ではなくパスで対応付ける。
        index = self._entry_index_for_row(self.root_list.row(item))
        if index >= 0:
            self.config.roots[index].enabled = item.checkState() == Qt.Checked
            self._update_roots_hint()
            self.roots_changed.emit()

    # --- インデックス ---------------------------------------------------------
    def request_refresh(self) -> None:
        """メインメニューなど、サイドバー外からインデックス更新を要求する。"""
        self._request_refresh()

    def _request_refresh(self) -> None:
        roots = self.enabled_roots()
        if roots:
            self.index_refresh_requested.emit(roots, self.content_check.isChecked())

    def set_indexing(self, active: bool) -> None:
        self.set_index_operation("refresh" if active else None)

    def set_optimizing(self, active: bool) -> None:
        self.set_index_operation("optimize" if active else None)

    def set_removing(self, active: bool, path: str = "") -> None:
        self.set_index_operation("remove" if active else None)
        if active:
            self.index_detail.setText(f"索引データを削除中...\n登録フォルダ: {path}")

    def set_relocating(self, active: bool, path: str = "") -> None:
        self.set_index_operation("relocate" if active else None)
        if active:
            self.index_detail.setText(f"索引を移動中...\n新しいパス: {path}")

    def set_detecting_duplicates(self, active: bool) -> None:
        self.set_index_operation("duplicate" if active else None)
        if active:
            self.index_detail.setText("重複候補をSHA-256で照合中...")

    def set_removing_orphans(self, active: bool) -> None:
        self.set_index_operation("orphan" if active else None)

    _INDEX_DETAIL_CANCEL_TARGETS = {
        "refresh": "インデックス更新",
        "optimize": "DB 最適化",
        "remove": "索引データの削除",
        "relocate": "索引の移動",
        "duplicate": "重複ファイルの照合",
        "orphan": "存在しない項目の索引削除",
    }

    def _index_detail_sample_messages(self, operation: str) -> tuple[str, ...]:
        """その操作中に `index_detail` へ実際に出せる文言（S5 の予約対象）。

        操作ごとに出せる文言が違うため、他の操作の文言も含めた全体の
        最大値を予約すると、その操作では出ない長い文言（例: `orphan` の
        中止案内）のぶんまで毎回予約してしまう。操作の種類ごとに、その
        操作で出うる文言だけを対象に高さを測る。
        """
        target = self._INDEX_DETAIL_CANCEL_TARGETS.get(operation)
        messages = [f"{target}の中止を要求しました。\n現在の安全な中断点で反映されます。"] if target else []
        if operation == "remove":
            messages.append("索引データを削除中...\n登録フォルダ: C:/")
        elif operation == "relocate":
            messages.append("索引を移動中...\n新しいパス: C:/")
        elif operation == "duplicate":
            messages.append("重複候補をSHA-256で照合中...")
        return tuple(messages)

    def _measure_index_detail_reserved_height(self, operation: str) -> int:
        """`index_detail` にその操作中に出る文言が収まる高さを、実際に描画させて測る。

        フォントメトリクスの行間だけから計算すると、折り返しレイアウトが実際に
        使う高さと数px 食い違うことがあるため、実在する文言そのものを一時的に
        差し込んで `sizeHint()` で測る（測定後は元の文言に戻す）。
        """
        original_text = self.index_detail.text()
        tallest = 0
        for message in self._index_detail_sample_messages(operation):
            self.index_detail.setText(message)
            tallest = max(tallest, self.index_detail.sizeHint().height())
        self.index_detail.setText(original_text)
        return tallest

    def set_index_operation(self, operation: str | None) -> None:
        """更新・最適化・削除の排他状態と中止ボタンを一括更新する。"""
        self._active_index_operation = operation
        self._cancel_requested_operation = None
        active = operation is not None
        cancellable = operation in {
            "refresh", "optimize", "remove", "relocate", "duplicate", "orphan"
        }
        self.refresh_btn.setEnabled(not active)
        self.optimize_btn.setEnabled(not active)
        self.remove_orphans_btn.setEnabled(not active)
        self.fts_optimize_check.setEnabled(not active)
        self.cancel_btn.setEnabled(cancellable)
        self.add_btn.setEnabled(not active)
        self.edit_btn.setEnabled(not active)
        self.remove_btn.setEnabled(not active)
        self.root_list.setEnabled(not active)
        self.all_on_btn.setEnabled(not active)
        self.all_off_btn.setEnabled(not active)
        self.move_up_btn.setEnabled(not active)
        self.move_down_btn.setEnabled(not active)
        self.duplicates_btn.setEnabled(not active)
        if active:
            # index_detail の高さを操作の開始時点で予約する。文言が
            # 1行から2行へ変わっても、進捗の行の位置は動かない（D-53 / S5）。
            if operation not in self._index_detail_reserved_heights:
                self._index_detail_reserved_heights[operation] = self._measure_index_detail_reserved_height(
                    operation
                )
            self.index_detail.setFixedHeight(self._index_detail_reserved_heights[operation])
            self.progress_panel.begin_operation(
                operation, content_enabled=self.content_check.isChecked()
            )
            self.tabs.setCurrentIndex(1)
        else:
            self.index_detail.setText("")
            self.index_detail.setMinimumHeight(0)
            self.index_detail.setMaximumHeight(self._index_detail_default_max_height)
            self.progress_panel.hide_all()
            if self._pending_index_status_text is not None:
                self.index_status.setText(self._pending_index_status_text)
                self._pending_index_status_text = None
        self.maintenance_actions.setHidden(operation == "refresh")

    def show_cancel_requested(self, operation: str) -> None:
        if operation == "optimize":
            target = "DB 最適化"
        elif operation == "remove":
            target = "索引データの削除"
        elif operation == "relocate":
            target = "索引の移動"
        elif operation == "duplicate":
            target = "重複ファイルの照合"
        elif operation == "orphan":
            target = "存在しない項目の索引削除"
        else:
            target = "インデックス更新"
        self._cancel_requested_operation = operation
        self.cancel_btn.setEnabled(False)
        self.index_detail.setText(
            f"{target}の中止を要求しました。\n現在の安全な中断点で反映されます。"
        )

    def show_optimize_progress(self, payload: dict) -> None:
        if self._cancel_requested_operation == "optimize":
            return
        self.progress_panel.apply(
            "optimize",
            detail=str(payload.get("current", "")),
            done=payload.get("done"),
            total=payload.get("total"),
        )

    def show_orphan_progress(self, payload: dict) -> None:
        if self._cancel_requested_operation == "orphan":
            return
        root = payload.get("root", "")
        detail = f"登録フォルダ: {root}\n{payload.get('current', '')}" if root else str(
            payload.get("current", "")
        )
        self.progress_panel.apply(
            "orphan", detail=detail, done=payload.get("done"), total=payload.get("total")
        )

    def show_remove_progress(self, payload: dict) -> None:
        if self._cancel_requested_operation == "remove":
            return
        # 一括削除では「何個目のルートか」が root_index/root_total に載る
        # （このルート自身の削除段階の done/total とは別軸。W1）。
        root_index = payload.get("root_index")
        root_total = payload.get("root_total")
        position = f"（{root_index}/{root_total}） " if root_index and root_total else ""
        detail = (
            f"{position}{payload.get('current', '索引データを削除中...')}\n"
            f"登録フォルダ: {payload.get('root', '-')}"
        )
        self.progress_panel.apply(
            "remove", detail=detail, done=payload.get("done"), total=payload.get("total")
        )

    def show_relocate_progress(self, payload: dict) -> None:
        if self._cancel_requested_operation == "relocate":
            return
        detail = f"{payload.get('current', '索引を移動中...')}\n新しいパス: {payload.get('root', '-')}"
        self.progress_panel.apply(
            "relocate", detail=detail, done=payload.get("done"), total=payload.get("total")
        )

    def show_index_progress(self, payload: dict) -> None:
        if self._cancel_requested_operation == "refresh":
            return
        phase = payload.get("phase", "")
        root = payload.get("root", "")
        root_line = f"登録フォルダ: {root}" if root else "登録フォルダ: -"
        if phase == "scan":
            current = payload.get("current", "")
            # 総数は走査が終わるまで分からない。前回の更新で得た件数を目安に添える（Q-25）。
            previous = self._previous_file_counts.get(root)
            estimate = f"前回 {previous:,} 件" if previous is not None else "前回なし"
            detail = (
                f"{root_line}\n"
                f"走査中: {payload.get('files', 0):,} / {estimate}"
                f"（{payload.get('dirs', 0):,} フォルダ）"
            )
            if current.startswith("差分"):
                detail += f"\n処理: {current}"
            elif current:
                detail += f"\n現在のディレクトリ: {current}"
            self.progress_panel.apply("scan", detail=detail)
        elif phase == "metadata":
            total = int(payload.get("total", payload.get("files", 0)))
            done = int(payload.get("done", 0))
            detail = (
                f"{root_line}\n"
                f"メタデータを比較中: {done:,} / {total:,}\n"
                f"{payload.get('current', '')}"
            )
            self.progress_panel.apply("metadata", detail=detail, done=done, total=total)
        elif phase == "write":
            total = int(payload.get("total", 0))
            done = int(payload.get("done", total))
            detail = (
                f"{root_line}\n"
                f"DBへ反映中: {done:,} / {total:,}\n"
                f"{payload.get('current', '')}"
            )
            self.progress_panel.apply("write", detail=detail, done=done, total=total)
        elif phase == "tag":
            total = int(payload.get("total", 0))
            done = int(payload.get("done", 0))
            detail = (
                f"{root_line}\n"
                f"タグを補完中: {done:,} / {total:,}\n"
                f"{payload.get('current', '')}"
            )
            self.progress_panel.apply("tag", detail=detail, done=done, total=total)
        elif phase == "content":
            total = int(payload.get("total", 0))
            done = int(payload.get("done", 0))
            text = f"{root_line}\n内容を索引中: {done:,} / {total:,}"
            current = payload.get("current", "")
            if current:
                text += f"\n現在の対象: {current}"
            self.progress_panel.apply("content", detail=text, done=done, total=total)
        else:
            logger.warning("show_index_progress: 未知の phase を無視しました: %r", phase)

    def show_root_status(self, status: dict[str, dict]) -> None:
        db_info = status.pop("__db__", None)  # ルート状態と DB 全体情報を分離
        tag_info = status.pop("__tags__", None)
        if tag_info is not None:
            self.reload_tags(list(tag_info.get("items", [])))
        indexed = [s for s in status.values() if s.get("indexed")]
        # 次の更新の走査で、総数の目安として前回の件数を出す（Q-25）。
        for path, st in status.items():
            if st.get("indexed"):
                self._previous_file_counts[path] = int(st.get("file_count") or 0)
            else:
                self._previous_file_counts.pop(path, None)
        if not indexed:
            status_text = "インデックス未作成（ライブ検索は利用可能）"
        else:
            files = sum(int(s.get("file_count") or 0) for s in indexed)
            contents = sum(int(s.get("content_count") or 0) for s in indexed)
            latest = max((s.get("last_indexed_at") or 0) for s in indexed)
            when = datetime.fromtimestamp(latest).strftime("%Y-%m-%d %H:%M") if latest else "-"
            partial = sum(1 for s in indexed if s.get("scan_partial") is True)
            partial_note = (
                f"\n走査が未完了: {partial} フォルダ（検索結果が欠ける可能性あり）"
                if partial
                else ""
            )
            # 内容索引が未完了でも名前検索は使える。状態を隠さず併記する。
            # 内容索引を意図的に無効化したルートは content_complete も False に
            # なるため、両方をそのまま数えると「無効」と「未完了（再試行される）」
            # という矛盾する2つの注記が同じルートに対して出てしまう。下の一覧の
            # ツールチップと同じ if/elif の排他関係に合わせる。
            unavailable = sum(1 for s in indexed if s.get("content_available") is False)
            incomplete = sum(
                1
                for s in indexed
                if s.get("content_available") is not False and s.get("content_complete") is False
            )
            unavailable_note = (
                f"\n内容索引は無効: {unavailable} フォルダ"
                if unavailable
                else ""
            )
            incomplete_note = (
                f"\n内容索引が未完了: {incomplete} フォルダ（名前検索は利用可）"
                if incomplete
                else ""
            )
            status_text = (
                f"{len(indexed)}/{len(status)} フォルダ索引済み・{files:,} 件\n"
                f"内容索引 {contents:,} 件・最終更新 {when}"
                f"{partial_note}{unavailable_note}{incomplete_note}"
            )
        self._set_index_status_text(status_text)
        if db_info is not None:
            self.db_size_label.setText(f"DB サイズ: {_human_size(int(db_info.get('size') or 0))}")
        for i in range(self.root_list.count()):
            item = self.root_list.item(i)
            path = item.data(PATH_ROLE)
            st = status.get(path)
            if st and st.get("indexed"):
                notes = [f"{path}\n索引済み: {st.get('file_count', 0):,} 件"]
                if st.get("scan_partial") is True:
                    notes.append("走査未完了（検索結果が欠ける可能性あり）")
                if st.get("content_available") is False:
                    notes.append("内容索引は無効")
                elif st.get("content_complete") is False:
                    notes.append("内容索引未完了（名前検索は利用可）")
                item.setToolTip("\n".join(notes))
            else:
                item.setToolTip(f"{path}\n未索引（ライブ検索のみ）")

    def show_root_status_error(self, message: str, *, retrying: bool) -> None:
        """状態を取得できなかったことを示す。フォルダごとの表示は最後に取得できたまま残す。"""
        note = "自動で取り直します。" if retrying else "次のインデックス更新の後に取り直します。"
        self._set_index_status_text(
            f"インデックスの状態を取得できませんでした（{message}）\n{note}"
        )

    def _set_index_status_text(self, text: str) -> None:
        # 操作中に届いた更新は進捗の行を押し下げないよう保留し、操作の終了時
        # （set_index_operation）にまとめて反映する（D-53 / S5）。注記
        # （走査未完了・内容索引の無効／未完了）を隠す方法は取らない。
        if self._active_index_operation is not None:
            self._pending_index_status_text = text
        else:
            self.index_status.setText(text)

    # --- フィルタ -------------------------------------------------------------
    def _load_filter(self) -> None:
        s = self.config.search
        # 表示を設定から復元する間は、変更シグナルで設定へ書き戻さない。
        # setChecked() は入力欄より先に toggled を発火させるため、ガードが無いと
        # まだ空の入力欄を読んで保存済みの拡張子リストを消してしまう。
        self._loading = True
        try:
            for extension in s.ext_filter:
                self._ensure_filter_button(extension)
            selected = set(s.ext_filter) if s.ext_filter_enabled else set()
            for extension, button in self.filter_buttons.items():
                button.setChecked(extension in selected)
        finally:
            self._loading = False

    def _apply_preset(self, exts: str) -> None:
        selected = {part.strip().lower().lstrip(".") for part in exts.split(",") if part.strip()}
        self._loading = True
        try:
            for extension in selected:
                self._ensure_filter_button(extension)
            for extension, button in self.filter_buttons.items():
                button.setChecked(extension in selected)
        finally:
            self._loading = False
        self._on_filter_changed()

    def _ensure_filter_button(self, extension: str) -> None:
        """Add one persisted extension as a checkable button, once."""
        normalized = extension.strip().lower().lstrip(".")
        if not normalized or normalized in self.filter_buttons:
            return
        button = QPushButton(f".{normalized}")
        button.setObjectName("filterChip")
        button.setProperty("class", "filterChip")
        button.setCheckable(True)
        if normalized in CONTENT_EXTRACTABLE_EXTENSIONS:
            tooltip = f".{normalized} ファイルを絞り込み対象にする"
        else:
            # 名前検索では機能するが、内容の抽出には対応していない拡張子。
            # ボタン自体は無効化しない（名前検索の絞り込みとしては有効なため）。
            tooltip = (
                f".{normalized} ファイルを絞り込み対象にする\n"
                "（内容検索には対応していません。名前検索では使えます）"
            )
        button.setToolTip(tooltip)
        button.toggled.connect(self._on_filter_changed)
        index = len(self.filter_buttons)
        self.filter_grid.addWidget(button, index // 4, index % 4)
        self.filter_buttons[normalized] = button

    def _set_all_filter_extensions(self, enabled: bool) -> None:
        self._loading = True
        try:
            for button in self.filter_buttons.values():
                button.setChecked(enabled)
        finally:
            self._loading = False
        self._on_filter_changed()

    def _on_filter_changed(self) -> None:
        if self._loading:
            return
        s = self.config.search
        s.ext_filter = [
            extension for extension, button in self.filter_buttons.items() if button.isChecked()
        ]
        s.ext_filter_enabled = bool(s.ext_filter)
        self.filter_changed.emit()

    def current_ext_filter(self) -> set[str] | None:
        s = self.config.search
        if s.ext_filter_enabled and s.ext_filter:
            return set(s.ext_filter)
        return None

    def load_filter_from_settings(self) -> None:
        """設定側で変わった拡張子フィルタを、フィルタタブの表示へ反映する。"""
        self._load_filter()
