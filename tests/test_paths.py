from pathlib import Path

from nodivra.core import paths


def _use_windows_appdata(monkeypatch, appdata: Path) -> None:
    monkeypatch.setattr(paths.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv(paths.HOME_ENV_VAR, raising=False)
    monkeypatch.delenv(paths.LEGACY_HOME_ENV_VAR, raising=False)


def test_new_install_uses_nodivra_data_dir(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)

    assert paths.data_dir() == tmp_path / "Nodivra"


def test_existing_filesearcher_data_dir_is_reused_without_moving(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)
    legacy = tmp_path / "FileSearcher"
    legacy.mkdir()

    assert paths.data_dir() == legacy
    assert not (tmp_path / "Nodivra").exists()


def test_new_home_override_wins_over_legacy_override(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)
    monkeypatch.setenv(paths.LEGACY_HOME_ENV_VAR, str(tmp_path / "legacy"))
    monkeypatch.setenv(paths.HOME_ENV_VAR, str(tmp_path / "current"))

    assert paths.data_dir() == tmp_path / "current"


def test_legacy_home_override_remains_supported(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)
    monkeypatch.setenv(paths.LEGACY_HOME_ENV_VAR, str(tmp_path / "legacy"))

    assert paths.data_dir() == tmp_path / "legacy"


def test_log_dir_uses_data_dir_when_not_frozen(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)
    monkeypatch.setattr(paths.sys, "frozen", False, raising=False)

    assert paths.log_dir() == tmp_path / "Nodivra" / "log"


def test_log_dir_uses_internal_folder_when_frozen_onedir(monkeypatch, tmp_path) -> None:
    _use_windows_appdata(monkeypatch, tmp_path)
    exe_dir = tmp_path / "dist" / "Nodivra"
    (exe_dir / "_internal").mkdir(parents=True)
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(exe_dir / "Nodivra.exe"), raising=False)

    assert paths.log_dir() == exe_dir / "_internal" / "log"


def test_log_dir_falls_back_when_frozen_without_internal_folder(monkeypatch, tmp_path) -> None:
    """onefile 配布など `_internal` が存在しない凍結実行では data_dir() のまま。"""
    _use_windows_appdata(monkeypatch, tmp_path)
    exe_dir = tmp_path / "dist"
    exe_dir.mkdir(parents=True)
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(exe_dir / "Nodivra.exe"), raising=False)

    assert paths.log_dir() == tmp_path / "Nodivra" / "log"


def test_log_dir_prefers_home_override_even_when_frozen(monkeypatch, tmp_path) -> None:
    """ポータブル運用の明示指定は、凍結実行時でも _internal より優先する。"""
    _use_windows_appdata(monkeypatch, tmp_path)
    exe_dir = tmp_path / "dist" / "Nodivra"
    (exe_dir / "_internal").mkdir(parents=True)
    monkeypatch.setattr(paths.sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths.sys, "executable", str(exe_dir / "Nodivra.exe"), raising=False)
    override = tmp_path / "portable"
    monkeypatch.setenv(paths.HOME_ENV_VAR, str(override))

    assert paths.log_dir() == override / "log"
