"""P2: `scripts/measure_index.py`の
`--generate`/`--refresh-twice`/`--quick-update`/`--content`のCLI配線を確かめる。

索引処理そのもの（`Indexer`/`services/indexer.py`）は変更していないため、
ここでは計測スクリプト側の配線・後始末・入力検証だけを対象にする。
"""

from __future__ import annotations

import sys

from scripts import measure_index

from nodivra.core.models import IndexSettings
from nodivra.services.indexer import Indexer


def _run(argv: list[str], monkeypatch) -> tuple[int, str]:
    monkeypatch.setattr(sys, "argv", ["measure_index.py", *argv])
    exit_code = None
    try:
        exit_code = measure_index.main()
    except SystemExit as exc:
        exit_code = exc.code
    return exit_code


def test_generate_creates_and_cleans_up_synthetic_tree(tmp_path, monkeypatch, capsys) -> None:
    target = tmp_path / "does-not-exist-yet"
    created_roots: list = []
    real_indexer_refresh = Indexer.refresh

    def spying_refresh(self, root_paths, *args, **kwargs):
        # 反映中の一瞬だけでも、生成先が実在し、指定件数のファイルを持つことを確認する。
        created_roots.append(root_paths[0])
        files = [p for p in __import__("pathlib").Path(root_paths[0]).rglob("*") if p.is_file()]
        assert len(files) == 6
        return real_indexer_refresh(self, root_paths, *args, **kwargs)

    monkeypatch.setattr(Indexer, "refresh", spying_refresh)
    exit_code = _run(
        [str(target), "--generate", "6", "2", "32"],
        monkeypatch,
    )
    assert exit_code == 0
    assert created_roots, "Indexer.refresh が呼ばれなかった"
    # 生成した一時フォルダは終了時に削除され、指定した root 自体も作られない
    # （--generate は生成先として一時フォルダを使い、渡された root パスは使わない）。
    assert not target.exists()

    out = capsys.readouterr().out
    assert "initial status=done entries=8" in out  # 6ファイル + 2フォルダ


def test_generate_refuses_an_existing_root(tmp_path, monkeypatch) -> None:
    target = tmp_path / "already-here"
    target.mkdir()

    exit_code = _run([str(target), "--generate", "3", "1", "16"], monkeypatch)

    assert exit_code == 2  # argparse.error


def test_generate_refuses_when_disk_capacity_is_insufficient(tmp_path, monkeypatch) -> None:
    target = tmp_path / "nope"

    monkeypatch.setattr(
        measure_index,
        "_profile_tree_required_bytes",
        lambda **_kwargs: 10**18,  # 現実的にどの環境でも満たせない要求量
    )

    exit_code = _run([str(target), "--generate", "3", "1", "16"], monkeypatch)

    assert exit_code == 2
    assert not target.exists()


def test_refresh_twice_reports_both_runs_with_no_changes(tmp_path, monkeypatch, capsys) -> None:
    target = tmp_path / "data"

    exit_code = _run(
        [str(target), "--generate", "5", "1", "16", "--refresh-twice"],
        monkeypatch,
    )

    assert exit_code == 0
    out = capsys.readouterr().out
    assert "initial status=done entries=6" in out  # 5ファイル + 1フォルダ
    assert "refresh2 status=done entries=6 errors=0 skipped=0" in out


def test_quick_update_flag_is_passed_through_to_index_settings(tmp_path, monkeypatch) -> None:
    target = tmp_path / "data"
    captured: list[IndexSettings] = []
    real_refresh = Indexer.refresh

    def spying_refresh(self, root_paths, search_settings, index_settings, **kwargs):
        captured.append(index_settings)
        return real_refresh(self, root_paths, search_settings, index_settings, **kwargs)

    monkeypatch.setattr(Indexer, "refresh", spying_refresh)

    exit_code = _run(
        [str(target), "--generate", "3", "1", "16", "--quick-update"],
        monkeypatch,
    )

    assert exit_code == 0
    assert captured and all(s.quick_update is True for s in captured)


def test_content_flag_enables_content_indexing(tmp_path, monkeypatch) -> None:
    target = tmp_path / "data"
    captured: list[bool] = []
    real_refresh = Indexer.refresh

    def spying_refresh(self, root_paths, search_settings, index_settings, *, content_enabled, **kwargs):
        captured.append(content_enabled)
        return real_refresh(
            self, root_paths, search_settings, index_settings,
            content_enabled=content_enabled, **kwargs,
        )

    monkeypatch.setattr(Indexer, "refresh", spying_refresh)

    exit_code = _run([str(target), "--generate", "3", "1", "16", "--content"], monkeypatch)

    assert exit_code == 0
    assert captured == [True]


def test_phase_timing_flag_emits_p6_log_lines(tmp_path, monkeypatch, caplog) -> None:
    import logging

    target = tmp_path / "data"
    caplog.set_level(logging.INFO, logger="nodivra.services.indexer")

    exit_code = _run([str(target), "--generate", "3", "1", "16", "--phase-timing"], monkeypatch)

    assert exit_code == 0
    messages = [r.message for r in caplog.records if r.name == "nodivra.services.indexer"]
    assert any(m.startswith("P6 apply phase timing") for m in messages)
    apply_line = next(m for m in messages if m.startswith("P6 apply phase timing"))
    assert "contents_delete=" in apply_line
    assert "files_delete=" in apply_line
