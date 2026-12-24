"""ファイル種別タグの付与と、DB上のタグ操作。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

_GROUPS = {
    "image": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "svg", "heic"},
    "document": {"txt", "md", "pdf", "doc", "docx", "odt", "rtf", "xls", "xlsx", "ppt", "pptx"},
    "video": {"mp4", "mkv", "avi", "mov", "wmv", "webm", "m4v"},
    "audio": {"mp3", "wav", "flac", "m4a", "aac", "ogg", "wma"},
    "code": {
        "py", "js", "ts", "tsx", "jsx", "java", "c", "h", "cpp", "cs", "go", "rs", "rb",
        "php", "html", "css", "sql", "json", "yaml", "yml", "toml",
    },
    "archive": {"zip", "7z", "rar", "tar", "gz", "bz2", "xz", "iso"},
}


def automatic_tags(ext: str) -> tuple[str, ...]:
    normalized = ext.lower().lstrip(".")
    tags = [name for name, extensions in _GROUPS.items() if normalized in extensions]
    return tuple(tags or ["other"])


def ensure_tag(conn: sqlite3.Connection, name: str) -> int:
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("タグ名を入力してください")
    conn.execute("INSERT INTO tags(name) VALUES(?) ON CONFLICT(name) DO NOTHING", (cleaned,))
    row = conn.execute("SELECT tag_id FROM tags WHERE name=? COLLATE NOCASE", (cleaned,)).fetchone()
    assert row is not None
    return int(row[0])


def add_tag(conn: sqlite3.Connection, file_id: int, name: str) -> None:
    tag_id = ensure_tag(conn, name)
    conn.execute(
        "INSERT INTO file_tags(file_id, tag_id) VALUES(?, ?) ON CONFLICT DO NOTHING",
        (file_id, tag_id),
    )


def remove_tag(conn: sqlite3.Connection, file_id: int, name: str) -> None:
    conn.execute(
        "DELETE FROM file_tags WHERE file_id=? "
        "AND tag_id=(SELECT tag_id FROM tags WHERE name=? COLLATE NOCASE)",
        (file_id, name.strip()),
    )


def file_tag_names(conn: sqlite3.Connection, file_id: int) -> list[str]:
    return [
        str(row["name"])
        for row in conn.execute(
            "SELECT t.name FROM tags t JOIN file_tags ft ON ft.tag_id=t.tag_id "
            "WHERE ft.file_id=? ORDER BY t.name COLLATE NOCASE",
            (file_id,),
        )
    ]


def replace_tags(conn: sqlite3.Connection, file_id: int, names: list[str]) -> None:
    """複数タグを一括置換する。空欄ならすべて外す。"""
    conn.execute("DELETE FROM file_tags WHERE file_id=?", (file_id,))
    for name in dict.fromkeys(name.strip() for name in names if name.strip()):
        add_tag(conn, file_id, name)
    conn.execute("UPDATE files SET tags_initialized=1 WHERE file_id=?", (file_id,))


def auto_tag_untagged(
    conn: sqlite3.Connection,
    root_id: int,
    *,
    batch_size: int = 10_000,
    is_cancelled: Callable[[], bool] | None = None,
    on_batch: Callable[[int], None] | None = None,
) -> int:
    """未タグだけを限定バッチで補完する。中断したバッチはロールバックして再試行できる。

    `on_batch` はバッチ確定ごとに累計件数で呼ばれる。この工程は数百バッチ・
    数十秒に及ぶうえ SQLite の割り込みハンドラを外して走るため、
    進捗を出さないと UI が停止して見える。
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    tagged = 0
    tag_ids: dict[str, int] = {}
    ext_tag_ids: dict[str, list[int]] = {}
    last_file_id = 0
    while True:
        if is_cancelled is not None and is_cancelled():
            return tagged
        rows = conn.execute(
            """
            SELECT f.file_id, f.ext FROM files f
            WHERE f.root_id=? AND f.is_dir=0 AND f.tags_initialized=0 AND f.file_id>?
            ORDER BY f.file_id LIMIT ?
            """,
            (root_id, last_file_id, batch_size),
        ).fetchall()
        if not rows:
            return tagged

        links = []
        for row in rows:
            ext = str(row["ext"])
            # 拡張子の種類は実ツリーでも高々数百。300万行で毎回引き直すと
            # 純粋な Python 処理だけで無視できない時間になる。
            ids = ext_tag_ids.get(ext)
            if ids is None:
                ids = []
                for name in automatic_tags(ext):
                    tag_id = tag_ids.get(name)
                    if tag_id is None:
                        tag_id = ensure_tag(conn, name)
                        tag_ids[name] = tag_id
                    ids.append(tag_id)
                ext_tag_ids[ext] = ids
            file_id = int(row["file_id"])
            links.extend((file_id, tag_id) for tag_id in ids)
        if is_cancelled is not None and is_cancelled():
            conn.rollback()
            return tagged
        # SELECT から挿入までの窓で、利用者が同じファイルのタグを手動で
        # 全消しすることがある（`replace_tags` が tags_initialized=1 を立てる）。
        # 単純な VALUES 挿入だと、消したばかりの自動タグが復活してしまう。
        # 挿入時点でも未初期化であることを条件にして、`D-28` の
        # 「手動の空タグは意図した安定状態」を守る。
        conn.executemany(
            "INSERT INTO file_tags(file_id, tag_id) "
            "SELECT ?1, ?2 WHERE EXISTS("
            "  SELECT 1 FROM files WHERE file_id=?1 AND tags_initialized=0"
            ") ON CONFLICT DO NOTHING",
            links,
        )
        batch_end_file_id = int(rows[-1]["file_id"])
        conn.execute(
            "UPDATE files SET tags_initialized=1 "
            "WHERE root_id=? AND is_dir=0 AND tags_initialized=0 "
            "AND file_id>? AND file_id<=?",
            (root_id, last_file_id, batch_end_file_id),
        )
        if is_cancelled is not None and is_cancelled():
            conn.rollback()
            return tagged
        conn.commit()
        tagged += len(rows)
        last_file_id = batch_end_file_id
        if on_batch is not None:
            on_batch(tagged)
