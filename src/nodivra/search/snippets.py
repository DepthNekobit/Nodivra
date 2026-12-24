"""内容検索ヒットの前後抜粋（スニペット）生成。"""

from __future__ import annotations

from array import array
from dataclasses import dataclass
from html import escape
from itertools import repeat

_SNIPPET_SCAN_CHARS = 64 * 1024
_MAX_FOLDED_TERM_CHARS = 24 * 1024
_MAX_SNIPPET_TERMS = 512


@dataclass(slots=True)
class SnippetItem:
    start: int
    end: int
    html: str


def make_snippets(text: str, terms: list[str], context: int = 60, max_hits: int = 20) -> list[SnippetItem]:
    if not text or not terms or max_hits <= 0:
        return []

    folded_terms = _unique_casefold(terms)
    found = _find_casefold_spans(text, folded_terms, max_hits * 3)

    snippets: list[SnippetItem] = []
    prev: tuple[int, int] | None = None
    for start, end in found:
        if prev == (start, end):
            continue
        prev = (start, end)
        left = max(0, start - context)
        right = min(len(text), end + context)
        chunk = text[left:right]
        ls, le = start - left, end - left
        html = (
            f"{escape(chunk[:ls])}<mark>{escape(chunk[ls:le])}</mark>{escape(chunk[le:])}"
        )
        snippets.append(SnippetItem(start=start, end=end, html=html))
        if len(snippets) >= max_hits:
            break
    return snippets


def _unique_casefold(terms: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for t in terms:
        if not t or len(t) > _MAX_FOLDED_TERM_CHARS:
            continue
        key = t.casefold()
        if not key or len(key) > _MAX_FOLDED_TERM_CHARS:
            continue
        if key not in seen:
            seen.add(key)
            out.append(key)
            if len(out) >= _MAX_SNIPPET_TERMS:
                break
    return out


def _find_casefold_spans(
    text: str, terms: list[str], match_limit: int
) -> list[tuple[int, int]]:
    """長い旧DB本文も固定サイズの窓で走査し、元文字列上の一致範囲を返す。"""
    if not terms or match_limit <= 0:
        return []

    found: list[tuple[int, int]] = []
    seen: set[tuple[int, int]] = set()
    lookahead = max(len(term) for term in terms)
    for core_start in range(0, len(text), _SNIPPET_SCAN_CHARS):
        core_end = min(len(text), core_start + _SNIPPET_SCAN_CHARS)
        window_end = min(len(text), core_end + lookahead)
        folded, source_offsets = _casefold_window(text[core_start:window_end])

        for term in terms:
            pos = 0
            while len(found) < match_limit:
                index = folded.find(term, pos)
                if index < 0:
                    break
                folded_end = index + len(term)
                if source_offsets is None:
                    start = core_start + index
                    end = core_start + folded_end
                else:
                    start = core_start + source_offsets[index]
                    end = core_start + source_offsets[folded_end - 1] + 1
                # lookahead 部分から始まる一致は次の core 窓で一度だけ扱う。
                if start >= core_end:
                    break
                span = (start, end)
                if span not in seen:
                    seen.add(span)
                    found.append(span)
                pos = index + max(1, len(term))
            if len(found) >= match_limit:
                break
        if len(found) >= match_limit:
            break

    found.sort()
    return found


def _casefold_window(text: str) -> tuple[str, array | None]:
    """casefold 展開がある窓だけ、4-byte整数の元位置表を一つ作る。"""
    folded = text.casefold()
    # Unicode case folding は文字を削除しない。長さが同じなら各文字は
    # 一対一対応なので、通常の本文では位置表自体を持たなくてよい。
    if len(folded) == len(text):
        return folded, None

    source_offsets = array("I")
    for index, char in enumerate(text):
        source_offsets.extend(repeat(index, len(char.casefold())))
    return folded, source_offsets
