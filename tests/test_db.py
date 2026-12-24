"""SQLite スキーマの作成・移行テスト。"""

import contextlib
import sqlite3
import threading

import pytest

from nodivra.storage import db as db_module
from nodivra.storage.db import (
    SCHEMA_VERSION,
    SchemaMigrationBackupError,
    open_connection,
)

# v1 当時のスキーマ（files.path がグローバル一意・世代列あり・NFKC 正規化なし）
_V1_SCHEMA = """
CREATE TABLE roots (
  root_id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  last_indexed_at REAL,
  file_count INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE files (
  file_id INTEGER PRIMARY KEY,
  root_id INTEGER NOT NULL REFERENCES roots(root_id) ON DELETE CASCADE,
  path TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  name_lower TEXT NOT NULL,
  ext TEXT NOT NULL,
  parent TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  generation INTEGER NOT NULL,
  content_status TEXT,
  content_mtime REAL
);
CREATE INDEX idx_files_root ON files(root_id);
CREATE INDEX idx_files_name_lower ON files(name_lower);
CREATE INDEX idx_files_ext ON files(ext);
CREATE INDEX idx_files_root_gen ON files(root_id, generation);
CREATE TABLE contents (
  file_id INTEGER PRIMARY KEY REFERENCES files(file_id) ON DELETE CASCADE,
  text TEXT NOT NULL
);
CREATE VIRTUAL TABLE content_fts USING fts5(
  text,
  content='contents',
  content_rowid='file_id',
  tokenize='unicode61'
);
CREATE TRIGGER contents_ai AFTER INSERT ON contents BEGIN
  INSERT INTO content_fts(rowid, text) VALUES (new.file_id, new.text);
END;
CREATE TRIGGER contents_ad AFTER DELETE ON contents BEGIN
  INSERT INTO content_fts(content_fts, rowid, text) VALUES('delete', old.file_id, old.text);
END;
CREATE TRIGGER contents_au AFTER UPDATE ON contents BEGIN
  INSERT INTO content_fts(content_fts, rowid, text) VALUES('delete', old.file_id, old.text);
  INSERT INTO content_fts(rowid, text) VALUES (new.file_id, new.text);
END;
CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def test_fresh_schema_is_current(tmp_path) -> None:
    conn = open_connection(tmp_path / "new.sqlite")
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = _columns(conn, "files")
        assert "is_dir" in cols
        assert "generation" in cols
        assert "content_policy" in _columns(conn, "roots")
        assert "name" not in cols
        assert "parent" not in cols
        index_names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_files_content_searchable" in index_names
        assert "idx_files_content_incomplete" in index_names
        assert "idx_files_content_ok" not in index_names
        assert "idx_files_root_generation" not in index_names
        searchable_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM files "
                "WHERE root_id=? "
                "AND content_status IN ('OK', 'TRUNCATED')",
                (1,),
            )
        )
        incomplete_plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN SELECT 1 FROM files "
                "WHERE root_id=? "
                "AND content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED') LIMIT 1",
                (1,),
            )
        )
        assert "idx_files_content_searchable" in searchable_plan
        assert "idx_files_content_incomplete" in incomplete_plan
    finally:
        conn.close()


def test_fresh_schema_failure_rolls_back_and_retries(tmp_path, monkeypatch) -> None:
    db = tmp_path / "retry.sqlite"
    original = db_module._SCHEMA_TEMPLATE
    broken = original.replace(
        "CREATE TABLE contents (",
        "THIS IS INVALID SQL;\nCREATE TABLE contents (",
        1,
    )
    monkeypatch.setattr(db_module, "_SCHEMA_TEMPLATE", broken)

    with pytest.raises(sqlite3.OperationalError):
        open_connection(db)

    raw = sqlite3.connect(db)
    try:
        tables = raw.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
        assert tables == []
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        raw.close()

    monkeypatch.setattr(db_module, "_SCHEMA_TEMPLATE", original)
    retried = open_connection(db)
    try:
        assert retried.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert _columns(retried, "roots")
        assert _columns(retried, "files")
    finally:
        retried.close()


def test_partial_v0_cleanup_failure_restores_original_schema(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "partial-cleanup-rollback.sqlite"
    raw = sqlite3.connect(db)
    raw.executescript(
        """
        CREATE TABLE roots(root_id INTEGER PRIMARY KEY, path TEXT UNIQUE);
        CREATE TABLE files(
          file_id INTEGER PRIMARY KEY,
          root_id INTEGER NOT NULL,
          path TEXT NOT NULL
        );
        CREATE INDEX idx_files_root ON files(root_id);
        """
    )
    raw.close()

    original = db_module._SCHEMA_TEMPLATE
    broken = original.replace(
        "CREATE TABLE contents (",
        "THIS IS INVALID SQL;\nCREATE TABLE contents (",
        1,
    )
    monkeypatch.setattr(db_module, "_SCHEMA_TEMPLATE", broken)

    with pytest.raises(sqlite3.OperationalError):
        open_connection(db)

    untouched = sqlite3.connect(db)
    try:
        objects = {
            (row[0], row[1])
            for row in untouched.execute(
                "SELECT type, name FROM sqlite_master "
                "WHERE name NOT LIKE 'sqlite_%'"
            )
        }
        assert ("table", "roots") in objects
        assert ("table", "files") in objects
        assert ("index", "idx_files_root") in objects
        assert ("table", "contents") not in objects
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        untouched.close()

    monkeypatch.setattr(db_module, "_SCHEMA_TEMPLATE", original)
    recovered = open_connection(db)
    try:
        assert recovered.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert "content_complete" in _columns(recovered, "roots")
    finally:
        recovered.close()


def test_empty_legacy_partial_v0_schema_is_rebuilt(tmp_path) -> None:
    db = tmp_path / "legacy-partial.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.executescript(
            """
            CREATE TABLE roots (
              root_id INTEGER PRIMARY KEY,
              path TEXT NOT NULL UNIQUE
            );
            CREATE TABLE files (
              file_id INTEGER PRIMARY KEY,
              root_id INTEGER NOT NULL,
              path TEXT NOT NULL
            );
            CREATE INDEX idx_files_root ON files(root_id);
            """
        )
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        raw.close()

    recovered = open_connection(db)
    try:
        assert recovered.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert "content_complete" in _columns(recovered, "roots")
        assert "content_status" in _columns(recovered, "files")
        assert recovered.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        recovered.close()


def test_empty_v0_tag_tables_are_rebuilt(tmp_path) -> None:
    db = tmp_path / "v0-tags.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.executescript(
            """
            CREATE TABLE tags (tag_id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
            CREATE TABLE file_tags (file_id INTEGER NOT NULL, tag_id INTEGER NOT NULL);
            """
        )
    finally:
        raw.close()

    recovered = open_connection(db)
    try:
        assert recovered.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert recovered.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        recovered.close()


def test_v0_validation_holds_the_cross_process_writer_lock(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "v0-validation-lock.sqlite"
    raw = sqlite3.connect(db)
    raw.execute(
        "CREATE TABLE roots(root_id INTEGER PRIMARY KEY, path TEXT UNIQUE)"
    )
    raw.commit()
    raw.close()

    original = db_module._v0_recovery_sql
    observed: list[bool] = []

    def checked(conn: sqlite3.Connection) -> str:
        observed.append(conn.in_transaction)
        contender = sqlite3.connect(db)
        contender.execute("PRAGMA busy_timeout=0")
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                contender.execute("BEGIN IMMEDIATE")
        finally:
            contender.rollback()
            contender.close()
        return original(conn)

    monkeypatch.setattr(db_module, "_v0_recovery_sql", checked)
    conn = open_connection(db)
    conn.close()

    assert observed == [True]


def test_v0_validation_preserves_data_committed_during_initialization(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "v0-racing-data.sqlite"
    raw = sqlite3.connect(db)
    raw.execute(
        "CREATE TABLE roots(root_id INTEGER PRIMARY KEY, path TEXT UNIQUE)"
    )
    raw.commit()
    raw.close()

    entered = threading.Event()
    release = threading.Event()

    def paused_trigram(_conn: sqlite3.Connection) -> bool:
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(db_module, "trigram_supported", paused_trigram)
    errors: list[BaseException] = []

    def initialize() -> None:
        try:
            conn = open_connection(db)
            conn.close()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=initialize)
    thread.start()
    assert entered.wait(2)
    contender = sqlite3.connect(db)
    try:
        contender.execute("INSERT INTO roots(path) VALUES('/keep')")
        contender.commit()
    finally:
        contender.close()
        release.set()
    thread.join(5)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], sqlite3.DatabaseError)
    untouched = sqlite3.connect(db)
    try:
        assert untouched.execute("SELECT path FROM roots").fetchone() == ("/keep",)
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        untouched.close()


def test_stale_v0_initializer_preserves_concurrent_upgrade_and_registration(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "v0-racing-upgrade.sqlite"
    raw = sqlite3.connect(db)
    raw.execute(
        "CREATE TABLE roots(root_id INTEGER PRIMARY KEY, path TEXT UNIQUE)"
    )
    raw.commit()
    raw.close()

    entered = threading.Event()
    release = threading.Event()

    def paused_trigram(_conn: sqlite3.Connection) -> bool:
        entered.set()
        assert release.wait(5)
        return False

    monkeypatch.setattr(db_module, "trigram_supported", paused_trigram)
    errors: list[BaseException] = []

    def initialize() -> None:
        try:
            conn = open_connection(db)
            conn.close()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=initialize)
    thread.start()
    assert entered.wait(2)
    winner = sqlite3.connect(db)
    try:
        winner.executescript(
            "BEGIN IMMEDIATE;\n"
            f"{db_module._V0_RECOVERY_SQL}\n"
            f"{db_module._SCHEMA_TEMPLATE.format(tokenizer='unicode61')}\n"
            "INSERT INTO meta(key, value) VALUES('tokenizer', 'unicode61');\n"
            f"PRAGMA user_version = {SCHEMA_VERSION};\n"
            "INSERT INTO roots(path, last_indexed_at) VALUES('/winner', 1.0);\n"
            "COMMIT;\n"
        )
    finally:
        winner.close()
        release.set()
    thread.join(5)

    assert not thread.is_alive()
    assert errors == []
    preserved = sqlite3.connect(db)
    try:
        assert preserved.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert preserved.execute("SELECT path FROM roots").fetchone() == ("/winner",)
    finally:
        preserved.close()


def test_v0_recovery_preserves_unknown_user_objects(tmp_path) -> None:
    db = tmp_path / "unknown-v0.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.execute("CREATE TABLE user_notes(value TEXT)")
        raw.execute("INSERT INTO user_notes(value) VALUES('keep me')")
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(sqlite3.DatabaseError, match="未知のオブジェクト"):
        open_connection(db)

    untouched = sqlite3.connect(db)
    try:
        assert untouched.execute("SELECT value FROM user_notes").fetchone() == ("keep me",)
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        untouched.close()


def test_v0_recovery_does_not_delete_known_table_data(tmp_path) -> None:
    db = tmp_path / "nonempty-v0.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.execute("CREATE TABLE roots(root_id INTEGER PRIMARY KEY, path TEXT)")
        raw.execute("INSERT INTO roots(path) VALUES('keep me')")
        raw.commit()
    finally:
        raw.close()

    with pytest.raises(sqlite3.DatabaseError, match="データがある"):
        open_connection(db)

    untouched = sqlite3.connect(db)
    try:
        assert untouched.execute("SELECT path FROM roots").fetchone() == ("keep me",)
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == 0
    finally:
        untouched.close()


def test_newer_schema_is_rejected_without_mutation(tmp_path) -> None:
    db = tmp_path / "future.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.execute("CREATE TABLE future_marker(value TEXT)")
        raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        raw.commit()
        journal_mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        raw.close()

    with pytest.raises(
        db_module.UnsupportedSchemaVersionError,
        match=rf"database={SCHEMA_VERSION + 1}, supported={SCHEMA_VERSION}",
    ):
        open_connection(db)

    untouched = sqlite3.connect(db)
    try:
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION + 1
        assert untouched.execute("PRAGMA journal_mode").fetchone()[0] == journal_mode
        assert untouched.execute(
            "SELECT name FROM sqlite_master WHERE name='future_marker'"
        ).fetchone() == ("future_marker",)
    finally:
        untouched.close()


def test_negative_schema_version_is_rejected_without_mutation(tmp_path) -> None:
    db = tmp_path / "negative-version.sqlite"
    raw = sqlite3.connect(db)
    try:
        raw.execute("CREATE TABLE marker(value TEXT)")
        raw.execute("INSERT INTO marker(value) VALUES('keep')")
        raw.execute("PRAGMA user_version = -1")
        raw.commit()
        journal_mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    finally:
        raw.close()

    with pytest.raises(
        db_module.UnsupportedSchemaVersionError,
        match=rf"database=-1, supported={SCHEMA_VERSION}",
    ):
        open_connection(db)

    untouched = sqlite3.connect(db)
    try:
        assert untouched.execute("PRAGMA user_version").fetchone()[0] == -1
        assert untouched.execute("PRAGMA journal_mode").fetchone()[0] == journal_mode
        assert untouched.execute("SELECT value FROM marker").fetchone() == ("keep",)
    finally:
        untouched.close()


def test_v4_schema_gains_content_policy_without_rewriting_contents(tmp_path) -> None:
    db = tmp_path / "v4.sqlite"
    conn = open_connection(db)
    conn.execute("INSERT INTO roots(root_id, path) VALUES(1, '/data')")
    conn.execute(
        """
        INSERT INTO files(
          file_id, root_id, path, name_lower, ext, size, mtime, is_dir,
          generation, content_status, content_mtime
        ) VALUES(1, 1, '/data/schema.sql', 'schema.sql', 'sql', 12, 10.0, 0, 1, 'SKIPPED', 10.0)
        """
    )
    conn.execute("INSERT INTO contents(file_id, text) VALUES(1, 'stale text')")
    conn.commit()
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.executescript(
        """
        BEGIN IMMEDIATE;
        CREATE TABLE roots_v4 (
          root_id INTEGER PRIMARY KEY,
          path TEXT NOT NULL UNIQUE,
          last_indexed_at REAL,
          file_count INTEGER NOT NULL DEFAULT 0,
          scan_generation INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO roots_v4(root_id, path, last_indexed_at, file_count, scan_generation)
        SELECT root_id, path, last_indexed_at, file_count, scan_generation FROM roots;
        DROP TABLE roots;
        ALTER TABLE roots_v4 RENAME TO roots;
        CREATE INDEX idx_files_root_generation ON files(root_id, generation);
        PRAGMA user_version = 4;
        COMMIT;
        """
    )
    conn.close()

    migrated = open_connection(db)
    try:
        row = migrated.execute(
            "SELECT content_status, content_mtime FROM files WHERE file_id=1"
        ).fetchone()
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert "content_policy" in _columns(migrated, "roots")
        # Legacy SKIPPED is ambiguous (unsupported vs. old timeout), so v8
        # schedules one compatibility retry without discarding stored text.
        assert tuple(row) == ("SKIPPED", None)
        assert migrated.execute("SELECT COUNT(*) FROM contents").fetchone()[0] == 1
        index_names = {
            row[0]
            for row in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            ).fetchall()
        }
        assert "idx_files_root_generation" in index_names
    finally:
        migrated.close()


def test_v6_schema_gains_content_complete_defaulting_to_complete(tmp_path) -> None:
    """既存の公開済みルートは「内容索引も完了済み」として引き継ぐ。"""
    from nodivra.storage.db import _SCHEMA_TEMPLATE

    db = tmp_path / "v6.sqlite"
    v6_schema = (
        _SCHEMA_TEMPLATE.replace(
            "  scan_partial INTEGER NOT NULL DEFAULT 0,\n"
            "  content_complete INTEGER NOT NULL DEFAULT 1,\n"
            "  content_available INTEGER NOT NULL DEFAULT 0\n",
            "  scan_partial INTEGER NOT NULL DEFAULT 0\n",
        )
        # v10 の列と v12 の部分索引を落とし、移行チェーンを本当に通す。
        # 残したままだと ALTER も CREATE INDEX も no-op になり、
        # 実在の v6 DB が辿る経路を一切検証できない。
        .replace("  tags_initialized INTEGER NOT NULL DEFAULT 0,\n", "")
        .replace(
            "CREATE INDEX idx_files_tag_backfill\n"
            "  ON files(root_id, file_id) WHERE tags_initialized=0 AND is_dir=0;\n",
            "",
        )
        .format(tokenizer="unicode61")
    )
    conn = sqlite3.connect(db)
    conn.executescript(v6_schema)
    conn.execute("INSERT INTO meta(key, value) VALUES('tokenizer', 'unicode61')")
    conn.execute("INSERT INTO roots(path, last_indexed_at, file_count) VALUES('/data', 123.0, 7)")
    conn.execute(
        "INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir) "
        "VALUES(1, '/data/a.txt', 'a.txt', 'txt', 1, 1, 0)"
    )
    conn.execute("INSERT INTO contents(file_id, text) VALUES(1, 'kept text')")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()

    migrated = open_connection(db)
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert "content_complete" in _columns(migrated, "roots")
        row = migrated.execute(
            "SELECT last_indexed_at, content_complete FROM roots WHERE path='/data'"
        ).fetchone()
        assert row["last_indexed_at"] == 123.0
        assert row["content_complete"] == 1
        assert migrated.execute("SELECT text FROM contents WHERE file_id=1").fetchone()[0] == "kept text"
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        migrated.close()


def test_v7_migration_repairs_incomplete_statuses_and_retries_legacy_skips(
    tmp_path,
) -> None:
    db = tmp_path / "v7-content-completeness.sqlite"
    conn = open_connection(db)
    try:
        statuses = ("FAILED", "TRUNCATED", "SKIPPED", "OK")
        for root_id, status in enumerate(statuses, start=1):
            conn.execute(
                "INSERT INTO roots(root_id, path, last_indexed_at, content_complete) "
                "VALUES(?, ?, 1.0, 1)",
                (root_id, f"/{status.lower()}"),
            )
            conn.execute(
                "INSERT INTO files("
                "root_id, path, name_lower, ext, size, mtime, is_dir, "
                "content_status, content_mtime"
                ") VALUES(?, ?, ?, 'txt', 1, 10.0, 0, ?, 10.0)",
                (
                    root_id,
                    f"/{status.lower()}/a.txt",
                    "a.txt",
                    status,
                ),
            )
        conn.execute("DROP INDEX idx_files_content_searchable")
        conn.execute("DROP INDEX idx_files_content_incomplete")
        conn.execute(
            "CREATE INDEX idx_files_content_ok "
            "ON files(root_id) WHERE content_status='OK'"
        )
        conn.execute("PRAGMA user_version = 7")
        conn.commit()
    finally:
        conn.close()

    migrated = open_connection(db)
    try:
        completeness = {
            row["path"]: int(row["content_complete"])
            for row in migrated.execute(
                "SELECT path, content_complete FROM roots ORDER BY root_id"
            )
        }
        assert completeness == {
            "/failed": 0,
            "/truncated": 0,
            "/skipped": 0,
            "/ok": 1,
        }
        skipped = migrated.execute(
            "SELECT content_status, content_mtime FROM files "
            "WHERE content_status='SKIPPED'"
        ).fetchone()
        assert tuple(skipped) == ("SKIPPED", None)
        index_names = {
            row[0]
            for row in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "idx_files_content_ok" not in index_names
        assert "idx_files_content_searchable" in index_names
        assert "idx_files_content_incomplete" in index_names
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        migrated.close()


def test_v9_tag_migration_preserves_existing_manual_tag_state(tmp_path) -> None:
    db = tmp_path / "v9-tags.sqlite"
    v9_schema = (
        db_module._SCHEMA_TEMPLATE.replace(
            "  tags_initialized INTEGER NOT NULL DEFAULT 0,\n", ""
        )
        # v12 で追加した部分索引は tags_initialized を参照するため、v9 には存在しない。
        .replace(
            "CREATE INDEX idx_files_tag_backfill\n"
            "  ON files(root_id, file_id) WHERE tags_initialized=0 AND is_dir=0;\n",
            "",
        )
        .format(tokenizer="unicode61")
    )
    conn = sqlite3.connect(db)
    try:
        conn.executescript(v9_schema)
        conn.execute("INSERT INTO meta(key, value) VALUES('tokenizer', 'unicode61')")
        conn.execute("INSERT INTO roots(root_id, path) VALUES(1, '/data')")
        conn.execute(
            "INSERT INTO files(file_id, root_id, path, name_lower, ext, size, mtime, is_dir) "
            "VALUES(1, 1, '/data/a.txt', 'a.txt', 'txt', 1, 1.0, 0)"
        )
        conn.execute("INSERT INTO tags(tag_id, name) VALUES(1, 'manual')")
        conn.execute("INSERT INTO file_tags(file_id, tag_id) VALUES(1, 1)")
        conn.execute("PRAGMA user_version = 9")
        conn.commit()
    finally:
        conn.close()

    migrated = open_connection(db)
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert migrated.execute(
            "SELECT tags_initialized FROM files WHERE file_id=1"
        ).fetchone()[0] == 1
        assert migrated.execute("SELECT name FROM tags").fetchone()[0] == "manual"
    finally:
        migrated.close()


def test_v10_migration_indexes_skipped_content_as_incomplete(tmp_path) -> None:
    db = tmp_path / "v10-incomplete.sqlite"
    conn = open_connection(db)
    try:
        conn.execute("DROP INDEX idx_files_content_incomplete")
        conn.execute(
            "CREATE INDEX idx_files_content_incomplete "
            "ON files(root_id) WHERE content_status IN ('FAILED', 'TRUNCATED')"
        )
        conn.execute("PRAGMA user_version = 10")
        conn.commit()
    finally:
        conn.close()

    migrated = open_connection(db)
    try:
        sql = migrated.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='idx_files_content_incomplete'"
        ).fetchone()[0]
        assert "SKIPPED" in sql
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        migrated.close()


def test_v1_database_migrates_without_losing_content(tmp_path) -> None:
    db = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES('tokenizer', 'unicode61')")
    conn.execute("INSERT INTO roots(root_id, path) VALUES(1, '/parent')")
    conn.execute("INSERT INTO roots(root_id, path) VALUES(2, '/parent/child')")
    conn.execute(
        "INSERT INTO files "
        "(file_id, root_id, path, name, name_lower, ext, parent, size, mtime, generation) "
        "VALUES(1, 1, '/parent/child/a.txt', 'a.txt', 'a.txt', 'txt', '/parent/child', 1, 1, 1)"
    )
    conn.execute(
        "INSERT INTO files "
        "(file_id, root_id, path, name, name_lower, ext, parent, size, mtime, generation) "
        "VALUES(2, 1, '/parent/ＲＥＰＯＲＴ.txt', 'ＲＥＰＯＲＴ.txt', 'ｒｅｐｏｒｔ.txt', 'txt', "
        "'/parent', 1, 1, 1)"
    )
    conn.execute("INSERT INTO contents(file_id, text) VALUES(1, 'kept text')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()

    migrated = open_connection(db)
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert migrated.execute("SELECT text FROM contents WHERE file_id=1").fetchone()[0] == "kept text"
        cols = _columns(migrated, "files")
        assert "is_dir" in cols
        assert "generation" in cols
        assert "scan_generation" in _columns(migrated, "roots")
        assert "name" not in cols
        assert "parent" not in cols
        # name_lower は NFKC + casefold で再計算される（全角→半角）
        row = migrated.execute("SELECT name_lower FROM files WHERE file_id=2").fetchone()
        assert row[0] == "report.txt"
        # v1→v2 の一意制約変更も引き継がれる（別ルートなら同一パスを登録できる）
        migrated.execute(
            "INSERT INTO files "
            "(root_id, path, name_lower, ext, size, mtime, generation) "
            "VALUES(2, '/parent/child/a.txt', 'a.txt', 'txt', 1, 1, 0)"
        )
        assert migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 3
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        migrated.close()


def test_v11_migration_adds_the_tag_backfill_keyset_index(tmp_path) -> None:
    """v11 の既存DBでも、未タグ補完がキーセット索引を使えるようになる。"""
    db = tmp_path / "v11-tags.sqlite"
    conn = open_connection(db)
    try:
        conn.execute("DROP INDEX idx_files_tag_backfill")
        conn.execute("PRAGMA user_version = 11")
        conn.commit()
    finally:
        conn.close()

    migrated = open_connection(db)
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        plan = " ".join(
            str(row[3])
            for row in migrated.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT f.file_id, f.ext FROM files f "
                "WHERE f.root_id=? AND f.is_dir=0 AND f.tags_initialized=0 AND f.file_id>? "
                "ORDER BY f.file_id LIMIT ?",
                (1, 0, 10),
            )
        )
        assert "idx_files_tag_backfill" in plan
        assert "TEMP B-TREE" not in plan.upper()
    finally:
        migrated.close()


def test_v13_migration_adds_content_error_column(tmp_path) -> None:
    db = tmp_path / "v13-content-error.sqlite"
    conn = open_connection(db)
    try:
        conn.execute("ALTER TABLE files DROP COLUMN content_error")
        conn.execute("PRAGMA user_version = 13")
        conn.commit()
    finally:
        conn.close()

    migrated = open_connection(db)
    try:
        assert migrated.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert "content_error" in _columns(migrated, "files")
        assert migrated.execute("SELECT content_error FROM files").fetchall() == []
    finally:
        migrated.close()

    backup = db.with_name(f"{db.name}.v13.bak")
    snapshot = sqlite3.connect(backup)
    try:
        assert snapshot.execute("PRAGMA user_version").fetchone()[0] == 13
        assert "content_error" not in _columns(snapshot, "files")
        assert snapshot.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        snapshot.close()


def test_v13_migration_preserves_source_when_backup_fails(tmp_path, monkeypatch) -> None:
    db = tmp_path / "v13-backup-failure.sqlite"
    conn = open_connection(db)
    try:
        conn.execute("ALTER TABLE files DROP COLUMN content_error")
        conn.execute("PRAGMA user_version = 13")
        conn.commit()
    finally:
        conn.close()

    def fail_backup(_conn):
        raise SchemaMigrationBackupError("simulated full disk")

    monkeypatch.setattr(db_module, "_create_v13_backup", fail_backup)
    with pytest.raises(SchemaMigrationBackupError, match="full disk"):
        open_connection(db)

    unchanged = sqlite3.connect(db)
    try:
        assert unchanged.execute("PRAGMA user_version").fetchone()[0] == 13
        assert "content_error" not in _columns(unchanged, "files")
    finally:
        unchanged.close()


def test_v13_to_v14_migration_skips_when_a_concurrent_process_already_migrated_further(
    tmp_path,
) -> None:
    """レビュー指摘の再現（P1）: `BEGIN IMMEDIATE`取得を待つ間に、別プロセスが
    既にv14以降まで移行を終えているケース。取得できた時点の実際のversionを
    再チェックしないと、`_create_v13_backup`のv13前提の検証に失敗して
    `SchemaMigrationBackupError`のまま起動が失敗する（このエラーは
    `_ensure_schema_locked`の`except sqlite3.OperationalError`では捕まらない）。"""
    db = tmp_path / "race-v13.sqlite"
    conn = open_connection(db)  # SCHEMA_VERSION（16）で新規作成
    conn.close()

    stale_conn = sqlite3.connect(db)
    try:
        # このプロセスが version を13と読んだ直後に、別プロセスが最後まで
        # 移行を終えた、という想定（実際のDBは既にSCHEMA_VERSION）。
        db_module._migrate_v13_to_v14(stale_conn)
        assert stale_conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        stale_conn.close()


def test_v14_to_v15_migration_skips_when_a_concurrent_process_already_migrated_further(
    tmp_path,
) -> None:
    """P1修正の対称ケース: v14->v15でも同じ追い越しを再チェックする。"""
    db = tmp_path / "race-v14.sqlite"
    conn = open_connection(db)
    conn.close()

    stale_conn = sqlite3.connect(db)
    try:
        db_module._migrate_v14_to_v15(stale_conn)
        assert stale_conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        stale_conn.close()


def test_v15_to_v16_migration_skips_when_a_concurrent_process_already_migrated_further(
    tmp_path,
) -> None:
    """P1修正の対称ケース: v15->v16でも同じ追い越しを再チェックする。"""
    db = tmp_path / "race-v15.sqlite"
    conn = open_connection(db)
    conn.close()

    stale_conn = sqlite3.connect(db)
    try:
        db_module._migrate_v15_to_v16(stale_conn)
        assert stale_conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    finally:
        stale_conn.close()


def _schema_dump(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(row)
        for row in conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
    ]


def _write_v1_database(db) -> None:
    conn = sqlite3.connect(db)
    conn.executescript(_V1_SCHEMA)
    conn.execute("INSERT INTO meta(key, value) VALUES('tokenizer', 'unicode61')")
    conn.execute("INSERT INTO roots(root_id, path) VALUES(1, '/parent')")
    conn.executemany(
        "INSERT INTO files "
        "(file_id, root_id, path, name, name_lower, ext, parent, size, mtime, generation) "
        "VALUES(?, 1, ?, 'a.txt', 'a.txt', 'txt', '/parent', 1, 1, 1)",
        [(number, f"/parent/{number}/a.txt") for number in range(1, 51)],
    )
    conn.execute("INSERT INTO contents(file_id, text) VALUES(1, 'kept text')")
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("version", range(1, SCHEMA_VERSION))
def test_migration_step_does_nothing_when_another_process_already_went_further(
    tmp_path, version
) -> None:
    db = tmp_path / "ahead.sqlite"
    conn = open_connection(db)
    try:
        before = _schema_dump(conn)

        getattr(db_module, f"_migrate_v{version}_to_v{version + 1}")(conn)

        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert _schema_dump(conn) == before
        assert not conn.in_transaction
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


@pytest.mark.parametrize("winner_is_midway", [True, False], ids=["midway", "together"])
def test_two_processes_can_migrate_the_same_v1_database_at_once(
    tmp_path, monkeypatch, winner_is_midway
) -> None:
    """両方が v1 と読んだ後に移行を始める。別プロセス同士なので、プロセス内のロックは効かない。

    midway: 先行側が v5 まで進めたところへ、v1 と読んだ後発側が割り込む。
    """
    db = tmp_path / "race-v1.sqlite"
    _write_v1_database(db)
    monkeypatch.setattr(db_module, "_SCHEMA_LOCK", contextlib.nullcontext())
    both_read_v1 = threading.Barrier(2, timeout=10)
    winner_reached_v5 = threading.Event()
    loser_ended = threading.Event()
    migrate_v1, migrate_v5 = db_module._migrate_v1_to_v2, db_module._migrate_v5_to_v6

    def paused_v1(conn) -> None:
        both_read_v1.wait()
        if winner_is_midway and threading.current_thread().name == "loser":
            assert winner_reached_v5.wait(10)
        migrate_v1(conn)

    def paused_v5(conn) -> None:
        if winner_is_midway and threading.current_thread().name == "winner":
            winner_reached_v5.set()
            assert loser_ended.wait(10)
        migrate_v5(conn)

    monkeypatch.setattr(db_module, "_migrate_v1_to_v2", paused_v1)
    monkeypatch.setattr(db_module, "_migrate_v5_to_v6", paused_v5)
    results: dict[str, object] = {}

    def open_database() -> None:
        name = threading.current_thread().name
        try:
            conn = open_connection(db)
            results[name] = conn.execute("PRAGMA user_version").fetchone()[0]
            conn.close()
        except Exception as exc:  # noqa: BLE001
            results[name] = exc
        if name == "loser":
            loser_ended.set()

    threads = [threading.Thread(target=open_database, name=name) for name in ("winner", "loser")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert results == {"winner": SCHEMA_VERSION, "loser": SCHEMA_VERSION}
    fresh = open_connection(tmp_path / "fresh.sqlite")
    migrated = open_connection(db)
    try:
        assert migrated.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 50
        assert migrated.execute("SELECT text FROM contents WHERE file_id=1").fetchone()[0] == "kept text"
        assert migrated.execute("PRAGMA foreign_key_check").fetchall() == []
        assert _columns(migrated, "files") == _columns(fresh, "files")
        assert _columns(migrated, "roots") == _columns(fresh, "roots")
    finally:
        fresh.close()
        migrated.close()
