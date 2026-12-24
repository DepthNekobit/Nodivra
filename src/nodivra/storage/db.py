"""SQLite ストレージ。

設計方針:
- DB はユーザーデータディレクトリに 1 ファイル（全ルート共通）
- スキーマ初期化は user_version を見て初回のみ実行（毎回 executescript しない）
- 内容全文検索は FTS5 external-content + トリガー同期
  （contents が正、content_fts は索引のみ保持。削除・更新はトリガーが面倒を見る）
- トークナイザは trigram（3 文字以上の部分一致・日本語対応）。
  非対応環境では unicode61 で作成し、検索側が LIKE にフォールバックする
- files.name_lower は NFKC + casefold 済み（core.textnorm.normalize_text と同一規則）。
  検索側も同じ正規化を適用することで全角/半角・大文字/小文字を同一視する
- v16 時点: 走査結果はルートごとの使い捨てディスク上 SQLite スナップショット
  （本体 DB とは別ファイル）へ書き、反映時にそのスナップショットを本体接続へ ATTACH し、
  TEMP VIEW 経由で直接参照しながら INSERT / UPDATE / DELETE の集合演算だけで files へ
  適用する（詳細は services/indexer.py の Indexer._refresh_snapshot 冒頭を参照）。
  ディレクトリも 1 行として格納する（is_dir 列）
- files.generation・roots.scan_generation は v4 時点の設計の名残で、現在は
  services/・search/・ui/ のどこからも参照していない（2026-09-27 に grep で確認）。
  削除するには files の再構築移行（3M 行規模で数分単位）を要し、効果は無視できるため
  当面は削除しない。
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from pathlib import Path

from nodivra.core.textnorm import normalize_text

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 16

# 起動直後は複数スレッドが同時に接続する。プロセス内での初期化/移行を
# 直列化し、同じ移行を 2 スレッドが走らせて競合するのを防ぐ。
_SCHEMA_LOCK = threading.Lock()


class UnsupportedSchemaVersionError(sqlite3.DatabaseError):
    """The database has a version this application cannot safely handle."""


class SchemaMigrationBackupError(sqlite3.DatabaseError):
    """A pre-migration backup could not be created and verified."""


_SCHEMA_TEMPLATE = """
CREATE TABLE roots (
  root_id INTEGER PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  last_indexed_at REAL,
  file_count INTEGER NOT NULL DEFAULT 0,
  scan_generation INTEGER NOT NULL DEFAULT 0,
  content_policy TEXT,
  scan_partial INTEGER NOT NULL DEFAULT 0,
  content_complete INTEGER NOT NULL DEFAULT 1,
  content_available INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE files (
  file_id INTEGER PRIMARY KEY,
  root_id INTEGER NOT NULL REFERENCES roots(root_id) ON DELETE CASCADE,
  path TEXT NOT NULL,
  name_lower TEXT NOT NULL,
  ext TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime REAL NOT NULL,
  is_dir INTEGER NOT NULL DEFAULT 0,
  generation INTEGER NOT NULL DEFAULT 0,
  content_status TEXT,
  content_mtime REAL,
  content_error TEXT,
  content_retry_at REAL,
  content_failure_count INTEGER NOT NULL DEFAULT 0,
  content_hash TEXT,
  tags_initialized INTEGER NOT NULL DEFAULT 0,
  UNIQUE(root_id, path)
);

CREATE INDEX idx_files_root_name_lower ON files(root_id, name_lower);
CREATE INDEX idx_files_root_ext ON files(root_id, ext);
CREATE INDEX idx_files_content_searchable
  ON files(root_id) WHERE content_status IN ('OK', 'TRUNCATED');
CREATE INDEX idx_files_content_incomplete
  ON files(root_id) WHERE content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED');
CREATE INDEX idx_files_tag_backfill
  ON files(root_id, file_id) WHERE tags_initialized=0 AND is_dir=0;
CREATE INDEX idx_files_root_dir_name ON files(root_id, is_dir, name_lower);

CREATE TABLE contents (
  file_id INTEGER PRIMARY KEY REFERENCES files(file_id) ON DELETE CASCADE,
  text TEXT NOT NULL
);

CREATE VIRTUAL TABLE content_fts USING fts5(
  text,
  content='contents',
  content_rowid='file_id',
  tokenize='{tokenizer}'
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

CREATE TABLE tags (
  tag_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL COLLATE NOCASE UNIQUE
);

CREATE TABLE file_tags (
  file_id INTEGER NOT NULL REFERENCES files(file_id) ON DELETE CASCADE,
  tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
  PRIMARY KEY(file_id, tag_id)
) WITHOUT ROWID;
CREATE INDEX idx_file_tags_tag ON file_tags(tag_id, file_id);
"""

_V0_KNOWN_OBJECTS = frozenset(
    {
        ("table", "roots"),
        ("table", "files"),
        ("table", "contents"),
        ("table", "content_fts"),
        ("table", "content_fts_data"),
        ("table", "content_fts_idx"),
        ("table", "content_fts_docsize"),
        ("table", "content_fts_config"),
        ("table", "meta"),
        ("table", "tags"),
        ("table", "file_tags"),
        ("index", "idx_files_root_name_lower"),
        ("index", "idx_files_root_ext"),
        ("index", "idx_files_content_ok"),
        ("index", "idx_files_content_searchable"),
        ("index", "idx_files_content_incomplete"),
        ("index", "idx_files_root"),
        ("index", "idx_files_name_lower"),
        ("index", "idx_files_ext"),
        ("index", "idx_files_root_gen"),
        ("index", "idx_files_root_generation"),
        ("index", "idx_file_tags_tag"),
        ("index", "idx_files_tag_backfill"),
        ("index", "idx_files_root_dir_name"),
        ("trigger", "contents_ai"),
        ("trigger", "contents_ad"),
        ("trigger", "contents_au"),
    }
)
_V0_DATA_TABLES = ("roots", "files", "contents", "meta", "tags", "file_tags")
_V0_RECOVERY_SQL = """
DROP TRIGGER IF EXISTS contents_ai;
DROP TRIGGER IF EXISTS contents_ad;
DROP TRIGGER IF EXISTS contents_au;
DROP TABLE IF EXISTS content_fts;
DROP TABLE IF EXISTS content_fts_data;
DROP TABLE IF EXISTS content_fts_idx;
DROP TABLE IF EXISTS content_fts_docsize;
DROP TABLE IF EXISTS content_fts_config;
DROP TABLE IF EXISTS contents;
DROP TABLE IF EXISTS file_tags;
DROP TABLE IF EXISTS tags;
DROP TABLE IF EXISTS files;
DROP TABLE IF EXISTS roots;
DROP TABLE IF EXISTS meta;
"""


def open_connection(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        # Unknown schemas are rejected before persistent PRAGMAs such as
        # journal_mode, so an older application cannot alter a newer database.
        _ensure_schema(conn)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA cache_size=-32768")
        conn.execute("PRAGMA mmap_size=268435456")
    except Exception:
        conn.close()
        raise
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    _reject_unsupported_schema(version)
    if version == SCHEMA_VERSION:
        return
    # プロセス内での初期化/移行を直列化する。ロック取得後にもう一度読むことで、
    # 先行スレッドが移行を終えていれば何もせず抜ける。
    with _SCHEMA_LOCK:
        _ensure_schema_locked(conn)


def _ensure_schema_locked(conn: sqlite3.Connection) -> None:
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    _reject_unsupported_schema(version)
    if version == SCHEMA_VERSION:
        return
    try:
        if version == 0:
            version = _initialize_v0_schema(conn)
            if version == SCHEMA_VERSION:
                return
        if version == 1:
            _migrate_v1_to_v2(conn)
            version = 2
        if version == 2:
            _migrate_v2_to_v3(conn)
            version = 3
        if version == 3:
            _migrate_v3_to_v4(conn)
            version = 4
        if version == 4:
            _migrate_v4_to_v5(conn)
            version = 5
        if version == 5:
            _migrate_v5_to_v6(conn)
            version = 6
        if version == 6:
            _migrate_v6_to_v7(conn)
            version = 7
        if version == 7:
            _migrate_v7_to_v8(conn)
            version = 8
        if version == 8:
            _migrate_v8_to_v9(conn)
            version = 9
        if version == 9:
            _migrate_v9_to_v10(conn)
            version = 10
        if version == 10:
            _migrate_v10_to_v11(conn)
            version = 11
        if version == 11:
            _migrate_v11_to_v12(conn)
            version = 12
        if version == 12:
            _migrate_v12_to_v13(conn)
            version = 13
        if version == 13:
            _migrate_v13_to_v14(conn)
            version = 14
        if version == 14:
            _migrate_v14_to_v15(conn)
            version = 15
        if version == 15:
            _migrate_v15_to_v16(conn)
            version = 16
    except sqlite3.OperationalError:
        # 起動直後は複数スレッドが同時に接続することがある。
        # 競合相手が先に初期化/移行を終えていたら成功として扱う。
        conn.rollback()
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        _reject_unsupported_schema(current)
        if current < SCHEMA_VERSION:
            raise


def _reject_unsupported_schema(version: int) -> None:
    if version < 0 or version > SCHEMA_VERSION:
        raise UnsupportedSchemaVersionError(
            "インデックスDBのスキーマversionをこのアプリでは扱えません "
            f"(database={version}, supported={SCHEMA_VERSION})"
        )


def _initialize_v0_schema(conn: sqlite3.Connection) -> int:
    """Create/recover v0 while holding one write transaction throughout."""
    # Capability probing touches only this connection's TEMP schema.  It may
    # race with another initializer, so persistent version/data are re-read
    # only after BEGIN IMMEDIATE acquires the cross-process writer lock.
    tokenizer = "trigram" if trigram_supported(conn) else "unicode61"
    conn.execute("BEGIN IMMEDIATE")
    try:
        version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        _reject_unsupported_schema(version)
        if version != 0:
            conn.rollback()
            return version

        recovery_sql = _v0_recovery_sql(conn)
        _execute_script_in_transaction(conn, recovery_sql)
        _execute_script_in_transaction(
            conn,
            _SCHEMA_TEMPLATE.format(tokenizer=tokenizer),
        )
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('tokenizer', ?)",
            (tokenizer,),
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("DB schema created (tokenizer=%s)", tokenizer)
    return SCHEMA_VERSION


def _execute_script_in_transaction(conn: sqlite3.Connection, script: str) -> None:
    """Execute a trusted script without executescript's implicit pre-commit."""
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if not sqlite3.complete_statement(pending):
            continue
        statement = pending.strip()
        pending = ""
        if statement:
            conn.execute(statement)
    if pending.strip():
        raise sqlite3.OperationalError("incomplete schema SQL statement")


def _run_migration(conn: sqlite3.Connection, from_version: int, script: str) -> bool:
    """``from_version`` から次の版への移行を、1つの書き込みトランザクションで行う。

    ロックを待つ間に別プロセスが先へ進めていれば、何もせず False を返す
    （古い版を前提にした SQL を新しい表へ流さず、版も戻さない）。
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        if int(conn.execute("PRAGMA user_version").fetchone()[0]) != from_version:
            conn.rollback()
            return False
        _execute_script_in_transaction(conn, script)
        conn.execute(f"PRAGMA user_version = {from_version + 1}")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return True


def _v0_recovery_sql(conn: sqlite3.Connection) -> str:
    """Return atomic cleanup SQL for a safe, empty legacy partial v0 schema."""
    objects = {
        (str(row[0]), str(row[1]))
        for row in conn.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%'"
        )
    }
    if not objects:
        return ""

    unknown = sorted(objects - _V0_KNOWN_OBJECTS)
    if unknown:
        names = ", ".join(f"{kind}:{name}" for kind, name in unknown[:5])
        raise sqlite3.DatabaseError(
            "user_version=0 のDBに未知のオブジェクトがあるため自動復旧できません: "
            f"{names}"
        )

    table_names = {name for kind, name in objects if kind == "table"}
    for table in _V0_DATA_TABLES:
        if table not in table_names:
            continue
        if conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone() is not None:
            raise sqlite3.DatabaseError(
                "user_version=0 の部分DBにデータがあるため自動復旧できません: "
                f"{table}"
            )
    return _V0_RECOVERY_SQL


def _migrate_v1_to_v2(conn: sqlite3.Connection) -> None:
    """files.path の一意制約をルート単位へ変更する。"""
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        migrated = _run_migration(
            conn,
            1,
            """
            CREATE TABLE files_v2 (
              file_id INTEGER PRIMARY KEY,
              root_id INTEGER NOT NULL REFERENCES roots(root_id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              name TEXT NOT NULL,
              name_lower TEXT NOT NULL,
              ext TEXT NOT NULL,
              parent TEXT NOT NULL,
              size INTEGER NOT NULL,
              mtime REAL NOT NULL,
              generation INTEGER NOT NULL,
              content_status TEXT,
              content_mtime REAL,
              UNIQUE(root_id, path)
            );
            INSERT INTO files_v2
              (file_id, root_id, path, name, name_lower, ext, parent, size, mtime,
               generation, content_status, content_mtime)
            SELECT file_id, root_id, path, name, name_lower, ext, parent, size, mtime,
                   generation, content_status, content_mtime
            FROM files;
            DROP TABLE files;
            ALTER TABLE files_v2 RENAME TO files;
            CREATE INDEX idx_files_root ON files(root_id);
            CREATE INDEX idx_files_name_lower ON files(name_lower);
            CREATE INDEX idx_files_ext ON files(ext);
            CREATE INDEX idx_files_root_gen ON files(root_id, generation);
            """,
        )
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    if migrated:
        logger.info("DB schema migrated (v1 -> v2)")


def _migrate_v2_to_v3(conn: sqlite3.Connection) -> None:
    """世代列の廃止・is_dir 追加・name_lower の NFKC 化・部分インデックス追加。"""
    conn.create_function("nfkc_fold", 1, normalize_text, deterministic=True)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        migrated = _run_migration(
            conn,
            2,
            """
            CREATE TABLE files_v3 (
              file_id INTEGER PRIMARY KEY,
              root_id INTEGER NOT NULL REFERENCES roots(root_id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              name TEXT NOT NULL,
              name_lower TEXT NOT NULL,
              ext TEXT NOT NULL,
              parent TEXT NOT NULL,
              size INTEGER NOT NULL,
              mtime REAL NOT NULL,
              is_dir INTEGER NOT NULL DEFAULT 0,
              content_status TEXT,
              content_mtime REAL,
              UNIQUE(root_id, path)
            );
            INSERT INTO files_v3
              (file_id, root_id, path, name, name_lower, ext, parent, size, mtime,
               is_dir, content_status, content_mtime)
            SELECT file_id, root_id, path, name, nfkc_fold(name), ext, parent, size, mtime,
                   0, content_status, content_mtime
            FROM files;
            DROP TABLE files;
            ALTER TABLE files_v3 RENAME TO files;
            CREATE INDEX idx_files_root ON files(root_id);
            CREATE INDEX idx_files_name_lower ON files(name_lower);
            CREATE INDEX idx_files_ext ON files(ext);
            CREATE INDEX idx_files_content_ok ON files(root_id) WHERE content_status='OK';
            CREATE TABLE roots_v3 (
              root_id INTEGER PRIMARY KEY,
              path TEXT NOT NULL UNIQUE,
              last_indexed_at REAL,
              file_count INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO roots_v3 (root_id, path, last_indexed_at, file_count)
            SELECT root_id, path, last_indexed_at, file_count FROM roots;
            DROP TABLE roots;
            ALTER TABLE roots_v3 RENAME TO roots;
            """,
        )
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    if migrated:
        logger.info("DB schema migrated (v2 -> v3)")


def _migrate_v3_to_v4(conn: sqlite3.Connection) -> None:
    """Remove duplicated path components and add generation-based scan tracking."""
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        migrated = _run_migration(
            conn,
            3,
            """
            CREATE TABLE files_v4 (
              file_id INTEGER PRIMARY KEY,
              root_id INTEGER NOT NULL REFERENCES roots(root_id) ON DELETE CASCADE,
              path TEXT NOT NULL,
              name_lower TEXT NOT NULL,
              ext TEXT NOT NULL,
              size INTEGER NOT NULL,
              mtime REAL NOT NULL,
              is_dir INTEGER NOT NULL DEFAULT 0,
              generation INTEGER NOT NULL DEFAULT 0,
              content_status TEXT,
              content_mtime REAL,
              UNIQUE(root_id, path)
            );
            INSERT INTO files_v4
              (file_id, root_id, path, name_lower, ext, size, mtime, is_dir,
               generation, content_status, content_mtime)
            SELECT file_id, root_id, path, name_lower, ext, size, mtime, is_dir,
                   0, content_status, content_mtime
            FROM files;
            DROP TABLE files;
            ALTER TABLE files_v4 RENAME TO files;
            CREATE INDEX idx_files_root_name_lower ON files(root_id, name_lower);
            CREATE INDEX idx_files_root_ext ON files(root_id, ext);
            CREATE INDEX idx_files_root_generation ON files(root_id, generation);
            CREATE INDEX idx_files_content_ok ON files(root_id) WHERE content_status='OK';
            ALTER TABLE roots ADD COLUMN scan_generation INTEGER NOT NULL DEFAULT 0;
            """,
        )
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    if migrated:
        logger.info("DB schema migrated (v3 -> v4)")


def _migrate_v4_to_v5(conn: sqlite3.Connection) -> None:
    """内容索引設定の変更をルート単位で追跡できるようにする。"""
    migrated = _run_migration(
        conn,
        4,
        """
        ALTER TABLE roots ADD COLUMN content_policy TEXT;
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v4 -> v5; content policy tracking added)")


def _migrate_v5_to_v6(conn: sqlite3.Connection) -> None:
    """走査を読み切れなかったルートを記録し、重複ルートの優劣判定へ反映する。"""
    migrated = _run_migration(
        conn,
        5,
        """
        ALTER TABLE roots ADD COLUMN scan_partial INTEGER NOT NULL DEFAULT 0;
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v5 -> v6; partial scan tracking added)")


def _migrate_v6_to_v7(conn: sqlite3.Connection) -> None:
    """内容索引の完全性を公開状態（last_indexed_at）から分離して記録する。"""
    migrated = _run_migration(
        conn,
        6,
        """
        ALTER TABLE roots ADD COLUMN content_complete INTEGER NOT NULL DEFAULT 1;
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v6 -> v7; content completeness tracking added)")


def _migrate_v7_to_v8(conn: sqlite3.Connection) -> None:
    """Backfill content completeness and add status-aware partial indexes."""
    _run_migration(
        conn,
        7,
        """
        DROP INDEX IF EXISTS idx_files_content_ok;
        CREATE INDEX IF NOT EXISTS idx_files_content_searchable
          ON files(root_id) WHERE content_status IN ('OK', 'TRUNCATED');
        CREATE INDEX IF NOT EXISTS idx_files_content_incomplete
          ON files(root_id) WHERE content_status IN ('FAILED', 'TRUNCATED');
        UPDATE roots
        SET content_complete=0
        WHERE EXISTS (
          SELECT 1 FROM files
          WHERE files.root_id=roots.root_id
            AND files.content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED')
        );
        UPDATE files
        SET content_mtime=NULL
        WHERE content_status='SKIPPED';
        """,
    )


def _migrate_v8_to_v9(conn: sqlite3.Connection) -> None:
    """タグと任意の内容ハッシュ照合を追加する。"""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(files)")}
    add_hash = "ALTER TABLE files ADD COLUMN content_hash TEXT;" if "content_hash" not in columns else ""
    migrated = _run_migration(
        conn,
        8,
        f"""
        {add_hash}
        CREATE TABLE IF NOT EXISTS tags (
          tag_id INTEGER PRIMARY KEY,
          name TEXT NOT NULL COLLATE NOCASE UNIQUE
        );
        CREATE TABLE IF NOT EXISTS file_tags (
          file_id INTEGER NOT NULL REFERENCES files(file_id) ON DELETE CASCADE,
          tag_id INTEGER NOT NULL REFERENCES tags(tag_id) ON DELETE CASCADE,
          PRIMARY KEY(file_id, tag_id)
        ) WITHOUT ROWID;
        CREATE INDEX IF NOT EXISTS idx_file_tags_tag ON file_tags(tag_id, file_id);
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v8 -> v9; tags and content hashes added)")


def _migrate_v9_to_v10(conn: sqlite3.Connection) -> None:
    """手動で外したタグを次回バックフィルで復活させないための状態を追加する。"""
    columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(files)")}
    add_column = (
        "ALTER TABLE files ADD COLUMN tags_initialized INTEGER NOT NULL DEFAULT 0;"
        if "tags_initialized" not in columns
        else ""
    )
    initialize_existing = (
        "UPDATE files SET tags_initialized=1;" if add_column else ""
    )
    migrated = _run_migration(
        conn,
        9,
        f"""
        {add_column}
        {initialize_existing}
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v9 -> v10; tag initialization state added)")


def _migrate_v10_to_v11(conn: sqlite3.Connection) -> None:
    """SKIPPED を内容索引の未完了状態として索引化する。"""
    migrated = _run_migration(
        conn,
        10,
        """
        DROP INDEX IF EXISTS idx_files_content_incomplete;
        CREATE INDEX idx_files_content_incomplete
          ON files(root_id) WHERE content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED');
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v10 -> v11; skipped content marked incomplete)")


def _migrate_v11_to_v12(conn: sqlite3.Connection) -> None:
    """未タグ補完のキーセット走査を索引化する（バッチ毎の全件再ソートを解消）。"""
    migrated = _run_migration(
        conn,
        11,
        """
        CREATE INDEX IF NOT EXISTS idx_files_tag_backfill
          ON files(root_id, file_id) WHERE tags_initialized=0 AND is_dir=0;
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v11 -> v12; tag backfill keyset index added)")


def _migrate_v12_to_v13(conn: sqlite3.Connection) -> None:
    """フォルダ名だけの名前検索を索引化する（W3、`is_dir` 込みの複合索引）。"""
    migrated = _run_migration(
        conn,
        12,
        """
        CREATE INDEX IF NOT EXISTS idx_files_root_dir_name
          ON files(root_id, is_dir, name_lower);
        """,
    )
    if migrated:
        logger.info("DB schema migrated (v12 -> v13; folder/file name-target index added)")


def _migrate_v13_to_v14(conn: sqlite3.Connection) -> None:
    """内容索引が未完了になった理由を保存する列を、安全な退避後に追加する。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # ``BEGIN IMMEDIATE`` を先に取得し、バックアップと ALTER の間で別プロ
        # セスが書き込めないようにする。取得した時点の実際の version を見て、
        # 別プロセスがこの待ち時間の間に v14 以降まで移行を終えていれば
        # 何もしない（`_create_v13_backup` の検証は v13 の状態でしか通らない
        # ため、ここで再チェックしないと後発プロセスが必ず失敗する）。
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current != 13:
            conn.rollback()
            return
        _create_v13_backup(conn)
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(files)")}
        if "content_error" not in columns:
            conn.execute("ALTER TABLE files ADD COLUMN content_error TEXT")
        conn.execute("PRAGMA user_version = 14")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("DB schema migrated (v13 -> v14; content error diagnostics added)")


def _migrate_v14_to_v15(conn: sqlite3.Connection) -> None:
    """内容索引が意図的に無効なルートを検索可能状態から分離する。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 別プロセスが並行して先に v15 以降まで進めていれば何もしない
        # （`_migrate_v13_to_v14` と同じ、待ち時間中の追い越し対策）。
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current != 14:
            conn.rollback()
            return
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(roots)")}
        if "content_available" not in columns:
            # 旧DBの設定意図は復元できない。空結果を返すより、次回の明示的な
            # 内容索引更新まで検索欄を無効化する安全側の初期値を選ぶ。
            conn.execute(
                "ALTER TABLE roots ADD COLUMN content_available INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("PRAGMA user_version = 15")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("DB schema migrated (v14 -> v15; content availability added)")


def _migrate_v15_to_v16(conn: sqlite3.Connection) -> None:
    """一過性のFAILEDを短時間に何度も再実行しないための再試行状態を追加する。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 別プロセスが並行して先に v16 まで進めていれば何もしない。
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if current != 15:
            conn.rollback()
            return
        columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(files)")}
        if "content_retry_at" not in columns:
            conn.execute("ALTER TABLE files ADD COLUMN content_retry_at REAL")
        if "content_failure_count" not in columns:
            conn.execute(
                "ALTER TABLE files ADD COLUMN content_failure_count INTEGER NOT NULL DEFAULT 0"
            )
        conn.execute("PRAGMA user_version = 16")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    logger.info("DB schema migrated (v15 -> v16; content retry backoff added)")


def _create_v13_backup(conn: sqlite3.Connection) -> Path:
    """Create and validate an atomic v13 snapshot before the v14 migration.

    SQLite's online-backup API includes committed WAL contents.  The temporary
    file is only promoted after integrity and version checks succeed, so a disk
    full/corrupt backup never becomes the recovery point.
    """
    row = conn.execute("PRAGMA database_list").fetchone()
    source_name = str(row[2]) if row is not None else ""
    if not source_name:
        raise SchemaMigrationBackupError(
            "schema v14への移行にはファイルDBの退避先が必要です"
        )

    source = Path(source_name)
    backup = source.with_name(f"{source.name}.v13.bak")
    temporary = backup.with_name(f"{backup.name}.tmp")
    with contextlib.suppress(FileNotFoundError):
        temporary.unlink()

    source_conn: sqlite3.Connection | None = None
    backup_conn: sqlite3.Connection | None = None
    try:
        # A separate read connection can safely snapshot while this connection
        # owns the RESERVED writer lock.  It sees the last committed v13 state.
        source_conn = sqlite3.connect(source)
        backup_conn = sqlite3.connect(temporary)
        try:
            source_conn.backup(backup_conn)
            backup_conn.commit()
            version = int(backup_conn.execute("PRAGMA user_version").fetchone()[0])
            integrity = str(backup_conn.execute("PRAGMA quick_check").fetchone()[0])
            if version != 13 or integrity.lower() != "ok":
                raise SchemaMigrationBackupError(
                    "schema v14への移行前バックアップを検証できませんでした"
                )
        finally:
            if backup_conn is not None:
                backup_conn.close()
            if source_conn is not None:
                source_conn.close()
        temporary.replace(backup)
    except SchemaMigrationBackupError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise SchemaMigrationBackupError(
            "schema v14への移行前バックアップを作成できませんでした"
        ) from exc
    finally:
        with contextlib.suppress(FileNotFoundError):
            temporary.unlink()

    return backup


def trigram_supported(conn: sqlite3.Connection) -> bool:
    try:
        conn.execute("CREATE VIRTUAL TABLE temp.__trigram_check USING fts5(x, tokenize='trigram')")
        conn.execute("DROP TABLE temp.__trigram_check")
        return True
    except sqlite3.OperationalError:
        return False


def db_tokenizer(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key='tokenizer'").fetchone()
    return str(row["value"]) if row else "unicode61"
