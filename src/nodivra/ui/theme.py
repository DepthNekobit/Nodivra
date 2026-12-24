"""アプリ全体のテーマ（QSS）。

ダーク/ライトの2テーマ。色は palette 辞書で一元管理し、
string.Template で QSS に流し込む（QSS は {} を多用するため format は使わない）。
"""

from __future__ import annotations

from string import Template

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

# ダークテーマ: 黒基調 + ネオン配色
# - 背景は純黒を避け、青みのあるダークグレー（#121212 前後の輝度）にする。
#   純黒 + 明るい文字はハレーション（文字のにじみ）で目が疲れるため。
# - 文字は純白でなくシアン寄りのオフホワイト。
# - 境界線は WCAG の非テキスト基準 3:1 以上を満たす明度まで上げ、
#   「項目や範囲の境目がわかりづらい」問題を解消する。
# - ネオンシアンのボタン上の文字は暗色にする（明るい地に白文字は読めない）。
DARK = {
    "bg": "#12151c",
    "surface": "#181d27",
    "surface2": "#1f2634",
    "border": "#45749a",
    "text": "#dcf2f9",
    "subtext": "#8fa8bd",
    "accent": "#00d5f2",
    "accent_hover": "#45e2fa",
    "accent_text": "#081018",
    "danger": "#ff5f87",
    "danger_text": "#081018",
    "selection": "#14405a",
    "mark_bg": "#8e2b84",
}

LIGHT = {
    "bg": "#f2f3f7",
    "surface": "#ffffff",
    "surface2": "#f7f8fb",
    "border": "#d9dbe3",
    "text": "#23242b",
    "subtext": "#6b6e7b",
    "accent": "#3565d4",
    "accent_hover": "#2a55bf",
    "accent_text": "#ffffff",
    "danger": "#c62828",
    "danger_text": "#ffffff",
    "selection": "#dbe5fa",
    "mark_bg": "#ffe08a",
}

