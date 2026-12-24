"""`D-53`（進捗表示の固定配置）の受け入れテスト。

進捗パネルの受け入れ条件 A1〜A3 に対応する。
- A1: 操作中のどんな通知の後でも、各行の画面上の位置が変わらない。
- A2: 進捗の要素の祖先に `QAbstractScrollArea` が無い。表示位置を動かす
  呼び出し（`ensureWidgetVisible` 等）がソースに無い。
- A3: ダーク・ライト双方で、描画した画素からテーマが正しく適用されている
  ことを確かめる（スタイルシートの文字列の有無では確かめない）。
"""

from __future__ import annotations

import inspect
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QAbstractScrollArea, QApplication

from nodivra.core.models import AppConfig, RootEntry
from nodivra.ui import main_window, theme
from nodivra.ui import progress_panel as progress_panel_module


class _ConfigManager:
    def __init__(self, config: AppConfig | None = None) -> None:
        self.config = config or AppConfig()

    def load(self) -> AppConfig:
        return self.config

    def save(self, config: AppConfig) -> None:
        self.config = config


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def _make_window(qt_app, monkeypatch, tmp_path, *, theme_name: str = "dark", n_roots: int = 2):
    config = AppConfig(roots=[RootEntry(path=f"C:/root{i}", enabled=True) for i in range(n_roots)])
    config.ui.theme = theme_name
    manager = _ConfigManager(config)
    monkeypatch.setattr(main_window, "ConfigManager", lambda: manager)
    monkeypatch.setattr(main_window, "db_path", lambda: tmp_path / "index.sqlite")
    theme.apply_theme(qt_app, theme_name)
    window = main_window.MainWindow()
    window.resize(1280, 720)
    window.show()
    qt_app.processEvents()
    return window


def _row_positions(window) -> dict[str, dict[str, tuple[int, int, int, int]]]:
    """表示中の各行の、要素ごとの画面上の位置と大きさ（S3・R4・A1）。"""
    positions: dict[str, dict[str, tuple[int, int, int, int]]] = {}
    for key, row in window.sidebar.progress_panel._rows.items():
        if not row.is_visible():
            continue
        entry: dict[str, tuple[int, int, int, int]] = {}
        widgets = {"title": row.title, "detail": row.detail, "bar": row.bar, "count": row.count}
        for name, widget in widgets.items():
            if widget is None:
                continue
            top_left = widget.mapTo(window, QPoint(0, 0))
            size = widget.size()
            entry[name] = (top_left.x(), top_left.y(), size.width(), size.height())
        positions[key] = entry
    return positions


def _assert_positions_unchanged(before, after, *, compare_x: bool = True) -> None:
    assert set(before.keys()) == set(after.keys()), (
        f"表示中の行の集合が変わった（操作中に行を出し入れしてはいけない）: "
        f"before={sorted(before)} after={sorted(after)}"
    )
    for key, elements in before.items():
        for name, (x0, y0, w0, h0) in elements.items():
            x1, y1, w1, h1 = after[key][name]
            assert y1 == y0, f"{key}.{name} の y 座標が動いた: {y0} -> {y1}"
            assert h1 == h0, f"{key}.{name} の高さが変わった: {h0} -> {h1}"
            if compare_x:
                assert x1 == x0, f"{key}.{name} の x 座標が動いた: {x0} -> {x1}"
                assert w1 == w0, f"{key}.{name} の幅が変わった: {w0} -> {w1}"


