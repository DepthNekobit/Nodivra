import json
import sys

import pytest
from scripts import measure_ntfs_scale
from scripts.measure_ntfs_scale import (
    _cleanup_generated_root,
    _generate_scale_tree,
    _scale_tree_required_bytes,
)


def test_required_capacity_scales_with_entry_count() -> None:
    assert _scale_tree_required_bytes(2) > _scale_tree_required_bytes(1)
    assert _scale_tree_required_bytes(1) >= 2 * 1024**3


def test_generate_scale_tree_creates_exact_empty_file_count(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()

    generated, _seconds, directories = _generate_scale_tree(
        root,
        files=7,
        files_per_directory=3,
        workers=2,
    )

    files = [path for path in root.rglob("*") if path.is_file()]
    assert generated == 7
    assert directories == 3
    assert len(files) == 7
    assert {path.stat().st_size for path in files} == {0}


def test_cleanup_only_accepts_owned_prefixed_child(tmp_path) -> None:
    target = tmp_path / "nodivra-ntfs-scale-owned"
    target.mkdir()
    (target / "data.txt").touch()

    _cleanup_generated_root(target, tmp_path)

    assert not target.exists()


def test_cleanup_rejects_unowned_path(tmp_path) -> None:
    target = tmp_path / "other"
    target.mkdir()

    with pytest.raises(RuntimeError, match="refusing"):
        _cleanup_generated_root(target, tmp_path)

    assert target.exists()


def test_cleanup_retries_a_transient_windows_file_lock(tmp_path, monkeypatch) -> None:
    base = tmp_path / "base"
    base.mkdir()
    target = base / "nodivra-ntfs-scale-owned"
    target.mkdir()
    (target / "index.sqlite-wal").touch()
    real_rmtree = measure_ntfs_scale.shutil.rmtree
    calls = []

    def locked_once(path):
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError("temporarily locked")
        real_rmtree(path)

    monkeypatch.setattr(measure_ntfs_scale.shutil, "rmtree", locked_once)
    monkeypatch.setattr(measure_ntfs_scale.time, "sleep", lambda _seconds: None)

    _cleanup_generated_root(target, base)

    assert len(calls) == 2
    assert not target.exists()


def test_generation_failure_reports_json_and_exit_code_not_a_traceback(
    tmp_path, monkeypatch, capsys
) -> None:
    """生成が落ちても、容量とクリーンアップの記録付きJSONと終了コード1を返す。"""
    monkeypatch.setattr(
        measure_ntfs_scale,
        "_generate_scale_tree",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    # 空き容量の事前チェック(2GiB+)は本題ではない。小さな一時ボリュームでも
    # SystemExit(2) にならないよう、必要量を 0 に固定する。
    monkeypatch.setattr(measure_ntfs_scale, "_scale_tree_required_bytes", lambda _files: 0)
    monkeypatch.setattr(sys, "argv", [
        "measure_ntfs_scale.py",
        "--files", "4",
        "--files-per-directory", "2",
        "--base-dir", str(tmp_path),
    ])

    exit_code = measure_ntfs_scale.main()

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"].startswith("OSError")
    assert payload["runs"] == []
    assert payload["search"] is None
    # 一時ツリーは失敗時でも必ず片付ける。
    assert payload["cleanup"]["status"] == "done"
    assert not list(tmp_path.glob("nodivra-ntfs-scale-*"))


def test_index_failure_keeps_the_measurements_taken_before_it(
    tmp_path, monkeypatch, capsys
) -> None:
    """索引で落ちても、生成済みデータセットと完了済みの run は記録に残す。"""
    monkeypatch.setattr(
        measure_ntfs_scale, "_scale_tree_required_bytes", lambda _files: 0
    )
    monkeypatch.setattr(
        measure_ntfs_scale,
        "_run_index",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("index blew up")),
    )
    monkeypatch.setattr(sys, "argv", [
        "measure_ntfs_scale.py",
        "--files", "4",
        "--files-per-directory", "2",
        "--base-dir", str(tmp_path),
    ])

    exit_code = measure_ntfs_scale.main()

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"].startswith("RuntimeError")
    # 生成は成功しているので、その計測は捨てられていない。
    assert payload["dataset"]["files"] == 4
    assert payload["dataset"]["directories"] == 2
    assert payload["cleanup"]["status"] == "done"


def test_zero_hit_search_is_not_accepted_as_valid_evidence(
    tmp_path, monkeypatch, capsys
) -> None:
    """検索 0 件は索引が壊れている。dict が真値なだけで成功にしてはいけない。"""
    monkeypatch.setattr(
        measure_ntfs_scale, "_scale_tree_required_bytes", lambda _files: 0
    )
    monkeypatch.setattr(
        measure_ntfs_scale,
        "_search",
        lambda *args, **kwargs: {"hits": 0, "seconds": 0.1, "peak_rss_bytes": 1},
    )
    monkeypatch.setattr(sys, "argv", [
        "measure_ntfs_scale.py",
        "--files", "4",
        "--files-per-directory", "2",
        "--runs", "1",
        "--base-dir", str(tmp_path),
    ])

    exit_code = measure_ntfs_scale.main()

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["search"]["hits"] == 0
    assert payload["error"] is None


def test_full_run_indexes_and_finds_the_generated_file(tmp_path, monkeypatch, capsys) -> None:
    """実際の生成・索引・検索を通しで動かす。

    `_search` は他のテストで差し替えているため、終了コードが依存している
    `parse_query("bench_0000000000")` が本当に生成名と一致するかは
    ここでしか検証されない。生成名の書式やトークナイザが変わると、
    健全な実行でも 0 件になり得る。
    """
    monkeypatch.setattr(
        measure_ntfs_scale, "_scale_tree_required_bytes", lambda _files: 0
    )
    monkeypatch.setattr(sys, "argv", [
        "measure_ntfs_scale.py",
        "--files", "6",
        "--files-per-directory", "3",
        "--runs", "1",
        "--base-dir", str(tmp_path),
    ])

    exit_code = measure_ntfs_scale.main()

    payload = json.loads(capsys.readouterr().out)
    assert payload["error"] is None
    assert payload["dataset"]["files"] == 6
    assert payload["runs"][0]["status"] == "done"
    assert payload["runs"][0]["errors"] == 0
    # 生成名と検索クエリが噛み合っていることの実証。
    assert payload["search"]["hits"] == 1
    assert payload["cleanup"]["status"] == "done"
    assert exit_code == 0