_QSS = Template("""
* {
    font-family: "Yu Gothic UI", "Segoe UI", "Hiragino Sans", "Noto Sans CJK JP", sans-serif;
}

QMainWindow, QDialog {
    background: $bg;
    color: $text;
}

QWidget {
    color: $text;
    font-size: 13px;
}
/* QWidget の文字色指定は、無効状態の既定色（パレットの Disabled）も上書きする。
   有効な部品と見分けが付くよう、無効状態の文字色を明示する。 */
QWidget:disabled {
    color: $subtext;
}

/* ---- サイドバー ---- */
QFrame#sidebar {
    background: $surface;
    border-right: 1px solid $border;
}
QLabel.sectionTitle {
    color: $subtext;
    font-size: 11px;
    font-weight: bold;
    letter-spacing: 1px;
    padding: 4px 2px;
}

/* ---- 検索バー ---- */
QFrame#searchBar {
    background: $surface;
    border-bottom: 1px solid $border;
}
QLineEdit#searchInput {
    background: $surface2;
    border: 1px solid $border;
    border-radius: 9px;
    padding: 9px 12px;
    font-size: 15px;
    selection-background-color: $selection;
}
QLineEdit#searchInput:focus {
    border: 1px solid $accent;
}
QLabel#queryError {
    color: $danger;
    font-size: 12px;
    padding: 0 4px;
}

/* ---- 入力全般 ---- */
QLineEdit, QSpinBox, QComboBox, QPlainTextEdit, QTextEdit {
    background: $surface2;
    color: $text;
    border: 1px solid $border;
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: $selection;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus, QTextEdit:focus {
    border-color: $accent;
}
QComboBox::drop-down {
    border: none;
    width: 22px;
}
QComboBox::down-arrow {
    image: none;
    border-left: 4px solid transparent;
    border-right: 4px solid transparent;
    border-top: 5px solid $subtext;
    margin-right: 8px;
}
/* 補完ポップアップ（QCompleter の QListView）やコンボボックスの一覧など、
   専用の規則が無いビューの既定。QWidget の文字色だけが当たり、地が OS の
   パレットのまま（ダークで白地に薄い文字）になるのを防ぐ（Q-27）。 */
QAbstractItemView {
    background: $surface;
    color: $text;
    selection-background-color: $selection;
    selection-color: $text;
    outline: none;
}
QComboBox QAbstractItemView {
    background: $surface;
    border: 1px solid $border;
    selection-background-color: $selection;
    outline: none;
}

/* ---- ボタン ---- */
QPushButton {
    background: $surface2;
    border: 1px solid $border;
    border-radius: 7px;
    padding: 7px 14px;
}
QPushButton:hover {
    background: $selection;
}
QPushButton:pressed {
    background: $selection;
    border-color: $accent;
}
QPushButton:disabled {
    color: $subtext;
    background: $surface;
}
QPushButton#primaryBtn {
    background: $accent;
    border: none;
    color: $accent_text;
    font-weight: bold;
}
QPushButton#primaryBtn:hover {
    background: $accent_hover;
}
QPushButton#primaryBtn:disabled {
    background: $surface2;
    color: $subtext;
}
QPushButton#dangerBtn:hover {
    background: $danger;
    color: $danger_text;
    border-color: $danger;
}
QPushButton.segBtn {
    border-radius: 0;
    padding: 7px 16px;
    border: 1px solid $border;
}
QPushButton.segBtn:checked {
    background: $accent;
    color: $accent_text;
    border-color: $accent;
    font-weight: bold;
}
QPushButton.filterChip {
    padding: 5px 7px;
    font-size: 11px;
}
QPushButton.filterChip:checked {
    background: $accent;
    color: $accent_text;
    border-color: $accent;
    font-weight: bold;
}
QToolButton {
    background: transparent;
    border: none;
    border-radius: 6px;
    padding: 6px;
}
QToolButton:hover {
    background: $selection;
}

/* ---- テーブル ---- */
QTableView {
    background: $bg;
    border: none;
    gridline-color: transparent;
    selection-background-color: $selection;
    selection-color: $text;
    alternate-background-color: $surface;
}
QTableView::item {
    padding: 4px 8px;
    border: none;
}
/* windows11 スタイルは selection-background-color を使わず、細い線しか描かない。 */
QTableView::item:selected {
    background: $selection;
    color: $text;
}
QHeaderView::section {
    background: $bg;
    color: $subtext;
    border: none;
    border-bottom: 1px solid $border;
    padding: 7px 8px;
    font-weight: bold;
}
QTableCornerButton::section {
    background: $bg;
    border: none;
}

/* ---- リスト ---- */
QListWidget {
    background: $surface2;
    border: 1px solid $border;
    border-radius: 7px;
    padding: 3px;
    outline: none;
}
QListWidget::item {
    padding: 5px 6px;
    border-radius: 5px;
}
QListWidget::item:selected {
    background: $selection;
    color: $text;
}

/* ---- スクロール領域 ---- */
/* 枠と地を持たせず、置かれた場所（サイドバーなど）の地をそのまま見せる。
   viewport と中身の地も透明にしないと、パレットの Window 色で塗られる。 */
QScrollArea {
    background: transparent;
    border: none;
}
QScrollArea > QWidget#qt_scrollarea_viewport, QWidget#filterChipHost {
    background: transparent;
}

/* ---- スクロールバー ---- */
QScrollBar:vertical {
    background: transparent;
    width: 10px;
    margin: 2px;
}
QScrollBar::handle:vertical {
    background: $border;
    border-radius: 4px;
    min-height: 30px;
}
QScrollBar::handle:vertical:hover {
    background: $subtext;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0;
}
QScrollBar:horizontal {
    background: transparent;
    height: 10px;
    margin: 2px;
}
QScrollBar::handle:horizontal {
    background: $border;
    border-radius: 4px;
    min-width: 30px;
}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {
    width: 0;
}

/* ---- 進捗パネル（D-53） ---- */
/* 窓（QScrollArea）を使わないため、タブの地の色がそのまま見える。
   ここでは念のため背景を明示的に透明にし、OS既定の配色へ落ちないようにする。
   工程名は sectionTitle（コントラスト不足、Q-27）を使わず、通常の文字色で描く。 */
QWidget#progressRow, QWidget#progressPanel {
    background: transparent;
}
QLabel#progressPhaseLabel {
    color: $text;
    font-weight: 600;
    background: transparent;
}
QLabel#progressDetail {
    color: $subtext;
    background: transparent;
}
QLabel#progressCount {
    color: $subtext;
    background: transparent;
}

/* ---- その他 ---- */
QProgressBar {
    background: $surface2;
    border: none;
    border-radius: 4px;
    height: 8px;
    text-align: center;
    color: transparent;
}
QProgressBar::chunk {
    background: $accent;
    border-radius: 4px;
}
QCheckBox {
    spacing: 7px;
}
QCheckBox::indicator {
    width: 16px;
    height: 16px;
    border: 1px solid $border;
    border-radius: 4px;
    background: $surface2;
}
QCheckBox::indicator:checked {
    background: $accent;
    border-color: $accent;
}
QMenu {
    background: $surface;
    border: 1px solid $border;
    border-radius: 8px;
    padding: 5px;
}
QMenu::item {
    padding: 6px 24px 6px 12px;
    border-radius: 5px;
}
QMenu::item:selected {
    background: $selection;
}
QMenuBar {
    background: $bg;
    border-bottom: 1px solid $border;
}
QMenuBar::item {
    padding: 5px 10px;
    border-radius: 5px;
}
QMenuBar::item:selected {
    background: $selection;
}
QStatusBar {
    background: $surface;
    border-top: 1px solid $border;
    color: $subtext;
}
QSplitter::handle {
    background: $border;
    width: 1px;
    height: 1px;
}
QTabWidget::pane {
    border: 1px solid $border;
    border-radius: 8px;
    top: -1px;
}
/* 地を指定しないと、windows11 スタイルではテーマ切替後も前の配色の地が残る。 */
QTabBar {
    background: transparent;
}
QTabBar::tab {
    background: transparent;
    color: $subtext;
    padding: 8px 18px;
    border: none;
    border-bottom: 2px solid transparent;
}
QTabBar::tab:selected {
    color: $text;
    border-bottom: 2px solid $accent;
    font-weight: bold;
}
/* サイドバーは幅が限られるため、タブの左右パディングを詰める */
QFrame#sidebar QTabBar::tab {
    padding: 8px 10px;
}
QFrame#sidebar QTabWidget::pane {
    border: none;
}
/* タブが多いときのスクロール矢印。既定の小さな矢印を、押せる大きさで表示する。 */
QTabBar QToolButton {
    background: $surface2;
    border: 1px solid $border;
    border-radius: 6px;
    min-width: 28px;
    min-height: 28px;
    padding: 3px;
}
QTabBar QToolButton:hover {
    background: $selection;
    border-color: $accent;
}
QTabBar QToolButton::left-arrow, QTabBar QToolButton::right-arrow {
    width: 10px;
    height: 10px;
}
QGroupBox {
    border: 1px solid $border;
    border-radius: 8px;
    margin-top: 10px;
    padding-top: 6px;
}
QGroupBox::title {
    subcontrol-origin: margin;
    left: 10px;
    padding: 0 4px;
    color: $subtext;
}
QTextBrowser {
    background: $surface2;
    border: 1px solid $border;
    border-radius: 7px;
    padding: 6px;
}
QToolTip {
    background: $surface;
    color: $text;
    border: 1px solid $border;
    padding: 5px;
}
""")


