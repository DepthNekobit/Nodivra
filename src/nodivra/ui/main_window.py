"""メインウィンドウ。

レイアウト:
  [検索バー: ☰  名前検索  対象  エンジン  内容検索  検索  中止  ⚙]
  [サイドバー | 結果テーブル / スニペット]
  [ステータスバー]
"""

from __future__ import annotations

import contextlib
import csv
import logging
import os
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QSize, QStringListModel, Qt, QThreadPool, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableView,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nodivra import __version__
from nodivra.core.config import ConfigManager, UnsupportedConfigVersionError
from nodivra.core.models import NameBackend, NameTarget
from nodivra.core.paths import db_path, log_dir
from nodivra.core.performance import apply_profile, detected_profile
from nodivra.search.matcher import compile_matcher
from nodivra.search.query import ParseResult, QuerySyntaxError, parse_query
from nodivra.services.control import CancelToken
from nodivra.services.network_throttle import location_key
from nodivra.ui import theme
from nodivra.ui.help_dialog import HelpDialog
from nodivra.ui.incomplete_dialog import STATUS_LABELS, IncompleteContentDialog
from nodivra.ui.results_model import (
    COL_MTIME,
    COL_NAME,
    COL_PARENT,
    ResultsModel,
    format_mtime,
    human_size,
)
from nodivra.ui.settings_dialog import SettingsDialog
from nodivra.ui.sidebar import Sidebar
from nodivra.ui.window_presets import (
    WINDOW_PRESETS,
    WindowPreset,
    constrain_to_allowed_aspect,
    fit_to_available,
    nearest_allowed_aspect,
)
from nodivra.ui.workers import (
    DuplicateWorker,
    ImagePreviewWorker,
    IncompleteContentWorker,
    IndexBulkRemoveWorker,
    IndexOptimizeWorker,
    IndexOrphanRemoveWorker,
    IndexRefreshWorker,
    IndexRelocateWorker,
    IndexRemoveWorker,
    IndexSearchWorker,
    LiveSearchWorker,
    RootStatusWorker,
    SnippetWorker,
    TagLoadWorker,
    TagSaveWorker,
)

logger = logging.getLogger(__name__)

# 同じ場所（サーバーやドライブ）から同時に読み込む画像プレビューの上限。検索とは別のプールで動かす。
MAX_RUNNING_PREVIEWS = 2
# 索引の状態を取得できなかったとき、取り直すまでの間隔と回数。
STATUS_RETRY_MS = 3000
STATUS_RETRY_LIMIT = 5

INCREMENTAL_DEBOUNCE_MS = 300
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@")
IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "bmp", "webp", "svg", "tif", "tiff", "heic"}
_INCOMPLETE_CONTENT_LIMIT = 500  # W5: 状態ごとの一覧表示件数の上限


def _neutralize_csv_formula(value: str) -> str:
    """Prevent spreadsheet applications from interpreting exported text as a formula."""
    if value.startswith(CSV_FORMULA_PREFIXES):
        return f"'{value}"
    return value


class IndexDataDeleteDialog(QDialog):
    """登録を残したまま、ルート単位で索引データを選択して削除する。"""

    def __init__(self, roots, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("索引データを削除")
        self.resize(560, 420)
        self._checks: list[tuple[str, QCheckBox]] = []

        layout = QVBoxLayout(self)
        note = QLabel(
            "選択した登録フォルダの索引データだけを DB から削除します。\n"
            "登録フォルダの設定と実際のファイル・フォルダは削除されません。"
        )
        note.setWordWrap(True)
        layout.addWidget(note)

        controls = QHBoxLayout()
        select_all = QPushButton("すべてチェック")
        select_all.clicked.connect(lambda: self._set_all_checked(True))
        clear_all = QPushButton("すべてチェックを外す")
        clear_all.clicked.connect(lambda: self._set_all_checked(False))
        controls.addWidget(select_all)
        controls.addWidget(clear_all)
        controls.addStretch(1)
        layout.addLayout(controls)

        for entry in roots:
            path = entry.path
            label = entry.label or os.path.basename(path.rstrip("\\/")) or path
            check = QCheckBox(label)
            check.setToolTip(path)
            check.setStatusTip(path)
            check.setProperty("path", path)
            check.toggled.connect(self._update_accept_enabled)
            layout.addWidget(check)
            layout.addWidget(QLabel(f"    {path}"))
            self._checks.append((path, check))
        layout.addStretch(1)

        self.buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        self.delete_button = self.buttons.addButton("選択した索引を削除", QDialogButtonBox.DestructiveRole)
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)

    def _set_all_checked(self, checked: bool) -> None:
        for _, check in self._checks:
            check.setChecked(checked)

    def _update_accept_enabled(self) -> None:
        self.delete_button.setEnabled(bool(self.selected_paths()))

    def selected_paths(self) -> list[str]:
        return [path for path, check in self._checks if check.isChecked()]


