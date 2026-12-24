"""インデクサと検索サービスの統合テスト（GUI 不要）。"""

import logging
import multiprocessing
import ntpath
import os
import posixpath
import random
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import types
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import pytest

import crashing_extractor
from nodivra.core.models import FileHit, IndexSettings, SearchSettings
from nodivra.search.matcher import compile_matcher
from nodivra.search.query import parse_query
from nodivra.services import duplicates as duplicates_module
from nodivra.services import indexer as indexer_module
from nodivra.services import network_throttle
from nodivra.services import tags as tags_module
from nodivra.services import walker as walker_module
from nodivra.services.control import CancelToken
from nodivra.services.duplicates import DuplicateDetectionCancelledError, DuplicateService
from nodivra.services.index_search import IndexSearchService
from nodivra.services.indexer import Indexer, RootRefreshSummary
from nodivra.services.live_search import LiveSearchService
from nodivra.services.tags import replace_tags
from nodivra.services.walker import ScanBatch, iter_scan_batches
from nodivra.storage.db import open_connection


@pytest.fixture()
def workspace(tmp_path):
    root = tmp_path / "data"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "report_2024.txt").write_text("年間売上の報告書です", encoding="utf-8")
    (root / "docs" / "draft_memo.md").write_text("下書きメモ", encoding="utf-8")
    (root / "photo.png").write_bytes(b"\x89PNG")
    (root / ".hidden.txt").write_text("secret", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    return root, db


def refresh(root, db, *, content=True, workers=1) -> list:
    # extraction_workers=1 はスレッド実行。テストの大半はプロセス起動コストを避ける
    return Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=workers, scan_workers=4),
        content_enabled=content,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )


def test_index_and_name_search(workspace) -> None:
    root, db = workspace
    summaries = refresh(root, db)
    assert summaries[0].status == "done"
    assert summaries[0].file_count == 4  # 3 ファイル + docs フォルダ（隠しファイルは対象外）

    service = IndexSearchService(db)
    hits = service.search_names(parse_query("report"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["report_2024.txt"]

    hits = service.search_names(parse_query("txt OR md"), [str(root)], ext_filter=None, limit=100)
    assert {h.name for h in hits} == {"report_2024.txt", "draft_memo.md"}


def test_auto_tags_are_backfilled_and_filter_index_search(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    conn = open_connection(db)
    try:
        tags = {
            row[0]
            for row in conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id"
            )
        }
    finally:
        conn.close()
    assert {"document", "image"} <= tags
    hits = IndexSearchService(db).search_names(
        parse_query("txt OR md"), [str(root)], ext_filter=None, tag_filter={"document"}, limit=100
    )
    assert {hit.name for hit in hits} == {"report_2024.txt", "draft_memo.md"}


def test_removing_all_tags_does_not_restore_automatic_tags_on_refresh(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    conn = open_connection(db)
    try:
        file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (str(root / "docs" / "report_2024.txt"),)
        ).fetchone()[0]
        replace_tags(conn, file_id, [])
        conn.commit()
    finally:
        conn.close()

    refresh(root, db)
    conn = open_connection(db)
    try:
        initialized = conn.execute(
            "SELECT tags_initialized FROM files WHERE file_id=?", (file_id,)
        ).fetchone()[0]
        assert initialized == 1
        assert conn.execute("SELECT 1 FROM file_tags WHERE file_id=?", (file_id,)).fetchone() is None
    finally:
        conn.close()


def test_folder_rename_carries_over_manual_tag_and_content(workspace) -> None:
    """P5 (`D-56`): フォルダの改名・移動で
    配下ファイルのpathが変わっても、(name_lower, size, mtime, is_dir)が1:1で
    一致する組は手動タグ・内容索引を引き継ぎ、再抽出も起きない。"""
    root, db = workspace
    refresh(root, db, content=True)
    conn = open_connection(db)
    try:
        old_path = str(root / "docs" / "report_2024.txt")
        old_file_id, old_content_mtime = conn.execute(
            "SELECT file_id, content_mtime FROM files WHERE path=?", (old_path,)
        ).fetchone()
        assert old_content_mtime is not None  # 内容索引済みであること
        old_text = conn.execute(
            "SELECT text FROM contents WHERE file_id=?", (old_file_id,)
        ).fetchone()[0]
        replace_tags(conn, old_file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()

    (root / "docs").rename(root / "documents")
    summaries = refresh(root, db, content=True)
    assert summaries[0].status == "done"

    conn = open_connection(db)
    try:
        new_path = str(root / "documents" / "report_2024.txt")
        new_file_id, new_content_mtime, new_tags_initialized = conn.execute(
            "SELECT file_id, content_mtime, tags_initialized FROM files WHERE path=?", (new_path,)
        ).fetchone()
        assert new_file_id != old_file_id
        assert new_content_mtime == old_content_mtime  # 再抽出していない
        new_text = conn.execute(
            "SELECT text FROM contents WHERE file_id=?", (new_file_id,)
        ).fetchone()[0]
        assert new_text == old_text
        assert new_tags_initialized == 1
        tags = {
            row[0]
            for row in conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id "
                "WHERE ft.file_id=?",
                (new_file_id,),
            )
        }
        assert "重要" in tags
        assert conn.execute(
            "SELECT 1 FROM files WHERE file_id=?", (old_file_id,)
        ).fetchone() is None
    finally:
        conn.close()


def test_ambiguous_rename_candidates_are_not_carried_over(workspace) -> None:
    """P5: 同じ(name_lower, size, mtime, is_dir)の組が複数あると、安全側で
    どちらとも対応付けない（曖昧な2:1・1:2を除外する）。"""
    root, _ = workspace
    db = root.parent / "index2.sqlite"
    (root / "a").mkdir()
    (root / "b").mkdir()
    (root / "a" / "dup.txt").write_text("same", encoding="utf-8")
    (root / "b" / "dup.txt").write_text("same", encoding="utf-8")
    stamp = time.time() - 100
    os.utime(root / "a" / "dup.txt", (stamp, stamp))
    os.utime(root / "b" / "dup.txt", (stamp, stamp))

    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        file_id_a = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (str(root / "a" / "dup.txt"),)
        ).fetchone()[0]
        replace_tags(conn, file_id_a, ["重要"])
        conn.commit()
    finally:
        conn.close()

    (root / "a" / "dup.txt").unlink()
    (root / "b" / "dup.txt").unlink()
    (root / "c").mkdir()
    (root / "c" / "dup.txt").write_text("same", encoding="utf-8")
    os.utime(root / "c" / "dup.txt", (stamp, stamp))

    summaries = refresh(root, db, content=False)
    assert summaries[0].status == "done"

    conn = open_connection(db)
    try:
        new_file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (str(root / "c" / "dup.txt"),)
        ).fetchone()[0]
        tags = {
            row[0]
            for row in conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id "
                "WHERE ft.file_id=?",
                (new_file_id,),
            )
        }
        assert "重要" not in tags
    finally:
        conn.close()


def test_case_only_rename_carries_over_tags(workspace) -> None:
    """P5: 大文字小文字だけの改名（`Q-33`）もname_lowerが同じため対応付けられ、
    手動タグが引き継がれる。"""
    root, _ = workspace
    db = root.parent / "index3.sqlite"
    (root / "Notes.txt").write_text("memo", encoding="utf-8")
    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        old_path = str(root / "Notes.txt")
        old_file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (old_path,)
        ).fetchone()[0]
        replace_tags(conn, old_file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()

    (root / "Notes.txt").rename(root / "notes.txt")

    summaries = refresh(root, db, content=False)
    assert summaries[0].status == "done"

    conn = open_connection(db)
    try:
        new_path = str(root / "notes.txt")
        new_file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (new_path,)
        ).fetchone()[0]
        assert new_file_id != old_file_id
        tags = {
            row[0]
            for row in conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id "
                "WHERE ft.file_id=?",
                (new_file_id,),
            )
        }
        assert "重要" in tags
    finally:
        conn.close()


def test_no_change_refresh_skips_rename_matching(workspace, monkeypatch) -> None:
    """P5: 新規挿入候補が0件（通常の無変更更新）なら対応付け一式
    （`_carry_over_renamed_files`）を実行しない。"""
    root, db = workspace
    refresh(root, db, content=False)

    called = []
    original = Indexer._carry_over_renamed_files

    def spy(self, *args, **kwargs):
        called.append(True)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Indexer, "_carry_over_renamed_files", spy)

    summaries = refresh(root, db, content=False)
    assert summaries[0].status == "done"
    assert called == []


def test_duplicate_detection_hashes_same_size_files_without_duplicate_paths(workspace) -> None:
    root, db = workspace
    (root / "copy-a.bin").write_bytes(b"same bytes")
    (root / "copy-b.bin").write_bytes(b"same bytes")
    (root / "same-size-different.bin").write_bytes(b"different!")
    refresh(root, db, content=False)

    groups = DuplicateService(db).detect()

    assert len(groups) == 1
    assert set(groups[0].paths) == {str(root / "copy-a.bin"), str(root / "copy-b.bin")}
    assert groups[0].path_count == 2


def test_duplicate_detection_includes_empty_files(workspace) -> None:
    root, db = workspace
    (root / "empty-a.bin").write_bytes(b"")
    (root / "empty-b.bin").write_bytes(b"")
    refresh(root, db, content=False)

    groups = DuplicateService(db).detect()

    assert len(groups) == 1
    assert groups[0].size == 0
    assert set(groups[0].paths) == {str(root / "empty-a.bin"), str(root / "empty-b.bin")}


def test_duplicate_detection_bounds_returned_groups_and_paths(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    for size in range(1, 26):
        data = bytes([size]) * size
        (root / f"{size:02d}-a.bin").write_bytes(data)
        (root / f"{size:02d}-b.bin").write_bytes(data)
    for index in range(25):
        (root / f"many-{index:02d}.bin").write_bytes(b"many-files")
    db = tmp_path / "index.sqlite"
    refresh(root, db, content=False)

    groups = DuplicateService(db).detect()

    assert groups.total_groups == 26
    assert len(groups) == 20
    many = next(group for group in groups if group.size == len(b"many-files"))
    assert many.path_count == 25
    assert len(many.paths) == 20


def test_duplicate_hashing_checks_cancellation_between_chunks(tmp_path, monkeypatch) -> None:
    target = tmp_path / "large.bin"
    target.write_bytes(b"x" * (2 * 1024 * 1024))
    token = CancelToken()

    class _Digest:
        def update(self, _chunk) -> None:
            token.cancel()

        def hexdigest(self) -> str:
            return "unused"

    monkeypatch.setattr(duplicates_module.hashlib, "sha256", _Digest)

    with pytest.raises(DuplicateDetectionCancelledError):
        duplicates_module._sha256(str(target), cancel=token)


def test_content_hash_refresh_cancels_without_waiting_for_blocked_read(tmp_path, monkeypatch) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "blocked.bin").write_bytes(b"x")
    db = tmp_path / "index.sqlite"
    token = CancelToken()
    entered = threading.Event()
    release = threading.Event()
    summaries: list = []

    def blocked_hash(_path: str, *, cancel: CancelToken | None = None) -> str | None:
        entered.set()
        release.wait(timeout=2.0)
        return None

    monkeypatch.setattr(indexer_module, "_file_hash", blocked_hash)

    def run() -> None:
        summaries.extend(
            Indexer(db).refresh(
                [str(root)],
                SearchSettings(),
                IndexSettings(extraction_workers=1, scan_workers=1, verify_content_hashes=True),
                content_enabled=False,
                cancel=token,
                on_progress=lambda _payload: None,
            )
        )

    worker = threading.Thread(target=run)
    worker.start()
    assert entered.wait(timeout=1.0)
    started = time.monotonic()
    token.cancel()
    worker.join(timeout=1.0)
    elapsed = time.monotonic() - started
    release.set()

    assert not worker.is_alive()
    assert elapsed < 1.0
    assert summaries[0].status == "cancelled"
    assert not db.exists()


def test_unreadable_verification_hash_keeps_existing_content_index(tmp_path, monkeypatch) -> None:
    root = tmp_path / "data"
    root.mkdir()
    target = root / "stable.txt"
    target.write_text("keep this indexed text", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    settings = IndexSettings(
        content_extensions=["txt"], extraction_workers=1, verify_content_hashes=True
    )
    indexer = Indexer(db)
    assert indexer.refresh(
        [str(root)], SearchSettings(), settings, content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0].content_complete

    monkeypatch.setattr(indexer_module, "_file_hash", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        indexer_module.extractors,
        "extract_batch",
        lambda *_args, **_kwargs: pytest.fail("hash取得不能だけで再抽出してはいけない"),
    )
    summary = indexer.refresh(
        [str(root)], SearchSettings(), settings, content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0]

    assert summary.content_complete
    hits = IndexSearchService(db).search_content(
        parse_query("keep indexed"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.path for hit in hits] == [str(target)]


def test_folders_are_searchable(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    service = IndexSearchService(db)
    hits = service.search_names(parse_query("docs"), [str(root)], ext_filter=None, limit=100)
    assert [(h.name, h.is_dir) for h in hits] == [("docs", True)]


def test_name_search_normalizes_fullwidth(workspace) -> None:
    root, db = workspace
    (root / "ＲＥＰＯＲＴ２０２４.txt").write_text("全角ファイル名", encoding="utf-8")
    refresh(root, db)
    service = IndexSearchService(db)
    hits = service.search_names(parse_query("report2024"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["ＲＥＰＯＲＴ２０２４.txt"]


def test_refresh_reads_scan_snapshot_directly_without_a_private_copy(
    workspace, monkeypatch
) -> None:
    """P5: 反映フェーズはATTACHした走査スナップショットを直接参照し、
    `scan_entries`/`scan_error_paths` という名前は TEMP VIEW として張るだけで、
    以前あった全件コピー（`INSERT INTO scan_entries SELECT ... FROM
    scan_snapshot.entries`、`CREATE TEMP TABLE scan_entries`）は発行しないこと。
    """
    root, db = workspace
    executed: list[str] = []
    real_open_connection = indexer_module.open_connection

    def traced_open_connection(path):
        conn = real_open_connection(path)
        conn.set_trace_callback(executed.append)
        return conn

    monkeypatch.setattr(indexer_module, "open_connection", traced_open_connection)

    summary = refresh(root, db)[0]
    assert summary.status == "done"

    upper = [sql.upper() for sql in executed]
    assert any("CREATE TEMP VIEW SCAN_ENTRIES" in sql for sql in upper)
    assert any("CREATE TEMP VIEW SCAN_ERROR_PATHS" in sql for sql in upper)
    assert not any("CREATE TEMP TABLE" in sql and "SCAN_ENTRIES" in sql for sql in upper), (
        "scan_entries はATTACH先を直接参照するVIEWのはずで、"
        "TEMP TABLEへの全件コピーは廃止済み（P5）"
    )
    assert not any("INSERT INTO SCAN_ENTRIES" in sql for sql in upper)
    assert not any("INSERT INTO SCAN_ERROR_PATHS" in sql for sql in upper)
    # ATTACH/DETACHは反映フェーズ全体を1回だけ包むはず。
    assert sum("ATTACH DATABASE" in sql for sql in upper) == 1
    assert sum("DETACH DATABASE" in sql for sql in upper) == 1


def test_scan_survives_a_lone_surrogate_filename(workspace) -> None:
    """P7: 孤立サロゲート（対にならないUTF-16サロゲート）を含むファイル名が
    1件あっても、そのルート全体の走査が失敗せず、他の正常なファイルは
    索引・検索できること。`error_count`で利用者に通知されること。
    """
    root, db = workspace
    if os.name == "nt":
        # WindowsのNTFSはUTF-16のコード単位列をそのまま受け付けるため、
        # 対にならないサロゲートも（意味論上は不正でも）ファイル名として
        # ネイティブに持てる。Pythonの文字列はサロゲートをそのまま保持
        # できるので、リテラルに埋め込んだ文字列を直接パスとして使う
        # （POSIXの`surrogateescape`のような特別なエンコード処理は不要）。
        bad_name = "bad_\ud800_name.txt"
        bad_path = os.path.join(str(root), bad_name)
        try:
            with open(bad_path, "w") as fh:
                fh.write("x")
        except (OSError, UnicodeError) as exc:
            pytest.skip(f"this filesystem rejected a lone-surrogate filename: {exc}")
    else:
        # POSIXでは無効なUTF-8バイト列は surrogateescape で孤立サロゲートへ
        # デコードされる。sqlite3はバインド時にこれをUnicodeEncodeErrorとして
        # 拒否する（このテストが無ければ、この1件が原因でルート全体が失敗する）。
        bad_path = os.path.join(os.fsencode(str(root)), b"bad_\xff_name.txt")
        with open(bad_path, "wb") as fh:
            fh.write(b"x")

    summaries = refresh(root, db, content=False)
    summary = summaries[0]

    assert summary.status == "done"
    assert summary.error_count >= 1
    assert "読み取れませんでした" in summary.message

    # report_count: スキップした行は`file_count`（走査発見数ベース）から
    # 差し引かれ、実際にDBへ入った行数と一致する（レビュー指摘）。
    conn = open_connection(db)
    try:
        actual_rows = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        conn.close()
    assert summary.file_count == actual_rows

    service = IndexSearchService(db)
    hits = service.search_names(parse_query("report"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["report_2024.txt"]

    # 壊れた名前のファイルは検索に出てこない（索引化できていないので当然）が、
    # それ以外の既知ファイルの検索や再走査を壊さない。
    second = refresh(root, db, content=False)[0]
    assert second.status == "done"


def test_rescan_without_changes_is_stable(workspace) -> None:
    root, db = workspace
    first = refresh(root, db)
    conn = open_connection(db)
    try:
        before = [
                tuple(row)
                for row in conn.execute(
                    "SELECT file_id, generation, content_status, content_mtime "
                    "FROM files WHERE is_dir=0 ORDER BY file_id"
            )
        ]
    finally:
        conn.close()
    second = refresh(root, db)
    assert second[0].status == "done"
    assert second[0].file_count == first[0].file_count
    # 再スキャンで重複行が生まれない
    service = IndexSearchService(db)
    hits = service.search_names(parse_query("report"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["report_2024.txt"]
    # 変更がなければ内容の再抽出も走らない
    assert second[0].extracted == 0
    conn = open_connection(db)
    try:
        after = [
                tuple(row)
                for row in conn.execute(
                    "SELECT file_id, generation, content_status, content_mtime "
                    "FROM files WHERE is_dir=0 ORDER BY file_id"
            )
        ]
    finally:
        conn.close()
    assert after == before


def test_name_only_rescan_does_not_rewrite_unchanged_file_rows(workspace) -> None:
    root, db = workspace
    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        before = [
            tuple(row)
            for row in conn.execute(
                "SELECT file_id, generation, content_status, content_mtime "
                "FROM files WHERE is_dir=0 ORDER BY file_id"
            )
        ]
    finally:
        conn.close()

    second = refresh(root, db, content=False)

    assert second[0].status == "done"
    conn = open_connection(db)
    try:
        after = [
            tuple(row)
            for row in conn.execute(
                "SELECT file_id, generation, content_status, content_mtime "
                "FROM files WHERE is_dir=0 ORDER BY file_id"
            )
        ]
    finally:
        conn.close()
    assert after == before


def test_cancelled_refresh_keeps_previous_index(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    (root / "docs" / "added_later.txt").write_text("後から追加", encoding="utf-8")

    token = CancelToken()
    token.cancel()
    summaries = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=True,
        cancel=token,
        on_progress=lambda p: None,
    )
    assert summaries == []  # ルート処理前にキャンセル済みなら何もしない


def test_cancelled_scan_keeps_previous_files_and_contents(workspace, monkeypatch) -> None:
    """走査中止前の一時バッチは永続索引へ部分反映しない。"""
    root, db = workspace
    refresh(root, db)
    conn = open_connection(db)
    try:
        before = conn.execute(
            """
            SELECT f.path, f.name_lower, f.ext, f.size, f.mtime, f.is_dir,
                   f.generation, f.content_status, f.content_mtime, c.text
            FROM files f
            LEFT JOIN contents c ON c.file_id=f.file_id
            WHERE f.root_id=(SELECT root_id FROM roots WHERE path=?)
            ORDER BY f.path
            """,
            (str(root),),
        ).fetchall()
        before_rows = [tuple(row) for row in before]
    finally:
        conn.close()
    token = CancelToken()

    def partial_scan(*_args, **_kwargs):
        yield ScanBatch(
            dir_path=str(root),
            files=[
                FileHit(
                    path=str(root / "new_before_cancel.txt"),
                    name="new_before_cancel.txt",
                    ext="txt",
                    parent=str(root),
                    size=0,
                    mtime=1.0,
                )
            ],
        )
        token.cancel()

    monkeypatch.setattr("nodivra.services.indexer.iter_scan_batches", partial_scan)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=token,
        on_progress=lambda _: None,
    )
    assert summary[0].status == "cancelled"
    assert "前回の状態のまま" in summary[0].message

    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]
    assert service.search_names(
        parse_query("new_before_cancel"), [str(root)], ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_content(
        parse_query("売上"), [str(root)], ext_filter=None, limit=10
    )] == ["report_2024.txt"]

    conn = open_connection(db)
    try:
        after = conn.execute(
            """
            SELECT f.path, f.name_lower, f.ext, f.size, f.mtime, f.is_dir,
                   f.generation, f.content_status, f.content_mtime, c.text
            FROM files f
            LEFT JOIN contents c ON c.file_id=f.file_id
            WHERE f.root_id=(SELECT root_id FROM roots WHERE path=?)
            ORDER BY f.path
            """,
            (str(root),),
        ).fetchall()
        assert [tuple(row) for row in after] == before_rows
    finally:
        conn.close()


def test_write_phase_lands_every_scan_entry_across_multiple_batches(tmp_path, monkeypatch) -> None:
    """W2: `WRITE_BATCH` を小さくして複数バッチに分けても、全件が漏れず反映される。

    バッチ境界の path 比較（`> last_path AND <= upper`）に off-by-one があれば
    件数がずれるか、進捗の done が total まで届かない。
    """
    root = tmp_path / "data"
    root.mkdir()
    names = [f"f{i:03d}.txt" for i in range(23)]
    for name in names:
        (root / name).write_text("x", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    monkeypatch.setattr(indexer_module, "WRITE_BATCH", 5)  # 23件 -> 5,5,5,5,3 の5バッチ

    progress: list[dict] = []
    summary = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1, scan_workers=4),
        content_enabled=False, cancel=CancelToken(),
        on_progress=lambda p: progress.append(p),
    )

    assert summary[0].status == "done"
    assert summary[0].file_count == 23

    write_progress = [p for p in progress if p.get("phase") == "write"]
    # バッチ単位の刻み（0,5,10,15,20,23）に加え、タグ補完後の完了通知が
    # done=total で1回追加される（既存仕様、W2 以前から変わらない）。
    assert [p["done"] for p in write_progress] == [0, 5, 10, 15, 20, 23, 23]

    conn = open_connection(db)
    try:
        stored = {row[0] for row in conn.execute("SELECT path FROM files WHERE is_dir=0")}
    finally:
        conn.close()
    assert stored == {str(root / name) for name in names}


def test_content_write_flush_reports_its_own_phase_not_the_scan_write_phase(
    tmp_path,
) -> None:
    """内容抽出の結果コミットが phase="write" を再利用すると、
    DB反映バーの total がスキャン件数から抽出候補数へ書き換わってしまう。
    コミットは phase="content"（emit() と同じ done/total）で報告されるべき。
    """
    root = tmp_path / "data"
    root.mkdir()
    for i in range(9):
        (root / f"f{i}.txt").write_text("hello world " * 20, encoding="utf-8")
    db = tmp_path / "index.sqlite"

    progress: list[dict] = []
    summary = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1, scan_workers=4),
        content_enabled=True, cancel=CancelToken(),
        on_progress=lambda p: progress.append(p),
    )

    assert summary[0].status == "done"
    write_totals = {p["total"] for p in progress if p.get("phase") == "write"}
    assert write_totals == {9}  # write バーの分母はスキャン件数のまま変わらない

    content_payloads = [p for p in progress if p.get("phase") == "content"]
    assert content_payloads  # 抽出結果のコミットも content フェーズとして報告される
    # total=0 の内容索引ポリシー同期通知（本テストと無関係）は除き、
    # 抽出候補の件数を報告するものはすべて同じ total（=抽出対象数）を使う。
    extraction_totals = {p["total"] for p in content_payloads if p.get("total")}
    assert extraction_totals == {9}


def test_cancelling_mid_write_batch_keeps_previous_index(tmp_path, monkeypatch) -> None:
    """W2: バッチ分割後も、書き込み途中の中断はロールバックされ
    「前回の状態のまま」という原子性が保たれる。"""
    root = tmp_path / "data"
    root.mkdir()
    for i in range(6):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(root, db, content=False)

    conn = open_connection(db)
    try:
        before = [tuple(row) for row in conn.execute("SELECT path, size, mtime FROM files ORDER BY path")]
    finally:
        conn.close()

    (root / "new_after_first_refresh.txt").write_text("new", encoding="utf-8")
    monkeypatch.setattr(indexer_module, "WRITE_BATCH", 3)  # 7件 -> 3,3,1 の3バッチに分割

    token = CancelToken()
    progress: list[dict] = []

    def on_progress(payload: dict) -> None:
        progress.append(payload)
        if payload.get("phase") == "write" and payload.get("done", 0) > 0:
            token.cancel()  # 1バッチ確定後に中断を要求する

    summary = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1, scan_workers=4),
        content_enabled=False, cancel=token, on_progress=on_progress,
    )

    assert summary[0].status == "cancelled"
    assert "前回の状態のまま" in summary[0].message
    write_progress = [p for p in progress if p.get("phase") == "write"]
    assert len(write_progress) >= 2  # 複数バッチにまたがって中断できたことの確認

    conn = open_connection(db)
    try:
        after = [tuple(row) for row in conn.execute("SELECT path, size, mtime FROM files ORDER BY path")]
    finally:
        conn.close()
    assert after == before


def _scan_entries_db(tmp_path, n: int):
    """`scan_entries`（WITHOUT ROWID）を `n` 件持つ直接操作用の接続を作る。"""
    db = tmp_path / "write_batch.sqlite"
    conn = open_connection(db)
    root_id = conn.execute("INSERT INTO roots(path) VALUES('/data')").lastrowid
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS scan_entries ("
        "path TEXT PRIMARY KEY, name_lower TEXT NOT NULL, ext TEXT NOT NULL, "
        "size INTEGER NOT NULL, mtime REAL NOT NULL, is_dir INTEGER NOT NULL, "
        "content_hash TEXT) WITHOUT ROWID"
    )
    conn.executemany(
        "INSERT INTO scan_entries(path, name_lower, ext, size, mtime, is_dir, content_hash) "
        "VALUES (?, ?, 'txt', 0, 1.0, 0, NULL)",
        [(f"/data/f{i:07d}.txt", f"f{i:07d}.txt") for i in range(n)],
    )
    conn.commit()
    return conn, root_id


def test_write_batch_queries_use_scan_entries_primary_key_range_scan(tmp_path) -> None:
    """W2: バッチ境界の SELECT/INSERT が `scan_entries` の全表走査にならないこと。

    `REV-40` 以前のタグ補完と同種の失敗（キーセット述語が索引に載らず
    バッチ毎に残り全行を読み直す O(n^2)）を、実行計画で固定する。
    `scan_entries` は WITHOUT ROWID なので主キー自体が索引であり、
    専用の CREATE INDEX は無い前提。
    """
    conn, root_id = _scan_entries_db(tmp_path, 50)
    try:
        select_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT path FROM scan_entries WHERE path > ? ORDER BY path LIMIT ?",
                ("", 5),
            )
        )
        assert "SCAN scan_entries" not in select_plan.upper()

        insert_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir, content_hash) "
                "SELECT ?, path, name_lower, ext, size, mtime, is_dir, content_hash FROM scan_entries "
                "WHERE path > ? AND path <= ? "
                "ON CONFLICT(root_id, path) DO UPDATE SET name_lower=excluded.name_lower",
                (root_id, "", "/data/f0000004.txt"),
            )
        )
        assert "SCAN scan_entries" not in insert_plan.upper()
    finally:
        conn.close()


def _write_batch_vm_steps(conn, root_id: int, total: int, *, monkeypatch, batch_size: int) -> int:
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    monkeypatch.setattr(indexer_module, "WRITE_BATCH", batch_size)
    conn.set_progress_handler(tick, 10)
    try:
        Indexer(Path("unused.sqlite"))._write_scan_entries_in_batches(
            conn, "/data", root_id, total, CancelToken(), lambda _p: None,
            verify_content_hashes=False,
        )
    finally:
        conn.set_progress_handler(None, 0)
    return steps


def test_write_batch_cost_stays_near_linear_across_batches(tmp_path, monkeypatch) -> None:
    """W2: バッチ数を増やしても総走査量（VMステップ）がほぼ一定であること。

    `test_auto_tag_backfill_cost_stays_near_linear_across_batches`
    （`tests/test_tags.py`）と同じ手法。索引が効かず退化すると、
    バッチ毎に残り全行を読み直すため合計ステップが跳ね上がる。
    """
    total = 600
    conn, root_id = _scan_entries_db(tmp_path, total)
    try:
        one_batch = _write_batch_vm_steps(conn, root_id, total, monkeypatch=monkeypatch, batch_size=total)
        conn.execute("DELETE FROM files")
        conn.commit()
        many_batches = _write_batch_vm_steps(conn, root_id, total, monkeypatch=monkeypatch, batch_size=10)
        assert many_batches < one_batch * 3, (one_batch, many_batches)
    finally:
        conn.close()


def test_walker_bounds_a_wide_directory_batch(tmp_path) -> None:
    root = tmp_path / "wide"
    root.mkdir()
    for i in range(1_300):
        (root / f"item_{i}.txt").touch()

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=8, cancel=CancelToken()
        )
    )
    assert sum(len(batch.files) for batch in batches) == 1_300
    assert max(len(batch.files) for batch in batches) <= 512
    assert sum(batch.dir_count for batch in batches) == 1


def test_walker_registers_a_real_directory_symlink_without_descending_into_it(
    tmp_path,
) -> None:
    """P9（レビュー指摘で修正）: `_is_cycle_risk`はWindows専用
    （`walker.py`の`if os.name != "nt": return False`）で検証できないが、
    ディレクトリを指すシンボリックリンクの検出自体（`entry.is_symlink()`+
    `entry.is_dir(follow_symlinks=True)`）はPOSIXでも同じコードパスが動く。
    実際のシンボリックリンクで、リンク自体は登録され、中へは入らない
    （無限ループにならない）ことを確認する。
    """
    root = tmp_path / "reallink"
    target = root / "target"
    target.mkdir(parents=True)
    (target / "inside.txt").touch()
    link = root / "link_to_target"
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this environment cannot create a directory symlink: {exc}")
    (root / "sibling.txt").touch()

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4,
            cancel=CancelToken(),
        )
    )
    all_files = [f for batch in batches for f in batch.files]
    all_paths = {f.path for f in all_files}

    link_hits = [f for f in all_files if f.path == str(link)]
    assert len(link_hits) == 1
    assert link_hits[0].is_dir is True
    # リンク越しには中身が列挙されない（無限ループにならない）。
    assert str(link / "inside.txt") not in all_paths
    # target自体は独立したディレクトリとして通常通り列挙される。
    assert str(target / "inside.txt") in all_paths
    assert "sibling.txt" in {f.name for f in all_files}


def test_walker_registers_a_cycle_risk_entry_without_descending_into_it(
    tmp_path, monkeypatch
) -> None:
    """P9: ジャンクション/ディレクトリシンボリックリンク判定
    （`_is_cycle_risk`）は Windows専用（`walker.py`の`if os.name != "nt":
    return False`）で、このサンドボックス（Linux）では実際のリンクを
    作っても再現できない。そのため`_is_cycle_risk`自体をモンキーパッチし、
    「循環リスクと判定されたエントリ」を作った上で、周辺ロジック
    （登録はする・中へは入らない）だけを検証する。実際のリンク検出ロジック
    （`_is_cycle_risk`の中身）はこのテストの対象外。
    """
    root = tmp_path / "reparse"
    linklike = root / "linklike"
    linklike.mkdir(parents=True)
    (linklike / "inside.txt").touch()
    sibling = root / "sibling.txt"
    sibling.touch()

    def fake_cycle_risk(entry) -> bool:
        return entry.name == "linklike"

    monkeypatch.setattr(walker_module, "_is_cycle_risk", fake_cycle_risk)

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4,
            cancel=CancelToken(),
        )
    )
    all_files = [f for batch in batches for f in batch.files]
    names = {f.name for f in all_files}

    # P9: リンクらしきエントリ自体は登録される（改修前は消えていた）。
    linklike_hits = [f for f in all_files if f.name == "linklike"]
    assert len(linklike_hits) == 1
    assert linklike_hits[0].is_dir is True
    # しかし中へは入らない（循環防止は維持）。
    assert "inside.txt" not in names
    # 無関係な兄弟は影響を受けない。
    assert "sibling.txt" in names


def test_walker_scopes_a_single_stat_failure_to_that_entry(tmp_path, monkeypatch) -> None:
    """P10（D-27改訂）: 1エントリの`stat()`失敗が、同じ親ディレクトリの
    兄弟エントリまで削除保留の巻き添えにしないこと。`ScanBatch.error_paths`
    に記録されるのは親ディレクトリ（改修前の挙動）ではなく、実際に失敗した
    エントリ自身のパスであること。
    """
    root = tmp_path / "data"
    root.mkdir()
    (root / "good.txt").touch()
    (root / "bad.txt").touch()
    real_scandir = walker_module.os.scandir

    class DenyingEntry:
        def __init__(self, entry) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_symlink(self, *args, **kwargs):
            return self._entry.is_symlink(*args, **kwargs)

        def is_dir(self, *args, **kwargs):
            return self._entry.is_dir(*args, **kwargs)

        def is_file(self, *args, **kwargs):
            return self._entry.is_file(*args, **kwargs)

        def stat(self, *args, **kwargs):
            if self.name == "bad.txt":
                raise PermissionError(13, "Permission denied", self.path)
            return self._entry.stat(*args, **kwargs)

    class DenyingScandir:
        def __init__(self, iterator) -> None:
            self._iterator = iterator

        def __iter__(self):
            return self

        def __next__(self):
            return DenyingEntry(next(self._iterator))

        def close(self) -> None:
            self._iterator.close()

    def denying_scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(root)):
            return DenyingScandir(real_scandir(path))
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", denying_scandir)

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=1,
            cancel=CancelToken(),
        )
    )
    all_error_paths = [p for batch in batches for p in batch.error_paths]
    total_errors = sum(batch.error_count for batch in batches)
    good_names = {f.name for batch in batches for f in batch.files}

    assert total_errors == 1
    assert all_error_paths == [str(root / "bad.txt")]
    assert str(root) not in all_error_paths
    # 兄弟ファイルは通常通り走査結果に含まれる。
    assert "good.txt" in good_names


