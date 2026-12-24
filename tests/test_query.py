import pytest

from nodivra.search import query as query_module
from nodivra.search.matcher import compile_matcher
from nodivra.search.query import (
    MAX_QUERY_CHARS,
    MAX_QUERY_TOKENS,
    QuerySyntaxError,
    parse_query,
)


def matches(query: str, text: str) -> bool:
    parsed = parse_query(query)
    return compile_matcher(parsed.ast)(text.casefold())


def test_space_is_implicit_and() -> None:
    assert matches("alpha beta", "alpha beta") is True
    assert matches("alpha beta", "alpha only") is False


def test_case_insensitive() -> None:
    assert matches("ALPHA", "my alpha file") is True
    assert matches("日報", "2024-05 日報.txt") is True


def test_operator_precedence_not_and_xor_or() -> None:
    q = "alpha OR beta XOR NOT gamma"
    assert matches(q, "alpha") is True
    assert matches(q, "beta") is False
    assert matches(q, "beta gamma") is True


def test_parentheses_override() -> None:
    q = "(alpha OR beta) AND gamma"
    assert matches(q, "alpha gamma") is True
    assert matches(q, "beta gamma") is True
    assert matches(q, "alpha") is False


def test_symbol_operators() -> None:
    assert matches("a && b", "a b") is True
    assert matches("a || b", "b") is True
    assert matches("a ^ b", "a") is True
    assert matches("a ^ b", "a b") is False
    assert matches("!draft report", "report final") is True
    assert matches("!draft report", "report draft") is False


def test_minus_prefix_is_not() -> None:
    assert matches("alpha -beta", "alpha") is True
    assert matches("alpha -beta", "alpha beta") is False


def test_minus_inside_word_is_literal() -> None:
    assert matches("foo-bar", "my foo-bar file") is True
    assert matches("foo-bar", "foo bar") is False


def test_quote_literal_disables_operator() -> None:
    q = '"A OR B" AND alpha'
    assert matches(q, "A OR B alpha") is True
    assert matches(q, "A alpha B") is False


def test_collected_terms() -> None:
    parsed = parse_query('(alpha OR beta) -gamma "d e"')
    assert parsed.terms == ["alpha", "beta", "gamma", "d e"]


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   ",
        "alpha OR",
        "NOT",
        "(",
        "()",
        "alpha && || beta",
        '"unclosed',
        "alpha ) beta",
        "-",
        "- ",
    ],
)
def test_invalid_queries(query: str) -> None:
    with pytest.raises(QuerySyntaxError):
        parse_query(query)


def test_single_huge_term_is_rejected_by_character_budget() -> None:
    with pytest.raises(QuerySyntaxError, match="複雑すぎます"):
        parse_query("x" * (MAX_QUERY_CHARS + 1))


def test_token_budget_rejects_during_incremental_tokenization(monkeypatch) -> None:
    real_needs_implicit_and = query_module._needs_implicit_and
    checks = 0

    def counted_needs_implicit_and(previous, following) -> bool:
        nonlocal checks
        checks += 1
        return real_needs_implicit_and(previous, following)

    monkeypatch.setattr(
        query_module,
        "_needs_implicit_and",
        counted_needs_implicit_and,
    )
    term_count = MAX_QUERY_TOKENS

    with pytest.raises(QuerySyntaxError, match="複雑すぎます"):
        parse_query(" ".join(["x"] * term_count))

    assert checks < term_count - 1
