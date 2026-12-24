"""AST を SQLite の WHERE 句へ変換する。

旧実装は全行を Python にロードして 1 件ずつマッチしていたが、
ここで SQL に落とすことで判定を SQLite エンジン側（C 実装）で行う。

- 名前検索: files.name_lower に対する LIKE
- 内容検索: FTS5(trigram) の MATCH。3文字未満の語や trigram 非対応環境では
  登録済み SQLite 関数による Unicode casefold 部分一致へフォールバックする
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from threading import Lock

from nodivra.core.textnorm import normalize_text
from nodivra.search.query import BinaryNode, Node, NotNode, Op, TermNode

LIKE_ESCAPE = "\\"

# Unicode full casefold で複数文字へ展開される単一文字（Python 3.11+）。
# 104文字だけから逆引きを作るため、全Unicode走査を起動時に行わない。
_CASEFOLD_EXPANDING_CHARS = (
    "\xdf\u0130\u0149\u01f0\u0390\u03b0\u0587"
    "\u1e96\u1e97\u1e98\u1e99\u1e9a\u1e9e"
    "\u1f50\u1f52\u1f54\u1f56"
    "\u1f80\u1f81\u1f82\u1f83\u1f84\u1f85\u1f86\u1f87"
    "\u1f88\u1f89\u1f8a\u1f8b\u1f8c\u1f8d\u1f8e\u1f8f"
    "\u1f90\u1f91\u1f92\u1f93\u1f94\u1f95\u1f96\u1f97"
    "\u1f98\u1f99\u1f9a\u1f9b\u1f9c\u1f9d\u1f9e\u1f9f"
    "\u1fa0\u1fa1\u1fa2\u1fa3\u1fa4\u1fa5\u1fa6\u1fa7"
    "\u1fa8\u1fa9\u1faa\u1fab\u1fac\u1fad\u1fae\u1faf"
    "\u1fb2\u1fb3\u1fb4\u1fb6\u1fb7\u1fbc"
    "\u1fc2\u1fc3\u1fc4\u1fc6\u1fc7\u1fcc"
    "\u1fd2\u1fd3\u1fd6\u1fd7"
    "\u1fe2\u1fe3\u1fe4\u1fe6\u1fe7"
    "\u1ff2\u1ff3\u1ff4\u1ff6\u1ff7\u1ffc"
    "\ufb00\ufb01\ufb02\ufb03\ufb04\ufb05\ufb06"
    "\ufb13\ufb14\ufb15\ufb16\ufb17"
)
_expansion_sources: dict[str, list[str]] = {}
for _source_char in _CASEFOLD_EXPANDING_CHARS:
    _expansion_sources.setdefault(_source_char.casefold(), []).append(_source_char)
_CASEFOLD_EXPANSIONS = {
    target: tuple(sources) for target, sources in _expansion_sources.items()
}
del _expansion_sources, _source_char

_MAX_CASEFOLD_VARIANTS = 64
_MAX_CASEFOLD_MATCH_STARTS = 8
_MAX_CASEFOLD_FTS_QUERY_CHARS = 64 * 1024
_CASEFOLD_VARIANT_SOURCES_LOCK = Lock()
_CASEFOLD_VARIANT_SOURCES: dict[str, tuple[str, ...]] | None = None


def escape_like(term: str) -> str:
    out = term.replace(LIKE_ESCAPE, LIKE_ESCAPE + LIKE_ESCAPE)
    out = out.replace("%", LIKE_ESCAPE + "%")
    out = out.replace("_", LIKE_ESCAPE + "_")
    return f"%{out}%"


def escape_fts_phrase(term: str) -> str:
    """FTS5 のフレーズ文字列としてクォートする。"""
    return '"' + term.replace('"', '""') + '"'


@dataclass(slots=True)
class SqlCondition:
    sql: str
    params: list[str]


def build_name_condition(node: Node) -> SqlCondition:
    """名前検索: name_lower LIKE ベースの条件式を組み立てる。

    name_lower は NFKC + casefold 済みで格納されているため、
    検索語にも同じ正規化を適用する（全角/半角・大小文字を同一視）。
    """
    params: list[str] = []

    def walk(n: Node) -> str:
        if isinstance(n, TermNode):
            params.append(escape_like(normalize_text(n.text)))
            return f"f.name_lower LIKE ? ESCAPE '{LIKE_ESCAPE}'"
        if isinstance(n, NotNode):
            return f"NOT ({walk(n.child)})"
        if isinstance(n, BinaryNode):
            left = walk(n.left)
            right = walk(n.right)
            if n.op == Op.AND:
                return f"({left} AND {right})"
            if n.op == Op.OR:
                return f"({left} OR {right})"
            return f"(({left}) <> ({right}))"  # XOR
        raise TypeError(f"unknown node: {type(n)!r}")

    return SqlCondition(sql=walk(node), params=params)


def build_content_condition(node: Node, trigram: bool) -> SqlCondition:
    """内容検索: FTS5 MATCH + Unicode casefold（フォールバック）の条件式。

    通常の3文字以上の語は trigram だけで絞る。ß/ss・ﬃ/ffi のような一対多
    casefold は、同値variantを trigram 候補にしてから UDF で正確に検証する。
    3文字未満・variantがtrigram化できない場合・trigram非対応環境だけは、
    ``unicode_casefold_contains`` による完全走査へフォールバックする。
    """
    params: list[str] = []

    def term_sql(term: str) -> str:
        if trigram and len(term) >= 3:
            variants = _casefold_fts_variants(term)
            if variants == []:
                params.append(escape_fts_phrase(term))
                return "f.file_id IN (SELECT rowid FROM content_fts WHERE content_fts MATCH ?)"
            if variants is not None:
                fts_query = " OR ".join(escape_fts_phrase(value) for value in variants)
                params.extend((fts_query, term))
                return (
                    "f.file_id IN ("
                    "SELECT content_fts.rowid FROM content_fts "
                    "JOIN contents c ON c.file_id=content_fts.rowid "
                    "WHERE content_fts MATCH ? "
                    "AND unicode_casefold_contains(c.text, ?)"
                    ")"
                )
        params.append(term)
        return (
            "EXISTS (SELECT 1 FROM contents c WHERE c.file_id = f.file_id "
            "AND unicode_casefold_contains(c.text, ?))"
        )

    def walk(n: Node) -> str:
        if isinstance(n, TermNode):
            return term_sql(n.text)
        if isinstance(n, NotNode):
            return f"NOT ({walk(n.child)})"
        if isinstance(n, BinaryNode):
            left = walk(n.left)
            right = walk(n.right)
            if n.op == Op.AND:
                return f"({left} AND {right})"
            if n.op == Op.OR:
                return f"({left} OR {right})"
            return f"(({left}) <> ({right}))"  # XOR
        raise TypeError(f"unknown node: {type(n)!r}")

    return SqlCondition(sql=walk(node), params=params)


def _casefold_fts_variants(term: str) -> list[str] | None:
    """casefold同値なtrigram候補を返す。空listは展開不要、Noneは安全な全走査へ戻す。"""
    folded = term.casefold()
    matches: dict[int, list[tuple[str, tuple[str, ...]]]] = {}
    for target, sources in _casefold_variant_sources().items():
        start = folded.find(target)
        while start >= 0:
            matches.setdefault(start, []).append((target, sources))
            if len(matches) > _MAX_CASEFOLD_MATCH_STARTS:
                return None
            start = folded.find(target, start + 1)
    if not matches:
        return []

    starts = sorted(matches)
    variants: set[str] = set()
    overflow = False

    def walk(pos: int, pieces: list[str]) -> None:
        nonlocal overflow
        if overflow:
            return
        next_start = next((start for start in starts if start >= pos), None)
        if next_start is None:
            variants.add("".join((*pieces, folded[pos:])))
            if len(variants) > _MAX_CASEFOLD_VARIANTS:
                overflow = True
            return

        prefix = folded[pos:next_start]
        walk(next_start + 1, [*pieces, prefix, folded[next_start]])
        for target, sources in matches[next_start]:
            for source in sources:
                walk(next_start + len(target), [*pieces, prefix, source])

    walk(0, [])
    if overflow:
        return None
    variants.update((term, folded))
    if any(len(value) < 3 for value in variants):
        return None
    ordered = sorted(variants)
    query_chars = sum(len(escape_fts_phrase(value)) + len(" OR ") for value in ordered)
    if query_chars > _MAX_CASEFOLD_FTS_QUERY_CHARS:
        return None
    return ordered


def _casefold_variant_sources() -> dict[str, tuple[str, ...]]:
    """trigramが同一視しないruntime casefold元文字を一度だけprobeする。"""
    global _CASEFOLD_VARIANT_SOURCES
    cached = _CASEFOLD_VARIANT_SOURCES
    if cached is not None:
        return cached
    with _CASEFOLD_VARIANT_SOURCES_LOCK:
        cached = _CASEFOLD_VARIANT_SOURCES
        if cached is not None:
            return cached
        combined = {
            target: list(sources)
            for target, sources in _CASEFOLD_EXPANSIONS.items()
        }
        for target, sources in _probe_trigram_simple_casefold_sources().items():
            bucket = combined.setdefault(target, [])
            bucket.extend(source for source in sources if source not in bucket)
        cached = {
            target: tuple(sources) for target, sources in combined.items()
        }
        _CASEFOLD_VARIANT_SOURCES = cached
        return cached


def _probe_trigram_simple_casefold_sources() -> dict[str, tuple[str, ...]]:
    """PythonとSQLite trigramで一対一casefoldが異なるsourceを逆引きする。"""
    pairs: list[tuple[str, str]] = []
    for codepoint in range(0x110000):
        source = chr(codepoint)
        target = source.casefold()
        if len(target) == 1 and target != source:
            pairs.append((source, target))

    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE casefold_probe "
            "USING fts5(value, tokenize='trigram')"
        )
        rows: list[tuple[int, str]] = []
        for index, (source, target) in enumerate(pairs):
            rows.append((index * 2 + 1, f"x{source}y"))
            rows.append((index * 2 + 2, f"x{target}y"))
        conn.executemany(
            "INSERT INTO casefold_probe(rowid, value) VALUES(?, ?)",
            rows,
        )
        conn.execute(
            "CREATE VIRTUAL TABLE casefold_vocab "
            "USING fts5vocab(casefold_probe, 'instance')"
        )
        terms = {
            int(row[0]): str(row[1])
            for row in conn.execute("SELECT doc, term FROM casefold_vocab")
        }
        unsupported = [
            (source, target)
            for index, (source, target) in enumerate(pairs)
            if terms.get(index * 2 + 1) != terms.get(index * 2 + 2)
        ]
    except sqlite3.Error:
        # trigram対応なのにvocab probeだけ利用できない特殊buildでは、
        # 全pairを候補化して正確性を優先する。variant上限が全走査を制御する。
        unsupported = pairs
    finally:
        conn.close()

    grouped: dict[str, list[str]] = {}
    for source, target in unsupported:
        grouped.setdefault(target, []).append(source)
    return {target: tuple(sources) for target, sources in grouped.items()}
