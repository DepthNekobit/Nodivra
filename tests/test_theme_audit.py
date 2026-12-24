"""ダーク/ライト双方で、色の指定漏れ・読めない配色が無いことの監査（Q-27）。

``test_theme.py`` は文字列の有無しか見ないため、規則の無い部品が OS 既定のパレットへ落ちて
ダークで白地に薄い文字になる、といった漏れを検出できなかった。ここでは次の3層で確かめる。

1. 配色表のコントラスト（QSS・パレットで実際に重なる文字色と地色の組）。
2. 画面に出る全ウィジェットのクラスが、QSS の規則かパレットで色を持つこと。
3. 実際に描画した画素（トップレベルを撮って各部品の領域を切り出す）で、地の明暗が
   テーマに合い、文字が読めること。
"""

from __future__ import annotations

import collections
import os
import re
from collections.abc import Iterator
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QImage, QPalette
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QCompleter,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSpinBox,
    QTabWidget,
    QTextBrowser,
    QWidget,
)

from nodivra.core.models import AppConfig
from nodivra.ui import main_window, theme
from nodivra.ui.help_dialog import HelpDialog
from nodivra.ui.incomplete_dialog import IncompleteContentDialog
from nodivra.ui.settings_dialog import SettingsDialog
from nodivra.ui.sidebar import RootEditDialog

THEMES = ("dark", "light")
TEXT_CONTRAST = 4.5  # WCAG AA（通常の文字）。配色表とパレットで厳密に確かめる
# 描画した画素では、細い字（11px の日本語など）はアンチエイリアスで最も濃い画素でも
# 文字色そのものに届かず、実際のコントラストより低く測れる（CI の Linux で、4.6 以上ある
# `subtext` の見出しが 2.96 と測れた）。画素検査の目的は、OS 既定色への落ち込み
# （白地に薄い文字などで 1.0〜1.7）を見つけることなので、測定誤差を見込んだ閾値にする。
PIXEL_TEXT_CONTRAST = 2.0


def _palette_of(name: str) -> dict[str, str]:
    return theme.DARK if name == "dark" else theme.LIGHT


def _luminance(rgb: int) -> float:
    def channel(value: int) -> float:
        v = value / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel((rgb >> 16) & 255)
        + 0.7152 * channel((rgb >> 8) & 255)
        + 0.0722 * channel(rgb & 255)
    )


def _contrast(a: int, b: int) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def _hex(color: str) -> int:
    return int(color.lstrip("#"), 16)


# --------------------------------------------------- 1. 配色表のコントラスト --

# (文字色, 地色, 使われる場所)。theme.py の QSS・パレット・スニペットの <mark> で
# 実際に重なる組を列挙する。新しい組を QSS へ足したらここにも足すこと。
_TEXT_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("text", "bg", "本文（QWidget）"),
    ("text", "surface", "サイドバー・検索バー・メニュー・ツールチップ・補完ポップアップ"),
    ("text", "surface2", "入力欄・ボタン・一覧・QTextBrowser"),
    ("text", "selection", "ホバー・選択行・押下中のボタン"),
    ("subtext", "bg", "表の見出し・非選択タブ・無効状態"),
    ("subtext", "surface", "ステータスバー・無効なボタン・サイドバーの見出し"),
    ("subtext", "surface2", "無効な入力欄・無効な主ボタン・プレースホルダ"),
    ("accent_text", "accent", "主ボタン・選択中のセグメント/チップ"),
    ("accent_text", "accent_hover", "ホバー中の主ボタン"),
    ("danger_text", "danger", "ホバー中の削除ボタン"),
    ("danger", "bg", "検索エラー表示"),
    ("danger", "surface", "検索バー内のエラー表示"),
    ("accent", "bg", "リンク（パレットの Link）"),
    ("accent", "surface", "リンク（サイドバー内）"),
    ("accent", "surface2", "リンク（QTextBrowser）"),
    ("text", "mark_bg", "スニペット内の <mark>"),
)


@pytest.mark.parametrize("name", THEMES)
@pytest.mark.parametrize(("fg", "bg", "where"), _TEXT_PAIRS)
def test_theme_text_pairs_are_readable(name: str, fg: str, bg: str, where: str) -> None:
    colors = _palette_of(name)
    ratio = _contrast(_hex(colors[fg]), _hex(colors[bg]))

    assert ratio >= TEXT_CONTRAST, f"{name}: {fg} on {bg} = {ratio:.2f} ({where})"


