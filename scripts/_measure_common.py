"""計測スクリプト共通のハードウェア情報・RSS/経過時間サンプリング。

`measure_profiles.py` と `measure_ntfs_scale.py` の両方がここを使う。
以前は同名・非互換の関数が両方に重複しており、片方のプライベート関数を
もう片方が直接読んでいた。
"""

from __future__ import annotations

import gc
import os
import platform
import sys
import threading
import time
from collections.abc import Callable
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TypeVar

import psutil

T = TypeVar("T")


# RSS サンプリング間隔と、子プロセス再列挙の方針。
#
# `children(recursive=True)` は全プロセステーブルを走査するため、長時間の計測で
# 毎回行うと測っている時間自体を押し上げる（3M 実行では約22,000回に達する）。
# 一方で間隔を空けすぎると、ライブ検索のような 1 秒未満の計測では抽出用の
# 子プロセスが一度も列挙されず、ピークRSSを取りこぼす。
#
# そこで計測開始直後は毎サンプル列挙して短命な子を確実に捕まえ、
# その後は間隔を空けて長時間計測への干渉を抑える。
_RSS_SAMPLE_INTERVAL_SEC = 0.05
_RSS_EAGER_RESCAN_SEC = 5.0
_RSS_RESCAN_INTERVAL_SEC = 1.0


def _package_version(name: str) -> str | None:
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def _cpu_model() -> str:
    if sys.platform != "win32":
        return platform.processor()
    try:
        import winreg

        key_path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key_path) as key:
            value, _kind = winreg.QueryValueEx(key, "ProcessorNameString")
            return str(value).strip()
    except OSError:
        return platform.processor()


def _filesystem_type(path: Path) -> str | None:
    resolved = os.path.normcase(str(path.resolve()))
    matches = []
    for partition in psutil.disk_partitions(all=True):
        if not partition.mountpoint:
            # Path("").resolve() は CWD になり、無関係なボリュームに誤対応する。
            continue
        mount = os.path.normcase(str(Path(partition.mountpoint).resolve()))
        try:
            if os.path.commonpath((resolved, mount)) == mount:
                matches.append((len(mount), partition.fstype))
        except ValueError:
            continue
    return max(matches, key=lambda item: item[0], default=(0, None))[1]


def hardware(root: Path) -> dict[str, Any]:
    memory = psutil.virtual_memory()
    return {
        "os": platform.platform(),
        "python": platform.python_version(),
        "architecture": platform.machine(),
        "cpu_model": _cpu_model(),
        "physical_cpu": psutil.cpu_count(logical=False),
        "logical_cpu": os.cpu_count(),
        "ram_bytes": memory.total,
        "filesystem": _filesystem_type(root),
        "dependencies": {
            "nodivra": _package_version("nodivra"),
            "psutil": _package_version("psutil"),
            "pypdf": _package_version("pypdf"),
            "pyside6": _package_version("PySide6"),
        },
    }


def rss_tree_bytes(process: psutil.Process, children: list[psutil.Process]) -> int:
    total = 0
    for candidate in (process, *children):
        try:
            total += candidate.memory_info().rss
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    return total


def measure(action: Callable[[], T]) -> tuple[T, float, int]:
    """計測対象を実行し、経過時間とプロセスツリーのピークRSSを返す。

    RSS は 50ms 間隔で取得する。子プロセスの再列挙は、開始直後は毎サンプル、
    以降は 1 秒間隔（モジュール先頭の定数を参照）。
    """
    gc.collect()
    process = psutil.Process()
    stop = threading.Event()

    def children() -> list[psutil.Process]:
        try:
            return list(process.children(recursive=True))
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            return []

    known = children()
    # サンプラースレッドと本スレッドの両方が更新するため、read-modify-write を
    # ロックで囲む。囲まないと、最後の計測が走っている間にサンプラーが記録した
    # ピークを取りこぼす（ピークが終端に来たときだけ過小報告になる）。
    peak_lock = threading.Lock()
    peak = [rss_tree_bytes(process, known)]

    def record(value: int) -> None:
        with peak_lock:
            peak[0] = max(peak[0], value)

    def sample() -> None:
        # 公称間隔を足し込むと、1周に数十msかかる多子プロセス時ほど
        # eager 期間が実時間で伸びてしまう。実時間で判定する。
        sampler_started = time.monotonic()
        last_rescan = sampler_started
        while not stop.wait(_RSS_SAMPLE_INTERVAL_SEC):
            now = time.monotonic()
            eager = (now - sampler_started) <= _RSS_EAGER_RESCAN_SEC
            if eager or (now - last_rescan) >= _RSS_RESCAN_INTERVAL_SEC:
                last_rescan = now
                known[:] = children()
            record(rss_tree_bytes(process, known))

    sampler = threading.Thread(target=sample, name="profile-rss-sampler", daemon=True)
    sampler.start()
    started = time.perf_counter()
    try:
        result = action()
    finally:
        elapsed = time.perf_counter() - started
        final_rss = rss_tree_bytes(process, children())
        stop.set()
        sampler.join()
        record(final_rss)
    with peak_lock:
        return result, elapsed, peak[0]


def sqlite_sidecar_paths(db_path: Path) -> tuple[Path, ...]:
    """SQLite 本体と WAL/SHM の副ファイル。両スクリプトで同じ定義を使う。"""
    return (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm"))


def sqlite_total_bytes(db_path: Path) -> int:
    return sum(path.stat().st_size for path in sqlite_sidecar_paths(db_path) if path.exists())


def remove_sqlite_files(db_path: Path) -> None:
    for path in sqlite_sidecar_paths(db_path):
        path.unlink(missing_ok=True)
