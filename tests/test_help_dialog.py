"""ヘルプ本文（W9b）の構造とサイドメニュー連動を検証する。"""

from __future__ import annotations

import os
import re

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from nodivra.ui.help_dialog import _CHAPTERS, HelpDialog, _full_html


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_every_chapter_anchor_matches_its_own_html() -> None:
    """章のアンカー名と本文中の `<a name=...>` がずれていないこと。"""
    for anchor, _title, html in _CHAPTERS:
        assert f'<a name="{anchor}"></a>' in html


def test_chapter_anchors_are_unique() -> None:
    anchors = [anchor for anchor, _title, _html in _CHAPTERS]
    assert len(anchors) == len(set(anchors))


def test_internal_cross_reference_links_point_to_real_anchors() -> None:
    """本文中の `href="#anchor"` が、実在する章アンカーだけを指すこと。"""
    html = _full_html()
    anchors = {anchor for anchor, _title, _html in _CHAPTERS}
    referenced = set(re.findall(r'href="#([^"]+)"', html))
    assert referenced
    assert referenced <= anchors


def test_required_w9b_topics_are_covered() -> None:
    """W9計画の最低限の章立て（拡張子対応可否/未完了3分類/性能プロファイル/ログ）が揃っていること。"""
    html = _full_html()
    for expected in (
        "拡張子",
        "対応",
        "FAILED",
        "TRUNCATED",
        "SKIPPED",
        "性能プロファイル",
        "%APPDATA%\\Nodivra\\log",
        "_internal\\log",
    ):
        assert expected in html


def test_toc_row_count_matches_chapter_count(qt_app) -> None:
    dialog = HelpDialog()
    try:
        assert dialog._toc.count() == len(_CHAPTERS)
    finally:
        dialog.close()


def test_jumping_through_every_chapter_does_not_raise(qt_app) -> None:
    dialog = HelpDialog()
    try:
        for row in range(dialog._toc.count()):
            dialog._toc.setCurrentRow(row)
    finally:
        dialog.close()
