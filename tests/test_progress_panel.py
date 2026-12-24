"""段階別の進捗表示パネル（`ProgressPanel`、W1）を検証する。"""

import logging

import pytest
from PySide6.QtWidgets import QApplication

from nodivra.ui.progress_panel import PHASES, ProgressPanel


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_each_phase_keeps_its_own_status_without_overwriting_another_phase(qt_app) -> None:
    panel = ProgressPanel()

    panel.apply("scan", detail="走査中...")
    panel.apply("write", detail="DBへ反映中: 5 / 12", done=5, total=12)

    assert panel.detail_text("scan") == "走査中..."
    assert panel.detail_text("write") == "DBへ反映中: 5 / 12"
    # 別の phase を更新しても、先に更新した phase の表示は残る
    # （旧実装は 1 個のラベルを共有していたため、ここが上書きされていた）。
    assert panel.detail_text("scan") == "走査中..."
    assert panel.is_visible_phase("scan")
    assert panel.is_visible_phase("write")
    # まだ触れていない phase は表示されない。
    assert not panel.is_visible_phase("optimize")


def test_determinate_phase_sets_range_and_value(qt_app) -> None:
    panel = ProgressPanel()

    panel.apply("write", detail="", done=5, total=12)

    bar = panel.bar("write")
    assert (bar.minimum(), bar.maximum()) == (0, 12)
    assert bar.value() == 5


def test_determinate_phase_with_zero_total_shows_complete_not_unknown(qt_app) -> None:
    """`total == 0` は「対象なし」であり、無限バーの「不明」ではない。"""
    panel = ProgressPanel()

    panel.apply("write", detail="", done=0, total=0)

    bar = panel.bar("write")
    assert (bar.minimum(), bar.maximum()) == (0, 1)
    assert bar.value() == 1


@pytest.mark.parametrize("phase", ["scan"])
def test_unbounded_phase_has_no_progress_bar(qt_app, phase: str) -> None:
    panel = ProgressPanel()

    panel.apply(phase, detail="処理中...", done=999, total=999)

    assert panel.bar(phase) is None


def test_progress_panel_reserves_a_fixed_height_for_an_active_operation(qt_app) -> None:
    panel = ProgressPanel()

    panel.begin_operation()
    initial_height = panel.height()
    panel.apply("scan", detail="C:/" + "very-long-directory/" * 40)
    panel.apply("content", detail="C:/" + "very-long-file-name.txt" * 40, done=1, total=2)

    assert initial_height == panel.height()


def test_progress_panel_has_no_scroll_area(qt_app) -> None:
    """`D-53`（`D-43`を置き換え）: 進捗は縦スクロールする窓の中に入れない。

    以前はここで「新しい工程が出るたびに最下部へ自動スクロールする」ことを
    検証していたが、それ自体が利用者の指摘した欠陥（行が細かく上下する）
    そのものだったため、禁止された動作ではなく正しい要求へ差し替える。
    """
    from PySide6.QtWidgets import QAbstractScrollArea

    panel = ProgressPanel()

    assert not isinstance(panel, QAbstractScrollArea)
    assert not panel.findChildren(QAbstractScrollArea)


def test_earlier_rows_do_not_move_when_a_later_phase_first_appears(qt_app) -> None:
    """`D-53`: 行の画面上の位置は、後から別の工程が現れても動かない。"""
    panel = ProgressPanel()
    panel.resize(240, 400)
    panel.show()

    panel.apply("scan", detail="phase 0")
    qt_app.processEvents()
    scan_y_before = panel._rows["scan"].container.y()

    for index, phase in enumerate(PHASES):
        panel.apply(phase.key, detail=f"phase {index}", done=index, total=len(PHASES))
    qt_app.processEvents()

    assert panel._rows["scan"].container.y() == scan_y_before


def test_unknown_phase_logs_a_warning_and_leaves_display_untouched(qt_app, caplog) -> None:
    panel = ProgressPanel()
    panel.apply("scan", detail="走査中...")

    with caplog.at_level(logging.WARNING):
        result = panel.apply("no_such_phase", detail="???", done=1, total=2)

    assert result is False
    assert any("no_such_phase" in record.message for record in caplog.records)
    # 既存の表示は壊れていない。
    assert panel.detail_text("scan") == "走査中..."


def test_hide_all_resets_every_row(qt_app) -> None:
    panel = ProgressPanel()
    panel.apply("scan", detail="走査中...")
    panel.apply("write", detail="反映中", done=1, total=2)

    panel.hide_all()

    for spec in PHASES:
        assert not panel.is_visible_phase(spec.key)
        assert panel.detail_text(spec.key) == ""
    assert panel.isHidden()


