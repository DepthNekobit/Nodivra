"""実機のファイルシステム走査を記録するための、非破壊ベンチマーク。

P2: `--generate`で合成データを自前生成
する場合、実際に書き込むのはこのスクリプトが作った一時フォルダ配下だけで、
既存のユーザーデータには一切触れない（生成した一時フォルダは終了時に必ず削除
する）。`--refresh-twice`は同じDB・同じルートへ2回目（無変更）の更新を続けて
測るためのもの。`--quick-update`と組み合わせれば、無変更更新の3パターン
（初回のみ測定＝このスクリプトを`--refresh-twice`無しで、無変更・完全走査＝
`--refresh-twice`のみ、無変更・クイック更新＝`--refresh-twice --quick-update`）
を計測できる。
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path

from nodivra.core.models import IndexSettings, SearchSettings
from nodivra.services.control import CancelToken
from nodivra.services.indexer import Indexer, RootRefreshSummary

try:  # `python scripts/x.py` と `python -m scripts.x` の両方で解決する
    from scripts.measure_profiles import _generate_profile_tree, _profile_tree_required_bytes
except ModuleNotFoundError:  # pragma: no cover - 直接実行時のみ
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from scripts.measure_profiles import _generate_profile_tree, _profile_tree_required_bytes


def _refresh_once(
    db: Path,
    root: Path,
    search_settings: SearchSettings,
    index_settings: IndexSettings,
    *,
    content_enabled: bool,
) -> tuple[RootRefreshSummary, float]:
    started = time.monotonic()
    summary = Indexer(db).refresh(
        [str(root)],
        search_settings,
        index_settings,
        content_enabled=content_enabled,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]
    elapsed = time.monotonic() - started
    return summary, elapsed


def _print_summary(label: str, summary: RootRefreshSummary, elapsed: float) -> None:
    print(
        f"{label} status={summary.status} entries={summary.file_count} "
        f"errors={summary.error_count} skipped={summary.skipped_count} "
        f"seconds={elapsed:.3f}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="指定ルートを読み取り専用で索引計測します")
    parser.add_argument(
        "root",
        type=Path,
        help="計測対象（内容やファイル名は出力しません）。--generate指定時は"
        "生成先として使う、まだ存在しないパス",
    )
    parser.add_argument("--db", type=Path, help="新規の索引DB保存先（省略時は実行後に破棄）")
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument(
        "--phase-timing",
        action="store_true",
        help="outside_flush/flush/write/contents_delete/files_delete/content/tag の"
        "フェーズ別壁時計をログへ出力する（P6・P2）",
    )
    parser.add_argument(
        "--content", action="store_true", help="内容索引を有効にして計測する（既定は名前のみ）"
    )
    parser.add_argument(
        "--quick-update",
        action="store_true",
        help="クイック更新（既定OFFの設定）を有効にして計測する",
    )
    parser.add_argument(
        "--refresh-twice",
        action="store_true",
        help="同じDB・同じルートへ2回目（無変更）の更新を続けて測り、両方の結果を出力する（P2）",
    )
    parser.add_argument(
        "--generate",
        nargs=3,
        type=int,
        metavar=("FILES", "DIRECTORIES", "BYTES_PER_FILE"),
        help="root を実在フォルダの代わりに、この件数・フォルダ数・ファイルサイズで"
        "合成データを自前生成する一時フォルダとして使う（終了時に削除する。"
        "scripts/measure_profiles.py の生成器を再利用）",
    )
    args = parser.parse_args()
    if args.phase_timing:
        logging.basicConfig(level=logging.INFO, format="%(message)s")
        logging.getLogger("nodivra.services.indexer").setLevel(logging.INFO)

    generated_root: tempfile.TemporaryDirectory[str] | None = None
    if args.generate is not None:
        files, directories, bytes_per_file = args.generate
        if min(files, directories, bytes_per_file) < 1:
            parser.error("--generate の3値はいずれも1以上で指定してください")
        directories = min(directories, files)
        if args.root.exists():
            parser.error(
                "--generate 指定時は root が存在しないパスである必要があります"
                "（生成先として使うため）"
            )
        generated_root = tempfile.TemporaryDirectory(prefix="nodivra-measure-data-")
        root = Path(generated_root.name)
        required_free = _profile_tree_required_bytes(
            files=files, bytes_per_file=bytes_per_file, content_enabled=args.content
        )
        available_free = shutil.disk_usage(root).free
        if available_free < required_free:
            generated_root.cleanup()
            parser.error(
                "合成データ用の空き容量が不足しています: "
                f"required={required_free:,} available={available_free:,}"
            )
        generation_seconds = _generate_profile_tree(
            root, files=files, directories=directories, bytes_per_file=bytes_per_file
        )
        print(f"generated {files} files in {generation_seconds:.3f}s", file=sys.stderr, flush=True)
    else:
        root = args.root.resolve()
        if not root.is_dir():
            parser.error("root は存在するディレクトリである必要があります")

    temporary_db: tempfile.TemporaryDirectory[str] | None = None
    if args.db is None:
        temporary_db = tempfile.TemporaryDirectory(prefix="nodivra-bench-")
        db = Path(temporary_db.name) / "index.sqlite"
    else:
        db = args.db.expanduser().resolve()
        if db.exists():
            parser.error("--db は存在しない新規パスを指定してください")
        if not db.parent.is_dir():
            parser.error("--db の親フォルダが存在しません")
        if db.is_relative_to(root):
            parser.error("--db は計測対象フォルダの外に置いてください")

    search_settings = SearchSettings()
    index_settings = IndexSettings(
        scan_workers=max(1, args.workers),
        extraction_workers=1,
        quick_update=args.quick_update,
    )
    try:
        summary, elapsed = _refresh_once(
            db, root, search_settings, index_settings, content_enabled=args.content
        )
        _print_summary("initial", summary, elapsed)
        if args.refresh_twice:
            summary, elapsed = _refresh_once(
                db, root, search_settings, index_settings, content_enabled=args.content
            )
            _print_summary("refresh2", summary, elapsed)
    finally:
        if temporary_db is not None:
            temporary_db.cleanup()
        if generated_root is not None:
            generated_root.cleanup()
    if args.db is not None:
        print(f"db={db}")
    else:
        print("db=temporary (removed after measurement)")
    return 0 if summary.status == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
