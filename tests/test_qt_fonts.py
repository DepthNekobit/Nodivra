"""offscreen の Qt が実フォントを読んでいること（Q-35）。

フォントが一つも読めないと、全字形が同じ幅の ``.notdef`` になり、文字幅・欠けを
検証する他のテストが実環境のフォントを見ないまま通ってしまう。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFontDatabase, QFontMetrics  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402


def test_offscreen_qt_loads_real_fonts() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    assert QFontDatabase.families(), (
        "Qt がフォントを一つも読み込んでいない。Windows では QT_QPA_FONTDIR "
        "（tests/conftest.py が設定する）を確認すること"
    )
    metrics = QFontMetrics(app.font())
    # 実フォントなら細い字と太い字で幅が違う。.notdef の箱なら全て同じ幅になる。
    assert metrics.horizontalAdvance("i") < metrics.horizontalAdvance("W")
