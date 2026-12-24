import os
from pathlib import Path

import pytest

from nodivra.core.textnorm import normalize_text
from nodivra.search import snippets as snippets_module
from nodivra.search.query import QuerySyntaxError, parse_query
from nodivra.search.snippets import make_snippets
from nodivra.services import index_search as index_search_module
from nodivra.services.extractors import MAX_INDEXED_TEXT_CHARS
from nodivra.services.index_search import IndexSearchService
from nodivra.storage.db import open_connection


def _add_root(
    conn,
    root_id: int,
    path: str,
    *,
    indexed_at: float,
    scan_partial: int = 0,
    content_complete: int = 1,
    content_available: int = 1,
) -> None:
    conn.execute(
        "INSERT INTO roots("
        "root_id, path, last_indexed_at, scan_partial, content_complete, content_available"
        ") VALUES(?, ?, ?, ?, ?, ?)",
        (root_id, path, indexed_at, scan_partial, content_complete, content_available),
    )


def _add_file(
    conn,
    file_id: int,
    root_id: int,
    path: str,
    *,
    text: str | None = None,
) -> None:
    name = os.path.basename(path)
    ext = name.rpartition(".")[2].lower()
    conn.execute(
        "INSERT INTO files("
        "file_id, root_id, path, name_lower, ext, size, mtime, "
        "is_dir, content_status, content_mtime"
        ") VALUES(?, ?, ?, ?, ?, 1, 1, 0, ?, ?)",
        (
            file_id,
            root_id,
            path,
            normalize_text(name),
            ext,
            "OK" if text is not None else None,
            1 if text is not None else None,
        ),
    )
    if text is not None:
        conn.execute("INSERT INTO contents(file_id, text) VALUES(?, ?)", (file_id, text))


@pytest.mark.skipif(os.name != "nt", reason="Windows path identity regression")
def test_windows_path_identity_does_not_expand_sharp_s(tmp_path) -> None:
    sharp_s_root = tmp_path / "straße"
    ss_root = tmp_path / "strasse"
    sharp_s_root.mkdir()
    ss_root.mkdir()
    assert sharp_s_root.resolve() != ss_root.resolve()

    db = tmp_path / "index.sqlite"
    conn = open_connection(db)
    try:
        _add_root(conn, 1, str(sharp_s_root), indexed_at=1)
        _add_root(conn, 2, str(ss_root), indexed_at=2)
        _add_file(conn, 1, 1, str(sharp_s_root / "alpha-needle.txt"))
        _add_file(conn, 2, 2, str(ss_root / "beta-needle.txt"))
        conn.commit()
    finally:
        conn.close()

    hits = IndexSearchService(db).search_names(
        parse_query("needle"),
        [str(sharp_s_root), str(ss_root)],
        ext_filter=None,
        limit=10,
    )
    assert [hit.name for hit in hits] == ["alpha-needle.txt", "beta-needle.txt"]


def test_partial_scan_is_reported_for_name_and_content_search(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    path = str(Path(root) / "stale.txt")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1, scan_partial=1)
        _add_file(conn, 1, 1, path, text="stale body")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    assert service.search_names(
        parse_query("stale"), [root], ext_filter=None, limit=10
    )
    assert service.last_incomplete_scan_roots == {root}
    assert service.last_incomplete_content_roots == set()

    assert service.search_content(
        parse_query("body"), [root], ext_filter=None, limit=10
    )
    assert service.last_incomplete_scan_roots == {root}
    assert service.last_incomplete_content_roots == set()


def test_content_text_uses_the_same_root_version_as_the_hit(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    parent = str(tmp_path / "data")
    child = str(tmp_path / "data" / "docs")
    path = str(tmp_path / "data" / "docs" / "item.txt")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, parent, indexed_at=2, scan_partial=1)
        _add_root(conn, 2, child, indexed_at=1)
        _add_file(conn, 1, 1, path, text="new parent content")
        _add_file(conn, 2, 2, path, text="old child content")
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hits = service.search_content(
        parse_query("old child"), [parent, child], ext_filter=None, limit=10
    )
    assert len(hits) == 1
    assert hits[0].source_root_id == 2
    assert hits[0].source_file_id == 2
    assert service.content_text(hits[0]) == "old child content"


