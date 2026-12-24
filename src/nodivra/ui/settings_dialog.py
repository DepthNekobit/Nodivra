"""設定ダイアログ。機能の有効/無効をここでユーザが選択する。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nodivra.core.models import AppConfig
from nodivra.core.performance import (
    LEGACY_LARGE_3_0_1,
    PROFILES,
    apply_profile,
    detected_profile,
    is_legacy_large_custom,
)

# プリセットの数値を反映するスピンボックス。この5つのどれかを利用者が直接
# 編集した瞬間、コンボはその場で「カスタム」へ切り替わる（Apply時の
# 事後判定はしない。Q-20/W11 参照）。
_PROFILE_SPINBOX_NAMES = (
    "max_results_spin", "workers_spin", "max_mb_spin",
    "scan_workers_spin", "extract_workers_spin",
)


class SettingsDialog(QDialog):
    def __init__(self, config: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("設定")
        self.resize(520, 480)
        self.config = config
        # `_on_profile_changed` がスピンボックスへ値を書き戻す間だけ True にし、
        # プログラム的な変更を「利用者の編集」と誤認してカスタムへ落とさない。
        self._applying_profile = False

        tabs = QTabWidget()
        tabs.addTab(self._appearance_tab(), "外観")
        tabs.addTab(self._search_tab(), "検索")
        tabs.addTab(self._index_tab(), "インデックス")
        self._refresh_stale_large_hint()

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(tabs)
        layout.addWidget(buttons)

    def _appearance_tab(self) -> QWidget:
        ui = self.config.ui
        w = QWidget()
        form = QFormLayout(w)

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("ダーク", "dark")
        self.theme_combo.addItem("ライト", "light")
        self.theme_combo.setCurrentIndex(0 if ui.theme == "dark" else 1)
        form.addRow("テーマ", self.theme_combo)

        self.scale_combo = QComboBox()
        for v in (80, 90, 100, 110, 125, 150):
            self.scale_combo.addItem(f"{v}%", v)
        idx = self.scale_combo.findData(ui.ui_scale_percent)
        self.scale_combo.setCurrentIndex(idx if idx >= 0 else 2)
        form.addRow("UI スケール", self.scale_combo)

        self.suggest_check = QCheckBox("検索履歴からサジェストを表示する")
        self.suggest_check.setChecked(ui.suggestions_enabled)
        form.addRow(self.suggest_check)

        self.history_spin = QSpinBox()
        self.history_spin.setRange(0, 200)
        self.history_spin.setValue(ui.history_limit)
        form.addRow("履歴の保持件数", self.history_spin)

        self.snippet_spin = QSpinBox()
        self.snippet_spin.setRange(10, 500)
        self.snippet_spin.setValue(ui.snippet_context_chars)
        form.addRow("スニペット前後の文字数", self.snippet_spin)
        return w

    def _search_tab(self) -> QWidget:
        s = self.config.search
        w = QWidget()
        form = QFormLayout(w)

        self.max_results_spin = QSpinBox()
        self.max_results_spin.setRange(100, 100_000)
        self.max_results_spin.setSingleStep(500)
        self.max_results_spin.setValue(s.max_results)
        form.addRow("最大表示件数", self.max_results_spin)

        self.workers_spin = QSpinBox()
        self.workers_spin.setRange(1, 32)
        self.workers_spin.setValue(s.live_workers)
        form.addRow("ライブ検索の並列数", self.workers_spin)

        self.hidden_check = QCheckBox("隠しファイル・隠しフォルダも検索する")
        self.hidden_check.setChecked(s.include_hidden)
        form.addRow(self.hidden_check)

        self.incremental_check = QCheckBox("入力しながら検索する（インデックス検索時）")
        self.incremental_check.setChecked(s.incremental_index_search)
        form.addRow(self.incremental_check)

        self.excluded_edit = QPlainTextEdit()
        self.excluded_edit.setPlainText("\n".join(s.excluded_dirs))
        self.excluded_edit.setFixedHeight(120)
        form.addRow("除外フォルダ名\n（1行に1つ）", self.excluded_edit)

        self.excluded_ext_edit = QPlainTextEdit()
        self.excluded_ext_edit.setPlainText("\n".join(s.excluded_extensions))
        self.excluded_ext_edit.setFixedHeight(55)
        form.addRow("除外拡張子\n（1行に1つ）", self.excluded_ext_edit)

        self.excluded_glob_edit = QPlainTextEdit()
        self.excluded_glob_edit.setPlainText("\n".join(s.excluded_globs))
        self.excluded_glob_edit.setFixedHeight(55)
        form.addRow("除外パターン（glob）\n（1行に1つ）", self.excluded_glob_edit)

        self.excluded_regex_edit = QPlainTextEdit()
        self.excluded_regex_edit.setPlainText("\n".join(s.excluded_regexes))
        self.excluded_regex_edit.setFixedHeight(55)
        form.addRow("除外パターン（正規表現）\n（1行に1つ）", self.excluded_regex_edit)
        return w

    def _index_tab(self) -> QWidget:
        ix = self.config.index
        w = QWidget()
        form = QFormLayout(w)

        self.profile_combo = QComboBox()
        self.profile_combo.addItem("カスタム", None)
        for key, profile in PROFILES.items():
            self.profile_combo.addItem(profile.label, key)
        self.profile_combo.addItem("このPCに合わせて提案", "auto")
        # 保存値をそのまま信用する。数値を再照合すると、将来プリセットの
        # 数値を調整するたびに「何もいじっていないのに custom 扱いになる」
        # 不具合を再発させる（`_SETTING_CHOICES` で値域は既に保証されている）。
        current_profile = ix.performance_mode if ix.performance_mode in {*PROFILES, "auto"} else None
        self.profile_combo.setCurrentIndex(self.profile_combo.findData(current_profile))
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        form.addRow("性能プロファイル", self.profile_combo)

        # 3.0.2 で旧 `large` の数値のまま `custom` に落ちた利用者への案内（Q-20）。
        # `D-31` により読み込み時には書き換えず、押したときだけ現在の `large` にする。
        large = PROFILES["large"]
        legacy = LEGACY_LARGE_3_0_1
        stale_box = QWidget()
        # 余った高さを受け取って案内とボタンの間が空かないよう、高さは中身に合わせる。
        stale_box.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        stale_layout = QVBoxLayout(stale_box)
        stale_layout.setContentsMargins(0, 0, 0, 0)
        self.stale_large_hint = QLabel(
            f"以前の版の「大規模」の値（走査 {legacy.scan_workers}・ライブ検索 "
            f"{legacy.live_workers}）のままです。"
        )
        self.stale_large_button = QPushButton(
            f"現在の「大規模」（走査 {large.scan_workers}・ライブ検索 {large.live_workers}）に更新"
        )
        self.stale_large_button.clicked.connect(
            lambda: self.profile_combo.setCurrentIndex(self.profile_combo.findData("large"))
        )
        stale_layout.addWidget(self.stale_large_hint)
        stale_layout.addWidget(self.stale_large_button, 0, Qt.AlignLeft)
        form.addRow(stale_box)
        self._stale_large_at_open = is_legacy_large_custom(self.config)

        self.content_ext_edit = QPlainTextEdit()
        self.content_ext_edit.setPlainText(", ".join(ix.content_extensions))
        self.content_ext_edit.setFixedHeight(90)
        form.addRow("内容を索引する拡張子\n（カンマ区切り）", self.content_ext_edit)

        self.max_mb_spin = QSpinBox()
        self.max_mb_spin.setRange(1, 512)
        self.max_mb_spin.setValue(ix.max_file_mb)
        form.addRow("内容索引の最大サイズ (MB)", self.max_mb_spin)

        self.scan_workers_spin = QSpinBox()
        self.scan_workers_spin.setRange(1, 64)
        self.scan_workers_spin.setValue(ix.scan_workers)
        self.scan_workers_spin.setToolTip(
            "フォルダ走査のスレッド数。ネットワークドライブでは大きめ（32 以上）が有効です"
        )
        form.addRow("走査の並列数", self.scan_workers_spin)

        self.extract_workers_spin = QSpinBox()
        self.extract_workers_spin.setRange(1, 16)
        self.extract_workers_spin.setValue(ix.extraction_workers)
        self.extract_workers_spin.setToolTip(
            "内容抽出のワーカープロセス数。CPU コア数程度が目安です（1 でスレッド動作）"
        )
        form.addRow("内容抽出の並列数", self.extract_workers_spin)

        self.auto_refresh_check = QCheckBox("起動時にインデックスを自動更新する")
        self.auto_refresh_check.setChecked(ix.auto_refresh_on_launch)
        form.addRow(self.auto_refresh_check)

        self.verify_hashes_check = QCheckBox("同一サイズ・更新日時の内容もハッシュで検証する")
        self.verify_hashes_check.setChecked(ix.verify_content_hashes)
        self.verify_hashes_check.setToolTip("更新時のディスク読み取りが増えます。時刻が信用できない同期媒体向けです。")
        form.addRow(self.verify_hashes_check)

        self.quick_update_check = QCheckBox(
            "フォルダの更新日時が変わっていなければ再走査を省略する（クイック更新）"
        )
        self.quick_update_check.setChecked(ix.quick_update)
        self.quick_update_check.setToolTip(
            "前回から更新日時が変わっていないフォルダは中身を読み直さないため、"
            "ネットワークドライブなどで更新が軽くなります。ただし既存ファイルの"
            "名前を変えずに中身だけを書き換えた変更は検知されません（フォルダ自体の更新"
            "日時は変わらないため）。そうした変更も確実に拾いたい場合はオフのままにしてください。"
            "除外設定や隠しファイルの設定を変えた直後の更新、前回の更新で開けなかった"
            "フォルダがある場合、および「ハッシュで検証する」が有効な場合は、"
            "自動的に通常の完全更新になります。"
        )
        form.addRow(self.quick_update_check)

        # 初期値を設定し終えた後に接続する（構築中の setValue を編集と誤認しない）。
        for name in _PROFILE_SPINBOX_NAMES:
            getattr(self, name).valueChanged.connect(self._on_profile_spin_edited)
            getattr(self, name).valueChanged.connect(self._refresh_stale_large_hint)
        self.profile_combo.currentIndexChanged.connect(self._refresh_stale_large_hint)
        return w

    def _refresh_stale_large_hint(self) -> None:
        """旧 `large` の数値のまま `custom` のときだけ、更新の案内を出す（Q-20）。

        開いた時点で該当し、かつ今も「カスタム」で数値が旧値のままのときに限る。
        利用者が数値を触ったりプリセットを選んだりしたら、もう案内しない。
        """
        legacy = LEGACY_LARGE_3_0_1
        still_legacy = (
            self.profile_combo.currentData() is None
            and self.scan_workers_spin.value() == legacy.scan_workers
            and self.extract_workers_spin.value() == legacy.extraction_workers
            and self.workers_spin.value() == legacy.live_workers
            and self.max_mb_spin.value() == legacy.max_file_mb
            and self.max_results_spin.value() == legacy.max_results
        )
        visible = self._stale_large_at_open and still_legacy
        self.stale_large_hint.setVisible(visible)
        self.stale_large_button.setVisible(visible)

    def _on_profile_changed(self) -> None:
        key = self.profile_combo.currentData()
        if key not in {*PROFILES, "auto"}:
            return
        profile = detected_profile() if key == "auto" else PROFILES[key]
        self._applying_profile = True
        try:
            self.max_results_spin.setValue(profile.max_results)
            self.workers_spin.setValue(profile.live_workers)
            self.max_mb_spin.setValue(profile.max_file_mb)
            self.scan_workers_spin.setValue(profile.scan_workers)
            self.extract_workers_spin.setValue(profile.extraction_workers)
        finally:
            self._applying_profile = False

    def _on_profile_spin_edited(self) -> None:
        if self._applying_profile:
            # プリセット選択によるプログラム的な変更。利用者の編集ではない。
            return
        if self.profile_combo.currentData() is not None:
            # 利用者が個別のスピンボックスを触った時点でカスタムへ切り替える。
            # Apply を押すまで待って事後的に判定すると、将来プリセットの
            # 数値を調整するたびに「何もいじっていないのに custom へ落ちる」
            # 不具合を再発させる（Q-20）。
            self.profile_combo.setCurrentIndex(self.profile_combo.findData(None))

    def apply(self) -> None:
        ui = self.config.ui
        ui.theme = self.theme_combo.currentData()
        ui.ui_scale_percent = self.scale_combo.currentData()
        ui.suggestions_enabled = self.suggest_check.isChecked()
        ui.history_limit = self.history_spin.value()
        ui.snippet_context_chars = self.snippet_spin.value()

        s = self.config.search
        s.max_results = self.max_results_spin.value()
        s.live_workers = self.workers_spin.value()
        s.include_hidden = self.hidden_check.isChecked()
        s.incremental_index_search = self.incremental_check.isChecked()
        s.excluded_dirs = [
            line.strip() for line in self.excluded_edit.toPlainText().splitlines() if line.strip()
        ]
        s.excluded_extensions = [
            line.strip().lower().lstrip(".")
            for line in self.excluded_ext_edit.toPlainText().splitlines() if line.strip()
        ]
        s.excluded_globs = [
            line.strip() for line in self.excluded_glob_edit.toPlainText().splitlines() if line.strip()
        ]
        s.excluded_regexes = [
            line.strip() for line in self.excluded_regex_edit.toPlainText().splitlines() if line.strip()
        ]

        ix = self.config.index
        ix.content_extensions = [
            e.strip().lower().lstrip(".")
            for e in self.content_ext_edit.toPlainText().replace("\n", ",").split(",")
            if e.strip()
        ]
        ix.max_file_mb = self.max_mb_spin.value()
        ix.scan_workers = self.scan_workers_spin.value()
        ix.extraction_workers = self.extract_workers_spin.value()
        ix.auto_refresh_on_launch = self.auto_refresh_check.isChecked()
        ix.verify_content_hashes = self.verify_hashes_check.isChecked()
        ix.quick_update = self.quick_update_check.isChecked()
        # コンボの選択を唯一の真実として採用する。数値を再照合しない
        # （将来プリセットの数値を調整するたびに、何もいじっていない設定が
        # custom へ落ちる不具合を防ぐ。Q-20/W11）。
        selected_profile = self.profile_combo.currentData()
        if selected_profile == "auto":
            ix.performance_mode = "auto"
        elif selected_profile in PROFILES:
            ix.performance_mode = selected_profile
            # 表示中の数値がプリセットの正準値からズレないことを保証する
            # （`_on_profile_spin_edited` が正しく動いていればズレないはずの
            # 保険。将来の変更でガードが壊れても数値の不整合を残さない）。
            apply_profile(self.config, PROFILES[selected_profile])
        else:
            # スピンボックスを個別編集した場合は、プリセット表示をCustomへ戻す。
            ix.performance_mode = "custom"
