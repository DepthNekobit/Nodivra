from __future__ import annotations

from nodivra.ui.theme import DARK, build_stylesheet


def test_dark_theme_styles_plain_text_editors_with_dark_surface_and_text() -> None:
    stylesheet = build_stylesheet("dark")

    assert "QPlainTextEdit, QTextEdit" in stylesheet
    assert f"background: {DARK['surface2']};" in stylesheet
    assert f"color: {DARK['text']};" in stylesheet
    assert "QPlainTextEdit:focus, QTextEdit:focus" in stylesheet


def test_tab_scroll_buttons_have_a_visible_hit_area() -> None:
    stylesheet = build_stylesheet("dark")

    assert "QTabBar QToolButton" in stylesheet
    assert "min-width: 28px;" in stylesheet
    assert "min-height: 28px;" in stylesheet