def test_short_content_term_uses_unicode_casefold(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    path = str(Path(root) / "unicode.txt")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1)
        _add_file(conn, 1, 1, path, text="\u00c4")
        conn.commit()
    finally:
        conn.close()

    hits = IndexSearchService(db).search_content(
        parse_query("\u00e4"), [root], ext_filter=None, limit=10
    )
    assert [hit.name for hit in hits] == ["unicode.txt"]


@pytest.mark.parametrize(
    ("text", "query"),
    [
        ("Straße", "strasse"),
        ("strasse", "Straße"),
        ("ﬃ", "ffi"),
        ("ffi", "ﬃ"),
        ("ᲐBC", "აbc"),
        ("აbc", "ᲐBC"),
    ],
)
def test_trigram_content_search_preserves_full_casefold_equivalence(
    tmp_path, text: str, query: str
) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    path = str(Path(root) / "unicode.txt")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1)
        _add_file(conn, 1, 1, path, text=text)
        conn.commit()
    finally:
        conn.close()

    hits = IndexSearchService(db).search_content(
        parse_query(query), [root], ext_filter=None, limit=10
    )

    assert [hit.name for hit in hits] == ["unicode.txt"]


def test_casefold_variant_udf_only_verifies_fts_candidates(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1)
        _add_file(
            conn,
            1,
            1,
            str(Path(root) / "target.txt"),
            text="Straße",
        )
        for file_id in range(2, 52):
            _add_file(
                conn,
                file_id,
                1,
                str(Path(root) / f"unrelated-{file_id}.txt"),
                text=f"unrelated body {file_id}",
            )
        conn.commit()
    finally:
        conn.close()

    real_contains = index_search_module._unicode_casefold_contains
    calls = 0

    def counted_contains(haystack, needle) -> int:
        nonlocal calls
        calls += 1
        return real_contains(haystack, needle)

    monkeypatch.setattr(
        index_search_module,
        "_unicode_casefold_contains",
        counted_contains,
    )

    hits = IndexSearchService(db).search_content(
        parse_query("strasse"), [root], ext_filter=None, limit=10
    )

    assert [hit.name for hit in hits] == ["target.txt"]
    assert calls == 1


def test_search_reports_missing_roots_from_its_read_snapshot(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    indexed = str(tmp_path / "indexed")
    missing = str(tmp_path / "missing")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, indexed, indexed_at=1)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    service.search_names(
        parse_query("anything"),
        [indexed, missing],
        ext_filter=None,
        limit=10,
    )

    assert service.last_missing_roots == [missing]


def test_missing_root_stops_before_search_scope_scan(tmp_path, monkeypatch) -> None:
    db = tmp_path / "index.sqlite"
    missing = str(tmp_path / "missing")
    conn = open_connection(db)
    conn.close()

    def fail_if_called(*_args, **_kwargs):
        raise AssertionError("missing-root search must stop before scope construction")

    monkeypatch.setattr(
        index_search_module,
        "_build_search_scopes",
        fail_if_called,
    )
    service = IndexSearchService(db)

    assert service.search_names(
        parse_query("anything"), [missing], ext_filter=None, limit=10
    ) == []
    assert service.last_missing_roots == [missing]


def test_remove_commit_after_root_check_keeps_one_search_snapshot(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "remove-snapshot.sqlite"
    root = str(tmp_path / "indexed")
    path = str(tmp_path / "indexed" / "needle.txt")
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1)
        _add_file(conn, 1, 1, path)
        conn.commit()
    finally:
        conn.close()

    real_indexed_root_paths = index_search_module._indexed_root_paths

    def remove_after_root_check(conn, root_paths):
        indexed = real_indexed_root_paths(conn, root_paths)
        writer = open_connection(db)
        try:
            writer.execute("DELETE FROM roots WHERE path=?", (root,))
            writer.commit()
        finally:
            writer.close()
        return indexed

    monkeypatch.setattr(
        index_search_module,
        "_indexed_root_paths",
        remove_after_root_check,
    )
    service = IndexSearchService(db)

    hits = service.search_names(
        parse_query("needle"), [root], ext_filter=None, limit=10
    )

    assert [hit.path for hit in hits] == [path]
    assert service.last_missing_roots == []