def test_walker_excluded_globs_match_name_and_path_case_insensitively(tmp_path) -> None:
    """P12: `excluded_by_rule`のglob判定を、パターンごとの`casefold()`重複計算を
    ループの外へ出すよう変更した際の回帰確認。名前側・パス側どちらの一致も、
    大文字小文字を無視して従来通り働くこと。glob指定が無い場合も何も除外
    されないこと（casefold自体を省略する早期リターンの分岐）を確認する。
    """
    root = tmp_path / "globs"
    (root / "SRC" / "Keep").mkdir(parents=True)
    (root / "SRC" / "Keep" / "keep.txt").touch()
    (root / "SRC" / "Build").mkdir(parents=True)
    (root / "SRC" / "Build" / "output.txt").touch()
    (root / "TEMP.LOG").touch()

    def names(**kwargs):
        batches = list(
            iter_scan_batches(
                [str(root)], excluded_dirs=[], include_hidden=False, workers=4,
                cancel=CancelToken(), **kwargs,
            )
        )
        return {f.name for batch in batches for f in batch.files}

    # 小文字パターンが大文字混じりの実名にも一致すること（名前側）。
    assert "output.txt" not in names(excluded_globs=["*build*"])
    assert "keep.txt" in names(excluded_globs=["*build*"])
    # パス区切りを含むパターンは正規化後のパス（/区切り・小文字化）に一致
    # すること（パス側）。
    assert "output.txt" not in names(excluded_globs=["*src/build/*"])
    # 大文字パターンでも同様に一致すること。
    assert "TEMP.LOG" not in names(excluded_globs=["*.log"])
    # globを指定しなければ何も除外されない（早期リターン分岐）。
    all_names = names(excluded_globs=[])
    assert {"keep.txt", "output.txt", "TEMP.LOG"} <= all_names


def test_walker_uses_configured_parallel_workers(tmp_path, monkeypatch) -> None:
    root = tmp_path / "parallel"
    root.mkdir()
    for index in range(8):
        child = root / f"child_{index}"
        child.mkdir()
        (child / "item.txt").touch()

    real_scandir = walker_module.os.scandir
    lock = threading.Lock()
    active = 0
    max_active = 0

    def delayed_scandir(path="."):
        nonlocal active, max_active
        normalized = os.path.normpath(str(path))
        if os.path.dirname(normalized) == str(root):
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                time.sleep(0.04)
            finally:
                with lock:
                    active -= 1
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", delayed_scandir)
    batches = list(
        iter_scan_batches(
            [str(root)],
            excluded_dirs=[],
            include_hidden=False,
            workers=4,
            cancel=CancelToken(),
        )
    )

    assert max_active >= 2
    assert sum(batch.dir_count for batch in batches) == 9
    assert sum(not hit.is_dir for batch in batches for hit in batch.files) == 8


def test_walker_collapses_overlapping_and_duplicate_logical_roots(tmp_path) -> None:
    parent = tmp_path / "髙﨑①"
    child = parent / "表ソ"
    child.mkdir(parents=True)
    nested = child / "nested.txt"
    nested.touch()
    top = parent / "top.txt"
    top.touch()

    batches = list(
        iter_scan_batches(
            [str(child), str(parent), str(parent) + os.sep],
            excluded_dirs=[],
            include_hidden=False,
            workers=4,
            cancel=CancelToken(),
        )
    )
    paths = [hit.path for batch in batches for hit in batch.files]

    assert paths.count(str(nested)) == 1
    assert paths.count(str(top)) == 1
    assert sum(batch.dir_count for batch in batches) == 2


def test_walker_logical_root_key_does_not_resolve_against_cwd() -> None:
    relative = os.path.join("relative-root", ".")
    expected = os.path.normcase(os.path.normpath(relative))

    assert walker_module._logical_path_key(relative) == expected
    assert walker_module._logical_path_key(relative) != walker_module._logical_path_key(
        os.path.abspath(relative)
    )


def test_walker_keeps_explicit_child_root_excluded_from_parent(tmp_path) -> None:
    parent = tmp_path / "parent"
    child = parent / ".git"
    child.mkdir(parents=True)
    top = parent / "top.txt"
    nested = child / "config.txt"
    top.touch()
    nested.touch()

    batches = list(
        iter_scan_batches(
            [str(parent), str(child)],
            excluded_dirs=[".git"],
            include_hidden=False,
            workers=2,
            cancel=CancelToken(),
        )
    )
    paths = [hit.path for batch in batches for hit in batch.files]

    assert paths.count(str(top)) == 1
    assert paths.count(str(nested)) == 1
    assert sum(batch.dir_count for batch in batches) == 2


def test_physical_alias_spellings_remain_distinct_across_live_and_index(
    tmp_path, monkeypatch
) -> None:
    parent = tmp_path / "logical_parent"
    child = parent / "child"
    alias = tmp_path / "alias_child"
    child.mkdir(parents=True)
    nested = child / "nested.txt"
    nested.touch()

    real_scandir = walker_module.os.scandir

    class AliasedEntry:
        def __init__(self, entry) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = str(alias / entry.name)

        def is_dir(self, *args, **kwargs):
            return self._entry.is_dir(*args, **kwargs)

        def is_file(self, *args, **kwargs):
            return self._entry.is_file(*args, **kwargs)

        def is_symlink(self, *args, **kwargs):
            return self._entry.is_symlink(*args, **kwargs)

        def stat(self, *args, **kwargs):
            return self._entry.stat(*args, **kwargs)

    class AliasedScandir:
        def __init__(self, iterator) -> None:
            self._iterator = iterator

        def __iter__(self):
            return self

        def __next__(self):
            return AliasedEntry(next(self._iterator))

        def close(self) -> None:
            self._iterator.close()

    def aliased_scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(alias)):
            return AliasedScandir(real_scandir(child))
        return real_scandir(path)

    def unexpected_realpath(_path):
        raise AssertionError("logical root ownership must not resolve realpath")

    monkeypatch.setattr(walker_module.os, "scandir", aliased_scandir)
    monkeypatch.setattr(walker_module.os.path, "realpath", unexpected_realpath)

    live_hits: list[FileHit] = []
    live_summary = LiveSearchService().search(
        [str(parent), str(alias)],
        compile_matcher(parse_query("nested").ast),
        ext_filter=None,
        max_results=10,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        cancel=CancelToken(),
        on_batch=live_hits.extend,
        on_progress=lambda _payload: None,
    )
    expected_paths = {str(nested), str(alias / nested.name)}
    assert live_summary.hit_count == 2
    assert {hit.path for hit in live_hits} == expected_paths

    db = tmp_path / "index.sqlite"
    summaries = Indexer(db).refresh(
        [str(parent), str(alias)],
        SearchSettings(),
        IndexSettings(extraction_workers=1, scan_workers=2),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )
    assert [summary.status for summary in summaries] == ["done", "done"]
    index_hits = IndexSearchService(db).search_names(
        parse_query("nested"),
        [str(parent), str(alias)],
        ext_filter=None,
        limit=10,
    )
    assert {hit.path for hit in index_hits} == expected_paths


def test_walker_root_preparation_never_resolves_realpath(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "many_directories"
    root.mkdir()
    for index in range(600):
        (root / f"child_{index}").mkdir()

    def unexpected_realpath(_path):
        raise AssertionError("root preparation must stay lexical")

    monkeypatch.setattr(walker_module.os.path, "realpath", unexpected_realpath)
    batches = list(
        iter_scan_batches(
            [str(root)],
            excluded_dirs=[],
            include_hidden=False,
            workers=4,
            cancel=CancelToken(),
        )
    )

    assert sum(batch.dir_count for batch in batches) == 601


def test_walker_cancellation_does_not_wait_forever_for_blocked_scandir(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "blocked"
    root.mkdir()
    entered = threading.Event()
    release = threading.Event()
    token = CancelToken()
    real_scandir = walker_module.os.scandir
    before_threads = set(threading.enumerate())

    def blocked_scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(root)):
            entered.set()
            release.wait()
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", blocked_scandir)
    batches: list[ScanBatch] = []

    def consume() -> None:
        batches.extend(
            iter_scan_batches(
                [str(root)],
                excluded_dirs=[],
                include_hidden=False,
                workers=1,
                cancel=token,
            )
        )

    consumer = threading.Thread(target=consume, name="walker_test_consumer")
    consumer.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        token.cancel()
        consumer.join(1)
        assert not consumer.is_alive()
        assert time.monotonic() - started < 1

        blocked_workers = [
            thread
            for thread in threading.enumerate()
            if thread not in before_threads and thread.name.startswith("scan_")
        ]
        assert blocked_workers
    finally:
        release.set()

    for thread in blocked_workers:
        thread.join(1)
        assert not thread.is_alive()


def test_walker_start_failure_stops_already_started_threads(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "start_failure"
    root.mkdir()
    real_start = threading.Thread.start
    started_threads: list[threading.Thread] = []
    call_count = 0

    def fail_second_start(thread: threading.Thread) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise RuntimeError("thread start failed")
        real_start(thread)
        started_threads.append(thread)

    with monkeypatch.context() as patch:
        patch.setattr(walker_module.threading.Thread, "start", fail_second_start)
        with pytest.raises(RuntimeError, match="thread start failed"):
            list(
                iter_scan_batches(
                    [str(root)],
                    excluded_dirs=[],
                    include_hidden=False,
                    workers=2,
                    cancel=CancelToken(),
                )
            )

    # The first scan worker started; the second failed and must drive the first
    # one through the common cleanup.
    assert len(started_threads) == 1
    assert all(not thread.is_alive() for thread in started_threads)

    # The failed start and the stopped worker must both return their permits.
    assert sum(
        batch.dir_count
        for batch in iter_scan_batches(
            [str(root)],
            excluded_dirs=[],
            include_hidden=False,
            workers=2,
            cancel=CancelToken(),
        )
    ) == 1


def test_walker_does_not_merge_distinct_sharp_s_roots(tmp_path) -> None:
    sharp_s = tmp_path / "straße"
    plain_ss = tmp_path / "strasse"
    sharp_s.mkdir()
    plain_ss.mkdir()
    first = sharp_s / "first.txt"
    second = plain_ss / "second.txt"
    first.touch()
    second.touch()

    batches = list(
        iter_scan_batches(
            [str(sharp_s), str(plain_ss)],
            excluded_dirs=[],
            include_hidden=False,
            workers=2,
            cancel=CancelToken(),
        )
    )
    paths = {hit.path for batch in batches for hit in batch.files}

    assert {str(first), str(second)} <= paths
    assert sum(batch.dir_count for batch in batches) == 2


def _known_dir_mtimes(batches) -> dict[str, float]:
    """走査結果のディレクトリhitから、P1-a向けの`known_dir_mtimes`を作る。"""
    return {
        hit.path: hit.mtime
        for batch in batches
        for hit in batch.files
        if hit.is_dir
    }


def _wait_for_stable_mtime(paths, *, attempts: int = 40, interval: float = 0.05) -> None:
    """CI実測（Windows）: `os.DirEntry.stat()`（scandir()の列挙時点でOS側に
    キャッシュされた値。`iter_scan_batches`が`known_dir_mtimes`のもとになる
    `FileHit.mtime`を作るときに使う経路）と、独立した`os.stat()`呼び出し
    （`push_directory`が既知mtimeと突き合わせるときに使う経路）は、
    同じディレクトリに対してミリ秒未満のオーダーで**恒久的に**食い違う
    （一時的なsettle待ちでは解決しない。2秒間ポーリングしても一度も
    厳密一致しないことを確認済み）。本番の比較（`walker._mtime_matches`）は
    整数秒への切り捨てで吸収しているため、テストのベースラインも同じ粒度で
    安定するまで待つ（切り捨て後の値は通常すぐ安定するが、ちょうど秒の
    境界をまたいだタイミングだけ保険として数回再試行する）。
    """
    previous = None
    for _ in range(attempts):
        current = []
        for path in paths:
            with os.scandir(path.parent) as it:
                via_scandir = next(
                    (
                        int(entry.stat(follow_symlinks=False).st_mtime)
                        for entry in it
                        if entry.name == path.name
                    ),
                    None,
                )
            current.append((via_scandir, int(path.stat().st_mtime)))
        current = tuple(current)
        if current == previous and all(via_scandir == via_stat for via_scandir, via_stat in current):
            return
        previous = current
        time.sleep(interval)
    raise AssertionError(f"directory mtimes did not settle in time: {list(zip(paths, current, strict=True))}")


def _sleep_past_mtime_granularity() -> None:
    """本番の比較（`walker._mtime_matches`）は整数秒への切り捨てで比較するため、
    「既知mtimeを記録した直後に変更し、変化として検知されるはず」というテストは、
    数msの間隔では同じ整数秒に丸められて「不変」と誤判定されてしまう。次の変更が
    確実に別の整数秒へ入るよう、1秒強スリープしてから変更する。"""
    time.sleep(1.1)


def test_walker_quick_mode_skips_scandir_for_unchanged_known_directories(tmp_path, monkeypatch) -> None:
    """P1-a: mtime不変の既知ディレクトリはscandir()せず丸ごと省略する。"""
    root = tmp_path / "quick"
    a = root / "a"
    b = root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    (a / "x.txt").write_text("x", encoding="utf-8")
    (b / "y.txt").write_text("y", encoding="utf-8")
    _wait_for_stable_mtime([a, b])

    seed = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4, cancel=CancelToken()
        )
    )
    known_dir_mtimes = _known_dir_mtimes(seed)
    assert str(a) in known_dir_mtimes and str(b) in known_dir_mtimes

    scandir_calls: list[str] = []
    real_scandir = walker_module.os.scandir

    def counting_scandir(path="."):
        scandir_calls.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", counting_scandir)
    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4, cancel=CancelToken(),
            known_dir_mtimes=known_dir_mtimes,
        )
    )

    # ルート自身は既知ディレクトリの対象外（files行が無い）なので走査される。
    # a/bはmtime不変のためscandir()されないはずである。
    assert str(root) in scandir_calls
    assert str(a) not in scandir_calls
    assert str(b) not in scandir_calls

    skipped = {path for batch in batches for path in batch.skipped_paths}
    assert skipped == {str(a), str(b)}
    # scandir()していない以上、配下のファイルは今回の結果には一切現れない
    # （これが「内容だけの書き換えは検知されない」という制約そのものである）。
    file_paths = {hit.path for batch in batches for hit in batch.files if not hit.is_dir}
    assert file_paths == set()
    assert sum(batch.dir_count for batch in batches) == 3  # root + a + b


def test_walker_quick_mode_falls_back_to_full_scan_when_a_known_directory_changed(tmp_path) -> None:
    """既知mtimeと一致しなければ、通常通りscandir()して差分を検知する。"""
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    (a / "x.txt").write_text("x", encoding="utf-8")
    _wait_for_stable_mtime([a])

    seed = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=2, cancel=CancelToken()
        )
    )
    stale_known = _known_dir_mtimes(seed)

    # aへ新規ファイルを追加し、aディレクトリ自身のmtimeを変える。
    _sleep_past_mtime_granularity()
    (a / "new.txt").write_text("new", encoding="utf-8")

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=2, cancel=CancelToken(),
            known_dir_mtimes=stale_known,
        )
    )
    skipped = {path for batch in batches for path in batch.skipped_paths}
    assert skipped == set()
    file_names = {hit.name for batch in batches for hit in batch.files if not hit.is_dir}
    assert file_names == {"x.txt", "new.txt"}


def test_walker_quick_mode_rechecks_nested_known_directories_independently(tmp_path) -> None:
    """親が省略対象でも、既知の子ディレクトリは自分自身のmtimeで個別に判定する。"""
    root = tmp_path / "quick"
    a = root / "a"
    a1 = a / "a1"
    b = root / "b"
    a1.mkdir(parents=True)
    b.mkdir()
    (a1 / "deep.txt").write_text("deep", encoding="utf-8")
    (b / "y.txt").write_text("y", encoding="utf-8")
    _wait_for_stable_mtime([a, a1, b])

    seed = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4, cancel=CancelToken()
        )
    )
    known_dir_mtimes = _known_dir_mtimes(seed)
    assert {str(a), str(a1), str(b)} <= known_dir_mtimes.keys()

    # bだけ、直下に新規ファイルを追加してmtimeを変える。a/a1は不変のまま。
    _sleep_past_mtime_granularity()
    (b / "new.txt").write_text("new", encoding="utf-8")

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=4, cancel=CancelToken(),
            known_dir_mtimes=known_dir_mtimes,
        )
    )
    skipped = {path for batch in batches for path in batch.skipped_paths}
    # a・a1はそれぞれ個別にmtime判定され、どちらも省略される。
    assert skipped == {str(a), str(a1)}
    file_names = {hit.name for batch in batches for hit in batch.files if not hit.is_dir}
    # bは変化を検知してフル走査され、新旧どちらのファイルも見つかる。
    assert file_names == {"y.txt", "new.txt"}


def test_temp_capacity_guard_reports_low_disk_space(monkeypatch) -> None:
    class _Cursor:
        def __init__(self, value: int) -> None:
            self.value = value

        def fetchone(self):
            return (self.value,)

    class _Connection:
        def execute(self, sql: str):
            if sql == "PRAGMA temp.page_count":
                return _Cursor(100_000)
            if sql == "PRAGMA temp.page_size":
                return _Cursor(4096)
            raise AssertionError(sql)

    monkeypatch.setattr(
        indexer_module.shutil,
        "disk_usage",
        lambda _path: type("_Usage", (), {"free": 64 * 1024 * 1024})(),
    )

    with pytest.raises(OSError, match="一時領域が不足"):
        indexer_module._ensure_temp_capacity(_Connection())


def test_snapshot_pipeline_uses_capacity_guard(tmp_path, monkeypatch) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "entry.txt").write_text("entry", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    locations = []

    def record_guard(_conn, *, location=None) -> None:
        locations.append(location)

    monkeypatch.setattr(indexer_module, "_ensure_temp_capacity", record_guard)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1, scan_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert summary.status == "done"
    # P5（`_prepare_rename_candidates`）はTEMP表自体の使用量を`PRAGMA temp.*`
    # 経由で見るため`location`無しで呼ぶ（`_apply_scan_entries`の保護分岐にある
    # 既存の`_ensure_temp_capacity(conn)`と同じ形）。ここでは、使い捨て
    # スナップショットへの書き込み（`_scan_to_snapshot`のflush）が、その
    # ファイル自身の場所付きでガードされることだけを確かめる。
    snapshot_flush_locations = [loc for loc in locations if loc is not None]
    assert snapshot_flush_locations


def test_skipped_content_keeps_root_incomplete(tmp_path, monkeypatch) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "unsupported.foo").write_text("ignored", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    def skipped_batch(items, _max_bytes):
        return [
            (file_id, mtime, indexer_module.extractors.STATUS_SKIPPED, None, None)
            for file_id, _path, _ext, mtime in items
        ]

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", skipped_batch)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(content_extensions=["foo"], extraction_workers=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert summary.status == "done"
    assert summary.content_complete is False
    assert Indexer(db).incomplete_content_roots([str(root)]) == {str(root)}


def _age_dirs(paths, *, seconds_ago: float = 120.0) -> None:
    """ディレクトリの mtime を過去へずらす。クイック更新は「前回の走査開始から
    `_QUICK_UPDATE_RACY_WINDOW_SECONDS` 以内の mtime」を既知に含めない（同一
    タイムスタンプ粒度内の二重変更対策）ため、作った直後のディレクトリを
    省略対象として試すには、実運用と同じく十分古い mtime にしておく必要がある。
    """
    stamp = time.time() - seconds_ago
    for path in paths:
        os.utime(path, (stamp, stamp))
    _wait_for_stable_mtime(paths)


def _quick_refresh(db, root, *, quick_update: bool, search_settings=None, verify_content_hashes=False):
    return Indexer(db).refresh(
        [str(root)],
        search_settings or SearchSettings(),
        IndexSettings(
            extraction_workers=1, scan_workers=4,
            quick_update=quick_update, verify_content_hashes=verify_content_hashes,
        ),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]


def test_quick_update_skips_rescanning_an_unchanged_subtree(tmp_path, monkeypatch) -> None:
    """P1-a: mtime不変のサブツリーは再走査を省略しつつ、変化した側は正しく検知する。"""
    root = tmp_path / "quick"
    a = root / "a"
    b = root / "b"
    a.mkdir(parents=True)
    b.mkdir()
    (a / "x.txt").write_text("x", encoding="utf-8")
    (b / "y.txt").write_text("y", encoding="utf-8")
    _age_dirs([a, b])
    db = tmp_path / "index.sqlite"

    first = _quick_refresh(db, root, quick_update=True)
    assert first.status == "done"
    assert first.skipped_count == 0  # 初回は既知ディレクトリが無いので省略なし

    (b / "new.txt").write_text("new", encoding="utf-8")

    scandir_calls: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path=".", *args, **kwargs):
        scandir_calls.append(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", counting_scandir)
    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    assert str(a) not in scandir_calls
    assert second.skipped_count == 1
    assert "クイック更新" in second.message
    # 走査した件数ではなく、省略したサブツリーを含む公開済みの実数を報告する
    # （a, b, x.txt, y.txt, new.txt）。
    assert second.file_count == 5

    service = IndexSearchService(db)
    assert {h.name for h in service.search_names(
        parse_query("txt"), [str(root)], ext_filter=None, limit=10
    )} == {"x.txt", "y.txt", "new.txt"}


def _indexed_paths(db) -> list[str]:
    conn = open_connection(db)
    try:
        return sorted(str(row["path"]) for row in conn.execute("SELECT path FROM files"))
    finally:
        conn.close()


def _make_link_tree(tmp_path):
    """root/a/{f.txt, link -> outside}。outside/deep の中は索引に入ってはいけない。"""
    root = tmp_path / "quick"
    a = root / "a"
    outside = tmp_path / "outside"
    a.mkdir(parents=True)
    (outside / "deep").mkdir(parents=True)
    for index in range(3):
        (outside / "deep" / f"secret{index}.txt").write_text("x", encoding="utf-8")
    (a / "f.txt").write_text("f", encoding="utf-8")
    link = a / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"this environment cannot create a directory symlink: {exc}")
    # リンク自身の mtime も、窓の外（過去）にそろえる。親 a が不変なら a は省略される。
    stamp = time.time() - 120.0
    if os.utime in os.supports_follow_symlinks:
        os.utime(link, (stamp, stamp), follow_symlinks=False)
    else:
        # Windows など、リンク自身の時刻を変えられない環境では、リンク先を過去にして、
        # `os.stat(link)`（先をたどる）とリンク自身の mtime を食い違わせる（旧実装の誤りが出る条件）。
        _age_dirs([outside], seconds_ago=600.0)
    _age_dirs([a, root])
    return root, a, link, outside


@pytest.mark.parametrize("quick_update", [True, False])
@pytest.mark.parametrize("exclude_link", [False, True])
def test_quick_update_never_follows_a_directory_symlink_under_a_skipped_parent(
    tmp_path, quick_update, exclude_link
) -> None:
    """Q-39/R3: 省略した親の下の既知のリンクは、リンク先をたどって走査しない。

    予約された子は `os.stat(path)`（リンク先をたどる）で mtime を読むため、記録済みの
    リンク自身の mtime と食い違い、`os.scandir` でリンク先（ルート外）を索引に取り込んでいた。
    """
    root, a, link, outside = _make_link_tree(tmp_path)
    settings = SearchSettings(excluded_dirs=["link"] if exclude_link else [])
    db = tmp_path / "index.sqlite"

    for _round in range(3):
        summary = _quick_refresh(db, root, quick_update=quick_update, search_settings=settings)
        assert summary.status == "done"
        paths = _indexed_paths(db)
        leaked = [path for path in paths if str(outside) in path or f"{link}{os.sep}" in path]
        assert leaked == [], f"{_round + 1}回目: リンク先の中身を索引へ取り込んだ: {leaked}"

    expected_link_row = [] if exclude_link else [str(link)]
    assert paths == sorted([str(a), str(a / "f.txt"), *expected_link_row])


@pytest.mark.parametrize("exclude_link", [False, True])
def test_quick_update_does_not_enter_a_junction_under_a_skipped_parent(
    tmp_path, monkeypatch, exclude_link
) -> None:
    """Q-39/R3: Windows のジャンクション（`st_reparse_tag` が MOUNT_POINT）も同じ扱い。

    Linux ではジャンクションを作れないため、実ディレクトリ `junc` を、`lstat` はジャンクション
    （再解析タグ付き）、`stat` はリンク先（別の mtime）を返すものとして扱う。実機では未確認。
    """
    root = tmp_path / "quick"
    a = root / "a"
    junc = a / "junc"
    junc.mkdir(parents=True)
    (a / "f.txt").write_text("f", encoding="utf-8")
    (junc / "inside.txt").write_text("i", encoding="utf-8")
    _age_dirs([junc, a, root])
    settings = SearchSettings(excluded_dirs=["junc"] if exclude_link else [])
    db = tmp_path / "index.sqlite"
    # 1回目の完全走査は、`junc` を「中へ入らないリンクらしきエントリ」として登録する（P9）。
    monkeypatch.setattr(walker_module, "_is_cycle_risk", lambda entry: entry.name == "junc")
    assert _quick_refresh(db, root, quick_update=True, search_settings=settings).status == "done"

    real_stat, real_lstat = os.stat, os.lstat

    def stat(path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if str(path) == str(junc):  # ジャンクションの stat はリンク先を返す（mtime が異なる）
            return types.SimpleNamespace(st_mode=result.st_mode, st_mtime=result.st_mtime + 500.0)
        return result

    def lstat(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)
        if str(path) == str(junc):
            return types.SimpleNamespace(
                st_mode=result.st_mode,
                st_mtime=result.st_mtime,
                st_reparse_tag=walker_module._REPARSE_TAG_MOUNT_POINT,
            )
        return result

    monkeypatch.setattr(os, "stat", stat)
    monkeypatch.setattr(os, "lstat", lstat)
    try:
        summary = _quick_refresh(db, root, quick_update=True, search_settings=settings)
    finally:
        monkeypatch.undo()

    assert summary.status == "done"
    paths = _indexed_paths(db)
    assert str(junc / "inside.txt") not in paths, "ジャンクションの中へ入った"
    assert (str(junc) in paths) is (not exclude_link)


def test_link_or_junction_classification_of_a_stat_result() -> None:
    import stat as stat_module
    from types import SimpleNamespace

    is_link = walker_module._is_link_or_junction_stat
    directory = stat_module.S_IFDIR | 0o755
    assert is_link(SimpleNamespace(st_mode=stat_module.S_IFLNK | 0o777)) is True
    assert is_link(
        SimpleNamespace(st_mode=directory, st_reparse_tag=walker_module._REPARSE_TAG_MOUNT_POINT)
    ) is True
    assert is_link(
        SimpleNamespace(st_mode=directory, st_reparse_tag=walker_module._REPARSE_TAG_SYMLINK)
    ) is True
    assert is_link(SimpleNamespace(st_mode=directory, st_reparse_tag=0x80000017)) is False  # 別の再解析点
    assert is_link(SimpleNamespace(st_mode=directory)) is False


def test_quick_update_still_deletes_removed_files_outside_a_skipped_directory(tmp_path, monkeypatch) -> None:
    """省略対象のディレクトリ保護が、無関係な場所の削除まで止めてしまわないことを確認する。"""
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    (a / "x.txt").write_text("x", encoding="utf-8")
    old = root / "old.txt"
    old.write_text("old", encoding="utf-8")
    _age_dirs([a])
    db = tmp_path / "index.sqlite"

    assert _quick_refresh(db, root, quick_update=True).status == "done"
    old.unlink()

    real_scandir = os.scandir
    scandir_calls: list[str] = []

    def counting_scandir(path=".", *args, **kwargs):
        scandir_calls.append(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", counting_scandir)
    summary = _quick_refresh(db, root, quick_update=True)

    assert summary.status == "done"
    assert str(a) not in scandir_calls  # aは省略されている
    service = IndexSearchService(db)
    assert service.search_names(parse_query("old"), [str(root)], ext_filter=None, limit=10) == []
    assert [h.name for h in service.search_names(
        parse_query("x.txt"), [str(root)], ext_filter=None, limit=10
    )] == ["x.txt"]


def test_quick_update_does_not_detect_an_in_place_content_edit(tmp_path) -> None:
    """P1-a既知の制約: ディレクトリ自身のmtimeが変わらない限り、既存ファイルの
    内容・サイズ・mtimeだけの書き換えはクイック更新で検知されない。フル更新
    （quick_update=False）では従来通り検知できることも合わせて確認する。
    """
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    note = a / "note.txt"
    note.write_text("old content", encoding="utf-8")
    _age_dirs([a])
    db = tmp_path / "index.sqlite"

    assert _quick_refresh(db, root, quick_update=False).status == "done"
    conn = open_connection(db)
    try:
        before = conn.execute("SELECT mtime, size FROM files WHERE path=?", (str(note),)).fetchone()
    finally:
        conn.close()

    # aディレクトリ直下の名前構成（追加・削除・リネーム）は変えず、既存ファイルの
    # 内容とサイズだけを書き換える。aのmtime自体は変化しないはずである。
    note.write_text("brand new content, a different length entirely", encoding="utf-8")
    os.utime(note, (time.time() + 5, time.time() + 5))

    quick = _quick_refresh(db, root, quick_update=True)
    assert quick.status == "done"
    assert quick.skipped_count == 1
    conn = open_connection(db)
    try:
        after_quick = conn.execute("SELECT mtime, size FROM files WHERE path=?", (str(note),)).fetchone()
    finally:
        conn.close()
    # 制約通り、クイック更新では検知されず旧いmtime/sizeのまま残る。
    assert after_quick["mtime"] == before["mtime"]
    assert after_quick["size"] == before["size"]

    full = _quick_refresh(db, root, quick_update=False)
    assert full.status == "done"
    conn = open_connection(db)
    try:
        after_full = conn.execute("SELECT mtime, size FROM files WHERE path=?", (str(note),)).fetchone()
    finally:
        conn.close()
    # フル更新は従来通り検知し、正しい値へ追いつく。
    assert after_full["mtime"] != before["mtime"]
    assert after_full["size"] != before["size"]


def test_walker_quick_mode_inline_children_of_a_skipped_parent_are_still_enumerated(tmp_path) -> None:
    """省略した親の既知の子がタスクキューに入りきらず、その場で開かれた場合でも、
    変化していた子の中身は必ず列挙される（スタックに積んだまま捨てない）。"""
    root = tmp_path / "quick"
    parent = root / "p"
    children = [parent / f"c{i}" for i in range(6)]  # workers=1 のキュー上限 4 を超える数
    for child in children:
        child.mkdir(parents=True)
        (child / "old.txt").write_text("old", encoding="utf-8")
    _wait_for_stable_mtime([parent, *children])

    seed = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=1, cancel=CancelToken()
        )
    )
    known_dir_mtimes = _known_dir_mtimes(seed)
    assert {str(parent), *(str(c) for c in children)} <= known_dir_mtimes.keys()

    # 親 p は不変のまま、全ての子に新規ファイルを追加して子だけ変化させる。
    _sleep_past_mtime_granularity()
    for child in children:
        (child / "new.txt").write_text("new", encoding="utf-8")

    batches = list(
        iter_scan_batches(
            [str(root)], excluded_dirs=[], include_hidden=False, workers=1, cancel=CancelToken(),
            known_dir_mtimes=known_dir_mtimes,
        )
    )
    skipped = {path for batch in batches for path in batch.skipped_paths}
    assert skipped == {str(parent)}
    new_files = {hit.path for batch in batches for hit in batch.files if hit.name == "new.txt"}
    assert new_files == {str(child / "new.txt") for child in children}
    # 省略した親から予約された子は自分自身の行も更新する（次回は省略へ戻れるように）。
    dir_hits = {hit.path: hit.mtime for batch in batches for hit in batch.files if hit.is_dir}
    for child in children:
        assert dir_hits[str(child)] == child.stat().st_mtime