@pytest.mark.parametrize("name", THEMES)
def test_palette_has_no_os_default_fallback_for_the_roles_qss_cannot_reach(name: str, qt_app) -> None:
    colors = _palette_of(name)
    palette = theme.build_palette(name)

    def role(r: QPalette.ColorRole) -> int:
        return palette.color(r).rgb() & 0xFFFFFF

    assert role(QPalette.ColorRole.Window) == _hex(colors["bg"])
    assert role(QPalette.ColorRole.Base) == _hex(colors["surface2"])
    assert role(QPalette.ColorRole.Link) == _hex(colors["accent"])
    # QTextBrowser の CSS は palette(...) を参照する（help_dialog.py の _STYLE）。
    text = role(QPalette.ColorRole.Text)
    assert _contrast(text, role(QPalette.ColorRole.AlternateBase)) >= TEXT_CONTRAST
    assert _contrast(text, role(QPalette.ColorRole.Base)) >= TEXT_CONTRAST
    assert _contrast(role(QPalette.ColorRole.Link), role(QPalette.ColorRole.Base)) >= TEXT_CONTRAST
    assert _contrast(role(QPalette.ColorRole.PlaceholderText), role(QPalette.ColorRole.Base)) >= TEXT_CONTRAST
    assert (
        _contrast(role(QPalette.ColorRole.ToolTipText), role(QPalette.ColorRole.ToolTipBase))
        >= TEXT_CONTRAST
    )


# ------------------------------------------------------------ 画面の用意 --


@pytest.fixture(scope="module")
def qt_app() -> Iterator[QApplication]:
    app = QApplication.instance() or QApplication([])
    yield app


class _ConfigManager:
    def __init__(self, theme_name: str) -> None:
        self.config = AppConfig()
        self.config.ui.theme = theme_name

    def load(self) -> AppConfig:
        return self.config

    def save(self, config: AppConfig) -> None:
        self.config = config


def _windows(theme_name: str, tmp_path: Path, monkeypatch) -> list[QWidget]:
    manager = _ConfigManager(theme_name)
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    window = main_window.MainWindow()
    window.resize(1280, 900)
    noop = lambda *_args: None  # noqa: E731
    return [
        window,
        SettingsDialog(AppConfig()),
        HelpDialog(),
        RootEditDialog("ラベル", "C:/data"),
        main_window.IndexDataDeleteDialog([]),
        IncompleteContentDialog({}, on_open=noop, on_reveal=noop, on_export=noop),
    ]


def _visit_pages(root: QWidget, app: QApplication) -> Iterator[QWidget]:
    """タブを全ページ巡り、各ページが見えている状態で ``root`` を返す。"""
    yield root
    for tabs in root.findChildren(QTabWidget):
        if not tabs.isVisible():
            continue
        current = tabs.currentIndex()
        for index in range(tabs.count()):
            tabs.setCurrentIndex(index)
            app.processEvents()
            page = tabs.widget(index)
            yield from _visit_pages(page, app)
        tabs.setCurrentIndex(current)
        app.processEvents()


# ------------------------------------------- 2. ウィジェットクラスの網羅 --

# QSS の型セレクタに現れないが、色を自分では持たない（透明で親の地が見える、または
# 描画が全てパレット経由になる）ことを確かめた部品。ここへ足すときは、なぜ色の
# 規則が要らないのかを書き、下の画素検査の対象にも入れること。
_EXEMPT_CLASSES: dict[str, str] = {
    "QWidget": "素のコンテナ。透明で親（QMainWindow/QDialog/QTabWidget）の地が見える",
    "QStackedWidget": "タブ・ヘルプの切り替え用コンテナ。透明",
    "QDialogButtonBox": "ボタンの入れ物。ボタン自体は QPushButton の規則を受ける",
    "QSplitterHandle": "QSplitter::handle の規則で描く",
    "QSizeGrip": "ステータスバーのリサイズつまみ。全てパレット経由で描く",
    "QTabWidget": "QTabWidget::pane／QTabBar の規則で描く",
    "QFrame": "枠だけのコンテナ。#sidebar など ID 付きの規則が当たるか、透明",
    "QLabel": "文字色は QWidget の規則、地は透明。読めるかは画素検査（下）で確かめる",
}


