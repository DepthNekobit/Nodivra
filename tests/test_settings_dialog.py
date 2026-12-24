"""設定ダイアログのプリセット判定（`Q-20`/`W11`）を検証する。"""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from nodivra.core.models import AppConfig  # noqa: E402
from nodivra.core.performance import PROFILES  # noqa: E402
from nodivra.ui.settings_dialog import SettingsDialog  # noqa: E402


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def test_opening_a_named_profile_and_applying_untouched_keeps_it(qt_app) -> None:
    """数値を一切いじらず Apply しても、選んでいたプリセット名のまま残る。"""
    config = AppConfig()
    config.index.performance_mode = "large"
    dialog = SettingsDialog(config)

    dialog.apply()

    assert config.index.performance_mode == "large"
    dialog.close()
    qt_app.processEvents()


def test_untouched_apply_survives_a_future_profile_retune(qt_app, monkeypatch) -> None:
    """将来プリセットの数値を調整しても、何もいじっていなければ custom に落ちない。

    v3.0.3 の Q-20 は、まさにこの状況（3.0.2 で large の数値を絞った直後）で
    再現した。数値の再照合をやめたことで、次にまた別のプリセットを
    調整しても同じ理由で再発しないことを固定する。
    """
    from nodivra.core.performance import PerformanceProfile

    config = AppConfig()
    config.index.performance_mode = "large"
    # ダイアログを開いた後に large の数値が変わった状況を模す
    # （= 保存済みの数値と現在の PROFILES["large"] がズレている）。
    retuned = PerformanceProfile("large", "大規模 / 高性能PC", 8, 4, 4, 16, 10_000)
    monkeypatch.setitem(PROFILES, "large", retuned)

    dialog = SettingsDialog(config)
    dialog.apply()

    assert config.index.performance_mode == "large"
    dialog.close()
    qt_app.processEvents()


def test_editing_a_spinbox_switches_to_custom_immediately(qt_app) -> None:
    """Apply を押す前、その場でコンボがカスタムへ切り替わる。"""
    config = AppConfig()
    config.index.performance_mode = "medium"
    dialog = SettingsDialog(config)

    dialog.scan_workers_spin.setValue(dialog.scan_workers_spin.value() + 1)

    assert dialog.profile_combo.currentData() is None
    dialog.close()
    qt_app.processEvents()


def test_edited_spinbox_persists_as_custom_after_apply(qt_app) -> None:
    config = AppConfig()
    config.index.performance_mode = "medium"
    dialog = SettingsDialog(config)

    dialog.scan_workers_spin.setValue(dialog.scan_workers_spin.value() + 1)
    dialog.apply()

    assert config.index.performance_mode == "custom"
    dialog.close()
    qt_app.processEvents()


def test_selecting_a_preset_from_the_combo_does_not_trigger_custom(qt_app) -> None:
    """`_on_profile_changed` によるプログラム的な setValue を編集と誤認しない。"""
    config = AppConfig()
    config.index.performance_mode = "small"
    dialog = SettingsDialog(config)

    large_index = dialog.profile_combo.findData("large")
    dialog.profile_combo.setCurrentIndex(large_index)

    assert dialog.profile_combo.currentData() == "large"
    dialog.apply()
    assert config.index.performance_mode == "large"
    assert config.index.scan_workers == PROFILES["large"].scan_workers
    dialog.close()
    qt_app.processEvents()


def test_auto_mode_roundtrips_without_becoming_custom(qt_app) -> None:
    config = AppConfig()
    config.index.performance_mode = "auto"
    dialog = SettingsDialog(config)

    assert dialog.profile_combo.currentData() == "auto"
    dialog.apply()

    assert config.index.performance_mode == "auto"
    dialog.close()
    qt_app.processEvents()


def test_apply_normalizes_displayed_values_to_the_profile_canonical_values(qt_app) -> None:
    """表示中の数値が保険として正準値へ揃うことを確認する（ズレの取りこぼし防止）。"""
    config = AppConfig()
    config.index.performance_mode = "large"
    dialog = SettingsDialog(config)

    dialog.apply()

    assert config.index.scan_workers == PROFILES["large"].scan_workers
    assert config.index.extraction_workers == PROFILES["large"].extraction_workers
    assert config.search.live_workers == PROFILES["large"].live_workers
    assert config.index.max_file_mb == PROFILES["large"].max_file_mb
    assert config.search.max_results == PROFILES["large"].max_results
    dialog.close()
    qt_app.processEvents()


def _stale_large_config() -> AppConfig:
    """3.0.1 の `large`（走査32・抽出8・ライブ16・32MB・2万件）のまま `custom` に落ちた設定（Q-20）。"""
    config = AppConfig()
    config.index.performance_mode = "custom"
    config.index.scan_workers = 32
    config.index.extraction_workers = 8
    config.search.live_workers = 16
    config.index.max_file_mb = 32
    config.search.max_results = 20_000
    return config


def test_stale_large_values_show_an_update_hint(qt_app) -> None:
    dialog = SettingsDialog(_stale_large_config())

    assert not dialog.stale_large_hint.isHidden()
    assert not dialog.stale_large_button.isHidden()
    dialog.close()


def test_update_button_switches_to_the_current_large_preset(qt_app) -> None:
    config = _stale_large_config()
    dialog = SettingsDialog(config)

    dialog.stale_large_button.click()
    dialog.apply()

    large = PROFILES["large"]
    assert config.index.performance_mode == "large"
    assert (config.index.scan_workers, config.search.live_workers) == (
        large.scan_workers,
        large.live_workers,
    )
    assert dialog.stale_large_hint.isHidden()
    dialog.close()


def test_stale_values_are_kept_unless_the_user_presses_update(qt_app) -> None:
    """`D-31`: 利用者が押さない限り `custom` の数値は書き換えない。"""
    config = _stale_large_config()
    dialog = SettingsDialog(config)

    dialog.apply()

    assert config.index.performance_mode == "custom"
    assert (config.index.scan_workers, config.search.live_workers) == (32, 16)
    dialog.close()


@pytest.mark.parametrize(
    "change",
    [
        lambda c: setattr(c.index, "scan_workers", 31),
        lambda c: setattr(c.index, "extraction_workers", 4),
        lambda c: setattr(c.search, "live_workers", 15),
        lambda c: setattr(c.index, "max_file_mb", 64),
        lambda c: setattr(c.search, "max_results", 19_999),
        lambda c: setattr(c.index, "performance_mode", "large"),
    ],
)
def test_no_hint_unless_the_values_match_the_old_large_exactly(qt_app, change) -> None:
    config = _stale_large_config()
    change(config)
    dialog = SettingsDialog(config)

    assert dialog.stale_large_hint.isHidden()
    dialog.close()


def test_hint_disappears_once_the_user_edits_a_value(qt_app) -> None:
    dialog = SettingsDialog(_stale_large_config())

    dialog.scan_workers_spin.setValue(24)

    assert dialog.stale_large_hint.isHidden()
    dialog.close()