def test_quick_update_is_not_used_after_a_partial_scan(tmp_path, monkeypatch) -> None:
    """前回の走査で開けなかったディレクトリは行と mtime を持っているため、そのまま
    既知扱いにすると永久に省略される。前回が不完全なら完全走査へ戻す。"""
    root = tmp_path / "quick"
    a = root / "a"
    blocked = root / "blocked"
    a.mkdir(parents=True)
    blocked.mkdir()
    (a / "x.txt").write_text("x", encoding="utf-8")
    (blocked / "secret.txt").write_text("secret", encoding="utf-8")
    _age_dirs([a, blocked])
    db = tmp_path / "index.sqlite"

    _deny_scandir(monkeypatch, blocked)
    first = _quick_refresh(db, root, quick_update=True)
    assert first.status == "done" and first.error_count == 1
    monkeypatch.undo()

    second = _quick_refresh(db, root, quick_update=True)
    assert second.status == "done"
    assert second.skipped_count == 0
    hits = IndexSearchService(db).search_names(parse_query("secret"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["secret.txt"]


def test_quick_update_falls_back_to_a_full_scan_when_scan_settings_change(tmp_path) -> None:
    """除外設定を変えた直後の更新は、省略したサブツリーに新しい規則を適用できない
    ため完全走査にする。設定が同じままなら次回は再び省略できる。"""
    root = tmp_path / "quick"
    proj = root / "proj"
    vendor = proj / "vendor"
    vendor.mkdir(parents=True)
    (proj / "main.txt").write_text("main", encoding="utf-8")
    (vendor / "dep.js").write_text("dep", encoding="utf-8")
    _age_dirs([proj, vendor])
    db = tmp_path / "index.sqlite"
    service = IndexSearchService(db)

    assert _quick_refresh(db, root, quick_update=True).status == "done"
    hits = service.search_names(parse_query("dep"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["dep.js"]

    excluding_vendor = SearchSettings(excluded_dirs=[*SearchSettings().excluded_dirs, "vendor"])
    second = _quick_refresh(db, root, quick_update=True, search_settings=excluding_vendor)
    assert second.status == "done"
    assert second.skipped_count == 0
    assert service.search_names(parse_query("dep"), [str(root)], ext_filter=None, limit=10) == []

    third = _quick_refresh(db, root, quick_update=True, search_settings=excluding_vendor)
    assert third.status == "done"
    assert third.skipped_count == 1  # proj のみ（vendor は除外済みで行が無い）


def test_quick_update_re_enumerates_directories_changed_near_the_previous_scan_start(tmp_path) -> None:
    """走査がディレクトリを読んだ直後、同じタイムスタンプ粒度の中でもう一度
    変更されると mtime が変わらない。前回の走査開始時刻に近い mtime の
    ディレクトリは既知に含めず、必ず列挙し直す。"""
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    (a / "x.txt").write_text("x", encoding="utf-8")
    _wait_for_stable_mtime([a])  # 意図的に古くしない: 走査開始の直前に変更された状態
    db = tmp_path / "index.sqlite"

    assert _quick_refresh(db, root, quick_update=True).status == "done"
    conn = open_connection(db)
    try:
        recorded = conn.execute("SELECT mtime FROM files WHERE path=?", (str(a),)).fetchone()["mtime"]
    finally:
        conn.close()

    # 同一粒度内の二重変更を再現: ファイルを追加した後、mtime を記録値へ戻す。
    (a / "new.txt").write_text("new", encoding="utf-8")
    os.utime(a, (recorded, recorded))
    _wait_for_stable_mtime([a])

    second = _quick_refresh(db, root, quick_update=True)
    assert second.status == "done"
    assert second.skipped_count == 0
    hits = IndexSearchService(db).search_names(parse_query("new"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["new.txt"]


def test_quick_update_updates_a_rescanned_child_row_so_it_is_skipped_next_time(tmp_path, monkeypatch) -> None:
    """省略した親の下で変化した子は、親の列挙による行更新を受けない。再走査時に
    自分の行を更新しておかないと、次回以降も毎回不一致で完全走査になる。"""
    root = tmp_path / "quick"
    a = root / "a"
    a1 = a / "a1"
    a1.mkdir(parents=True)
    (a1 / "deep.txt").write_text("deep", encoding="utf-8")
    _age_dirs([a, a1])
    db = tmp_path / "index.sqlite"

    assert _quick_refresh(db, root, quick_update=True).status == "done"

    (a1 / "new.txt").write_text("new", encoding="utf-8")
    _age_dirs([a1], seconds_ago=100.0)  # 記録値（-120秒）とは違い、かつ窓の外の mtime

    second = _quick_refresh(db, root, quick_update=True)
    assert second.status == "done"
    assert second.skipped_count == 1  # a は省略、a1 は再走査
    hits = IndexSearchService(db).search_names(parse_query("new"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["new.txt"]

    scandir_calls: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path=".", *args, **kwargs):
        scandir_calls.append(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", counting_scandir)
    third = _quick_refresh(db, root, quick_update=True)
    assert third.status == "done"
    assert third.skipped_count == 2  # a も a1 も省略へ戻る
    assert str(a1) not in scandir_calls


def test_quick_update_is_disabled_while_content_hash_verification_is_on(tmp_path, monkeypatch) -> None:
    """ハッシュ検証は「mtime/サイズ不変の内容差し替え」を拾うための設定なので、
    配下を読まないクイック更新とは両立しない。両方オンならクイック更新を使わない。"""
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    (a / "x.txt").write_text("x", encoding="utf-8")
    _age_dirs([a])
    db = tmp_path / "index.sqlite"

    assert _quick_refresh(db, root, quick_update=True, verify_content_hashes=True).status == "done"

    scandir_calls: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path=".", *args, **kwargs):
        scandir_calls.append(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", counting_scandir)
    second = _quick_refresh(db, root, quick_update=True, verify_content_hashes=True)
    assert second.status == "done"
    assert second.skipped_count == 0
    assert str(a) in scandir_calls


# --------------------------------------------------------------------------- P1 (`Q-36`)
# P1: クイック更新（`D-52`）で無変更のまま
# 更新すると、`_apply_scan_entries`の削除判定（`substr()`付き相関サブクエリで
# 保護パスの表をエントリ毎にSCAN）が削除候補×保護パス件数の二乗コストになり、
# 実用規模で使えなかった。`Indexer._protect_scan_subtrees`が`files`の
# `(root_id, path)`索引の範囲検索で保護file_idを先に集め、DELETEはその
# 補集合（`NOT IN`）にする現在の実装を、(a)差分・(c)実行計画・(d)規模・
# (f)中断の4方向で固定する。

# 走査失敗のパスはサブツリー全体、省略したパスは自身と直下の行だけを守る（R4、`D-59`）。
# 後者の「直下」は`p1_dirname()`（テストが区切りに合わせて登録する Python の`dirname`）で求める。
_P1_OLD_DELETE_SQL = (
    "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
    "(SELECT 1 FROM scan_entries s WHERE s.path=files.path) "
    "AND NOT EXISTS (SELECT 1 FROM scan_error_paths e WHERE "
    "files.path=e.path OR (substr(files.path, 1, length(e.path))=e.path "
    "AND substr(files.path, length(e.path)+1, 1) IN ('/', '\\'))) "
    "AND NOT EXISTS (SELECT 1 FROM scan_skipped_paths k WHERE "
    "files.path=k.path OR p1_dirname(files.path)=k.path) "
)

_P1_NAME_POOL = [
    "a", "bc", "深い", "外字\ue000", "あ", "b]", "b0", "NUL",
    "name with space", "CP932漢字", "\U0010ffff",
]


def _p1_seed_scan_db(conn, root_id: int, paths: list[str]) -> None:
    conn.execute("DELETE FROM files WHERE root_id=?", (root_id,))
    conn.execute("DELETE FROM scan_entries")
    conn.execute("DELETE FROM scan_error_paths")
    conn.execute("DELETE FROM scan_skipped_paths")
    conn.executemany(
        "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
        "VALUES (?, ?, ?, '', 0, 1.0, 0)",
        [(root_id, path, path.lower()) for path in paths],
    )


def _p1_make_scan_db(tmp_path, name: str):
    db = tmp_path / name
    conn = open_connection(db)
    root_id = conn.execute("INSERT INTO roots(path) VALUES('/p1')").lastrowid
    conn.execute("CREATE TEMP TABLE scan_entries(path TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.execute("CREATE TEMP TABLE scan_error_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.execute("CREATE TEMP TABLE scan_skipped_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.commit()
    return conn, root_id


def _p1_random_tree(rng: random.Random, sep: str):
    """走査結果・保護パス（失敗/省略）・削除候補が混ざった合成木を1件作る。"""
    root = f"C:{sep}root"
    dirs = [root]
    paths: list[str] = []
    for _ in range(rng.randint(2, 6)):
        parent = rng.choice(dirs)
        name = rng.choice(_P1_NAME_POOL) + str(rng.randint(0, 999))
        child = parent + sep + name
        dirs.append(child)
        paths.append(child)
        for _ in range(rng.randint(0, 4)):
            fname = rng.choice(_P1_NAME_POOL) + str(rng.randint(0, 999)) + ".txt"
            paths.append(child + sep + fname)
    # 区切りが無い前方一致（`...\b` vs `...\bc`）・隣接コードポイントの境界事例
    for d in list(dirs):
        if rng.random() < 0.5:
            paths.append(d + "c")
            paths.append(d + ("]" if sep == "\\" else "0"))
    paths = list(dict.fromkeys(paths))
    rng.shuffle(paths)

    protected_roots = set(rng.sample(dirs, k=min(len(dirs), rng.randint(0, 2))))
    error_roots = (
        set(rng.sample(sorted(protected_roots), k=rng.randint(0, len(protected_roots))))
        if protected_roots
        else set()
    )
    skipped_roots = protected_roots - error_roots

    def under(path: str, proot: str) -> bool:
        return path == proot or path.startswith(proot + sep)

    scan_entries: list[str] = []
    for path in paths:
        is_protected = any(under(path, p) for p in protected_roots)
        in_scan = rng.random() < 0.5
        # それ以外（保護されておらず走査結果にも無い）は削除候補のまま
        if (in_scan and not is_protected) or (is_protected and rng.random() < 0.3):
            scan_entries.append(path)
    return paths, scan_entries, sorted(error_roots), sorted(skipped_roots)


def test_p1_new_delete_matches_old_substr_logic_across_random_trees(tmp_path, monkeypatch) -> None:
    """P1 (A0/(a)): 保護TEMP表+NOT INの新しい削除判定が、旧substr()判定と
    完全に同じ削除集合になることを、乱数生成した合成木150件（区切り\\・/の
    両方、境界事例、CP932/外字/全角/末尾に近いパスを含む）で確かめる。"""
    old_conn, old_root = _p1_make_scan_db(tmp_path, "p1_old.sqlite")
    new_conn, new_root = _p1_make_scan_db(tmp_path, "p1_new.sqlite")
    indexer = Indexer(Path("unused.sqlite"))
    rng = random.Random(20260927)
    mismatches = []
    try:
        for i in range(150):
            sep = "\\" if i % 2 == 0 else "/"
            dirname = ntpath.dirname if sep == "\\" else posixpath.dirname
            old_conn.create_function("p1_dirname", 1, dirname)
            monkeypatch.setattr(
                indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/") if sep == "\\" else ("/",)
            )
            paths, scan_entries, error_paths, skipped_paths = _p1_random_tree(rng, sep)
            for conn, root_id in ((old_conn, old_root), (new_conn, new_root)):
                _p1_seed_scan_db(conn, root_id, paths)
                conn.executemany("INSERT INTO scan_entries VALUES(?)", [(p,) for p in scan_entries])
                conn.executemany("INSERT INTO scan_error_paths VALUES(?)", [(p,) for p in error_paths])
                conn.executemany("INSERT INTO scan_skipped_paths VALUES(?)", [(p,) for p in skipped_paths])
                conn.commit()

            old_conn.execute(_P1_OLD_DELETE_SQL, (old_root,))
            indexer._protect_scan_subtrees(new_conn, new_root, CancelToken())
            new_conn.execute(
                "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
                "(SELECT 1 FROM scan_entries s WHERE s.path=files.path) "
                "AND file_id NOT IN (SELECT file_id FROM scan_protected)",
                (new_root,),
            )
            new_conn.execute("DROP TABLE IF EXISTS scan_protected")

            old_remaining = {r[0] for r in old_conn.execute(
                "SELECT path FROM files WHERE root_id=?", (old_root,)
            )}
            new_remaining = {r[0] for r in new_conn.execute(
                "SELECT path FROM files WHERE root_id=?", (new_root,)
            )}
            if old_remaining != new_remaining:
                mismatches.append((i, sep, old_remaining ^ new_remaining))
        assert not mismatches, f"{len(mismatches)}/150 件で削除集合が一致しなかった: {mismatches[:3]}"
    finally:
        old_conn.close()
        new_conn.close()


class _PlanCheckingConn:
    """P1 (A0/(c)): 実装（`_protect_scan_subtrees`）が実際に発行する各SQL文を、
    実行の直前に`EXPLAIN QUERY PLAN`で検査してから本来の`execute`へ委譲する。
    テストが独自に書き写したSQLではなく、実装が本当に発行した文そのものを
    検査するため、実装を壊しても検出できる。"""

    def __init__(self, real, plans: list[str]) -> None:
        self._real = real
        self._plans = plans

    def execute(self, sql, params=()):
        stripped = sql.strip().upper()
        if stripped.startswith(("INSERT", "DELETE")) and "?" in sql:
            plan = " | ".join(
                str(row[3]) for row in self._real.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self._plans.append(plan)
        return self._real.execute(sql, params)


def test_p1_delete_query_plan_never_scans_files_table(tmp_path) -> None:
    """P1 (A0/(c)): 実装が発行する保護表への各INSERTと最終DELETEが、`files`
    （削除候補になり得る唯一の大きい表）を相関サブクエリの中でSCANしない
    （索引探索のみ）ことを、実装が実際に発行したSQL文そのもので確かめる。"""
    conn, root_id = _p1_make_scan_db(tmp_path, "p1_plan.sqlite")
    indexer = Indexer(Path("unused.sqlite"))
    try:
        _p1_seed_scan_db(conn, root_id, ["C:\\a\\b", "C:\\a\\b\\x.txt", "C:\\a\\bc"])
        conn.execute("INSERT INTO scan_error_paths VALUES('C:\\a\\b')")
        conn.commit()

        plans: list[str] = []
        indexer._protect_scan_subtrees(_PlanCheckingConn(conn, plans), root_id, CancelToken())
        delete_stmt = (
            "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
            "(SELECT 1 FROM scan_entries s WHERE s.path=files.path) "
            "AND file_id NOT IN (SELECT file_id FROM scan_protected)"
        )
        _PlanCheckingConn(conn, plans).execute(delete_stmt, (root_id,))
        conn.execute("DROP TABLE IF EXISTS scan_protected")

        # 保護INSERT4件（走査失敗3文＋省略の自身1文。省略が無いので直下の行の文は出ない。R4）+ 最終DELETE1件
        assert len(plans) == 5
        for plan in plans:
            assert "SCAN f " not in plan and not plan.startswith("SCAN f") and "SCAN files" not in plan, (
                f"filesの全表走査が計画に含まれる: {plan!r}"
            )
    finally:
        conn.close()


def _p5_make_scan_db(tmp_path, name: str):
    db = tmp_path / name
    conn = open_connection(db)
    root_id = conn.execute("INSERT INTO roots(path) VALUES('/p5')").lastrowid
    conn.execute(
        "CREATE TEMP TABLE scan_entries(path TEXT PRIMARY KEY, name_lower TEXT NOT NULL, "
        "ext TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, "
        "is_dir INTEGER NOT NULL, content_hash TEXT) WITHOUT ROWID"
    )
    conn.execute("CREATE TEMP TABLE scan_error_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.execute("CREATE TEMP TABLE scan_skipped_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.commit()
    return conn, root_id


def test_p5_rename_candidate_queries_never_scan_files_table(tmp_path) -> None:
    """P5 (A0/S2): `_prepare_rename_candidates`/`_carry_over_renamed_files`が
    発行する新規候補・消える候補の収集は、駆動表（`scan_entries`/`files`の
    どちらか一方）を1回SCANするのは避けられないが、相関サブクエリ側で参照する
    もう一方の表（索引規模に比例して大きくなり得る`files`）は索引探索のみで
    解決され、SCANしないことを、実装が実際に発行したSQL文そのもので確かめる。"""
    conn, root_id = _p5_make_scan_db(tmp_path, "p5_plan.sqlite")
    indexer = Indexer(Path("unused.sqlite"))
    try:
        conn.execute(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES (?, '/root/old/doc.txt', 'doc.txt', '', 100, 12345.0, 0)",
            (root_id,),
        )
        conn.commit()
        conn.execute(
            "INSERT INTO scan_entries VALUES ('/root/new/doc.txt', 'doc.txt', '', 100, 12345.0, 0, NULL)"
        )
        conn.commit()

        plans: list[str] = []
        wrapped = _PlanCheckingConn(conn, plans)
        has_candidates = indexer._prepare_rename_candidates(wrapped, root_id, CancelToken())
        assert has_candidates
        indexer._carry_over_renamed_files(wrapped, root_id, CancelToken(), protected=False)

        assert plans, "検査対象のINSERT文が1件も記録されなかった"
        for plan in plans:
            assert "SCAN files" not in plan and "SCAN f " not in plan, (
                f"filesの全表走査が計画に含まれる: {plan!r}"
            )
    finally:
        conn.close()


def test_p1_delete_scales_near_linearly_with_protected_directory_count(tmp_path) -> None:
    """P1 (A0/(d)): 保護ディレクトリ数を倍にしても処理量が二乗（4倍）で
    増えず、線形に近い（2.5倍以下）ことを確かめる。旧実装は202K行/2,000dirで
    27.5秒（1,000dir比で約4倍）だった。

    実時間の比は CI の速さの揺れだけで上限を超えることがあるため、SQLite が実行した
    命令数で比べる（同じデータなら毎回同じ値になる）。"""
    indexer = Indexer(Path("unused.sqlite"))
    files_per_dir = 100
    steps_per_call = 1000

    def build_and_count_steps(n_dirs: int) -> int:
        calls = 0

        def count() -> int:
            nonlocal calls
            calls += 1
            return 0  # 0 以外を返すと SQLite が文を中止する

        conn, root_id = _p1_make_scan_db(tmp_path, f"p1_scale_{n_dirs}.sqlite")
        try:
            root = "C:\\data\\root"
            dirs = [f"{root}\\d{i:05d}" for i in range(n_dirs)]
            files = [f"{d}\\f{j:04d}.txt" for d in dirs for j in range(files_per_dir)]
            _p1_seed_scan_db(conn, root_id, dirs + files)
            conn.executemany("INSERT INTO scan_entries VALUES(?)", [(d,) for d in dirs])
            conn.executemany("INSERT INTO scan_skipped_paths VALUES(?)", [(d,) for d in dirs])
            conn.commit()
            conn.set_progress_handler(count, steps_per_call)
            indexer._protect_scan_subtrees(conn, root_id, CancelToken())
            conn.execute(
                "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
                "(SELECT 1 FROM scan_entries s WHERE s.path=files.path) "
                "AND file_id NOT IN (SELECT file_id FROM scan_protected)",
                (root_id,),
            )
            return calls * steps_per_call
        finally:
            conn.close()

    small = build_and_count_steps(1000)
    large = build_and_count_steps(2000)
    # 全行を少なくとも1回は読むので、これより少なければ命令数を数えられていない
    assert small >= 1000 * files_per_dir and large >= 2000 * files_per_dir, (small, large)
    ratio = large / small
    assert ratio <= 2.5, (
        f"1,000dir->2,000dirで{ratio:.2f}倍（2.5倍以下であること）: small={small:,} large={large:,}（命令数）"
    )


class _CancelOnceProtectedRowExists:
    """`scan_protected`（新実装だけが作るTEMP表）に1行でも入った直後に中止扱いに
    なる。旧実装（この表を作らない）ではテーブル不在の`OperationalError`を
    Falseへ丸め、一度も中止扱いにならない（=完了してしまい"cancelled"に
    ならない）ため、この中止判定はA0で新実装だけを正しく検出する。"""

    def __init__(self, conn) -> None:
        self._conn = conn
        self._tripped = False  # 一度trueになったらrollback後も戻らないよう保持する

    def is_cancelled(self) -> bool:
        if self._tripped:
            return True
        try:
            row = self._conn.execute("SELECT COUNT(*) FROM scan_protected").fetchone()
        except sqlite3.OperationalError:
            return False
        if row[0]:
            self._tripped = True
        return self._tripped


def test_p1_cancelling_mid_protect_phase_keeps_previous_index(tmp_path) -> None:
    """P1 (A0/(f)): 保護表を埋めている途中で中止要求が来ても、`_apply_scan_entries`
    はロールバックして"cancelled"を返し、`files`は呼び出し前の状態のまま。"""
    db = tmp_path / "p1_cancel.sqlite"
    conn = open_connection(db)
    indexer = Indexer(db)
    try:
        root_id = conn.execute("INSERT INTO roots(path) VALUES('/p1cancel')").lastrowid
        # 「前回の状態」: 既存の索引行。保護対象の完全一致行（/root/blocked自身）を
        # 含めることで、保護分岐の最初のINSERTで確実に1行以上がscan_protectedへ
        # 入るようにする（中止判定の発火を決定的にする）。
        conn.executemany(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES (?, ?, ?, '', 0, 1.0, 0)",
            [
                (root_id, f"/root/keep{i}.txt", f"keep{i}.txt")
                for i in range(3)
            ] + [(root_id, "/root/blocked", "blocked")],
        )
        conn.commit()
        before = sorted(r[0] for r in conn.execute("SELECT path FROM files WHERE root_id=?", (root_id,)))

        # 今回の走査結果は空（scan_entries=0件）にして write フェーズを素通りさせ、
        # scan_errors=1 で保護分岐（_protect_scan_subtrees）へ確実に入らせる。
        # 列構成は実際のスナップショットentries表（P5の_prepare_rename_candidatesが
        # 参照するname_lower/size/mtime/is_dirを含む）に合わせる。
        conn.execute(
            "CREATE TEMP TABLE scan_entries(path TEXT PRIMARY KEY, name_lower TEXT NOT NULL, "
            "ext TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, "
            "is_dir INTEGER NOT NULL, content_hash TEXT) WITHOUT ROWID"
        )
        conn.execute("CREATE TEMP TABLE scan_error_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
        conn.execute("CREATE TEMP TABLE scan_skipped_paths(path TEXT PRIMARY KEY) WITHOUT ROWID")
        conn.execute("INSERT INTO scan_error_paths VALUES('/root/blocked')")
        conn.commit()

        cancel = _CancelOnceProtectedRowExists(conn)
        status = indexer._apply_scan_entries(
            conn, "/root", root_id, total=0, dirs=0, scan_errors=1, skipped_count=0,
            cancel=cancel, on_progress=lambda _payload: None, verify_content_hashes=False,
        )
        assert status == "cancelled"

        after = sorted(r[0] for r in conn.execute("SELECT path FROM files WHERE root_id=?", (root_id,)))
        assert after == before
        row = conn.execute("SELECT last_indexed_at FROM roots WHERE root_id=?", (root_id,)).fetchone()
        assert row["last_indexed_at"] is None
    finally:
        conn.close()


def test_clear_content_propagates_unrelated_sqlite_errors() -> None:
    class _Connection:
        def set_progress_handler(self, *_args) -> None:
            pass

        def execute(self, *_args):
            raise sqlite3.OperationalError("database disk image is malformed")

        def rollback(self) -> None:
            pass

    with pytest.raises(sqlite3.OperationalError, match="malformed"):
        Indexer(Path("unused.sqlite"))._clear_root_content(_Connection(), 1, CancelToken())


def test_scan_error_does_not_prune_existing_entries(workspace, monkeypatch) -> None:
    root, db = workspace
    refresh(root, db)
    before = Indexer(db).root_status([str(root)])[str(root)]

    def failed_scan(*_args, **_kwargs):
        yield ScanBatch(dir_path=str(root), error_count=1)

    monkeypatch.setattr("nodivra.services.indexer.iter_scan_batches", failed_scan)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _: None,
    )

    assert summary[0].status == "error"
    assert "前回のインデックスを変更しませんでした" in summary[0].message
    hits = IndexSearchService(db).search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]
    assert Indexer(db).root_status([str(root)])[str(root)] == before


def test_partial_scan_error_still_indexes_readable_files(workspace, monkeypatch) -> None:
    """一部のフォルダが読めなくても、読めた分は索引・検索できる。

    Windows の共有フォルダやユーザープロファイルでは、権限のないサブフォルダが
    1 つ混ざるのは日常的。それでルート全体が未索引になってはいけない。
    """
    root, db = workspace
    blocked = root / "blocked"
    blocked.mkdir()
    (blocked / "secret.txt").write_text("見えない", encoding="utf-8")

    real_scandir = os.scandir

    def deny_blocked(path=".", *args, **kwargs):
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", deny_blocked)
    summaries = refresh(root, db)

    assert summaries[0].status == "done"
    assert summaries[0].error_count == 1
    assert "読み取れませんでした" in summaries[0].message
    # 読めたファイルは検索できる（ルートが検索可能として公開されている）
    assert Indexer(db).any_indexed([str(root)]) is True
    hits = IndexSearchService(db).search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]


def test_partial_scan_error_applies_deletions_outside_failed_subtree(workspace, monkeypatch) -> None:
    """走査失敗があっても、読み切れた範囲の削除は安全に反映する。"""
    root, db = workspace
    refresh(root, db)

    # 読み切れた docs 内の削除は、別の blocked が読めなくても反映できる。
    (root / "docs" / "report_2024.txt").unlink()
    blocked = root / "blocked"
    blocked.mkdir()
    real_scandir = os.scandir

    def deny_blocked(path=".", *args, **kwargs):
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", deny_blocked)
    summaries = refresh(root, db)
    assert summaries[0].status == "done"
    service = IndexSearchService(db)
    assert service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    ) == []

    # 全体を読み切れた次の走査で、消えたエントリが整理される
    monkeypatch.undo()
    blocked.rmdir()
    refresh(root, db)
    assert service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    ) == []


def test_single_entry_stat_failure_does_not_defer_sibling_deletions(
    workspace, monkeypatch
) -> None:
    """P10（D-27改訂）統合テスト: `test_partial_scan_error_applies_deletions_
    outside_failed_subtree`が「別ディレクトリが読めない」場合の削除反映を
    検証しているのに対し、これは「同じディレクトリ内の1エントリだけ`stat()`
    が失敗する」というより細かいケース。この場合も、実際に消えた**同じ
    ディレクトリの兄弟ファイル**の削除が先送りされないこと（改修前は
    親ディレクトリ全体が保護対象になり、先送りされていた）。
    """
    root, db = workspace
    keep = root / "keep2.txt"
    keep.write_text("keep", encoding="utf-8")
    removed = root / "removed2.txt"
    removed.write_text("gone", encoding="utf-8")
    bad = root / "bad2.txt"
    bad.write_text("bad", encoding="utf-8")
    assert refresh(root, db, content=False)[0].status == "done"

    removed.unlink()
    real_scandir = walker_module.os.scandir

    class DenyingEntry:
        def __init__(self, entry) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_symlink(self, *args, **kwargs):
            return self._entry.is_symlink(*args, **kwargs)

        def is_dir(self, *args, **kwargs):
            return self._entry.is_dir(*args, **kwargs)

        def is_file(self, *args, **kwargs):
            return self._entry.is_file(*args, **kwargs)

        def stat(self, *args, **kwargs):
            if self.name == "bad2.txt":
                raise PermissionError(13, "Permission denied", self.path)
            return self._entry.stat(*args, **kwargs)

    class DenyingScandir:
        def __init__(self, iterator) -> None:
            self._iterator = iterator

        def __iter__(self):
            return self

        def __next__(self):
            return DenyingEntry(next(self._iterator))

        def close(self) -> None:
            self._iterator.close()

    def denying_scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(root)):
            return DenyingScandir(real_scandir(path))
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", denying_scandir)
    summary = refresh(root, db, content=False)[0]
    assert summary.status == "done"
    assert summary.error_count == 1

    service = IndexSearchService(db)
    assert [
        h.name for h in service.search_names(
            parse_query("keep2"), [str(root)], ext_filter=None, limit=10
        )
    ] == ["keep2.txt"]
    # 消えたファイルの削除は、同じディレクトリの別エントリのstat失敗に
    # よって先送りされない。
    assert service.search_names(
        parse_query("removed2"), [str(root)], ext_filter=None, limit=10
    ) == []


def _deny_scandir(monkeypatch, blocked: Path) -> None:
    """指定フォルダだけ os.scandir を失敗させる（権限なしの再現）。"""
    real_scandir = os.scandir

    def denied(path=".", *args, **kwargs):
        if str(path) == str(blocked):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", denied)


def _refresh_roots(db, roots, *, content=False):
    return Indexer(db).refresh(
        [str(r) for r in roots],
        SearchSettings(),
        IndexSettings(extraction_workers=1, scan_workers=4),
        content_enabled=content,
        cancel=CancelToken(),
        on_progress=lambda _: None,
    )


def test_multi_root_refresh_uses_staged_progress_and_cleans_scan_snapshots(tmp_path, monkeypatch) -> None:
    roots = [tmp_path / "alpha", tmp_path / "beta", tmp_path / "gamma"]
    for index, root in enumerate(roots):
        root.mkdir()
        (root / f"{index}.txt").write_text(f"root-{index}", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    snapshots = []
    real_scan = indexer._scan_to_snapshot

    def record_scan(*args, **kwargs):
        snapshot = real_scan(*args, **kwargs)
        snapshots.append(snapshot.path)
        return snapshot

    monkeypatch.setattr(indexer, "_scan_to_snapshot", record_scan)
    progress = []
    summaries = indexer.refresh(
        [str(root) for root in roots],
        SearchSettings(),
        IndexSettings(extraction_workers=1, scan_workers=2),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=progress.append,
    )

    assert [summary.status for summary in summaries] == ["done", "done", "done"]
    assert {payload["phase"] for payload in progress} >= {"scan", "metadata", "write"}
    assert snapshots and all(not path.exists() for path in snapshots)
    service = IndexSearchService(db)
    assert {
        hit.name
        for hit in service.search_names(
            parse_query(".txt"), [str(root) for root in roots], ext_filter=None, limit=10
        )
    } == {"0.txt", "1.txt", "2.txt"}


def test_scan_snapshot_connection_disables_journal_and_fsync(tmp_path, monkeypatch) -> None:
    """P3（D-55）: 使い捨てスナップショット接続は

    `PRAGMA journal_mode=OFF`/`PRAGMA synchronous=OFF`を、他の文（CREATE TABLE等）
    より先に発行すること。本体DB接続（`storage.db.open_connection`、WAL+NORMAL）
    は対象外で変更していないことも確かめる。
    """
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("hi", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    executed_by_path: dict[str, list[str]] = {}
    real_connect = indexer_module.sqlite3.connect

    class _RecordingConnection(sqlite3.Connection):
        def execute(self, sql, *a, **kw):
            executed_by_path.setdefault(self._nodivra_test_path, []).append(sql)
            return super().execute(sql, *a, **kw)

    def fake_connect(path, *args, **kwargs):
        if "nodivra-scan-" not in str(path):
            return real_connect(path, *args, **kwargs)
        conn = real_connect(path, *args, factory=_RecordingConnection, **kwargs)
        conn._nodivra_test_path = str(path)
        return conn

    monkeypatch.setattr(indexer_module.sqlite3, "connect", fake_connect)

    summaries = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(scan_workers=1, extraction_workers=1),
        content_enabled=False, cancel=CancelToken(), on_progress=lambda _p: None,
    )
    assert summaries[0].status == "done"

    assert len(executed_by_path) == 1, "スナップショット接続が1つ記録されるはず"
    (statements,) = executed_by_path.values()
    normalized = [" ".join(sql.split()).upper() for sql in statements]
    assert normalized[0] == "PRAGMA JOURNAL_MODE=OFF"
    assert normalized[1] == "PRAGMA SYNCHRONOUS=OFF"
    create_index = next(i for i, sql in enumerate(normalized) if sql.startswith("CREATE TABLE ENTRIES"))
    assert create_index >= 2, "PRAGMAはテーブル作成より先に発行される必要がある"

    conn = open_connection(db)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].upper() == "WAL"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    finally:
        conn.close()


@pytest.mark.parametrize(
    "failing",
    [("A",), ("B",), ("C",), ("A", "B"), ("B", "C"), ("A", "C"), ("A", "B", "C")],
    ids=lambda names: "+".join(names),
)
def test_every_requested_root_gets_a_result_even_when_scans_fail(tmp_path, monkeypatch, failing) -> None:
    """Q-41/R5: 走査が例外で終わっても、後続のルートを走査し、要求した全ルートの結果を返す。

    同時に走る走査（最大2）が両方失敗すると、次のルートの投入が書き込み側にしか無かった
    ため、未投入のルートが走査も報告もされなかった。
    """
    roots = []
    for name in "ABCD":
        folder = tmp_path / name
        folder.mkdir()
        (folder / "f.txt").write_text(name, encoding="utf-8")
        roots.append(folder)
    original = Indexer._scan_to_snapshot

    def flaky(self, root, *args, **kwargs):
        if Path(root).name in failing:
            raise OSError(f"一時領域が不足しています（模擬）: {Path(root).name}")
        return original(self, root, *args, **kwargs)

    monkeypatch.setattr(Indexer, "_scan_to_snapshot", flaky)
    results = Indexer(tmp_path / "index.sqlite").refresh(
        [str(root) for root in roots],
        SearchSettings(),
        IndexSettings(scan_workers=8, extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )

    assert [Path(r.root).name for r in results] == list("ABCD"), "要求したルートの結果が欠けた/順序が違う"
    for result in results:
        expected = "error" if Path(result.root).name in failing else "done"
        assert result.status == expected, (result.root, result.status, result.message)
    conn = open_connection(tmp_path / "index.sqlite")
    try:
        indexed = {Path(r["path"]).name for r in conn.execute("SELECT path FROM files WHERE is_dir=0")}
    finally:
        conn.close()
    assert indexed == {"f.txt"}  # 失敗していないルートの中身は索引に入っている


def test_roots_that_were_never_processed_are_reported_not_dropped() -> None:
    """Q-41/R5: 不変条件が破れた場合の保険。中止でないのに処理されなかったルートは、結果から消さずに
    エラーとして返す（POLICY: 不完全な結果を黙って隠さない）。中止のときだけ、従来どおり返さない。"""
    done = RootRefreshSummary(root="A", status="done", file_count=1)

    kept = indexer_module._complete_summaries(["A", "B", "C"], {"A": done}, cancelled=False)
    assert [s.root for s in kept] == ["A", "B", "C"]
    assert kept[0] is done
    assert all(s.status == "error" and "処理されません" in s.message for s in kept[1:])

    cancelled = indexer_module._complete_summaries(["A", "B", "C"], {"A": done}, cancelled=True)
    assert [s.root for s in cancelled] == ["A"]


def test_multi_root_pipeline_cancel_before_writer_keeps_existing_index(tmp_path) -> None:
    roots = [tmp_path / "alpha", tmp_path / "beta"]
    for root in roots:
        root.mkdir()
        (root / "old.txt").write_text("old", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    settings = IndexSettings(extraction_workers=1, scan_workers=2)
    indexer = Indexer(db)
    assert all(summary.status == "done" for summary in indexer.refresh(
        [str(root) for root in roots], SearchSettings(), settings,
        content_enabled=False, cancel=CancelToken(), on_progress=lambda _p: None,
    ))
    for root in roots:
        (root / "old.txt").unlink()
        (root / "new.txt").write_text("new", encoding="utf-8")

    token = CancelToken()

    def cancel_at_metadata(payload: dict) -> None:
        if payload.get("phase") == "metadata":
            token.cancel()

    summaries = indexer.refresh(
        [str(root) for root in roots], SearchSettings(), settings,
        content_enabled=False, cancel=token, on_progress=cancel_at_metadata,
    )
    assert summaries and summaries[0].status == "cancelled"
    conn = open_connection(db)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path LIKE '%old.txt'").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path LIKE '%new.txt'").fetchone()[0] == 0
    finally:
        conn.close()

    retry = indexer.refresh(
        [str(root) for root in roots], SearchSettings(), settings,
        content_enabled=False, cancel=CancelToken(), on_progress=lambda _p: None,
    )
    assert [summary.status for summary in retry] == ["done", "done"]


def test_multi_root_pipeline_indexes_content_through_the_single_writer(tmp_path) -> None:
    roots = [tmp_path / "alpha", tmp_path / "beta"]
    for index, root in enumerate(roots):
        root.mkdir()
        (root / f"{index}.txt").write_text(f"pipeline-content-{index}", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    summaries = Indexer(db).refresh(
        [str(root) for root in roots],
        SearchSettings(),
        IndexSettings(extraction_workers=1, scan_workers=2),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )

    assert [summary.status for summary in summaries] == ["done", "done"]
    assert all(summary.content_complete for summary in summaries)
    hits = IndexSearchService(db).search_content(
        parse_query("pipeline-content"), [str(root) for root in roots], ext_filter=None, limit=10
    )
    assert {hit.name for hit in hits} == {"0.txt", "1.txt"}


def test_partial_parent_scan_does_not_hide_complete_child_root(tmp_path, monkeypatch) -> None:
    """読み切れなかった親ルートが、完全に索引済みの子ルートを抑制してはいけない。

    親を最新扱いにすると重複ルートの優劣判定で子が丸ごと抑制され、子単独では
    見つかるファイルが親＋子の同時検索から消える。
    """
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    (child / "nested.txt").write_text("child", encoding="utf-8")
    (parent / "top.txt").write_text("parent", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    # 子ルートを完全に索引してから、親ルートを子が読めない状態で走査する
    assert _refresh_roots(db, [child])[0].status == "done"
    _deny_scandir(monkeypatch, child)
    summaries = _refresh_roots(db, [parent])
    assert summaries[0].status == "done"
    assert summaries[0].error_count == 1

    service = IndexSearchService(db)
    combined = service.search_names(
        parse_query("nested"), [str(parent), str(child)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in combined] == ["nested.txt"]


def test_partial_parent_scan_does_not_duplicate_child_results(tmp_path, monkeypatch) -> None:
    """親が子を読めている場合は、部分走査でも結果が重複しない。"""
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    (child / "nested.txt").write_text("child", encoding="utf-8")
    blocked = parent / "blocked"
    blocked.mkdir()
    db = tmp_path / "index.sqlite"

    assert _refresh_roots(db, [child])[0].status == "done"
    # 子とは無関係のフォルダだけ読めない状態で親を走査する
    _deny_scandir(monkeypatch, blocked)
    summaries = _refresh_roots(db, [parent])
    assert summaries[0].status == "done"
    assert summaries[0].error_count == 1

    service = IndexSearchService(db)
    combined = service.search_names(
        parse_query("nested"), [str(parent), str(child)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in combined] == ["nested.txt"]


def test_content_search_japanese(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    service = IndexSearchService(db)
    hits = service.search_content(parse_query("売上の報告"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["report_2024.txt"]
    assert "報告書" in service.content_text(hits[0].path)


def test_sql_content_is_indexed_by_default(workspace) -> None:
    root, db = workspace
    (root / "schema.sql").write_text(
        "CREATE TABLE 監査ログ (event_code TEXT NOT NULL);", encoding="utf-16"
    )

    refresh(root, db)

    hits = IndexSearchService(db).search_content(
        parse_query("event_code"), [str(root)], ext_filter=None, limit=100
    )
    assert [hit.name for hit in hits] == ["schema.sql"]
    hits = IndexSearchService(db).search_content(
        parse_query("監査ログ"), [str(root)], ext_filter=None, limit=100
    )
    assert [hit.name for hit in hits] == ["schema.sql"]


def test_removing_sql_extension_removes_content_and_readding_reextracts(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "schema.sql").write_text("CREATE TABLE removable_marker (id INTEGER);", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)

    def run(extensions: list[str]):
        return indexer.refresh(
            [str(root)],
            SearchSettings(),
            IndexSettings(content_extensions=extensions, extraction_workers=1),
            content_enabled=True,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )

    assert run(["sql"])[0].status == "done"
    service = IndexSearchService(db)
    assert [hit.name for hit in service.search_content(
        parse_query("removable_marker"), [str(root)], ext_filter=None, limit=10
    )] == ["schema.sql"]

    assert run([])[0].status == "done"
    assert service.search_content(
        parse_query("removable_marker"), [str(root)], ext_filter=None, limit=10
    ) == []
    conn = open_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 0
        row = conn.execute(
            "SELECT content_status, content_mtime FROM files WHERE ext='sql'"
        ).fetchone()
        assert tuple(row) == (None, None)
    finally:
        conn.close()

    assert run(["sql"])[0].extracted == 1
    assert [hit.name for hit in service.search_content(
        parse_query("removable_marker"), [str(root)], ext_filter=None, limit=10
    )] == ["schema.sql"]


def test_lowering_content_size_limit_removes_oversized_existing_content(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "large.sql").write_text(
        "oversized_policy_marker\n" + "x" * 1_200_000, encoding="utf-8"
    )
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)

    def run(max_file_mb: int):
        return indexer.refresh(
            [str(root)],
            SearchSettings(),
            IndexSettings(
                content_extensions=["sql"], max_file_mb=max_file_mb, extraction_workers=1
            ),
            content_enabled=True,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )

    assert run(2)[0].status == "done"
    assert IndexSearchService(db).search_content(
        parse_query("oversized_policy_marker"), [str(root)], ext_filter=None, limit=10
    )

    assert run(1)[0].status == "done"
    assert IndexSearchService(db).search_content(
        parse_query("oversized_policy_marker"), [str(root)], ext_filter=None, limit=10
    ) == []


def test_legacy_skipped_sql_is_requeued_on_first_v5_refresh(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "legacy.sql").write_text("legacy_sql_marker", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(content_extensions=["sql"], extraction_workers=1)
    assert indexer.refresh(
        [str(root)], SearchSettings(), settings, content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0].status == "done"

    conn = open_connection(db)
    try:
        conn.execute("DELETE FROM contents")
        conn.execute(
            "UPDATE files SET content_status='SKIPPED', content_mtime=mtime WHERE ext='sql'"
        )
        conn.execute("UPDATE roots SET content_policy=NULL")
        conn.commit()
    finally:
        conn.close()

    summary = indexer.refresh(
        [str(root)], SearchSettings(), settings, content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0]
    assert summary.extracted == 1
    assert [hit.name for hit in IndexSearchService(db).search_content(
        parse_query("legacy_sql_marker"), [str(root)], ext_filter=None, limit=10
    )] == ["legacy.sql"]


def test_content_policy_cleanup_cancellation_rolls_back(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "schema.sql").write_text("rollback_policy_marker", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    indexed_settings = IndexSettings(content_extensions=["sql"], extraction_workers=1)
    indexer.refresh(
        [str(root)], SearchSettings(), indexed_settings, content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )

    token = CancelToken()

    def cancel_cleanup(payload: dict) -> None:
        if payload.get("current") == "内容索引の対象設定を反映中...":
            token.cancel()

    summary = indexer.refresh(
        [str(root)], SearchSettings(),
        IndexSettings(content_extensions=[], extraction_workers=1),
        content_enabled=True, cancel=token, on_progress=cancel_cleanup,
    )[0]
    assert summary.status == "cancelled"
    conn = open_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    retry = indexer.refresh(
        [str(root)], SearchSettings(),
        IndexSettings(content_extensions=[], extraction_workers=1),
        content_enabled=True, cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0]
    assert retry.status == "done"
    conn = open_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 0
    finally:
        conn.close()


def test_content_extraction_with_process_pool(workspace) -> None:
    root, db = workspace
    summaries = refresh(root, db, workers=2)  # ProcessPoolExecutor 経路
    assert summaries[0].status == "done"
    assert summaries[0].extracted >= 2
    service = IndexSearchService(db)
    hits = service.search_content(parse_query("下書き"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["draft_memo.md"]


def test_refresh_reports_another_process_operation_lock(tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    db = tmp_path / "index.sqlite"

    class LockedElsewhere:
        def __init__(self, _db_path) -> None:
            self.path = db.with_name("index.sqlite.refresh.lock")

        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            pytest.fail("取得していないロックを解放してはいけない")

    monkeypatch.setattr(indexer_module, "_RefreshOperationLock", LockedElsewhere)
    summaries = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(), content_enabled=True,
        cancel=CancelToken(), on_progress=lambda _payload: pytest.fail("走査してはいけない"),
    )

    assert len(summaries) == 1
    assert summaries[0].status == "error"
    assert "別のNodivra" in summaries[0].message


def test_refresh_operation_lock_is_exclusive_and_released(tmp_path) -> None:
    first = indexer_module._RefreshOperationLock(tmp_path / "index.sqlite")
    second = indexer_module._RefreshOperationLock(tmp_path / "index.sqlite")
    assert first.acquire()
    try:
        assert not second.acquire()
    finally:
        first.release()
    assert second.acquire()
    second.release()


def test_remove_root_is_blocked_while_another_process_holds_the_operation_lock(
    workspace,
) -> None:
    """レビュー指摘の再現（P2）: `refresh()`専用だった排他ロックを
    `remove_root()`にも適用する。別プロセスの更新中に索引データを削除すると、
    その更新が公開しかけているルート・ファイル行と競合しうる。"""
    root, db = workspace
    refresh(root, db)
    holder = indexer_module._RefreshOperationLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="別のNodivra"):
            Indexer(db).remove_root(str(root))
    finally:
        holder.release()

    # ロック解放後は通常通り削除できる（何もデータを壊していない）
    result = Indexer(db).remove_root(str(root))
    assert result["removed"] is True


def test_remove_orphans_is_blocked_while_another_process_holds_the_operation_lock(
    workspace,
) -> None:
    """レビュー指摘の再現（P2）: 孤児削除も同じ排他ロックを共有する。"""
    root, db = workspace
    refresh(root, db)
    holder = indexer_module._RefreshOperationLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="別のNodivra"):
            Indexer(db).remove_orphans()
    finally:
        holder.release()

    result = Indexer(db).remove_orphans(dry_run=True)
    assert result["removed"] is True


def test_optimize_database_is_blocked_while_another_process_holds_the_operation_lock(
    workspace,
) -> None:
    """レビュー指摘の再現（P2）: DB最適化も同じ排他ロックを共有する。"""
    root, db = workspace
    refresh(root, db)
    holder = indexer_module._RefreshOperationLock(db)
    assert holder.acquire()
    try:
        with pytest.raises(RuntimeError, match="別のNodivra"):
            Indexer(db).optimize_database()
    finally:
        holder.release()

    result = Indexer(db).optimize_database()
    assert result["cancelled"] is False


def test_failed_content_extraction_retries_after_backoff_without_metadata_change(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "retry.txt"
    target.write_text("retry_success_marker", encoding="utf-8")
    original_mtime = target.stat().st_mtime
    db = tmp_path / "index.sqlite"
    calls = 0
    real_extract_batch = indexer_module.extractors.extract_batch

    def transient_failure(items, max_bytes):
        nonlocal calls
        calls += 1
        if calls == 1:
            return [
                (
                    file_id,
                    mtime,
                    indexer_module.extractors.STATUS_FAILED,
                    None,
                    "一時的に開けませんでした",
                )
                for file_id, _path, _ext, mtime in items
            ]
        return real_extract_batch(items, max_bytes)

    monkeypatch.setattr(
        indexer_module.extractors,
        "extract_batch",
        transient_failure,
    )
    indexer = Indexer(db)
    settings = IndexSettings(content_extensions=["txt"], extraction_workers=1)

    first = indexer.refresh(
        [str(root)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]
    assert first.status == "done"
    assert first.content_complete is False
    assert target.stat().st_mtime == original_mtime
    assert indexer.incomplete_content_roots([str(root)]) == {str(root)}
    conn = open_connection(db)
    try:
        assert conn.execute("SELECT content_error FROM files WHERE path=?", (str(target),)).fetchone()[0] == (
            "一時的に開けませんでした"
        )
    finally:
        conn.close()

    second = indexer.refresh(
        [str(root)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]
    assert second.status == "done"
    assert second.content_complete is False
    assert calls == 1, "FAILED直後の更新は同じ入力を再実行しない"
    conn = open_connection(db)
    try:
        retry_at = conn.execute(
            "SELECT content_retry_at FROM files WHERE path=?", (str(target),)
        ).fetchone()[0]
        assert retry_at is not None
        conn.execute("UPDATE files SET content_retry_at=0 WHERE path=?", (str(target),))
        conn.commit()
    finally:
        conn.close()

    third = indexer.refresh(
        [str(root)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]
    assert third.status == "done"
    assert third.content_complete is True
    assert calls == 2
    conn = open_connection(db)
    try:
        row = conn.execute("SELECT content_error FROM files WHERE path=?", (str(target),)).fetchone()
        assert row[0] is None
    finally:
        conn.close()
    hits = IndexSearchService(db).search_content(
        parse_query("retry_success_marker"),
        [str(root)],
        ext_filter=None,
        limit=10,
    )
    assert [hit.path for hit in hits] == [str(target)]


def test_failed_content_extraction_logs_path_and_error_detail(
    tmp_path, monkeypatch, caplog
) -> None:
    """`FAILED` になったファイルの原因は、ログにパスと例外詳細で残す。

    `extract_batch()` が捨てていた `ExtractResult.error` を親プロセス側で
    ログに出すことで、DB を持たなくても失敗理由をログだけで特定できる。
    """
    root = tmp_path / "root"
    root.mkdir()
    target = root / "broken.txt"
    target.write_text("dummy", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    def failing_batch(items, _max_bytes):
        return [
            (
                file_id,
                mtime,
                indexer_module.extractors.STATUS_FAILED,
                None,
                "PermissionError errno=13: [Errno 13] Permission denied",
            )
            for file_id, _path, _ext, mtime in items
        ]

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", failing_batch)

    with caplog.at_level(logging.WARNING):
        summary = Indexer(db).refresh(
            [str(root)],
            SearchSettings(),
            IndexSettings(content_extensions=["txt"], extraction_workers=1),
            content_enabled=True,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )[0]

    assert summary.status == "done"
    messages = [record.message for record in caplog.records]
    assert any(
        str(target) in message and "errno=13" in message and "Permission denied" in message
        for message in messages
    )


def test_failed_content_extraction_persists_a_bounded_reason(tmp_path, monkeypatch) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "broken.txt"
    target.write_text("will fail", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    reason = "x" * 800

    def failed_batch(items, _max_bytes):
        return [
            (file_id, mtime, indexer_module.extractors.STATUS_FAILED, None, reason)
            for file_id, _path, _ext, mtime in items
        ]

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", failed_batch)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(content_extensions=["txt"], extraction_workers=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert summary.content_complete is False
    conn = open_connection(db)
    try:
        row = conn.execute(
            "SELECT content_status, content_error FROM files WHERE path=?", (str(target),)
        ).fetchone()
    finally:
        conn.close()
    assert row["content_status"] == "FAILED"
    assert row["content_error"] == "x" * 511 + "…"


def test_truncated_content_is_searchable_and_stays_incomplete(
    tmp_path, monkeypatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "large.txt"
    target.write_text("source text", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    calls = 0

    def truncated_batch(items, _max_bytes):
        nonlocal calls
        calls += 1
        return [
            (
                file_id,
                mtime,
                indexer_module.extractors.STATUS_TRUNCATED,
                "searchable_truncated_prefix",
                None,
            )
            for file_id, _path, _ext, mtime in items
        ]

    monkeypatch.setattr(
        indexer_module.extractors,
        "extract_batch",
        truncated_batch,
    )
    indexer = Indexer(db)
    settings = IndexSettings(content_extensions=["txt"], extraction_workers=1)

    for _attempt in range(2):
        summary = indexer.refresh(
            [str(root)],
            SearchSettings(),
            settings,
            content_enabled=True,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )[0]
        assert summary.status == "done"
        assert summary.content_complete is False

    assert calls == 1
    assert indexer.incomplete_content_roots([str(root)]) == {str(root)}
    status = indexer.root_status([str(root)])[str(root)]
    assert status["content_count"] == 1
    assert status["content_complete"] is False
    hits = IndexSearchService(db).search_content(
        parse_query("searchable_truncated_prefix"),
        [str(root)],
        ext_filter=None,
        limit=10,
    )
    assert [hit.path for hit in hits] == [str(target)]


def test_network_hashing_shares_the_host_gate_with_walking(tmp_path, monkeypatch) -> None:
    """Optional full-file hashing must not bypass the NAS concurrency budget."""
    root = tmp_path / "network-root"
    root.mkdir()
    for index in range(8):
        (root / f"file-{index}.txt").write_text("payload", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    gate = network_throttle.AdaptiveGate(floor=1, ceiling=1, window_size=1000)
    monkeypatch.setattr(network_throttle, "get_gate", lambda _path: gate)

    active = 0
    max_active = 0
    lock = threading.Lock()

    def tracked_hash(_path: str, *, cancel=None) -> str:
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.03)
            return "digest"
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(indexer_module, "_file_hash", tracked_hash)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(scan_workers=4, verify_content_hashes=True, content_extensions=[]),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert summary.status == "done"
    assert max_active == 1


def test_network_content_extraction_uses_the_shared_host_gate(tmp_path, monkeypatch) -> None:
    """The default content phase must not launch parallel reads past the gate."""
    root = tmp_path / "network-root"
    root.mkdir()
    for index in range(8):
        (root / f"file-{index}.txt").write_text("payload", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    gate = network_throttle.AdaptiveGate(floor=1, ceiling=1, window_size=1000)
    monkeypatch.setattr(network_throttle, "get_gate", lambda _path: gate)

    active = 0
    max_active = 0
    lock = threading.Lock()
    executor_modes: list[bool] = []

    def tracked_extract(items, _max_bytes):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.03)
            return [
                (file_id, mtime, indexer_module.extractors.STATUS_OK, "indexed", None)
                for file_id, _path, _ext, mtime in items
            ]
        finally:
            with lock:
                active -= 1

    def make_executor(workers: int, use_processes: bool):
        executor_modes.append(use_processes)
        return ThreadPoolExecutor(max_workers=workers)

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", tracked_extract)
    monkeypatch.setattr(Indexer, "_make_executor", staticmethod(make_executor))
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(scan_workers=2, extraction_workers=4, content_extensions=["txt"]),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert summary.status == "done"
    assert summary.content_complete is True
    assert executor_modes == [False]
    assert max_active == 1


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def _network_stall_setup(
    tmp_path,
    monkeypatch,
    *,
    files: int = 4,
    stall_seconds: float | None = None,
    stalled: threading.Event | None = None,
):
    """ネットワークルートの抽出で、1件目だけが固まる状況を作る（Q-38/R2）。

    `stalled` を渡すと、f0 の抽出が固まり始めた（枠とゲートの許可を取った後）ときに set する。
    """
    root = tmp_path / "nas"
    root.mkdir()
    for index in range(files):
        (root / f"f{index}.txt").write_text("payload", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    gate_options = {} if stall_seconds is None else {"stall_seconds": stall_seconds}
    gate = network_throttle.AdaptiveGate(floor=1, ceiling=1, window_size=1000, **gate_options)
    monkeypatch.setattr(network_throttle, "get_gate", lambda _path: gate)
    permits = threading.BoundedSemaphore(files)
    monkeypatch.setattr(indexer_module, "_EXTRACTION_THREAD_PERMITS", permits)
    monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 0.3)
    # 直後に FAILED を再投入しない再試行の待ち時間は、別のテストで固定している。
    monkeypatch.setattr(indexer_module, "CONTENT_RETRY_INITIAL_SEC", 0)
    release = threading.Event()
    original = indexer_module.extractors.extract_batch

    def hanging(items, max_bytes):
        if any(path.endswith("f0.txt") for _id, path, _ext, _mtime in items):
            if stalled is not None:
                stalled.set()
            release.wait(timeout=30)
        return original(items, max_bytes)

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", hanging)
    return root, db, gate, permits, release


def _free_permits(permits: threading.BoundedSemaphore) -> int:
    return permits._value  # noqa: SLF001 - 枠の返却を数えるテスト専用


def _refresh_network(db, root, *, cancel=None, workers: int = 4):
    return Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(scan_workers=2, extraction_workers=workers, content_extensions=["txt"]),
        content_enabled=True,
        cancel=cancel or CancelToken(),
        on_progress=lambda _payload: None,
    )[0]


def test_abandoned_extraction_executor_does_not_strand_gate_waiters(tmp_path, monkeypatch) -> None:
    """Q-38/R2 (a): 打ち切った executor でゲートを待っていたスレッドが、抽出枠を握ったまま残らない。

    固まった本人（1件）が枠を握り続けるのは `REV-62` の設計。ほかの待機者は戻すこと。
    """
    root, db, gate, permits, release = _network_stall_setup(tmp_path, monkeypatch, files=4)
    try:
        summary = _refresh_network(db, root)

        assert summary.status == "done" and summary.content_complete is False
        assert _wait_until(lambda: _free_permits(permits) == 3), (
            f"待機スレッドが枠を握ったまま残った: 空き {_free_permits(permits)}/4（期待 3）"
        )
    finally:
        release.set()
    assert _wait_until(lambda: _free_permits(permits) == 4 and gate._in_flight == 0)  # noqa: SLF001


def test_next_refresh_reports_an_unresponsive_host_instead_of_hanging(tmp_path, monkeypatch) -> None:
    """Q-38/R2 (b): 固まった読み取りが続くホストへの更新は、中止しなくても失敗として終わる。"""
    root, db, gate, permits, release = _network_stall_setup(
        tmp_path, monkeypatch, files=4, stall_seconds=0.3
    )
    try:
        _refresh_network(db, root)  # 1回目: f0 が固まったまま打ち切られる
        time.sleep(0.4)  # 保持者が応答なしと見なされる時間を超える

        token = CancelToken()
        watchdog = threading.Timer(8.0, token.cancel)  # 修正前は無限に待つ。テストを止めるための保険
        watchdog.start()
        started = time.monotonic()
        try:
            summary = _refresh_network(db, root, cancel=token)
        finally:
            watchdog.cancel()
        elapsed = time.monotonic() - started

        assert not token.is_cancelled(), "中止するまで終わらなかった"
        assert elapsed < 5.0
        assert summary.status == "error"
        assert "応答" in summary.message
        assert gate.current_limit == 1  # N4: 同時実行を増やして迂回しない
    finally:
        release.set()

    # 固まっていた読み取りが終われば、以後の更新は通常どおり成功する。
    assert _wait_until(lambda: gate._in_flight == 0)  # noqa: SLF001
    recovered = _refresh_network(db, root)
    assert recovered.status == "done" and recovered.content_complete is True


def test_network_extraction_returns_every_permit_after_cancel_and_after_normal_completion(
    tmp_path, monkeypatch
) -> None:
    """Q-38/R2 S6: キャンセル後も正常終了後も、抽出枠とゲートの許可が元に戻る。"""
    stalled = threading.Event()
    root, db, gate, permits, release = _network_stall_setup(
        tmp_path, monkeypatch, files=4, stalled=stalled
    )
    token = CancelToken()
    # 固定時間後の中止だと、遅い実行では f0 が枠を取る前に中止が届き、誰も枠を握らない（Q-45）。
    # f0 が固まり始めたのを見てから中止する。
    threading.Thread(
        target=lambda: stalled.wait(timeout=30) and token.cancel(), daemon=True
    ).start()
    try:
        cancelled = _refresh_network(db, root, cancel=token)

        assert cancelled.status in {"cancelled", "done"}
        # 固まった f0 だけが枠とゲートの許可を握り、待っていた3件は戻す。
        assert _wait_until(lambda: _free_permits(permits) == 3), _free_permits(permits)
    finally:
        release.set()
    assert _wait_until(lambda: _free_permits(permits) == 4 and gate._in_flight == 0)  # noqa: SLF001

    done = _refresh_network(db, root)  # 固まりが解けた後の正常終了
    assert done.status == "done"
    assert _free_permits(permits) == 4
    assert gate._in_flight == 0  # noqa: SLF001


def test_gated_extract_batch_fails_each_file_when_the_host_is_unresponsive() -> None:
    class _Gate:
        def acquire(self, *, should_stop=None, poll_interval=0.2):
            raise network_throttle.GateUnresponsiveError("no response")

    results = indexer_module._gated_extract_batch(
        [(1, "a.txt", "txt", 1.0), (2, "b.txt", "txt", 2.0)],
        1024,
        gate=_Gate(),
        cancel=CancelToken(),
    )

    assert [(r[0], r[1], r[2], r[3]) for r in results] == [
        (1, 1.0, indexer_module.extractors.STATUS_FAILED, None),
        (2, 2.0, indexer_module.extractors.STATUS_FAILED, None),
    ]
    assert all("応答" in str(r[4]) for r in results)


def test_gated_file_hash_returns_none_when_the_host_is_unresponsive() -> None:
    class _Gate:
        def acquire(self, *, should_stop=None, poll_interval=0.2):
            raise network_throttle.GateUnresponsiveError("no response")

    assert indexer_module._gated_file_hash("a.txt", gate=_Gate(), cancel=CancelToken()) is None


def test_file_hash_reports_progress_to_the_gate_while_reading(tmp_path, monkeypatch) -> None:
    """巨大ファイルのハッシュで保持者が「応答なし」と誤判定されないよう、読むたびに生存を知らせる。"""
    big = tmp_path / "big.bin"
    big.write_bytes(b"x" * (3 * 1024 * 1024 + 5))
    beats: list[int] = []
    monkeypatch.setattr(network_throttle, "heartbeat", lambda: beats.append(1))

    assert indexer_module._file_hash(str(big)) is not None
    assert len(beats) >= 3


def test_stuck_extraction_is_abandoned(workspace, monkeypatch) -> None:
    """1 ファイルの抽出が長引いても、索引全体が停止せず打ち切られる。"""
    root, db = workspace
    from nodivra.services import extractors, indexer

    monkeypatch.setattr(indexer, "EXTRACT_STUCK_SEC", 0.3)

    def slow_batch(items, max_bytes):
        time.sleep(2.0)
        return [(fid, mt, extractors.STATUS_OK, "z", None) for fid, _p, _e, mt in items]

    monkeypatch.setattr(extractors, "extract_batch", slow_batch)

    started = time.monotonic()
    summaries = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),  # スレッド経路
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )
    elapsed = time.monotonic() - started
    assert summaries[0].status == "done"
    assert summaries[0].content_complete is False
    assert elapsed < 1.5  # 2 秒のハングを最後まで待たずに戻る
    # 打ち切った実行中の1件だけをFAILEDとして記録し、まだ実行していない候補は
    # content_mtime=NULLのまま次回更新に回す。
    conn = open_connection(db)
    try:
        failed = conn.execute(
            "SELECT COUNT(*) FROM files WHERE is_dir=0 AND content_status='FAILED'"
        ).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM files WHERE is_dir=0 AND content_mtime IS NULL"
        ).fetchone()[0]
    finally:
        conn.close()
    assert failed == 1
    assert pending > 0


def test_timeout_marks_only_the_running_file_and_leaves_queued_files_pending(
    tmp_path, monkeypatch
) -> None:
    """1件の停止で、同じ抽出チャンクの正常候補をFAILEDにしてはいけない。"""
    root = tmp_path / "root"
    root.mkdir()
    targets = []
    for number in range(20):
        target = root / f"f{number:02d}.txt"
        target.write_text("timeout isolation", encoding="utf-8")
        targets.append(target)
    db = tmp_path / "index.sqlite"
    release = threading.Event()

    monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 0.05)

    def blocked_first(items, _max_bytes):
        assert len(items) == 1
        release.wait(timeout=2.0)
        return [
            (file_id, mtime, indexer_module.extractors.STATUS_OK, "late", None)
            for file_id, _path, _ext, mtime in items
        ]

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", blocked_first)
    try:
        summary = Indexer(db).refresh(
            [str(root)],
            SearchSettings(),
            IndexSettings(content_extensions=["txt"], extraction_workers=1),
            content_enabled=True,
            cancel=CancelToken(),
            on_progress=lambda _payload: None,
        )[0]
    finally:
        release.set()

    assert summary.status == "done"
    assert summary.content_complete is False
    conn = open_connection(db)
    try:
        failed = conn.execute(
            "SELECT path FROM files WHERE content_status='FAILED'"
        ).fetchall()
        pending = conn.execute(
            "SELECT COUNT(*) FROM files WHERE is_dir=0 AND content_mtime IS NULL"
        ).fetchone()[0]
    finally:
        conn.close()
    assert [row[0] for row in failed] == [str(targets[0])]
    assert pending == len(targets) - 1


def test_broken_process_extractor_is_not_replayed_in_ui_threads(workspace, monkeypatch) -> None:
    root, db = workspace
    calls: list[bool] = []

    class _BrokenProcessPool:
        def submit(self, *_args, **_kwargs):
            raise indexer_module.BrokenExecutor("simulated worker crash")

        def shutdown(self, **_kwargs) -> None:
            pass

    def make_executor(_workers: int, use_processes: bool):
        calls.append(use_processes)
        if not use_processes:
            pytest.fail("破損したprocess候補をUI threadへ再投入してはいけません")
        return _BrokenProcessPool()

    monkeypatch.setattr(Indexer, "_make_executor", staticmethod(make_executor))
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=2),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]

    assert calls == [True]
    assert summary.status == "done"
    assert summary.content_complete is False


def _crash_setup(tmp_path, names):
    root = tmp_path / "data"
    root.mkdir()
    for name in names:
        (root / name).write_text("本文", encoding="utf-8")
    return root, tmp_path / "index.sqlite"


def _refresh_crash(db, root, *, cancel=None, workers=2):
    return Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(content_extensions=["txt"], extraction_workers=workers),
        content_enabled=True,
        cancel=cancel or CancelToken(),
        on_progress=lambda _payload: None,
    )[0]


def _content_rows(db) -> dict[str, tuple[str | None, int]]:
    conn = open_connection(db)
    try:
        return {
            Path(row["path"]).name: (row["content_status"], row["content_failure_count"])
            for row in conn.execute("SELECT * FROM files WHERE is_dir=0")
        }
    finally:
        conn.close()


def _fake_process_pools(monkeypatch, behave):
    """プロセスプールの代役。`behave(プール番号, ファイル名)` が ok / crash / hang を返す。

    空の抽出（作り直したプールの動作確認）ではファイル名が None。
    """
    pools: list[object] = []
    submitted: list[tuple[int, str]] = []

    class _Pool:
        def __init__(self) -> None:
            pools.append(self)
            self.number = len(pools)
            self.broken = False

        def submit(self, fn, items, max_bytes):
            if self.broken:
                raise indexer_module.BrokenExecutor("pool is broken")
            name = Path(items[0][1]).name if items else None
            if name is not None:
                submitted.append((self.number, name))
            action = behave(self.number, name)
            future: Future = Future()
            if action == "crash":
                self.broken = True
                future.set_exception(indexer_module.BrokenExecutor("simulated worker crash"))
            elif action == "ok":
                future.set_result(fn(items, max_bytes))
            return future

        def shutdown(self, **_kwargs) -> None:
            pass

    def make_executor(_workers: int, use_processes: bool):
        assert use_processes, "落ちる候補を UI プロセスの thread で実行してはいけません"
        return _Pool()

    monkeypatch.setattr(Indexer, "_make_executor", staticmethod(make_executor))
    return pools, submitted


def test_file_that_kills_the_worker_process_does_not_block_later_files(tmp_path, monkeypatch) -> None:
    """D-65: 実際の spawn プロセスプールで、落とすファイルだけが FAILED になる。"""
    bad = f"f02-{crashing_extractor.CRASH_MARKER}.txt"
    names = [bad if number == 2 else f"f{number:02d}.txt" for number in range(8)]
    root, db = _crash_setup(tmp_path, names)
    monkeypatch.setattr(indexer_module.extractors, "extract_batch", crashing_extractor.extract_batch)

    first = _refresh_crash(db, root)

    assert first.status == "done" and first.content_complete is False
    rows = _content_rows(db)
    assert rows.pop(bad) == ("FAILED", 1)
    assert rows == {name: ("OK", 0) for name in names if name != bad}

    _refresh_crash(db, root)
    assert _content_rows(db)[bad] == ("FAILED", 1)


def test_several_crashing_files_are_isolated_and_respect_backoff(tmp_path, monkeypatch) -> None:
    names = [f"f{number:02d}.txt" for number in range(12)]
    bad = {"f00.txt", "f05.txt", "f06.txt", "f11.txt"}
    root, db = _crash_setup(tmp_path, names)
    _pools, submitted = _fake_process_pools(
        monkeypatch, lambda _pool, name: "crash" if name in bad else "ok"
    )

    summary = _refresh_crash(db, root)

    assert summary.status == "done"
    assert _content_rows(db) == {
        name: ("FAILED", 1) if name in bad else ("OK", 0) for name in names
    }
    conn = open_connection(db)
    try:
        errors = {
            row[0] for row in conn.execute("SELECT content_error FROM files WHERE content_status='FAILED'")
        }
    finally:
        conn.close()
    assert len(errors) == 1 and "異常終了" in errors.pop()

    submitted.clear()
    _refresh_crash(db, root)
    assert submitted == []


def _make_retries_due(db) -> None:
    """次の更新までに、失敗したファイルの再試行時刻が来たことにする。"""
    conn = open_connection(db)
    try:
        conn.execute("UPDATE files SET content_retry_at=0 WHERE content_status='FAILED'")
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize("rewritten", [False, True], ids=["unchanged", "rewritten"])
def test_many_crashing_files_stop_the_update_but_never_starve_later_files(
    tmp_path, monkeypatch, rewritten
) -> None:
    """落ちるファイルが多くても 1 回の更新は終わり、更新を重ねれば後ろのファイルに必ず届く。

    落ちるファイルが更新のたびに書き換わり、失敗の記録が消えても変わらない。
    """
    monkeypatch.setattr(indexer_module, "MAX_WORKER_CRASHES", 3)
    names = [f"bad{number}.txt" for number in range(6)] + ["good.txt"]
    root, db = _crash_setup(tmp_path, names)
    pools, _submitted = _fake_process_pools(
        monkeypatch, lambda _pool, name: "crash" if name and name.startswith("bad") else "ok"
    )

    for turn in range(8):
        for name in names[:-1] if rewritten else ():
            os.utime(root / name, (1_000_000 + turn * 100, 1_000_000 + turn * 100))
        started = len(pools)
        summary = _refresh_crash(db, root)
        assert summary.status == "done" and summary.content_complete is False
        assert len(pools) - started <= 4
        _make_retries_due(db)

    rows = _content_rows(db)
    assert rows.pop("good.txt") == ("OK", 0)
    assert "OK" not in {status for status, _count in rows.values()}


@pytest.mark.parametrize("seed", range(12))
def test_every_readable_file_is_reached_whatever_keeps_crashing(tmp_path, monkeypatch, seed) -> None:
    """落ちるファイルが増える・書き換わる・再試行になる順番に関係なく、読めるファイルには必ず届く。"""
    monkeypatch.setattr(indexer_module, "MAX_WORKER_CRASHES", 3)
    rng = random.Random(seed)
    root, db = _crash_setup(tmp_path, ["bad-0.txt", "bad-1.txt", "good-0.txt", "good-1.txt"])
    _fake_process_pools(
        monkeypatch, lambda _pool, name: "crash" if name and name.startswith("bad") else "ok"
    )
    waiting: dict[str, int] = {}  # 読めるのに抽出されていないファイル → 待っている更新の回数
    added = rng.choice([0, 1, 3, 5])  # 更新のたびに増える落ちるファイル（上限の 3 件以上を含む）
    rewritten = rng.choice([0.0, 0.3, 1.0])  # 落ちるファイルが書き換わる割合

    for turn in range(1, 26):
        for number in range(added):
            (root / f"bad-{turn}-{number}.txt").write_text("本文", encoding="utf-8")
        for path in root.iterdir():
            if rng.random() < (rewritten if path.name.startswith("bad") else 0.1):
                os.utime(path, (1_000_000 + turn * 100, 1_000_000 + turn * 100))
        if rng.random() < 0.3:
            (root / f"good-new-{turn}.txt").write_text("本文", encoding="utf-8")
        crashing = sorted(root.glob("bad-*"))
        for path in rng.sample(crashing, max(0, len(crashing) - 10)):
            path.unlink()  # 落ちるファイルが限りなく増えて、届くまでの回数が延び続けないようにする
        if rng.random() < 0.3:
            _make_retries_due(db)
        _refresh_crash(db, root, workers=rng.choice([2, 4]))
        waiting = {
            name: waiting.get(name, 0) + 1
            for name, (status, _count) in _content_rows(db).items()
            if name.startswith("good") and status != "OK"
        }
        assert max(waiting.values(), default=0) <= 8, f"{turn} 回目: {waiting}"


def test_file_that_always_hangs_on_a_server_does_not_starve_its_neighbours(tmp_path, monkeypatch) -> None:
    """起動のたびに許可が 1 件へ戻る接続先でも、更新を重ねれば固まるファイル以外は抽出できる。

    1 回で済むとは限らない（固まるファイルと同時に許可を待つと、先を越されることがある）。
    失敗したファイルの再試行時刻より前に、別のファイルだけの更新が完了しても変わらない。
    """
    names = ["a-stuck.txt", *(f"b{number}.txt" for number in range(6))]
    root, db = _crash_setup(tmp_path, names)
    monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 0.5)
    release = threading.Event()
    real_extract = indexer_module.extractors.extract_batch

    def extract(items, max_bytes):
        if "stuck" in items[0][1]:
            release.wait(60)
        return real_extract(items, max_bytes)

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", extract)
    try:
        for _restart in range(10):
            for _update in ("固まる", "別のファイルだけ"):
                gate = network_throttle.AdaptiveGate(stall_seconds=0.5)
                monkeypatch.setattr(network_throttle, "get_gate", lambda _path, gate=gate: gate)
                monkeypatch.setattr(
                    indexer_module, "_EXTRACTION_THREAD_PERMITS", threading.BoundedSemaphore(4)
                )
                assert _refresh_crash(db, root, workers=4).content_complete is False
                (root / "z-changed.txt").write_text(f"本文{_restart}", encoding="utf-8")
            rows = _content_rows(db)
            assert rows.pop("a-stuck.txt")[0] == "FAILED"
            if set(rows.values()) == {("OK", 0)}:
                break
            _make_retries_due(db)
    finally:
        release.set()

    assert set(rows.values()) == {("OK", 0)}


def test_crash_recovery_marks_nothing_failed_when_new_workers_cannot_start(
    tmp_path, monkeypatch
) -> None:
    names = [f"f{number}.txt" for number in range(6)]
    root, db = _crash_setup(tmp_path, names)
    pools, _submitted = _fake_process_pools(monkeypatch, lambda _pool, _name: "crash")

    summary = _refresh_crash(db, root)

    assert summary.status == "done" and summary.content_complete is False
    assert len(pools) == 2
    assert _content_rows(db) == dict.fromkeys(names, (None, 0))


def test_cancel_stops_while_a_suspect_file_is_isolated(tmp_path, monkeypatch) -> None:
    names = [f"f{number}.txt" for number in range(6)]
    root, db = _crash_setup(tmp_path, names)
    token = CancelToken()

    def behave(pool: int, name: str | None) -> str:
        if pool == 1:
            return "crash" if name == "f1.txt" else "ok"
        if name is None:
            return "ok"
        token.cancel()
        return "hang"

    _pools, submitted = _fake_process_pools(monkeypatch, behave)

    summary = _refresh_crash(db, root, cancel=token)

    assert summary.status == "cancelled"
    assert [name for pool, name in submitted if pool == 2] == ["f1.txt"]
    rows = _content_rows(db)
    assert [name for name, (status, _count) in rows.items() if status == "FAILED"] == []


def test_stalled_isolated_file_does_not_drop_the_remaining_suspects(tmp_path, monkeypatch) -> None:
    """全候補を取り出した後でも、疑いが残っている間はパスを終えない。"""
    root, db = _crash_setup(tmp_path, ["a.txt", "b.txt"])
    monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 0.3)

    def behave(pool: int, name: str | None) -> str:
        if pool == 1:
            return "crash" if name == "b.txt" else "hang"
        return "hang" if name == "a.txt" else "ok"

    _fake_process_pools(monkeypatch, behave)

    # 窓がファイル数より広くないと、全候補を取り出した状態にならない。
    summary = _refresh_crash(db, root, workers=3)

    assert summary.status == "done" and summary.content_complete is False
    assert _content_rows(db) == {"a.txt": ("FAILED", 1), "b.txt": ("OK", 0)}


@pytest.mark.parametrize("while_abandoning", [False, True], ids=["running", "abandoning"])
@pytest.mark.parametrize("network", [False, True], ids=["process", "thread"])
def test_db_error_does_not_wait_for_a_stuck_extraction(
    tmp_path, monkeypatch, network, while_abandoning
) -> None:
    """ac6: 抽出が固まっている間に DB への書き込みが失敗したら、その抽出を待たずに戻る。

    書き込みは、ほかの結果がたまったとき（running）と、固まった抽出を打ち切るとき
    （abandoning。既定の書き込み単位では、こちらが最初の書き込みになりやすい）に起きる。
    """
    stuck = f"a-{crashing_extractor.HANG_MARKER}.txt"
    root, db = _crash_setup(tmp_path, [stuck, *(f"b{number}.txt" for number in range(6))])
    conn = open_connection(db)
    try:
        conn.execute(
            "CREATE TRIGGER fail_contents BEFORE INSERT ON contents "
            "BEGIN SELECT RAISE(ABORT, 'simulated write failure'); END"
        )
        conn.commit()
    finally:
        conn.close()
    if while_abandoning:
        # process では子プロセスの起動も含むので、遅い CI でも足りる長さにする。
        monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 1.0 if network else 5.0)
    else:
        monkeypatch.setattr(indexer_module, "CONTENT_WRITE_BATCH", 1)
    release = threading.Event()
    if network:
        real_extract = indexer_module.extractors.extract_batch

        def extract(items, max_bytes):
            if crashing_extractor.HANG_MARKER in items[0][1]:
                release.wait(60)
            return real_extract(items, max_bytes)

        monkeypatch.setattr(indexer_module, "_EXTRACTION_THREAD_PERMITS", threading.BoundedSemaphore(2))
        monkeypatch.setattr(
            Indexer, "_make_executor",
            staticmethod(lambda workers, _processes: indexer_module._DaemonThreadPoolExecutor(
                workers, thread_name_prefix="extract"
            )),
        )
    else:
        extract = crashing_extractor.extract_batch
    monkeypatch.setattr(indexer_module.extractors, "extract_batch", extract)
    before = set(multiprocessing.active_children())
    summaries: list = []
    thread = threading.Thread(target=lambda: summaries.append(_refresh_crash(db, root)), daemon=True)
    try:
        thread.start()
        thread.join(30)
        returned = not thread.is_alive()
    finally:
        release.set()

    assert returned, "固まった抽出の終了を待っている"
    assert "simulated write failure" in summaries[0].message
    assert set(multiprocessing.active_children()) <= before  # 固まったワーカーも残さない


def test_daemon_extraction_pool_preserves_parallelism_and_releases_permits(
    monkeypatch,
) -> None:
    permits = threading.BoundedSemaphore(2)
    monkeypatch.setattr(indexer_module, "_EXTRACTION_THREAD_PERMITS", permits)
    rendezvous = threading.Barrier(3)
    release = threading.Event()

    def task() -> int:
        rendezvous.wait(timeout=2.0)
        assert release.wait(timeout=2.0)
        return threading.get_ident()

    executor = Indexer._make_executor(2, False)
    try:
        first = executor.submit(task)
        second = executor.submit(task)
        rendezvous.wait(timeout=2.0)
        release.set()
        thread_ids = {
            first.result(timeout=2.0),
            second.result(timeout=2.0),
        }
    finally:
        release.set()
        executor.shutdown(wait=True, cancel_futures=True)

    assert len(thread_ids) == 2
    held = 0
    try:
        while held < 2 and permits.acquire(blocking=False):
            held += 1
        assert held == 2
    finally:
        for _index in range(held):
            permits.release()


def test_repeated_permanent_extraction_stalls_are_process_bounded_and_recover(
    tmp_path,
    monkeypatch,
) -> None:
    root = tmp_path / "data"
    root.mkdir()
    (root / "stuck.txt").write_text("停止試験", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    permits = threading.BoundedSemaphore(2)
    monkeypatch.setattr(indexer_module, "_EXTRACTION_THREAD_PERMITS", permits)
    monkeypatch.setattr(indexer_module, "EXTRACT_STUCK_SEC", 0.05)
    # このテストは停止threadの同時数上限だけを検証する。通常の更新で直後の
    # FAILED を再投入しないバックオフは、別テストで固定している。
    monkeypatch.setattr(indexer_module, "CONTENT_RETRY_INITIAL_SEC", 0)

    release = threading.Event()
    state_lock = threading.Lock()
    state = {"started": 0, "active": 0, "max_active": 0}

    def blocked_batch(items, max_bytes):
        del max_bytes
        with state_lock:
            state["started"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
        try:
            release.wait()
            return [
                (file_id, mtime, indexer_module.extractors.STATUS_OK, "回復済み", None)
                for file_id, _path, _ext, mtime in items
            ]
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(indexer_module.extractors, "extract_batch", blocked_batch)
    settings = IndexSettings(content_extensions=["txt"], extraction_workers=1)
    indexer = Indexer(db)
    summaries = []
    durations = []
    try:
        # Each timeout abandons one genuinely blocked worker.  The third
        # refresh must observe the two-worker process cap without creating a
        # third thread or waiting for either old worker.
        for _attempt in range(3):
            started = time.monotonic()
            summaries.append(
                indexer.refresh(
                    [str(root)],
                    SearchSettings(),
                    settings,
                    content_enabled=True,
                    cancel=CancelToken(),
                    on_progress=lambda _payload: None,
                )[0]
            )
            durations.append(time.monotonic() - started)
    finally:
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with state_lock:
                if state["active"] == 0:
                    break
            time.sleep(0.01)

    assert all(summary.status == "done" for summary in summaries)
    assert all(summary.content_complete is False for summary in summaries)
    assert durations[2] < 1.0
    assert state["started"] == 2
    assert state["max_active"] == 2

    # Both abandoned workers return their permit only after blocked_batch
    # really exits.  Hold every permit to prove the capacity fully recovered.
    held = 0
    deadline = time.monotonic() + 2.0
    try:
        while held < 2 and time.monotonic() < deadline:
            if permits.acquire(blocking=False):
                held += 1
            else:
                time.sleep(0.01)
        assert held == 2
    finally:
        for _index in range(held):
            permits.release()

    retry = indexer.refresh(
        [str(root)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0]
    assert retry.status == "done"
    assert retry.content_complete is True
    assert state["started"] == 3


def test_abandoned_extraction_thread_does_not_block_interpreter_exit() -> None:
    project_root = Path(__file__).resolve().parents[1]
    code = """
import threading
from nodivra.services.indexer import Indexer

started = threading.Event()
blocked = threading.Event()

def wait_forever():
    started.set()
    blocked.wait()

executor = Indexer._make_executor(1, False)
executor.submit(wait_forever)
assert started.wait(1.0)
executor.shutdown(wait=False, cancel_futures=True)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(project_root / "src")

    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=project_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_stuck_thread_window_keeps_name_search_and_defers_content(tmp_path, monkeypatch) -> None:
    """停止不能threadを増殖させず、未処理分は次回へ回す。

    内容索引が未完了でも、確定済みのファイル一覧は公開したままにする
    （名前検索は使えるまま、内容索引の不完全さは content_complete で示す）。
    """
    root = tmp_path / "data"
    root.mkdir()
    for i in range(100):
        (root / f"f{i:03d}.txt").write_text("本文テキスト " * 10, encoding="utf-8")
    db = tmp_path / "index.sqlite"

    from nodivra.services import extractors, indexer

    monkeypatch.setattr(indexer, "EXTRACT_STUCK_SEC", 0.3)
    calls = {"n": 0}

    def flaky_batch(items, max_bytes):
        calls["n"] += 1
        if calls["n"] == 1:
            time.sleep(2.0)  # 最初の窓だけ詰まらせる
        return [(fid, mt, extractors.STATUS_OK, "本文テキスト", None) for fid, _p, _e, mt in items]

    monkeypatch.setattr(extractors, "extract_batch", flaky_batch)

    started = time.monotonic()
    summaries = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1),
        content_enabled=True, cancel=CancelToken(), on_progress=lambda p: None,
    )
    elapsed = time.monotonic() - started
    assert summaries[0].content_complete is False
    assert elapsed < 1.8  # 詰まりを最後まで待たずに継続する

    conn = open_connection(db)
    try:
        ok = conn.execute("SELECT COUNT(*) FROM files WHERE content_status='OK'").fetchone()[0]
        failed = conn.execute(
            "SELECT COUNT(*) FROM files WHERE content_status='FAILED'"
        ).fetchone()[0]
        skipped = conn.execute(
            "SELECT COUNT(*) FROM files WHERE content_status='SKIPPED'"
        ).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM files WHERE is_dir=0 AND content_mtime IS NULL"
        ).fetchone()[0]
        indexed_at = conn.execute("SELECT last_indexed_at FROM roots").fetchone()[0]
        content_complete = conn.execute("SELECT content_complete FROM roots").fetchone()[0]
    finally:
        conn.close()
    assert ok == 0
    assert failed > 0
    assert skipped == 0
    assert pending > 0
    # ファイル一覧は公開したまま（名前検索は使える）、内容だけ未完了として記録する
    assert indexed_at is not None
    assert content_complete == 0
    indexer_api = Indexer(db)
    assert indexer_api.any_indexed([str(root)]) is True
    assert indexer_api.incomplete_content_roots([str(root)]) == {str(root)}
    assert IndexSearchService(db).search_names(
        parse_query("f000"), [str(root)], ext_filter=None, limit=10
    ), "内容索引が未完了でも名前検索は使えること"

    conn = open_connection(db)
    try:
        # 通常は直後の再試行を抑止する。ここでは後続の復旧経路を検証するため、
        # 時間経過後と同じ状態へ進める。
        conn.execute("UPDATE files SET content_retry_at=0 WHERE content_status='FAILED'")
        conn.commit()
    finally:
        conn.close()

    retry = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1),
        content_enabled=True, cancel=CancelToken(), on_progress=lambda p: None,
    )
    assert retry[0].status == "done"
    assert retry[0].content_complete is True
    assert retry[0].extracted == failed + pending
    assert Indexer(db).incomplete_content_roots([str(root)]) == set()


def test_content_search_reports_incompleteness_from_its_own_snapshot(tmp_path) -> None:
    """内容索引の完全性は、検索と同じスナップショットから判定する。

    検索前に別途確認する方式だと、確認後・検索前に内容索引が不完全化した場合に
    「不完全」を通知できないまま結果を返してしまう。
    """
    root = tmp_path / "data"
    root.mkdir()
    for i in range(5):
        (root / f"n{i}.txt").write_text(f"議事録 {i}", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1),
        content_enabled=True, cancel=CancelToken(), on_progress=lambda _: None,
    )

    service = IndexSearchService(db)
    assert service.search_content(
        parse_query("議事録"), [str(root)], ext_filter=None, limit=50
    )
    assert service.last_incomplete_content_roots == set()

    # 内容索引が不完全になった状態（更新の途中など）
    conn = open_connection(db)
    try:
        conn.execute("UPDATE roots SET content_complete=0")
        conn.commit()
    finally:
        conn.close()

    later = IndexSearchService(db)
    hits = later.search_content(parse_query("議事録"), [str(root)], ext_filter=None, limit=50)
    assert hits, "不完全でも取得できた結果は返す"
    assert later.last_incomplete_content_roots == {str(root)}, "不完全さを取りこぼしてはいけない"

    # 名前検索は内容索引の完全性に影響されないため判定しない
    names = IndexSearchService(db)
    names.search_names(parse_query("n1"), [str(root)], ext_filter=None, limit=50)
    assert names.last_incomplete_content_roots == set()


def test_file_replaced_by_directory_clears_content(tmp_path) -> None:
    """同名パスがファイル→フォルダに変わったら内容索引を残さない。"""
    root = tmp_path / "data"
    root.mkdir()
    target = root / "item.txt"
    target.write_text("会議の議事録", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    def do_refresh():
        return Indexer(db).refresh(
            [str(root)], SearchSettings(), IndexSettings(extraction_workers=1),
            content_enabled=True, cancel=CancelToken(), on_progress=lambda p: None,
        )

    do_refresh()
    service = IndexSearchService(db)
    assert service.search_content(parse_query("議事録"), [str(root)], ext_filter=None, limit=10)

    # ファイルを消して同名フォルダを作る
    target.unlink()
    target.mkdir()
    (target / "child.txt").write_text("中身", encoding="utf-8")
    do_refresh()

    # フォルダに変わったパスは内容検索でヒットしない
    hits = service.search_content(parse_query("議事録"), [str(root)], ext_filter=None, limit=10)
    assert hits == []
    conn = open_connection(db)
    try:
        row = conn.execute(
            "SELECT is_dir, content_status FROM files WHERE path=?", (str(target),)
        ).fetchone()
        assert row["is_dir"] == 1
        assert row["content_status"] is None
        # 内容索引件数（content_status='OK'）に残骸が残らない
        ok = conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0]
    finally:
        conn.close()
    assert ok == 1  # child.txt のみ


def test_negative_content_search_excludes_files_without_content(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    service = IndexSearchService(db)
    hits = service.search_content(parse_query("NOT 売上"), [str(root)], ext_filter=None, limit=100)
    assert [h.name for h in hits] == ["draft_memo.md"]


def test_ext_filter(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    service = IndexSearchService(db)
    hits = service.search_names(parse_query("a OR e OR o"), [str(root)], ext_filter={"png"}, limit=100)
    assert {h.name for h in hits} == {"photo.png"}


def test_incremental_refresh_detects_changes(workspace) -> None:
    root, db = workspace
    refresh(root, db)

    # 追加・削除・変更
    (root / "docs" / "new_plan.txt").write_text("新しい計画", encoding="utf-8")
    (root / "photo.png").unlink()
    target = root / "docs" / "report_2024.txt"
    time.sleep(0.01)
    target.write_text("改訂版の報告書", encoding="utf-8")
    os.utime(target, (time.time() + 5, time.time() + 5))

    summaries = refresh(root, db)
    assert summaries[0].status == "done"
    assert summaries[0].file_count == 4  # 3 ファイル + docs フォルダ

    service = IndexSearchService(db)
    assert service.search_names(parse_query("photo"), [str(root)], ext_filter=None, limit=10) == []
    hits = service.search_content(parse_query("改訂版"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["report_2024.txt"]
    hits = service.search_content(parse_query("新しい計画"), [str(root)], ext_filter=None, limit=10)
    assert [h.name for h in hits] == ["new_plan.txt"]


def test_content_refresh_detects_size_change_when_mtime_is_unchanged(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    target = root / "docs" / "report_2024.txt"
    original_mtime = target.stat().st_mtime
    target.write_text("replacement content with a different size", encoding="utf-8")
    os.utime(target, (original_mtime, original_mtime))

    summaries = refresh(root, db)

    assert summaries[0].status == "done"
    service = IndexSearchService(db)
    assert service.search_content(
        parse_query("売上"), [str(root)], ext_filter=None, limit=10
    ) == []
    hits = service.search_content(
        parse_query("replacement content"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]


def test_refresh_without_content_clears_stale_content(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    target = root / "docs" / "report_2024.txt"
    target.write_text("差し替え後", encoding="utf-8")
    os.utime(target, (time.time() + 5, time.time() + 5))

    refresh(root, db, content=False)

    service = IndexSearchService(db)
    assert service.search_content(parse_query("売上"), [str(root)], ext_filter=None, limit=10) == []
    assert service.search_content(parse_query("差し替え後"), [str(root)], ext_filter=None, limit=10) == []


def test_overlapping_roots_are_indexed_independently(tmp_path) -> None:
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    (child / "nested.txt").write_text("nested content", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    summaries = Indexer(db).refresh(
        [str(parent), str(child)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )

    assert [summary.status for summary in summaries] == ["done", "done"]
    service = IndexSearchService(db)
    child_hits = service.search_names(
        parse_query("nested"), [str(child)], ext_filter=None, limit=10
    )
    combined_hits = service.search_names(
        parse_query("nested"), [str(parent), str(child)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in child_hits] == ["nested.txt"]
    assert [hit.name for hit in combined_hits] == ["nested.txt"]


def test_newer_child_index_overrides_stale_parent_rows(tmp_path) -> None:
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    old_file = child / "old.txt"
    old_file.write_text("old parent content", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(extraction_workers=1)

    parent_summary = indexer.refresh(
        [str(parent)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )
    assert parent_summary[0].status == "done"

    old_file.unlink()
    new_file = child / "new.txt"
    new_file.write_text("new child content", encoding="utf-8")
    child_summary = indexer.refresh(
        [str(child)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )
    assert child_summary[0].status == "done"

    service = IndexSearchService(db)
    roots = [str(parent), str(child)]
    assert service.search_names(
        parse_query("old"), roots, ext_filter=None, limit=10
    ) == []
    new_hits = service.search_names(
        parse_query("new"), roots, ext_filter=None, limit=10
    )
    assert [hit.name for hit in new_hits] == ["new.txt"]
    assert service.search_content(
        parse_query("old parent"), roots, ext_filter=None, limit=10
    ) == []
    content_hits = service.search_content(
        parse_query("new child"), roots, ext_filter=None, limit=10
    )
    assert [hit.name for hit in content_hits] == ["new.txt"]
    assert service.content_text(str(new_file)) == "new child content"


def test_newer_parent_index_overrides_stale_child_rows(tmp_path) -> None:
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    old_file = child / "old.txt"
    old_file.write_text("old child content", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(extraction_workers=1)

    assert indexer.refresh(
        [str(child)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    old_file.unlink()
    new_file = child / "new.txt"
    new_file.write_text("new parent content", encoding="utf-8")
    assert indexer.refresh(
        [str(parent)],
        SearchSettings(),
        settings,
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    service = IndexSearchService(db)
    roots = [str(parent), str(child)]
    assert service.search_names(
        parse_query("old"), roots, ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_names(
        parse_query("new"), roots, ext_filter=None, limit=10
    )] == ["new.txt"]
    assert service.search_content(
        parse_query("old child"), roots, ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_content(
        parse_query("new parent"), roots, ext_filter=None, limit=10
    )] == ["new.txt"]
    assert service.content_text(str(new_file)) == "new parent content"


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_newer_child_index_overrides_parent_with_different_path_case(tmp_path) -> None:
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    old_file = child / "old.txt"
    old_file.write_text("old", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(extraction_workers=1)
    parent_path = str(parent).upper()

    assert indexer.refresh(
        [parent_path],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    old_file.unlink()
    (child / "new.txt").write_text("new", encoding="utf-8")
    assert indexer.refresh(
        [str(child)],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    service = IndexSearchService(db)
    roots = [parent_path, str(child)]
    assert service.search_names(
        parse_query("old"), roots, ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_names(
        parse_query("new"), roots, ext_filter=None, limit=10
    )] == ["new.txt"]


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_overlapping_roots_use_unicode_casefold_on_windows(tmp_path) -> None:
    parent = tmp_path / "Ädata"
    child = parent / "docs"
    child.mkdir(parents=True)
    old_file = child / "old.txt"
    old_file.write_text("old", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(extraction_workers=1)
    parent_path = str(parent).replace("Ädata", "äDATA")

    assert indexer.refresh(
        [parent_path],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    old_file.unlink()
    (child / "new.txt").write_text("new", encoding="utf-8")
    assert indexer.refresh(
        [str(child)],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    service = IndexSearchService(db)
    roots = [parent_path, str(child)]
    assert service.search_names(
        parse_query("old"), roots, ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_names(
        parse_query("new"), roots, ext_filter=None, limit=10
    )] == ["new.txt"]


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_overlapping_descendant_name_uses_unicode_casefold_on_windows(tmp_path) -> None:
    parent = tmp_path / "data"
    child = parent / "Ädocs"
    child.mkdir(parents=True)
    old_file = child / "old.txt"
    old_file.write_text("old", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    settings = IndexSettings(extraction_workers=1)

    assert indexer.refresh(
        [str(parent)],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    old_file.unlink()
    (child / "new.txt").write_text("new", encoding="utf-8")
    child_alias = str(child).replace("Ädocs", "äDOCS")
    assert indexer.refresh(
        [child_alias],
        SearchSettings(),
        settings,
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )[0].status == "done"

    service = IndexSearchService(db)
    roots = [str(parent), child_alias]
    assert service.search_names(
        parse_query("old"), roots, ext_filter=None, limit=10
    ) == []
    assert [hit.name for hit in service.search_names(
        parse_query("new"), roots, ext_filter=None, limit=10
    )] == ["new.txt"]


def test_search_rejects_mixed_indexed_and_unindexed_roots(tmp_path) -> None:
    """要求ルートが一つでも未索引なら、部分結果を完全として公開しない。"""
    parent = tmp_path / "data"
    child = parent / "docs"
    child.mkdir(parents=True)
    (child / "nested.txt").write_text("nested content", encoding="utf-8")
    db = tmp_path / "index.sqlite"

    summaries = Indexer(db).refresh(
        [str(child)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )
    assert summaries[0].status == "done"

    # 親には roots 行があっても完走日時がなければ、子を包含したとはみなさない。
    conn = open_connection(db)
    try:
        conn.execute("INSERT INTO roots(path) VALUES(?)", (str(parent),))
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    name_hits = service.search_names(
        parse_query("nested"), [str(parent), str(child)], ext_filter=None, limit=10
    )
    assert name_hits == []
    assert service.last_missing_roots == [str(parent)]
    content_hits = service.search_content(
        parse_query("content"), [str(parent), str(child)], ext_filter=None, limit=10
    )
    assert content_hits == []
    assert service.last_missing_roots == [str(parent)]


def test_remove_root_deletes_data(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    indexer = Indexer(db)
    result = indexer.remove_root(str(root))
    assert result["removed"] is True
    assert result["files"] == 4
    assert result["contents"] == 2
    assert result["size_before"] >= 0
    assert result["size_after"] >= 0
    assert result["reclaimable_bytes"] >= 0
    status = indexer.root_status([str(root)])
    assert status[str(root)] == {"indexed": False}
    service = IndexSearchService(db)
    assert service.search_names(parse_query("report"), [str(root)], ext_filter=None, limit=10) == []
    assert indexer.remove_root(str(root)) == {
        "removed": False,
        "files": 0,
        "contents": 0,
        "size_before": result["size_after"],
        "size_after": result["size_after"],
        "reclaimable_bytes": 0,
    }


def test_remove_root_rolls_back_all_tables_on_failure(workspace, monkeypatch) -> None:
    root, db = workspace
    refresh(root, db)
    real_conn = open_connection(db)

    class FailingConnection:
        def execute(self, sql, params=()):
            if sql.startswith("DELETE FROM files "):
                raise sqlite3.OperationalError("injected delete failure")
            return real_conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(real_conn, name)

    monkeypatch.setattr(
        "nodivra.services.indexer.open_connection",
        lambda _path: FailingConnection(),
    )
    with pytest.raises(sqlite3.OperationalError, match="injected"):
        Indexer(db).remove_root(str(root))

    conn = open_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM roots WHERE path=?", (str(root),)).fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 4
        assert conn.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 2
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()
    service = IndexSearchService(db)
    assert [hit.name for hit in service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )] == ["report_2024.txt"]
    assert [hit.name for hit in service.search_content(
        parse_query("売上"), [str(root)], ext_filter=None, limit=10
    )] == ["report_2024.txt"]


def test_remove_root_cancellation_rolls_back_and_keeps_searchable_data(
    workspace,
) -> None:
    root, db = workspace
    refresh(root, db)
    token = CancelToken()

    def cancel_before_delete(payload: dict) -> None:
        if payload["current"] == "索引データを削除中...":
            token.cancel()

    result = Indexer(db).remove_root(
        str(root),
        cancel=token,
        on_progress=cancel_before_delete,
    )

    assert result["cancelled"] is True
    assert result["removed"] is False
    assert Indexer(db).root_status([str(root)])[str(root)]["indexed"] is True
    service = IndexSearchService(db)
    assert [hit.name for hit in service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )] == ["report_2024.txt"]
    assert [hit.name for hit in service.search_content(
        parse_query("売上"), [str(root)], ext_filter=None, limit=10
    )] == ["report_2024.txt"]


def test_optimize_database_reduces_size_and_keeps_search(tmp_path) -> None:
    root = tmp_path / "data"
    root.mkdir()
    for i in range(400):
        (root / f"f{i:03d}.txt").write_text("検索対象テキスト " * 40, encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)

    def do_refresh():
        indexer.refresh([str(root)], SearchSettings(), IndexSettings(extraction_workers=1),
                        content_enabled=True, cancel=CancelToken(), on_progress=lambda p: None)

    do_refresh()
    conn = open_connection(db)
    try:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_files_root_generation ON files(root_id, generation)"
        )
        conn.commit()
    finally:
        conn.close()
    # 半数を削除して断片化させる
    import os
    for i in range(0, 400, 2):
        os.remove(root / f"f{i:03d}.txt")
    do_refresh()

    before = indexer.database_size()
    steps: list = []
    result = indexer.optimize_database(on_progress=lambda p: steps.append(p))
    after = indexer.database_size()

    assert result["cancelled"] is False
    assert result["size_before"] >= result["size_after"]
    assert after <= before
    # 4 段階（FTS 統合 / ANALYZE / VACUUM / WAL 切詰め）の開始通知に加え、
    # 完了通知（done=total=4）が最後に1回追加される（W1）。
    assert len(steps) == 5
    assert [s["done"] for s in steps] == [0, 1, 2, 3, 4]
    assert all(s["total"] == 4 for s in steps)
    conn = open_connection(db)
    try:
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' "
            "AND name='idx_files_root_generation'"
        ).fetchone() is None
    finally:
        conn.close()
    # 最適化後も内容検索は機能する
    service = IndexSearchService(db)
    hits = service.search_content(parse_query("検索対象"), [str(root)], ext_filter=None, limit=500)
    assert len(hits) == 200  # 残り 200 件


def test_optimize_database_can_cancel_safely_between_steps(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    token = CancelToken()
    steps: list[str] = []

    def on_progress(payload: dict) -> None:
        steps.append(payload["current"])
        if len(steps) == 2:
            token.cancel()

    result = Indexer(db).optimize_database(on_progress=on_progress, cancel=token)

    assert result["cancelled"] is True
    assert len(steps) == 2
    assert result["size_before"] >= 0
    assert result["size_after"] >= 0
    service = IndexSearchService(db)
    hits = service.search_content(parse_query("売上"), [str(root)], ext_filter=None, limit=10)
    assert [hit.name for hit in hits] == ["report_2024.txt"]
    conn = open_connection(db)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_optimize_database_handles_sqlite_progress_interrupt(workspace, monkeypatch) -> None:
    root, db = workspace
    refresh(root, db)
    token = CancelToken()
    real_conn = open_connection(db)

    class InterruptingConnection:
        def __init__(self) -> None:
            self.progress_handler = None

        def set_progress_handler(self, handler, steps):
            self.progress_handler = handler
            return real_conn.set_progress_handler(handler, steps)

        def execute(self, sql, params=()):
            if sql == "ANALYZE":
                token.cancel()
                assert self.progress_handler is not None
                assert self.progress_handler() == 1
                raise sqlite3.OperationalError("interrupted")
            return real_conn.execute(sql, params)

        def __getattr__(self, name):
            return getattr(real_conn, name)

    monkeypatch.setattr(
        "nodivra.services.indexer.open_connection",
        lambda _path: InterruptingConnection(),
    )
    result = Indexer(db).optimize_database(cancel=token)

    assert result["cancelled"] is True
    conn = open_connection(db)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_all_progress_payloads_satisfy_the_phase_contract(tmp_path) -> None:
    """W1: `on_progress` の契約をフェーズ横断で固定する。

    契約: `phase` は必須で `PHASES` のいずれか。`done`/`total` は対で
    現れるか、どちらも現れないかのどちらか（片方だけの半端な状態を許さない）。
    現れる場合は非負の整数で、単位が一致していれば `done<=total`
    （`total==0` は「対象なし」を意味し、この場合は比較しない）。
    """
    from nodivra.ui.progress_panel import PHASES

    phase_keys = {spec.key for spec in PHASES}
    root = tmp_path / "data"
    root.mkdir()
    for i in range(5):
        (root / f"f{i}.txt").write_text("内容 " * 5, encoding="utf-8")
    db = tmp_path / "index.sqlite"

    payloads: list[dict] = []
    Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(extraction_workers=1, scan_workers=4),
        content_enabled=True, cancel=CancelToken(), on_progress=payloads.append,
    )
    Indexer(db).optimize_database(on_progress=payloads.append)
    Indexer(db).remove_root(str(root), on_progress=payloads.append)

    assert payloads  # 何も送っていなければ検証自体が成立しない
    seen_phases = set()
    for payload in payloads:
        assert "phase" in payload, payload
        phase = payload["phase"]
        assert phase in phase_keys, f"未知の phase: {phase!r}"
        seen_phases.add(phase)
        done = payload.get("done")
        total = payload.get("total")
        assert (done is None) == (total is None), f"{phase}: done/totalが片方だけ ({payload})"
        if done is not None:
            assert isinstance(done, int) and not isinstance(done, bool), payload
            assert isinstance(total, int) and not isinstance(total, bool), payload
            assert done >= 0 and total >= 0, payload
            if total > 0:
                assert done <= total, payload
    # scan/write/content/optimize/remove は今回のシナリオで必ず送られるはず。
    assert {"scan", "write", "content", "optimize", "remove"} <= seen_phases


def test_remove_orphans_dry_run_counts_without_deleting(workspace) -> None:
    """確認ダイアログ用の事前カウント。dry_run では何も削除しない。"""
    root, db = workspace
    refresh(root, db)
    (root / "docs" / "report_2024.txt").unlink()

    result = Indexer(db).remove_orphans(dry_run=True)

    assert result["dry_run"] is True
    assert result["orphans"] == 1
    assert result["deleted"] == 0
    conn = open_connection(db)
    try:
        count = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    finally:
        conn.close()
    assert count == 4  # dry_run は本当に何も消していない


def test_remove_orphans_deletes_only_rows_whose_real_file_is_gone(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    removed_path = root / "docs" / "report_2024.txt"
    removed_path.unlink()

    result = Indexer(db).remove_orphans()

    assert result["cancelled"] is False
    assert result["deleted"] == 1
    assert result["skipped_roots"] == []
    conn = open_connection(db)
    try:
        remaining = {
            str(r["path"]) for r in conn.execute("SELECT path FROM files WHERE is_dir=0")
        }
    finally:
        conn.close()
    assert str(removed_path) not in remaining
    assert str(root / "docs" / "draft_memo.md") in remaining
    assert Indexer(db).root_status([str(root)])[str(root)]["file_count"] == 3
    # 実ファイルは一切変更されない（他のファイルはそのまま存在する）。
    assert (root / "docs" / "draft_memo.md").exists()
    assert (root / "photo.png").exists()


def test_remove_orphans_skips_a_root_that_is_entirely_unreachable(workspace, monkeypatch) -> None:
    """ルートフォルダごと消えている（USB/ネットワーク切断）とき、1件も消さない。"""
    root, db = workspace
    refresh(root, db)

    monkeypatch.setattr(indexer_module.os.path, "isdir", lambda _p: False)
    result = Indexer(db).remove_orphans()

    assert result["deleted"] == 0
    assert result["skipped_roots"] == [str(root)]
    conn = open_connection(db)
    try:
        count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        conn.close()
    assert count == 4  # REV-... workspace の既定件数（3ファイル+1フォルダ）と不変


def test_remove_orphans_treats_permission_errors_as_existing(workspace, monkeypatch) -> None:
    """`PermissionError` は「存在する」扱いにし、削除しない（不明を削除側へ倒さない）。"""
    root, db = workspace
    refresh(root, db)
    target = str(root / "docs" / "report_2024.txt")

    real_lstat = indexer_module.os.lstat

    def flaky_lstat(path, *args, **kwargs):
        if str(path) == target:
            raise PermissionError("denied")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(indexer_module.os, "lstat", flaky_lstat)
    result = Indexer(db).remove_orphans()

    assert result["deleted"] == 0
    conn = open_connection(db)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM files WHERE path=?", (target,)
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1  # 権限エラーだけでは消さない


def test_remove_orphans_never_touches_real_files_or_folders(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    before = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))

    Indexer(db).remove_orphans()

    after = sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))
    assert after == before


def test_remove_orphans_cancels_between_batches_and_keeps_finished_batches(
    tmp_path, monkeypatch
) -> None:
    """バッチ間でキャンセルでき、確定済みバッチはキャンセル後も保持される。

    どのファイルが何バッチ目に処理されるかという走査順の仮定を置かず、
    「孤児の総数 > バッチサイズ」にして、1バッチ確定後に中断すれば
    バッチサイズぶんだけ確定し、残りは手つかずのまま残ることを固定する。
    """
    root = tmp_path / "data"
    root.mkdir()
    for i in range(6):
        (root / f"f{i}.txt").write_text("x", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(root, db, content=False)
    for i in range(6):
        (root / f"f{i}.txt").unlink()  # 全件を孤児化する

    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 2)  # 6件 -> 2,2,2 の3バッチ
    token = CancelToken()
    progress: list[dict] = []

    def on_progress(payload: dict) -> None:
        progress.append(payload)
        token.cancel()  # 最初のバッチ確定直後に中断を要求する

    result = Indexer(db).remove_orphans(cancel=token, on_progress=on_progress)

    assert result["cancelled"] is True
    assert len(progress) == 1
    assert result["checked"] == 2
    assert result["deleted"] == 2  # 1バッチ目（2件）は確定済みのまま保持される

    conn = open_connection(db)
    try:
        remaining = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    finally:
        conn.close()
    # 6件中2件だけ消え、残り4件は2・3バッチ目が実行されず手つかずのまま。
    assert remaining == 4
    assert Indexer(db).root_status([str(root)])[str(root)]["file_count"] == 4


def _make_orphan_tree(tmp_path, count: int):
    """`count` 件のファイルを索引し、1件に手動タグを付けて、(root, db, manual_path) を返す。"""
    root = tmp_path / "share"
    root.mkdir()
    for i in range(count):
        (root / f"f{i:03}.txt").write_text("x", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(root, db, content=False)
    manual = root / f"f{count - 1:03}.txt"  # file_id が最大＝最後のバッチに入る
    conn = open_connection(db)
    try:
        file_id = conn.execute("SELECT file_id FROM files WHERE path=?", (str(manual),)).fetchone()[0]
        replace_tags(conn, file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()
    return root, db, manual


def _count_rows_and_manual_tags(db) -> tuple[int, int]:
    conn = open_connection(db)
    try:
        rows = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        tags = int(
            conn.execute(
                "SELECT COUNT(*) FROM file_tags ft JOIN tags t ON t.tag_id=ft.tag_id WHERE t.name='重要'"
            ).fetchone()[0]
        )
    finally:
        conn.close()
    return rows, tags


def test_remove_orphans_stops_when_the_root_vanishes_mid_run(tmp_path, monkeypatch) -> None:
    """Q-37/R1: 本実行の途中でルートが見えなくなったら、以降のバッチを1件も消さない。

    切断後の `lstat` はすべて `FileNotFoundError` になるため、確認を省くと
    残りの全行（手動タグごと）を「実体なし」として消してしまう。
    """
    root, db, manual = _make_orphan_tree(tmp_path, 12)
    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 4)  # 3バッチ（4件ずつ）
    offline = tmp_path / "offline"
    seen = {"calls": 0}
    original = indexer_module._entry_is_orphaned

    def vanishing(path: str) -> bool:
        seen["calls"] += 1
        if seen["calls"] == 5:  # 2バッチ目の最初の行で共有が切断される
            root.rename(offline)
        return original(path)

    monkeypatch.setattr(indexer_module, "_entry_is_orphaned", vanishing)

    result = Indexer(db).remove_orphans()

    if not root.exists():
        offline.rename(root)  # 後始末
    rows, tags = _count_rows_and_manual_tags(db)
    assert rows == 12, f"切断後のバッチを消した: 残り {rows} 件（期待 12）"
    assert tags == 1, "手動タグが消えた"
    assert result["deleted"] == 0
    assert result["interrupted_roots"] == [str(root)]
    assert result["cancelled"] is False


def test_remove_orphans_dry_run_reports_a_root_that_vanishes_mid_run(tmp_path, monkeypatch) -> None:
    root, db, _manual = _make_orphan_tree(tmp_path, 8)
    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 4)
    offline = tmp_path / "offline"
    seen = {"calls": 0}
    original = indexer_module._entry_is_orphaned

    def vanishing(path: str) -> bool:
        seen["calls"] += 1
        if seen["calls"] == 5:
            root.rename(offline)
        return original(path)

    monkeypatch.setattr(indexer_module, "_entry_is_orphaned", vanishing)

    result = Indexer(db).remove_orphans(dry_run=True)

    offline.rename(root)
    assert result["orphans"] == 0, "切断後の判定を孤児として数えた"
    assert result["interrupted_roots"] == [str(root)]


def test_remove_orphans_stops_before_exceeding_the_confirmed_count(tmp_path, monkeypatch) -> None:
    """Q-37/R1: 利用者が確認した件数を超える削除は、そのバッチを消さずに止まる。"""
    root, db, _manual = _make_orphan_tree(tmp_path, 12)
    for i in range(3):
        (root / f"f{i:03}.txt").unlink()  # 確認時点の孤児は3件
    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 4)
    dry = Indexer(db).remove_orphans(dry_run=True)
    assert dry["orphans"] == 3
    for i in range(3, 8):
        (root / f"f{i:03}.txt").unlink()  # 確認後に、さらに5件が実体を失う

    indexer = Indexer(db)
    indexer.confirmed_orphans = dry["orphans"]
    result = indexer.remove_orphans()

    rows, _tags = _count_rows_and_manual_tags(db)
    assert rows >= 12 - 3, f"確認した3件を超えて {12 - rows} 件を消した"
    assert result["deleted"] <= 3
    assert result["exceeded_confirmed"] is True


def test_remove_orphans_without_a_confirmed_count_keeps_the_old_behaviour(tmp_path) -> None:
    root, db, _manual = _make_orphan_tree(tmp_path, 6)
    for i in range(4):
        (root / f"f{i:03}.txt").unlink()

    result = Indexer(db).remove_orphans()

    assert result["deleted"] == 4
    assert result["exceeded_confirmed"] is False
    assert result["interrupted_roots"] == []


def test_remove_orphans_treats_a_windows_disconnect_errno_like_a_missing_file(
    tmp_path, monkeypatch
) -> None:
    """切断された共有は ERROR_BAD_NETPATH(53) 等でも FileNotFoundError になる（実機では未確認）。"""
    root, db, _manual = _make_orphan_tree(tmp_path, 8)
    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 4)
    state = {"calls": 0, "offline": False}
    real_lstat = os.lstat
    real_isdir = os.path.isdir

    def lstat(path, *args, **kwargs):
        state["calls"] += 1
        if state["calls"] == 5:
            state["offline"] = True
        if state["offline"] and str(path).startswith(str(root)):
            error = FileNotFoundError(2, "The network path was not found")
            error.winerror = 53
            raise error
        return real_lstat(path, *args, **kwargs)

    def isdir(path):
        if state["offline"] and str(path) == str(root):
            return False
        return real_isdir(path)

    monkeypatch.setattr(indexer_module.os, "lstat", lstat)
    monkeypatch.setattr(indexer_module.os.path, "isdir", isdir)

    result = Indexer(db).remove_orphans()

    monkeypatch.undo()
    rows, tags = _count_rows_and_manual_tags(db)
    assert rows == 8 and tags == 1
    assert result["deleted"] == 0
    assert result["interrupted_roots"] == [str(root)]


def test_remove_orphans_keeps_content_search_consistent_after_deletion(workspace) -> None:
    """削除後も検索の整合性が保たれる（FTS 側の行もトリガー経由で消える）。"""
    root, db = workspace
    refresh(root, db)
    (root / "docs" / "report_2024.txt").unlink()

    Indexer(db).remove_orphans()

    service = IndexSearchService(db)
    assert service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    ) == []
    assert service.search_content(
        parse_query("売上"), [str(root)], ext_filter=None, limit=10
    ) == []
    conn = open_connection(db)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        # 参照する files 行が消えた content_fts 側の行も残っていない。
        orphan_fts_rows = conn.execute(
            "SELECT COUNT(*) FROM content_fts WHERE rowid NOT IN (SELECT file_id FROM files)"
        ).fetchone()[0]
        assert orphan_fts_rows == 0
    finally:
        conn.close()


def test_any_indexed(workspace) -> None:
    root, db = workspace
    indexer = Indexer(db)
    assert indexer.any_indexed([str(root)]) is False
    refresh(root, db)
    assert indexer.any_indexed([str(root)]) is True


def test_refresh_with_no_roots_is_a_no_op(tmp_path) -> None:
    db = tmp_path / "index.sqlite"

    summaries = Indexer(db).refresh(
        [],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _payload: None,
    )

    assert summaries == []
    assert not db.exists()


def test_indexed_root_paths_distinguishes_all_partial_and_none(tmp_path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "one.txt").write_text("one", encoding="utf-8")
    (second / "two.txt").write_text("two", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    indexer = Indexer(db)
    roots = [str(first), str(second)]

    assert indexer.indexed_root_paths(roots) == set()
    indexer.refresh(
        [str(first)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )
    assert indexer.indexed_root_paths(roots) == {str(first)}
    indexer.refresh(
        [str(second)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda p: None,
    )
    assert indexer.indexed_root_paths(roots) == set(roots)
    assert indexer.indexed_root_paths([]) == set()


def test_live_search_streams_hits(workspace) -> None:
    root, _db = workspace
    collected: list = []
    summary = LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("report OR photo").ast),
        ext_filter=None,
        max_results=100,
        workers=4,
        include_hidden=False,
        excluded_dirs=[".git"],
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert summary.hit_count == 2
    assert summary.dir_count == 2
    assert {h.name for h in collected} == {"report_2024.txt", "photo.png"}


def test_live_search_overlapping_roots_do_not_duplicate_hits(tmp_path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    target = child / "only_once.txt"
    target.touch()
    collected: list = []

    summary = LiveSearchService().search(
        [str(child), str(parent), str(parent) + os.sep],
        compile_matcher(parse_query("only_once").ast),
        ext_filter=None,
        max_results=10,
        workers=4,
        include_hidden=False,
        excluded_dirs=[],
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda _payload: None,
    )

    assert summary.hit_count == 1
    assert summary.dir_count == 2
    assert [hit.path for hit in collected] == [str(target)]


def test_live_search_finds_folders(workspace) -> None:
    root, _db = workspace
    collected: list = []
    LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("docs").ast),
        ext_filter=None,
        max_results=100,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert [(h.name, h.is_dir) for h in collected] == [("docs", True)]


def test_live_search_max_results_truncates(workspace) -> None:
    root, _db = workspace
    collected: list = []
    summary = LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("t OR n OR p").ast),
        ext_filter=None,
        max_results=1,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert summary.truncated is True
    assert len(collected) == 1


def _cancel_during_tag_backfill(workspace, monkeypatch, tag_side_effect):
    """タグ補完フェーズだけで中断させ、そのときの報告内容を返す。"""
    root, db = workspace
    token = CancelToken()

    def cancelling_backfill(conn, root_id, **kwargs):
        token.cancel()
        return tag_side_effect(conn, root_id, **kwargs)

    monkeypatch.setattr(
        "nodivra.services.indexer.auto_tag_untagged", cancelling_backfill
    )
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=token,
        on_progress=lambda _: None,
    )
    return root, db, summary[0]


def test_cancel_during_tag_backfill_does_not_claim_the_index_is_unchanged(
    workspace, monkeypatch
) -> None:
    """一覧を commit した後の中断を「前回の状態のまま」と報告してはならない。"""
    root, db, summary = _cancel_during_tag_backfill(
        workspace, monkeypatch, lambda conn, root_id, **kwargs: 0
    )

    assert summary.status == "cancelled"
    assert "前回の状態のまま" not in summary.message
    assert "反映後に中断" in summary.message

    # 報告どおり、一覧は実際に公開されている。
    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]


def test_cancel_during_tag_backfill_reports_incomplete_tag_filtering(
    workspace, monkeypatch
) -> None:
    """公開済み一覧でも未タグ行が残るため、タグ絞り込みの欠落を隠さない。"""
    _root, _db, summary = _cancel_during_tag_backfill(
        workspace, monkeypatch, lambda conn, root_id, **kwargs: 0
    )

    assert summary.status == "cancelled"
    assert "タグの補完に未処理が残りました" in summary.message


def test_interrupt_inside_tag_backfill_keeps_the_published_file_list(
    workspace, monkeypatch
) -> None:
    """補完中に SQLite 割り込みが起きても、公開済み一覧は残り誤報しない。"""

    def interrupted(conn, root_id, **kwargs):
        raise sqlite3.OperationalError("interrupted")

    root, db, summary = _cancel_during_tag_backfill(workspace, monkeypatch, interrupted)

    assert summary.status == "cancelled"
    assert "前回の状態のまま" not in summary.message

    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]


def test_tag_backfill_runs_without_an_armed_interrupt_handler(
    workspace, monkeypatch
) -> None:
    """補完フェーズでは中断ハンドラを外しておく（中断=ロールバックの誤報を防ぐ）。"""
    root, db = workspace
    observed = []

    def record_handler_state(conn, root_id, **kwargs):
        # 進捗ハンドラ(n=1000)が張られたままなら、この長い走査で割り込みが入る。
        interrupted = False
        try:
            conn.execute(
                "WITH RECURSIVE c(x) AS ("
                "  SELECT 1 UNION ALL SELECT x+1 FROM c WHERE x<200000"
                ") SELECT COUNT(*) FROM c"
            ).fetchone()
        except sqlite3.OperationalError:
            interrupted = True
        observed.append(interrupted)
        return 0

    token = CancelToken()

    def cancel_then_record(conn, root_id, **kwargs):
        token.cancel()
        return record_handler_state(conn, root_id, **kwargs)

    monkeypatch.setattr(
        "nodivra.services.indexer.auto_tag_untagged", cancel_then_record
    )
    Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=token,
        on_progress=lambda _: None,
    )
    assert observed == [False]


def test_tag_backfill_failure_does_not_report_the_publish_as_an_error(
    workspace, monkeypatch
) -> None:
    """一覧を commit 済みなら、タグ補完の失敗で status="error" / file_count=0 にしない。

    タグは付加情報で、未タグ行は次回更新で補完される。ここで例外を投げ返すと
    呼び出し側の scan_applied が False のままとなり、実際には索引を差し替えたのに
    「何も反映していない」体で報告してしまう。
    """
    root, db = workspace

    def disk_full(conn, root_id, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr("nodivra.services.indexer.auto_tag_untagged", disk_full)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _: None,
    )[0]

    assert summary.status == "done"
    assert summary.file_count > 0

    # 報告どおり、一覧は実際に公開されている。
    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [str(root)], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["report_2024.txt"]


def test_untagged_rows_survive_a_failed_backfill_for_the_next_refresh(
    workspace, monkeypatch
) -> None:
    """補完が落ちても tags_initialized=0 が残り、次回更新で補完される。"""
    root, db = workspace
    calls = []
    real = tags_module.auto_tag_untagged

    def fail_once(conn, root_id, **kwargs):
        calls.append(root_id)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database or disk is full")
        return real(conn, root_id, **kwargs)

    monkeypatch.setattr("nodivra.services.indexer.auto_tag_untagged", fail_once)
    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM files WHERE tags_initialized=0 AND is_dir=0"
        ).fetchone()[0] > 0
    finally:
        conn.close()

    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM files WHERE tags_initialized=0 AND is_dir=0"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_incomplete_tag_backfill_is_reported_not_hidden(workspace, monkeypatch) -> None:
    """未タグが残ったら、タグ絞り込みが不完全になり得ることを報告する。

    黙って "done" だけ返すと、タグで絞った検索結果が理由もなく一部欠ける。
    """
    root, db = workspace

    def stop_immediately(conn, root_id, **kwargs):
        return 0  # 何も補完しないまま戻る

    monkeypatch.setattr("nodivra.services.indexer.auto_tag_untagged", stop_immediately)
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _: None,
    )[0]

    assert summary.status == "done"
    assert "タグの補完に未処理が残りました" in summary.message


def test_complete_tag_backfill_reports_no_tag_warning(workspace) -> None:
    """補完しきったときに、余計な不完全警告を出さない。"""
    summary = refresh(*workspace, content=False)[0]

    assert summary.status == "done"
    assert "タグの補完に未処理" not in summary.message


def test_tag_backfill_emits_progress_so_the_ui_does_not_look_hung(workspace) -> None:
    """補完工程は割り込みハンドラを外して長時間走るため、進捗が必要。"""
    root, db = workspace
    seen = []

    def record(payload) -> None:
        current = payload.get("current", "")
        if "タグを補完中" in current:
            seen.append(current)

    Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=record,
    )

    assert seen, "タグ補完の進捗が一度も報告されていない"


class _RaisingConn:
    def __init__(self, exc):
        self._exc = exc

    def execute(self, *_args, **_kwargs):
        raise self._exc


def test_transient_failure_in_the_tag_check_is_treated_as_incomplete() -> None:
    """ロック等の一過性失敗は判定不能。False（問題なし）へ丸めない。"""
    conn = _RaisingConn(sqlite3.OperationalError("database is locked"))

    assert Indexer._has_untagged_files(conn, 1) is True


def test_database_corruption_in_the_tag_check_propagates() -> None:
    """破損は「タグ未処理の注意」へ格下げせず送出する。"""
    conn = _RaisingConn(sqlite3.DatabaseError("database disk image is malformed"))

    with pytest.raises(sqlite3.DatabaseError, match="malformed"):
        Indexer._has_untagged_files(conn, 1)


def test_corruption_during_the_tag_check_is_reported_as_a_refresh_error(
    workspace, monkeypatch
) -> None:
    """送出された破損が、完了ではなく更新エラーとして利用者に届く。"""
    root, db = workspace

    def corrupt(_conn, _root_id):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(Indexer, "_has_untagged_files", staticmethod(corrupt))
    summary = Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda _: None,
    )[0]

    assert summary.status == "error"
    assert "malformed" in summary.message


def test_refresh_logs_phase_timing_breakdown(workspace, caplog) -> None:
    """P6/P2/P5: walk/flush/write/contents_delete/files_delete/rename/tag/content の
    内訳がログへ出ること。

    P5でATTACH先を直接参照するVIEWへ変わり、以前あった「本体DBへのコピー」
    区間そのものが無くなったため、copyフェーズのログ行は存在しない。P2
    で、以前一本化していた`delete`を
    `contents_delete`（`contents`表のDELETE）と`files_delete`（`files`表の
    DELETE。クイック更新時はP1の保護分岐を含む）へ分け、それまで計測していなかった
    タグ補完（`auto_tag_untagged`）フェーズのログ行も新設した。改名・移動時の
    本文・タグ引き継ぎ（P5）で`rename`フェーズ（改名・移動候補の収集と対応付け）
    のログも新設した。

    `scripts/measure_index.py --phase-timing` はこのログを拾って表示するだけ
    なので、ここではロガー出力そのものを検証する。数値は環境依存なので
    非負であることのみ確認する（絶対値の基準はBENCHMARKS.mdの計測で扱う）。
    """
    root, db = workspace
    caplog.set_level(logging.INFO, logger="nodivra.services.indexer")

    summary = refresh(root, db, content=True)[0]

    assert summary.status == "done"
    messages = [r.message for r in caplog.records if r.name == "nodivra.services.indexer"]

    def _find(prefix: str) -> str:
        matches = [m for m in messages if m.startswith(prefix)]
        assert matches, f"missing log line with prefix {prefix!r}; got {messages!r}"
        return matches[0]

    scan_line = _find("P6 scan phase timing")
    apply_line = _find("P6 apply phase timing")
    content_line = _find("P6 content phase timing")
    tag_line = _find("P6 tag phase timing")

    for line, fields in (
        (scan_line, ("outside_flush=", "flush=", "total=")),
        (apply_line, ("write=", "contents_delete=", "files_delete=", "rename=")),
        (content_line, ("content=",)),
        (tag_line, ("tag=",)),
    ):
        for field in fields:
            start = line.index(field) + len(field)
            end = line.index("s", start)
            value = float(line[start:end])
            assert value >= 0.0, f"{field} in {line!r} must be non-negative"



@pytest.mark.parametrize("workers", [1, 2], ids=["threads", "processes"])
def test_extracted_count_is_reported_even_if_some_files_fail(tmp_path, caplog, workers) -> None:
    """読めないファイルが残っても、抽出できた件数を結果とログに出す（以前は 0 になった）。

    読めなかったファイルと、大きすぎて読まないファイルは数えない。
    """
    root = tmp_path / "root"
    root.mkdir()
    for number in range(5):
        (root / f"ok{number}.txt").write_text(f"本文 {number}", encoding="utf-8")
    (root / "broken.docx").write_bytes(b"not a zip")
    (root / "large.txt").write_bytes(b"a" * (1024 * 1024 + 1))
    db = tmp_path / "index.sqlite"
    settings = IndexSettings(
        content_extensions=["txt", "docx"], extraction_workers=workers, max_file_mb=1
    )

    def run():
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="nodivra.services.indexer"):
            (summary,) = Indexer(db).refresh(
                [str(root)], SearchSettings(), settings,
                content_enabled=True, cancel=CancelToken(), on_progress=lambda _payload: None,
            )
        (line,) = [r.message for r in caplog.records if r.message.startswith("P6 content phase timing")]
        return summary, line

    summary, line = run()
    assert (summary.status, summary.content_complete, summary.extracted) == ("done", False, 5)
    assert " extracted=5 " in line

    # 1 件だけ書き換えた更新では、その 1 件だけを数える（壊れたファイルは待ち時間中）。
    (root / "ok0.txt").write_text("書き換えた本文です", encoding="utf-8")
    summary, line = run()
    assert (summary.content_complete, summary.extracted) == (False, 1)
    assert " extracted=1 " in line


# --- R7（Q-43）: 孤児削除のバッチを `(root_id, path)` 索引の順に取る ----------------------


class _OrphanBatchSpy:
    """`Indexer._remove_orphans_locked` が実際に発行するバッチ取得の SQL を記録する。

    テストが SQL を書き写すのではなく、実装が本当に発行した文とパラメータそのものを
    あとで `EXPLAIN QUERY PLAN` にかけるため、実装を壊すと検出できる（S4a）。"""

    def __init__(self, real, calls: list[tuple[str, tuple]]) -> None:
        self._real = real
        self._calls = calls

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split()).upper()
        if normalized.startswith("SELECT") and "FROM FILES" in normalized and "LIMIT" in normalized:
            self._calls.append((sql, tuple(params)))
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _capture_orphan_batch_queries(monkeypatch, db: Path, *, dry_run: bool = True) -> list[tuple[str, tuple]]:
    calls: list[tuple[str, tuple]] = []
    real_open = indexer_module.open_connection
    monkeypatch.setattr(
        indexer_module, "open_connection", lambda *a, **kw: _OrphanBatchSpy(real_open(*a, **kw), calls)
    )
    Indexer(db).remove_orphans(dry_run=dry_run)
    monkeypatch.setattr(indexer_module, "open_connection", real_open)
    return calls


def _plan_of(conn, sql: str, params: tuple) -> str:
    return " | ".join(str(row[3]) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params))


@pytest.mark.parametrize("analyzed", [False, True], ids=["no-stat1", "analyzed"])
def test_r7_orphan_batch_query_never_sorts_the_root(tmp_path, monkeypatch, analyzed) -> None:
    """R7 (A0/S4a): バッチ取得が、ルートの全行を読んで一時 B-tree で並べ替える形にならない。

    修正前は `WHERE root_id=? AND file_id>? ORDER BY file_id` が、`sqlite_stat1` が無い DB
    （「DB最適化」を押していない通常の状態）で `USE TEMP B-TREE FOR ORDER BY` になり、
    バッチごとにルートの全行を並べ替えていた。"""
    root = tmp_path / "share"
    root.mkdir()
    for i in range(25):
        (root / f"f{i:03}.txt").write_text("x", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(root, db, content=False)
    monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", 10)  # 25 件 → 10,10,5 の 3 バッチ

    calls = _capture_orphan_batch_queries(monkeypatch, db)
    assert len(calls) == 4, "25 件 = 10+10+5 の 3 バッチと、空を確かめる最後の 1 回"

    conn = open_connection(db)
    try:
        if analyzed:
            conn.execute("ANALYZE")
        else:
            assert conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name='sqlite_stat1'"
            ).fetchone()[0] == 0, "前提: 統計情報の無い DB"
        for sql, params in calls:
            plan = _plan_of(conn, sql, params)
            assert "TEMP B-TREE" not in plan.upper(), f"ルートの全行を並べ替えている: {plan}"
            assert "SCAN" not in plan.upper().replace("SEARCH", ""), f"表を全走査している: {plan}"
            assert "sqlite_autoindex_files_1" in plan, f"(root_id, path) の索引の範囲検索ではない: {plan}"
    finally:
        conn.close()


def _r7_seed_random_files(
    conn, rng: random.Random, root_ids: list[int], root_paths: list[str]
) -> dict[int, list[str]]:
    """乱数のパスの行を、`file_id` の順とパスの順が食い違うように入れる。"""
    alphabet = ["a", "B", "c", "あ", "ひ", "é", " ", "-", "_", "1", "9", "😀", ".", "ß"]
    rows: dict[int, list[str]] = {rid: [] for rid in root_ids}
    for rid, root_path in zip(root_ids, root_paths, strict=True):
        seen: set[str] = set()
        for _ in range(rng.randint(0, 60)):
            depth = rng.randint(1, 3)
            parts = ["".join(rng.choice(alphabet) for _ in range(rng.randint(1, 5))) for _ in range(depth)]
            path = root_path + rng.choice("/\\") + rng.choice("/\\").join(parts)
            if path in seen:
                continue
            seen.add(path)
            rows[rid].append(path)
        rng.shuffle(rows[rid])
    for rid, paths in rows.items():
        conn.executemany(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES(?, ?, ?, '', 0, 1.0, 0)",
            [(rid, p, p.rsplit("/", 1)[-1].lower()) for p in paths],
        )
        conn.execute("UPDATE roots SET file_count=? WHERE root_id=?", (len(paths), rid))
    conn.commit()
    return rows


def _r7_row_keys(conn) -> set[tuple[int, str]]:
    return {(int(r["root_id"]), str(r["path"])) for r in conn.execute("SELECT root_id, path FROM files")}


def _r7_old_deletion_set(conn, root_ids: list[int], batch: int, is_orphan) -> set[tuple[int, str]]:
    """修正前の取り方（`file_id` の keyset）で、同じ判定から削除される行の集合を求める。"""
    deleted: set[tuple[int, str]] = set()
    for rid in root_ids:
        last = 0
        while True:
            rows = conn.execute(
                "SELECT file_id, path FROM files WHERE root_id=? AND file_id>? ORDER BY file_id LIMIT ?",
                (rid, last, batch),
            ).fetchall()
            if not rows:
                break
            deleted.update((rid, str(r["path"])) for r in rows if is_orphan(str(r["path"])))
            last = int(rows[-1]["file_id"])
    return deleted


def test_r7_orphan_removal_deletes_exactly_what_the_old_file_id_order_deleted(tmp_path, monkeypatch) -> None:
    """R7 (S4c): 乱数の索引・乱数の孤児判定・乱数のバッチ幅で、新旧の削除集合が完全に一致する（150 ケース）。

    新しい取り方（パス順）は、バッチの境界が変わっても、全行を 1 回ずつ確かめる点は同じ。
    `roots.file_count` も実際の件数へそろう。"""
    import zlib

    rng = random.Random(20261014)
    mismatches: list[tuple[int, str]] = []
    for case in range(150):
        db = tmp_path / f"r7_{case}.sqlite"
        root_paths = []
        for k in range(rng.randint(1, 3)):
            rp = tmp_path / f"r7_{case}_root{k}"
            rp.mkdir()
            root_paths.append(str(rp))
        conn = open_connection(db)
        try:
            root_ids = []
            for rp in root_paths:
                root_ids.append(int(conn.execute("INSERT INTO roots(path) VALUES(?)", (rp,)).lastrowid))
            _r7_seed_random_files(conn, rng, root_ids, root_paths)
            salt = rng.randint(0, 9)
            modulus = rng.choice([2, 3, 5])

            def is_orphan(path: str, salt=salt, modulus=modulus) -> bool:
                return (zlib.crc32(path.encode("utf-8", "surrogatepass")) + salt) % modulus == 0

            batch = rng.randint(1, 9)
            expected = _r7_old_deletion_set(conn, root_ids, batch, is_orphan)
            before = _r7_row_keys(conn)
        finally:
            conn.close()

        monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", batch)
        monkeypatch.setattr(indexer_module, "_entry_is_orphaned", is_orphan)
        result = Indexer(db).remove_orphans()

        conn = open_connection(db)
        try:
            after = _r7_row_keys(conn)
            counts = {
                int(r["root_id"]): int(r["file_count"])
                for r in conn.execute("SELECT root_id, file_count FROM roots")
            }
            actual_rows = {
                rid: int(conn.execute("SELECT COUNT(*) FROM files WHERE root_id=?", (rid,)).fetchone()[0])
                for rid in root_ids
            }
        finally:
            conn.close()
        if before - after != expected:
            mismatches.append((case, "deletion set"))
        elif result["deleted"] != len(expected) or result["checked"] != len(before):
            mismatches.append((case, f"counts deleted={result['deleted']} checked={result['checked']}"))
        elif counts != actual_rows:
            mismatches.append((case, "roots.file_count"))
    assert not mismatches, f"{len(mismatches)}/150 件で新旧が一致しなかった: {mismatches[:3]}"


def test_r7_orphan_removal_never_exceeds_the_confirmed_count_in_path_order(tmp_path, monkeypatch) -> None:
    """R7: 取る順が変わっても、R1 の「確認した件数を超えて消さない」は保たれる（乱数 60 ケース）。"""
    rng = random.Random(7)
    for case in range(60):
        db = tmp_path / f"r7c_{case}.sqlite"
        rp = tmp_path / f"r7c_{case}_root"
        rp.mkdir()
        conn = open_connection(db)
        try:
            rid = int(conn.execute("INSERT INTO roots(path) VALUES(?)", (str(rp),)).lastrowid)
            _r7_seed_random_files(conn, rng, [rid], [str(rp)])
        finally:
            conn.close()
        monkeypatch.setattr(indexer_module, "ORPHAN_BATCH", rng.randint(1, 6))
        monkeypatch.setattr(indexer_module, "_entry_is_orphaned", lambda path: len(path) % 2 == 0)
        dry = Indexer(db).remove_orphans(dry_run=True)
        confirmed = max(0, dry["orphans"] - rng.randint(0, 5))
        indexer = Indexer(db)
        indexer.confirmed_orphans = confirmed
        result = indexer.remove_orphans()
        assert result["deleted"] <= confirmed, (case, result["deleted"], confirmed)


# --- R6（Q-42）: 内容抽出の候補を、統計情報に依らず線形に取る -----------------------------


def _r6_seed_files(conn, rng: random.Random, root_ids: list[int], rows_per_root: int, *, now: float) -> None:
    """拡張子・サイズ・`is_dir`・`content_mtime`・`FAILED`と再試行時刻の前後を、乱数で散らして入れる。"""
    exts = ["txt", "md", "bin", "pdf", "TXT", ""]
    statuses = [None, "OK", "TRUNCATED", "SKIPPED", "FAILED"]
    for rid in root_ids:
        batch = []
        for i in range(rows_per_root):
            status = rng.choice(statuses)
            retry = rng.choice([None, now - 100.0, now + 100.0])
            content_mtime = rng.choice([None, 1.0, 2.0])
            batch.append((
                rid, f"/r{rid}/d{i % 7}/f{i}.x", f"f{i}", rng.choice(exts),
                rng.choice([0, 10, 5_000, 20_000_000]), 1.0, rng.choice([0, 0, 0, 1]),
                status, content_mtime, retry,
            ))
        conn.executemany(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir, "
            "content_status, content_mtime, content_retry_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    conn.commit()


def _r6_old_candidate_sequence(
    conn, root_id: int, exts: set[str], max_bytes: int, retry_now: float
) -> list[int]:
    """修正前の取り方（`file_id`のkeysetで1件ずつ）で、抽出に回る`file_id`の列を順序込みで求める。"""
    placeholders = ",".join("?" for _ in exts)
    sequence: list[int] = []
    last = 0
    while True:
        rows = conn.execute(
            f"SELECT file_id FROM files WHERE root_id=? AND is_dir=0 AND ext IN ({placeholders}) AND size<=? "
            "AND (content_mtime IS NULL OR content_mtime<>mtime "
            "OR (content_status=? AND (content_retry_at IS NULL OR content_retry_at<=?))) "
            "AND file_id>? ORDER BY file_id LIMIT 1",
            (root_id, *exts, max_bytes, "FAILED", retry_now, last),
        ).fetchall()
        if not rows:
            return sequence
        last = int(rows[0]["file_id"])
        sequence.append(last)


class _R6PlanSpy:
    """実装が発行する SELECT/INSERT を、実行の直前に `EXPLAIN QUERY PLAN` へかけて記録する（S4a）。

    候補の TEMP 表はパスの終わりで消えるため、後からでは確かめられない。実行する文そのものを
    実行の直前に検査する。"""

    def __init__(self, real, plans: list[tuple[str, str]]) -> None:
        self._real = real
        self._plans = plans

    def execute(self, sql, params=()):
        head = sql.strip().upper()
        if (head.startswith("SELECT") or head.startswith("INSERT INTO CONTENT_CANDIDATES")) and (
            "FROM FILES" in head or "CONTENT_CANDIDATES" in head
        ):
            rows = self._real.execute("EXPLAIN QUERY PLAN " + sql, tuple(params))
            plan = " | ".join(str(r[3]) for r in rows)
            self._plans.append((" ".join(sql.split()), plan))
        return self._real.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _r6_fake_extract(recorded: list[int]):
    def fake(chunk, max_bytes):
        recorded.extend(file_id for file_id, _path, _ext, _mtime in chunk)
        return [(file_id, mtime, "OK", "t", None) for file_id, _path, _ext, mtime in chunk]
    return fake


def _r6_run_pass(db: Path, root_id: int, exts: set[str], max_bytes: int, *, spy_plans=None, analyze=False):
    recorded: list[int] = []
    real_batch = indexer_module.extractors.extract_batch
    indexer_module.extractors.extract_batch = _r6_fake_extract(recorded)
    conn = open_connection(db)
    try:
        conn.execute("PRAGMA temp_store=FILE")
        if analyze:
            conn.execute("ANALYZE")
        used = _R6PlanSpy(conn, spy_plans) if spy_plans is not None else conn
        result = Indexer(db)._extract_pass(
            used, "/r", root_id, exts, max_bytes, 1, CancelToken(), lambda _p: None,
            gate=None, use_processes=False,
        )
    finally:
        conn.close()
        indexer_module.extractors.extract_batch = real_batch
    return recorded, result


@pytest.mark.parametrize("analyzed", [False, True], ids=["no-stat1", "analyzed"])
def test_r6_content_candidate_queries_never_sort_or_scan_per_chunk(tmp_path, analyzed) -> None:
    """R6 (A0/S4a): 候補を取る各 SQL（実装が実際に発行した文）が、`files` を全体読んで並べ替えない。

    修正前の `next_chunk()` は、`sqlite_stat1` の無い DB で `idx_files_root_ext` ＋
    `USE TEMP B-TREE FOR ORDER BY` になり、1 ファイルごとに候補全体を並べ替えていた。"""
    rng = random.Random(6)
    db = tmp_path / "r6_plan.sqlite"
    conn = open_connection(db)
    try:
        root_id = int(conn.execute("INSERT INTO roots(path) VALUES('/r')").lastrowid)
        _r6_seed_files(conn, rng, [root_id], 400, now=time.time())
    finally:
        conn.close()
    plans: list[tuple[str, str]] = []
    recorded, _result = _r6_run_pass(
        db, root_id, {"txt", "md", "pdf"}, 10_000_000, spy_plans=plans, analyze=analyzed
    )
    assert recorded, "前提: 候補が 1 件以上ある"
    assert len(plans) >= 3, "候補の取得は複数回の文として発行される"
    for sql, plan in plans:
        assert "TEMP B-TREE" not in plan.upper(), f"並べ替えが入っている: {sql[:80]} -> {plan}"
        assert "SCAN FILES" not in plan.upper(), f"files を全走査している: {sql[:80]} -> {plan}"


def test_r6_candidate_sequence_matches_the_old_file_id_order(tmp_path) -> None:
    """R6 (S4c): 乱数のデータ（複数ルート・`FAILED` の再試行時刻の前後・`is_dir`・サイズ・拡張子）で、
    新しい候補の列が旧 SQL の候補の列と順序込みで一致する（120 ケース）。"""
    rng = random.Random(20261014)
    mismatches: list[int] = []
    for case in range(120):
        db = tmp_path / f"r6_{case}.sqlite"
        conn = open_connection(db)
        try:
            root_ids = [
                int(conn.execute("INSERT INTO roots(path) VALUES(?)", (f"/r{k}",)).lastrowid)
                for k in range(2)
            ]
            now = time.time()
            _r6_seed_files(conn, rng, root_ids, rng.randint(0, 80), now=now)
            exts = {"txt", "md", "pdf"} if rng.random() < 0.7 else {"txt"}
            max_bytes = rng.choice([100, 10_000, 10_000_000])
            target = rng.choice(root_ids)
            expected = _r6_old_candidate_sequence(conn, target, exts, max_bytes, now + 0.0)
        finally:
            conn.close()
        recorded, (processed, fallback, complete) = _r6_run_pass(db, target, exts, max_bytes)
        if recorded != expected or processed != len(expected) or fallback or not complete:
            mismatches.append(case)
    assert not mismatches, f"{len(mismatches)}/120 件で候補の列が一致しなかった: {mismatches[:5]}"


def test_r6_candidate_table_is_dropped_after_every_kind_of_pass_end(tmp_path) -> None:
    """R6: 候補の TEMP 表は、正常終了・候補なし・キャンセルのいずれでも、パスの終わりで消える。"""
    db = tmp_path / "r6_drop.sqlite"
    conn = open_connection(db)
    try:
        root_id = int(conn.execute("INSERT INTO roots(path) VALUES('/r')").lastrowid)
        _r6_seed_files(conn, random.Random(3), [root_id], 60, now=time.time())
    finally:
        conn.close()

    def leftover(connection) -> int:
        return int(connection.execute(
            "SELECT COUNT(*) FROM sqlite_temp_master WHERE name='content_candidates'"
        ).fetchone()[0])

    real_batch = indexer_module.extractors.extract_batch
    try:
        for exts, cancel_after in (({"txt", "md"}, None), ({"zzz"}, None), ({"txt", "md", "pdf", "bin"}, 1)):
            conn = open_connection(db)
            try:
                conn.execute("PRAGMA temp_store=FILE")
                token = CancelToken()
                seen: list[int] = []

                def fake(chunk, max_bytes, token=token, seen=seen, cancel_after=cancel_after):
                    seen.extend(f[0] for f in chunk)
                    if cancel_after is not None and len(seen) >= cancel_after:
                        token.cancel()
                    return [(fid, mt, "OK", "t", None) for fid, _p, _e, mt in chunk]

                indexer_module.extractors.extract_batch = fake
                Indexer(db)._extract_pass(
                    conn, "/r", root_id, exts, 10_000_000, 1, token, lambda _p: None,
                    gate=None, use_processes=False,
                )
                assert leftover(conn) == 0, f"候補の TEMP 表が残った: exts={exts} cancel_after={cancel_after}"
            finally:
                conn.close()
    finally:
        indexer_module.extractors.extract_batch = real_batch


# --- R4（Q-40）: クイック更新。省略したディレクトリは直下だけを守り、窓で外した子も必ず見に行く ----


def _r4_set_old(paths, *, seconds_ago: float = 3600.0) -> None:
    """mtime を窓の外（既定: 1 時間前）へずらす。リンクは自身の mtime を変える（Windows の
    `os.utime` は `follow_symlinks=False` を受け付けないので、使える環境だけで指定する）。"""
    stamp = time.time() - seconds_ago
    no_follow = os.utime in os.supports_follow_symlinks
    for path in paths:
        if no_follow:
            os.utime(path, (stamp, stamp), follow_symlinks=False)
        else:
            os.utime(path, (stamp, stamp))


def _r4_index_keys(db: Path) -> set[tuple[str, int]]:
    conn = open_connection(db)
    try:
        return {(str(r["path"]), int(r["is_dir"])) for r in conn.execute("SELECT path, is_dir FROM files")}
    finally:
        conn.close()


def test_r4_quick_update_reflects_a_deletion_under_a_skipped_parent(tmp_path) -> None:
    """R4 (A0, 付録 A-7a): 省略した親 `a` の下で、変化した子 `a/c` の中のファイルが消えたとき、
    その行が索引から消える。修正前は `a` のサブツリー全体が保護され、消したはずの `x.txt` の行が残った。"""
    root = tmp_path / "quick"
    c = root / "a" / "c"
    c.mkdir(parents=True)
    for name in ("x.txt", "y.txt"):
        (c / name).write_text(name, encoding="utf-8")
    (root / "a" / "keep.txt").write_text("keep", encoding="utf-8")
    _age_dirs([root / "a", c])
    db = tmp_path / "index.sqlite"
    assert _quick_refresh(db, root, quick_update=True).status == "done"

    (c / "x.txt").unlink()
    (c / "z.txt").write_text("z", encoding="utf-8")  # a/c の mtime は今、a は古いまま
    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    assert second.skipped_count == 1, "前提: a は省略され、a/c だけが再走査される"
    paths = {path for path, _is_dir in _r4_index_keys(db)}
    assert str(c / "z.txt") in paths
    assert str(c / "x.txt") not in paths, "消したファイルの行が索引に残っている（サブツリー全体の保護）"
    assert str(c / "y.txt") in paths and str(root / "a" / "keep.txt") in paths


def test_r4_quick_update_visits_a_known_child_that_is_inside_the_racy_window(tmp_path) -> None:
    """R4 (A0, 付録 A-7b): 前回の走査開始から 10 秒の窓の内側にある子ディレクトリは、既知の mtime の表から
    外れる。親が省略されても、その子は必ず見に行かれ、直後の更新で追加が取り込まれる
    （修正前は、窓の内側の子が親の省略で予約されず、見に行かれなかった）。"""
    root = tmp_path / "quick"
    c = root / "a" / "c"
    c.mkdir(parents=True)
    (c / "x.txt").write_text("x", encoding="utf-8")
    _age_dirs([root, root / "a"])
    _r4_set_old([c / "x.txt"])
    # a/c だけは、走査の直前に変わったばかり（窓の内側）
    _age_dirs([c], seconds_ago=3.0)
    db = tmp_path / "index.sqlite"
    assert _quick_refresh(db, root, quick_update=True).status == "done"

    (c / "new.txt").write_text("new", encoding="utf-8")
    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    paths = {path for path, _is_dir in _r4_index_keys(db)}
    assert str(c / "new.txt") in paths, "窓の内側の子が、親の省略のために見に行かれなかった"


class _R4Tree:
    """乱数の木（深さ 1〜4 のディレクトリ・ファイル・リンク）と、その乱数の変更を扱う。"""

    def __init__(self, rng: random.Random, root: Path, outside: Path) -> None:
        self.rng = rng
        self.root = root
        self.outside = outside
        self.counter = 0
        self.dirs: list[Path] = [root]
        self.log: list[str] = []

    def _name(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter}"

    def _depth(self, path: Path) -> int:
        return len(path.relative_to(self.root).parts)

    def add_dir(self, parent: Path | None = None) -> Path:
        candidates = [d for d in self.dirs if self._depth(d) < 4]
        parent = parent or self.rng.choice(candidates)
        path = parent / self._name("d")
        path.mkdir()
        self.dirs.append(path)
        for _ in range(self.rng.randint(0, 2)):
            self.add_file(path)
        return path

    def add_file(self, parent: Path | None = None) -> Path:
        parent = parent or self.rng.choice(self.dirs)
        path = parent / (self._name("f") + self.rng.choice([".txt", ".md", ""]))
        path.write_text("x" * self.rng.randint(0, 3), encoding="utf-8")
        return path

    def files(self) -> list[Path]:
        return [p for d in self.dirs if d.exists() for p in d.iterdir() if p.is_file() and not p.is_symlink()]

    def links(self) -> list[Path]:
        return [p for d in self.dirs if d.exists() for p in d.iterdir() if p.is_symlink()]

    def add_link(self) -> Path | None:
        if os.name == "nt":
            return None
        parent = self.rng.choice(self.dirs)
        path = parent / self._name("l")
        # 木の中のディレクトリを指すと、そのディレクトリの改名・削除でリンクが壊れる。壊れたリンクは
        # 完全走査では載らないが、親の mtime が変わらないためクイック更新は検知できない（`D-52`）。
        # その種類の変更は S7 の対象外なので、リンク先は変わらないものだけにする。
        target = self.rng.choice([self.outside, self.root])
        try:
            os.symlink(target, path, target_is_directory=True)
        except OSError:
            return None
        return path

    def build(self) -> None:
        for _ in range(self.rng.randint(3, 12)):
            self.add_dir()
        for _ in range(self.rng.randint(2, 14)):
            self.add_file()
        for _ in range(self.rng.randint(0, 2)):
            self.add_link()

    def mutate_once(self) -> None:
        rng = self.rng
        kind = rng.choice(["add_file", "add_file", "del_file", "del_file", "rename_file", "move_file",
                           "add_dir", "del_dir", "rename_dir", "move_dir", "add_link", "del_link"])
        files = self.files()
        subdirs = [d for d in self.dirs[1:] if d.exists() and not d.is_symlink()]
        self.log.append(kind)
        if kind == "add_file":
            self.add_file(rng.choice([d for d in self.dirs if d.exists()]))
        elif kind == "del_file" and files:
            rng.choice(files).unlink()
        elif kind == "rename_file" and files:
            f = rng.choice(files)
            f.rename(f.with_name(self._name("r") + f.suffix))
        elif kind == "move_file" and files:
            f = rng.choice(files)
            f.rename(rng.choice([d for d in self.dirs if d.exists()]) / (self._name("m") + f.suffix))
        elif kind == "add_dir":
            self.add_dir(rng.choice([d for d in self.dirs if d.exists() and self._depth(d) < 4]))
        elif kind == "del_dir" and subdirs:
            victim = rng.choice(subdirs)
            shutil.rmtree(victim)
            self.dirs = [d for d in self.dirs if victim not in (d, *d.parents)]
        elif kind == "rename_dir" and subdirs:
            d = rng.choice(subdirs)
            new = d.with_name(self._name("n"))
            d.rename(new)
            self.dirs = [new / p.relative_to(d) if d in (p, *p.parents) else p for p in self.dirs]
        elif kind == "move_dir" and subdirs:
            d = rng.choice(subdirs)
            targets = [
                t for t in self.dirs
                if t.exists() and d not in (t, *t.parents) and self._depth(t) + 1 < 4
            ]
            if targets:
                new = rng.choice(targets) / self._name("v")
                d.rename(new)
                self.dirs = [new / p.relative_to(d) if d in (p, *p.parents) else p for p in self.dirs]
        elif kind == "add_link":
            self.add_link()
        elif kind == "del_link" and self.links():
            rng.choice(self.links()).unlink()


def test_r4_quick_update_matches_a_full_scan_across_random_trees(tmp_path) -> None:
    """R4 (S7): 乱数の木に乱数の変更（ファイル・ディレクトリの追加・削除・改名・移動、入れ子の深さ 1〜4、
    リンクを含む）を加え、変更前の mtime を窓の外へずらした上で、クイック更新後の索引の
    (path, is_dir) の集合が、同じ木を完全走査した結果と一致する（120 ケース）。
    一部のディレクトリは窓の内側（走査の直前に変わったばかり）にしておく。"""
    rng = random.Random(20261014)
    mismatches: list[tuple[int, list[str], list[str]]] = []
    skipped_cases = 0
    for case in range(120):
        base = tmp_path / f"r4_{case}"
        root = base / "root"
        outside = base / "outside"
        root.mkdir(parents=True)
        outside.mkdir()
        (outside / "secret.txt").write_text("s", encoding="utf-8")
        tree = _R4Tree(rng, root, outside)
        tree.build()
        windowed = [d for d in tree.dirs if rng.random() < 0.15]
        stale = [d for d in tree.dirs if d not in windowed]
        _r4_set_old([p for d in tree.dirs for p in d.iterdir() if not p.is_symlink() and p.is_file()])
        # 数百のディレクトリに安定待ち（`_age_dirs`）は使わない。Windows で走査が返す mtime が遅れて
        # 食い違っても、省略せず列挙するだけで、索引の中身（照合の対象）は変わらない。
        _r4_set_old(stale)
        _r4_set_old(windowed, seconds_ago=3.0)
        db = base / "quick.sqlite"
        assert _quick_refresh(db, root, quick_update=True).status == "done"

        for _ in range(rng.randint(1, 6)):
            tree.mutate_once()
        second = _quick_refresh(db, root, quick_update=True)
        assert second.status == "done"
        skipped_cases += 1 if second.skipped_count else 0

        full_db = base / "full.sqlite"
        assert _quick_refresh(full_db, root, quick_update=False).status == "done"
        quick_keys, full_keys = _r4_index_keys(db), _r4_index_keys(full_db)
        if quick_keys != full_keys:
            diff = sorted(
                f"{'+' if k in quick_keys else '-'}{k[0].replace(str(base), '')}"
                for k in quick_keys ^ full_keys
            )
            mismatches.append((case, diff[:6], tree.log))
    assert skipped_cases >= 60, f"クイック更新の省略が働いたケースが少なすぎる: {skipped_cases}/120"
    assert not mismatches, f"{len(mismatches)}/120 件で完全走査と一致しなかった: {mismatches[:4]}"


def test_r4_a_moved_file_under_a_skipped_parent_carries_its_manual_tag(tmp_path) -> None:
    """R4 × P5: 省略した親 `a` の下で、`a/c` から `a/d` へ移されたファイルの旧い行は削除でき（保護されず）、
    改名・移動の対応付けの候補に入るので、手動タグが新しい行へ引き継がれる。修正前は旧い行が `a` の
    サブツリーの保護で残り、新しい行はタグなしで入った。"""
    root = tmp_path / "quick"
    c, d = root / "a" / "c", root / "a" / "d"
    c.mkdir(parents=True)
    d.mkdir()
    old = c / "report.txt"
    old.write_text("same", encoding="utf-8")
    (d / "other.txt").write_text("o", encoding="utf-8")
    _r4_set_old([old, d / "other.txt"])
    _age_dirs([root / "a", c, d])
    db = tmp_path / "index.sqlite"
    assert _quick_refresh(db, root, quick_update=True).status == "done"
    conn = open_connection(db)
    try:
        file_id = conn.execute("SELECT file_id FROM files WHERE path=?", (str(old),)).fetchone()[0]
        replace_tags(conn, file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()

    new = d / "report.txt"
    old.rename(new)  # 同じ名前・サイズ・mtime のまま移す（a は省略、a/c と a/d は再走査）
    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    assert second.skipped_count == 1
    conn = open_connection(db)
    try:
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path=?", (str(old),)).fetchone()[0] == 0
        tags = [r[0] for r in conn.execute(
            "SELECT t.name FROM file_tags ft JOIN tags t ON t.tag_id=ft.tag_id "
            "JOIN files f ON f.file_id=ft.file_id WHERE f.path=?", (str(new),)
        )]
    finally:
        conn.close()
    assert "重要" in tags, f"手動タグが引き継がれなかった: {tags}"


@pytest.mark.skipif(os.name == "nt", reason="シンボリックリンクの作成に特権が要るため")
def test_r4_rows_ingested_under_a_link_by_an_older_index_are_removed(tmp_path) -> None:
    """R4 (S7): R3 より前の版が、リンクの先を索引へ取り込んでしまった行（`a/link/deep/...`）は、親 `a` が
    省略されても、保護されずに次の更新で消える。完全走査の結果と一致する。"""
    outside = tmp_path / "outside"
    (outside / "deep").mkdir(parents=True)
    (outside / "deep" / "secret.txt").write_text("s", encoding="utf-8")
    root = tmp_path / "quick"
    a = root / "a"
    a.mkdir(parents=True)
    (a / "f.txt").write_text("f", encoding="utf-8")
    os.symlink(outside, a / "link", target_is_directory=True)
    _r4_set_old([a / "f.txt"])
    _age_dirs([root, a])
    db = tmp_path / "index.sqlite"
    assert _quick_refresh(db, root, quick_update=True).status == "done"
    # 古い版が取り込んでしまった行を、リンクの下へ書き足す
    conn = open_connection(db)
    try:
        root_id = conn.execute("SELECT root_id FROM roots WHERE path=?", (str(root),)).fetchone()[0]
        for rel, is_dir in (("deep", 1), ("deep/secret.txt", 0)):
            path = str(a / "link" / rel)
            conn.execute(
                "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
                "VALUES(?, ?, ?, '', 0, 1.0, ?)",
                (root_id, path, os.path.basename(path), is_dir),
            )
        conn.commit()
    finally:
        conn.close()
    assert any("secret.txt" in path for path, _ in _r4_index_keys(db))

    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    assert second.skipped_count >= 1, "前提: a は省略される"
    leftover = [path for path, _ in _r4_index_keys(db) if "secret.txt" in path]
    assert not leftover, f"リンクの下の行が残っている: {leftover}"
    full_db = tmp_path / "full.sqlite"
    assert _quick_refresh(full_db, root, quick_update=False).status == "done"
    assert _r4_index_keys(db) == _r4_index_keys(full_db)


# R4: 保護の範囲。省略したディレクトリは「自身と直下の行」だけ、走査失敗はサブツリー全体（D-51）。


def _r4_protected_paths(conn, root_id: int) -> set[str]:
    return {
        r[0] for r in conn.execute(
            "SELECT f.path FROM files f JOIN scan_protected p ON p.file_id=f.file_id WHERE f.root_id=?",
            (root_id,),
        )
    }


def _r4_protect(tmp_path, monkeypatch, name, seps, paths, *, skipped=(), errors=()):
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", seps)
    conn, root_id = _p1_make_scan_db(tmp_path, name)
    try:
        conn.execute("DELETE FROM files WHERE root_id=?", (root_id,))
        conn.executemany(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES(?, ?, ?, '', 0, 1.0, 0)",
            [(root_id, p, indexer_module.normalize_text(_r4_name_of(p, seps))) for p in paths],
        )
        conn.executemany("INSERT INTO scan_skipped_paths VALUES(?)", [(p,) for p in skipped])
        conn.executemany("INSERT INTO scan_error_paths VALUES(?)", [(p,) for p in errors])
        conn.commit()
        Indexer(Path("unused.sqlite"))._protect_scan_subtrees(conn, root_id, CancelToken())
        return _r4_protected_paths(conn, root_id)
    finally:
        conn.close()


def _r4_name_of(path: str, seps) -> str:
    return path[max(path.rfind(s) for s in seps) + 1:]


def test_r4_protection_keeps_only_a_skipped_directory_and_its_direct_children(tmp_path, monkeypatch) -> None:
    """R4: 省略したディレクトリ `k` は、`k` 自身と直下の行だけを守る。`k` の下のディレクトリの中の行や、
    区切りの無い前方一致（`ab`）は守らない。走査失敗のパスは、これまでどおりサブツリー全体を守る。"""
    paths = [
        "/p/a", "/p/a/x.txt", "/p/a/c", "/p/a/c/deep.txt", "/p/a/c/d/e.txt", "/p/ab", "/p/ab/y.txt",
        "/p/e", "/p/e/z.txt", "/p/e/f/g.txt", "/p/other.txt",
    ]
    protected = _r4_protect(
        tmp_path, monkeypatch, "r4_sem.sqlite", ("/",), paths, skipped=["/p/a"], errors=["/p/e"]
    )
    assert protected == {"/p/a", "/p/a/x.txt", "/p/a/c", "/p/e", "/p/e/z.txt", "/p/e/f/g.txt"}


def test_r4_protection_treats_a_backslash_in_a_posix_name_as_part_of_the_name(tmp_path, monkeypatch) -> None:
    """R4: POSIX では名前に `\\` が入り得る。それを区切りと見ると直下の行を取りこぼし、実在するファイルの
    行を消してしまうので、区切りは `/` だけにする。Windows では `\\` と `/` の両方。"""
    paths = ["/p/a", "/p/a/we\\ird.txt", "/p/a/x\\y/z.txt", "/p/a/c"]
    posix = _r4_protect(tmp_path, monkeypatch, "r4_bs_posix.sqlite", ("/",), paths, skipped=["/p/a"])
    assert posix == {"/p/a", "/p/a/we\\ird.txt", "/p/a/c"}, "名前に `\\` を含む直下の行が守られていない"
    win_paths = [
        "C:\\p\\a", "C:\\p\\a\\x.txt", "C:\\p\\a\\c", "C:\\p\\a\\c\\deep.txt", "C:\\p\\a/y.txt",
        "C:\\p\\a\\c/z.txt",
    ]
    win = _r4_protect(tmp_path, monkeypatch, "r4_bs_win.sqlite", ("\\", "/"), win_paths, skipped=["C:\\p\\a"])
    assert win == {"C:\\p\\a", "C:\\p\\a\\x.txt", "C:\\p\\a\\c", "C:\\p\\a/y.txt"}


@pytest.mark.parametrize(
    ("seps", "root_dir", "child"),
    [(("/",), "/", "/x.txt"), (("\\", "/"), "C:\\", "C:\\x.txt")],
    ids=["posix-root", "windows-drive-root"],
)
def test_r4_protection_covers_the_direct_children_of_a_filesystem_root(
    tmp_path, monkeypatch, seps, root_dir, child
) -> None:
    """R4: ルート（`/`・`C:\\`）の直下は、親が区切り付きで保存されている。区切りを付けた形も引く。"""
    protected = _r4_protect(
        tmp_path, monkeypatch, "r4_fsroot.sqlite", seps, [child, child + "z"], skipped=[root_dir]
    )
    assert protected == {child, child + "z"}


def test_r4_direct_children_match_dirname_across_random_paths_including_length_changing_names(
    tmp_path, monkeypatch
) -> None:
    """R4 (S4c): 乱数の索引（名前に `㈱`・`ß`・`ﬁ`・全角・外字を含む）と、乱数の省略パスで、
    `scan_protected` に入る直下の行が、`os.path.dirname` を使う参照実装と完全に一致する（150 ケース、
    区切りが `\\`・`/` の両方）。`name_lower` は NFKC＋小文字化なので、名前の長さが変わる文字を含むと安い式が
    外れる。外れた行を正確な式が拾い、取りこぼし（実在する行を消す）が起きないことを固定する。"""
    pool = [
        "a", "B", "㈱", "ß", "ﬁle", "㎜", "ｱｲｳ", "全角Ａ", "外字\ue000", "x]", "x0", "é", "NUL", "\U0010ffff",
    ]
    rng = random.Random(20261014)
    mismatches: list[tuple[int, list[str]]] = []
    for case in range(150):
        windows = case % 2 == 0
        seps = ("\\", "/") if windows else ("/",)
        sep = "\\" if windows else "/"
        dirname = ntpath.dirname if windows else posixpath.dirname
        base = "C:" + sep + "root" if windows else "/root"
        dirs = [base]
        for _ in range(rng.randint(1, 6)):
            dirs.append(rng.choice(dirs) + sep + rng.choice(pool) + str(rng.randint(0, 9)))
        paths = list(dirs)
        for d in dirs:
            for _ in range(rng.randint(0, 3)):
                paths.append(d + sep + rng.choice(pool) + str(rng.randint(0, 99)) + ".txt")
            if rng.random() < 0.3:
                paths.append(d + rng.choice(["c", "]", "0"]))  # 区切りの無い前方一致・隣のコードポイント
        if windows and rng.random() < 0.3:
            dirs.append("C:\\")
            paths.append("C:\\top" + str(rng.randint(0, 9)) + ".txt")
        paths = list(dict.fromkeys(paths))
        dirs = list(dict.fromkeys(dirs))
        skipped = rng.sample(dirs, k=rng.randint(1, min(3, len(dirs))))
        expected = {p for p in paths if p in skipped or dirname(p) in skipped}
        protected = _r4_protect(tmp_path, monkeypatch, f"r4_rand_{case}.sqlite", seps, paths, skipped=skipped)
        if protected != expected:
            mismatches.append((case, sorted(protected ^ expected)[:4]))
    assert not mismatches, f"{len(mismatches)}/150 件で参照実装と一致しなかった: {mismatches[:3]}"


@pytest.mark.parametrize("analyzed", [False, True], ids=["no-stat1", "analyzed"])
def test_r4_protection_statements_never_scan_files_per_candidate(tmp_path, monkeypatch, analyzed) -> None:
    """R4 (S4a): 直下の行を求める文（実装が実際に発行したもの）が、`files` を相関サブクエリの中で SCAN せず、
    一時 B-tree の並べ替えも使わない（`sqlite_stat1` なし・`ANALYZE` 後の両方）。"""
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/"))
    conn, root_id = _p1_make_scan_db(tmp_path, "r4_plan.sqlite")
    try:
        paths = [f"C:\\p\\d{i}\\f{j}.txt" for i in range(20) for j in range(20)]
        paths += [f"C:\\p\\d{i}" for i in range(20)]
        _p1_seed_scan_db(conn, root_id, paths)
        conn.executemany("INSERT INTO scan_skipped_paths VALUES(?)", [(f"C:\\p\\d{i}",) for i in range(20)])
        conn.commit()
        if analyzed:
            conn.execute("ANALYZE")
        plans: list[str] = []
        spy = _PlanCheckingConn(conn, plans)
        Indexer(Path("unused.sqlite"))._protect_scan_subtrees(spy, root_id, CancelToken())
        assert plans, "保護の INSERT が 1 件も発行されていない"
        for plan in plans:
            upper = plan.upper()
            assert "TEMP B-TREE" not in upper, f"一時 B-tree の並べ替えが入っている: {plan!r}"
            assert "CORRELATED" not in upper, f"相関サブクエリが計画に含まれる: {plan!r}"
            # 全体を 1 回読む走査（最も外側のループ）はよい。禁止するのは入れ子の走査（行ごとに表を
            # 読み直す形）。Windows の SQLite は `ANALYZE` 後に、`files` を 1 回走査して主キーを引く
            # プランを選ぶ。Linux は索引の範囲検索を選ぶ。どちらも線形。
            parts = plan.split(" | ")
            scans = [i for i, part in enumerate(parts) if part.upper().startswith("SCAN")]
            assert scans in ([], [0]), f"入れ子の走査が計画に含まれる: {plan!r}"
    finally:
        conn.close()


def test_r4_protection_does_not_read_every_row_when_nothing_was_skipped(tmp_path) -> None:
    """R4: 走査失敗だけで省略が無い更新では、直下の行を求める文（`files` の全行を読む）を発行しない。"""
    conn, root_id = _p1_make_scan_db(tmp_path, "r4_noskip.sqlite")
    statements: list[str] = []

    class _Spy:
        def __init__(self, real) -> None:
            self._real = real

        def execute(self, sql, params=()):
            statements.append(" ".join(sql.split()))
            return self._real.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._real, name)

    try:
        _p1_seed_scan_db(conn, root_id, ["/p1/e", "/p1/e/x.txt", "/p1/ok/y.txt"])
        conn.execute("INSERT INTO scan_error_paths VALUES('/p1/e')")
        conn.commit()
        Indexer(Path("unused.sqlite"))._protect_scan_subtrees(_Spy(conn), root_id, CancelToken())
        assert not any("length(path)" in s for s in statements), "省略が無いのに直下の行の文を発行した"
        protected = {
            r[0] for r in conn.execute(
                "SELECT f.path FROM files f JOIN scan_protected p ON p.file_id=f.file_id"
            )
        }
        assert protected == {"/p1/e", "/p1/e/x.txt"}
    finally:
        conn.close()


def test_r4_unchanged_quick_update_only_lists_the_root_and_directories_inside_the_window(
    tmp_path, monkeypatch
) -> None:
    """R4 (e): 何も変わっていない木のクイック更新で、列挙（`scandir`）が増えるのは、窓の内側のディレクトリの
    分だけ。窓の外のディレクトリ（`a`・`b`・`a/deep`）は列挙しない。"""
    root = tmp_path / "quick"
    a, b, deep, recent = root / "a", root / "b", root / "a" / "deep", root / "a" / "recent"
    for d in (deep, recent, b):
        d.mkdir(parents=True)
    for d in (a, b, deep, recent):
        (d / "f.txt").write_text("f", encoding="utf-8")
    _r4_set_old([d / "f.txt" for d in (a, b, deep, recent)])
    _age_dirs([root, a, b, deep])
    _age_dirs([recent], seconds_ago=3.0)  # 窓の内側
    db = tmp_path / "index.sqlite"
    assert _quick_refresh(db, root, quick_update=True).status == "done"

    calls: list[str] = []
    real_scandir = os.scandir

    def counting_scandir(path=".", *args, **kwargs):
        calls.append(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr("nodivra.services.walker.os.scandir", counting_scandir)
    second = _quick_refresh(db, root, quick_update=True)

    assert second.status == "done"
    assert set(calls) == {str(root), str(recent)}, f"列挙したディレクトリ: {sorted(calls)}"
    assert second.skipped_count == 3  # a, b, a/deep


def _progress_of(workspace, phase: str) -> list[dict]:
    root, db = workspace
    seen: list[dict] = []
    Indexer(db).refresh(
        [str(root)],
        SearchSettings(),
        IndexSettings(extraction_workers=1),
        content_enabled=False,
        cancel=CancelToken(),
        on_progress=lambda payload: seen.append(dict(payload)) if payload.get("phase") == phase else None,
    )
    return seen


def test_tag_backfill_reports_done_over_the_untagged_total(workspace) -> None:
    """Q-25: タグ補完は開始時に未タグ行を数え、x / y で進む。"""
    root, db = workspace
    tag = _progress_of(workspace, "tag")

    conn = open_connection(db)
    try:
        files = conn.execute("SELECT COUNT(*) FROM files WHERE is_dir=0").fetchone()[0]
    finally:
        conn.close()
    assert tag, "タグ補完の進捗が一度も報告されていない"
    assert {payload["total"] for payload in tag} == {files}
    assert (tag[0]["done"], tag[-1]["done"]) == (0, files)

    # 無変更の更新では未タグ行が無く、タグ補完の進捗は出ない（空の部分索引を引くだけ）。
    assert _progress_of(workspace, "tag") == []


def test_metadata_phase_reports_done_over_total(workspace) -> None:
    """Q-25: 差分確認は走査結果の件数を総数として、開始時 0 / N、DB 反映の開始時に N / N。"""
    metadata = _progress_of(workspace, "metadata")

    assert [(p["done"], p["total"]) for p in metadata][:1] == [(0, metadata[0]["total"])]
    assert (metadata[-1]["done"], metadata[-1]["total"]) == (metadata[0]["total"],) * 2
    assert metadata[0]["total"] > 0


def test_untagged_count_uses_the_tag_backfill_partial_index(workspace) -> None:
    """Q-25: 開始時の COUNT は部分索引だけを読む（files の全表走査をしない、D-30）。"""
    root, db = workspace
    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        plan = " ".join(
            str(row["detail"])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM files "
                "WHERE root_id=? AND is_dir=0 AND tags_initialized=0",
                (1,),
            )
        )
    finally:
        conn.close()
    assert "idx_files_tag_backfill" in plan, plan


# Q-33: 大文字小文字だけの改名と stat() 失敗の重なり。


def _q33_deny_stat(monkeypatch, root: Path, denied_name: str) -> None:
    real_scandir = walker_module.os.scandir

    class _Entry:
        def __init__(self, entry) -> None:
            self._entry = entry
            self.name = entry.name
            self.path = entry.path

        def is_symlink(self, *args, **kwargs):
            return self._entry.is_symlink(*args, **kwargs)

        def is_dir(self, *args, **kwargs):
            return self._entry.is_dir(*args, **kwargs)

        def is_file(self, *args, **kwargs):
            return self._entry.is_file(*args, **kwargs)

        def stat(self, *args, **kwargs):
            if self.name == denied_name:
                raise PermissionError(13, "Permission denied", self.path)
            return self._entry.stat(*args, **kwargs)

    class _Scandir:
        def __init__(self, iterator) -> None:
            self._iterator = iterator

        def __iter__(self):
            return self

        def __next__(self):
            return _Entry(next(self._iterator))

        def close(self) -> None:
            self._iterator.close()

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()

    def scandir(path="."):
        if os.path.normpath(str(path)) == os.path.normpath(str(root)):
            return _Scandir(real_scandir(path))
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", scandir)


def _q33_tags_of(db: Path, path: str) -> set[str] | None:
    conn = open_connection(db)
    try:
        row = conn.execute("SELECT file_id FROM files WHERE path=?", (path,)).fetchone()
        if row is None:
            return None
        return {
            r[0]
            for r in conn.execute(
                "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id WHERE ft.file_id=?",
                (row[0],),
            )
        }
    finally:
        conn.close()


def _q33_tagged_then_case_renamed(tmp_path) -> tuple[Path, Path]:
    root = tmp_path / "data"
    root.mkdir()
    (root / "Bad.txt").write_text("memo", encoding="utf-8")
    (root / "keep.txt").write_text("x", encoding="utf-8")
    db = tmp_path / "q33.sqlite"
    refresh(root, db, content=False)
    conn = open_connection(db)
    try:
        file_id = conn.execute(
            "SELECT file_id FROM files WHERE path=?", (str(root / "Bad.txt"),)
        ).fetchone()[0]
        replace_tags(conn, file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()
    (root / "Bad.txt").rename(root / "bad.txt")
    return root, db


def test_q33_case_only_rename_with_a_stat_failure_keeps_the_old_row_on_windows(
    tmp_path, monkeypatch
) -> None:
    """Q-33: 大文字小文字を区別しないファイルシステムでは、新表記の stat() 失敗中に旧表記の行
    （手動タグ付き）を消さない。次の成功した走査で、P5 の改名引き継ぎがタグを新表記へ移す。"""
    root, db = _q33_tagged_then_case_renamed(tmp_path)
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True, raising=False)

    with monkeypatch.context() as denied:
        _q33_deny_stat(denied, root, "bad.txt")
        assert refresh(root, db, content=False)[0].status == "done"
    assert _q33_tags_of(db, str(root / "Bad.txt")) == {"重要"}

    assert refresh(root, db, content=False)[0].status == "done"
    assert _q33_tags_of(db, str(root / "Bad.txt")) is None
    assert _q33_tags_of(db, str(root / "bad.txt")) == {"重要"}


def test_q33_case_variants_are_not_protected_on_case_sensitive_filesystems(
    tmp_path, monkeypatch
) -> None:
    """POSIX では大文字小文字の違う別ファイルが共存しうるため、従来どおり旧表記の行は消える。"""
    root, db = _q33_tagged_then_case_renamed(tmp_path)
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", False, raising=False)
    _q33_deny_stat(monkeypatch, root, "bad.txt")

    assert refresh(root, db, content=False)[0].status == "done"
    assert _q33_tags_of(db, str(root / "Bad.txt")) is None


def test_q33_protection_matches_only_case_variants_of_error_paths(tmp_path, monkeypatch) -> None:
    """保護が広がるのは、走査失敗のパスと casefold で一致するパス（とその配下）だけ。"""
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True, raising=False)
    paths = [
        "/p/Bad.txt", "/p/BAD.TXT.bak", "/p/sub/Bad.txt", "/p/Dir", "/p/Dir/a.txt", "/p/Dir/b/c.txt",
        "/p/dirx/a.txt", "/p/other.txt", "/P/dir/z.txt",
    ]
    protected = _r4_protect(
        tmp_path, monkeypatch, "q33_sem.sqlite", ("/",), paths, errors=["/p/bad.txt", "/p/DIR"]
    )
    assert protected == {"/p/Bad.txt", "/p/Dir", "/p/Dir/a.txt", "/p/Dir/b/c.txt"}


def test_q33_random_protection_matches_a_casefold_reference(tmp_path, monkeypatch) -> None:
    """差分: 乱数のパスと失敗パスで、保護集合が「失敗パスと casefold で一致するパス、またはその配下」
    と一致する。実際の索引と同じく、各パスの親ディレクトリの行も必ずある。"""
    rng = random.Random(33)
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True, raising=False)
    names = ["a", "A", "b", "B", "ß", "SS", "ǅ", "ǆ", "Ǆ", "x.txt", "X.TXT"]
    for case in range(60):
        leaves = {
            "/r/" + "/".join(rng.choice(names) for _ in range(rng.randint(1, 3)))
            for _ in range(rng.randint(3, 25))
        }
        paths = sorted({
            "/".join(leaf.split("/")[:depth])
            for leaf in leaves
            for depth in range(3, leaf.count("/") + 2)
        })
        errors = sorted({
            "/r/" + "/".join(rng.choice(names) for _ in range(rng.randint(1, 2)))
            for _ in range(rng.randint(1, 3))
        })
        protected = _r4_protect(
            tmp_path, monkeypatch, f"q33_rand_{case}.sqlite", ("/",), paths, errors=errors
        )
        folded = [e.casefold() for e in errors]
        expected = {
            p
            for p in paths
            if any(
                p.casefold() == e or p.casefold().startswith(e + "/") or p == err or p.startswith(err + "/")
                for e, err in zip(folded, errors, strict=True)
            )
        }
        assert protected == expected, (case, paths, errors)


def test_q33_no_case_variant_lookup_without_error_paths(tmp_path, monkeypatch) -> None:
    """走査失敗が無い更新では、大文字小文字の照合の文を発行しない。"""
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True, raising=False)
    statements: list[str] = []
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("/",))
    conn, root_id = _p1_make_scan_db(tmp_path, "q33_noerr.sqlite")
    try:
        conn.set_trace_callback(statements.append)
        Indexer(Path("unused.sqlite"))._protect_scan_subtrees(conn, root_id, CancelToken())
    finally:
        conn.close()
    assert not any("name_lower=?" in s or "name_lower = ?" in s for s in statements), statements


def test_q33_case_variant_lookup_uses_the_name_index(tmp_path, monkeypatch) -> None:
    """失敗パスごとの照合は `name_lower` の索引で引く（files の全表走査をしない）。"""
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("/",))
    conn, root_id = _p1_make_scan_db(tmp_path, "q33_plan.sqlite")
    try:
        plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT path FROM files "
                "WHERE root_id=? AND is_dir IN (0, 1) AND name_lower=?",
                (root_id, "bad.txt"),
            )
        )
    finally:
        conn.close()
    assert "idx_files_root_dir_name" in plan, plan


# ac1: 末尾に区切りが付くパス（`Z:\`・`\\srv\share\`・`/`）の走査失敗でも、配下を守る。


class _RootEntry:
    def __init__(self, parent: str, name: str) -> None:
        self.name = name
        self.path = os.path.join(parent, name)

    def is_symlink(self) -> bool:
        return False

    def is_dir(self, follow_symlinks=True) -> bool:
        return False

    def is_file(self, follow_symlinks=True) -> bool:
        return True

    def stat(self, follow_symlinks=True):
        return types.SimpleNamespace(
            st_mtime=1000.0, st_size=10, st_mode=0o100644, st_file_attributes=0, st_reparse_tag=0
        )


class _RootScandir:
    """`fail_after` 件を返したあと `OSError` を送る `os.scandir` の代役。"""

    def __init__(self, entries, fail_after: int | None) -> None:
        self._entries = iter(entries)
        self._fail_after = fail_after
        self._count = 0

    def __iter__(self):
        return self

    def __next__(self):
        if self._fail_after is not None and self._count >= self._fail_after:
            raise OSError(5, "enumeration failed")
        self._count += 1
        return next(self._entries)

    def close(self) -> None:
        pass


def test_partial_failure_listing_a_filesystem_root_keeps_unseen_rows_and_tags(tmp_path, monkeypatch) -> None:
    """末尾に区切りが付くルート（`/`・`C:\\`）の列挙が途中で失敗しても、見えなかった行とタグが残る。"""
    root = os.path.abspath(os.sep)
    assert root.endswith(os.sep)
    names = [f"nodivra_ac1_{i}.txt" for i in range(10)]
    fail_after: list[int | None] = [None]
    real_scandir, real_isdir = os.scandir, os.path.isdir

    def fake_scandir(path="."):
        if os.fspath(path) == root:
            return _RootScandir([_RootEntry(root, name) for name in names], fail_after[0])
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", fake_scandir)
    monkeypatch.setattr(os.path, "isdir", lambda p: True if os.fspath(p) == root else real_isdir(p))
    db = tmp_path / "index.sqlite"

    def rows() -> set[str]:
        conn = open_connection(db)
        try:
            return {r[0] for r in conn.execute("SELECT path FROM files WHERE is_dir=0")}
        finally:
            conn.close()

    assert refresh(root, db, content=False)[0].status == "done"
    expected = {os.path.join(root, name) for name in names}
    assert rows() == expected
    tagged = os.path.join(root, names[-1])
    conn = open_connection(db)
    try:
        file_id = conn.execute("SELECT file_id FROM files WHERE path=?", (tagged,)).fetchone()[0]
        replace_tags(conn, file_id, ["重要"])
        conn.commit()
    finally:
        conn.close()

    fail_after[0] = 3
    summary = refresh(root, db, content=False)[0]

    assert summary.status == "done"
    assert rows() == expected
    assert _q33_tags_of(db, tagged) == {"重要"}


@pytest.mark.parametrize(
    ("error", "inside", "outside"),
    [
        ("Z:\\", ["Z:\\a.txt", "Z:\\dir\\b.txt"], ["Y:\\a.txt"]),
        (
            "\\\\srv\\share\\",
            ["\\\\srv\\share\\a.txt", "\\\\srv\\share\\dir\\b.txt"],
            ["\\\\srv\\share2\\a.txt", "\\\\srv\\share$\\a.txt"],
        ),
    ],
    ids=["drive-root", "unc-share-root"],
)
def test_protection_covers_the_subtree_of_an_error_path_ending_with_a_separator(
    tmp_path, monkeypatch, error, inside, outside
) -> None:
    protected = _r4_protect(
        tmp_path, monkeypatch, "trailing_sep.sqlite", ("\\", "/"), inside + outside, errors=[error]
    )
    assert protected == set(inside)


@pytest.mark.parametrize(
    ("seps", "error", "inside", "outside"),
    [
        (("\\", "/"), "Z:\\foo", ["Z:\\foo", "Z:\\foo\\a.txt"], ["Z:\\foo2\\a.txt", "Z:\\foo.txt"]),
        (("/",), "/p/foo", ["/p/foo", "/p/foo/a.txt"], ["/p/foo2/a.txt", "/p/foo.txt"]),
        # POSIX では末尾の `\` は名前の一部であり、区切りとして落とさない。
        (("/",), "/p/a\\", ["/p/a\\", "/p/a\\/x.txt"], ["/p/a", "/p/a/x.txt", "/p/a\\y.txt"]),
    ],
    ids=["windows", "posix", "posix-name-ending-with-backslash"],
)
def test_protection_of_an_ordinary_error_path_does_not_reach_siblings(
    tmp_path, monkeypatch, seps, error, inside, outside
) -> None:
    protected = _r4_protect(
        tmp_path, monkeypatch, "siblings.sqlite", seps, inside + outside, errors=[error]
    )
    assert protected == set(inside)


# --- ac2: 登録フォルダのパス編集で索引を新しいパスへ移す（D-64） -----------------


def _relocate_tag(db: Path, path, names: list[str]) -> None:
    conn = open_connection(db)
    try:
        file_id = conn.execute("SELECT file_id FROM files WHERE path=?", (str(path),)).fetchone()[0]
        replace_tags(conn, file_id, names)
        conn.commit()
    finally:
        conn.close()


def _relocate_dump(db: Path) -> dict[str, list[tuple]]:
    """索引の中身を丸ごと取り出す（何も変わらないことの確認用）。"""
    conn = open_connection(db)
    try:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
            for table in ("roots", "files", "contents", "file_tags", "meta")
        }
    finally:
        conn.close()


def _relocate_rows(db: Path, root) -> dict[str, tuple[int, int]]:
    """ルートの行を `path -> (file_id, file_count)` で返す。"""
    conn = open_connection(db)
    try:
        return {
            row["path"]: (row["file_id"], row["file_count"])
            for row in conn.execute(
                "SELECT f.path, f.file_id, r.file_count FROM files f "
                "JOIN roots r ON r.root_id=f.root_id WHERE r.path=?",
                (str(root),),
            )
        }
    finally:
        conn.close()


def _relocate_scalar(db: Path, sql: str, params: tuple = ()):
    conn = open_connection(db)
    try:
        row = conn.execute(sql, params).fetchone()
        return None if row is None else row[0]
    finally:
        conn.close()


def test_relocate_root_keeps_manual_tags_and_content_under_the_new_path(workspace) -> None:
    root, db = workspace
    new_root = root.parent / "moved"
    refresh(root, db)
    _relocate_tag(db, root / "docs" / "report_2024.txt", ["重要"])
    before = _relocate_rows(db, root)

    result = Indexer(db).relocate_root(str(root), str(new_root))

    assert result == {"moved": True, "cancelled": False, "files": len(before)}
    after = _relocate_rows(db, new_root)
    # file_id は変わらず、件数は実際の行数になる
    assert {path: ids[0] for path, ids in after.items()} == {
        str(new_root / Path(path).relative_to(root)): ids[0] for path, ids in before.items()
    }
    assert {count for _id, count in after.values()} == {len(before)}
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM roots") == 1
    new_report = new_root / "docs" / "report_2024.txt"
    assert _q33_tags_of(db, str(new_report)) == {"重要"}
    hits = IndexSearchService(db).search_content(
        parse_query("年間売上"), [str(new_root)], ext_filter=None, limit=100
    )
    assert [hit.path for hit in hits] == [str(new_report)]


def test_refresh_after_relocating_a_renamed_folder_keeps_tags_without_reextraction(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    _relocate_tag(db, root / "docs" / "report_2024.txt", ["重要"])
    before = _relocate_rows(db, root)
    new_root = root.parent / "renamed"
    root.rename(new_root)

    assert Indexer(db).relocate_root(str(root), str(new_root))["moved"]
    # 新しい場所はまだ確かめていない
    assert _relocate_scalar(db, "SELECT scan_partial FROM roots WHERE path=?", (str(new_root),)) == 1
    summary = refresh(new_root, db)[0]

    assert (summary.status, summary.extracted, summary.content_complete) == ("done", 0, True)
    assert _relocate_scalar(db, "SELECT scan_partial FROM roots WHERE path=?", (str(new_root),)) == 0
    after = _relocate_rows(db, new_root)
    assert sorted(ids[0] for ids in after.values()) == sorted(ids[0] for ids in before.values())
    new_report = new_root / "docs" / "report_2024.txt"
    assert _q33_tags_of(db, str(new_report)) == {"重要"}
    assert _relocate_scalar(
        db,
        "SELECT c.text FROM contents c JOIN files f ON f.file_id=c.file_id WHERE f.path=?",
        (str(new_report),),
    ) == "年間売上の報告書です"


def _relocate_nested_tree(tmp_path) -> tuple[Path, Path, Path]:
    """`data` を登録した状態。`data/sub` の内と外に、手動タグ付きのファイルがある。"""
    root = tmp_path / "data"
    sub = root / "sub"
    sub.mkdir(parents=True)
    (root / "x.txt").write_text("outer file text", encoding="utf-8")
    (sub / "x.txt").write_text("inner file", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(root, db)
    _relocate_tag(db, root / "x.txt", ["外"])
    _relocate_tag(db, sub / "x.txt", ["内"])
    return root, sub, db


def test_relocate_root_narrowed_to_a_subfolder_moves_only_the_rows_below_it(tmp_path) -> None:
    root, sub, db = _relocate_nested_tree(tmp_path)
    before = _relocate_rows(db, root)

    result = Indexer(db).relocate_root(str(root), str(sub))

    assert result == {"moved": True, "cancelled": False, "files": 1}
    summary = refresh(sub, db)[0]
    assert (summary.status, summary.extracted) == ("done", 0)
    assert {path: ids[0] for path, ids in _relocate_rows(db, sub).items()} == {
        str(sub / "x.txt"): before[str(sub / "x.txt")][0]
    }
    assert _q33_tags_of(db, str(sub / "x.txt")) == {"内"}
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM contents") == 2
    # 範囲外の行（新ルート自身の行を含む）は、旧ルートに残る
    assert set(_relocate_rows(db, root)) == {str(root / "x.txt"), str(sub)}
    assert _q33_tags_of(db, str(root / "x.txt")) == {"外"}


def test_relocate_root_marks_the_kept_rows_of_the_old_root_as_incomplete(tmp_path) -> None:
    """旧フォルダを登録し直したとき、移した分が欠けた索引を完全なものとして見せない。"""
    root, sub, db = _relocate_nested_tree(tmp_path)

    Indexer(db).relocate_root(str(root), str(sub))

    status = Indexer(db).root_status([str(root)])[str(root)]
    assert (status["indexed"], status["scan_partial"]) == (True, True)


@pytest.mark.parametrize("renamed", [False, True], ids=["same-place", "renamed"])
def test_relocate_root_moves_rows_of_a_root_registered_with_another_spelling(tmp_path, renamed) -> None:
    """設定の綴りが正規化されていなくても、走査が書いた行を取りこぼさない。"""
    root = tmp_path / "data"
    root.mkdir()
    (root / "a.txt").write_text("本文", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    spelled = os.sep.join((str(tmp_path), ".", "data"))
    refresh(spelled, db)
    _relocate_tag(db, root / "a.txt", ["手動"])
    new = root.rename(tmp_path / "moved") if renamed else root

    assert Indexer(db).relocate_root(spelled, str(new)) == {"moved": True, "cancelled": False, "files": 1}

    summary = refresh(new, db)[0]
    assert (summary.status, summary.extracted) == ("done", 0)
    assert _q33_tags_of(db, str(new / "a.txt")) == {"手動"}
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM roots") == 1


def test_relocate_root_widened_again_after_narrowing_restores_everything(tmp_path) -> None:
    root, sub, db = _relocate_nested_tree(tmp_path)
    before = _relocate_rows(db, root)
    Indexer(db).relocate_root(str(root), str(sub))
    refresh(sub, db)

    assert Indexer(db).relocate_root(str(sub), str(root))["moved"]
    summary = refresh(root, db)[0]

    assert (summary.status, summary.extracted) == ("done", 0)
    assert {path: ids[0] for path, ids in _relocate_rows(db, root).items()} == {
        path: ids[0] for path, ids in before.items()
    }
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM roots") == 1
    assert _q33_tags_of(db, str(root / "x.txt")) == {"外"}
    assert _q33_tags_of(db, str(sub / "x.txt")) == {"内"}


def test_relocate_root_widened_to_the_parent_folder_keeps_paths(tmp_path) -> None:
    root, sub, _ = _relocate_nested_tree(tmp_path)
    db = tmp_path / "sub_only.sqlite"
    refresh(sub, db)
    _relocate_tag(db, sub / "x.txt", ["内"])
    before = _relocate_rows(db, sub)

    assert Indexer(db).relocate_root(str(sub), str(root))["files"] == 1
    summary = refresh(root, db)[0]

    assert (summary.status, summary.extracted) == ("done", 1)  # 新しく範囲に入った1件だけ
    path = str(sub / "x.txt")
    assert _relocate_rows(db, root)[path][0] == before[path][0]
    assert _q33_tags_of(db, path) == {"内"}


@pytest.mark.parametrize(
    ("seps", "old", "new", "paths", "moved", "kept"),
    [
        (
            ("\\", "/"), "Z:\\", "Z:\\x",
            ["Z:\\x", "Z:\\x\\a", "Z:\\xy\\b"], ["Z:\\x\\a"], ["Z:\\x", "Z:\\xy\\b"],
        ),
        (("\\", "/"), "Z:\\x", "Z:\\", ["Z:\\x\\a"], ["Z:\\x\\a"], []),
        (("/",), "/", "/x", ["/x", "/x/a", "/xy/b"], ["/x/a"], ["/x", "/xy/b"]),
        (("/",), "/x", "/", ["/x/a"], ["/x/a"], []),
        (("/",), "/a", "/ab", ["/a/f"], ["/ab/f"], []),
        (("/",), "/ab", "/a", ["/ab/f"], ["/a/f"], []),
    ],
    ids=["narrow-drive", "widen-drive", "narrow-fsroot", "widen-fsroot", "a-to-ab", "ab-to-a"],
)
def test_relocate_root_distinguishes_nested_paths_by_whole_components(
    tmp_path, monkeypatch, seps, old, new, paths, moved, kept
) -> None:
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", seps)
    db = tmp_path / "index.sqlite"
    _relocate_seed(db, old, paths)

    assert Indexer(db).relocate_root(old, new)["files"] == len(moved)

    assert set(_relocate_rows(db, new)) == set(moved)
    assert set(_relocate_rows(db, old)) == set(kept)


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        ("C:\\Data", "c:/data/SUB", "c:/data/SUB\\a"),
        ("c:\\data\\sub", "C:/Data", "C:/Data\\sub\\a"),
    ],
    ids=["narrow", "widen"],
)
def test_relocate_root_ignores_case_and_separator_spelling_on_windows(
    tmp_path, monkeypatch, old, new, expected
) -> None:
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/"))
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True)
    db = tmp_path / "index.sqlite"
    _relocate_seed(db, old, ["C:\\Data\\sub\\a" if "Data" in old else "c:\\data\\sub\\a"])

    assert Indexer(db).relocate_root(old, new)["files"] == 1

    assert set(_relocate_rows(db, new)) == {expected}


def test_relocate_root_merges_rows_that_differ_only_in_spelling_on_windows(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/"))
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True)
    db = tmp_path / "index.sqlite"
    _relocate_seed(db, "C:\\d\\SUB", ["C:\\d\\SUB\\a"])
    _relocate_seed(db, "C:\\d", ["C:\\d\\sub\\a"])
    _relocate_tag(db, "C:\\d\\SUB\\a", ["重要"])

    assert Indexer(db).relocate_root("C:\\d\\SUB", "C:\\d")["moved"]

    assert set(_relocate_rows(db, "C:\\d")) == {"C:\\d\\sub\\a"}
    assert _q33_tags_of(db, "C:\\d\\sub\\a") == {"重要"}


def _relocate_seed(db: Path, root: str, paths: list[str]) -> None:
    """OS のパスに依らず SQL の書き換えを確かめるための索引を直接作る。"""
    conn = open_connection(db)
    try:
        root_id = conn.execute(
            "INSERT INTO roots(path, last_indexed_at, file_count) VALUES(?, 1.0, ?)",
            (root, len(paths)),
        ).lastrowid
        conn.executemany(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime) VALUES(?, ?, 'f', '', 1, 1.0)",
            [(root_id, path) for path in paths],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("seps", "old", "new", "suffixes"),
    [
        (("\\", "/"), "Z:\\", "Y:\\", [("Z:\\a.txt", "Y:\\a.txt"), ("Z:\\d\\b", "Y:\\d\\b")]),
        (("\\", "/"), "Z:\\", "D:\\data", [("Z:\\a.txt", "D:\\data\\a.txt"), ("Z:\\d\\b", "D:\\data\\d\\b")]),
        (("\\", "/"), "D:\\data", "Z:\\", [("D:\\data\\a.txt", "Z:\\a.txt"), ("D:\\data\\d\\b", "Z:\\d\\b")]),
        (("\\", "/"), "D:\\𠮷野\ue000", "D:\\新", [("D:\\𠮷野\ue000\\表.txt", "D:\\新\\表.txt")]),
        (("\\", "/"), "\\\\srv\\share\\", "\\\\nas\\s", [("\\\\srv\\share\\d\\b", "\\\\nas\\s\\d\\b")]),
        (("\\", "/"), "D:/Old/", "D:\\new", [("D:\\Old\\d\\b", "D:\\new\\d\\b")]),
        (("/",), "/p/old", "/p/new", [("/p/old/a\\b", "/p/new/a\\b")]),
    ],
    ids=[
        "drive-to-drive", "drive-to-folder", "folder-to-drive", "gaiji-folder", "unc-to-folder",
        "slash-folder", "posix-folder",
    ],
)
def test_relocate_root_rewrites_the_prefix_for_roots_with_and_without_a_separator(
    tmp_path, monkeypatch, seps, old, new, suffixes
) -> None:
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", seps)
    db = tmp_path / "index.sqlite"
    _relocate_seed(db, old, [before for before, _after in suffixes])

    result = Indexer(db).relocate_root(old, new)

    assert result == {"moved": True, "cancelled": False, "files": len(suffixes)}
    assert set(_relocate_rows(db, new)) == {after for _before, after in suffixes}
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM roots") == 1


def test_relocate_root_leaves_rows_outside_the_old_root_untouched(tmp_path, monkeypatch) -> None:
    """旧ルートの配下に見えない行は移さない。CASCADE で消さないよう旧ルートの行も残す。"""
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/"))
    db = tmp_path / "index.sqlite"
    strays = ["D:\\old", "D:\\old2\\b", "E:\\c"]
    _relocate_seed(db, "D:\\old", ["D:\\old\\a", *strays])
    _relocate_tag(db, "D:\\old2\\b", ["重要"])

    result = Indexer(db).relocate_root("D:\\old", "D:\\new")

    assert result == {"moved": True, "cancelled": False, "files": 1}
    assert set(_relocate_rows(db, "D:\\new")) == {"D:\\new\\a"}
    remaining = _relocate_rows(db, "D:\\old")
    assert set(remaining) == set(strays)
    assert {count for _id, count in remaining.values()} == {len(strays)}
    assert _q33_tags_of(db, "D:\\old2\\b") == {"重要"}


def test_relocate_root_narrowing_merges_old_rows_that_become_the_same_path(tmp_path, monkeypatch) -> None:
    """綴りだけ違うフォルダの行が旧側に両方残っていても、1行にまとめてタグを失わない。"""
    monkeypatch.setattr(indexer_module, "_DIRECT_CHILD_SEPARATORS", ("\\", "/"))
    monkeypatch.setattr(indexer_module, "_CASE_INSENSITIVE_PATHS", True)
    db = tmp_path / "index.sqlite"
    _relocate_seed(db, "D:\\", ["D:\\Data\\a.txt", "D:\\data\\a.txt", "D:\\data\\A.txt"])
    _relocate_tag(db, "D:\\Data\\a.txt", ["旧い綴り"])
    _relocate_tag(db, "D:\\data\\a.txt", ["今の綴り"])
    kept = _relocate_rows(db, "D:\\")["D:\\data\\a.txt"][0]

    assert Indexer(db).relocate_root("D:\\", "D:\\data")["moved"]

    rows = _relocate_rows(db, "D:\\data")
    # 大文字小文字を区別するフォルダの別ファイル（`A.txt`）まではまとめない。
    assert set(rows) == {"D:\\data\\a.txt", "D:\\data\\A.txt"}
    assert rows["D:\\data\\a.txt"][0] == kept
    assert _q33_tags_of(db, "D:\\data\\a.txt") == {"旧い綴り", "今の綴り"}


def _relocate_merge_setup(tmp_path) -> tuple[Path, Path, Path]:
    """旧と新の両方に索引がある状態（新側は「外すだけ」で残った索引）。"""
    old, new = tmp_path / "old", tmp_path / "new"
    for folder, shared in ((old, "old side text"), (new, "new side text!!")):
        folder.mkdir()
        (folder / "shared.txt").write_text(shared, encoding="utf-8")
    (old / "only_old.txt").write_text("only old text", encoding="utf-8")
    (new / "only_new.txt").write_text("only new text", encoding="utf-8")
    db = tmp_path / "index.sqlite"
    refresh(old, db)
    refresh(new, db)
    _relocate_tag(db, old / "shared.txt", ["旧", "共通"])
    _relocate_tag(db, old / "only_old.txt", ["旧だけ"])
    _relocate_tag(db, new / "shared.txt", ["新", "共通"])
    return old, new, db


def test_relocate_root_merges_into_an_existing_index_of_the_new_path(tmp_path) -> None:
    old, new, db = _relocate_merge_setup(tmp_path)
    old_rows, new_rows = _relocate_rows(db, old), _relocate_rows(db, new)

    result = Indexer(db).relocate_root(str(old), str(new))

    assert result == {"moved": True, "cancelled": False, "files": 2}
    merged = _relocate_rows(db, new)
    assert {path: ids[0] for path, ids in merged.items()} == {
        str(new / "shared.txt"): new_rows[str(new / "shared.txt")][0],
        str(new / "only_new.txt"): new_rows[str(new / "only_new.txt")][0],
        str(new / "only_old.txt"): old_rows[str(old / "only_old.txt")][0],
    }
    assert {count for _id, count in merged.values()} == {3}
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM roots") == 1
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM files") == 3
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM contents") == 3
    assert _q33_tags_of(db, str(new / "shared.txt")) == {"新", "旧", "共通"}
    assert _q33_tags_of(db, str(new / "only_old.txt")) == {"旧だけ"}
    search = IndexSearchService(db)
    for query, expected in (("new side", ["shared.txt"]), ("old side", []), ("only old", ["only_old.txt"])):
        hits = search.search_content(parse_query(f'"{query}"'), [str(new)], ext_filter=None, limit=10)
        assert [hit.name for hit in hits] == expected


def test_relocate_root_merge_with_another_content_policy_drops_ineligible_text(tmp_path) -> None:
    """抽出設定の違う索引を統合したら、次の更新で対象外の本文を落とす。"""
    old, new, db = _relocate_merge_setup(tmp_path)
    (old / "notes.md").write_text("markdown text", encoding="utf-8")
    refresh(old, db)
    conn = open_connection(db)
    try:
        conn.execute(
            "UPDATE roots SET content_policy=? WHERE path=?",
            ('{"extensions":["txt"],"max_bytes":1048576}', str(new)),
        )
        conn.commit()
    finally:
        conn.close()
    (new / "only_old.txt").write_bytes((old / "only_old.txt").read_bytes())
    (new / "notes.md").write_bytes((old / "notes.md").read_bytes())
    stamp = (old / "notes.md").stat()
    os.utime(new / "notes.md", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))

    Indexer(db).relocate_root(str(old), str(new))
    Indexer(db).refresh(
        [str(new)],
        SearchSettings(),
        IndexSettings(extraction_workers=1, content_extensions=["txt"], max_file_mb=1),
        content_enabled=True,
        cancel=CancelToken(),
        on_progress=lambda _p: None,
    )

    assert _relocate_scalar(
        db,
        "SELECT COUNT(*) FROM contents c JOIN files f ON f.file_id=c.file_id WHERE f.ext='md'",
    ) == 0


class _CancelAfter(CancelToken):
    """`checks` 回目の確認より後は中止されたことになる。"""

    def __init__(self, checks: int) -> None:
        super().__init__()
        self._remaining = checks

    def is_cancelled(self) -> bool:
        self._remaining -= 1
        return self._remaining < 0


def test_relocate_root_cancelled_at_any_check_changes_nothing(tmp_path) -> None:
    old, new, db = _relocate_merge_setup(tmp_path)
    before = _relocate_dump(db)

    for checks in range(1000):
        result = Indexer(db).relocate_root(str(old), str(new), cancel=_CancelAfter(checks))
        if result["moved"]:
            break
        assert result == {"moved": False, "cancelled": True, "files": 0}
        assert _relocate_dump(db) == before

    assert result["moved"]
    assert checks >= 5


def test_relocate_root_error_after_moving_rows_rolls_back_everything(tmp_path) -> None:
    old, new, db = _relocate_merge_setup(tmp_path)
    conn = open_connection(db)
    try:
        conn.execute(
            "CREATE TRIGGER relocate_boom BEFORE DELETE ON roots BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )
        conn.commit()
    finally:
        conn.close()
    before = _relocate_dump(db)

    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        Indexer(db).relocate_root(str(old), str(new))

    assert _relocate_dump(db) == before


def test_relocate_root_drops_the_quick_scan_state_of_both_roots(tmp_path) -> None:
    old, new, db = _relocate_merge_setup(tmp_path)
    count = "SELECT COUNT(*) FROM meta WHERE key LIKE 'quick_scan:%'"
    assert _relocate_scalar(db, count) == 2

    Indexer(db).relocate_root(str(old), str(new))

    assert _relocate_scalar(db, count) == 0


def test_relocate_root_without_an_old_index_or_change_does_nothing(workspace) -> None:
    root, db = workspace
    refresh(root, db)
    before = _relocate_dump(db)
    nothing = {"moved": False, "cancelled": False, "files": 0}

    assert Indexer(db).relocate_root(str(root.parent / "missing"), str(root.parent / "x")) == nothing
    assert Indexer(db).relocate_root(str(root), str(root)) == nothing
    assert _relocate_dump(db) == before


def test_partial_failure_listing_a_filesystem_root_keeps_unseen_contents(tmp_path, monkeypatch) -> None:
    """内容索引ありでも、見えなかった行の本文が残り、走査が不完全と記録される。"""
    root = os.path.abspath(os.sep)
    names = [f"nodivra_ac1_{i}.txt" for i in range(10)]
    fail_after: list[int | None] = [None]
    real_scandir, real_isdir = os.scandir, os.path.isdir

    def fake_scandir(path="."):
        if os.fspath(path) == root:
            return _RootScandir([_RootEntry(root, name) for name in names], fail_after[0])
        return real_scandir(path)

    monkeypatch.setattr(walker_module.os, "scandir", fake_scandir)
    monkeypatch.setattr(os.path, "isdir", lambda p: True if os.fspath(p) == root else real_isdir(p))
    monkeypatch.setattr(
        indexer_module.extractors,
        "extract_batch",
        lambda items, _max: [(i, mtime, "OK", f"text of {path}", None) for i, path, _e, mtime in items],
    )
    db = tmp_path / "index.sqlite"
    assert refresh(root, db)[0].status == "done"
    assert _relocate_scalar(db, "SELECT COUNT(*) FROM contents") == len(names)

    fail_after[0] = 3
    assert refresh(root, db)[0].status == "done"

    assert _relocate_scalar(db, "SELECT COUNT(*) FROM contents") == len(names)
    assert _relocate_scalar(db, "SELECT scan_partial FROM roots") == 1


def test_refresh_without_content_index_is_not_reported_as_unfinished_work(workspace) -> None:
    """内容索引を意図してオフにした更新で「未処理が残りました」と知らせない。"""
    root, db = workspace
    summary = Indexer(db).refresh(
        [str(root)], SearchSettings(), IndexSettings(), content_enabled=False,
        cancel=CancelToken(), on_progress=lambda _payload: None,
    )[0]

    assert summary.status == "done"
    assert "内容索引" not in summary.message


def test_duplicate_detection_covers_only_the_given_roots(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    roots = [tmp_path / name for name in ("kept", "left")]
    for root in roots:
        root.mkdir()
        for name in ("a.bin", "b.bin"):
            (root / name).write_bytes(b"same bytes")
        refresh(root, db, content=False)

    detect = DuplicateService(db).detect

    assert [set(group.paths) for group in detect([str(roots[0])])] == [
        {str(roots[0] / name) for name in ("a.bin", "b.bin")}
    ]
    assert detect([]) == []
    assert [group.path_count for group in detect()] == [4]


def test_duplicate_detection_reports_files_it_could_not_read(workspace) -> None:
    root, db = workspace
    for name in ("a", "b", "gone"):
        (root / f"dup-{name}.bin").write_bytes(b"same bytes")
    refresh(root, db, content=False)
    (root / "dup-gone.bin").unlink()

    groups = DuplicateService(db).detect()

    assert [group.path_count for group in groups] == [2]
    assert groups.unreadable_count == 1

    (root / "dup-b.bin").unlink()
    groups = DuplicateService(db).detect()

    assert groups == []
    assert groups.unreadable_count == 2
