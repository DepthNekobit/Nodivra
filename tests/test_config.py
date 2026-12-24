"""設定の保存・読み込み（特にフォルダの表示名）を検証する。"""

import json
import os

import pytest

from nodivra.core.config import (
    _PRE_SQL_DEFAULT_CONTENT_EXTENSIONS,
    CONFIG_VERSION,
    ConfigManager,
    UnsupportedConfigVersionError,
)
from nodivra.core.models import (
    AppConfig,
    RootEntry,
)
from nodivra.core.performance import PROFILES, matching_profile


def test_default_content_extensions_include_sql() -> None:
    assert "sql" in AppConfig().index.content_extensions


def test_fts_optimize_after_update_defaults_off_and_roundtrips(tmp_path) -> None:
    path = tmp_path / "config.json"
    config = AppConfig()

    assert config.index.optimize_fts_after_update is False
    config.index.optimize_fts_after_update = True
    ConfigManager(path).save(config)

    assert ConfigManager(path).load().index.optimize_fts_after_update is True


def test_legacy_default_content_extensions_gain_sql(tmp_path) -> None:
    """sql 追加(v2)当時の既定値そのままの設定だけが sql を得る。

    「現在の既定値から sql を除いたもの」で代用すると、その後の拡張子追加
    （W7 の COBOL/C/C++ 等）でこのテストの前提自体がずれてしまう。
    実際に判定に使う定数（当時の既定値）を直接使う。
    """
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"index": {"content_extensions": _PRE_SQL_DEFAULT_CONTENT_EXTENSIONS}}),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.index.content_extensions == [*_PRE_SQL_DEFAULT_CONTENT_EXTENSIONS, "sql"]


