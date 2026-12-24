"""インデックス検索 — DB に対する即時検索。

判定はすべて SQL（LIKE / FTS5 MATCH）で行い、Python 側で全行を舐めない。
実行中のクエリは interrupt() で別スレッドから中断できる
（Esc キー、および打鍵で古いインクリメンタル検索を打ち切る用途）。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from pathlib import Path

from nodivra.core.models import FileHit, NameTarget
from nodivra.core.textnorm import normalize_text
from nodivra.search.query import ParseResult
from nodivra.search.sql_builder import build_content_condition, build_name_condition
from nodivra.services.extractors import (
    MAX_INDEXED_TEXT_CHARS,
    STATUS_FAILED,
    STATUS_SKIPPED,
    STATUS_TRUNCATED,
)
from nodivra.storage.db import db_tokenizer, open_connection

# `idx_files_content_incomplete` の WHERE 句と完全一致させる必要がある（W5）。
_INCOMPLETE_STATUSES = (STATUS_FAILED, STATUS_TRUNCATED, STATUS_SKIPPED)
_INCOMPLETE_CONTENT_SQL = (
    "SELECT root_id, file_id, path, ext, size, mtime, is_dir, content_status, content_error "
    "FROM files WHERE root_id IN ({root_ids}) "
    "AND content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED') "
    "AND content_status=? LIMIT ?"
)


class SearchInterruptedError(Exception):
    """interrupt() によってクエリが中断された。"""


class IndexSearchService:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None
        self._conn_lock = threading.Lock()
        self._interrupted = False
        # 直近の内容検索で、内容索引が未完了だったルート。検索と同じ
        # スナップショットから読むため、結果の不完全さを取りこぼさない。
        self.last_incomplete_content_roots: set[str] = set()
        # 直近の名前/内容検索で、ファイル走査が部分完了だったルート。
        # scan_partial は stale 行や未走査行を含み得るため、内容索引とは別に公開する。
        self.last_incomplete_scan_roots: set[str] = set()
        # 検索と同じ読み取りスナップショットで未索引だった要求ルート。
        self.last_missing_roots: list[str] = []

    def interrupt(self) -> None:
        """実行中のクエリを別スレッドから中断する（sqlite3 の interrupt を利用）。"""
        with self._conn_lock:
            self._interrupted = True
            conn = self._conn
        if conn is not None:
            # クローズ直後の interrupt は ProgrammingError になるが、無視してよい
            with contextlib.suppress(sqlite3.ProgrammingError):
                conn.interrupt()

    def search_names(
        self,
        parsed: ParseResult,
        root_paths: list[str],
        *,
        ext_filter: set[str] | None,
        tag_filter: set[str] | None = None,
        name_target: str = NameTarget.BOTH.value,
        limit: int,
    ) -> list[FileHit]:
        return self._query(
            root_paths, name_parsed=parsed, content_parsed=None,
            ext_filter=ext_filter, tag_filter=tag_filter, limit=limit, name_target=name_target,
        )

    def search_content(
        self,
        parsed: ParseResult,
        root_paths: list[str],
        *,
        ext_filter: set[str] | None,
        tag_filter: set[str] | None = None,
        limit: int,
    ) -> list[FileHit]:
        return self._query(
            root_paths, name_parsed=None, content_parsed=parsed,
            ext_filter=ext_filter, tag_filter=tag_filter, limit=limit,
        )

    def search_combined(
        self,
        *,
        name_parsed: ParseResult,
        content_parsed: ParseResult,
        root_paths: list[str],
        ext_filter: set[str] | None,
        tag_filter: set[str] | None = None,
        name_target: str = NameTarget.BOTH.value,
        limit: int,
    ) -> list[FileHit]:
        """名前条件と内容条件の両方を満たす行だけを返す（AND、W3）。

        フォルダには `contents` 行が絶対に無いため、`name_target=FOLDER` と
        組み合わせると結果は必ず空になる（バグではなく、フォルダに内容が
        無いという不変条件の自然な帰結）。
        """
        return self._query(
            root_paths, name_parsed=name_parsed, content_parsed=content_parsed,
            ext_filter=ext_filter, tag_filter=tag_filter, limit=limit, name_target=name_target,
        )

    def _query(
        self,
        root_paths: list[str],
        *,
        name_parsed: ParseResult | None,
        content_parsed: ParseResult | None,
        ext_filter: set[str] | None,
        tag_filter: set[str] | None,
        limit: int,
        name_target: str = NameTarget.BOTH.value,
    ) -> list[FileHit]:
        if name_parsed is None and content_parsed is None:
            raise ValueError("_query() には name_parsed/content_parsed の少なくとも一方が要る")
        content_mode = content_parsed is not None
        if not root_paths:
            self.last_incomplete_content_roots = set()
            self.last_incomplete_scan_roots = set()
            self.last_missing_roots = []
            return []
        self.last_incomplete_content_roots = set()
        self.last_incomplete_scan_roots = set()
        self.last_missing_roots = []
        conn = self._open()
        # _open() 実行中に interrupt() が来ると、self._conn 未設定の間は
        # conn.interrupt() が空振りする。ここで再確認し、取りこぼした中断要求を拾う。
        if self._interrupted:
            self._close()
            raise SearchInterruptedError
        try:
            # 読み取りトランザクションを明示的に開始し、検索結果と内容索引の
            # 完全性を同一スナップショットから読む。事前チェックと検索が別
            # スナップショットだと、その間に内容索引が不完全化した場合に
            # 「不完全」を通知できないまま結果を返してしまう。
            conn.execute("BEGIN")
            conn.create_function(
                "path_identity_within",
                2,
                lambda candidate, root: int(_path_is_within(candidate, root)),
                deterministic=True,
            )
            conn.create_function(
                "unicode_casefold_contains",
                2,
                _unicode_casefold_contains,
                deterministic=True,
            )
            indexed_roots = _indexed_root_paths(conn, root_paths)
            self.last_missing_roots = [
                root for root in root_paths if root not in indexed_roots
            ]
            if self.last_missing_roots:
                # 未索引ルートが一つでもあれば UI は結果を公開しない。残りの
                # 大規模索引を走査してから破棄せず、同じスナップショット上の
                # 判定直後に終了する。
                return []
            active_root_ids, exclusions = _build_search_scopes(conn, root_paths)
            if not active_root_ids:
                return []
            self.last_incomplete_scan_roots = _incomplete_scan_roots(
                conn, active_root_ids
            )
            if content_mode:
                # 検索と同じスナップショット上で完全性を確認する。
                self.last_incomplete_content_roots = _incomplete_content_roots(
                    conn, active_root_ids
                )
            conn.execute(
                """
                CREATE TEMP TABLE search_scope_exclusions (
                  root_id INTEGER NOT NULL,
                  path_prefix TEXT NOT NULL,
                  needs_identity INTEGER NOT NULL,
                  PRIMARY KEY(root_id, path_prefix)
                ) WITHOUT ROWID
                """
            )
            if exclusions:
                conn.executemany(
                    "INSERT INTO search_scope_exclusions"
                    "(root_id, path_prefix, needs_identity) VALUES(?, ?, ?)",
                    exclusions,
                )
            conds = []
            if name_parsed is not None:
                conds.append(build_name_condition(name_parsed.ast))
            if content_parsed is not None:
                conds.append(
                    build_content_condition(
                        content_parsed.ast, trigram=db_tokenizer(conn) == "trigram"
                    )
                )
            cond_sql = " AND ".join(f"({c.sql})" for c in conds)
            cond_params = [p for c in conds for p in c.params]

            root_ph = ",".join("?" for _ in active_root_ids)
            sql = (
                "SELECT f.file_id, f.root_id, f.path, f.ext, f.size, f.mtime, f.is_dir "
                "FROM files f "
                f"WHERE f.root_id IN ({root_ph}) "
                "AND NOT EXISTS ("
                "SELECT 1 FROM search_scope_exclusions e "
                "WHERE e.root_id=f.root_id "
                "AND (CASE WHEN e.needs_identity=0 THEN "
                "(f.path=e.path_prefix "
                "OR (substr(f.path, 1, length(e.path_prefix))=e.path_prefix "
                "AND substr(f.path, length(e.path_prefix) + 1, 1) IN ('/', '\\'))) "
                "ELSE path_identity_within(f.path, e.path_prefix) END)"
                ") "
                f"AND ({cond_sql})"
            )
            params: list = [*active_root_ids, *cond_params]
            if name_parsed is not None and name_target != NameTarget.BOTH.value:
                # is_dir はASTと無関係な静的な列条件なので、build_name_condition の
                # 中ではなくここで直接ANDする（W3）。content_parsed のみ（名前条件
                # 無し）のときは適用しない。内容検索はフォルダに content 行が
                # 無いため、`EXISTS (SELECT 1 FROM contents ...)` が既に暗黙の
                # FILE絞り込みとして働く。
                sql += " AND f.is_dir=?"
                params.append(1 if name_target == NameTarget.FOLDER.value else 0)
            if content_mode:
                sql += " AND EXISTS (SELECT 1 FROM contents c WHERE c.file_id=f.file_id)"
            if ext_filter:
                ext_ph = ",".join("?" for _ in ext_filter)
                sql += f" AND f.ext IN ({ext_ph})"
                params.extend(ext_filter)
            if tag_filter:
                tag_ph = ",".join("?" for _ in tag_filter)
                sql += (
                    " AND EXISTS (SELECT 1 FROM file_tags ft JOIN tags t ON t.tag_id=ft.tag_id "
                    f"WHERE ft.file_id=f.file_id AND t.name IN ({tag_ph}))"
                )
                params.extend(tag_filter)
            sql += " ORDER BY f.name_lower LIMIT ?"
            params.append(limit)

            rows = conn.execute(sql, params).fetchall()
            return [
                FileHit(
                    path=r["path"],
                    name=os.path.basename(r["path"]),
                    ext=r["ext"],
                    parent=os.path.dirname(r["path"]),
                    size=r["size"],
                    mtime=r["mtime"],
                    is_dir=bool(r["is_dir"]),
                    source_root_id=int(r["root_id"]),
                    source_file_id=int(r["file_id"]),
                )
                for r in rows
            ]
        except sqlite3.OperationalError as exc:
            if self._interrupted and "interrupt" in str(exc).lower():
                raise SearchInterruptedError from exc
            raise
        finally:
            # 読み取り専用なので巻き戻して読み取りスナップショットを解放する。
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            self._close()

    def incomplete_content(
        self,
        root_paths: list[str],
        *,
        limit: int,
    ) -> dict[str, tuple[list[FileHit], bool]]:
        """内容索引が FAILED/TRUNCATED/SKIPPED で止まっている行を状態別に返す（W5-min）。

        値は `{status: (hits, truncated)}`。`truncated` はその状態の件数が
        `limit` を超えて打ち切ったかどうか。診断用の一覧であり、`_query()`
        が検索結果でやっている重複ルートの除外はしない（同じファイルが
        2つの登録ルートから重複して見えても実害がない）。

        SQL 側の絞り込みは、必ず `idx_files_content_incomplete` の WHERE 句
        （`content_status IN ('FAILED','TRUNCATED','SKIPPED')`）と完全一致させる。
        状態ごとに `limit + 1` 件だけ取得し、余剰の1件で打ち切りを判定する。
        一覧のパス順は、その小さな結果集合だけを Python 側で並べ替える。
        """
        empty = {status: ([], False) for status in _INCOMPLETE_STATUSES}
        if not root_paths:
            return empty
        conn = self._open()
        if self._interrupted:
            self._close()
            raise SearchInterruptedError
        try:
            # 状態別の3クエリを、ルート解決も含めて同一スナップショットから読む。
            # 途中で更新が入ると、同じ行を複数の状態タブへ出すおそれがある。
            conn.execute("BEGIN")
            root_ph = ",".join("?" for _ in root_paths)
            root_ids = [
                int(row["root_id"])
                for row in conn.execute(
                    f"SELECT root_id FROM roots WHERE path IN ({root_ph})", root_paths
                ).fetchall()
            ]
            if not root_ids:
                return empty
            root_id_ph = ",".join("?" for _ in root_ids)
            grouped: dict[str, list[FileHit]] = {status: [] for status in _INCOMPLETE_STATUSES}
            truncated: dict[str, bool] = dict.fromkeys(_INCOMPLETE_STATUSES, False)
            sql = _INCOMPLETE_CONTENT_SQL.format(root_ids=root_id_ph)
            for status in _INCOMPLETE_STATUSES:
                if self._interrupted:
                    raise SearchInterruptedError
                rows = conn.execute(sql, [*root_ids, status, limit + 1]).fetchall()
                truncated[status] = len(rows) > limit
                hits = [
                    FileHit(
                        path=r["path"],
                        name=os.path.basename(r["path"]),
                        ext=r["ext"],
                        parent=os.path.dirname(r["path"]),
                        size=r["size"],
                        mtime=r["mtime"],
                        is_dir=bool(r["is_dir"]),
                        source_root_id=int(r["root_id"]),
                        source_file_id=int(r["file_id"]),
                        content_status=status,
                        content_error=r["content_error"],
                    )
                    for r in rows[:limit]
                ]
                grouped[status] = sorted(hits, key=lambda hit: os.path.normcase(hit.path))
            return {status: (grouped[status], truncated[status]) for status in _INCOMPLETE_STATUSES}
        except sqlite3.OperationalError as exc:
            if self._interrupted and "interrupt" in str(exc).lower():
                raise SearchInterruptedError from exc
            raise
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.rollback()
            self._close()

    def content_text(self, source: FileHit | str) -> str:
        """スニペット表示用に、検索ヒットと同じルート版の抽出済み本文を返す。

        ``str`` は旧呼び出しとの互換用。重複ルートを正確に選べる新規呼び出しは
        ``FileHit`` を渡す。
        """
        conn = open_connection(self.db_path)
        try:
            if isinstance(source, FileHit) and source.source_root_id is not None:
                params: list[object] = [
                    MAX_INDEXED_TEXT_CHARS,
                    source.source_root_id,
                    source.path,
                ]
                file_id_sql = ""
                if source.source_file_id is not None:
                    file_id_sql = " AND f.file_id=?"
                    params.append(source.source_file_id)
                row = conn.execute(
                    "SELECT substr(c.text, 1, ?) AS text FROM contents c "
                    "JOIN files f ON f.file_id=c.file_id "
                    "WHERE f.root_id=? AND f.path=?"
                    f"{file_id_sql} LIMIT 1",
                    params,
                ).fetchone()
                return str(row["text"]) if row else ""

            path = source.path if isinstance(source, FileHit) else source
            row = conn.execute(
                "SELECT substr(c.text, 1, ?) AS text "
                "FROM contents c JOIN files f ON f.file_id=c.file_id "
                "JOIN roots r ON r.root_id=f.root_id "
                "WHERE f.path=? AND r.last_indexed_at IS NOT NULL "
                "ORDER BY r.last_indexed_at DESC, length(r.path) DESC LIMIT 1",
                (MAX_INDEXED_TEXT_CHARS, path),
            ).fetchone()
            return str(row["text"]) if row else ""
        finally:
            conn.close()

    def _open(self) -> sqlite3.Connection:
        conn = open_connection(self.db_path)
        with self._conn_lock:
            self._conn = conn
        return conn

    def _close(self) -> None:
        with self._conn_lock:
            conn, self._conn = self._conn, None
        if conn is not None:
            conn.close()


def _path_key(value: str | None) -> str:
    """Return the platform path identity used for overlapping-root comparisons."""
    if value is None:
        return ""
    normalized = os.path.normpath(str(value))
    if os.name == "nt":
        # normcase は Windows の単一文字 case mapping に従い、casefold の
        # ß -> ss のような長さが変わる展開で別パスを潰さない。
        return os.path.normcase(normalized)
    return normalized


def _unicode_casefold_contains(haystack: str | None, needle: str | None) -> int:
    """SQLite LIKE が扱えない非 ASCII も Unicode casefold で部分一致する。"""
    if haystack is None or needle is None:
        return 0
    return int(str(needle).casefold() in str(haystack).casefold())


def _path_is_within(candidate: str, root: str) -> bool:
    candidate_key = _path_key(candidate)
    root_key = _path_key(root)
    if candidate_key == root_key:
        return True
    separator = "\\" if os.name == "nt" else os.sep
    prefix = root_key if root_key.endswith(separator) else root_key + separator
    return candidate_key.startswith(prefix)


def _indexed_root_paths(
    conn: sqlite3.Connection, root_paths: list[str]
) -> set[str]:
    """同じ検索スナップショットで、公開済み索引を持つ要求ルートを返す。"""
    if not root_paths:
        return set()
    placeholders = ",".join("?" for _ in root_paths)
    rows = conn.execute(
        f"SELECT path FROM roots WHERE path IN ({placeholders}) "
        "AND last_indexed_at IS NOT NULL",
        root_paths,
    ).fetchall()
    return {str(row["path"]) for row in rows}


def _incomplete_content_roots(
    conn: sqlite3.Connection, active_root_ids: list[int]
) -> set[str]:
    """検索対象ルートのうち、内容索引が未完了のものを返す。"""
    if not active_root_ids:
        return set()
    placeholders = ",".join("?" for _ in active_root_ids)
    rows = conn.execute(
        f"SELECT path FROM roots WHERE root_id IN ({placeholders}) "
        "AND (content_complete=0 OR content_available=0)",
        active_root_ids,
    ).fetchall()
    return {str(row["path"]) for row in rows}


def _incomplete_scan_roots(
    conn: sqlite3.Connection, active_root_ids: list[int]
) -> set[str]:
    """検索結果に stale/未走査行が混ざり得る部分走査ルートを返す。"""
    if not active_root_ids:
        return set()
    placeholders = ",".join("?" for _ in active_root_ids)
    rows = conn.execute(
        f"SELECT path FROM roots WHERE root_id IN ({placeholders}) AND scan_partial=1",
        active_root_ids,
    ).fetchall()
    return {str(row["path"]) for row in rows}


def _build_search_scopes(
    conn: sqlite3.Connection,
    root_paths: list[str],
) -> tuple[list[int], list[tuple[int, str, int]]]:
    """Resolve overlapping roots once, without per-file Python callbacks."""
    placeholders = ",".join("?" for _ in root_paths)
    rows = conn.execute(
        f"SELECT root_id, path, last_indexed_at, scan_partial FROM roots "
        f"WHERE path IN ({placeholders}) AND last_indexed_at IS NOT NULL",
        root_paths,
    ).fetchall()
    records = [
        {
            "root_id": int(row["root_id"]),
            "path": str(row["path"]),
            "indexed_at": float(row["last_indexed_at"]),
            "depth": len(Path(str(row["path"])).parts),
            # 読み切れなかったルートは自分の範囲を完全には持っていないため、
            # 重なり合う他ルートを抑制する権限を与えない（完全なルートを優先する）。
            "complete": 0 if int(row["scan_partial"] or 0) else 1,
        }
        for row in rows
    ]
    active_ids: list[int] = []
    exclusions: list[tuple[int, str, int]] = []
    for source in records:
        source_rank = (
            source["complete"],
            source["indexed_at"],
            source["depth"],
            source["root_id"],
        )
        suppressed = False
        descendant_prefixes: list[tuple[str, int]] = []
        for authority in records:
            if authority["root_id"] == source["root_id"]:
                continue
            authority_rank = (
                authority["complete"],
                authority["indexed_at"],
                authority["depth"],
                authority["root_id"],
            )
            if authority_rank <= source_rank:
                continue
            if _path_is_within(source["path"], authority["path"]):
                suppressed = True
                break
            if not _path_is_within(authority["path"], source["path"]):
                continue
            source_parts = Path(source["path"]).parts
            authority_parts = Path(authority["path"]).parts
            relative_parts = authority_parts[len(source_parts) :]
            fallback_prefix = os.path.normpath(
                os.path.join(source["path"], *relative_parts)
            )
            stored_prefix = _find_stored_directory_prefix(
                conn,
                source["root_id"],
                authority["path"],
            )
            descendant_prefixes.append(
                (stored_prefix or fallback_prefix, int(stored_prefix is None))
            )
        if suppressed:
            continue
        active_ids.append(source["root_id"])
        minimal_prefixes: list[tuple[str, int]] = []
        for prefix, needs_identity in sorted(
            descendant_prefixes,
            key=lambda item: len(Path(item[0]).parts),
        ):
            if any(
                _path_is_within(prefix, existing)
                for existing, _flag in minimal_prefixes
            ):
                continue
            minimal_prefixes.append((prefix, needs_identity))
        exclusions.extend(
            (source["root_id"], prefix, needs_identity)
            for prefix, needs_identity in minimal_prefixes
        )
    return active_ids, exclusions


def _find_stored_directory_prefix(
    conn: sqlite3.Connection,
    root_id: int,
    authority_path: str,
) -> str | None:
    """Find the descendant path spelling stored by the source root's scan."""
    name_key = normalize_text(os.path.basename(os.path.normpath(authority_path)))
    rows = conn.execute(
        "SELECT path FROM files "
        "WHERE root_id=? AND is_dir=1 AND name_lower=?",
        (root_id, name_key),
    )
    authority_key = _path_key(authority_path)
    for row in rows:
        stored = str(row["path"])
        if _path_key(stored) == authority_key:
            return stored
    return None