# --------------------------------------------------------------------------- A1
def test_progress_rows_do_not_move_through_a_realistic_multi_root_update(
    qt_app, monkeypatch, tmp_path
) -> None:
    """A1: 更新中に起こりうる出来事を1つずつ起こし、毎回行の位置が変わらないことを確かめる。"""
    window = _make_window(qt_app, monkeypatch, tmp_path, n_roots=2)
    try:
        window.sidebar.set_index_operation("refresh")
        qt_app.processEvents()
        baseline = _row_positions(window)
        assert baseline, "更新開始直後に進捗の行が1つも配置されていない"

        # 出来事1: 通常の順の通知（ルートA）。
        window.sidebar.show_index_progress(
            {"phase": "scan", "root": "C:/root0", "current": "C:/root0/a", "files": 3, "dirs": 1}
        )
        window.sidebar.show_index_progress(
            {"phase": "metadata", "root": "C:/root0", "files": 3, "current": ""}
        )
        window.sidebar.show_index_progress(
            {"phase": "write", "root": "C:/root0", "done": 1, "total": 3, "current": ""}
        )
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))

        # 出来事2: 複数ルートの交互通知（ルートBのscanがルートAのwrite/contentの間に割り込む）。
        window.sidebar.show_index_progress(
            {"phase": "content", "root": "C:/root0", "done": 1, "total": 3, "current": "a.txt"}
        )
        window.sidebar.show_index_progress(
            {"phase": "scan", "root": "C:/root1", "current": "C:/root1/x", "files": 1, "dirs": 0}
        )
        window.sidebar.show_index_progress(
            {"phase": "tag", "root": "C:/root0", "current": "タグを補完中... (3 件)"}
        )
        window.sidebar.show_index_progress(
            {"phase": "content", "root": "C:/root0", "done": 3, "total": 3, "current": ""}
        )
        window.sidebar.show_index_progress(
            {"phase": "scan", "root": "C:/root1", "current": "C:/root1/y", "files": 5, "dirs": 2}
        )
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))

        # 出来事3: 長いパス・複数行・total=0・done>total。
        long_path = "C:/" + "very-long-directory-name/" * 60
        window.sidebar.show_index_progress(
            {"phase": "scan", "root": "C:/root0", "current": long_path, "files": 999999, "dirs": 999999}
        )
        window.sidebar.show_index_progress(
            {"phase": "write", "root": "C:/root0", "done": 0, "total": 0, "current": ""}
        )
        window.sidebar.show_index_progress(
            {"phase": "content", "root": "C:/root0", "done": 999, "total": 3, "current": long_path}
        )
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))

        # 出来事4: 操作中に届く状態更新（索引未作成 <-> 索引済み+注記3つ、を交互に）。
        window.sidebar.show_root_status(
            {
                "C:/root0": {
                    "indexed": True,
                    "file_count": 12,
                    "content_count": 3,
                    "last_indexed_at": 1,
                    "scan_partial": True,
                    "content_available": False,
                    "content_complete": False,
                },
                "C:/root1": {
                    "indexed": True,
                    "file_count": 5,
                    "content_count": 1,
                    "last_indexed_at": 1,
                    "content_complete": False,
                },
            }
        )
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))
        window.sidebar.show_root_status({})
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))

        # 出来事5: 中止要求とその後に届く通知。
        window.sidebar.show_cancel_requested("refresh")
        qt_app.processEvents()
        _assert_positions_unchanged(baseline, _row_positions(window))
        # 中止要求後は show_index_progress が無視される契約（既存動作）なので、
        # ここでは中止要求そのものの位置不変だけを確かめる。

        # 出来事6: サイドバー幅の変更（縦だけを比べる。バーの横は動いてよい）。
        for width in (420, 270):
            window.sidebar.setFixedWidth(width)
            qt_app.processEvents()
            _assert_positions_unchanged(baseline, _row_positions(window), compare_x=False)
        window.sidebar.setMinimumWidth(270)
        window.sidebar.setMaximumWidth(16777215)
    finally:
        window.close()
        qt_app.processEvents()


def test_progress_rows_do_not_move_for_optimize_orphan_and_remove_operations(
    qt_app, monkeypatch, tmp_path
) -> None:
    """A1: 単一工程の操作（DB最適化・孤児削除・索引削除）でも同じく位置が動かない。"""
    window = _make_window(qt_app, monkeypatch, tmp_path, n_roots=1)
    try:
        cases = (
            ("optimize", window.sidebar.show_optimize_progress),
            ("orphan", window.sidebar.show_orphan_progress),
            ("remove", window.sidebar.show_remove_progress),
        )
        for operation, notify in cases:
            window.sidebar.set_index_operation(operation)
            qt_app.processEvents()
            baseline = _row_positions(window)
            assert set(baseline.keys()) == {operation}

            for done, total in ((0, 4), (1, 4), (4, 4)):
                notify(
                    {"current": f"処理中 {done}/{total}", "done": done, "total": total, "root": "C:/root0"}
                )
                qt_app.processEvents()
                _assert_positions_unchanged(baseline, _row_positions(window))

            window.sidebar.show_cancel_requested(operation)
            qt_app.processEvents()
            _assert_positions_unchanged(baseline, _row_positions(window))

            window.sidebar.set_index_operation(None)
            qt_app.processEvents()
    finally:
        window.close()
        qt_app.processEvents()


