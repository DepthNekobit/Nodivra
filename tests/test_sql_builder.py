"""AST→SQL 変換を実際の SQLite に対して検証する。"""

import sqlite3

import pytest

from nodivra.search import sql_builder as sql_builder_module
from nodivra.search.query import parse_query
from nodivra.search.sql_builder import (
    build_content_condition,
    build_name_condition,
    escape_like,
)


@pytest.fixture()
def conn() -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE files (name_lower TEXT)")
    names = [
        "report_2024.txt",
        "report_draft.txt",
        "photo.png",
        "議事録_2024.docx",
        "100%_done.md",
        "a_b.txt",
    ]
    c.executemany("INSERT INTO files VALUES (?)", [(n.casefold(),) for n in names])
    return c


def run(conn: sqlite3.Connection, query: str) -> set[str]:
    cond = build_name_condition(parse_query(query).ast)
    rows = conn.execute(
        f"SELECT name_lower FROM files f WHERE {cond.sql}", cond.params
    ).fetchall()
    return {r[0] for r in rows}


def test_and(conn) -> None:
    assert run(conn, "report 2024") == {"report_2024.txt"}


def test_or(conn) -> None:
    assert run(conn, "png OR docx") == {"photo.png", "議事録_2024.docx"}


def test_not(conn) -> None:
    assert run(conn, "report -draft") == {"report_2024.txt"}


def test_xor(conn) -> None:
    assert run(conn, "report XOR txt") == {"a_b.txt"}


def test_japanese(conn) -> None:
    assert run(conn, "議事録") == {"議事録_2024.docx"}


def test_like_metacharacters_are_escaped(conn) -> None:
    # % や _ をリテラルとして扱えること
    assert run(conn, '"100%"') == {"100%_done.md"}
    assert run(conn, '"a_b"') == {"a_b.txt"}


def test_escape_like() -> None:
    assert escape_like("50%_off\\x") == "%50\\%\\_off\\\\x%"


def test_fullwidth_query_matches_normalized_name() -> None:
    """name_lower は NFKC + casefold で格納される。全角クエリでも一致すること。"""
    from nodivra.core.textnorm import normalize_text

    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE files (name_lower TEXT)")
    c.execute("INSERT INTO files VALUES (?)", (normalize_text("ＲＥＰＯＲＴ_2024.txt"),))
    cond = build_name_condition(parse_query("ｒｅｐｏｒｔ").ast)
    rows = c.execute(f"SELECT name_lower FROM files f WHERE {cond.sql}", cond.params).fetchall()
    assert len(rows) == 1


@pytest.mark.parametrize(
    "query",
    ["strasse", "Straße", "test", "file", "class", "office", "აbc", "ᲐBC"],
)
def test_indexable_casefold_expansion_terms_keep_an_fts_candidate_filter(
    query: str,
) -> None:
    cond = build_content_condition(parse_query(query).ast, trigram=True)

    assert "unicode_casefold_contains" in cond.sql
    assert "content_fts MATCH" in cond.sql


@pytest.mark.parametrize("query", ["ffi", "ﬃ"])
def test_unindexable_casefold_expansion_terms_use_exact_fallback(query: str) -> None:
    cond = build_content_condition(parse_query(query).ast, trigram=True)

    assert "unicode_casefold_contains" in cond.sql
    assert "content_fts MATCH" not in cond.sql


def test_ordinary_content_term_stays_on_trigram_index() -> None:
    cond = build_content_condition(parse_query("ordinary").ast, trigram=True)

    assert "content_fts MATCH" in cond.sql
    assert "unicode_casefold_contains" not in cond.sql


def test_casefold_expansion_source_table_matches_runtime_unicode() -> None:
    runtime_sources = {
        chr(codepoint)
        for codepoint in range(0x110000)
        if len(chr(codepoint).casefold()) > 1
    }

    assert set(sql_builder_module._CASEFOLD_EXPANDING_CHARS) == runtime_sources


def test_runtime_trigram_simple_casefold_gaps_are_covered_by_variants() -> None:
    gaps = sql_builder_module._probe_trigram_simple_casefold_sources()

    assert "\u1c90" in gaps["\u10d0"]
    for target, sources in gaps.items():
        variants = sql_builder_module._casefold_fts_variants(f"{target}bc")
        assert variants is not None
        for source in sources:
            assert f"{source}bc" in variants

    assert sql_builder_module._casefold_fts_variants("abc") == []