def _selector_types_and_ids(stylesheet: str) -> tuple[set[str], set[str]]:
    types: set[str] = set()
    ids: set[str] = set()
    for rule in re.finditer(r"([^{}]+)\{", re.sub(r"/\*.*?\*/", "", stylesheet, flags=re.S)):
        for selector in rule.group(1).split(","):
            ids.update(re.findall(r"#(\w+)", selector))
            types.update(re.findall(r"\b(Q[A-Za-z]+)\b(?![#.\[\w])", selector))
    return types, ids


def _class_chain(widget: QWidget) -> list[str]:
    names: list[str] = []
    meta = widget.metaObject()
    while meta is not None:
        names.append(meta.className())
        meta = meta.superClass()
    return names


@pytest.mark.parametrize("name", THEMES)
def test_every_widget_class_in_the_ui_has_a_theme_rule_or_a_recorded_exemption(
    name: str, qt_app, tmp_path, monkeypatch
) -> None:
    theme.apply_theme(qt_app, name)
    types, ids = _selector_types_and_ids(theme.build_stylesheet(name))
    uncovered: dict[str, str] = {}

    for root in _windows(name, tmp_path, monkeypatch):
        root.show()
        qt_app.processEvents()
        for page in _visit_pages(root, qt_app):
            for widget in [page, *page.findChildren(QWidget)]:
                if not widget.isVisible() or widget.objectName() in ids:
                    continue
                chain = _class_chain(widget)
                if any(cls in types for cls in chain if cls != "QWidget"):
                    continue
                if chain[0] in _EXEMPT_CLASSES:
                    continue
                uncovered.setdefault(chain[0], " > ".join(chain))
        root.close()

    assert not uncovered, (
        "theme.py に規則が無く、OS 既定のパレットへ落ちる可能性のある部品:\n"
        + "\n".join(f"  {cls}: {chain}" for cls, chain in uncovered.items())
    )


# ------------------------------------------------------- 3. 描画した画素 --

_TEXTUAL = (QLabel, QAbstractButton, QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTextBrowser)


def _has_text(widget: QWidget) -> bool:
    if isinstance(widget, (QLabel, QAbstractButton)):
        return bool(widget.text().strip())
    if isinstance(widget, QLineEdit):
        return bool(widget.text().strip())
    if isinstance(widget, QComboBox):
        return bool(widget.currentText().strip())
    if isinstance(widget, QSpinBox):
        return True
    if isinstance(widget, (QPlainTextEdit, QTextBrowser)):
        return bool((widget.toPlainText() or "").strip())
    return False


def _crop(top_image: QImage, top: QWidget, widget: QWidget) -> QImage:
    """`widget` のうち、実際に見えている範囲だけを切り出す。

    スクロール領域の中の部品は、`isVisible()` でも一部または全部が viewport の外に
    隠れていることがある。部品の矩形全体を切り出すと、隠れた部分に重なっている別の
    描画（隣の部品や地）を拾ってしまう。
    """
    visible = widget.visibleRegion().boundingRect()
    origin = widget.mapTo(top, visible.topLeft())
    return top_image.copy(QRect(origin, visible.size()).intersected(top_image.rect()))


def _dominant_and_farthest(image: QImage) -> tuple[int, int, int]:
    counts: collections.Counter[int] = collections.Counter()
    step = 1 if image.width() * image.height() <= 40_000 else 3
    for y in range(0, image.height(), step):
        for x in range(0, image.width(), step):
            counts[image.pixel(x, y) & 0xFFFFFF] += 1
    background = counts.most_common(1)[0][0]
    farthest = max(counts, key=lambda c: _contrast(c, background))
    return background, farthest, len(counts)