def test_tail_row_keeps_its_layout_when_the_count_column_leaves_no_room_for_the_detail(qt_app) -> None:
    """A1/S1: 件数欄が行幅の大半を占めて詳細の欄が狭くなっても（狭いサイドバー、
    全字形が 1em 幅で描かれる CI のフォント環境）、詳細の文字列が変わるたびに
    件数欄が動いたり詳細の欄が伸縮したりしない。"""
    panel = progress_panel_module.ProgressPanel()
    try:
        panel.begin_operation("refresh")
        panel.show()
        qt_app.processEvents()
        row = panel._rows["write"]
        # 詳細の欄に「待機中」すら収まらない幅にする（件数欄＋間隔＋12px）。
        panel.setFixedWidth(row.count.width() + 6 + 12)
        qt_app.processEvents()

        def positions() -> dict[str, tuple[int, int, int, int]]:
            out: dict[str, tuple[int, int, int, int]] = {}
            for name, widget in (
                ("title", row.title), ("bar", row.bar), ("detail", row.detail), ("count", row.count)
            ):
                top_left = widget.mapTo(panel, QPoint(0, 0))
                out[name] = (top_left.x(), top_left.y(), widget.width(), widget.height())
            return out

        baseline = positions()
        count_x, _y, count_w, _h = baseline["count"]
        assert count_x + count_w <= panel.width(), (
            f"件数欄が行からはみ出している: x={count_x} 幅={count_w} 行幅={panel.width()}"
        )
        for detail, done in (
            ("", 0),
            ("ファイル一覧をDBへ反映中...", 1),
            ("C:/" + "x" * 200, 2),
            (progress_panel_module._WAITING_TEXT, 3),
            ("", 3),
        ):
            panel.apply("write", detail=detail, done=done, total=3)
            qt_app.processEvents()
            assert positions() == baseline, f"detail={detail[:24]!r} で行の配置が変わった"
    finally:
        panel.hide_all()
        panel.close()
        qt_app.processEvents()


def test_progress_panel_stays_empty_for_duplicate_detection(qt_app, monkeypatch, tmp_path) -> None:
    """重複ファイルの照合には専用の行が無い（S2）。空の箱を出さない（S11）。"""
    window = _make_window(qt_app, monkeypatch, tmp_path, n_roots=1)
    try:
        window.sidebar.set_detecting_duplicates(True)
        qt_app.processEvents()

        panel = window.sidebar.progress_panel
        assert panel.isHidden()
        assert "重複ファイルの照合" not in [key for key in panel._rows if panel.is_visible_phase(key)]

        window.sidebar.set_detecting_duplicates(False)
    finally:
        window.close()
        qt_app.processEvents()


def _assert_label_not_clipped(label, what: str) -> None:
    needed = label.sizeHint().width()
    assert label.width() >= needed, (
        f"{what} が欠けている: 幅 {label.width()} < 必要 {needed} ({label.text()!r})"
    )


@pytest.mark.parametrize("sidebar_width", [None, 270])
def test_progress_titles_and_counts_are_never_clipped(qt_app, monkeypatch, tmp_path, sidebar_width) -> None:
    """S8: 工程名と件数（x/y）は、実際の表示フォントで欠けずに読める。"""
    window = _make_window(qt_app, monkeypatch, tmp_path, n_roots=1)
    try:
        if sidebar_width is not None:
            window.sidebar.setFixedWidth(sidebar_width)
        for operation in ("refresh", "optimize", "orphan", "remove"):
            window.sidebar.set_index_operation(operation)
            qt_app.processEvents()
            panel = window.sidebar.progress_panel
            for row in panel._rows.values():
                if row.is_visible():
                    _assert_label_not_clipped(row.title, f"{operation}/{row.spec.key} の工程名")
            window.sidebar.set_index_operation(None)
            qt_app.processEvents()

        window.sidebar.set_index_operation("refresh")
        qt_app.processEvents()
        row = window.sidebar.progress_panel._rows["write"]
        for done, total, shown in (
            (3, 3, "3 / 3"),
            (18551, 18551, "18,551 / 18,551"),
            (3_000_000, 3_000_000, "3,000,000 / 3,000,000"),
            (9_999_999, 9_999_999, "9,999,999 / 9,999,999"),
            (12_345_678, 15_000_000, "12.3M / 15.0M"),
        ):
            window.sidebar.show_index_progress(
                {"phase": "write", "root": "C:/root0", "done": done, "total": total, "current": ""}
            )
            qt_app.processEvents()
            assert row.count.text() == shown
            assert row.count.toolTip() == f"{done:,} / {total:,}"
            _assert_label_not_clipped(row.count, "DB反映の件数")
        window.sidebar.set_index_operation(None)
    finally:
        window.close()
        qt_app.processEvents()


