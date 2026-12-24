"""実 NTFS 上の大規模列挙を非機密の一時ツリーで測定する。"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import math
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

from nodivra.core.models import IndexSettings, SearchSettings
from nodivra.search.query import parse_query
from nodivra.services.control import CancelToken
from nodivra.services.index_search import IndexSearchService
from nodivra.services.indexer import Indexer

try:  # `python scripts/x.py` と `python -m scripts.x` の両方で解決する
    from scripts._measure_common import hardware, measure, sqlite_total_bytes
except ModuleNotFoundError:  # pragma: no cover - 直接実行時のみ
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts._measure_common import hardware, measure, sqlite_total_bytes

_TEMP_PREFIX = "nodivra-ntfs-scale-"
_CLEANUP_RETRIES = 4
_CLEANUP_RETRY_SEC = 0.1
_RESERVED_HEADROOM = 2 * 1024**3
_ESTIMATED_BYTES_PER_ENTRY = 6 * 1024


def _scale_tree_required_bytes(files: int) -> int:
    return files * _ESTIMATED_BYTES_PER_ENTRY + _RESERVED_HEADROOM


def _create_directory_files(
    data_root: Path,
    directory_index: int,
    first_file: int,
    count: int,
) -> int:
    folder = data_root / f"d{directory_index:07d}"
    folder.mkdir()
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    for file_index in range(first_file, first_file + count):
        descriptor = os.open(folder / f"bench_{file_index:010d}.dat", flags)
        os.close(descriptor)
    return count


def _generate_scale_tree(
    data_root: Path,
    *,
    files: int,
    files_per_directory: int,
    workers: int,
) -> tuple[int, float, int]:
    directories = math.ceil(files / files_per_directory)

    def _tasks():
        # list にすると --files-per-directory 1 でタプルが300万個積み上がる。
        # 投入窓だけでなく、タスク自体も遅延生成する。
        for directory_index in range(directories):
            first_file = directory_index * files_per_directory
            count = min(files_per_directory, files - first_file)
            yield (data_root, directory_index, first_file, count)

    started = time.perf_counter()
    completed = 0
    report_interval = max(100_000, files // 20)
    next_report = report_interval
    # `pool.map` + `with` は最初の失敗後も投入済みタスクを全部走らせてしまう。
    # 空き容量が尽きた状態で数十万ファイルを作り続けないよう、
    # 最初の例外で未実行分を取り消す。
    # 全タスクを先に投入すると Future がフォルダ数に比例して積み上がる
    # （--files-per-directory 1 なら300万個）。ワーカー数に比例した窓で回す。
    window = max(workers * 4, 1)
    pending: set = set()
    task_iter = _tasks()
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ntfs-generate")
    try:
        for task in itertools.islice(task_iter, window):
            pending.add(pool.submit(_create_directory_files, *task))
        while pending:
            done, pending = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                completed += future.result()  # 失敗はここで送出し、未投入分は回さない
                if completed >= next_report:
                    elapsed = time.perf_counter() - started
                    print(
                        f"generation files={completed}/{files} seconds={elapsed:.1f}",
                        file=sys.stderr,
                        flush=True,
                    )
                    next_report += report_interval
            for task in itertools.islice(task_iter, len(done)):
                pending.add(pool.submit(_create_directory_files, *task))
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)
    return completed, time.perf_counter() - started, directories


def _index_progress() -> Any:
    lock = threading.Lock()
    last_report = [0.0]

    def report(payload: dict) -> None:
        now = time.monotonic()
        with lock:
            if now - last_report[0] < 10:
                return
            last_report[0] = now
        safe = {
            key: payload[key]
            for key in ("phase", "stage", "files", "dirs", "processed", "total", "elapsed")
            if key in payload
        }
        print(f"index progress {json.dumps(safe)}", file=sys.stderr, flush=True)

    return report


def _run_index(
    db_path: Path,
    data_root: Path,
    *,
    workers: int,
) -> dict[str, Any]:
    summaries, seconds, peak_rss = measure(
        lambda: Indexer(db_path).refresh(
            [str(data_root)],
            SearchSettings(),
            IndexSettings(scan_workers=workers, extraction_workers=1),
            content_enabled=False,
            cancel=CancelToken(),
            on_progress=_index_progress(),
        )
    )
    if len(summaries) != 1:
        raise RuntimeError(f"unexpected summaries: {summaries!r}")
    summary = summaries[0]
    return {
        "status": summary.status,
        "entries": summary.file_count,
        "errors": summary.error_count,
        "seconds": round(seconds, 6),
        "peak_rss_bytes": peak_rss,
        "db_bytes": sqlite_total_bytes(db_path),
    }


def _search(db_path: Path, data_root: Path) -> dict[str, Any]:
    hits, seconds, peak_rss = measure(
        lambda: IndexSearchService(db_path).search_names(
            parse_query("bench_0000000000"),
            [str(data_root)],
            ext_filter=None,
            limit=10,
        )
    )
    return {
        "hits": len(hits),
        "seconds": round(seconds, 6),
        "peak_rss_bytes": peak_rss,
    }


def _cleanup_generated_root(root: Path, base_dir: Path) -> float:
    resolved_root = root.resolve()
    resolved_base = base_dir.resolve()
    if resolved_root.parent != resolved_base or not resolved_root.name.startswith(_TEMP_PREFIX):
        raise RuntimeError(f"refusing to remove unexpected benchmark root: {resolved_root}")
    started = time.perf_counter()
    # Windows では SQLite 接続を閉じた直後でも WAL/SHM が一瞬だけロックされる
    # ことがある。所有確認済みの一時ベンチマークツリーだけを短く再試行し、
    # 実測成功を後片付けのタイミング揺れで失敗扱いにしない。
    for attempt in range(_CLEANUP_RETRIES):
        try:
            shutil.rmtree(resolved_root)
            break
        except PermissionError:
            if not resolved_root.exists() or attempt == _CLEANUP_RETRIES - 1:
                raise
            time.sleep(_CLEANUP_RETRY_SEC * (attempt + 1))
    return time.perf_counter() - started


def main() -> int:
    parser = argparse.ArgumentParser(
        description="一時NTFSツリーを生成し、初回・無変更索引と検索をJSON記録します"
    )
    parser.add_argument("--files", type=int, default=3_000_000)
    parser.add_argument("--files-per-directory", type=int, default=1_000)
    parser.add_argument("--generate-workers", type=int, default=min(8, os.cpu_count() or 1))
    parser.add_argument("--scan-workers", type=int, default=16)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--base-dir", type=Path, default=Path(tempfile.gettempdir()))
    parser.add_argument("--media-label", default="unverified")
    parser.add_argument(
        "--phase-timing",
        action="store_true",
        help=(
            "outside_flush/flush/copy/write/delete/content のフェーズ別壁時計をstderrへ"
            "出力する（P6）。指定しない場合、このスクリプトはロガーを設定"
            "しないため、Indexerが出すフェーズ別ログは黙って捨てられる"
        ),
    )
    args = parser.parse_args()
    if args.phase_timing:
        logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(message)s")
        logging.getLogger("nodivra.services.indexer").setLevel(logging.INFO)
    if min(
        args.files,
        args.files_per_directory,
        args.generate_workers,
        args.scan_workers,
        args.runs,
    ) < 1:
        parser.error("件数、並列数、反復数は1以上で指定してください")
    base_dir = args.base_dir.expanduser().resolve()
    if not base_dir.is_dir():
        parser.error("--base-dir は存在するフォルダを指定してください")
    free_bytes = shutil.disk_usage(base_dir).free
    required_bytes = _scale_tree_required_bytes(args.files)
    if free_bytes < required_bytes:
        parser.error(
            "一時ツリーと索引DB用の空き容量が不足しています: "
            f"required={required_bytes:,} available={free_bytes:,}"
        )

    try:
        benchmark_root = Path(tempfile.mkdtemp(prefix=_TEMP_PREFIX, dir=base_dir))
    except OSError as exc:
        print(f"failed to create the benchmark root: {exc}", file=sys.stderr, flush=True)
        return 1
    data_root = benchmark_root / "data"
    db_path = benchmark_root / "index.sqlite"
    failure = None
    cleanup_error = None
    cleanup_seconds = None
    # 失敗しても、そこまでに取れた計測は捨てない（ツリーは finally で消えるため）。
    dataset = None
    runs: list[dict[str, Any]] = []
    search = None
    try:
        # mkdir を try の外でやると、失敗時に生成済みの一時ルートが残る。
        data_root.mkdir()
        generated, generation_seconds, directories = _generate_scale_tree(
            data_root,
            files=args.files,
            files_per_directory=args.files_per_directory,
            workers=args.generate_workers,
        )
        dataset = {
            "files": generated,
            "directories": directories,
            "bytes_per_file": 0,
            "generation_workers": args.generate_workers,
            "generation_seconds": round(generation_seconds, 6),
        }
        for run_number in range(1, args.runs + 1):
            print(f"index run={run_number}/{args.runs}", file=sys.stderr, flush=True)
            run = _run_index(db_path, data_root, workers=args.scan_workers)
            run["run"] = run_number
            runs.append(run)
            if run["status"] != "done" or run["errors"]:
                break
        search = _search(db_path, data_root) if runs and runs[-1]["status"] == "done" else None
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        # 生成・索引が途中で落ちても、容量・計測済みの結果・クリーンアップは必ず記録する。
        # 以前はここで例外がそのまま抜け、JSON も終了コードも得られなかった。
        failure = f"{type(exc).__name__}: {exc}"
    finally:
        print("cleanup started", file=sys.stderr, flush=True)
        try:
            cleanup_seconds = _cleanup_generated_root(benchmark_root, base_dir)
        except (OSError, RuntimeError) as exc:
            cleanup_error = str(exc)

    output = {
        "schema": 1,
        "hardware": {**hardware(base_dir), "media_label": args.media_label},
        "capacity": {
            "free_bytes_before": free_bytes,
            "required_bytes_estimate": required_bytes,
        },
        "dataset": dataset,
        "scan_workers": args.scan_workers,
        "runs": runs,
        "search": search,
        "error": failure,
        "cleanup": {
            "status": "done" if cleanup_error is None else "error",
            "seconds": round(cleanup_seconds, 6) if cleanup_seconds is not None else None,
            "error": cleanup_error,
            "remaining_path": str(benchmark_root) if cleanup_error is not None else None,
        },
    }
    print(json.dumps(output, ensure_ascii=False, indent=2))
    runs_ok = len(output["runs"]) == args.runs and all(
        run["status"] == "done" and run["errors"] == 0 for run in output["runs"]
    )
    # 検索が 0 件なら索引が壊れている。dict は真値なので件数まで見ないと通ってしまう。
    search_ok = search is not None and search["hits"] > 0
    if failure is not None or not runs_ok or not search_ok or cleanup_error is not None:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

