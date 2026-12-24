"""検索用テキスト正規化。

NFKC で互換文字（全角英数字・半角カナなど）を統一し、casefold で
大文字小文字を同一視する。名前インデックスの格納値と検索語の両方に
同じ正規化を適用することで、「ＲＥＰＯＲＴ２０２４」と「report2024」
のような表記ゆれを同一視できる。
"""

from __future__ import annotations

import unicodedata


def normalize_text(text: str) -> str:
    """NFKC 正規化 + casefold した比較用文字列を返す。"""
    return unicodedata.normalize("NFKC", text).casefold()