def test_refresh_commit_after_root_check_is_not_mixed_into_snapshot(
    tmp_path, monkeypatch
) -> None:
    db = tmp_path / "refresh-snapshot.sqlite"
    root = str(tmp_path / "new-root")
    conn = open_connection(db)
    conn.close()
    real_indexed_root_paths = index_search_module._indexed_root_paths

    def publish_after_root_check(conn, root_paths):
        indexed = real_indexed_root_paths(conn, root_paths)
        writer = open_connection(db)
        try:
            _add_root(writer, 1, root, indexed_at=1)
            writer.commit()
        finally:
            writer.close()
        return indexed

    monkeypatch.setattr(
        index_search_module,
        "_indexed_root_paths",
        publish_after_root_check,
    )
    service = IndexSearchService(db)

    hits = service.search_names(
        parse_query("anything"), [root], ext_filter=None, limit=10
    )

    assert hits == []
    assert service.last_missing_roots == [root]


def test_content_text_bounds_oversized_legacy_rows(tmp_path) -> None:
    db = tmp_path / "index.sqlite"
    root = str(tmp_path / "root")
    path = str(tmp_path / "root" / "legacy.txt")
    legacy_text = "x" * (MAX_INDEXED_TEXT_CHARS + 100)
    conn = open_connection(db)
    try:
        _add_root(conn, 1, root, indexed_at=1)
        _add_file(conn, 1, 1, path, text=legacy_text)
        conn.commit()
    finally:
        conn.close()

    service = IndexSearchService(db)
    hit = service.search_names(
        parse_query("legacy"), [root], ext_filter=None, limit=10
    )[0]

    assert service.content_text(hit) == legacy_text[:MAX_INDEXED_TEXT_CHARS]
    assert service.content_text(path) == legacy_text[:MAX_INDEXED_TEXT_CHARS]


def test_long_query_is_a_syntax_error_instead_of_recursion_error() -> None:
    with pytest.raises(QuerySyntaxError, match="複雑すぎ"):
        parse_query(" ".join(["a"] * 1_000))


@pytest.mark.parametrize(
    ("text", "expected_start"),
    [
        ("Straße foo", 7),
        ("\u0130stanbul foo", 9),
    ],
)
def test_snippet_casefold_offsets_map_back_to_source(text: str, expected_start: int) -> None:
    snippets = make_snippets(text, ["foo"], context=60, max_hits=1)
    assert len(snippets) == 1
    assert (snippets[0].start, snippets[0].end) == (
        expected_start,
        expected_start + 3,
    )
    assert "<mark>foo</mark>" in snippets[0].html


def test_long_legacy_snippet_text_uses_bounded_casefold_windows(monkeypatch) -> None:
    chunk_chars = 64
    monkeypatch.setattr(snippets_module, "_SNIPPET_SCAN_CHARS", chunk_chars)
    real_casefold_window = snippets_module._casefold_window
    window_sizes: list[int] = []

    def record_window(text: str):
        window_sizes.append(len(text))
        return real_casefold_window(text)

    monkeypatch.setattr(snippets_module, "_casefold_window", record_window)
    before_match = (
        "x" * (chunk_chars * 4)
        + "Straße "
        + "x" * (chunk_chars - len("Straße ") - 1)
    )
    text = before_match + "foo" + "x" * (chunk_chars * 4)

    snippets = make_snippets(text, ["foo"], context=10, max_hits=1)

    assert [(item.start, item.end) for item in snippets] == [
        (len(before_match), len(before_match) + 3)
    ]
    assert len(window_sizes) > 1
    assert max(window_sizes) <= chunk_chars + len("foo")


def test_snippet_budget_counts_unique_source_spans_after_casefold_mapping() -> None:
    text = "ﬃ" * 19 + "z" * 100

    snippets = make_snippets(
        text,
        ["f", "ff", "ffi", "fi", "i", "z"],
        context=0,
        max_hits=20,
    )

    assert len(snippets) == 20
    assert (snippets[-1].start, snippets[-1].end) == (19, 20)
