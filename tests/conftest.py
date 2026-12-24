"""テスト共通の Qt 環境設定（Q-35）。

Windows で ``QT_QPA_PLATFORM=offscreen`` を使うと、Qt 既定のフォント検索先
（Qt ライブラリ配下の ``fonts``）が PySide6 の wheel には存在せず、フォントを
一つも読まないまま全字形が 1em 幅の ``.notdef`` の箱として描かれる。文字幅や画素を
見るテストが利用者の実フォントを検証しなくなるため、Windows ではシステムの
フォントフォルダを明示的に読ませる。Qt を import するより前に設定する必要があるので、
テスト収集前に読み込まれるこの conftest で行う。
"""

from __future__ import annotations

import os
import sys

if sys.platform == "win32":
    windir = os.environ.get("WINDIR") or os.environ.get("SYSTEMROOT") or r"C:\Windows"
    os.environ.setdefault("QT_QPA_FONTDIR", os.path.join(windir, "Fonts"))
