"""論理式クエリのトークナイズと構文解析。

対応構文:
- スペース区切り = AND（暗黙）
- AND OR XOR NOT（大文字小文字問わず）
- 記号: && & || | ^ ! -word
- 括弧、クォート("..." / '...')によるリテラル
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class QuerySyntaxError(ValueError):
    """検索式の構文エラー。"""


class TokenKind(StrEnum):
    TERM = "TERM"
    OP = "OP"
    LPAREN = "LPAREN"
    RPAREN = "RPAREN"


@dataclass(slots=True)
class Token:
    kind: TokenKind
    value: str
    pos: int


class Op(StrEnum):
    AND = "AND"
    OR = "OR"
    XOR = "XOR"
    NOT = "NOT"


class Node:
    __slots__ = ()


@dataclass(slots=True)
class TermNode(Node):
    text: str


@dataclass(slots=True)
class NotNode(Node):
    child: Node


@dataclass(slots=True)
class BinaryNode(Node):
    op: Op
    left: Node
    right: Node


@dataclass(slots=True)
class ParseResult:
    ast: Node
    terms: list[str]


WORD_OPS = {"AND": Op.AND, "OR": Op.OR, "XOR": Op.XOR, "NOT": Op.NOT}
PRECEDENCE = {Op.OR: 1, Op.XOR: 2, Op.AND: 3}
# 再帰下降パーサ・AST コンパイル・SQLite 式深度のすべてに十分な余裕を残す。
# QLineEdit へ巨大な式を貼り付けても RecursionError を UI へ漏らさない。
MAX_QUERY_TOKENS = 512
MAX_QUERY_CHARS = 8 * 1024


def _query_too_complex() -> QuerySyntaxError:
    return QuerySyntaxError(
        f"検索式が複雑すぎます。語句や演算子を減らしてください"
        f"（上限: {MAX_QUERY_TOKENS} トークン / {MAX_QUERY_CHARS:,} 文字）。"
    )


def tokenize(text: str) -> list[Token]:
    if len(text) > MAX_QUERY_CHARS:
        raise _query_too_complex()
    src = text.strip()
    if not src:
        raise QuerySyntaxError("検索式が空です。語句を入力してください。")

    tokens: list[Token] = []
    effective_token_count = 0

    def append_token(token: Token) -> None:
        nonlocal effective_token_count
        added = 1
        if tokens and _needs_implicit_and(tokens[-1], token):
            added += 1
        if effective_token_count + added > MAX_QUERY_TOKENS:
            raise _query_too_complex()
        tokens.append(token)
        effective_token_count += added

    i = 0
    n = len(src)
    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if ch == "(":
            append_token(Token(TokenKind.LPAREN, "(", i))
            i += 1
            continue
        if ch == ")":
            append_token(Token(TokenKind.RPAREN, ")", i))
            i += 1
            continue
        if ch in {"'", '"'}:
            term, i = _read_quoted(src, i)
            append_token(term)
            continue
        if src.startswith("&&", i):
            append_token(Token(TokenKind.OP, Op.AND.value, i))
            i += 2
            continue
        if src.startswith("||", i):
            append_token(Token(TokenKind.OP, Op.OR.value, i))
            i += 2
            continue
        if ch == "&":
            append_token(Token(TokenKind.OP, Op.AND.value, i))
            i += 1
            continue
        if ch == "|":
            append_token(Token(TokenKind.OP, Op.OR.value, i))
            i += 1
            continue
        if ch == "^":
            append_token(Token(TokenKind.OP, Op.XOR.value, i))
            i += 1
            continue
        if ch == "!":
            append_token(Token(TokenKind.OP, Op.NOT.value, i))
            i += 1
            continue
        if ch == "-" and _is_unary_minus(src, i):
            nxt = src[i + 1] if i + 1 < n else ""
            if not nxt or nxt.isspace():
                raise QuerySyntaxError(f"- の後に語句が必要です。位置: {i}")
            append_token(Token(TokenKind.OP, Op.NOT.value, i))
            i += 1
            continue

        j = i
        while j < n:
            c = src[j]
            if c.isspace() or c in "()&|^!" or c in {"'", '"'}:
                break
            j += 1
        raw = src[i:j]
        if not raw:
            raise QuerySyntaxError(f"解析不能な文字があります。位置: {i}")
        upper = raw.upper()
        if upper in WORD_OPS:
            append_token(Token(TokenKind.OP, WORD_OPS[upper].value, i))
        else:
            append_token(Token(TokenKind.TERM, raw, i))
        i = j

    if not tokens:
        raise QuerySyntaxError("検索式が空です。")
    tokens = _inject_implicit_and(tokens)
    if len(tokens) > MAX_QUERY_TOKENS:
        raise _query_too_complex()
    return tokens


def _read_quoted(src: str, start: int) -> tuple[Token, int]:
    quote = src[start]
    j = start + 1
    n = len(src)
    buf: list[str] = []
    escaped = False
    while j < n:
        c = src[j]
        if escaped:
            buf.append(c)
            escaped = False
            j += 1
            continue
        if c == "\\":
            escaped = True
            j += 1
            continue
        if c == quote:
            return Token(TokenKind.TERM, "".join(buf), start), j + 1
        buf.append(c)
        j += 1
    raise QuerySyntaxError(f"クォートが閉じられていません。位置: {start}")


def _is_unary_minus(src: str, i: int) -> bool:
    prev = src[i - 1] if i > 0 else ""
    return i == 0 or prev.isspace() or prev in "(&|^!"


def _inject_implicit_and(tokens: list[Token]) -> list[Token]:
    out: list[Token] = []
    for idx, tok in enumerate(tokens):
        if idx > 0 and _needs_implicit_and(tokens[idx - 1], tok):
            out.append(Token(TokenKind.OP, Op.AND.value, tok.pos))
        out.append(tok)
    return out


def _needs_implicit_and(prev: Token, nxt: Token) -> bool:
    prev_atom = prev.kind in {TokenKind.TERM, TokenKind.RPAREN}
    next_atom = nxt.kind in {TokenKind.TERM, TokenKind.LPAREN}
    next_not = nxt.kind == TokenKind.OP and nxt.value == Op.NOT.value
    return prev_atom and (next_atom or next_not)


class _Parser:
    def __init__(self, tokens: list[Token]) -> None:
        self.tokens = tokens
        self.i = 0

    def parse(self) -> Node:
        node = self._expr(min_prec=1)
        if self.i != len(self.tokens):
            tok = self.tokens[self.i]
            if tok.kind == TokenKind.RPAREN:
                raise QuerySyntaxError(f"括弧が余っています。位置: {tok.pos}")
            raise QuerySyntaxError(f"解析に失敗しました。位置: {tok.pos}")
        return node

    def _expr(self, min_prec: int) -> Node:
        left = self._unary()
        while True:
            tok = self._peek()
            if tok is None or tok.kind != TokenKind.OP:
                break
            op = Op(tok.value)
            if op == Op.NOT:
                break
            prec = PRECEDENCE[op]
            if prec < min_prec:
                break
            self.i += 1
            if self._peek() is None:
                raise QuerySyntaxError("演算子で式が終わっています。")
            right = self._expr(prec + 1)
            left = BinaryNode(op=op, left=left, right=right)
        return left

    def _unary(self) -> Node:
        tok = self._peek()
        if tok is None:
            raise QuerySyntaxError("式が途中で終わっています。")
        if tok.kind == TokenKind.OP and tok.value == Op.NOT.value:
            self.i += 1
            nxt = self._peek()
            if nxt is None:
                raise QuerySyntaxError("NOT の後に語句が必要です。")
            if nxt.kind == TokenKind.OP and nxt.value != Op.NOT.value:
                raise QuerySyntaxError(f"NOT の直後に演算子は置けません。位置: {nxt.pos}")
            return NotNode(child=self._unary())
        if tok.kind == TokenKind.TERM:
            self.i += 1
            if not tok.value:
                raise QuerySyntaxError(f"空の語句があります。位置: {tok.pos}")
            return TermNode(text=tok.value)
        if tok.kind == TokenKind.LPAREN:
            self.i += 1
            nxt = self._peek()
            if nxt and nxt.kind == TokenKind.RPAREN:
                raise QuerySyntaxError(f"空の括弧は無効です。位置: {tok.pos}")
            node = self._expr(min_prec=1)
            end = self._peek()
            if end is None or end.kind != TokenKind.RPAREN:
                raise QuerySyntaxError(f"括弧が閉じられていません。位置: {tok.pos}")
            self.i += 1
            return node
        if tok.kind == TokenKind.RPAREN:
            raise QuerySyntaxError(f"開き括弧が不足しています。位置: {tok.pos}")
        raise QuerySyntaxError(f"演算子の位置が不正です。位置: {tok.pos}")

    def _peek(self) -> Token | None:
        return self.tokens[self.i] if self.i < len(self.tokens) else None


def parse_query(text: str) -> ParseResult:
    tokens = tokenize(text)
    try:
        ast = _Parser(tokens).parse()
        terms = collect_terms(ast)
    except RecursionError as exc:
        # 上限チェックは通常ここへ来る前に止めるが、実行環境の再帰上限が
        # 極端に低い場合もユーザー入力エラーとして安全に返す。
        raise QuerySyntaxError("検索式の入れ子が深すぎます。") from exc
    if not terms:
        raise QuerySyntaxError("検索語が見つかりません。")
    return ParseResult(ast=ast, terms=terms)


def collect_terms(node: Node) -> list[str]:
    out: list[str] = []

    def walk(n: Node) -> None:
        if isinstance(n, TermNode):
            out.append(n.text)
        elif isinstance(n, NotNode):
            walk(n.child)
        elif isinstance(n, BinaryNode):
            walk(n.left)
            walk(n.right)

    walk(node)
    return out