def test_optimize_progress_increases_monotonically_to_completion(qt_app) -> None:
    """W1 の受け入れ条件: optimize の進捗が 0/4 -> 4/4 まで単調増加する。"""
    panel = ProgressPanel()
    steps = ("統合中", "統計更新中", "VACUUM中", "ログ切詰め中")

    for index, step in enumerate(steps):
        panel.apply("optimize", detail=step, done=index, total=len(steps))
        bar = panel.bar("optimize")
        assert bar.value() == index
        assert bar.maximum() == len(steps)

    panel.apply("optimize", detail="完了しました", done=len(steps), total=len(steps))
    assert panel.bar("optimize").value() == len(steps)


def test_all_phase_keys_are_unique() -> None:
    keys = [spec.key for spec in PHASES]
    assert len(keys) == len(set(keys))


def test_begin_operation_with_a_kind_places_all_its_rows_before_any_notification(qt_app) -> None:
    """`D-53` / S2: 操作の種類を渡すと、その全工程が開始時点で配置される。

    まだ何も通知が届いていない工程は「待機中」を表示する（apply() を待って
    初めて現れる、という以前の挙動には戻らない）。
    """
    panel = ProgressPanel()

    panel.begin_operation("refresh")

    for key in ("scan", "metadata", "write", "content", "tag"):
        assert panel.is_visible_phase(key)
        assert panel.detail_text(key) == "待機中"
    assert not panel.is_visible_phase("optimize")
    assert not panel.is_visible_phase("orphan")
    assert not panel.is_visible_phase("remove")

    panel.apply("scan", detail="走査中...")
    assert panel.detail_text("scan") == "走査中..."
    # 触れていない工程はまだ「待機中」のまま。
    assert panel.detail_text("metadata") == "待機中"


def test_begin_operation_refresh_omits_the_content_row_when_content_indexing_is_off(qt_app) -> None:
    panel = ProgressPanel()

    panel.begin_operation("refresh", content_enabled=False)

    assert panel.is_visible_phase("scan")
    assert not panel.is_visible_phase("content")


def test_begin_operation_for_a_single_phase_kind_shows_only_that_row(qt_app) -> None:
    panel = ProgressPanel()

    panel.begin_operation("optimize")

    assert panel.is_visible_phase("optimize")
    for key in ("scan", "metadata", "write", "content", "tag", "orphan", "remove"):
        assert not panel.is_visible_phase(key)


def test_begin_operation_for_a_kind_with_no_phase_rows_stays_hidden(qt_app) -> None:
    """重複ファイルの照合には専用の行が無い（案内文だけで示す）。空の箱を見せない。"""
    panel = ProgressPanel()

    panel.begin_operation("duplicate")

    assert panel.isHidden()


def test_rows_placed_by_begin_operation_do_not_move_once_notifications_arrive(qt_app) -> None:
    """`D-53` の核心: 交互の通知が届いても、開始時に配置した行は動かない。"""
    panel = ProgressPanel()
    panel.resize(240, 400)
    panel.show()
    panel.begin_operation("refresh")
    qt_app.processEvents()
    positions_before = {key: row.container.y() for key, row in panel._rows.items() if row.is_visible()}

    # ルートを跨いだ交互通知（content -> scan -> tag -> write -> scan）。
    panel.apply("content", detail="内容を索引中: 1 / 2", done=1, total=2)
    panel.apply("scan", detail="走査中: 999 件")
    panel.apply("tag", detail="タグを補完中")
    panel.apply("write", detail="DBへ反映中: 3 / 9", done=3, total=9)
    panel.apply("scan", detail="走査中: 1,000 件 / 長いパス" * 20)
    qt_app.processEvents()

    positions_after = {key: row.container.y() for key, row in panel._rows.items() if row.is_visible()}
    assert positions_after == positions_before


@pytest.mark.parametrize("phase", ["metadata", "tag"])
def test_metadata_and_tag_phases_show_a_bar_and_count(qt_app, phase: str) -> None:
    """Q-25: 差分確認とタグ補完も x / y と進捗バーで示す。"""
    panel = ProgressPanel()

    panel.apply(phase, detail="処理中...", done=3, total=8)

    bar = panel.bar(phase)
    assert bar is not None
    assert (bar.value(), bar.maximum()) == (3, 8)
    assert panel._rows[phase].count.text() == "3 / 8"
