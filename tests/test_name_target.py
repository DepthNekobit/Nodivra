"""名前検索の対象（ファイル/フォルダ/両方）と名前×内容のAND検索を検証する（W3a/W3b）。"""

import os

from nodivra.core.models import NameTarget
from nodivra.core.textnorm import normalize_text
from nodivra.search.query import parse_query
from nodivra.services.index_search import IndexSearchService
from nodivra.storage.db import open_connection


def _add_root(conn, root_id: int, path: str) -> None:
    conn.execute(
        "INSERT INTO roots(root_id, path, last_indexed_at) VALUES(?, ?, 1)",
        (root_id, path),
    )


def _add_entry(
    conn, file_id: int, root_id: int, path: str, *, is_dir: bool, text: str | None = None
) -> None:
    name = os.path.basename(path)
    ext = "" if is_dir else name.rpartition(".")[2].lower()
    conn.execute(
        "INSERT INTO files(file_id, root_id, path, name_lower, ext, size, mtime, is_dir) "
        "VALUES(?, ?, ?, ?, ?, 0, 1, ?)",
        (file_id, root_id, path, normalize_text(name), ext, int(is_dir)),
    )
    if text is not None:
        conn.execute("INSERT INTO contents(file_id, text) VALUES(?, ?)", (file_id, text))


def test_file_target_excludes_folders(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False)
        _add_entry(conn, 2, 1, f"{root}/report", is_dir=True)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [root], ext_filter=None,
        name_target=NameTarget.FILE.value, limit=10,
    )
    assert [(h.name, h.is_dir) for h in hits] == [("report.txt", False)]


def test_folder_target_excludes_files(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False)
        _add_entry(conn, 2, 1, f"{root}/report", is_dir=True)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [root], ext_filter=None,
        name_target=NameTarget.FOLDER.value, limit=10,
    )
    assert [(h.name, h.is_dir) for h in hits] == [("report", True)]


def test_both_target_returns_files_and_folders(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False)
        _add_entry(conn, 2, 1, f"{root}/report", is_dir=True)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_names(
        parse_query("report"), [root], ext_filter=None,
        name_target=NameTarget.BOTH.value, limit=10,
    )
    assert {(h.name, h.is_dir) for h in hits} == {("report.txt", False), ("report", True)}


def test_omitting_name_target_defaults_to_both(tmp_path) -> None:
    """既存の呼び出し元（`name_target` を渡さない）が壊れないこと。"""
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False)
        _add_entry(conn, 2, 1, f"{root}/report", is_dir=True)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_names(parse_query("report"), [root], ext_filter=None, limit=10)
    assert {(h.name, h.is_dir) for h in hits} == {("report.txt", False), ("report", True)}


def test_folder_target_query_uses_the_dir_name_index(tmp_path) -> None:
    """W3 受け入れ条件: FOLDER 検索が全表走査にならないこと。"""
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        for i in range(500):
            _add_entry(conn, i * 2 + 1, 1, f"{root}/f{i:04d}.txt", is_dir=False)
            _add_entry(conn, i * 2 + 2, 1, f"{root}/d{i:04d}", is_dir=True)
        conn.commit()
        conn.execute("ANALYZE")
        conn.commit()
        plan = " ".join(
            str(row[3])
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT f.file_id FROM files f WHERE f.root_id IN (1) "
                "AND f.name_lower LIKE '%d0001%' ESCAPE '\\' AND f.is_dir=1"
            )
        )
    finally:
        conn.close()
    assert "idx_files_root_dir_name" in plan
    assert "SCAN files" not in plan


# --- W3b: 名前×内容の AND 検索 ---------------------------------------------


def test_search_combined_requires_both_name_and_content_to_match(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        # 名前だけ一致（内容は無関係な語）
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False, text="不明な文章です")
        # 内容だけ一致（名前は無関係）
        _add_entry(conn, 2, 1, f"{root}/memo.txt", is_dir=False, text="売上の報告書です")
        # 両方一致
        _add_entry(conn, 3, 1, f"{root}/report_final.txt", is_dir=False, text="売上の報告書です")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_combined(
        name_parsed=parse_query("report"),
        content_parsed=parse_query("売上"),
        root_paths=[root],
        ext_filter=None,
        limit=10,
    )
    assert [h.name for h in hits] == ["report_final.txt"]


def test_search_combined_honors_name_target(tmp_path) -> None:
    """フォルダには content 行が絶対に無いため、FOLDER + 内容条件は必ず空になる。"""
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        _add_entry(conn, 1, 1, f"{root}/report.txt", is_dir=False, text="売上の報告書です")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_combined(
        name_parsed=parse_query("report"),
        content_parsed=parse_query("売上"),
        root_paths=[root],
        ext_filter=None,
        name_target=NameTarget.FOLDER.value,
        limit=10,
    )
    assert hits == []

    hits = service.search_combined(
        name_parsed=parse_query("report"),
        content_parsed=parse_query("売上"),
        root_paths=[root],
        ext_filter=None,
        name_target=NameTarget.FILE.value,
        limit=10,
    )
    assert [h.name for h in hits] == ["report.txt"]


def test_query_rejects_empty_name_and_content(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    try:
        service._query(  # noqa: SLF001
            [root], name_parsed=None, content_parsed=None, ext_filter=None,
            tag_filter=None, limit=10,
        )
        raise AssertionError("ValueError を期待していた")
    except ValueError:
        pass


# --- W3b: ライブ検索のフォルダ/ファイル絞り込み -----------------------------


def test_live_search_name_target_filters_files_only(tmp_path) -> None:
    from nodivra.search.matcher import compile_matcher
    from nodivra.services.control import CancelToken
    from nodivra.services.live_search import LiveSearchService

    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "report.txt").write_text("x", encoding="utf-8")

    collected: list = []
    LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("report OR docs").ast),
        ext_filter=None,
        max_results=100,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        name_target=NameTarget.FILE.value,
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert [(h.name, h.is_dir) for h in collected] == [("report.txt", False)]


def test_live_search_name_target_filters_folders_only(tmp_path) -> None:
    from nodivra.search.matcher import compile_matcher
    from nodivra.services.control import CancelToken
    from nodivra.services.live_search import LiveSearchService

    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "report.txt").write_text("x", encoding="utf-8")

    collected: list = []
    LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("report OR docs").ast),
        ext_filter=None,
        max_results=100,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        name_target=NameTarget.FOLDER.value,
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert [(h.name, h.is_dir) for h in collected] == [("docs", True)]


def test_live_search_without_name_target_returns_both(tmp_path) -> None:
    """既存呼び出し元（`name_target` を渡さない）が壊れないこと。"""
    from nodivra.search.matcher import compile_matcher
    from nodivra.services.control import CancelToken
    from nodivra.services.live_search import LiveSearchService

    root = tmp_path / "root"
    (root / "docs").mkdir(parents=True)
    (root / "report.txt").write_text("x", encoding="utf-8")

    collected: list = []
    LiveSearchService().search(
        [str(root)],
        compile_matcher(parse_query("report OR docs").ast),
        ext_filter=None,
        max_results=100,
        workers=2,
        include_hidden=False,
        excluded_dirs=[],
        cancel=CancelToken(),
        on_batch=collected.extend,
        on_progress=lambda p: None,
    )
    assert {(h.name, h.is_dir) for h in collected} == {("report.txt", False), ("docs", True)}