def build_stylesheet(theme: str) -> str:
    palette = dict(DARK if theme == "dark" else LIGHT)
    return _QSS.substitute(palette)


def build_palette(theme: str) -> QPalette:
    """テーマの色から作る QPalette。

    QSS は部品ごとの見た目を決めるだけで、アプリのパレットは変えない。QSS の規則が
    届かない描画（補完ポップアップの地、スピンボックスの矢印、リンクの色、
    QTextBrowser の ``palette(...)`` 参照、QSS に規則の無い部品）は OS 既定の
    パレットへ落ち、ダークテーマでは白地に薄い文字や濃い青のリンクになる（Q-27）。
    パレットもテーマに合わせて、そうした落ち先を無くす。
    """
    colors = DARK if theme == "dark" else LIGHT
    palette = QPalette()

    def put(role: QPalette.ColorRole, color: str, group: QPalette.ColorGroup | None = None) -> None:
        if group is None:
            palette.setColor(role, QColor(color))
        else:
            palette.setColor(group, role, QColor(color))

    for role, key in (
        (QPalette.ColorRole.Window, "bg"),
        (QPalette.ColorRole.WindowText, "text"),
        (QPalette.ColorRole.Base, "surface2"),
        (QPalette.ColorRole.AlternateBase, "surface"),
        (QPalette.ColorRole.Text, "text"),
        (QPalette.ColorRole.Button, "surface2"),
        (QPalette.ColorRole.ButtonText, "text"),
        (QPalette.ColorRole.BrightText, "text"),
        (QPalette.ColorRole.ToolTipBase, "surface"),
        (QPalette.ColorRole.ToolTipText, "text"),
        (QPalette.ColorRole.PlaceholderText, "subtext"),
        (QPalette.ColorRole.Highlight, "selection"),
        (QPalette.ColorRole.HighlightedText, "text"),
        (QPalette.ColorRole.Link, "accent"),
        (QPalette.ColorRole.LinkVisited, "accent"),
        (QPalette.ColorRole.Mid, "border"),
        (QPalette.ColorRole.Midlight, "border"),
        (QPalette.ColorRole.Dark, "border"),
        (QPalette.ColorRole.Shadow, "border"),
    ):
        put(role, colors[key])
    for role in (
        QPalette.ColorRole.WindowText,
        QPalette.ColorRole.Text,
        QPalette.ColorRole.ButtonText,
    ):
        put(role, colors["subtext"], QPalette.ColorGroup.Disabled)
    return palette


def apply_theme(app: QApplication, theme: str) -> None:
    """スタイルシートとパレットを同じテーマで適用する。"""
    app.setStyleSheet(build_stylesheet(theme))
    app.setPalette(build_palette(theme))


def mark_css(theme: str) -> str:
    """スニペット HTML 内の <mark> 用スタイル。"""
    palette = DARK if theme == "dark" else LIGHT
    return (
        f"mark {{ background: {palette['mark_bg']}; color: {palette['text']};"
        " border-radius: 3px; padding: 0 2px; }"
    )