def test_current_custom_content_extensions_can_exclude_sql(tmp_path) -> None:
    path = tmp_path / "config.json"
    custom_extensions = [
        extension for extension in AppConfig().index.content_extensions if extension != "sql"
    ]
    path.write_text(
        json.dumps(
            {
                "config_version": CONFIG_VERSION,
                "index": {"content_extensions": custom_extensions},
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.index.content_extensions == custom_extensions


def test_future_config_is_not_silently_overwritten(tmp_path) -> None:
    path = tmp_path / "config.json"
    future = {
        "config_version": CONFIG_VERSION + 1,
        "future_option": {"preserve": True},
        "roots": [{"path": "/future", "enabled": True}],
    }
    path.write_text(json.dumps(future), encoding="utf-8")
    manager = ConfigManager(path)

    assert manager.load() == AppConfig()
    assert manager.load_warning is not None
    with pytest.raises(UnsupportedConfigVersionError):
        manager.save(AppConfig())
    assert json.loads(path.read_text(encoding="utf-8")) == future


def test_root_display_name_prefers_label() -> None:
    assert RootEntry(path="/a/b/c").display_name() == "/a/b/c"
    assert RootEntry(path="/a/b/c", label="プロジェクト").display_name() == "プロジェクト"


def test_config_roundtrip_preserves_label(tmp_path) -> None:
    path = tmp_path / "config.json"
    cfg = AppConfig(
        roots=[
            RootEntry(path="/data/one", enabled=True, label="共有ドライブ"),
            RootEntry(path="/data/two", enabled=False),
        ]
    )
    manager = ConfigManager(path)
    manager.save(cfg)

    assert json.loads(path.read_text(encoding="utf-8"))["config_version"] == CONFIG_VERSION

    loaded = ConfigManager(path).load()
    assert [(r.path, r.enabled, r.label) for r in loaded.roots] == [
        ("/data/one", True, "共有ドライブ"),
        ("/data/two", False, ""),
    ]


def test_config_without_label_defaults_to_empty(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text('{"roots": [{"path": "/x", "enabled": true}]}', encoding="utf-8")
    loaded = ConfigManager(path).load()
    assert loaded.roots[0].label == ""
    assert loaded.roots[0].display_name() == "/x"


def test_legacy_duplicate_roots_are_deduplicated_with_first_entry_preserved(
    tmp_path,
) -> None:
    path = tmp_path / "config.json"
    canonical = os.path.normpath(str(tmp_path / "legacy-root"))
    first_spelling = os.path.join(canonical, ".")
    path.write_text(
        json.dumps(
            {
                "roots": [
                    {
                        "path": first_spelling,
                        "enabled": False,
                        "label": "先に登録した表示名",
                    },
                    {
                        "path": canonical,
                        "enabled": True,
                        "label": "後から重複した表示名",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert [(root.path, root.enabled, root.label) for root in loaded.roots] == [
        (first_spelling, False, "先に登録した表示名")
    ]


def test_invalid_config_shapes_fall_back_safely(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text('["not an object"]', encoding="utf-8")
    manager = ConfigManager(path)
    assert manager.load() == AppConfig()
    assert manager.load_warning is not None
    with pytest.raises(UnsupportedConfigVersionError):
        manager.save(AppConfig())

    path.write_text(
        """{
          "roots": null,
          "search": [],
          "index": "invalid",
          "ui": null,
          "search_history": {"unexpected": "object"}
        }""",
        encoding="utf-8",
    )
    loaded = ConfigManager(path).load()
    assert loaded == AppConfig()


def test_invalid_config_field_types_fall_back_individually(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        """{
          "search": {"max_results": "many", "include_hidden": 1},
          "index": {"max_file_mb": "8", "content_extensions": "txt"},
          "ui": {"ui_scale_percent": null, "theme": 123}
        }""",
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.search.max_results == AppConfig().search.max_results
    assert loaded.search.include_hidden == AppConfig().search.include_hidden
    assert loaded.index.max_file_mb == AppConfig().index.max_file_mb
    assert loaded.index.content_extensions == AppConfig().index.content_extensions
    assert loaded.ui.ui_scale_percent == AppConfig().ui.ui_scale_percent
    assert loaded.ui.theme == AppConfig().ui.theme


def test_out_of_range_worker_and_size_settings_fall_back_safely(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        """{
          "search": {"max_results": 1000000000, "live_workers": 1000000000},
          "index": {
            "max_file_mb": 1000000000,
            "content_extensions": ["sql"],
            "extraction_workers": 1000000000,
            "scan_workers": 1000000000,
            "auto_refresh_on_launch": true
          }
        }""",
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.search.max_results == AppConfig().search.max_results
    assert loaded.search.live_workers == AppConfig().search.live_workers
    assert loaded.index.max_file_mb == AppConfig().index.max_file_mb
    assert loaded.index.extraction_workers == AppConfig().index.extraction_workers
    assert loaded.index.scan_workers == AppConfig().index.scan_workers
    assert loaded.index.auto_refresh_on_launch is True


def test_window_size_and_root_order_survive_a_save_load_cycle(tmp_path) -> None:
    path = tmp_path / "config.json"
    config = AppConfig(roots=[RootEntry(path=f"C:/root{i}") for i in range(3)])
    config.roots.reverse()  # 利用者が並べ替えた状態
    config.ui.window_width = 1440
    config.ui.window_height = 1080

    ConfigManager(path).save(config)
    loaded = ConfigManager(path).load()

    assert [entry.path for entry in loaded.roots] == ["C:/root2", "C:/root1", "C:/root0"]
    assert (loaded.ui.window_width, loaded.ui.window_height) == (1440, 1080)


def test_unusable_stored_window_size_falls_back_to_the_default(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps({"ui": {"window_width": 1, "window_height": "wide"}}), encoding="utf-8"
    )
    defaults = AppConfig().ui

    loaded = ConfigManager(path).load()

    assert loaded.ui.window_width == defaults.window_width
    assert loaded.ui.window_height == defaults.window_height


def test_legacy_saved_search_and_favorite_data_is_dropped_without_error(tmp_path) -> None:
    """`W10`: 保存検索・お気に入り機能の削除後、旧設定ファイルに残っていた
    `saved_searches`/`favorites` は移行も保持もせず、単に無視されること。
    """
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "saved_searches": [{"name": "議事録", "query": "議事録 AND 決定"}],
                "favorites": [{"path": "C:/docs", "is_dir": True}],
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert not hasattr(loaded, "saved_searches")
    assert not hasattr(loaded, "favorites")

    ConfigManager(path).save(loaded)
    resaved = json.loads(path.read_text(encoding="utf-8"))
    assert "saved_searches" not in resaved
    assert "favorites" not in resaved


def test_non_utf8_config_falls_back_to_defaults(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_bytes(b"{}" + bytes([0xFF]))

    assert ConfigManager(path).load() == AppConfig()


def test_invalid_root_fields_do_not_enable_or_coerce_a_root(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "roots": [
                    {"path": "C:/disabled", "enabled": "false", "label": 123},
                    {"path": {"not": "a path"}, "enabled": True},
                ]
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert [(root.path, root.enabled, root.label) for root in loaded.roots] == [
        ("C:/disabled", False, ""),
    ]


def test_invalid_config_choices_fall_back_to_defaults(tmp_path) -> None:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "search": {"default_name_target": "BROKEN", "name_backend": "BROKEN"},
                "ui": {"theme": "sepia"},
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()
    defaults = AppConfig()

    assert loaded.search.default_name_target == defaults.search.default_name_target
    assert loaded.search.name_backend == defaults.search.name_backend
    assert loaded.ui.theme == defaults.ui.theme


def _write_config(tmp_path, payload: dict):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return ConfigManager(path)


def _large_payload(**index_overrides):
    """3.0.2 以前の `large` プリセット（32/8/16）をそのまま保存した設定。"""
    index = {
        "performance_mode": "large",
        "scan_workers": 32,
        "extraction_workers": 8,
        "max_file_mb": 32,
    }
    index.update(index_overrides)
    return {
        "config_version": CONFIG_VERSION,
        "index": index,
        "search": {"live_workers": 16, "max_results": 20_000},
    }


def test_stored_preset_is_reapplied_from_the_current_profile(tmp_path) -> None:
    """プリセット名が保存されていれば、保存済みの数値ではなく現在の中身を使う。

    `REV-39` の絞り込みが、既に large を選んでいた利用者にも届く。
    """
    store = _write_config(tmp_path, _large_payload())

    cfg = store.load()

    assert cfg.index.scan_workers == PROFILES["large"].scan_workers == 16
    assert cfg.search.live_workers == PROFILES["large"].live_workers == 8
    assert matching_profile(cfg) == "large"
    assert cfg.index.performance_mode == "large"


def test_custom_mode_values_are_never_rewritten(tmp_path) -> None:
    """`custom` は利用者が直接指定した状態。旧プリセットと一致していても触れない。"""
    store = _write_config(tmp_path, _large_payload(performance_mode="custom"))

    cfg = store.load()

    assert cfg.index.scan_workers == 32
    assert cfg.search.live_workers == 16
    assert cfg.index.performance_mode == "custom"


def test_reapplying_a_preset_needs_no_config_version_bump(tmp_path) -> None:
    """プリセット追随に設定移行は不要（= 旧ビルドを締め出さない）。"""
    store = _write_config(tmp_path, _large_payload())

    cfg = store.load()

    assert cfg.index.scan_workers == 16
    assert CONFIG_VERSION == 2


def test_auto_mode_is_left_to_the_launch_time_detection(tmp_path) -> None:
    """`auto` は起動時検出が担当するので、読み込み時には触れない。"""
    payload = _large_payload(performance_mode="auto")
    store = _write_config(tmp_path, payload)

    cfg = store.load()

    assert cfg.index.performance_mode == "auto"
    assert cfg.index.scan_workers == 32


def test_default_content_extensions_gain_w7_additions(tmp_path) -> None:
    """W7 で追加した拡張子(COBOL/C/C++/C#/Java 等)を、既定値のままの設定に届ける。"""
    from nodivra.core.config import _PRE_W7_DEFAULT_CONTENT_EXTENSIONS, _W7_NEW_CONTENT_EXTENSIONS

    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "config_version": CONFIG_VERSION,
                "index": {"content_extensions": _PRE_W7_DEFAULT_CONTENT_EXTENSIONS},
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.index.content_extensions == [
        *_PRE_W7_DEFAULT_CONTENT_EXTENSIONS,
        *_W7_NEW_CONTENT_EXTENSIONS,
    ]
    assert "cob" in loaded.index.content_extensions
    assert "java" in loaded.index.content_extensions


def test_custom_content_extensions_are_not_touched_by_w7_migration(tmp_path) -> None:
    """項目を増減したカスタム設定は、W7 の拡張子追加でも変更されない。"""
    path = tmp_path / "config.json"
    custom_extensions = ["txt", "py"]
    path.write_text(
        json.dumps(
            {
                "config_version": CONFIG_VERSION,
                "index": {"content_extensions": custom_extensions},
            }
        ),
        encoding="utf-8",
    )

    loaded = ConfigManager(path).load()

    assert loaded.index.content_extensions == custom_extensions


@pytest.mark.parametrize(
    ("index", "expected"),
    [("{}", True), ('{"content_enabled": false}', False), ('{"content_enabled": "no"}', True)],
    ids=["old-config", "off", "invalid"],
)
def test_content_index_choice_defaults_to_on(tmp_path, index, expected) -> None:
    path = tmp_path / "config.json"
    path.write_text(f'{{"config_version": 2, "index": {index}}}', encoding="utf-8")

    assert ConfigManager(path).load().index.content_enabled is expected
