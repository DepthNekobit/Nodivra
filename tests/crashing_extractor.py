"""特定の名前のファイルでワーカープロセスごと落ちる、または固まる抽出（`D-65`・ac6 のテスト用）。

spawn の子プロセスが import できるよう、テストとは別のモジュールに置く。
"""

from __future__ import annotations

import os
import time

from nodivra.services.extractors import extract_batch as _real_extract_batch

CRASH_MARKER = "kills-worker"
HANG_MARKER = "hangs-worker"


def extract_batch(items, max_bytes):
    if any(CRASH_MARKER in os.path.basename(item[1]) for item in items):
        os._exit(3)
    if any(HANG_MARKER in os.path.basename(item[1]) for item in items):
        time.sleep(120)
    return _real_extract_batch(items, max_bytes)