class MainWindow(QMainWindow):
    def __init__(self, *, log_file_path: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("Nodivra")
        self._window_aspect = "16:9"
        self._enforcing_window_aspect = False
        # setMinimumSize() で固定の下限を設けると、狭い画面へ縦横比を保って
        # 収めた結果（例: 800x450）を Qt がその場で 640x480 側へ底上げし、
        # window_presets.fit_to_available() がせっかく保った比率を壊してしまう。
        # 最小サイズはレイアウトが必要とする自然な下限に任せる。

        # 起動時に実際に使われたログファイルの場所（フォールバック先の可能性を含む）。
        # 「ログフォルダを開く」はこれを優先し、常に log_dir() を再計算しない。
        self._log_file_path = log_file_path
        self.pool = QThreadPool.globalInstance()
        self._help_dialog: HelpDialog | None = None
        self.config_manager = ConfigManager()
        self.config = self.config_manager.load()
        self._config_load_warning = getattr(self.config_manager, "load_warning", None)
        if self.config.index.performance_mode == "auto":
            # 自動判定の数値は保存済み値を信用せず、毎回この端末で再計算する。
            apply_profile(self.config, detected_profile())
        self.db_path = db_path()
        self._restore_window_size()

        self._search_gen = 0
        self._live_token: CancelToken | None = None
        self._live_worker = None
        self._index_worker = None
        self._refresh_worker = None
        self._refresh_token: CancelToken | None = None
        self._snippet_worker = None
        self._snippet_workers: set[object] = set()
        self._preview_worker = None
        self._preview_workers: set[object] = set()
        # 画像の読み込みは遅い接続先で長くかかり、途中で止められない。検索などの共有プールを
        # 塞がないよう専用のプールで動かし、待たせるのは最後に選んだ1件だけにする。
        self._preview_pool = QThreadPool(self)
        self._preview_pool.setMaxThreadCount(MAX_RUNNING_PREVIEWS)
        self._waiting_preview = None
        self._optimize_worker = None
        self._remove_worker = None
        self._relocate_worker = None
        self._duplicate_worker = None
        self._orphan_worker = None
        self._incomplete_worker = None
        # タグ編集は1件ずつ。読み込み開始から保存の完了（入力の出し直しを含む）まで
        # 直近のワーカーを保持し、None でない間は次の編集と終了を待たせる。
        self._tag_worker = None
        self._retired_search_workers: set[object] = set()
        self._status_worker = None
        self._status_workers: set[object] = set()
        self._status_gen = 0
        self._status_retries = 0
        self._status_retry_timer = QTimer(self)
        self._status_retry_timer.setSingleShot(True)
        self._status_retry_timer.timeout.connect(self._load_root_status)
        self._close_requested = False
        self._snippet_req = 0
        self._current_content_parsed: ParseResult | None = None
        self._search_started_at: datetime | None = None
        self._input_error = ""
        self._search_notices: list[str] = []
        self._incomplete_content_roots: set[str] = set()
        self._config_error = ""
        self._last_config_save_ok = True
        self._base_font_size = QApplication.instance().font().pointSizeF()

        self._build_ui()
        if self._config_load_warning:
            self._set_config_error(self._config_load_warning)
            self.statusBar().showMessage(self._config_load_warning, 12000)
        self._apply_ui_scale()
        self._refresh_completer()
        self._refresh_root_status()

        if self.config.index.auto_refresh_on_launch and self.sidebar.enabled_roots():
            self._start_index_refresh(
                self.sidebar.enabled_roots(), content_enabled=self.config.index.content_enabled
            )

    # ------------------------------------------------------------------ UI --
    def _build_ui(self) -> None:
        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._build_actions()
        self._build_menu_bar()
        outer.addWidget(self._build_search_bar())

        self.sidebar = Sidebar(self.config)
        self.sidebar.setMinimumWidth(270)
        self.sidebar.roots_changed.connect(self._on_roots_changed)
        self.sidebar.filter_changed.connect(self._save_config)
        self.sidebar.index_settings_changed.connect(self._save_config)
        self.sidebar.index_refresh_requested.connect(self._start_index_refresh)
        self.sidebar.index_cancel_requested.connect(self._cancel_index_operation)
        self.sidebar.index_optimize_requested.connect(self._start_index_optimize)
        self.sidebar.remove_root_requested.connect(self._on_root_removed)
        self.sidebar.relocate_root_requested.connect(self._on_relocate_requested)
        self.sidebar.tag_filter_changed.connect(self._on_tag_filter_changed)
        self.sidebar.duplicate_detection_requested.connect(self._start_duplicate_detection)
        self.sidebar.orphan_removal_requested.connect(self._start_orphan_removal)

        self.model = ResultsModel(self)
        self.table = QTableView()
        self.table.setModel(self.model)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSortingEnabled(True)
        self.table.horizontalHeader().setSortIndicatorShown(True)
        self.table.setShowGrid(False)
        # 折り返しが有効だと、長いパスが最初の区切り（`C:`）で改行され「C:…」しか見えない。
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(30)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(COL_NAME, QHeaderView.Interactive)
        header.resizeSection(COL_NAME, 320)
        header.setSectionResizeMode(COL_PARENT, QHeaderView.Stretch)
        header.resizeSection(COL_MTIME, 150)
        self.table.doubleClicked.connect(self._open_selected)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._show_context_menu)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)

        self.snippet_browser = QTextBrowser()
        self.snippet_browser.setOpenExternalLinks(False)
        snippet_host = QWidget()
        snippet_layout = QVBoxLayout(snippet_host)
        snippet_layout.setContentsMargins(10, 6, 10, 8)
        self.snippet_title = QLabel("スニペット")
        self.snippet_title.setProperty("class", "sectionTitle")
        snippet_layout.addWidget(self.snippet_title)
        self.preview_label = QLabel()
        self.preview_label.setAlignment(Qt.AlignCenter)
        self.preview_label.setMinimumHeight(120)
        self.preview_label.hide()
        snippet_layout.addWidget(self.preview_label)
        snippet_layout.addWidget(self.snippet_browser)
        self.snippet_host = snippet_host

        self.vsplit = QSplitter(Qt.Vertical)
        self.vsplit.addWidget(self.table)
        self.vsplit.addWidget(snippet_host)
        self.vsplit.setSizes([560, 180])
        snippet_host.setVisible(False)

        body = QSplitter(Qt.Horizontal)
        body.addWidget(self.sidebar)
        body.addWidget(self.vsplit)
        body.setCollapsible(1, False)
        body.setStretchFactor(0, 0)
        body.setStretchFactor(1, 1)
        body.setSizes([320, 960])
        outer.addWidget(body, 1)

        self.setCentralWidget(central)

        self.count_label = QLabel("")
        self.statusBar().addPermanentWidget(self.count_label)
        initial = "フォルダを追加して検索を始めてください" if not self.config.roots else "準備完了"
        self.statusBar().showMessage(initial)

        QShortcut(QKeySequence("Ctrl+F"), self, activated=self.name_query_edit.setFocus)
        QShortcut(QKeySequence("Escape"), self, activated=self._cancel_search)

    def _build_actions(self) -> None:
        """メニューバーと ⚙ メニューで共有するアクションを 1 か所で定義する。"""
        self.act_export_csv = QAction("結果を CSV エクスポート...", self)
        self.act_export_csv.setShortcut(QKeySequence("Ctrl+E"))
        self.act_export_csv.triggered.connect(self._export_csv)

        self.act_quit = QAction("終了", self)
        self.act_quit.setShortcut(QKeySequence("Ctrl+Q"))
        self.act_quit.triggered.connect(self.close)

        self.act_toggle_sidebar = QAction("サイドバーを表示", self)
        self.act_toggle_sidebar.setCheckable(True)
        # 初期状態はサイドバーの生成前に決めるため、接続より先に設定する
        # （接続後だと toggled が未生成の self.sidebar を触ってしまう）。
        self.act_toggle_sidebar.setChecked(True)
        self.act_toggle_sidebar.setShortcut(QKeySequence("Ctrl+B"))
        self.act_toggle_sidebar.toggled.connect(self._set_sidebar_visible)

        self.act_refresh_index = QAction("インデックス更新", self)
        self.act_refresh_index.setShortcut(QKeySequence("F5"))
        self.act_refresh_index.triggered.connect(self._menu_refresh_index)

        self.act_optimize_db = QAction("DB を最適化", self)
        self.act_optimize_db.triggered.connect(self._start_index_optimize)

        self.act_delete_index_data = QAction("選択した索引データを削除...", self)
        self.act_delete_index_data.triggered.connect(self._open_index_data_delete_dialog)

        self.act_show_incomplete_content = QAction("内容索引の未完了一覧...", self)
        self.act_show_incomplete_content.triggered.connect(
            lambda _checked=False: self._open_incomplete_dialog()
        )

        self.act_settings = QAction("設定...", self)
        self.act_settings.triggered.connect(self._open_settings)

        self.act_help = QAction("検索構文ヘルプ", self)
        self.act_help.setShortcut(QKeySequence("F1"))
        self.act_help.triggered.connect(self._open_help)

        self.act_open_log_folder = QAction("ログフォルダを開く", self)
        self.act_open_log_folder.triggered.connect(self._open_log_folder)

        self.act_about = QAction(f"Nodivra {__version__}", self)
        self.act_about.setEnabled(False)

        self.window_size_actions: list[QAction] = []
        for preset in WINDOW_PRESETS:
            action = QAction(preset.label, self)
            action.setData(preset.key)
            action.triggered.connect(lambda _checked=False, p=preset: self._apply_window_preset(p))
            self.window_size_actions.append(action)

    def _build_menu_bar(self) -> None:
        bar = self.menuBar()

        file_menu = bar.addMenu("ファイル(&F)")
        file_menu.addAction(self.act_export_csv)
        file_menu.addSeparator()
        file_menu.addAction(self.act_quit)

        self.edit_menu = bar.addMenu("編集(&E)")
        self.edit_menu.addAction(self.act_delete_index_data)

        view_menu = bar.addMenu("表示(&V)")
        view_menu.addAction(self.act_toggle_sidebar)
        self.window_size_menu = view_menu.addMenu("ウィンドウサイズ")
        for action in self.window_size_actions:
            self.window_size_menu.addAction(action)

        tools_menu = bar.addMenu("ツール(&T)")
        tools_menu.addAction(self.act_refresh_index)
        tools_menu.addAction(self.act_optimize_db)
        tools_menu.addAction(self.act_show_incomplete_content)
        tools_menu.addSeparator()
        tools_menu.addAction(self.act_settings)

        help_menu = bar.addMenu("ヘルプ(&H)")
        help_menu.addAction(self.act_help)
        help_menu.addAction(self.act_open_log_folder)
        help_menu.addSeparator()
        help_menu.addAction(self.act_about)

    def _set_sidebar_visible(self, visible: bool) -> None:
        self.sidebar.setVisible(visible)

    def _menu_refresh_index(self) -> None:
        if not self.sidebar.enabled_roots():
            QMessageBox.information(
                self,
                "インデックス更新",
                "検索対象のフォルダにチェックを入れてから実行してください。",
            )
            return
        self.sidebar.request_refresh()

    def _open_index_data_delete_dialog(self) -> None:
        """編集メニューから、登録を維持する索引データ削除を開始する。"""
        if self._active_index_operation() is not None:
            QMessageBox.information(
                self,
                "索引データを削除",
                "インデックスの更新・削除・移動・最適化を実行中です。完了後に再実行してください。",
            )
            return
        if not self.config.roots:
            QMessageBox.information(self, "索引データを削除", "削除対象の登録フォルダがありません。")
            return
        dialog = IndexDataDeleteDialog(self.config.roots, self)
        if dialog.exec() != QDialog.Accepted:
            return
        paths = dialog.selected_paths()
        if not paths:
            return
        answer = QMessageBox.question(
            self,
            "索引データを削除",
            f"選択した {len(paths)} 件の索引データを削除します。\n"
            "登録フォルダの設定と実際のファイル・フォルダは残ります。\n\n"
            "続行しますか？",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self._start_index_data_delete(paths)

    # -------------------------------------------------- ウィンドウサイズ --
    def _available_geometry(self):
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return None
        return screen.availableGeometry()

    def _available_screen_size(self) -> tuple[int, int]:
        geometry = self._available_geometry()
        if geometry is None:
            return 0, 0
        return geometry.width(), geometry.height()

    def _clamp_frame_into_available(self) -> None:
        """タイトルバー等の装飾を含む枠が、作業領域からはみ出さないよう位置を戻す。

        `resize()` が変えるのはクライアント領域のサイズだけなので、右下寄りに
        置かれていたウィンドウへ大きいプリセットを適用すると、装飾込みの実際の
        枠が画面外へはみ出すことがある。サイズはそのままに、はみ出した分だけ
        位置を動かして作業領域内へ収める。
        """
        available = self._available_geometry()
        if available is None:
            return
        frame = self.frameGeometry()
        dx = 0
        if frame.right() > available.right():
            dx = available.right() - frame.right()
        if frame.left() + dx < available.left():
            dx = available.left() - frame.left()
        dy = 0
        if frame.bottom() > available.bottom():
            dy = available.bottom() - frame.bottom()
        if frame.top() + dy < available.top():
            dy = available.top() - frame.top()
        if dx or dy:
            self.move(self.pos().x() + dx, self.pos().y() + dy)

    def _restore_window_size(self) -> None:
        """保存されたサイズを16:9/4:3へ正規化し、現在の画面に収めて復元する。"""
        ui = self.config.ui
        self._window_aspect = nearest_allowed_aspect(ui.window_width, ui.window_height)
        requested_width, requested_height = constrain_to_allowed_aspect(
            ui.window_width, ui.window_height, self._window_aspect
        )
        available_width, available_height = self._available_screen_size()
        width, height = fit_to_available(
            requested_width, requested_height, available_width, available_height
        )
        self._resize_with_aspect(width, height)
        self._clamp_frame_into_available()

    def _apply_window_preset(self, preset: WindowPreset) -> None:
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        self._window_aspect = nearest_allowed_aspect(preset.width, preset.height)
        available_width, available_height = self._available_screen_size()
        width, height = fit_to_available(
            preset.width, preset.height, available_width, available_height
        )
        self._resize_with_aspect(width, height)
        self._clamp_frame_into_available()
        # 最小サイズなどで要求どおりにならないことがあるため、実際の値を採用する。
        applied = self.size()
        width, height = applied.width(), applied.height()
        self.config.ui.window_width = width
        self.config.ui.window_height = height
        saved = self._save_config_silent()
        note = (
            "（画面に収まるよう調整しました）"
            if (width, height) != (preset.width, preset.height)
            else ""
        )
        if saved:
            self.statusBar().showMessage(
                f"ウィンドウサイズを {width}×{height} にしました{note}", 6000
            )

    def _remember_window_size(self) -> None:
        """次回起動で復元できるよう、現在の通常表示サイズを保存対象に反映する。"""
        if self.isMaximized() or self.isFullScreen() or self.isMinimized():
            return  # 最大化・全画面時の値を保存すると、復元時に元の大きさへ戻せない
        size = self.size()
        self.config.ui.window_width = size.width()
        self.config.ui.window_height = size.height()

    def _resize_with_aspect(self, width: int, height: int, *, anchor: str = "width") -> None:
        """再入を避けつつ、現在選択中の縦横比でリサイズする。"""
        width, height = constrain_to_allowed_aspect(width, height, self._window_aspect, anchor=anchor)
        self._enforcing_window_aspect = True
        try:
            self.resize(width, height)
        finally:
            self._enforcing_window_aspect = False

    def resize(self, width: int | QSize, height: int | None = None) -> None:  # noqa: N802
        """非表示中のプログラム的リサイズも含め、通常サイズを許可比率へ寄せる。"""
        if isinstance(width, QSize):
            requested_width, requested_height = width.width(), width.height()
        else:
            assert height is not None
            requested_width, requested_height = width, height
        if not getattr(self, "_enforcing_window_aspect", False):
            requested_width, requested_height = constrain_to_allowed_aspect(
                requested_width,
                requested_height,
                getattr(self, "_window_aspect", "16:9"),
            )
        super().resize(requested_width, requested_height)

    def resizeEvent(self, event) -> None:  # noqa: N802
        """通常表示の手動リサイズも、最後に選んだ16:9または4:3へ戻す。

        上下の枠だけをドラッグしたとき（幅は変わらず高さだけが変わる）は、
        高さを基準に幅を導く。幅基準のまま丸めると常に元の高さへ戻ってしまい、
        上下ハンドルでのリサイズが効かなくなるため。
        """
        super().resizeEvent(event)
        if self._enforcing_window_aspect or self.isMaximized() or self.isFullScreen():
            return
        size = event.size()
        old_size = event.oldSize()
        anchor = "width"
        if old_size.isValid() and size.width() == old_size.width() and size.height() != old_size.height():
            anchor = "height"
        width, height = constrain_to_allowed_aspect(
            size.width(), size.height(), self._window_aspect, anchor=anchor
        )
        if (width, height) != (size.width(), size.height()):
            self._resize_with_aspect(width, height, anchor=anchor)

    def _build_search_bar(self) -> QFrame:
        bar = QFrame()
        bar.setObjectName("searchBar")
        v = QVBoxLayout(bar)
        v.setContentsMargins(12, 10, 12, 8)
        v.setSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(8)

        self.sidebar_toggle = QToolButton()
        self.sidebar_toggle.setText("☰")
        self.sidebar_toggle.setToolTip("サイドバーの表示切替 (Ctrl+B)")
        # メニューの「サイドバーを表示」とチェック状態がずれないよう同じアクションを使う
        self.sidebar_toggle.clicked.connect(self.act_toggle_sidebar.toggle)
        row.addWidget(self.sidebar_toggle)

        self.name_query_edit = QLineEdit()
        self.name_query_edit.setObjectName("searchInput")
        self.name_query_edit.setPlaceholderText("名前で検索（例: report 2024 -draft）")
        self.name_query_edit.setClearButtonEnabled(True)
        self.name_query_edit.setToolTip(
            "空白は AND、OR / | はいずれか、-語 は除外です。"
            "詳しい書き方は ヘルプ → 検索構文ヘルプ（F1）で確認できます。"
        )
        self.name_query_edit.returnPressed.connect(self._execute_search)
        self.name_query_edit.textEdited.connect(self._on_query_edited)
        self._completer_model = QStringListModel()
        completer = QCompleter(self._completer_model, self)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        completer.setFilterMode(Qt.MatchContains)
        self.name_query_edit.setCompleter(completer)
        row.addWidget(self.name_query_edit, 1)

        self.name_target_combo = QComboBox()
        self.name_target_combo.addItem("ファイル名", NameTarget.FILE.value)
        self.name_target_combo.addItem("フォルダ名", NameTarget.FOLDER.value)
        self.name_target_combo.addItem("両方", NameTarget.BOTH.value)
        self.name_target_combo.setToolTip("名前検索の対象（ファイル名 / フォルダ名 / 両方）")
        idx = self.name_target_combo.findData(self.config.search.default_name_target)
        self.name_target_combo.setCurrentIndex(max(0, idx))
        self.name_target_combo.currentIndexChanged.connect(self._save_config_silent)
        row.addWidget(self.name_target_combo)

        self.engine_combo = QComboBox()
        self.engine_combo.addItem("ライブ走査", NameBackend.LIVE.value)
        self.engine_combo.addItem("インデックス", NameBackend.INDEX.value)
        self.engine_combo.setToolTip(
            "ライブ走査: 事前準備なしでその場を検索\nインデックス: 作成済みインデックスから瞬時に検索"
            "\n（内容検索を入力すると、常にインデックスを使います）"
        )
        idx = self.engine_combo.findData(self.config.search.name_backend)
        self.engine_combo.setCurrentIndex(max(0, idx))
        self.engine_combo.currentIndexChanged.connect(self._save_config_silent)
        row.addWidget(self.engine_combo)

        self.content_query_edit = QLineEdit()
        self.content_query_edit.setObjectName("contentSearchInput")
        self.content_query_edit.setPlaceholderText(
            "内容を検索（インデックス必要・3文字以上・例: 議事録 AND 決定）"
        )
        self.content_query_edit.setClearButtonEnabled(True)
        self.content_query_edit.returnPressed.connect(self._execute_search)
        self.content_query_edit.textEdited.connect(self._on_query_edited)
        row.addWidget(self.content_query_edit, 1)
        self._update_content_search_availability({})

        self.search_btn = QPushButton("検索")
        self.search_btn.setObjectName("primaryBtn")
        self.search_btn.clicked.connect(self._execute_search)
        row.addWidget(self.search_btn)

        self.cancel_btn = QPushButton("中止")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_search)
        row.addWidget(self.cancel_btn)

        v.addLayout(row)
        self.error_label = QLabel("")
        self.error_label.setObjectName("queryError")
        self.error_label.hide()
        v.addWidget(self.error_label)

        # 内容索引が未完了のときだけ出す、クリック可能な導線（W5）。
        # error_label は複数種類の通知を共有するラベルのため、リンクの
        # クリック検出をそこへ混ぜず専用のラベルにする。
        self.incomplete_content_link = QLabel("")
        self.incomplete_content_link.setObjectName("incompleteContentLink")
        self.incomplete_content_link.setTextFormat(Qt.RichText)
        self.incomplete_content_link.setOpenExternalLinks(False)
        self.incomplete_content_link.linkActivated.connect(
            lambda _url: self._open_incomplete_dialog(
                roots=sorted(self._incomplete_content_roots)
            )
        )
        self.incomplete_content_link.hide()
        v.addWidget(self.incomplete_content_link)
        return bar

    # ------------------------------------------------------------- 検索実行 --
    def _current_name_target(self) -> str:
        return self.name_target_combo.currentData() or NameTarget.BOTH.value

    def _current_backend(self) -> NameBackend:
        # 内容検索はインデックスが無ければ実行できないため、内容欄に入力が
        # あれば名前欄のエンジン選択（ライブ/インデックス）に関わらず常に
        # インデックスを使う。
        if self.content_query_edit.isEnabled() and self.content_query_edit.text().strip():
            return NameBackend.INDEX
        return NameBackend(self.engine_combo.currentData())

    def _execute_search(self, _checked=False, *, warning: str = "") -> None:
        if hasattr(self, "_debounce"):
            self._debounce.stop()
        gen = self._invalidate_search(clear_results=True)
        self._current_content_parsed = None
        self._clear_error()
        self._set_search_notices([warning] if warning else [])
        name_text = self.name_query_edit.text().strip()
        content_text = (
            self.content_query_edit.text().strip() if self.content_query_edit.isEnabled() else ""
        )
        if not name_text and not content_text:
            return
        roots = self.sidebar.enabled_roots()
        if not roots:
            self._show_error("検索フォルダがありません。サイドバーの「＋ 追加」から登録してください。")
            return
        try:
            name_parsed = parse_query(name_text) if name_text else None
            content_parsed = parse_query(content_text) if content_text else None
        except QuerySyntaxError as exc:
            self._show_error(str(exc))
            return
        self._current_content_parsed = content_parsed
        self._search_started_at = datetime.now()

        if content_parsed is not None and any(len(t) < 3 for t in content_parsed.terms):
            self.statusBar().showMessage(
                "ヒント: 2文字以下の語は全文走査になるため、大きなインデックスでは時間がかかることがあります",
                6000,
            )

        name_target = self._current_name_target()
        if content_parsed is None and self._current_backend() == NameBackend.LIVE:
            if self.sidebar.current_tag_filter():
                self._show_error("タグによる絞り込みはインデックス検索で利用できます。")
                return
            self._start_live_search(gen, roots, name_parsed, name_target)
        else:
            self._start_index_search(
                gen, roots, name_parsed=name_parsed, content_parsed=content_parsed,
                name_target=name_target,
            )
        self._push_history(name_text or content_text)

    def _start_live_search(
        self, gen: int, roots: list[str], parsed: ParseResult, name_target: str
    ) -> None:
        token = CancelToken()
        worker = LiveSearchWorker(
            roots, compile_matcher(parsed.ast), self.config, token, name_target=name_target
        )
        worker.signals.batch.connect(lambda hits, g=gen: self._on_live_batch(g, hits))
        worker.signals.progress.connect(lambda p, g=gen: self._on_live_progress(g, p))
        worker.signals.finished.connect(
            lambda summary, g=gen, w=worker: self._on_live_finished(g, w, summary)
        )
        worker.signals.error.connect(
            lambda message, g=gen, w=worker: self._on_search_error(g, w, message)
        )
        self._live_token = token
        self._live_worker = worker
        self.cancel_btn.setEnabled(True)
        self.search_btn.setEnabled(False)
        self.statusBar().showMessage("ライブ検索中...")
        self.pool.start(worker)

    def _start_index_search(
        self,
        gen: int,
        roots: list[str],
        *,
        name_parsed: ParseResult | None,
        content_parsed: ParseResult | None,
        name_target: str = NameTarget.BOTH.value,
    ) -> None:
        content_mode = content_parsed is not None
        # 内容索引が未完了かどうかは、検索と同じスナップショットで判定した結果を
        # ワーカーから受け取る（事前に別途確認すると、その間の更新を取りこぼす）。
        worker = IndexSearchWorker(
            self.db_path,
            roots,
            name_parsed=name_parsed,
            content_parsed=content_parsed,
            name_target=name_target,
            ext_filter=self.sidebar.current_ext_filter(),
            tag_filter=self.sidebar.current_tag_filter(),
            limit=self.config.search.max_results,
        )
        worker.signals.finished.connect(
            lambda hits, g=gen, w=worker: self._on_index_results(g, w, hits)
        )
        worker.signals.missing_roots.connect(
            lambda missing, g=gen, w=worker, content=content_mode:
                self._on_index_missing_roots(g, w, missing, content)
        )
        worker.signals.cancelled.connect(
            lambda g=gen, w=worker: self._on_index_cancelled(g, w)
        )
        worker.signals.error.connect(
            lambda message, g=gen, w=worker: self._on_search_error(g, w, message)
        )
        self._index_worker = worker
        self.cancel_btn.setEnabled(True)
        self.search_btn.setEnabled(True)
        self.statusBar().showMessage("インデックスの状態を確認して検索中...")
        self.pool.start(worker)

    def _cancel_search(self) -> None:
        if self._live_token is not None:
            self._live_token.cancel()
        if self._index_worker is not None:
            self._index_worker.cancel()
        for worker in tuple(self._retired_search_workers):
            cancel = getattr(worker, "cancel", None)
            if cancel is not None:
                cancel()

    def _invalidate_search(self, *, clear_results: bool) -> int:
        """Cancel the active generation and detach it before a replacement can start."""
        self._cancel_search()
        if self._live_worker is not None:
            self._retired_search_workers.add(self._live_worker)
        if self._index_worker is not None:
            self._retired_search_workers.add(self._index_worker)
        self._search_gen += 1
        self._live_token = None
        self._live_worker = None
        self._index_worker = None
        self._current_content_parsed = None
        self.cancel_btn.setEnabled(False)
        self.search_btn.setEnabled(True)
        self._invalidate_snippet_view()
        if clear_results:
            self.model.clear()
            self.snippet_browser.clear()
            self.count_label.setText("")
            self._set_search_notices([])
            self._set_incomplete_content_roots(set())
        return self._search_gen

    def _on_live_batch(self, gen: int, hits: list) -> None:
        if gen == self._search_gen:
            self.model.append_hits(hits)
            self.count_label.setText(f"{self.model.rowCount():,} 件")

    def _on_live_progress(self, gen: int, payload: dict) -> None:
        if gen != self._search_gen:
            return
        current = payload.get("current", "")
        self.statusBar().showMessage(f"走査中: {payload.get('dirs', 0):,} フォルダ  {current}")

    def _on_live_finished(self, gen: int, worker, summary) -> None:
        if gen != self._search_gen or worker is not self._live_worker:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        self._live_token = None
        self._live_worker = None
        self.cancel_btn.setEnabled(False)
        self.search_btn.setEnabled(True)
        self.model.finalize()
        n = self.model.rowCount()
        elapsed = summary.elapsed_sec
        note = ""
        if summary.truncated:
            note = "（上限到達・結果は一部です)"
        elif summary.cancelled:
            note = "（中止）"
        error_count = int(getattr(summary, "error_count", 0) or 0)
        if error_count:
            self._append_search_notice(
                f"{error_count:,} 個のフォルダまたは項目を読み取れなかったため、"
                "ライブ検索の結果は不完全です。権限や接続を確認して再検索してください。"
            )
        self.statusBar().showMessage(f"ライブ検索完了 {note}", 8000)
        self.count_label.setText(f"{n:,} 件 / {elapsed:.1f} 秒")
        self._finish_deferred_close()

    def _on_index_results(self, gen: int, worker, hits: list) -> None:
        if gen != self._search_gen or worker is not self._index_worker:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        self._index_worker = None
        self.cancel_btn.setEnabled(False)
        self.model.set_hits(hits)
        n = len(hits)
        elapsed = (datetime.now() - self._search_started_at).total_seconds() if self._search_started_at else 0
        limit_note = "（上限到達）" if n >= self.config.search.max_results else ""
        incomplete = getattr(worker, "incomplete_content_roots", set())
        incomplete_scan = getattr(worker, "incomplete_scan_roots", set())
        if incomplete_scan:
            self._append_search_notice(
                f"フォルダを読み切れていない検索対象が {len(incomplete_scan)} 件あるため、"
                "結果は不完全な可能性があります。インデックス更新を再実行してください。"
            )
        self._set_incomplete_content_roots(incomplete)
        incomplete_note = (
            f"（内容索引が未完了のフォルダが {len(incomplete)} 件あります。"
            "結果は不完全な可能性があります）"
            if incomplete
            else ""
        )
        self.statusBar().showMessage(
            f"検索完了 {limit_note}{incomplete_note}", 12000 if incomplete_note else 8000
        )
        self.count_label.setText(f"{n:,} 件 / {elapsed:.2f} 秒")
        self._finish_deferred_close()

    def _on_index_missing_roots(
        self,
        gen: int,
        worker,
        missing_roots: list[str],
        content_mode: bool,
    ) -> None:
        if gen != self._search_gen or worker is not self._index_worker:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        self._index_worker = None
        self.cancel_btn.setEnabled(False)
        self.search_btn.setEnabled(True)
        example = missing_roots[0] if missing_roots else "-"
        if content_mode:
            guidance = "内容検索を行うには、サイドバーの「インデックス更新」を実行してください。"
        else:
            guidance = (
                "エンジンを「ライブ走査」に切り替えるか、"
                "サイドバーの「インデックス更新」を実行してください。"
            )
        self._show_error(
            f"未索引の検索フォルダが {len(missing_roots)} 件あります"
            f"（例: {example}）。結果の欠落を防ぐため検索を開始しません。{guidance}"
        )
        self._finish_deferred_close()

    def _on_index_cancelled(self, gen: int, worker) -> None:
        if gen != self._search_gen or worker is not self._index_worker:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        self._index_worker = None
        self.cancel_btn.setEnabled(False)
        self.statusBar().showMessage("検索を中止しました", 5000)
        self._finish_deferred_close()

    def _on_search_error(self, gen: int, worker, message: str) -> None:
        if gen != self._search_gen:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        if worker is self._live_worker:
            self._live_token = None
            self._live_worker = None
        elif worker is self._index_worker:
            self._index_worker = None
        else:
            self._retired_search_workers.discard(worker)
            self._finish_deferred_close()
            return
        self.cancel_btn.setEnabled(False)
        self.search_btn.setEnabled(True)
        self._show_error(f"検索エラー: {message}")
        self._finish_deferred_close()

    # ------------------------------------------------------ インクリメンタル --
    def _on_query_edited(self, _text: str = "") -> None:
        if not self.config.search.incremental_index_search:
            return
        if self._current_backend() != NameBackend.INDEX:
            return
        if not hasattr(self, "_debounce"):
            self._debounce = QTimer(self)
            self._debounce.setSingleShot(True)
            self._debounce.timeout.connect(self._incremental_fire)
        self._debounce.stop()
        any_text = bool(
            self.name_query_edit.text().strip() or self.content_query_edit.text().strip()
        )
        self._invalidate_search(clear_results=not any_text)
        if not any_text:
            return
        self._debounce.start(INCREMENTAL_DEBOUNCE_MS)

    def _on_tag_filter_changed(self) -> None:
        has_query = bool(
            self.name_query_edit.text().strip() or self.content_query_edit.text().strip()
        )
        if self._current_backend() == NameBackend.INDEX and has_query:
            self._execute_search()

    def _start_duplicate_detection(self) -> None:
        if self._active_index_operation() is not None or self._duplicate_worker is not None:
            QMessageBox.information(
                self, "重複検出", "インデックス操作または重複検出の完了後に実行してください。"
            )
            return
        worker = DuplicateWorker(self.db_path, [entry.path for entry in self.config.roots])
        worker.signals.finished.connect(lambda groups, w=worker: self._on_duplicates(w, groups))
        worker.signals.cancelled.connect(lambda w=worker: self._on_duplicates_cancelled(w))
        worker.signals.error.connect(lambda message, w=worker: self._on_duplicate_error(w, message))
        self._duplicate_worker = worker
        self.sidebar.set_detecting_duplicates(True)
        self.statusBar().showMessage("重複候補をSHA-256で照合中...")
        self.pool.start(worker)

    def _on_duplicates(self, worker, groups) -> None:
        if worker is not self._duplicate_worker:
            return
        self._duplicate_worker = None
        self.sidebar.set_detecting_duplicates(False)
        if self._close_requested:
            self._finish_deferred_close()
            return
        # 一覧が長いと下がはみ出すので、件数は先頭に出す。
        unreadable = getattr(groups, "unreadable_count", 0)
        skipped = (
            f"{unreadable:,} 件は読み取れなかったため、比べていません"
            "（削除済み・使用中・権限がないなど）。\n\n"
            if unreadable
            else ""
        )
        if not groups:
            QMessageBox.information(
                self, "重複検出", f"{skipped}重複するファイルは見つかりませんでした。"
            )
            self._finish_deferred_close()
            return
        lines = []
        for group in groups:
            shown = group.paths
            path_count = getattr(group, "path_count", len(shown))
            extra = f"\n…ほか {path_count - len(shown)} 件" if len(shown) < path_count else ""
            lines.append(f"{human_size(group.size)} / {path_count} 件\n" + "\n".join(shown) + extra)
        total_groups = getattr(groups, "total_groups", len(groups))
        more = f"\nほか {total_groups - len(groups)} グループ" if len(groups) < total_groups else ""
        QMessageBox.information(self, "重複検出", skipped + "\n\n".join(lines) + more)
        self._finish_deferred_close()

    def _on_duplicate_error(self, worker, message: str) -> None:
        if worker is not self._duplicate_worker:
            return
        self._duplicate_worker = None
        self.sidebar.set_detecting_duplicates(False)
        if self._close_requested:
            logger.error("Duplicate detection failed while closing: %s", message)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(self, "重複検出エラー", message)

    def _on_duplicates_cancelled(self, worker) -> None:
        if worker is not self._duplicate_worker:
            return
        self._duplicate_worker = None
        self.sidebar.set_detecting_duplicates(False)
        self.statusBar().showMessage("重複検出を中止しました", 5000)
        self._finish_deferred_close()

    def _incremental_fire(self) -> None:
        name_text = self.name_query_edit.text().strip()
        content_text = self.content_query_edit.text().strip()
        if not name_text and not content_text:
            return
        roots = self.sidebar.enabled_roots()
        if not roots:
            return
        try:
            name_parsed = parse_query(name_text) if name_text else None
            content_parsed = parse_query(content_text) if content_text else None
        except QuerySyntaxError:
            return  # 入力途中の構文エラーは無視する
        if content_parsed is not None and any(len(term) < 3 for term in content_parsed.terms):
            self.model.clear()
            self.snippet_host.setVisible(False)
            self.statusBar().showMessage(
                "2文字以下の内容検索は負荷が高いため、Enterキーで実行してください", 4000
            )
            return
        self._clear_error()
        self._current_content_parsed = content_parsed
        gen = self._search_gen
        self._search_started_at = datetime.now()
        self._start_index_search(
            gen, roots, name_parsed=name_parsed, content_parsed=content_parsed,
            name_target=self._current_name_target(),
        )

    # ------------------------------------------------------------ インデックス --
    def _start_index_refresh(self, roots: list[str], content_enabled: bool) -> None:
        if self._active_index_operation() is not None:
            return
        token = CancelToken()
        worker = IndexRefreshWorker(
            self.db_path, roots, self.config, content_enabled=content_enabled, token=token
        )
        worker.signals.progress.connect(self.sidebar.show_index_progress)
        worker.signals.finished.connect(
            lambda summaries, w=worker: self._on_refresh_finished(w, summaries)
        )
        worker.signals.error.connect(
            lambda message, w=worker: self._on_refresh_error(w, message)
        )
        self._refresh_token = token
        self._refresh_worker = worker
        self.sidebar.set_indexing(True)
        self.statusBar().showMessage("インデックス更新を開始しました（バックグラウンド実行）", 5000)
        self.pool.start(worker)

    def _cancel_index_refresh(self) -> None:
        if self._refresh_token is not None:
            self._refresh_token.cancel()

    def _active_index_operation(self) -> str | None:
        if self._refresh_token is not None:
            return "refresh"
        if self._optimize_worker is not None:
            return "optimize"
        if self._remove_worker is not None:
            return "remove"
        if self._relocate_worker is not None:
            return "relocate"
        if self._duplicate_worker is not None:
            return "duplicate"
        if self._orphan_worker is not None:
            return "orphan"
        return None

    def _cancel_index_operation(self) -> None:
        operation = self._active_index_operation()
        if operation == "refresh":
            self._cancel_index_refresh()
            self.sidebar.show_cancel_requested("refresh")
            self.statusBar().showMessage(
                "インデックス更新の中止を要求しました（安全な中断点で反映）"
            )
        elif operation == "optimize":
            self._optimize_worker.cancel()
            self.sidebar.show_cancel_requested("optimize")
            self.statusBar().showMessage(
                "DB 最適化の中止を要求しました（現在の処理後に反映される場合があります）"
            )
        elif operation == "remove":
            self._remove_worker.cancel()
            self.sidebar.show_cancel_requested("remove")
            self.statusBar().showMessage(
                "索引データ削除の中止を要求しました（安全にロールバックします）"
            )
        elif operation == "relocate":
            self._relocate_worker.cancel()
            self.sidebar.show_cancel_requested("relocate")
            self.statusBar().showMessage(
                "索引の移動の中止を要求しました（安全にロールバックします）"
            )
        elif operation == "duplicate":
            self._duplicate_worker.cancel()
            self.sidebar.show_cancel_requested("duplicate")
            self.statusBar().showMessage(
                "重複ファイルの照合の中止を要求しました（現在のファイルの処理後に反映されます）"
            )
        elif operation == "orphan":
            self._orphan_worker.cancel()
            self.sidebar.show_cancel_requested("orphan")
            self.statusBar().showMessage(
                "索引削除の中止を要求しました（確定済みのバッチは保持されます）"
            )

    def _on_refresh_finished(self, worker, summaries: list) -> None:
        if worker is not self._refresh_worker:
            return
        token_cancelled = worker.token.is_cancelled()
        requested = len(worker.roots)
        processed = len(summaries)
        self._refresh_token = None
        self._refresh_worker = None
        self.sidebar.set_indexing(False)
        done = sum(1 for s in summaries if s.status == "done")
        summary_cancelled = any(s.status == "cancelled" for s in summaries)
        errors = [s for s in summaries if s.status == "error"]
        files = sum(s.file_count for s in summaries)
        # 完了済みの別ルートが出した不完全通知を、エラーや中止があるときにも
        # 落とさない。ルート単位で成功/失敗が混在しても検索結果の欠落は伝える。
        notices = [
            s.message for s in summaries
            if s.status in {"done", "cancelled"} and s.message
        ]
        notice_text = " / ".join(dict.fromkeys(notices))
        skipped_by_cancel = token_cancelled and processed < requested
        # 中止でないのに結果が要求より少ないのは想定外（Indexer が保険で埋めるため通常は
        # 起きない）。それでも黙って完了と報告せず、処理されなかった数を知らせる（Q-41）。
        unprocessed = 0 if token_cancelled else max(0, requested - processed)
        unprocessed_note = f"（{unprocessed} フォルダは処理されませんでした）" if unprocessed else ""
        if errors:
            suffix = (
                f"（中止により {requested - processed} フォルダは未処理）"
                if skipped_by_cancel
                else ""
            )
            more_errors = f"（ほか {len(errors) - 1} 件のエラー）" if len(errors) > 1 else ""
            self.statusBar().showMessage(
                f"インデックス更新でエラー: {errors[0].message}{more_errors}{suffix}{unprocessed_note}"
                f"{' / ' + notice_text if notice_text else ''}",
                10000,
            )
        elif summary_cancelled or skipped_by_cancel:
            self.statusBar().showMessage(
                f"インデックス更新を中止しました"
                f"（処理済み {processed}/{requested} フォルダ。再実行で差分処理）"
                f"{'（' + notice_text + '）' if notice_text else ''}",
                8000,
            )
        elif token_cancelled:
            self.statusBar().showMessage(
                "中止要求を受け取った時点で、インデックス更新は完了していました"
                f"{'（' + notice_text + '）' if notice_text else ''}",
                8000,
            )
        else:
            # 完了扱いでも、内容索引やタグの未処理は結果の欠落として伝える。
            # ここで message を捨てると、不完全さが利用者に一切届かない。
            note = f"（{notice_text}）" if notice_text else ""
            self.statusBar().showMessage(
                f"インデックス更新完了: {done} フォルダ / {files:,} ファイル{unprocessed_note}{note}",
                15000 if (notices or unprocessed) else 8000
            )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_refresh_error(self, worker, message: str) -> None:
        if worker is not self._refresh_worker:
            return
        self._refresh_token = None
        self._refresh_worker = None
        self.sidebar.set_indexing(False)
        if self._close_requested:
            logger.error("Index refresh failed while closing: %s", message)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(self, "インデックスエラー", message)

    # ------------------------------------------------------ DB 最適化 --
    def _start_index_optimize(self) -> None:
        operation = self._active_index_operation()
        if operation is not None:
            QMessageBox.information(
                self,
                "最適化",
                "インデックスの更新・削除・移動・最適化を実行中です。完了後に実行してください。",
            )
            return
        worker = IndexOptimizeWorker(self.db_path)
        worker.signals.progress.connect(self.sidebar.show_optimize_progress)
        worker.signals.finished.connect(self._on_optimize_finished)
        worker.signals.cancelled.connect(self._on_optimize_cancelled)
        worker.signals.error.connect(self._on_optimize_error)
        self._optimize_worker = worker
        self.sidebar.set_optimizing(True)
        self.statusBar().showMessage("インデックス DB を最適化中...（バックグラウンド実行）", 5000)
        self.pool.start(worker)

    def _on_optimize_finished(self, result: dict) -> None:
        self._optimize_worker = None
        self.sidebar.set_optimizing(False)
        before = int(result.get("size_before") or 0)
        after = int(result.get("size_after") or 0)
        saved = before - after
        checkpoint_note = (
            "（他の接続が使用中のためWALの切り詰めは保留）"
            if result.get("checkpoint_busy")
            else ""
        )
        if saved > 0:
            self.statusBar().showMessage(
                f"最適化完了: {human_size(before)} → {human_size(after)}"
                f"（{human_size(saved)} 削減）{checkpoint_note}",
                8000,
            )
        else:
            self.statusBar().showMessage(f"最適化完了: {human_size(after)}{checkpoint_note}", 8000)
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_optimize_cancelled(self, result: dict) -> None:
        self._optimize_worker = None
        self.sidebar.set_optimizing(False)
        before = int(result.get("size_before") or 0)
        after = int(result.get("size_after") or 0)
        saved = max(0, before - after)
        detail = f"。中止前に {human_size(saved)} を回収しました" if saved else ""
        self.statusBar().showMessage(
            f"DB 最適化を中止しました（安全な中断点で反映されました）{detail}",
            8000,
        )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_optimize_error(self, message: str) -> None:
        self._optimize_worker = None
        self.sidebar.set_optimizing(False)
        if self._close_requested:
            logger.error("Index optimize failed while closing: %s", message)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(self, "最適化エラー", message)

    # ------------------------------------------------- 存在しない項目の索引削除（W4）
    def _start_orphan_removal(self) -> None:
        """実行前に必ず件数を確認する（`D-37`）。まず dry-run で数えるだけ行う。"""
        if self._active_index_operation() is not None:
            QMessageBox.information(
                self,
                "索引の整理",
                "インデックスの更新・削除・移動・最適化を実行中です。完了後に実行してください。",
            )
            return
        worker = IndexOrphanRemoveWorker(self.db_path, dry_run=True)
        worker.signals.progress.connect(self.sidebar.show_orphan_progress)
        worker.signals.finished.connect(self._on_orphan_dry_run_finished)
        worker.signals.error.connect(self._on_orphan_removal_error)
        self._orphan_worker = worker
        self.sidebar.set_removing_orphans(True)
        self.statusBar().showMessage("削除対象を確認中...（バックグラウンド実行）", 5000)
        self.pool.start(worker)

    def _on_orphan_dry_run_finished(self, result: dict) -> None:
        self._orphan_worker = None
        self.sidebar.set_removing_orphans(False)
        if self._close_requested:
            self._finish_deferred_close()
            return
        if result.get("cancelled"):
            self.statusBar().showMessage("確認を中止しました。", 5000)
            self._finish_deferred_close()
            return
        orphans = int(result.get("orphans") or 0)
        skipped = result.get("skipped_roots") or []
        interrupted = result.get("interrupted_roots") or []
        if orphans == 0:
            note = ""
            if skipped:
                note = f"（確認できなかったフォルダ {len(skipped)} 件は対象から除外しました）"
            if interrupted:
                note += (
                    f"（確認の途中でフォルダが見えなくなったため、{len(interrupted)} 件は"
                    f"確認を打ち切りました。例: {interrupted[0]}）"
                )
            self.statusBar().showMessage(f"実体の無い索引行は見つかりませんでした。{note}", 8000)
            return
        lines = [f"実体（実ファイル・実フォルダ）の無い索引行が {orphans:,} 件見つかりました。"]
        if skipped:
            example = skipped[0]
            lines.append(
                f"確認できなかったフォルダは対象から除外しています"
                f"（{len(skipped)} 件、例: {example}）。"
            )
        if interrupted:
            lines.append(
                f"確認の途中でフォルダが見えなくなったため、{len(interrupted)} 件は"
                f"確認を打ち切りました（例: {interrupted[0]}）。件数に含まれていません。"
            )
        lines.append("削除しますか？（実ファイル・実フォルダは変更しません）")
        answer = QMessageBox.question(
            self,
            "存在しない項目の索引を削除",
            "\n".join(lines),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer == QMessageBox.Yes:
            self._run_orphan_removal(confirmed_orphans=orphans)

    def _run_orphan_removal(self, confirmed_orphans: int | None = None) -> None:
        worker = IndexOrphanRemoveWorker(
            self.db_path, dry_run=False, confirmed_orphans=confirmed_orphans
        )
        worker.signals.progress.connect(self.sidebar.show_orphan_progress)
        worker.signals.finished.connect(self._on_orphan_removal_finished)
        worker.signals.error.connect(self._on_orphan_removal_error)
        self._orphan_worker = worker
        self.sidebar.set_removing_orphans(True)
        self.statusBar().showMessage("存在しない項目の索引を削除中...（バックグラウンド実行）", 5000)
        self.pool.start(worker)

    def _on_orphan_removal_finished(self, result: dict) -> None:
        self._orphan_worker = None
        self.sidebar.set_removing_orphans(False)
        deleted = int(result.get("deleted") or 0)
        interrupted = result.get("interrupted_roots") or []
        if result.get("cancelled"):
            self.statusBar().showMessage(
                f"索引の削除を中止しました（確定済みの {deleted:,} 件は保持されます）", 8000
            )
        else:
            self.statusBar().showMessage(f"実体の無い索引行を {deleted:,} 件削除しました。", 8000)
        # 確認より多く見つかった・途中でフォルダが見えなくなった場合は、状況が
        # 確認時と変わっている。黙って終わらせず、利用者に知らせる（Q-37）。
        stop_messages = []
        if result.get("exceeded_confirmed"):
            stop_messages.append(
                "確認時より多くの項目が見つかったため、削除を中止しました"
                f"（確定済みの {deleted:,} 件は保持されます）。"
                "状況が変わった可能性があります。もう一度確認してから実行してください。"
            )
        if interrupted:
            stop_messages.append(
                f"途中でフォルダが見えなくなったため、{len(interrupted):,} 件のフォルダは"
                f"確認を打ち切りました（例: {interrupted[0]}）。"
                "接続を確認してから、もう一度実行してください。"
            )
        if stop_messages and not self._close_requested:
            QMessageBox.warning(self, "存在しない項目の索引削除", "\n\n".join(stop_messages))
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_orphan_removal_error(self, message: str) -> None:
        self._orphan_worker = None
        self.sidebar.set_removing_orphans(False)
        if self._close_requested:
            logger.error("Orphan removal failed while closing: %s", message)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(self, "索引の整理エラー", message)

    def _refresh_root_status(self) -> None:
        self._status_retries = 0
        self._load_root_status()

    def _load_root_status(self) -> None:
        self._status_retry_timer.stop()
        self._status_gen += 1
        gen = self._status_gen
        roots = [e.path for e in self.config.roots]
        if not roots:
            self._status_worker = None
            self._update_content_search_availability({})
            self.sidebar.show_root_status({})
            return
        worker = RootStatusWorker(self.db_path, roots)
        worker.signals.finished.connect(
            lambda status, g=gen, w=worker: self._on_root_status(g, w, status)
        )
        worker.signals.error.connect(
            lambda message, g=gen, w=worker: self._on_root_status_error(g, w, message)
        )
        self._status_worker = worker
        self._status_workers.add(worker)
        self.pool.start(worker)

    def _accepts_root_status(self, gen: int) -> bool:
        # 移動中に届く状態は旧パスのもの。移動が終わると必ず取り直すので捨てる。
        return (
            gen == self._status_gen
            and not self._close_requested
            and self._relocate_worker is None
        )

    def _on_root_status(self, gen: int, worker, status: dict) -> None:
        self._status_workers.discard(worker)
        if worker is self._status_worker:
            self._status_worker = None
        if self._accepts_root_status(gen):
            self._update_content_search_availability(status)
            self.sidebar.show_root_status(status)
        self._finish_deferred_close()

    def _on_root_status_error(self, gen: int, worker, message: str) -> None:
        """取得の失敗は「未作成」ではない。検索欄の状態と入力は変えず、しばらく取り直す。"""
        self._status_workers.discard(worker)
        if worker is self._status_worker:
            self._status_worker = None
        if self._accepts_root_status(gen):
            retrying = self._status_retries < STATUS_RETRY_LIMIT
            if not self.content_query_edit.isEnabled():
                self.content_query_edit.setToolTip(
                    "インデックスの状態を取得できないため、内容検索を使えるか確認できていません。"
                )
            self.sidebar.show_root_status_error(message, retrying=retrying)
            if retrying:
                self._status_retries += 1
                self._status_retry_timer.start(STATUS_RETRY_MS)
        self._finish_deferred_close()

    def _update_content_search_availability(self, status: dict) -> None:
        """内容検索欄は、索引済みのルートが1つも無ければ無効化する（W3）。"""
        # 検索バーの構築中は sidebar がまだ無いため、UI部品ではなく常に
        # 存在する設定から現在有効なルートを得る。
        enabled_roots = {entry.path for entry in self.config.roots if entry.enabled}
        enabled = any(
            isinstance(status.get(path), dict)
            and status[path].get("indexed")
            and status[path].get("content_available")
            for path in enabled_roots
        )
        was_enabled = self.content_query_edit.isEnabled()
        self.content_query_edit.setEnabled(enabled)
        if was_enabled and not enabled:
            # 無効化された内容条件を隠れたまま検索へ残さない。
            self.content_query_edit.clear()
        self.content_query_edit.setToolTip(
            (
                "空白は AND、OR / | はいずれか、-語 は除外です。"
                "詳しい書き方は ヘルプ → 検索構文ヘルプ（F1）で確認できます。"
            )
            if enabled
            else (
                "内容検索には有効な内容インデックスが必要です。サイドバーで"
                "「ファイル内容も索引する」を有効にして、インデックス更新を実行してください。"
            )
        )

    def _on_roots_changed(self) -> None:
        self._save_config()
        self._refresh_root_status()

    def _on_root_removed(self, path: str, delete_index: bool) -> None:
        if not delete_index:
            self._save_config()
            self._refresh_root_status()
            return
        operation = self._active_index_operation()
        if operation is not None:
            QMessageBox.information(
                self,
                "フォルダを外す",
                "インデックスの更新・削除・移動・最適化を実行中です。完了後に再実行してください。",
            )
            return
        worker = IndexRemoveWorker(self.db_path, path)
        worker.signals.finished.connect(
            lambda result, p=path, w=worker: self._on_remove_finished(p, w, result)
        )
        worker.signals.cancelled.connect(
            lambda result, p=path, w=worker: self._on_remove_cancelled(p, w, result)
        )
        worker.signals.error.connect(
            lambda message, p=path, w=worker: self._on_remove_error(p, w, message)
        )
        worker.signals.progress.connect(self.sidebar.show_remove_progress)
        self._remove_worker = worker
        self.sidebar.set_removing(True, path)
        self.statusBar().showMessage(f"索引データを削除中: {path}")
        self.pool.start(worker)

    def _on_remove_finished(self, path: str, worker, result: dict) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        # 削除対象を含む進行中・表示済み検索を無効化し、削除済み項目を残さない。
        self._invalidate_search(clear_results=True)
        previous_roots = list(self.config.roots)
        self.config.roots = [entry for entry in self.config.roots if entry.path != path]
        self.sidebar.reload_roots()
        try:
            self.config_manager.save(self.config)
        except (OSError, UnicodeError, UnsupportedConfigVersionError):
            logger.exception("索引削除後の設定保存に失敗しました")
            self.config.roots = previous_roots
            self.sidebar.reload_roots()
            if self._close_requested:
                logger.error(
                    "Registration config save failed while closing; root retained: %s",
                    path,
                )
                self._finish_deferred_close()
            else:
                QMessageBox.warning(
                    self,
                    "登録設定の保存エラー",
                    "索引データの削除は完了しましたが、登録設定を保存できませんでした。"
                    f"\n登録フォルダは設定に残しています: {path}"
                    "\n空になった索引は、設定保存後にインデックス更新で再作成できます。",
                )
                self._refresh_root_status()
            return
        files = int(result.get("files") or 0)
        contents = int(result.get("contents") or 0)
        reclaimable = int(result.get("reclaimable_bytes") or 0)
        message = (
            f"登録フォルダを外し、索引 {files:,} 件"
            f"（内容索引 {contents:,} 件）を削除しました。"
            f"\nDB 内の未使用領域は少なくとも {human_size(reclaimable)} です。"
            "DB 最適化で追加分を含めて回収できます。"
        )
        self.statusBar().showMessage(message.replace("\n", " "), 10000)
        if not self._close_requested:
            QMessageBox.information(self, "索引データの削除完了", message)
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_remove_cancelled(self, path: str, worker, result: dict) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        files = int(result.get("files") or 0)
        self.statusBar().showMessage(
            f"索引データの削除を中止しました（登録を保持、対象 {files:,} 件）",
            8000,
        )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_remove_error(self, path: str, worker, message: str) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        still_registered = any(entry.path == path for entry in self.config.roots)
        registration_note = (
            f"登録フォルダは設定に残しています: {path}"
            if still_registered
            else f"現在の登録設定は保持しました。旧パスの索引は削除できていません: {path}"
        )
        if self._close_requested:
            logger.error("Index removal failed while closing: %s (%s)", message, registration_note)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(
                self,
                "索引データの削除エラー",
                f"{message}\n\n{registration_note}",
            )

    def _on_relocate_requested(self, old_path: str, new_path: str) -> None:
        """登録フォルダの索引を新しいパスへ移す。成功するまで設定のパスは変えない。"""
        if self._active_index_operation() is not None:
            QMessageBox.information(
                self,
                "フォルダの編集",
                "別のインデックス操作を実行中のため、パスは変更していません。"
                "完了後に再実行してください。",
            )
            return
        worker = IndexRelocateWorker(self.db_path, old_path, new_path)
        worker.signals.finished.connect(
            lambda result, o=old_path, n=new_path, w=worker: self._on_relocate_finished(
                o, n, w, result
            )
        )
        worker.signals.cancelled.connect(
            lambda _result, o=old_path, w=worker: self._on_relocate_cancelled(o, w)
        )
        worker.signals.error.connect(
            lambda message, o=old_path, w=worker: self._on_relocate_error(o, w, message)
        )
        worker.signals.progress.connect(self.sidebar.show_relocate_progress)
        self._relocate_worker = worker
        self.sidebar.set_relocating(True, new_path)
        self.statusBar().showMessage(f"索引を新しいパスへ移動中: {new_path}")
        self.pool.start(worker)

    def _on_relocate_finished(
        self, old_path: str, new_path: str, worker, result: dict
    ) -> None:
        if worker is not self._relocate_worker:
            return
        self._relocate_worker = None
        self._status_gen += 1  # 旧パスで始めた状態取得の結果は、もう受け取らない
        self.sidebar.set_relocating(False)
        # 進行中・表示済みの検索は旧パスを指すので無効化する。
        self._invalidate_search(clear_results=True)
        entry = next((e for e in self.config.roots if e.path == old_path), None)
        if entry is not None:
            new_key = os.path.normcase(os.path.normpath(new_path))
            if any(
                e is not entry and os.path.normcase(os.path.normpath(e.path)) == new_key
                for e in self.config.roots
            ):
                self.config.roots = [e for e in self.config.roots if e is not entry]
            else:
                entry.path = new_path
        self.sidebar.reload_roots()
        # 保存に失敗しても戻さない。メモリ上の設定は索引と一致する新パスのままにする。
        saved = self._save_config_silent()
        carried = (
            f"索引 {int(result.get('files') or 0):,} 件を引き継ぎ、"
            if result.get("moved")
            else ""
        )
        self.statusBar().showMessage(
            f"{carried}パスを変更しました。次の更新で新しいフォルダの内容を確認します。", 10000
        )
        if not saved:
            if self._close_requested:
                logger.error("Root path save failed while closing: %s -> %s", old_path, new_path)
            else:
                QMessageBox.warning(
                    self,
                    "登録設定の保存エラー",
                    "索引は新しいパスへ移しましたが、登録設定を保存できませんでした。"
                    f"\nこの画面では新しいパスのまま使えます: {new_path}"
                    "\n次回起動時に旧いパスへ戻っていた場合は、もう一度パスを変更してください。",
                )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_relocate_cancelled(self, old_path: str, worker) -> None:
        if worker is not self._relocate_worker:
            return
        self._relocate_worker = None
        self.sidebar.set_relocating(False)
        self.statusBar().showMessage(
            f"パスの変更を中止しました（旧いパスのままです: {old_path}）", 8000
        )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_relocate_error(self, old_path: str, worker, message: str) -> None:
        if worker is not self._relocate_worker:
            return
        self._relocate_worker = None
        self.sidebar.set_relocating(False)
        self.statusBar().showMessage("パスを変更できませんでした", 8000)
        if self._close_requested:
            logger.error("Index relocation failed while closing: %s (%s)", message, old_path)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(
                self,
                "パスの変更エラー",
                f"{message}\n\nパスは変更していません: {old_path}",
            )
            self._refresh_root_status()

    def _start_index_data_delete(self, paths: list[str]) -> None:
        """選択ルートの索引のみを削除し、登録設定は変更しない。"""
        if self._active_index_operation() is not None:
            return
        worker = IndexBulkRemoveWorker(self.db_path, paths)
        worker.signals.finished.connect(
            lambda results, w=worker: self._on_index_data_delete_finished(w, results)
        )
        worker.signals.cancelled.connect(
            lambda results, w=worker: self._on_index_data_delete_cancelled(w, results)
        )
        worker.signals.error.connect(
            lambda message, results, w=worker: self._on_index_data_delete_error(w, message, results)
        )
        worker.signals.progress.connect(self.sidebar.show_remove_progress)
        self._remove_worker = worker
        self.sidebar.set_removing(True, f"{len(paths)} 件の選択項目")
        self.statusBar().showMessage(f"選択した {len(paths)} 件の索引データを削除中")
        self.pool.start(worker)

    @staticmethod
    def _removed_index_summary(results: list[dict]) -> tuple[int, int, int, int]:
        removed = [result for result in results if result.get("removed")]
        files = sum(int(result.get("files") or 0) for result in removed)
        contents = sum(int(result.get("contents") or 0) for result in removed)
        reclaimable = sum(int(result.get("reclaimable_bytes") or 0) for result in removed)
        return len(removed), files, contents, reclaimable

    def _on_index_data_delete_finished(self, worker, results: list[dict]) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        self._invalidate_search(clear_results=True)
        count, files, contents, reclaimable = self._removed_index_summary(results)
        message = (
            f"{count} 件の登録フォルダの索引 {files:,} 件"
            f"（内容索引 {contents:,} 件）を削除しました。\n"
            "登録フォルダの設定と実際のファイル・フォルダは残っています。\n"
            f"DB 内の未使用領域は少なくとも {human_size(reclaimable)} です。"
            "DB 最適化で追加分を含めて回収できます。"
        )
        self.statusBar().showMessage(message.replace("\n", " "), 10000)
        if not self._close_requested:
            QMessageBox.information(self, "索引データの削除完了", message)
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_index_data_delete_cancelled(self, worker, results: list[dict]) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        count, files, _, _ = self._removed_index_summary(results)
        self.statusBar().showMessage(
            f"索引データの削除を中止しました（{count} 件・索引 {files:,} 件は削除済み、登録は保持）",
            10000,
        )
        if not self._finish_deferred_close():
            self._refresh_root_status()

    def _on_index_data_delete_error(self, worker, message: str, results: list[dict]) -> None:
        if worker is not self._remove_worker:
            return
        self._remove_worker = None
        self.sidebar.set_removing(False)
        count, files, _, _ = self._removed_index_summary(results)
        summary = f"\n完了済み: {count} 件・索引 {files:,} 件" if count else ""
        if self._close_requested:
            logger.error("Bulk index data removal failed: %s%s", message, summary)
            self._finish_deferred_close()
        else:
            QMessageBox.warning(
                self,
                "索引データの削除エラー",
                f"{message}{summary}\n\n登録フォルダの設定と実際のファイル・フォルダは保持しています。",
            )
            self._refresh_root_status()

    # ------------------------------------------------------------ スニペット --
    def _invalidate_snippet_view(self) -> int:
        """Detach the displayed request while retaining workers until they terminate."""
        self._snippet_req += 1
        self._snippet_worker = None
        self._preview_worker = None
        self._waiting_preview = None
        self.preview_label.clear()
        self.preview_label.hide()
        self.snippet_host.setVisible(False)
        return self._snippet_req

    def _on_selection_changed(self) -> None:
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            self._invalidate_snippet_view()
            return
        hit = self.model.hit_at(rows[0].row())
        if hit is None:
            self._invalidate_snippet_view()
            return
        if not hit.is_dir and hit.ext.lower() in IMAGE_EXTENSIONS:
            request_id = self._invalidate_snippet_view()
            worker = ImagePreviewWorker(
                request_id,
                hit.path,
                max_size=QSize(900, 480),
            )
            worker.signals.finished.connect(
                lambda request_id, image, w=worker:
                    self._on_image_preview(w, request_id, image)
            )
            worker.signals.error.connect(
                lambda request_id, message, w=worker:
                    self._on_image_preview_error(w, request_id, message)
            )
            self._preview_worker = worker
            self.snippet_host.setVisible(True)
            self.snippet_title.setText("画像プレビュー（読み込み中）")
            self.snippet_browser.setHtml("<i>読み込み中...</i>")
            self._waiting_preview = worker
            self._start_waiting_preview()
            return
        if self._current_content_parsed is None:
            self._invalidate_snippet_view()
            return
        request_id = self._invalidate_snippet_view()
        worker = SnippetWorker(
            request_id,
            self.db_path,
            hit,
            self._current_content_parsed.terms,
            self.config.ui.snippet_context_chars,
        )
        worker.signals.finished.connect(
            lambda request_id, snippets, w=worker:
                self._on_snippets(w, request_id, snippets)
        )
        worker.signals.error.connect(
            lambda message, request_id=request_id, w=worker:
                self._on_snippet_error(w, request_id, message)
        )
        self._snippet_worker = worker
        self._snippet_workers.add(worker)
        self.snippet_host.setVisible(True)
        self.snippet_title.setText("スニペット（読み込み中）")
        self.snippet_browser.setHtml("<i>読み込み中...</i>")
        self.pool.start(worker)

    def _start_waiting_preview(self) -> None:
        """空きがあれば、待っているプレビュー（最後に選んだ1件）を読み込み始める。

        枠は場所ごとに分ける。応答しない NAS の画像が、手元の画像の表示まで止めないようにする。
        """
        worker = self._waiting_preview
        if worker is None:
            return
        place = location_key(worker.path)
        running = sum(location_key(other.path) == place for other in self._preview_workers)
        if running >= MAX_RUNNING_PREVIEWS:
            return
        self._waiting_preview = None
        self._preview_workers.add(worker)
        self._preview_pool.setMaxThreadCount(
            max(self._preview_pool.maxThreadCount(), len(self._preview_workers))
        )
        self._preview_pool.start(worker)

    def _on_preview_ended(self, worker) -> None:
        self._preview_workers.discard(worker)
        if worker is self._preview_worker:
            self._preview_worker = None
        self._start_waiting_preview()

    def _on_image_preview(self, worker, request_id: int, image) -> None:
        self._on_preview_ended(worker)
        if request_id != self._snippet_req:
            self._finish_deferred_close()
            return
        self.snippet_host.setVisible(True)
        self.snippet_title.setText("画像プレビュー")
        self.preview_label.setPixmap(QPixmap.fromImage(image))
        self.preview_label.show()
        self.snippet_browser.clear()
        self._finish_deferred_close()

    def _on_image_preview_error(self, worker, request_id: int, message: str) -> None:
        self._on_preview_ended(worker)
        if request_id == self._snippet_req and not self._close_requested:
            self.snippet_host.setVisible(True)
            self.snippet_title.setText("画像プレビュー（読み込み失敗）")
            self.snippet_browser.setPlainText(f"画像を読み込めませんでした: {message}")
        self._finish_deferred_close()

    def _on_snippets(self, worker, request_id: int, snippets: list) -> None:
        self._snippet_workers.discard(worker)
        if worker is self._snippet_worker:
            self._snippet_worker = None
        if request_id != self._snippet_req:
            self._finish_deferred_close()
            return
        self.snippet_host.setVisible(True)
        self.snippet_title.setText(f"スニペット（{len(snippets)} 件）")
        doc = self.snippet_browser.document()
        doc.setDefaultStyleSheet(theme.mark_css(self.config.ui.theme))
        if snippets:
            self.snippet_browser.setHtml("<hr>".join(s.html for s in snippets))
        else:
            self.snippet_browser.setHtml("<i>このファイルにスニペットはありません</i>")
        self._finish_deferred_close()

    def _on_snippet_error(self, worker, request_id: int, message: str) -> None:
        self._snippet_workers.discard(worker)
        if worker is self._snippet_worker:
            self._snippet_worker = None
        if request_id == self._snippet_req and not self._close_requested:
            self.snippet_host.setVisible(True)
            self.snippet_title.setText("スニペット（読み込み失敗）")
            self.snippet_browser.setPlainText(f"スニペットを読み込めませんでした: {message}")
        self._finish_deferred_close()

    # ------------------------------------------------------------ アクション --
    def _selected_hit(self):
        rows = self.table.selectionModel().selectedRows()
        return self.model.hit_at(rows[0].row()) if rows else None

    def _open_path(self, path: str) -> None:
        """既定のアプリでパスを開く。開けなかったことを黙って捨てない。"""
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self.statusBar().showMessage(
                f"開けませんでした（移動・削除された可能性があります）: {path}", 8000
            )

    def _reveal_path(self, path: str) -> None:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", "/select,", path])
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def _open_help(self) -> None:
        """ヘルプをモードレスで開く。既に開いていれば前面へ出すだけにする。

        `.exec()`（モーダル）だと開いている間は本体を一切操作できず、
        「ヘルプを見ながら索引更新や検索をする」ができない。
        """
        if self._help_dialog is None:
            self._help_dialog = HelpDialog(self)
            self._help_dialog.finished.connect(self._on_help_closed)
        self._help_dialog.show()
        self._help_dialog.raise_()
        self._help_dialog.activateWindow()

    def _on_help_closed(self, _result: int) -> None:
        self._help_dialog = None

    def _open_log_folder(self) -> None:
        # 起動時にログ保存先へのフォールバックが起きていた場合、log_dir() を
        # 再計算すると本来の（書き込めなかった）優先先を指してしまう。
        # 実際に使われたログファイルの場所があればそちらを優先する。
        folder = self._log_file_path.parent if self._log_file_path else log_dir()
        if not folder.is_dir() or not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder))):
            self.statusBar().showMessage(
                f"ログフォルダを開けませんでした（まだ作成されていない可能性があります）: {folder}",
                8000,
            )

    def _open_selected(self, _index=None) -> None:
        hit = self._selected_hit()
        if hit:
            self._open_path(hit.path)

    def _reveal_selected(self) -> None:
        hit = self._selected_hit()
        if hit is not None:
            self._reveal_path(hit.path)

    def _edit_selected_tags(self) -> None:
        hit = self._selected_hit()
        if hit is None or hit.source_file_id is None:
            QMessageBox.information(self, "タグ", "タグの編集はインデックス検索の結果で利用できます。")
            return
        if self._tag_worker is not None:
            self.statusBar().showMessage("別のタグ編集を処理中です。完了後に実行してください。", 5000)
            return
        # 選択は途中で変わり得るので、対象は開始時の file_id とパスに固定する。
        worker = TagLoadWorker(self.db_path, hit.source_file_id, hit.path)
        worker.signals.finished.connect(
            lambda names, w=worker, h=hit: self._on_tags_loaded(w, h, names)
        )
        worker.signals.stale.connect(lambda w=worker: self._on_tag_load_stale(w))
        worker.signals.cancelled.connect(lambda w=worker: self._on_tag_load_cancelled(w))
        worker.signals.error.connect(
            lambda message, w=worker: self._on_tag_load_error(w, message)
        )
        self._tag_worker = worker
        self.statusBar().showMessage(f"タグを読み込み中: {hit.name}")
        # 行列に並ぶプレビューなどより先に実行する。
        self.pool.start(worker, 1)

    def _on_tags_loaded(self, worker, hit, names: list) -> None:
        if worker is not self._tag_worker:
            return
        if self._close_requested:
            self._end_tag_edit()
            return
        self.statusBar().clearMessage()
        self._ask_tags(hit, ", ".join(names))

    def _on_tag_load_stale(self, worker) -> None:
        if worker is not self._tag_worker:
            return
        self.statusBar().clearMessage()
        if not self._close_requested:
            QMessageBox.warning(
                self, "タグを編集", "索引が変わったため、タグを編集できません。検索し直してください。"
            )
        self._end_tag_edit()

    def _on_tag_load_cancelled(self, worker) -> None:
        if worker is self._tag_worker:
            self._end_tag_edit()

    def _on_tag_load_error(self, worker, message: str) -> None:
        if worker is not self._tag_worker:
            return
        self.statusBar().clearMessage()
        if self._close_requested:
            logger.error("Tag load failed while closing: %s", message)
        else:
            QMessageBox.warning(self, "タグを編集", f"タグを読み込めませんでした: {message}")
        self._end_tag_edit()

    def _ask_tags(self, hit, text: str) -> None:
        value, ok = QInputDialog.getText(
            self, "タグを編集", "タグ（カンマ区切り、空欄ですべて外す）", text=text
        )
        if not ok:
            self._end_tag_edit()
            return
        worker = TagSaveWorker(self.db_path, hit.source_file_id, hit.path, value.split(","))
        worker.signals.finished.connect(lambda w=worker, h=hit: self._on_tags_saved(w, h))
        worker.signals.stale.connect(
            lambda w=worker, h=hit, v=value: self._on_tag_save_stale(w, h, v)
        )
        worker.signals.error.connect(
            lambda message, w=worker, h=hit, v=value: self._on_tag_save_error(w, h, v, message)
        )
        self._tag_worker = worker
        self.statusBar().showMessage(f"タグを保存中: {hit.name}")
        self.pool.start(worker, 1)

    def _on_tags_saved(self, worker, hit) -> None:
        if worker is not self._tag_worker:
            return
        self.statusBar().showMessage(f"タグを更新しました: {hit.name}", 5000)
        if not self._end_tag_edit():
            self._refresh_root_status()

    def _on_tag_save_stale(self, worker, hit, value: str) -> None:
        if worker is not self._tag_worker:
            return
        self.statusBar().clearMessage()
        # 同じ対象へは書けないので出し直さず、入力した内容を本文に残す。利用者の入力なので、
        # 終了待ちの間でも黙って捨てない（ほかの処理の失敗と違い、ログだけにしない）。
        QMessageBox.warning(
            self,
            "タグを編集",
            "索引が変わったため、タグを保存しませんでした。検索し直してください。\n\n"
            f"入力した内容: {value}",
        )
        self._end_tag_edit()

    def _on_tag_save_error(self, worker, hit, value: str, message: str) -> None:
        if worker is not self._tag_worker:
            return
        # 終了待ちの間でも出し直す。保存かキャンセルで決着してから終了を再開する。
        if "locked" in message or "busy" in message:
            reason = "索引を使用中です。索引の更新などが終わってから保存してください。"
        else:
            reason = message
        self.statusBar().clearMessage()
        QMessageBox.warning(self, "タグを編集", f"タグを保存できませんでした。{reason}")
        self._ask_tags(hit, value)

    def _end_tag_edit(self) -> bool:
        """タグ編集を終える。保留していた終了を再開した場合は True。"""
        self._tag_worker = None
        return self._finish_deferred_close()

    def _show_context_menu(self, pos) -> None:
        hit = self._selected_hit()
        if hit is None:
            return
        menu = QMenu(self)
        menu.addAction("開く", self._open_selected)
        menu.addAction("フォルダで表示", self._reveal_selected)
        if hit.source_file_id is not None:
            menu.addSeparator()
            menu.addAction("タグを編集...", self._edit_selected_tags)
        menu.addSeparator()
        menu.addAction("パスをコピー", lambda: QApplication.clipboard().setText(hit.path))
        menu.addAction("名前をコピー", lambda: QApplication.clipboard().setText(hit.name))
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _write_csv_atomic(self, target: Path, header: list[str], rows: list[list]) -> bool:
        """一時ファイルへ書いてから置き換える。失敗時は既存ファイルを変更しない。"""
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8-sig",
                newline="",
                dir=target.parent,
                prefix=f".{target.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                writer = csv.writer(stream)
                writer.writerow(header)
                for row in rows:
                    writer.writerow(row)
            temporary.replace(target)
            return True
        except (OSError, UnicodeError, ValueError, OverflowError, csv.Error) as exc:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()
            logger.exception("CSV エクスポートに失敗しました: %s", target)
            QMessageBox.warning(
                self,
                "CSV エクスポートエラー",
                f"CSV を保存できませんでした。既存のファイルは変更していません: {exc}",
            )
            return False

    def _export_csv(self) -> None:
        hits = self.model.all_hits()
        if not hits:
            QMessageBox.information(self, "CSV エクスポート", "エクスポートする検索結果がありません。")
            return
        default = f"search_result_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path, _ = QFileDialog.getSaveFileName(self, "CSV 保存", default, "CSV Files (*.csv)")
        if not path:
            return
        rows = [
            [
                _neutralize_csv_formula(h.name),
                _neutralize_csv_formula(h.parent),
                _neutralize_csv_formula(h.path),
                _neutralize_csv_formula(h.ext),
                h.size,
                format_mtime(h.mtime),
            ]
            for h in hits
        ]
        if self._write_csv_atomic(
            Path(path), ["名前", "場所", "パス", "拡張子", "サイズ", "更新日時"], rows
        ):
            self.statusBar().showMessage(f"CSV を保存しました: {path}", 6000)

    # -------------------------------------------- 内容索引の未完了一覧（W5） --
    def _open_incomplete_dialog(self, *, roots: list[str] | None = None) -> None:
        # 検索結果のリンクでは、その検索で未完了だったルートを渡す。ツール
        # メニューからの起動は、現在有効なルート全体を確認する。
        if roots is None:
            roots = self.sidebar.enabled_roots()
        else:
            roots = list(roots)
        if not roots:
            QMessageBox.information(self, "内容索引の未完了一覧", "検索対象のフォルダがありません。")
            return
        if self._incomplete_worker is not None:
            return
        # 大規模インデックスでも、状態ごとに上限付きで列挙する。UIスレッドは
        # 塞がず、終了時はワーカーから SQLite クエリを中断できる。
        worker = IncompleteContentWorker(self.db_path, roots, limit=_INCOMPLETE_CONTENT_LIMIT)
        worker.signals.finished.connect(
            lambda results, w=worker: self._on_incomplete_content_ready(w, results)
        )
        worker.signals.error.connect(
            lambda message, w=worker: self._on_incomplete_content_error(w, message)
        )
        worker.signals.cancelled.connect(
            lambda w=worker: self._on_incomplete_content_cancelled(w)
        )
        self._incomplete_worker = worker
        self.statusBar().showMessage("内容索引の未完了一覧を取得中...")
        self.pool.start(worker)

    def _on_incomplete_content_ready(self, worker, results: dict) -> None:
        if worker is not self._incomplete_worker:
            return
        self._incomplete_worker = None
        if self._close_requested:
            self._finish_deferred_close()
            return
        if not any(hits for hits, _truncated in results.values()):
            QMessageBox.information(
                self, "内容索引の未完了一覧", "内容索引が未完了の項目は見つかりませんでした。"
            )
            self._finish_deferred_close()
            return
        dialog = IncompleteContentDialog(
            results,
            on_open=self._open_path,
            on_reveal=self._reveal_path,
            on_export=self._export_incomplete_csv,
            parent=self,
        )
        dialog.exec()
        self._finish_deferred_close()

    def _on_incomplete_content_cancelled(self, worker) -> None:
        if worker is not self._incomplete_worker:
            return
        self._incomplete_worker = None
        if not self._close_requested:
            self.statusBar().showMessage("内容索引の未完了一覧の取得を中止しました。", 5000)
        self._finish_deferred_close()

    def _on_incomplete_content_error(self, worker, message: str) -> None:
        if worker is not self._incomplete_worker:
            return
        self._incomplete_worker = None
        if self._close_requested:
            logger.error("Incomplete-content enumeration failed while closing: %s", message)
        else:
            QMessageBox.warning(self, "内容索引の未完了一覧", f"取得に失敗しました: {message}")
        self._finish_deferred_close()

    def _export_incomplete_csv(self, status: str, hits: list) -> None:
        if not hits:
            return
        label = STATUS_LABELS.get(status, (status, ""))[0]
        default = f"incomplete_{status.lower()}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"
        path, _ = QFileDialog.getSaveFileName(self, "CSV 保存", default, "CSV Files (*.csv)")
        if not path:
            return
        rows = [
            [
                _neutralize_csv_formula(h.name),
                _neutralize_csv_formula(h.parent),
                _neutralize_csv_formula(h.path),
                _neutralize_csv_formula(h.ext),
                h.size,
                label,
                _neutralize_csv_formula(h.content_error or ""),
            ]
            for h in hits
        ]
        if self._write_csv_atomic(
            Path(path), ["名前", "場所", "パス", "拡張子", "サイズ", "状態", "理由"], rows
        ):
            self.statusBar().showMessage(f"CSV を保存しました: {path}", 6000)

    # ------------------------------------------------------------ そのほか --
    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.config, self)
        if dlg.exec() != QDialog.Accepted:
            return
        dlg.apply()
        saved = self._save_config()
        app = QApplication.instance()
        theme.apply_theme(app, self.config.ui.theme)
        self._apply_ui_scale()
        self._refresh_completer()
        if not saved:
            QMessageBox.warning(
                self,
                "設定の保存エラー",
                "設定は現在の画面へ適用しましたが、ファイルへ保存できませんでした。"
                "\n保存先の権限と空き容量を確認してください。",
            )

    def _apply_ui_scale(self) -> None:
        app = QApplication.instance()
        font = app.font()
        font.setPointSizeF(max(6.0, self._base_font_size * self.config.ui.ui_scale_percent / 100.0))
        app.setFont(font)

    def _push_history(self, query: str) -> None:
        limit = self.config.ui.history_limit
        history = [query] + [h for h in self.config.search_history if h.casefold() != query.casefold()]
        self.config.search_history = history[: max(0, limit)]
        self._save_config_silent()
        self._refresh_completer()

    def _refresh_completer(self) -> None:
        words = self.config.search_history if self.config.ui.suggestions_enabled else []
        self._completer_model.setStringList(words)

    def _render_feedback(self) -> None:
        messages = [
            message
            for message in (
                self._input_error,
                *self._search_notices,
                self._config_error,
            )
            if message
        ]
        if messages:
            self.error_label.setText("\n".join(messages))
            self.error_label.show()
        else:
            self.error_label.clear()
            self.error_label.hide()

    def _show_error(self, message: str) -> None:
        self._input_error = message
        self._render_feedback()

    def _clear_error(self) -> None:
        self._input_error = ""
        self._render_feedback()

    def _set_search_notices(self, messages: list[str]) -> None:
        self._search_notices = [message for message in messages if message]
        self._render_feedback()

    def _append_search_notice(self, message: str) -> None:
        if message and message not in self._search_notices:
            self._search_notices.append(message)
            self._render_feedback()

    def _set_incomplete_content_roots(self, roots: set[str]) -> None:
        """内容検索の直後に、未完了フォルダがあればクリック可能な導線を出す（W5）。"""
        self._incomplete_content_roots = set(roots)
        if roots:
            self.incomplete_content_link.setText(
                f'<a href="open">内容索引が未完了の検索対象が {len(roots)} 件あるため、'
                "内容検索の結果は不完全な可能性があります。クリックして詳細を確認できます。</a>"
            )
            self.incomplete_content_link.show()
        else:
            self.incomplete_content_link.clear()
            self.incomplete_content_link.hide()

    def _set_config_error(self, message: str) -> None:
        self._config_error = message
        self._render_feedback()

    def _save_config(self) -> bool:
        return self._save_config_silent()

    def _save_config_silent(self) -> bool:
        self._remember_window_size()
        name_target = self.name_target_combo.currentData()
        if name_target:
            self.config.search.default_name_target = name_target
        backend = self.engine_combo.currentData()
        if backend:
            self.config.search.name_backend = backend
        try:
            self.config_manager.save(self.config)
        except (OSError, UnicodeError, UnsupportedConfigVersionError) as exc:
            logger.exception("設定の保存に失敗しました")
            self._last_config_save_ok = False
            message = (
                "設定を保存できませんでした。変更はこの画面では有効ですが、"
                f"次回起動時に失われる可能性があります: {exc}"
            )
            self._set_config_error(message)
            self.statusBar().showMessage(message, 12000)
            return False
        self._last_config_save_ok = True
        self._set_config_error("")
        return True

    def closeEvent(self, event) -> None:  # noqa: N802
        self._cancel_search()
        if self._duplicate_worker is not None:
            self._duplicate_worker.cancel()
        if self._incomplete_worker is not None:
            self._incomplete_worker.cancel()
        self._waiting_preview = None
        self._status_retry_timer.stop()
        # 読み込みは捨ててよい。書き込みは中止せず、終わるのを待つ。
        if isinstance(self._tag_worker, TagLoadWorker):
            self._tag_worker.cancel()
        if (
            self._optimize_worker is not None
            or self._remove_worker is not None
            or self._relocate_worker is not None
            or self._orphan_worker is not None
        ):
            self._cancel_index_operation()
        if self._refresh_token is not None:
            self._cancel_index_refresh()
        if self._has_blocking_work():
            self._close_requested = True
            self.statusBar().showMessage("バックグラウンド処理の安全な終了後に閉じます")
            event.ignore()
            return
        if not self._save_config_silent():
            QMessageBox.warning(
                self,
                "設定の保存エラー",
                "設定を保存できないまま終了します。今回の変更は次回起動時に"
                "失われる可能性があります。",
            )
        super().closeEvent(event)

    def _has_blocking_work(self) -> bool:
        return any(
            (
                self._live_worker is not None,
                self._index_worker is not None,
                self._refresh_token is not None,
                self._optimize_worker is not None,
                self._remove_worker is not None,
                self._relocate_worker is not None,
                self._duplicate_worker is not None,
                self._orphan_worker is not None,
                self._incomplete_worker is not None,
                self._tag_worker is not None,
                bool(self._retired_search_workers),
                bool(self._snippet_workers),
                bool(self._preview_workers),
                bool(self._status_workers),
            )
        )

    def _finish_deferred_close(self) -> bool:
        """全ての長時間処理が終了したら、保留していたcloseを再実行する。"""
        if not self._close_requested or self._has_blocking_work():
            return False
        self._close_requested = False
        QTimer.singleShot(0, self.close)
        return True