# --------------------------------------------------------------------------- A2
def test_no_scroll_area_between_the_progress_rows_and_the_main_window(qt_app, monkeypatch, tmp_path) -> None:
    window = _make_window(qt_app, monkeypatch, tmp_path, n_roots=1)
    try:
        window.sidebar.set_index_operation("refresh")
        qt_app.processEvents()

        for row in window.sidebar.progress_panel._rows.values():
            if not row.is_visible():
                continue
            ancestor = row.container.parentWidget()
            while ancestor is not None:
                assert not isinstance(ancestor, QAbstractScrollArea), (
                    f"{row.spec.key} の祖先に QAbstractScrollArea がある: {ancestor}"
                )
                if ancestor is window:
                    break
                ancestor = ancestor.parentWidget()

        window.sidebar.set_index_operation(None)
    finally:
        window.close()
        qt_app.processEvents()


def test_progress_panel_source_has_no_programmatic_scrolling() -> None:
    """A2: `QScrollArea` を使わず、表示位置を動かす呼び出しがソースに無い。

    説明文の中で `QScrollArea` という語そのものに触れることはあるため
    （「使わない」と書くため）、docstring・コメントは除いてコードだけを見る。
    """
    assert not hasattr(progress_panel_module, "QScrollArea"), (
        "QScrollArea が progress_panel.py にインポートされている"
    )
    code_lines = [
        line
        for line in inspect.getsource(progress_panel_module).splitlines()
        if not line.strip().startswith("#")
    ]
    code_only = "\n".join(code_lines)
    for forbidden in ("ensureWidgetVisible", "verticalScrollBar", "horizontalScrollBar"):
        assert forbidden not in code_only, f"{forbidden!r} が progress_panel.py に残っている"


# --------------------------------------------------------------------------- A3
def _contrast_ratio(fg: QColor, bg: QColor) -> float:
    def channel(c: float) -> float:
        c /= 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    def luminance(color: QColor) -> float:
        r, g, b = channel(color.red()), channel(color.green()), channel(color.blue())
        return 0.2126 * r + 0.7152 * g + 0.0722 * b

    l1, l2 = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def _grab_progress_row_within_sidebar(window, phase: str):
    """行だけを単独で `grab()` すると、透明な子ウィジェットの合成が
    オフスクリーンQPAでは正しく行われず黒に落ちることがある（既知の制約）。
    実際に背景を明示指定している `sidebar`（`QFrame#sidebar { background }`）
    ごと撮り、その中から行の矩形を切り出すことで、本当に画面に出る色を見る。
    """
    row = window.sidebar.progress_panel._rows[phase]
    sidebar_pixmap = window.sidebar.grab()
    top_left = row.container.mapTo(window.sidebar, QPoint(0, 0))
    rect_size = row.container.size()
    return sidebar_pixmap.copy(top_left.x(), top_left.y(), rect_size.width(), rect_size.height())


@pytest.mark.parametrize("theme_name", ["dark", "light"])
def test_progress_panel_renders_with_the_active_theme_not_the_os_default(
    qt_app, monkeypatch, tmp_path, theme_name: str
) -> None:
    """A3: 描画した画素で、進捗領域がテーマの色で描かれていることを確かめる。"""
    palette = theme.DARK if theme_name == "dark" else theme.LIGHT
    window = _make_window(qt_app, monkeypatch, tmp_path, theme_name=theme_name, n_roots=1)
    try:
        window.sidebar.set_index_operation("refresh")
        window.sidebar.show_index_progress(
            {"phase": "scan", "root": "C:/root0", "current": "C:/root0/a", "files": 3, "dirs": 1}
        )
        window.sidebar.show_index_progress(
            {"phase": "write", "root": "C:/root0", "done": 2, "total": 5, "current": "b.txt"}
        )
        qt_app.processEvents()

        image = _grab_progress_row_within_sidebar(window, "scan").toImage()
        assert image.width() > 0 and image.height() > 0

        # 中で最も多い色（背景）を数える。
        counts: dict[str, int] = {}
        for y in range(image.height()):
            for x in range(image.width()):
                key = image.pixelColor(x, y).name()
                counts[key] = counts.get(key, 0) + 1
        background_hex = max(counts, key=counts.get)
        background = QColor(background_hex)

        theme_colors = {palette["bg"], palette["surface"], palette["surface2"]}
        assert background_hex in theme_colors, (
            f"進捗領域の背景 {background_hex} がテーマの色 {theme_colors} のどれとも一致しない"
            "（OS既定の配色に落ちている可能性）"
        )

        title_color = QColor(palette["text"])
        assert _contrast_ratio(title_color, background) >= 4.5

        detail_color = QColor(palette["subtext"])
        assert _contrast_ratio(detail_color, background) >= 4.5

        chunk_color = QColor(palette["accent"])
        bar_bg = QColor(palette["surface2"])
        assert _contrast_ratio(chunk_color, bar_bg) >= 3.0
    finally:
        window.close()
        qt_app.processEvents()
