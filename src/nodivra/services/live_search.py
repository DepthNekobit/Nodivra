"""ライブ検索 — 事前インデックス不要のその場走査。

検索実行と同時に結果をストリーミングで返すため、
「まず DB を作る」待ち時間なしで使い始められる。
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from nodivra.core.models import FileHit, NameTarget
from nodivra.core.textnorm import normalize_text
from nodivra.search.matcher import Predicate
from nodivra.services.control import CancelToken
from nodivra.services.walker import iter_scan_batches

BATCH_SIZE = 150
FLUSH_INTERVAL = 0.08
PROGRESS_INTERVAL = 0.1

OnBatch = Callable[[list[FileHit]], None]
OnProgress = Callable[[dict], None]


@dataclass(slots=True)
class LiveSearchSummary:
    hit_count: int
    dir_count: int
    error_count: int
    elapsed_sec: float
    truncated: bool
    cancelled: bool


class LiveSearchService:
    def search(
        self,
        roots: list[str],
        predicate: Predicate,
        *,
        ext_filter: set[str] | None,
        max_results: int,
        workers: int,
        include_hidden: bool,
        excluded_dirs: list[str],
        excluded_extensions: list[str] | None = None,
        excluded_globs: list[str] | None = None,
        excluded_regexes: list[str] | None = None,
        name_target: str = NameTarget.BOTH.value,
        cancel: CancelToken,
        on_batch: OnBatch,
        on_progress: OnProgress,
    ) -> LiveSearchSummary:
        started = time.monotonic()
        hits = 0
        dirs = 0
        errors = 0
        truncated = False
        buffer: list[FileHit] = []
        last_flush = started
        last_progress = started

        for batch in iter_scan_batches(
            roots,
            excluded_dirs=excluded_dirs,
            excluded_extensions=excluded_extensions,
            excluded_globs=excluded_globs,
            excluded_regexes=excluded_regexes,
            include_hidden=include_hidden,
            workers=workers,
            cancel=cancel,
        ):
            dirs += batch.dir_count
            errors += batch.error_count
            for hit in batch.files:
                if ext_filter is not None and hit.ext not in ext_filter:
                    continue
                if name_target == NameTarget.FILE.value and hit.is_dir:
                    continue
                if name_target == NameTarget.FOLDER.value and not hit.is_dir:
                    continue
                if predicate(normalize_text(hit.name)):
                    buffer.append(hit)
                    hits += 1
                    if hits >= max_results:
                        truncated = True
                        break

            now = time.monotonic()
            if buffer and (len(buffer) >= BATCH_SIZE or now - last_flush >= FLUSH_INTERVAL):
                on_batch(buffer)
                buffer = []
                last_flush = now
            if now - last_progress >= PROGRESS_INTERVAL:
                on_progress({"dirs": dirs, "hits": hits, "current": batch.dir_path})
                last_progress = now
            if truncated:
                cancel.cancel()
                break

        if buffer:
            on_batch(buffer)
        elapsed = time.monotonic() - started
        on_progress({"dirs": dirs, "hits": hits, "current": ""})
        return LiveSearchSummary(
            hit_count=hits,
            dir_count=dirs,
            error_count=errors,
            elapsed_sec=elapsed,
            truncated=truncated,
            cancelled=cancel.is_cancelled() and not truncated,
        )
