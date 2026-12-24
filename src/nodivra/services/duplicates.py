"""オンデマンドの重複ファイル検出。"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path

from nodivra.services.control import CancelToken
from nodivra.storage.db import open_connection

MAX_DISPLAY_GROUPS = 20
MAX_DISPLAY_PATHS = 20


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    size: int
    digest: str
    paths: tuple[str, ...]
    path_count: int


class DuplicateDetectionResult(list[DuplicateGroup]):
    """UI表示に必要な上限付きグループと、正確な総数、読めずに比べられなかった件数を返す。"""

    def __init__(
        self, groups: list[DuplicateGroup], total_groups: int, unreadable_count: int = 0
    ) -> None:
        super().__init__(groups)
        self.total_groups = total_groups
        self.unreadable_count = unreadable_count


class DuplicateDetectionCancelledError(Exception):
    """ユーザーが重複照合を中止した。"""


def _path_key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def _sha256(path: str, *, cancel: CancelToken | None = None) -> str | None:
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if cancel is not None and cancel.is_cancelled():
                    raise DuplicateDetectionCancelledError
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


class DuplicateService:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path

    def detect(
        self, roots: list[str] | None = None, *, cancel: CancelToken | None = None
    ) -> DuplicateDetectionResult:
        """同サイズ候補だけを読んでSHA-256照合する。候補集合はTEMP DBへ退避する。

        `roots` は登録中のフォルダ。登録を外して索引だけ残したフォルダを含めないために渡す
        （省略すると DB にある全部を対象にする）。
        """
        source = open_connection(self.db_path)
        conn = open_connection(self.db_path)
        try:
            # 物理パスの正規化はPython側の規則で行う。全行をPythonへ保持せず、
            # 同じ登録ファイルをTEMP表の一意制約で落とす。
            conn.execute("PRAGMA temp_store=FILE")
            conn.execute(
                "CREATE TEMP TABLE physical_paths ("
                "path_key TEXT PRIMARY KEY, path TEXT NOT NULL, size INTEGER NOT NULL"
                ") WITHOUT ROWID"
            )
            cursor = source.execute(
                "SELECT path, size FROM files WHERE is_dir=0 AND size>=0 "
                "AND root_id IN (SELECT root_id FROM roots WHERE last_indexed_at IS NOT NULL "
                "AND (?1 IS NULL OR path IN (SELECT value FROM json_each(?1)))) "
                "ORDER BY file_id",
                (None if roots is None else json.dumps(roots),),
            )
            pending: list[tuple[str, str, int]] = []
            for row in cursor:
                if cancel is not None and cancel.is_cancelled():
                    raise DuplicateDetectionCancelledError
                path = str(row["path"])
                pending.append((_path_key(path), path, int(row["size"])))
                if len(pending) >= 1_000:
                    conn.executemany(
                        "INSERT OR IGNORE INTO physical_paths(path_key, path, size) VALUES(?, ?, ?)", pending
                    )
                    pending = []
            if pending:
                conn.executemany(
                    "INSERT OR IGNORE INTO physical_paths(path_key, path, size) VALUES(?, ?, ?)", pending
                )
            conn.execute(
                "CREATE TEMP TABLE content_hashes ("
                "size INTEGER NOT NULL, digest TEXT NOT NULL, path TEXT NOT NULL"
                ")"
            )
            candidate_rows = conn.execute(
                "SELECT p.path, p.size FROM physical_paths p JOIN "
                "(SELECT size FROM physical_paths GROUP BY size HAVING COUNT(*) > 1) s "
                "ON s.size=p.size ORDER BY p.size, p.path"
            )
            pending_hashes: list[tuple[int, str, str]] = []
            unreadable_count = 0
            for row in candidate_rows:
                if cancel is not None and cancel.is_cancelled():
                    raise DuplicateDetectionCancelledError
                path = str(row["path"])
                digest = _sha256(path, cancel=cancel)
                if digest is None:
                    unreadable_count += 1
                else:
                    pending_hashes.append((int(row["size"]), digest, path))
                if len(pending_hashes) >= 200:
                    conn.executemany(
                        "INSERT INTO content_hashes(size, digest, path) VALUES(?, ?, ?)", pending_hashes
                    )
                    pending_hashes = []
            if pending_hashes:
                conn.executemany(
                    "INSERT INTO content_hashes(size, digest, path) VALUES(?, ?, ?)", pending_hashes
                )
            total_groups = int(
                conn.execute(
                    "SELECT COUNT(*) FROM ("
                    "SELECT 1 FROM content_hashes GROUP BY size, digest HAVING COUNT(*) > 1"
                    ")"
                ).fetchone()[0]
            )
            rows = conn.execute(
                "SELECT size, digest, COUNT(*) AS path_count FROM content_hashes "
                "GROUP BY size, digest HAVING COUNT(*) > 1 "
                "ORDER BY size DESC, digest LIMIT ?",
                (MAX_DISPLAY_GROUPS,),
            )
            groups: list[DuplicateGroup] = []
            for row in rows:
                if cancel is not None and cancel.is_cancelled():
                    raise DuplicateDetectionCancelledError
                size = int(row["size"])
                digest = str(row["digest"])
                paths = tuple(
                    str(path_row["path"])
                    for path_row in conn.execute(
                        "SELECT path FROM content_hashes WHERE size=? AND digest=? "
                        "ORDER BY path LIMIT ?",
                        (size, digest, MAX_DISPLAY_PATHS),
                    )
                )
                groups.append(DuplicateGroup(size, digest, paths, int(row["path_count"])))
            return DuplicateDetectionResult(groups, total_groups, unreadable_count)
        finally:
            source.close()
            conn.close()