@pytest.mark.parametrize("name", THEMES)
def test_rendered_widgets_follow_the_theme_and_their_text_is_readable(
    name: str, qt_app, tmp_path, monkeypatch
) -> None:
    theme.apply_theme(qt_app, name)
    dark = name == "dark"
    problems: list[str] = []

    for root in _windows(name, tmp_path, monkeypatch):
        root.show()
        qt_app.processEvents()
        for page in _visit_pages(root, qt_app):
            top = page.window()
            top_image = top.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
            for widget in page.findChildren(QWidget):
                if not widget.isVisible() or widget.width() < 8 or widget.height() < 8:
                    continue
                if not isinstance(widget, _TEXTUAL) or not _has_text(widget):
                    continue
                if widget.visibleRegion().boundingRect().size() != widget.size():
                    # スクロール領域の端で一部が隠れた部品は、枠だけが見えて文字が見えない
                    # ことがある。全体が見えている部品だけを調べる。
                    continue
                crop = _crop(top_image, top, widget)
                background, farthest, colors = _dominant_and_farthest(crop)
                shown = widget.text() if hasattr(widget, "text") else ""
                label = f"{type(widget).__name__}#{widget.objectName()} {shown!r}"
                # 主ボタンなどアクセント色の地は明暗が逆になる。通常の地だけ明暗を見る。
                is_accent = background in (
                    _hex(theme.DARK["accent"]),
                    _hex(theme.LIGHT["accent"]),
                    _hex(theme.DARK["danger"]),
                    _hex(theme.LIGHT["danger"]),
                )
                if not is_accent and dark != (_luminance(background) < 0.2):
                    problems.append(
                        f"{type(root).__name__}: {label} の地 #{background:06x} がテーマと逆の明暗"
                    )
                if colors > 1 and _contrast(background, farthest) < PIXEL_TEXT_CONTRAST:
                    problems.append(
                        f"{type(root).__name__}: {label} の文字 #{farthest:06x} が"
                        f" 地 #{background:06x} に対し {_contrast(background, farthest):.2f}"
                    )
        root.close()

    assert not problems, "\n".join(problems)


@pytest.mark.parametrize("name", THEMES)
def test_completer_popup_is_drawn_with_theme_colors(name: str, qt_app) -> None:
    theme.apply_theme(qt_app, name)
    edit = QLineEdit()
    completer = QCompleter(["report 2024", "report 2025"])
    edit.setCompleter(completer)
    edit.resize(300, 30)
    edit.show()
    edit.setText("rep")
    completer.setCompletionPrefix("rep")
    completer.complete()
    qt_app.processEvents()

    popup = completer.popup()
    image = popup.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    background, farthest, _ = _dominant_and_farthest(image)

    assert background == _hex(_palette_of(name)["surface"])
    assert _contrast(background, farthest) >= PIXEL_TEXT_CONTRAST
    popup.hide()
    edit.close()


@pytest.mark.parametrize("name", THEMES)
def test_help_inline_code_and_links_are_readable(name: str, qt_app) -> None:
    theme.apply_theme(qt_app, name)
    dialog = HelpDialog()
    dialog.resize(900, 600)
    dialog.show()
    qt_app.processEvents()
    browser = dialog.findChild(QTextBrowser)
    palette = browser.palette()

    # <code> の地（palette(alternate-base)）と文字、リンクの色が、読める組であること。
    assert _contrast(
        palette.color(QPalette.ColorRole.Text).rgb() & 0xFFFFFF,
        palette.color(QPalette.ColorRole.AlternateBase).rgb() & 0xFFFFFF,
    ) >= TEXT_CONTRAST
    assert _contrast(
        palette.color(QPalette.ColorRole.Link).rgb() & 0xFFFFFF,
        palette.color(QPalette.ColorRole.Base).rgb() & 0xFFFFFF,
    ) >= TEXT_CONTRAST
    dialog.close()


@pytest.mark.parametrize("name", THEMES)
def test_message_and_input_dialogs_follow_the_theme(name: str, qt_app) -> None:
    theme.apply_theme(qt_app, name)
    box = QMessageBox(QMessageBox.Icon.Warning, "題", "本文です", QMessageBox.StandardButton.Ok)
    box.show()
    qt_app.processEvents()
    image = box.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    background, farthest, _ = _dominant_and_farthest(image)
    assert background == _hex(_palette_of(name)["bg"])
    assert _contrast(background, farthest) >= PIXEL_TEXT_CONTRAST
    box.close()

    dialog = QInputDialog()
    dialog.setLabelText("名前")
    dialog.setTextValue("値")
    dialog.show()
    qt_app.processEvents()
    image = dialog.grab().toImage().convertToFormat(QImage.Format.Format_RGB32)
    background, farthest, _ = _dominant_and_farthest(image)
    assert background == _hex(_palette_of(name)["bg"])
    assert _contrast(background, farthest) >= PIXEL_TEXT_CONTRAST
    dialog.close()


def test_apply_theme_applies_stylesheet_and_palette_together(qt_app) -> None:
    for name in THEMES:
        theme.apply_theme(qt_app, name)

        assert qt_app.styleSheet() == theme.build_stylesheet(name)
        assert qt_app.palette().color(QPalette.ColorRole.Window).rgb() & 0xFFFFFF == _hex(
            _palette_of(name)["bg"]
        )

