import json
import sys
import time
from types import SimpleNamespace
from unittest import mock

from scripts import _measure_common, measure_profiles
from scripts.measure_profiles import (
    _generate_profile_tree,
    _profile_tree_required_bytes,
    _run_profile,
)


def test_generate_profile_tree_uses_requested_counts_and_bounded_file_size(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()

    _generate_profile_tree(root, files=7, directories=3, bytes_per_file=129)

    files = [path for path in root.rglob("*") if path.is_file()]
    directories = [path for path in root.iterdir() if path.is_dir()]
    assert len(files) == 7
    assert len(directories) == 3
    assert {path.stat().st_size for path in files} == {129}


def test_capacity_estimate_accounts_for_content_and_fixed_headroom() -> None:
    name_only = _profile_tree_required_bytes(files=10, bytes_per_file=2_048, content_enabled=False)
    with_content = _profile_tree_required_bytes(files=10, bytes_per_file=2_048, content_enabled=True)

    assert name_only >= 256 * 1024**2
    assert with_content > name_only


def test_disposable_db_cleanup_removes_sqlite_sidecars(tmp_path) -> None:
    db = tmp_path / "measurement.sqlite"
    paths = (db, tmp_path / "measurement.sqlite-wal", tmp_path / "measurement.sqlite-shm")
    for path in paths:
        path.touch()

    _measure_common.remove_sqlite_files(db)

    assert not any(path.exists() for path in paths)


def test_small_profile_measurement_covers_index_and_both_live_paths(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    _generate_profile_tree(root, files=10, directories=2, bytes_per_file=64)

    result = _run_profile(
        "small",
        data_root=root,
        db_path=tmp_path / "index.sqlite",
        content_enabled=False,
    )

    assert result["index"]["entries"] == 12
    assert result["index"]["errors"] == 0
    assert result["index"]["content_extracted"] == 0
    assert result["indexed_search"]["hits"] == 10
    assert result["live_search_full_scan"]["hits"] == 0
    assert result["live_search_full_scan"]["truncated"] is False
    assert result["live_search_capped"]["hits"] == 10
    assert result["live_search_capped"]["truncated"] is False


def test_profile_failure_still_emits_completed_measurements(tmp_path, monkeypatch, capsys) -> None:
    """途中で落ちても、それまでの計測は JSON に残す（一時ツリーは消えて測り直せない）。"""
    calls = []
    real = measure_profiles._run_profile

    def fail_on_second(profile_key, **kwargs):
        calls.append(profile_key)
        if len(calls) >= 2:
            raise RuntimeError("boom")
        return real(profile_key, **kwargs)

    monkeypatch.setattr(measure_profiles, "_run_profile", fail_on_second)
    monkeypatch.setattr(sys, "argv", [
        "measure_profiles.py",
        "--files", "6",
        "--directories", "2",
        "--bytes-per-file", "64",
        "--repeats", "3",
        "--profiles", "small", "medium",
        "--skip-content",
    ])

    exit_code = measure_profiles.main()

    assert exit_code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"].startswith("medium repeat 1: RuntimeError")
    # 1本目の計測は捨てられていない。
    assert len(payload["runs"]) == 1
    assert payload["runs"][0]["profile"] == "small"


def test_rss_sampler_enumerates_children_eagerly_for_short_actions() -> None:
    """1秒未満の計測でも子プロセスを取りこぼさない。

    再列挙を一律1秒間隔にすると、ライブ検索のような短い計測では抽出用の
    子プロセスが一度も列挙されず、ピークRSSが実測で 209MB -> 18MB まで落ちた。
    """
    rescans = []

    class _FakeProcess:
        def children(self, recursive=False):
            rescans.append(time.perf_counter())
            return []

        def memory_info(self):
            return SimpleNamespace(rss=1)

    with mock.patch.object(_measure_common.psutil, "Process", _FakeProcess):
        _measure_common.measure(lambda: time.sleep(0.3))

    # 0.3秒 / 50ms サンプルで、少なくとも数回は再列挙されている。
    assert len(rescans) >= 4, rescans


def test_rss_sampler_backs_off_rescanning_for_long_actions() -> None:
    """長時間の計測では再列挙を間引き、計測時間そのものへの干渉を抑える。"""
    assert _measure_common._RSS_EAGER_RESCAN_SEC < _measure_common._RSS_RESCAN_INTERVAL_SEC * 10
    assert _measure_common._RSS_RESCAN_INTERVAL_SEC > _measure_common._RSS_SAMPLE_INTERVAL_SEC


def test_payload_is_valid_utf8_at_every_size() -> None:
    """多バイト文字の途中で切ると、計測対象の抽出経路が変わってしまう。"""
    for size in range(0, 140):
        payload = measure_profiles._payload_bytes(size)
        assert len(payload) == size
        payload.decode("utf-8")  # 壊れていれば UnicodeDecodeError


def test_profile_order_rotates_so_each_position_is_shared() -> None:
    """奇数反復でも実行位置の偏りが残らない（反転だけでは偏る）。"""
    profiles = ["small", "medium", "large"]
    positions = {key: [] for key in profiles}
    for repeat in range(3):
        offset = repeat % len(profiles)
        order = profiles[offset:] + profiles[:offset]
        for position, key in enumerate(order):
            positions[key].append(position)

    # 3プロファイル x 3反復なら、各プロファイルが各位置をちょうど1回ずつ踏む。
    for key in profiles:
        assert sorted(positions[key]) == [0, 1, 2], (key, positions[key])
