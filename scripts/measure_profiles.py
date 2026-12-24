"""性能プロファイルを同じ合成データで比較する非破壊キャリブレーション。

一時フォルダに非機密のテキストファイルと索引 DB を作成し、終了時に削除する。
標準出力は、別 PC の結果と比較できる JSON だけにする。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from nodivra.core.models import AppConfig
from nodivra.core.performance import PROFILES, apply_profile, detected_profile
from nodivra.search.matcher import compile_matcher
from nodivra.search.query import parse_query
from nodivra.services.control import CancelToken
from nodivra.services.index_search import IndexSearchService
from nodivra.services.indexer import Indexer
from nodivra.services.live_search import LiveSearchService

try:  # `python scripts/x.py` と `python -m scripts.x` の両方で解決する
    from scripts._measure_common import hardware, measure, remove_sqlite_files
except ModuleNotFoundError:  # pragma: no cover - 直接実行時のみ
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts._measure_common import hardware, measure, remove_sqlite_files


def _discard_batch(_hits: list) -> None:
    """件数は Summary.hit_count が持つ。計測区間では保持しない。"""


def _payload_bytes(size: int) -> bytes:
    """指定サイズの、常に妥当な UTF-8 になる本文を作る。

    多バイト文字の途中で切ると壊れた UTF-8 になり、抽出が strict UTF-8 経路から
    cp932 フォールバックへ落ちる。つまり計測しているつもりの経路を計測できない。
    末尾は ASCII 空白で詰めて、境界を跨がないようにする。
    """
    prefix = "nodivra profile calibration 日本語 CP932 vendor ".encode()
    if size <= 0:
        return b""
    whole = (prefix * (size // len(prefix) + 1))[: size - size % len(prefix)]
    return whole + b" " * (size - len(whole))


def _generate_profile_tree(root: Path, *, files: int, directories: int, bytes_per_file: int) -> float:
    payload = _payload_bytes(bytes_per_file)
    folders = [root / f"d{i:04d}" for i in range(directories)]
    started = time.perf_counter()
    for folder in folders:
        folder.mkdir()
    for index in range(files):
        (folders[index % directories] / f"bench_{index:08d}.txt").write_bytes(payload)
    return time.perf_counter() - started


def _profile_tree_required_bytes(*, files: int, bytes_per_file: int, content_enabled: bool) -> int:
    source_bytes = files * max(bytes_per_file, 4_096)
    per_entry_db = 4_096 + (bytes_per_file * 6 if content_enabled else 0)
    largest_db = files * per_entry_db
    return source_bytes + largest_db + 256 * 1024**2


def _profile_values(profile_key: str) -> dict[str, int]:
    profile = PROFILES[profile_key]
    return {
        "scan_workers": profile.scan_workers,
        "extraction_workers": profile.extraction_workers,
        "live_workers": profile.live_workers,
        "max_file_mb": profile.max_file_mb,
        "max_results": profile.max_results,
    }


def _run_profile(
    profile_key: str,
    *,
    data_root: Path,
    db_path: Path,
    content_enabled: bool,
) -> dict[str, Any]:
    config = AppConfig()
    apply_profile(config, PROFILES[profile_key])
    root = str(data_root)

    summaries, index_seconds, index_peak = measure(
        lambda: Indexer(db_path).refresh(
            [root],
            config.search,
            config.index,
            content_enabled=content_enabled,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )
    )
    if len(summaries) != 1 or summaries[0].status != "done":
        raise RuntimeError(f"{profile_key} indexing failed: {summaries!r}")
    summary = summaries[0]

    parsed = parse_query("bench")
    # 件数だけ計測区間の外で受け取る。区間内で保持すると、上限が
    # プロファイル値である以上、ピークRSSの差にハーネス自身の確保量が混ざる。
    indexed_hit_count = 0

    def _indexed_search() -> None:
        nonlocal indexed_hit_count
        hits = IndexSearchService(db_path).search_names(
            parsed,
            [root],
            ext_filter=None,
            limit=config.search.max_results,
        )
        indexed_hit_count = len(hits)

    _none, indexed_seconds, indexed_peak = measure(_indexed_search)

    def _live_search(matcher):
        # 全走査版と打ち切り版はマッチャ以外まったく同条件で測る必要がある。
        # 二箇所に書くと、片方だけ直したときに比較が静かに壊れる。
        return measure(
            lambda: LiveSearchService().search(
                [root],
                matcher,
                ext_filter=None,
                max_results=config.search.max_results,
                workers=config.search.live_workers,
                include_hidden=False,
                excluded_dirs=config.search.excluded_dirs,
                excluded_extensions=config.search.excluded_extensions,
                excluded_globs=config.search.excluded_globs,
                excluded_regexes=config.search.excluded_regexes,
                cancel=CancelToken(),
                on_batch=_discard_batch,
                on_progress=lambda _payload: None,
            )
        )

    full_scan_query = parse_query("nodivra_calibration_no_match")
    full_scan_summary, full_scan_seconds, full_scan_peak = _live_search(
        compile_matcher(full_scan_query.ast)
    )
    capped_summary, capped_seconds, capped_peak = _live_search(compile_matcher(parsed.ast))

    return {
        "profile": profile_key,
        "values": _profile_values(profile_key),
        "index": {
            "seconds": round(index_seconds, 6),
            "peak_rss_bytes": index_peak,
            "entries": summary.file_count,
            "errors": summary.error_count,
            "content_extracted": summary.extracted,
        },
        "indexed_search": {
            "seconds": round(indexed_seconds, 6),
            "peak_rss_bytes": indexed_peak,
            "hits": indexed_hit_count,
        },
        "live_search_full_scan": {
            "seconds": round(full_scan_seconds, 6),
            "peak_rss_bytes": full_scan_peak,
            "hits": full_scan_summary.hit_count,
            "truncated": full_scan_summary.truncated,
            "errors": full_scan_summary.error_count,
        },
        "live_search_capped": {
            "seconds": round(capped_seconds, 6),
            "peak_rss_bytes": capped_peak,
            "hits": capped_summary.hit_count,
            "truncated": capped_summary.truncated,
            "errors": capped_summary.error_count,
        },
    }


_MIN_SAMPLES_FOR_MEDIAN = 3


def _summaries(runs: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    result = {}
    for profile_key in PROFILES:
        selected = [run for run in runs if run["profile"] == profile_key]
        if len(selected) < _MIN_SAMPLES_FOR_MEDIAN:
            # 中断した実行では、残った 1-2 標本の median は単なる平均になる。
            # `--repeats>=3` を必須にした理由と同じなので、集計を出さない。
            if selected:
                result[profile_key] = {
                    "samples": len(selected),
                    "insufficient_samples": True,
                }
            continue
        result[profile_key] = {
            "samples": len(selected),
            "median_index_seconds": round(
                statistics.median(run["index"]["seconds"] for run in selected), 6
            ),
            "median_index_peak_rss_bytes": round(
                statistics.median(run["index"]["peak_rss_bytes"] for run in selected)
            ),
            "median_indexed_search_seconds": round(
                statistics.median(run["indexed_search"]["seconds"] for run in selected), 6
            ),
            "median_live_full_scan_seconds": round(
                statistics.median(
                    run["live_search_full_scan"]["seconds"] for run in selected
                ),
                6,
            ),
            "median_live_full_scan_peak_rss_bytes": round(
                statistics.median(
                    run["live_search_full_scan"]["peak_rss_bytes"] for run in selected
                )
            ),
            "median_live_capped_seconds": round(
                statistics.median(run["live_search_capped"]["seconds"] for run in selected),
                6,
            ),
            "median_live_capped_peak_rss_bytes": round(
                statistics.median(
                    run["live_search_capped"]["peak_rss_bytes"] for run in selected
                )
            ),
        }
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description="一時的な合成データで性能プロファイルを比較し、JSONを出力します"
    )
    parser.add_argument("--files", type=int, default=10_000)
    parser.add_argument("--directories", type=int, default=100)
    parser.add_argument("--bytes-per-file", type=int, default=2_048)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument(
        "--profiles", nargs="+", choices=tuple(PROFILES), default=list(PROFILES)
    )
    parser.add_argument("--skip-content", action="store_true")
    args = parser.parse_args()
    if min(args.files, args.directories, args.bytes_per_file, args.repeats) < 1:
        parser.error("件数、フォルダ数、サイズ、反復数は1以上で指定してください")
    if args.repeats < 3:
        # 2 標本の median は単なる平均で、コールドキャッシュの初回を除去できない。
        parser.error("--repeats は 3 以上（外れ値を落とすため奇数を推奨）で指定してください")

    with (
        tempfile.TemporaryDirectory(prefix="nodivra-profile-data-") as data_tmp,
        tempfile.TemporaryDirectory(prefix="nodivra-profile-db-") as db_tmp,
    ):
        data_root = Path(data_tmp)
        # 生成と記録で必ず同じ値を使う（片方だけ変わると記録が実態とずれる）。
        directories = min(args.directories, args.files)
        required_free = _profile_tree_required_bytes(
            files=args.files,
            bytes_per_file=args.bytes_per_file,
            content_enabled=not args.skip_content,
        )
        available_free = shutil.disk_usage(data_root).free
        if available_free < required_free:
            parser.error(
                "一時データと索引DB用の空き容量が不足しています: "
                f"required={required_free:,} available={available_free:,}"
            )
        generation_seconds = _generate_profile_tree(
            data_root,
            files=args.files,
            directories=directories,
            bytes_per_file=args.bytes_per_file,
        )
        print(
            f"generated {args.files} files in {generation_seconds:.3f}s",
            file=sys.stderr,
            flush=True,
        )
        runs = []
        failure = None
        for repeat in range(args.repeats):
            # 反復ごとに順序を回転させ、実行位置の偏りを散らす。
            # 単純な反転は反復数が奇数だと必ず偏る。回転でも完全に均等になるのは
            # 反復数がプロファイル数の倍数のときだけなので、比較を厳密にしたい場合は
            # --repeats をプロファイル数の倍数にする（既定 3 プロファイルなら 3, 6, ...）。
            profile_order = list(args.profiles)
            offset = repeat % len(profile_order)
            profile_order = profile_order[offset:] + profile_order[:offset]
            for profile_key in profile_order:
                print(
                    f"repeat {repeat + 1}/{args.repeats}: {profile_key}",
                    file=sys.stderr,
                    flush=True,
                )
                db_path = Path(db_tmp) / f"{repeat}-{profile_key}.sqlite"
                try:
                    run = _run_profile(
                        profile_key,
                        data_root=data_root,
                        db_path=db_path,
                        content_enabled=not args.skip_content,
                    )
                except (OSError, RuntimeError, sqlite3.Error) as exc:
                    # 途中で落ちても、それまでの計測は必ず JSON に残す
                    # （一時ツリーは終了時に消えるため測り直せない）。
                    failure = f"{profile_key} repeat {repeat + 1}: {type(exc).__name__}: {exc}"
                    print(f"aborted: {failure}", file=sys.stderr, flush=True)
                    break
                finally:
                    # ここで例外が出ると failure ごと消えて JSON が残らない。
                    with contextlib.suppress(OSError):
                        remove_sqlite_files(db_path)
                run["repeat"] = repeat + 1
                runs.append(run)
            if failure is not None:
                break

        output = {
            "schema": 1,
            "hardware": hardware(data_root),
            "detected_profile": detected_profile().key,
            "error": failure,
            "dataset": {
                "files": args.files,
                "directories": directories,
                "bytes_per_file": args.bytes_per_file,
                "content_enabled": not args.skip_content,
                "generation_seconds": round(generation_seconds, 6),
            },
            "repeats": args.repeats,
            "runs": runs,
            "summary": _summaries(runs),
        }
        print(json.dumps(output, ensure_ascii=False, indent=2))
    # 途中で落ちた結果を、そのまま有効なキャリブレーション証拠として扱わせない。
    return 1 if failure is not None else 0


if __name__ == "__main__":
    raise SystemExit(main())
