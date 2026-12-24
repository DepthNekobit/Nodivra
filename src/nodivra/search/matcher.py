"""AST を述語（predicate）へコンパイルする。ライブ検索で使用。

evaluate を毎回再帰で回すのではなく、クロージャ木に一度だけ変換して
ファイル1件あたりのコストを最小にする。
"""

from __future__ import annotations

from collections.abc import Callable

from nodivra.core.textnorm import normalize_text
from nodivra.search.query import BinaryNode, Node, NotNode, Op, TermNode

Predicate = Callable[[str], bool]


def compile_matcher(node: Node) -> Predicate:
    """normalize_text 済みテキストを受け取り、式にマッチするかを返す関数を生成する。"""
    if isinstance(node, TermNode):
        needle = normalize_text(node.text)
        return lambda hay: needle in hay
    if isinstance(node, NotNode):
        inner = compile_matcher(node.child)
        return lambda hay: not inner(hay)
    if isinstance(node, BinaryNode):
        left = compile_matcher(node.left)
        right = compile_matcher(node.right)
        if node.op == Op.AND:
            return lambda hay: left(hay) and right(hay)
        if node.op == Op.OR:
            return lambda hay: left(hay) or right(hay)
        return lambda hay: left(hay) != right(hay)  # XOR
    raise TypeError(f"unknown node: {type(node)!r}")
