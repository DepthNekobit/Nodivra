from nodivra.services import tags as tags_module
from nodivra.services.tags import auto_tag_untagged, file_tag_names, replace_tags
from nodivra.storage.db import open_connection


def _tag_db(tmp_path, extensions: list[str]):
    conn = open_connection(tmp_path / "tags.sqlite")
    root_id = conn.execute("INSERT INTO roots(path) VALUES('/data')").lastrowid
    for index, extension in enumerate(extensions, start=1):
        conn.execute(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES(?, ?, ?, ?, 0, 1.0, 0)",
            (root_id, f"/data/f{index}.{extension}", f"f{index}.{extension}", extension),
        )
    conn.commit()
    return conn, root_id


def test_auto_tag_batches_preserve_classification_and_manual_state(tmp_path) -> None:
    conn, root_id = _tag_db(tmp_path, ["txt", "JPG", "unknown"])
    try:
        manual_id = conn.execute(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir, tags_initialized) "
            "VALUES(?, '/data/manual.txt', 'manual.txt', 'txt', 0, 1.0, 0, 1)",
            (root_id,),
        ).lastrowid
        directory_id = conn.execute(
            "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES(?, '/data/folder', 'folder', '', 0, 1.0, 1)",
            (root_id,),
        ).lastrowid
        conn.commit()

        assert auto_tag_untagged(conn, root_id, batch_size=2) == 3

        tagged = {
            row["path"]: row["name"]
            for row in conn.execute(
                "SELECT f.path, t.name FROM files f "
                "JOIN file_tags ft ON ft.file_id=f.file_id "
                "JOIN tags t ON t.tag_id=ft.tag_id"
            )
        }
        assert tagged == {
            "/data/f1.txt": "document",
            "/data/f2.JPG": "image",
            "/data/f3.unknown": "other",
        }
        assert conn.execute(
            "SELECT tags_initialized FROM files WHERE file_id=?", (manual_id,)
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT tags_initialized FROM files WHERE file_id=?", (directory_id,)
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_auto_tag_uses_one_set_update_per_bounded_batch(tmp_path) -> None:
    conn, root_id = _tag_db(tmp_path, ["dat"] * 25)
    statements = []
    try:
        conn.set_trace_callback(statements.append)

        assert auto_tag_untagged(conn, root_id, batch_size=10) == 25

        updates = [
            statement for statement in statements
            if statement.startswith("UPDATE files SET tags_initialized=1")
        ]
        assert len(updates) == 3
        assert conn.execute("SELECT SUM(tags_initialized) FROM files").fetchone()[0] == 25
        assert auto_tag_untagged(conn, root_id, batch_size=10) == 0
    finally:
        conn.close()


def test_auto_tag_rolls_back_interrupted_batch_and_retries(tmp_path) -> None:
    conn, root_id = _tag_db(tmp_path, ["dat"] * 12)
    cancelled = [False]
    try:
        def cancel_after_update(statement: str) -> None:
            if statement.startswith("UPDATE files SET tags_initialized=1"):
                cancelled[0] = True

        conn.set_trace_callback(cancel_after_update)
        assert auto_tag_untagged(
            conn, root_id, batch_size=10, is_cancelled=lambda: cancelled[0]
        ) == 0
        assert conn.execute("SELECT SUM(tags_initialized) FROM files").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM file_tags").fetchone()[0] == 0

        conn.set_trace_callback(None)
        cancelled[0] = False
        assert auto_tag_untagged(
            conn, root_id, batch_size=10, is_cancelled=lambda: cancelled[0]
        ) == 12
    finally:
        conn.close()


def test_auto_tag_batch_scan_uses_keyset_index_not_a_full_root_sort(tmp_path) -> None:
    """`REV-40` の主張はプランで固定する。全件再ソートに戻ると失敗する。"""
    conn, root_id = _tag_db(tmp_path, ["dat"] * 3)
    try:
        select_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT f.file_id, f.ext FROM files f "
                "WHERE f.root_id=? AND f.is_dir=0 AND f.tags_initialized=0 AND f.file_id>? "
                "ORDER BY f.file_id LIMIT ?",
                (root_id, 0, 10),
            )
        )
        assert "idx_files_tag_backfill" in select_plan
        assert "file_id>?" in select_plan
        # バッチ毎に残り全行を並べ替えていた O(n^2) の痕跡。
        assert "TEMP B-TREE" not in select_plan.upper()

        update_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "UPDATE files SET tags_initialized=1 "
                "WHERE root_id=? AND is_dir=0 AND tags_initialized=0 "
                "AND file_id>? AND file_id<=?",
                (root_id, 0, 10),
            )
        )
        assert "idx_files_tag_backfill" in update_plan
        assert "file_id>?" in update_plan
    finally:
        conn.close()


def test_auto_tag_backfill_cost_stays_near_linear_across_batches(tmp_path) -> None:
    """バッチ数が増えても総走査量が増えないことを、SQLite の実行ステップ数で確認する。"""
    conn, root_id = _tag_db(tmp_path, ["dat"] * 600)
    try:
        # 1バッチで流し切る場合と、60バッチに分ける場合の総VMステップを比べる。
        one_batch = _backfill_vm_steps(conn, root_id, batch_size=600)
        _reset_backfill(conn)
        many_batches = _backfill_vm_steps(conn, root_id, batch_size=10)
        # キーセット索引が効いていれば総走査量はほぼ一定（実測 約1.0倍）。
        # 全件再ソートに戻ると、バッチ毎に残り全行を読み直すため約10.6倍に膨らむ。
        assert many_batches < one_batch * 3, (one_batch, many_batches)
    finally:
        conn.close()


def _reset_backfill(conn) -> None:
    conn.execute("UPDATE files SET tags_initialized=0")
    conn.execute("DELETE FROM file_tags")
    conn.commit()


def _backfill_vm_steps(conn, root_id: int, *, batch_size: int) -> int:
    steps = 0

    def tick() -> int:
        nonlocal steps
        steps += 1
        return 0

    conn.set_progress_handler(tick, 10)
    try:
        auto_tag_untagged(conn, root_id, batch_size=batch_size)
    finally:
        conn.set_progress_handler(None, 0)
    return steps


def test_manual_clear_during_a_batch_is_not_overwritten(tmp_path, monkeypatch) -> None:
    """バッチ SELECT から挿入までの窓で全消ししたタグを復活させない（`D-28`）。

    `REV-40` でバッチを 500 -> 10,000 行に広げたため、この窓は約20倍になった。
    """
    conn, root_id = _tag_db(tmp_path, ["txt"] * 3)
    try:
        target = conn.execute(
            "SELECT file_id FROM files ORDER BY file_id LIMIT 1"
        ).fetchone()[0]

        # SELECT 済みの行を、executemany の直前に手動で全消しする。
        # automatic_tags はその窓の中で呼ばれる。
        real = tags_module.automatic_tags
        cleared = []

        def clear_target_midway(ext: str):
            if not cleared:
                cleared.append(True)
                replace_tags(conn, target, [])
            return real(ext)

        monkeypatch.setattr(tags_module, "automatic_tags", clear_target_midway)
        auto_tag_untagged(conn, root_id, batch_size=10)

        assert cleared, "窓の中で全消しできていない（テストが前提を満たしていない）"
        assert file_tag_names(conn, target) == []
        assert conn.execute(
            "SELECT tags_initialized FROM files WHERE file_id=?", (target,)
        ).fetchone()[0] == 1
    finally:
        conn.close()
