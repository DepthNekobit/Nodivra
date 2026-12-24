"""インデクサ — 任意機能としての背景インデックス構築。

高速化の要点（10 万件以上を想定）:
- 走査結果はまずルートごとの使い捨てディスク上 SQLite スナップショット（本体 DB とは
  別ファイル。_scan_to_snapshot）へ書く。反映時（_refresh_snapshot）はそのスナップショット
  を本体接続へ ATTACH し、TEMP VIEW（scan_entries・scan_error_paths・scan_skipped_paths）
  でそのまま参照しながら、INSERT / UPDATE / DELETE の集合演算だけで files へ適用する
  「差分方式」。スナップショットを本体 DB 側の TEMP テーブルへコピーする中間工程は
  持たない（以前は持っていたが、コピーを省いて ATTACH 先を直接参照するよう変更済み）。
  変更のない再スキャンでは files 本体をほぼ書き換えない
  （旧実装は毎回全行を UPSERT し、世代列の更新で全インデックスを書き換えていた）。
- 内容抽出は ProcessPoolExecutor（既定）で CPU 並列化する。
  docx/xlsx/pdf の解析は GIL を握る CPU 処理のため、スレッドでは
  コア数を活かせない。プロセスが使えない環境ではスレッドへ自動フォールバック。
- 投入はウィンドウ方式（同時 in-flight を並列数の数倍に制限）。
  future を一括生成して wait() を繰り返す O(n^2) パターンを避ける。
- 差分反映は 1 トランザクション。中断時は DB を変更せずに終了する（安全）。

進捗（on_progress）は完了の有無にかかわらず一定間隔で必ず送る。これにより
「1 ファイルの抽出が長引いてカウントが止まる」状況でも、UI は停止ではなく
処理中であること・対象ファイル・経過秒を表示できる。抽出が極端に長引く
ファイル（破損 PDF やネットワーク上でブロックするファイル等）は
EXTRACT_STUCK_SEC で打ち切り、FAILED として記録して次回再試行可能にする。
停止不能threadはprocess-wide上限までに抑え、実際に終了した時だけ枠を戻す。

再実行すれば未処理分（内容抽出は content_mtime<>mtime の行）だけ進む。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import multiprocessing
import ntpath
import os
import posixpath
import queue
import shutil
import sqlite3
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import (
    FIRST_COMPLETED,
    BrokenExecutor,
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple

from nodivra.core.models import FileHit, IndexSettings, SearchSettings
from nodivra.core.textnorm import normalize_text
from nodivra.services import extractors, network_throttle
from nodivra.services.control import CancelToken
from nodivra.services.network_throttle import AdaptiveGate, GateUnresponsiveError
from nodivra.services.tags import auto_tag_untagged
from nodivra.services.walker import iter_scan_batches
from nodivra.storage.db import open_connection

logger = logging.getLogger(__name__)

FILE_BATCH = 2000            # temp テーブルへの書き込み単位
WRITE_BATCH = 20_000         # scan_entries -> files 反映の進捗刻み単位（W2）
CONTENT_WRITE_BATCH = 200    # contents への書き込み・コミット単位
_OPTIMIZE_STEPS = (
    "全文インデックスを統合中...",
    "統計情報を更新中...",
    "空き領域を回収中（VACUUM）...",
    "ログを切り詰め中...",
)  # W1: optimize フェーズの進捗の分母（done/total）としても使う
_REMOVE_STEPS = (
    "削除対象を確認中...",
    "索引データを削除中...",
)  # W1: remove フェーズの進捗の分母（done/total）としても使う
_RELOCATE_STEPS = (
    "移動元を確認中...",
    "索引を新しいパスへ移動中...",
)  # relocate フェーズの進捗の分母（done/total）としても使う
ORPHAN_BATCH = 10_000        # 孤児削除のバッチ単位（W4）
# R4: 「省略したディレクトリの直下の行」を求めるときに、パスの区切りとして扱う文字。
# Windowsは`\\`と`/`の両方（`ntpath.dirname`と同じ）。POSIXは`/`だけ（ファイル名に`\\`が入り得て、
# それを区切りと見ると、直下の行を取りこぼして消してしまう）。
_DIRECT_CHILD_SEPARATORS: tuple[str, ...] = ("\\", "/") if os.name == "nt" else ("/",)
# Windows のファイルシステムは大文字小文字を区別しない。走査に失敗したパスと大文字小文字
# だけが違う既存行は、同じ実体の旧表記である（Q-33）。POSIX では別ファイルが共存しうる。
_CASE_INSENSITIVE_PATHS: bool = os.name == "nt"
# A timeout must identify exactly the task that can be running.  Sending a
# batch (or queueing ahead of the worker count) made healthy files inherit one
# stalled file's FAILED status.  One task is therefore one file, and the
# in-flight window is kept at the actual worker count below.
CONTENT_CHUNK = 1
PROGRESS_INTERVAL = 0.15
HEARTBEAT_INTERVAL = 1.0     # 完了がなくても最低この間隔で進捗を送る
EXTRACT_STUCK_SEC = 120.0    # 抽出がこの秒数まったく進まなければその窓を打ち切る
MAX_STALL_ABANDONS = 3       # 打ち切りがこの回数を超えたら残りは次回リトライに回す
MAX_WORKER_CRASHES = 20      # 1 回の更新で抽出プロセスを作り直す上限。残りは次回に回す
MAX_CONTENT_ERROR_CHARS = 512
_WORKER_CRASH_ERROR = "内容抽出プロセスが異常終了しました（このファイルが原因とみられます）"
CONTENT_RETRY_INITIAL_SEC = 30
CONTENT_RETRY_MAX_SEC = 3600
_MAX_EXTRACTION_THREADS = 16
FTS_OPTIMIZE_MIN = 500       # opt-in 時に FTS セグメントを統合する最小抽出件数
TEMP_FREE_RESERVE = 256 * 1024 * 1024
ROOT_SCAN_PIPELINE_CAP = 2  # writer を追い越して保持する走査スナップショット数の上限
# P1-a: 前回の走査開始時刻からこの秒数以内の mtime を持つディレクトリは、
# クイック更新の「既知」から外して必ず列挙し直す（同一タイムスタンプ粒度内の
# 二重変更の取りこぼし防止。FAT/一部NASの2秒粒度に、時計のずれの余裕を足した値）。
_QUICK_UPDATE_RACY_WINDOW_SECONDS = 10.0


def _quick_scan_meta_key(root_id: int) -> str:
    return f"quick_scan:{root_id}"


def _content_resume_meta_key(root_id: int) -> str:
    return f"content_resume:{root_id}"


def _scan_settings_fingerprint(search_settings: SearchSettings) -> str:
    """走査結果（どのエントリが索引に入るか）に影響する設定だけをまとめた文字列。
    これが前回と違えばクイック更新は使えない（省略したサブツリーに新しい規則を
    適用できないため）。並び順の違いだけで不一致にならないよう各リストは整列する。
    """
    return json.dumps(
        {
            "excluded_dirs": sorted(search_settings.excluded_dirs),
            "excluded_extensions": sorted(search_settings.excluded_extensions),
            "excluded_globs": sorted(search_settings.excluded_globs),
            "excluded_regexes": sorted(search_settings.excluded_regexes),
            "include_hidden": bool(search_settings.include_hidden),
        },
        sort_keys=True,
        ensure_ascii=False,
    )

# Python cannot forcibly stop a thread blocked inside extractor I/O.  Keep a
# process-wide cap across refreshes, and release each permit only when its
# worker really exits (including after an executor has been abandoned).
_EXTRACTION_THREAD_PERMITS = threading.BoundedSemaphore(_MAX_EXTRACTION_THREADS)

OnProgress = Callable[[dict], None]


def _file_hash(path: str, *, cancel: CancelToken | None = None) -> str | None:
    """任意の厳密更新検知用。読めないファイルは通常のmtime判定へ戻す。"""
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as stream:
            while chunk := stream.read(1024 * 1024):
                if cancel is not None and cancel.is_cancelled():
                    raise _ScanCancelledError
                digest.update(chunk)
                # 巨大ファイルの読み取りは許可を握ったまま長くかかる。進んでいることを
                # ゲートへ知らせ、固まった保持者と取り違えられないようにする（Q-38）。
                network_throttle.heartbeat()
    except OSError:
        logger.warning("内容ハッシュを取得できませんでした: %s", path)
        return None
    return digest.hexdigest()


def _gated_file_hash(
    path: str,
    *,
    gate: AdaptiveGate | None,
    cancel: CancelToken,
) -> str | None:
    """Hash one file while sharing its network host's admission budget."""
    if gate is None:
        return _file_hash(path, cancel=cancel)
    try:
        if not gate.acquire(should_stop=cancel.is_cancelled):
            raise _ScanCancelledError
    except GateUnresponsiveError:
        # 応答しない接続先では待ち続けない。読めなかった扱い（前回のハッシュを保つ）にする。
        logger.warning("ネットワーク先が応答しないため内容ハッシュを取得できませんでした: %s", path)
        return None
    started = time.monotonic()
    try:
        digest = _file_hash(path, cancel=cancel)
    except _ScanCancelledError:
        raise
    except Exception:
        gate.record_error()
        raise
    else:
        if digest is None:
            gate.record_error()
        else:
            gate.record_success(time.monotonic() - started)
        return digest
    finally:
        gate.release()


def _gated_extract_batch(
    items: list[tuple[int, str, str, float]],
    max_bytes: int,
    *,
    gate: AdaptiveGate,
    cancel: CancelToken,
    abandoned: threading.Event | None = None,
) -> list[tuple[int, float, str, str | None, str | None]]:
    """Extract one bounded task while retaining the host permit until it ends.

    Network roots intentionally use the daemon-thread executor for this path.
    The in-process gate can then cover the actual file I/O and still retain its
    permit if a worker becomes stuck, matching the existing cancellation and
    process-wide-capacity guarantees.

    ``abandoned`` is set when the executor running this task has been thrown
    away (a stalled window, `_extract_pass`).  Nobody reads this task's result
    any more, so a task still waiting for the gate must leave instead of
    holding one of the process-wide extraction threads forever (`Q-38`).
    """

    def should_stop() -> bool:
        return cancel.is_cancelled() or (abandoned is not None and abandoned.is_set())

    try:
        if not gate.acquire(should_stop=should_stop):
            return []
    except GateUnresponsiveError:
        # 応答しない接続先は待たずに失敗として記録する（次回更新で再試行される）。
        return [
            (file_id, mtime, extractors.STATUS_FAILED, None, _HOST_UNRESPONSIVE_ERROR)
            for file_id, _path, _ext, mtime in items
        ]
    started = time.monotonic()
    try:
        results = extractors.extract_batch(items, max_bytes)
    except Exception:
        gate.record_error()
        raise
    else:
        if any(status == extractors.STATUS_FAILED for _id, _mtime, status, _text, _error in results):
            gate.record_error()
        else:
            gate.record_success(time.monotonic() - started)
        return results
    finally:
        gate.release()


_HOST_UNRESPONSIVE_ERROR = "ネットワーク先が応答しません（固まった読み取りが続いています）"


def _unresponsive_notice(root: str) -> str:
    """応答しない接続先を、利用者が次の行動を取れる形で伝える（Q-38）。"""
    return (
        f" ネットワーク先が応答していません（{root}）。接続を確認してください。"
        "固まった読み取りが終われば自動で回復し、終わらない場合はアプリの再起動が必要です。"
    )


def _bounded_content_error(error: object | None) -> str | None:
    """DBとUIを肥大化させず、抽出失敗の診断に十分な理由だけを残す。"""
    if error is None:
        return None
    text = " ".join(str(error).split())
    if not text:
        return None
    if len(text) <= MAX_CONTENT_ERROR_CHARS:
        return text
    return text[: MAX_CONTENT_ERROR_CHARS - 1] + "…"


def _complete_summaries(
    root_paths: list[str],
    summaries_by_root: dict[str, RootRefreshSummary],
    *,
    cancelled: bool,
) -> list[RootRefreshSummary]:
    """要求したルートの結果を、要求した順に返す（Q-41）。

    中止されていないのに結果の無いルートは、結果から消さずにエラーとして返す
    （不完全な結果を黙って隠さない。通常は起きない保険）。中止のときだけ、
    処理していないルートを返さない。UI が「中止により N フォルダは未処理」と出す。
    """
    results: list[RootRefreshSummary] = []
    for root in root_paths:
        summary = summaries_by_root.get(root)
        if summary is None:
            if cancelled:
                continue
            summary = RootRefreshSummary(
                root=root,
                status="error",
                message="このフォルダは処理されませんでした。もう一度、更新を実行してください。",
            )
        results.append(summary)
    return results


class _OptimizationCancelledError(Exception):
    """DB 最適化が安全な中断点で取り消された。"""


class _ScanCancelledError(Exception):
    """走査差分の反映が取り消され、トランザクションを戻す必要がある。"""


class _RemovalCancelledError(Exception):
    """索引削除が取り消され、トランザクションを戻す必要がある。"""


class _RelocationCancelledError(Exception):
    """索引の移動が取り消され、トランザクションを戻す必要がある。"""


class _ContentExtractionIncompleteError(RuntimeError):
    """内容抽出に未処理が残り、ルートを検索可能として公開できない。"""


def _path_identity(path: str) -> str:
    """このOSで同じ実体を指すパスの綴りをそろえる（区切りの違いと、Windows では大文字小文字）。

    文字数は変えない（`relocate_root` が先頭を文字数で置き換えるため、`casefold` は使わない）。
    """
    for sep in _DIRECT_CHILD_SEPARATORS[1:]:
        path = path.replace(sep, _DIRECT_CHILD_SEPARATORS[0])
    if _CASE_INSENSITIVE_PATHS:
        path = "".join(u if len(u := c.upper()) == 1 else c for c in path)
    return path


def _walked_spelling(root: str) -> str:
    """走査が `files.path` に書くルートの綴り（`os.path.normpath` と同じ。区切りの設定に従う）。"""
    return (ntpath if "\\" in _DIRECT_CHILD_SEPARATORS else posixpath).normpath(root)


def _is_below(child: str, parent: str) -> bool:
    """`child` が `parent` の配下か（区切り単位。`/ab` は `/a` の配下ではない）。"""
    separators = "".join(_DIRECT_CHILD_SEPARATORS)
    base = parent.rstrip(separators)
    return len(child.rstrip(separators)) > len(base) and _path_identity(
        child[: len(base) + 1]
    ) == _path_identity(base + separators[0])


def _entry_is_orphaned(path: str) -> bool:
    """`os.lstat` で実体を確認する（W4）。

    `FileNotFoundError` だけを「実体無し」と判定する。権限エラーなど
    それ以外の `OSError` は、読めないだけで実在する可能性があるため
    「存在する」扱いにし、不明を削除側へ倒さない。
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


class _ExtractionThreadCapacityError(RuntimeError):
    """以前に放棄した抽出threadがprocess-wide capacityを使い切っている。"""


class _DaemonThreadPoolExecutor(Executor):
    """停止不能I/OがあってもPython終了と後続更新を妨げないexecutor。"""

    def __init__(
        self,
        max_workers: int,
        *,
        thread_name_prefix: str,
        permits: threading.BoundedSemaphore | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be greater than 0")
        if permits is None:
            permits = _EXTRACTION_THREAD_PERMITS
        self._work_queue: queue.Queue = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._shutdown = False
        self._shutdown_signalled = False
        self._lock = threading.Lock()
        for index in range(max_workers):
            if not permits.acquire(blocking=False):
                break
            try:
                thread = threading.Thread(
                    target=self._worker_with_permit,
                    args=(permits,),
                    name=f"{thread_name_prefix}_{index}",
                    daemon=True,
                )
                thread.start()
            except BaseException:
                permits.release()
                # Workers that already started have not received any work yet.
                # Wake and join them so their permits are not stranded.
                self.shutdown(wait=True, cancel_futures=True)
                raise
            self._threads.append(thread)
        if not self._threads:
            raise _ExtractionThreadCapacityError(
                "daemon extraction thread capacity is exhausted"
            )
        if len(self._threads) < max_workers:
            logger.warning(
                "Started %d/%d daemon extraction workers; blocked prior workers "
                "still hold the process-wide capacity",
                len(self._threads),
                max_workers,
            )

    @property
    def worker_count(self) -> int:
        return len(self._threads)

    def submit(self, fn, /, *args, **kwargs) -> Future:
        with self._lock:
            if self._shutdown:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future = Future()
            self._work_queue.put((future, fn, args, kwargs))
            return future

    def _worker(self) -> None:
        while True:
            work = self._work_queue.get()
            if work is None:
                return
            future, fn, args, kwargs = work
            if not future.set_running_or_notify_cancel():
                continue
            try:
                result = fn(*args, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - Futureへ伝播してworkerを維持する
                future.set_exception(exc)
            else:
                future.set_result(result)

    def _worker_with_permit(self, permits: threading.BoundedSemaphore) -> None:
        try:
            self._worker()
        finally:
            permits.release()

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            self._shutdown = True
            if cancel_futures:
                while True:
                    try:
                        work = self._work_queue.get_nowait()
                    except queue.Empty:
                        break
                    if work is not None:
                        work[0].cancel()
            if not self._shutdown_signalled:
                for _thread in self._threads:
                    self._work_queue.put(None)
                self._shutdown_signalled = True
        if wait:
            for thread in self._threads:
                thread.join()


@dataclass(slots=True)
class RootRefreshSummary:
    root: str
    status: str  # done / cancelled / error
    file_count: int = 0
    extracted: int = 0
    error_count: int = 0  # 走査中に開けなかったフォルダ数
    skipped_count: int = 0  # P1-a: クイック更新でmtime不変のため列挙しなかったフォルダ数
    content_complete: bool = True  # 内容索引を最後まで処理できたか
    elapsed_sec: float = 0.0
    message: str = ""


class _KnownDirs(NamedTuple):
    """クイック更新が、前回までの索引から読み込むディレクトリの情報（R4、`Q-40`）。"""

    # 前回の走査開始から窓の幅より古い mtime を持つ、省略してよいディレクトリ → mtime。
    mtimes: dict[str, float]
    # 前回までに索引したすべてのディレクトリ（窓の内側のものを含む）。
    paths: list[str]


@dataclass(slots=True)
class _ScanSnapshot:
    """1 ルート分の走査結果をディスクに退避した、writer への入力。"""

    root: str
    path: Path
    file_count: int
    dirs: int
    error_count: int
    status: str  # done / cancelled / error
    # P1-a: クイック更新でmtime不変のため列挙しなかったディレクトリの数。
    skipped_count: int = 0
    # P1-a: この走査の開始時刻と、走査に影響する設定のフィンガープリント。
    # 公開時に meta へ保存し、次回のクイック更新の可否判定に使う。
    scan_started_at: float = 0.0
    scan_fingerprint: str = ""
    # Q-38: 接続先が応答せず読めなかったフォルダ・項目の数（error_count の内数）。
    unresponsive_count: int = 0
    # ハッシュ検証で内容ハッシュを計算できなかったファイルの数（通知だけに使う）。
    hash_failed_count: int = 0


class _RefreshOperationLock:
    """OS releases this advisory lock if a second Nodivra process crashes."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path.with_name(f"{db_path.name}.refresh.lock")
        self._stream = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open("a+b")
        try:
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            return False
        self._stream = stream
        return True

    def release(self) -> None:
        if self._stream is None:
            return
        try:
            self._stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
        finally:
            self._stream.close()
            self._stream = None


class Indexer:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        # 孤児削除の本実行で、利用者が確認ダイアログで見た件数（dry-run の結果）。
        # None なら上限なし。設定すると、この件数を超える削除は、超えるバッチを
        # 消さずに止まる（`remove_orphans` の「安全策」を参照）。操作ごとに作られる
        # インスタンスの属性にして、`remove_orphans` の呼び出しシグネチャは保つ。
        self.confirmed_orphans: int | None = None

    @contextlib.contextmanager
    def _held_operation_lock(self) -> Iterator[None]:
        """他のNodivraプロセスと更新・削除・最適化を排他する（`refresh()`と共有）。

        `refresh()`とは異なりルート単位のエラー結果を返す形を持たないため、
        取得できない場合は例外を送出する。呼び出し元のワーカーは既存の
        汎用except節でこれを拾い、そのままエラーダイアログへ表示する。
        """
        operation_lock = _RefreshOperationLock(self.db_path)
        if not operation_lock.acquire():
            logger.warning(
                "Index operation skipped because another process holds %s", operation_lock.path
            )
            raise RuntimeError(
                "別のNodivraがインデックスを更新・削除・最適化中です。完了後に再実行してください。"
            )
        try:
            yield
        finally:
            operation_lock.release()

    def refresh(
        self,
        root_paths: list[str],
        search_settings: SearchSettings,
        index_settings: IndexSettings,
        *,
        content_enabled: bool,
        cancel: CancelToken,
        on_progress: OnProgress,
    ) -> list[RootRefreshSummary]:
        # ルート数に関係なく同じdisk-snapshot/single-writer経路を使う。
        # 差分・タグ・ハッシュ照合の意味を一貫させるためである。
        if not root_paths:
            return []
        operation_lock = _RefreshOperationLock(self.db_path)
        if not operation_lock.acquire():
            message = "別のNodivraがインデックス更新中です。完了後に再実行してください。"
            logger.warning("Index refresh skipped because another process holds %s", operation_lock.path)
            return [RootRefreshSummary(root=root, status="error", message=message) for root in root_paths]
        try:
            return self._refresh_pipeline(
                root_paths,
                search_settings,
                index_settings,
                content_enabled=content_enabled,
                cancel=cancel,
                on_progress=on_progress,
            )
        finally:
            operation_lock.release()

    def _refresh_pipeline(
        self,
        root_paths: list[str],
        search_settings: SearchSettings,
        index_settings: IndexSettings,
        *,
        content_enabled: bool,
        cancel: CancelToken,
        on_progress: OnProgress,
    ) -> list[RootRefreshSummary]:
        """複数ルートを bounded scan -> single writer で更新する。"""
        if not root_paths:
            return []
        root_workers = min(ROOT_SCAN_PIPELINE_CAP, len(root_paths), max(1, index_settings.scan_workers))
        per_root_workers = max(1, index_settings.scan_workers // root_workers)
        pending: dict[Future, str] = {}
        next_root = 0
        snapshots: list[_ScanSnapshot] = []
        summaries_by_root: dict[str, RootRefreshSummary] = {}
        # ハッシュ検証は「時刻が信用できない媒体で、mtime/サイズ不変の内容差し替えを
        # 拾う」ための設定。クイック更新は配下を読まずに済ませる仕組みなので両立せず、
        # ハッシュ検証が有効な間はクイック更新を使わない。
        quick_update = index_settings.quick_update and not index_settings.verify_content_hashes

        def submit_next(pool: ThreadPoolExecutor) -> bool:
            nonlocal next_root
            if next_root >= len(root_paths) or cancel.is_cancelled():
                return False
            root = root_paths[next_root]
            next_root += 1
            # ルートの走査を投入する直前に読み込み、Future と一緒に寿命が尽きるように
            # する（全ルート分を更新の最初から最後まで抱え込まない）。
            known_dirs = self._load_known_dirs(root, search_settings) if quick_update else None
            future = pool.submit(
                self._scan_to_snapshot,
                root,
                search_settings,
                per_root_workers,
                index_settings.verify_content_hashes,
                cancel,
                on_progress,
                known_dirs.mtimes if known_dirs is not None else None,
                known_dirs.paths if known_dirs is not None else None,
            )
            pending[future] = root
            return True

        try:
            with ThreadPoolExecutor(max_workers=root_workers, thread_name_prefix="nodivra-scan") as pool:
                for _ in range(root_workers):
                    submit_next(pool)
                while pending:
                    done, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for future in done:
                        root = pending.pop(future)
                        try:
                            snapshot = future.result()
                        except Exception as exc:  # noqa: BLE001
                            logger.exception("Pipeline scan failed: %s", root)
                            summaries_by_root[root] = RootRefreshSummary(
                                root=root, status="error", message=str(exc)
                            )
                            # 次のルートの投入は、書き込みが終わったときにしか行わない。失敗した
                            # ルートは書き込まれないので、ここで投入しないと、同時に走る走査が
                            # すべて失敗したとき、未投入のルートが走査も報告もされずに消える（Q-41）。
                            submit_next(pool)
                        else:
                            snapshots.append(snapshot)

                    # writer は常に main refresh thread だけ。先行スナップショットを
                    # 1 件ずつ消費してから次の root を投入し、保持数を bounded にする。
                    while snapshots:
                        snapshot = snapshots.pop(0)
                        summaries_by_root[snapshot.root] = self._refresh_snapshot(
                            snapshot,
                            index_settings,
                            content_enabled=content_enabled,
                            cancel=cancel,
                            on_progress=on_progress,
                        )
                        with contextlib.suppress(OSError):
                            snapshot.path.unlink()
                        if cancel.is_cancelled():
                            break
                        submit_next(pool)
                    if cancel.is_cancelled():
                        break
        finally:
            for snapshot in snapshots:
                with contextlib.suppress(OSError):
                    snapshot.path.unlink()
            # cancel 後も ThreadPoolExecutor の context manager は走査workerの終了を待つ。
            # その間に作成済みだが writer へ渡さなかった snapshot を必ず回収する。
            for future in pending:
                future.cancel()
            for future in pending:
                if future.cancelled():
                    continue
                with contextlib.suppress(Exception):
                    future.result().path.unlink()

        return _complete_summaries(root_paths, summaries_by_root, cancelled=cancel.is_cancelled())

    def _load_known_dirs(self, root: str, search_settings: SearchSettings) -> _KnownDirs | None:
        """P1-a: クイック更新のために、ルートの既知ディレクトリだけを読み込む。
        返すのは (1) 前回の走査開始から窓の幅（下記）より古い mtime を持つ、省略してよい
        ディレクトリの mtime の表と、(2) 前回までに索引したすべてのディレクトリのパス
        （窓の内側のものを含む。省略した親の直下の子を、窓の内側でも必ず見に行くため。
        R4、`Q-40`）。ファイル本体は一切読まないため、メモリ使用量はディレクトリ数に
        比例し、ファイル総数には依存しない（POLICYの「索引規模に比例してメモリを
        線形に伸ばさない」との兼ね合いで、ディレクトリ数だけに限定した意図的な
        妥協）。読み取り専用の接続をここだけで使い、本体DBへのアクセスを
        「single writer」の原則の外で一度だけ行う。

        次のいずれかに当てはまるルートは None を返し、通常の完全走査にする:
        - 前回の走査が不完全（`scan_partial=1`）: 開けなかったディレクトリも
          行と mtime を持っているため、そのまま既知扱いにすると mtime 不変の
          限り永久に省略され、しかも `scan_partial` が晴れてしまう。
        - 前回の走査時の設定（除外・隠しファイル）と今回の設定が違う: 省略した
          サブツリーには新しい除外規則が適用されず、外した除外規則で新たに
          対象になるものも発見されない。
        - 前回の走査記録（`meta`）が無い（この機能より前に索引したルート）。

        さらに、前回の走査開始時刻から `_QUICK_UPDATE_RACY_WINDOW_SECONDS`
        以内の mtime を持つディレクトリは既知に含めない。走査がディレクトリを
        読んだ直後、同じタイムスタンプ粒度（FAT/一部NASでは1〜2秒）の中で
        もう一度変更されると mtime が変わらず、以後ずっと省略されてしまうため
        （git の racily-clean と同じ問題）。時計のずれ（NAS側が遅れている
        場合）まで完全には補えないので、余裕をもった窓幅にしている。
        """
        if not self.db_path.exists():
            return None
        conn = open_connection(self.db_path)
        try:
            row = conn.execute("SELECT root_id, scan_partial FROM roots WHERE path=?", (root,)).fetchone()
            if row is None or int(row["scan_partial"] or 0):
                return None
            root_id = row["root_id"]
            meta = conn.execute(
                "SELECT value FROM meta WHERE key=?", (_quick_scan_meta_key(root_id),)
            ).fetchone()
            if meta is None:
                return None
            try:
                state = json.loads(meta["value"])
                started_at = float(state["started_at"])
                fingerprint = str(state["fingerprint"])
            except (ValueError, TypeError, KeyError):
                return None
            if fingerprint != _scan_settings_fingerprint(search_settings):
                logger.info("Quick update disabled for %s: scan settings changed since the last scan", root)
                return None
            cutoff = started_at - _QUICK_UPDATE_RACY_WINDOW_SECONDS
            paths: list[str] = []
            mtimes: dict[str, float] = {}
            for r in conn.execute("SELECT path, mtime FROM files WHERE root_id=? AND is_dir=1", (root_id,)):
                paths.append(r["path"])
                if r["mtime"] < cutoff:
                    mtimes[r["path"]] = r["mtime"]
            return _KnownDirs(mtimes=mtimes, paths=paths)
        finally:
            conn.close()

    def _scan_to_snapshot(
        self,
        root: str,
        search_settings: SearchSettings,
        workers: int,
        verify_content_hashes: bool,
        cancel: CancelToken,
        on_progress: OnProgress,
        known_dir_mtimes: dict[str, float] | None = None,
        known_dir_paths: list[str] | None = None,
    ) -> _ScanSnapshot:
        """走査結果だけをディスク上のSQLiteへ書く。Nodivra本体DBには触れない。

        `known_dir_mtimes`（P1-a）を渡すと、呼び出し元が事前に本体DBから
        読み込んだ「そのルートの既知ディレクトリ→mtime」の対応を使って、
        `iter_scan_batches` がmtime不変のディレクトリを丸ごと省略できる
        （本体DBへのアクセスはこのメソッドの外、パイプライン側で完結させ、
        「本体DBには触れない」という既存の役割分担は保つ）。
        """
        with tempfile.NamedTemporaryFile(prefix="nodivra-scan-", suffix=".sqlite", delete=False) as tmp:
            snapshot_path = Path(tmp.name)
        conn = sqlite3.connect(snapshot_path)
        # P3（D-55）: このファイルは(1)本体DBとは
        # 別ファイルで、(2)例外時は必ずclose()後にunlink()され、(3)プロセスが落ちて
        # 残っても一時ファイル名のため次回は使われず、(4)中断（_ScanCancelledError）
        # でも呼び出し元がpath.unlink()で捨てる。壊れ方が変わっても利用者データ・
        # 本体索引には一切影響しないため、rollback journalもfsyncも要らない。
        # MEMORYではなくOFFにする（W8の実験でMEMORYはRSSを押し上げた。本体DB
        # （storage.db.open_connection、WAL+NORMAL）のPRAGMAは変更しない）。
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        total = dirs = errors = skipped = unresponsive = hash_failed = 0
        scan_fingerprint = _scan_settings_fingerprint(search_settings)
        scan_started_at = time.time()
        last_progress = time.monotonic()
        hash_executor: Executor | None = None
        hash_executor_discarded = False
        # P6: flush（一時SQLiteへの書き込み、有効時はcontent hash待ちを含む）
        # に費やした時間を直接計測する。flush() 呼び出しの外側（下の
        # "outside_flush"）は「消費者（このループ）がflush()の外にいた時間」
        # であって、その間ずっと生産者（iter_scan_batchesのバックグラウンド
        # worker）が実際に走査で忙しかったとは限らない（レビュー指摘）。
        # flush()はresult_queueを消費しないため、その間もqueueの容量分だけ
        # workerは走査を進められる。queueが埋まった後は producer も止まる
        # ため、flush()が長くなるほど"outside_flush"に占める本当の待ち
        # （walk）の割合は高くなるが、厳密な生産者側の走査時間ではない。
        # 生産者側で直接計測するにはwalker.py側への計装が要り、この
        # 計測基盤（P6）のスコープを超えるため、ここでは行わない。
        scan_loop_started = time.monotonic()
        flush_seconds = 0.0
        try:
            on_progress(
                {"phase": "scan", "root": root, "dirs": 0, "files": 0,
                 "current": "走査を開始中...", "queued_roots": 0}
            )
            conn.execute(
                "CREATE TABLE entries (path TEXT PRIMARY KEY, name_lower TEXT NOT NULL, "
                "ext TEXT NOT NULL, size INTEGER NOT NULL, mtime REAL NOT NULL, "
                "is_dir INTEGER NOT NULL, content_hash TEXT) WITHOUT ROWID"
            )
            conn.execute("CREATE TABLE errors (path TEXT PRIMARY KEY) WITHOUT ROWID")
            conn.execute("CREATE TABLE skipped (path TEXT PRIMARY KEY) WITHOUT ROWID")
            buffer: list[FileHit] = []
            hash_gate = network_throttle.get_gate(root) if verify_content_hashes else None
            if verify_content_hashes:
                # 読み取りがネットワークI/Oなどで停止しても、キャンセル時に走査
                # workerを待たせない。抽出と同じ process-wide 枠で増殖も防ぐ。
                hash_executor = _DaemonThreadPoolExecutor(
                    max(1, min(workers, _MAX_EXTRACTION_THREADS)),
                    thread_name_prefix="content-hash",
                )

            def flush() -> None:
                nonlocal buffer, errors, total, flush_seconds, hash_failed
                if not buffer:
                    return
                flush_started = time.monotonic()
                try:
                    hashes: dict[str, str | None] = {}
                    if hash_executor is not None:
                        pending = {
                            hash_executor.submit(
                                _gated_file_hash,
                                file.path,
                                gate=hash_gate,
                                cancel=cancel,
                            ): file.path
                            for file in buffer
                            if not file.is_dir
                        }
                        while pending:
                            if cancel.is_cancelled():
                                raise _ScanCancelledError
                            done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                            for future in done:
                                path = pending.pop(future)
                                hashes[path] = future.result()
                        # 読めない・応答なしは None。走査の失敗ではないので error_count とは別に数える。
                        hash_failed += sum(digest is None for digest in hashes.values())
                    if cancel.is_cancelled():
                        raise _ScanCancelledError
                    insert_sql = (
                        "INSERT INTO entries(path, name_lower, ext, size, mtime, is_dir, content_hash) "
                        "VALUES(?, ?, ?, ?, ?, ?, ?) ON CONFLICT(path) DO UPDATE SET "
                        "name_lower=excluded.name_lower, ext=excluded.ext, size=excluded.size, "
                        "mtime=excluded.mtime, is_dir=excluded.is_dir, content_hash=excluded.content_hash"
                    )
                    rows = [
                        (
                            f.path, normalize_text(f.name), f.ext, f.size, f.mtime, int(f.is_dir),
                            hashes.get(f.path) if not f.is_dir else None,
                        )
                        for f in buffer
                    ]
                    try:
                        conn.executemany(insert_sql, rows)
                    except UnicodeEncodeError:
                        # P7: Windowsのファイル名は対にならないUTF-16サロゲートを
                        # 含み得る（孤立サロゲート）。sqlite3はバインド時にそれを
                        # UnicodeEncodeErrorとして拒否するため、バッチ全体では
                        # なく1件ずつ再試行し、実際に壊れている行だけを切り離す。
                        # 名前が壊れている以上、この行はどのみち以前の走査でも
                        # 索引に入れられたことが無いはずなので、削除保護
                        # （`errors`テーブルへの記録）は不要。件数だけ数えて、
                        # 他フォルダと同様に「今回は完全に反映できなかった」
                        # 通知（`error_count`）と保守的な削除判定へ反映する。
                        for row in rows:
                            try:
                                conn.execute(insert_sql, row)
                            except UnicodeEncodeError:
                                errors += 1
                                # `total`は`iter_scan_batches`が見つけた件数を
                                # そのまま積んでおり、書き込めなかった行を含んで
                                # しまう。`RootRefreshSummary.file_count`（＝
                                # `snapshot.file_count`＝`total`）が実際に索引に
                                # 入った件数より多く見えないよう、ここで差し引く。
                                total -= 1
                                logger.warning(
                                    "Skipping an entry with an unencodable name: %r", row[0],
                                )
                    if cancel.is_cancelled():
                        raise _ScanCancelledError
                    conn.commit()
                    _ensure_temp_capacity(conn, location=snapshot_path)
                    buffer = []
                finally:
                    flush_seconds += time.monotonic() - flush_started

            for batch in iter_scan_batches(
                [root],
                excluded_dirs=search_settings.excluded_dirs,
                excluded_extensions=search_settings.excluded_extensions,
                excluded_globs=search_settings.excluded_globs,
                excluded_regexes=search_settings.excluded_regexes,
                include_hidden=search_settings.include_hidden,
                workers=workers,
                cancel=cancel,
                known_dir_mtimes=known_dir_mtimes,
                known_dir_paths=known_dir_paths,
            ):
                dirs += batch.dir_count
                errors += batch.error_count
                if batch.unresponsive:
                    unresponsive += batch.error_count
                if batch.error_paths:
                    conn.executemany(
                        "INSERT OR IGNORE INTO errors(path) VALUES(?)",
                        [(path,) for path in batch.error_paths],
                    )
                if batch.skipped_paths:
                    skipped += len(batch.skipped_paths)
                    conn.executemany(
                        "INSERT OR IGNORE INTO skipped(path) VALUES(?)",
                        [(path,) for path in batch.skipped_paths],
                    )
                total += len(batch.files)
                buffer.extend(batch.files)
                if len(buffer) >= FILE_BATCH:
                    flush()
                now = time.monotonic()
                if now - last_progress >= PROGRESS_INTERVAL:
                    on_progress(
                        {"phase": "scan", "root": root, "dirs": dirs, "files": total,
                         "current": batch.dir_path, "queued_roots": 0}
                    )
                    last_progress = now
            flush()
            status = "cancelled" if cancel.is_cancelled() else ("error" if errors and total == 0 else "done")
            scan_loop_seconds = time.monotonic() - scan_loop_started
            # "outside_flush"は生産者側の純粋な走査時間ではない（上のコメント
            # 参照）。flush()呼び出しの間も、result_queueに空きがある限り
            # バックグラウンドworkerは走査を進められるため、厳密にはこの値の
            # 一部にflush()と重なった生産者側の作業が含まれ得る。
            outside_flush_seconds = max(0.0, scan_loop_seconds - flush_seconds)
            logger.info(
                "P6 scan phase timing root=%r files=%d dirs=%d "
                "outside_flush=%.3fs flush=%.3fs total=%.3fs",
                root, total, dirs, outside_flush_seconds, flush_seconds, scan_loop_seconds,
            )
            on_progress(
                {"phase": "scan", "root": root, "dirs": dirs, "files": total,
                 "current": "走査を完了しました", "queued_roots": 0}
            )
            return _ScanSnapshot(
                root, snapshot_path, total, dirs, errors, status, skipped,
                scan_started_at=scan_started_at, scan_fingerprint=scan_fingerprint,
                unresponsive_count=unresponsive, hash_failed_count=hash_failed,
            )
        except _ScanCancelledError:
            return _ScanSnapshot(
                root, snapshot_path, total, dirs, errors, "cancelled", skipped,
                scan_started_at=scan_started_at, scan_fingerprint=scan_fingerprint,
                unresponsive_count=unresponsive,
            )
        except Exception:
            if hash_executor is not None:
                self._discard_executor(hash_executor)
                hash_executor_discarded = True
            # Windowsでは開いたSQLiteファイルを削除できないため、先にcloseする。
            conn.close()
            conn = None
            with contextlib.suppress(OSError):
                snapshot_path.unlink()
            raise
        finally:
            if hash_executor is not None and not hash_executor_discarded:
                if cancel.is_cancelled():
                    self._discard_executor(hash_executor)
                else:
                    hash_executor.shutdown(wait=True, cancel_futures=True)
            if conn is not None:
                conn.close()

    def _refresh_snapshot(
        self,
        snapshot: _ScanSnapshot,
        index_settings: IndexSettings,
        *,
        content_enabled: bool,
        cancel: CancelToken,
        on_progress: OnProgress,
    ) -> RootRefreshSummary:
        """single writer が 1 個の走査スナップショットを公開・内容索引する。"""
        started = time.monotonic()
        if snapshot.status != "done":
            message = (
                "走査を中断しました（インデックスは前回の状態のままです）"
                if snapshot.status == "cancelled"
                else "フォルダを開けなかったため、前回のインデックスを変更しませんでした。"
            )
            if snapshot.unresponsive_count:
                message += _unresponsive_notice(snapshot.root)
            return RootRefreshSummary(
                root=snapshot.root,
                status=snapshot.status,
                file_count=snapshot.file_count,
                error_count=snapshot.error_count,
                elapsed_sec=time.monotonic() - started,
                message=message,
            )

        conn = open_connection(self.db_path)
        root_id: int | None = None
        scan_applied = False
        try:
            # 反映処理（TEMP VIEW 経由の集合演算・将来 P1 で足す保護用 TEMP TABLE）が
            # 規模に比例する中間データを作っても Python 側のメモリを圧迫しないよう、
            # open_connection() の既定（temp_store=MEMORY）をこの接続だけ FILE へ
            # 上書きする（POLICY: 索引規模に比例して Python メモリを線形に伸ばさない）。
            conn.execute("PRAGMA temp_store=FILE")
            _ensure_temp_capacity(conn, location=snapshot.path)
            row = conn.execute("SELECT root_id FROM roots WHERE path=?", (snapshot.root,)).fetchone()
            if row is None:
                root_id = conn.execute("INSERT INTO roots(path) VALUES(?)", (snapshot.root,)).lastrowid
            else:
                root_id = row["root_id"]
            conn.commit()
            # P5: 以前はここで `scan_snapshot.entries`/`.errors`/`.skipped` を丸ごと
            # `scan_entries`/`scan_error_paths`/`scan_skipped_paths` という TEMP TABLE
            # へコピーしてから DETACH し、反映フェーズ（_apply_scan_entries）はその
            # コピーだけを見ていた。3回実体化（一時ファイル→TEMPコピー→files）の
            # うち中間の1回を削るため、ATTACH したまま反映フェーズが終わるまで持ち、
            # コピーの代わりに同名の TEMP VIEW を張って ATTACH 先を直接参照させる。
            # `_write_scan_entries_in_batches` / `_apply_scan_entries` は
            # `scan_entries`/`scan_error_paths`/`scan_skipped_paths` という名前だけを
            # 見ており、それが TABLE か VIEW かは区別しないため、両者のSQLは変更不要。
            # `path` の WITHOUT ROWID 主キーはビュー越しでも flatten されて
            # 索引探索のまま使われる（`EXPLAIN QUERY PLAN` で確認済み）。
            attached = False
            try:
                if cancel.is_cancelled():
                    raise _ScanCancelledError
                conn.execute("ATTACH DATABASE ? AS scan_snapshot", (str(snapshot.path),))
                attached = True
                conn.execute(
                    "CREATE TEMP VIEW scan_entries AS "
                    "SELECT path, name_lower, ext, size, mtime, is_dir, content_hash "
                    "FROM scan_snapshot.entries"
                )
                conn.execute(
                    "CREATE TEMP VIEW scan_error_paths AS SELECT path FROM scan_snapshot.errors"
                )
                conn.execute(
                    "CREATE TEMP VIEW scan_skipped_paths AS SELECT path FROM scan_snapshot.skipped"
                )
                # P6: P5でATTACH先を直接参照するVIEWへ変わったため、以前あった
                # 「本体DBへのコピー」区間そのものが無くなった。このフェーズを
                # 計測するログ行は削除済み（区間が実在しないものは計測しない）。
                status = self._apply_scan_entries(
                    conn, snapshot.root, root_id, snapshot.file_count, snapshot.dirs,
                    snapshot.error_count, snapshot.skipped_count, cancel, on_progress,
                    verify_content_hashes=index_settings.verify_content_hashes,
                    quick_scan_state=(snapshot.scan_fingerprint, snapshot.scan_started_at),
                )
            except _ScanCancelledError:
                conn.rollback()
                return RootRefreshSummary(
                    root=snapshot.root, status="cancelled", file_count=snapshot.file_count,
                    error_count=snapshot.error_count, elapsed_sec=time.monotonic() - started,
                    message="走査結果の反映を中断しました（インデックスは前回の状態のままです）",
                )
            except sqlite3.OperationalError as exc:
                conn.rollback()
                if cancel.is_cancelled() or "interrupt" in str(exc).lower():
                    return RootRefreshSummary(
                        root=snapshot.root, status="cancelled", file_count=snapshot.file_count,
                        error_count=snapshot.error_count, elapsed_sec=time.monotonic() - started,
                        message="走査結果の反映を中断しました（インデックスは前回の状態のままです）",
                    )
                raise
            finally:
                if attached:
                    # VIEW はATTACH先を参照しているため、DETACH前に必ず落とす。
                    # `_apply_scan_entries` 側が成功・失敗いずれでも既にcommit/
                    # rollback済みなので、ここでのDETACHは安全（未コミットの
                    # 変更が残っていると "database is locked" になる）。
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("DROP VIEW IF EXISTS scan_entries")
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("DROP VIEW IF EXISTS scan_error_paths")
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("DROP VIEW IF EXISTS scan_skipped_paths")
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("DETACH DATABASE scan_snapshot")

            if status != "done":
                return RootRefreshSummary(
                    root=snapshot.root, status=status, file_count=snapshot.file_count,
                    error_count=snapshot.error_count, elapsed_sec=time.monotonic() - started,
                    message="走査結果の反映を中断しました（インデックスは前回の状態のままです）",
                )
            scan_applied = True
            # 走査の件数（snapshot.file_count）は省略したサブツリーの既存ファイルを
            # 含まないため、公開済みの実数を読み直して報告する。
            published_row = conn.execute(
                "SELECT file_count FROM roots WHERE root_id=?", (root_id,)
            ).fetchone()
            published_file_count = int(published_row["file_count"]) if published_row else snapshot.file_count
            extracted = 0
            content_complete = True
            # 意図的に本文を消したルートと、内容索引を作ったルートを区別する。
            # 前者で内容検索を許可すると、利用者には空結果の理由が分からない。
            content_available = content_enabled and bool(index_settings.content_extensions)
            content_started = time.monotonic()
            if content_enabled and not cancel.is_cancelled():
                try:
                    extracted = self._content_phase(
                        conn, snapshot.root, root_id, index_settings, cancel, on_progress
                    )
                except _ContentExtractionIncompleteError:
                    content_complete = False
            elif not content_enabled and not cancel.is_cancelled():
                self._clear_root_content(conn, root_id, cancel)
                content_complete = False
            logger.info(
                "P6 content phase timing root=%r extracted=%d content=%.3fs",
                snapshot.root, extracted, time.monotonic() - content_started,
            )

            if cancel.is_cancelled():
                content_complete = False
            conn.execute(
                "UPDATE roots SET content_complete=?, content_available=? WHERE root_id=?",
                (int(content_complete), int(content_available), root_id),
            )
            conn.commit()
            status = "cancelled" if cancel.is_cancelled() else "done"
            # 各不完全さは独立して起こる。elif で繋ぐと、後段の通知が
            # 前段に隠されて消える（例: 未タグ警告が読めないフォルダの報告を潰す）。
            notices = []
            if status == "cancelled":
                notices.append("ファイル一覧の反映後に中断しました（内容索引は次回更新で再試行されます）")
            elif content_enabled and not content_complete:
                # 意図してオフにした場合は未処理ではない（状態表示で「無効」と示す）。
                notices.append(
                    "内容索引に未処理が残りました（内容検索の結果は不完全な可能性があります）"
                )
            if self._has_untagged_files(conn, root_id):
                # 中止後も未タグ行が残るため、完了時だけでなく常に知らせる。
                # POLICY「不完全な検索結果を黙って隠さない」。
                notices.append(
                    "タグの補完に未処理が残りました（タグ絞り込みの結果は不完全な可能性があります）"
                )
            if snapshot.error_count:
                # フォルダを開けなかった場合に加え、ファイル名が壊れていて
                # 索引へ反映できなかった場合（P7）もここに含まれる。
                notices.append(
                    f"{snapshot.error_count:,} 個のフォルダまたは項目を読み取れませんでした"
                    "（削除の反映は次回に持ち越します）"
                )
            if snapshot.unresponsive_count:
                notices.append(_unresponsive_notice(snapshot.root).strip())
            if snapshot.hash_failed_count:
                notices.append(
                    f"内容ハッシュを計算できなかったファイルが {snapshot.hash_failed_count:,} 件"
                    "あります（読み取れないか、接続先が応答していません。今回は更新日時と"
                    "サイズだけで変更を判定しました）"
                )
            if snapshot.skipped_count:
                notices.append(
                    f"クイック更新: {snapshot.skipped_count:,} 個のフォルダは前回から"
                    "更新日時が変わっていないため再走査を省略しました"
                    "（内容だけの書き換えは検知されません）"
                )
            message = " / ".join(notices)
            return RootRefreshSummary(
                root=snapshot.root, status=status, file_count=published_file_count,
                extracted=extracted, error_count=snapshot.error_count,
                skipped_count=snapshot.skipped_count,
                content_complete=content_complete, elapsed_sec=time.monotonic() - started,
                message=message,
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Pipeline writer failed: %s", snapshot.root)
            if root_id is not None and scan_applied:
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
                    conn.execute(
                        "UPDATE roots SET content_complete=0, content_available=0 WHERE root_id=?",
                        (root_id,),
                    )
                    conn.commit()
            if scan_applied:
                # 一覧は公開済み。file_count=0 / content_complete=True の既定で
                # 返すと「何も反映していない」と読め、DBの実態とも食い違う。
                return RootRefreshSummary(
                    root=snapshot.root, status="error", file_count=snapshot.file_count,
                    error_count=snapshot.error_count, content_complete=False,
                    elapsed_sec=time.monotonic() - started,
                    message=f"{exc}（ファイル一覧は反映済みです）",
                )
            return RootRefreshSummary(root=snapshot.root, status="error", message=str(exc))
        finally:
            conn.close()

    @staticmethod
    def _has_untagged_files(conn, root_id: int) -> bool:
        """未タグ行が残っているか。`idx_files_tag_backfill` で定数時間に近い。

        ロック・ビジー・中断のような一過性の失敗は判定不能なので、
        False（=問題なし）へ丸めず不完全側に倒す。
        一方、破損などの非一過性エラーは通知に格下げせずそのまま送出し、
        既存の更新エラー経路で扱う（完了扱いにしてはいけない）。
        """
        try:
            row = conn.execute(
                "SELECT EXISTS(SELECT 1 FROM files "
                "WHERE root_id=? AND is_dir=0 AND tags_initialized=0)",
                (root_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            logger.warning("Could not determine tag completeness for root_id=%s", root_id)
            return True
        return bool(row[0])

    def _clear_root_content(self, conn, root_id: int, cancel: CancelToken) -> bool:
        conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)
        try:
            conn.execute(
                "DELETE FROM contents WHERE file_id IN "
                "(SELECT file_id FROM files WHERE root_id=?)",
                (root_id,),
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.execute(
                "UPDATE files SET content_status=NULL, content_mtime=NULL, content_error=NULL, "
                "content_retry_at=NULL, content_failure_count=0 "
                "WHERE root_id=? "
                "AND (content_status IS NOT NULL OR content_mtime IS NOT NULL OR content_error IS NOT NULL)",
                (root_id,),
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.commit()
            return True
        except _ScanCancelledError:
            conn.rollback()
            return False
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if cancel.is_cancelled() or "interrupt" in str(exc).lower():
                return False
            raise
        finally:
            conn.set_progress_handler(None, 0)

    def _write_scan_entries_in_batches(
        self,
        conn,
        root: str,
        root_id: int,
        total: int,
        cancel: CancelToken,
        on_progress: OnProgress,
        *,
        verify_content_hashes: bool,
    ) -> None:
        """`scan_entries` を `files` へ反映する。`WRITE_BATCH` 件ずつ区切って
        進捗を刻む（W2）。中断してもコミットは全バッチ完了後の 1 回のみで、
        既存の「中断＝前回の状態のまま」という原子性は変わらない。

        `scan_entries` は WITHOUT ROWID・`path TEXT PRIMARY KEY` なので、
        整数の rowid ではなく `path` そのものをキーセットとして使う
        （主キー自体が B-tree なので、範囲検索に追加の索引は要らない）。
        バッチの上限は毎回 SELECT で取得した実際の最終行の path にするため、
        タグ補完（`D-29`/`D-30`）と違って「最終バッチだけ上限 NULL」の
        特別扱いが要らない。
        """
        v = int(verify_content_hashes)
        written = 0
        last_path = ""
        while True:
            if cancel.is_cancelled():
                raise _ScanCancelledError
            batch = conn.execute(
                "SELECT path FROM scan_entries WHERE path > ? ORDER BY path LIMIT ?",
                (last_path, WRITE_BATCH),
            ).fetchall()
            if not batch:
                return
            upper = str(batch[-1]["path"])
            conn.execute(
                """
                INSERT INTO files(root_id, path, name_lower, ext, size, mtime, is_dir, content_hash)
                SELECT ?, path, name_lower, ext, size, mtime, is_dir, content_hash FROM scan_entries
                WHERE path > ? AND path <= ?
                ON CONFLICT(root_id, path) DO UPDATE SET
                  name_lower=excluded.name_lower, ext=excluded.ext, size=excluded.size,
                  mtime=excluded.mtime, is_dir=excluded.is_dir,
                  content_hash=CASE WHEN ? AND excluded.content_hash IS NOT NULL
                    THEN excluded.content_hash ELSE files.content_hash END,
                  content_status=CASE WHEN files.mtime<>excluded.mtime OR files.size<>excluded.size
                    OR files.is_dir<>excluded.is_dir
                    OR (? AND excluded.content_hash IS NOT NULL
                        AND files.content_hash IS NOT excluded.content_hash)
                    THEN NULL ELSE files.content_status END,
                  content_mtime=CASE WHEN files.mtime<>excluded.mtime OR files.size<>excluded.size
                    OR files.is_dir<>excluded.is_dir
                    OR (? AND excluded.content_hash IS NOT NULL
                        AND files.content_hash IS NOT excluded.content_hash)
                    THEN NULL ELSE files.content_mtime END,
                  content_error=CASE WHEN files.mtime<>excluded.mtime OR files.size<>excluded.size
                    OR files.is_dir<>excluded.is_dir
                    OR (? AND excluded.content_hash IS NOT NULL
                        AND files.content_hash IS NOT excluded.content_hash)
                    THEN NULL ELSE files.content_error END,
                  content_retry_at=CASE WHEN files.mtime<>excluded.mtime OR files.size<>excluded.size
                    OR files.is_dir<>excluded.is_dir
                    OR (? AND excluded.content_hash IS NOT NULL
                        AND files.content_hash IS NOT excluded.content_hash)
                    THEN NULL ELSE files.content_retry_at END,
                  content_failure_count=CASE WHEN files.mtime<>excluded.mtime OR files.size<>excluded.size
                    OR files.is_dir<>excluded.is_dir
                    OR (? AND excluded.content_hash IS NOT NULL
                        AND files.content_hash IS NOT excluded.content_hash)
                    THEN 0 ELSE files.content_failure_count END
                WHERE files.name_lower<>excluded.name_lower OR files.ext<>excluded.ext
                   OR files.size<>excluded.size OR files.mtime<>excluded.mtime
                   OR files.is_dir<>excluded.is_dir
                   OR (? AND excluded.content_hash IS NOT NULL
                       AND files.content_hash IS NOT excluded.content_hash)
                """,
                (root_id, last_path, upper, v, v, v, v, v, v, v),
            )
            written += len(batch)
            last_path = upper
            if cancel.is_cancelled():
                raise _ScanCancelledError
            on_progress(
                {"phase": "write", "root": root, "done": written, "total": total,
                 "current": "ファイル一覧をDBへ反映中..."}
            )

    def _protect_scan_subtrees(self, conn, root_id: int, cancel: CancelToken) -> None:
        """走査で見えなかった行のfile_idを、TEMP表`scan_protected`へ集める（P1, `Q-36`、R4, `Q-40`）。

        - 走査失敗（`scan_error_paths`）: そのパス自身とサブツリー全体（`D-51`）。開けなかった
          ディレクトリの下は、何が残っているか分からないため。`files`の`(root_id, path)`
          自動索引の範囲検索（`path >= p||sep AND path < p||succ(sep)`。`sep`は`\\`と`/`の両方、
          `succ('\\')`は`']'`、`succ('/')`は`'0'`で、バイト順比較で「保護パスに区切りが続く行だけ」
          を正確に取る）で埋める。以前の、削除候補ごとに保護パスの表を`substr()`付き相関
          サブクエリでSCANする実装（削除候補×保護パス件数の二乗コスト）を避けられる。
        - クイック更新の省略（`scan_skipped_paths`）: そのパス自身と、**直下の行（親がちょうど
          そのパスの行）だけ**（R4、`D-59`）。省略したディレクトリの子ディレクトリは、窓の内側の
          ものも含めて必ず見に行かれる（walkerの`known_dir_paths`）ので、それぞれが省略（直下を
          保護）か再列挙（削除を反映）になる。サブツリー全体を守ると、省略した親の下の子で消した
          ファイルの行が、親のmtimeが変わるまで残り続けた。直下の行は、`files`の全行を 1 回
          読み、親のパスを求めて`scan_skipped_paths`の主キーで引く（線形）。

        呼び出し元がこのTEMP表への`NOT IN`で削除の補集合を取る。
        """
        conn.execute("CREATE TEMP TABLE scan_protected (file_id INTEGER PRIMARY KEY)")
        for source_table in ("scan_error_paths", "scan_skipped_paths"):
            conn.execute(
                "INSERT OR IGNORE INTO scan_protected(file_id) "
                f"SELECT f.file_id FROM {source_table} p "
                "JOIN files f ON f.root_id=? AND f.path=p.path",
                (root_id,),
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            if source_table == "scan_skipped_paths":
                # 走査失敗だけで省略が無い更新（権限の無いフォルダが 1 つあるだけ、など）では、
                # `files` の全行を読む直下の行の文を発行しない（行数に比例するコストを払わない）。
                if conn.execute("SELECT 1 FROM scan_skipped_paths LIMIT 1").fetchone() is not None:
                    self._protect_direct_children_of_skipped(conn, root_id)
            else:
                self._protect_subtrees_of(conn, root_id, source_table, cancel)
                if _CASE_INSENSITIVE_PATHS:
                    self._protect_case_variants_of_errors(conn, root_id, cancel)
            if cancel.is_cancelled():
                raise _ScanCancelledError

    @staticmethod
    def _protect_subtrees_of(conn, root_id: int, source_table: str, cancel: CancelToken) -> None:
        """`source_table` の各パスの配下（区切り `\\` と `/` の両方）を `scan_protected` へ入れる。

        ドライブ・共有・ファイルシステムのルート（`Z:\\`・`\\\\srv\\share\\`・`/`）は区切り付きで
        保存されているので、末尾の区切りを落としてから区切りを足す（二重にすると1件も一致しない）。
        落とすのはこのOSの区切りだけ（POSIXの末尾の`\\`は名前の一部）。
        """
        base = f"rtrim(p.path, '{''.join(_DIRECT_CHILD_SEPARATORS)}')"
        conn.execute(
            "INSERT OR IGNORE INTO scan_protected(file_id) "
            f"SELECT f.file_id FROM {source_table} p "
            "JOIN files f ON f.root_id=? "
            f"AND f.path>={base}||'\\' AND f.path<{base}||']'",
            (root_id,),
        )
        if cancel.is_cancelled():
            raise _ScanCancelledError
        conn.execute(
            "INSERT OR IGNORE INTO scan_protected(file_id) "
            f"SELECT f.file_id FROM {source_table} p "
            "JOIN files f ON f.root_id=? "
            f"AND f.path>={base}||'/' AND f.path<{base}||'0'",
            (root_id,),
        )

    def _protect_case_variants_of_errors(self, conn, root_id: int, cancel: CancelToken) -> None:
        """走査に失敗したパスと大文字小文字だけが違う既存行（とその配下）も守る（Q-33）。

        大文字小文字だけの改名（`Bad.txt`→`bad.txt`）と新表記の `stat()` 失敗が重なると、
        失敗パスは新表記で記録され、旧表記の行は `files.path`（BINARY 照合）の一致で守られずに
        削除されていた。Windows では両者は同じ実体なので、旧表記の行を守る。次の成功した走査で、
        P5 の改名引き継ぎ（`name_lower` で照合）が手動タグ・内容索引を新表記へ移す。

        失敗パスは通常ごく少数。失敗パスごとに `name_lower` が同じ行を
        `idx_files_root_dir_name` で引き、パス全体の `casefold()` が一致する行だけを採る。
        `casefold()` は NTFS の大文字小文字の対応より広い（`ß` と `SS` を同一視する）が、
        外れても行が次回まで残るだけで安全側である。失敗パスが無ければ何も発行しない。
        """
        errors = [str(row[0]) for row in conn.execute("SELECT path FROM scan_error_paths")]
        if not errors:
            return
        variants: set[str] = set()
        for error in errors:
            name = error[max(error.rfind(sep) for sep in _DIRECT_CHILD_SEPARATORS) + 1:]
            folded = error.casefold()
            for (path,) in conn.execute(
                "SELECT path FROM files WHERE root_id=? AND is_dir IN (0, 1) AND name_lower=?",
                (root_id, normalize_text(name)),
            ):
                if path != error and str(path).casefold() == folded:
                    variants.add(str(path))
            if cancel.is_cancelled():
                raise _ScanCancelledError
        if not variants:
            return
        conn.execute("CREATE TEMP TABLE scan_error_case_variants (path TEXT PRIMARY KEY)")
        try:
            conn.executemany(
                "INSERT INTO scan_error_case_variants(path) VALUES(?)", [(path,) for path in variants]
            )
            conn.execute(
                "INSERT OR IGNORE INTO scan_protected(file_id) "
                "SELECT f.file_id FROM scan_error_case_variants p "
                "JOIN files f ON f.root_id=? AND f.path=p.path",
                (root_id,),
            )
            self._protect_subtrees_of(conn, root_id, "scan_error_case_variants", cancel)
        finally:
            conn.execute("DROP TABLE IF EXISTS temp.scan_error_case_variants")

    @staticmethod
    def _protect_direct_children_of_skipped(conn, root_id: int) -> None:
        """省略したディレクトリの直下の行を`scan_protected`へ入れる（R4）。

        親のパスは、まず安い式 `substr(path, 1, length(path) - length(name_lower) - 1)` で求める
        （区切り 1 文字と名前の長さを除く）。`name_lower`は`normalize_text`（NFKC＋小文字化）した名前
        なので、`㈱`・`ß`・`ﬁ`のように長さが変わる文字を含む名前では、この式が外れる。外れた行だけ、
        正確な式（最後の区切りまでを`rtrim`で取る。`rtrim(path, 名前に使われる文字の集合)`）でもう
        一度試す。安い式が当たる行は、正確な式を評価しない（`OR`の短絡）。外れが過剰な保護（置き換えた
        文字列が別の省略パスに当たる）になっても、行が一時的に残るだけで安全側である。

        区切りは、POSIXでは`/`だけ（名前に`\\`が入り得る）、Windowsでは`\\`と`/`。ドライブやルートの
        直下（`C:\\x`・`/x`）は親が区切り付きで保存されているので、区切りを付けた形も引く。
        """
        seps = _DIRECT_CHILD_SEPARATORS
        non_separators = "path"
        for sep in seps:
            non_separators = f"replace({non_separators}, '{sep}', '')"
        exact = f"rtrim(path, {non_separators})"  # 最後の区切りまで（区切りを含む）
        conn.execute(
            "INSERT OR IGNORE INTO scan_protected(file_id) "
            "SELECT file_id FROM files WHERE root_id=? AND ("
            "substr(path, 1, length(path) - length(name_lower) - 1) IN (SELECT path FROM scan_skipped_paths) "
            f"OR substr({exact}, 1, length({exact}) - 1) IN (SELECT path FROM scan_skipped_paths) "
            f"OR {exact} IN (SELECT path FROM scan_skipped_paths))",
            (root_id,),
        )

    def _prepare_rename_candidates(self, conn, root_id: int, cancel: CancelToken) -> bool:
        """P5（`D-56`）: 反映のUPSERTで
        `files`が書き換わる前に、`scan_entries`のうちまだ`files`に無いパス
        （＝このルートでの新規挿入候補）をTEMP表`rename_new_candidates`へ集める。
        UPSERT後は「新規」と「既存パスの更新」の区別が付かなくなるため、必ず
        書き込みより前に呼ぶ。候補が0件（＝改名・移動が起きていない、通常の
        無変更更新を含む大半のケース）なら表を即座に破棄してFalseを返し、
        呼び出し元は改名・移動の対応付け一式（`_carry_over_renamed_files`）を
        スキップする。
        """
        _ensure_temp_capacity(conn)
        conn.execute(
            "CREATE TEMP TABLE rename_new_candidates "
            "(path TEXT PRIMARY KEY, name_lower TEXT NOT NULL, size INTEGER NOT NULL, "
            "mtime REAL NOT NULL, is_dir INTEGER NOT NULL) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT INTO rename_new_candidates(path, name_lower, size, mtime, is_dir) "
            "SELECT s.path, s.name_lower, s.size, s.mtime, s.is_dir FROM scan_entries s "
            "WHERE NOT EXISTS (SELECT 1 FROM files f WHERE f.root_id=? AND f.path=s.path)",
            (root_id,),
        )
        if cancel.is_cancelled():
            conn.execute("DROP TABLE rename_new_candidates")
            raise _ScanCancelledError
        has_candidates = bool(
            conn.execute("SELECT EXISTS(SELECT 1 FROM rename_new_candidates)").fetchone()[0]
        )
        if not has_candidates:
            conn.execute("DROP TABLE rename_new_candidates")
        # `(name_lower, size, mtime, is_dir)`の索引はここでは作らない。初回索引
        # （新規ルート）では新規候補が走査結果の全件になり得るが、消える既存行
        # （`rename_old_candidates`）は必ず0件で、その場合は突き合わせ自体を
        # `_carry_over_renamed_files`が早期に打ち切る。索引はその判定より後、
        # 実際に使うと分かってから`_carry_over_renamed_files`側で作る。
        return has_candidates

    def _carry_over_renamed_files(
        self, conn, root_id: int, cancel: CancelToken, *, protected: bool
    ) -> None:
        """P5（`D-56`）: `rename_new_candidates`
        （`_prepare_rename_candidates`が集めた新規挿入候補）と、消える`files`の
        行（`scan_entries`に無い。`protected`時は`scan_protected`＝走査失敗・
        クイック更新の省略で保護された行も除く）を、同じルート内で
        `(name_lower, size, mtime, is_dir)` が1:1で一致する組だけ対応付ける
        （`GROUP BY ... HAVING COUNT(*)=1`で両側それぞれ曖昧な組を先に除いて
        からJOINするため、2:1・1:2は対応付けない。安全側）。

        対応付いた組は`file_tags`/`contents`の`file_id`を新しい行へ付け替え
        （`contents`のAFTER UPDATEトリガがFTSのrowidを追従する）、
        `content_status`/`content_mtime`/`content_error`/`content_retry_at`/
        `content_failure_count`/`content_hash`/`tags_initialized`を新しい行へ
        引き継ぐ。古い行自体はこの直後の通常のDELETEで消える（付け替え済み
        なのでCASCADEの対象はもう残っていない）。
        """
        conn.execute(
            "CREATE TEMP TABLE rename_old_candidates "
            "(file_id INTEGER PRIMARY KEY, name_lower TEXT NOT NULL, size INTEGER NOT NULL, "
            "mtime REAL NOT NULL, is_dir INTEGER NOT NULL)"
        )
        protected_clause = (
            " AND f.file_id NOT IN (SELECT file_id FROM scan_protected)" if protected else ""
        )
        conn.execute(
            "INSERT INTO rename_old_candidates(file_id, name_lower, size, mtime, is_dir) "
            "SELECT f.file_id, f.name_lower, f.size, f.mtime, f.is_dir FROM files f "
            "WHERE f.root_id=? AND NOT EXISTS "
            "(SELECT 1 FROM scan_entries s WHERE s.path=f.path)" + protected_clause,
            (root_id,),
        )
        if cancel.is_cancelled():
            conn.execute("DROP TABLE rename_old_candidates")
            conn.execute("DROP TABLE rename_new_candidates")
            raise _ScanCancelledError
        # 初回索引（新規ルート）では`rename_new_candidates`は走査結果の全件に
        # なるが、`rename_old_candidates`（消える既存行）は必ず0件になる
        # （まだ`files`に何も無いため）。0件同士の照合はどう組んでも結果が
        # 空なので、300Kファイル/300dirの初回索引A/Bで約2.7秒かかっていた
        # GROUP BY・JOIN一式を、ここで早期に打ち切って省く。
        has_old_candidates = bool(
            conn.execute("SELECT EXISTS(SELECT 1 FROM rename_old_candidates)").fetchone()[0]
        )
        if not has_old_candidates:
            conn.execute("DROP TABLE rename_old_candidates")
            conn.execute("DROP TABLE rename_new_candidates")
            return
        # 両側の突き合わせに使う索引は、実際に使うと分かった今ここで作る
        # （`_prepare_rename_candidates`側では作らない。理由は上のコメント）。
        conn.execute(
            "CREATE INDEX temp.idx_rename_old_triple ON "
            "rename_old_candidates(name_lower, size, mtime, is_dir)"
        )
        conn.execute(
            "CREATE INDEX temp.idx_rename_new_triple ON "
            "rename_new_candidates(name_lower, size, mtime, is_dir)"
        )
        conn.execute(
            "CREATE TEMP TABLE rename_pairs "
            "(old_file_id INTEGER PRIMARY KEY, new_file_id INTEGER NOT NULL)"
        )
        conn.execute(
            "INSERT INTO rename_pairs(old_file_id, new_file_id) "
            "SELECT o.file_id, f.file_id FROM ("
            "  SELECT file_id, name_lower, size, mtime, is_dir FROM rename_old_candidates "
            "  GROUP BY name_lower, size, mtime, is_dir HAVING COUNT(*) = 1"
            ") o "
            "JOIN ("
            "  SELECT path, name_lower, size, mtime, is_dir FROM rename_new_candidates "
            "  GROUP BY name_lower, size, mtime, is_dir HAVING COUNT(*) = 1"
            ") n ON n.name_lower=o.name_lower AND n.size=o.size AND n.mtime=o.mtime "
            "  AND n.is_dir=o.is_dir "
            "JOIN files f ON f.root_id=? AND f.path=n.path",
            (root_id,),
        )
        conn.execute("DROP TABLE rename_old_candidates")
        conn.execute("DROP TABLE rename_new_candidates")
        if cancel.is_cancelled():
            conn.execute("DROP TABLE rename_pairs")
            raise _ScanCancelledError
        conn.execute(
            "UPDATE file_tags SET file_id = "
            "(SELECT new_file_id FROM rename_pairs WHERE old_file_id = file_tags.file_id) "
            "WHERE file_id IN (SELECT old_file_id FROM rename_pairs)"
        )
        conn.execute(
            "UPDATE contents SET file_id = "
            "(SELECT new_file_id FROM rename_pairs WHERE old_file_id = contents.file_id) "
            "WHERE file_id IN (SELECT old_file_id FROM rename_pairs)"
        )
        conn.execute(
            "UPDATE files SET "
            "content_status=(SELECT o.content_status FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "content_mtime=(SELECT o.content_mtime FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "content_error=(SELECT o.content_error FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "content_retry_at=(SELECT o.content_retry_at FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "content_failure_count=(SELECT o.content_failure_count FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "content_hash=(SELECT o.content_hash FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id), "
            "tags_initialized=(SELECT o.tags_initialized FROM files o JOIN rename_pairs rp "
            "  ON rp.old_file_id=o.file_id WHERE rp.new_file_id=files.file_id) "
            "WHERE file_id IN (SELECT new_file_id FROM rename_pairs)"
        )
        conn.execute("DROP TABLE rename_pairs")

    def _apply_scan_entries(
        self,
        conn,
        root: str,
        root_id: int,
        total: int,
        dirs: int,
        scan_errors: int,
        skipped_count: int,
        cancel: CancelToken,
        on_progress: OnProgress,
        *,
        verify_content_hashes: bool,
        quick_scan_state: tuple[str, float] | None = None,
    ) -> str:
        """writer のみが temp scan_entries を本体索引へ原子的に反映する。

        `scan_entries`/`scan_error_paths` は呼び出し元（`_refresh_snapshot`）が
        ATTACH した走査スナップショットを指す TEMP VIEW（P5）。このメソッド自体は
        TABLE か VIEW かを区別しないため、以前の私的コピーを前提にした実装から
        変更していない。
        """
        if cancel.is_cancelled():
            return "cancelled"
        on_progress(
            {"phase": "metadata", "root": root, "dirs": dirs, "files": total,
             "done": 0, "total": total,
             "current": "メタデータの差分を確認中..."}
        )
        conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)
        try:
            # 差分の確認は、次のDB反映（UPSERT）の中で走査結果の全件に対して行う。
            # 対象件数は走査結果の件数で分かるため、反映の開始時点で確認済みとする（Q-25）。
            on_progress(
                {"phase": "metadata", "root": root, "dirs": dirs, "files": total,
                 "done": total, "total": total,
                 "current": "メタデータの差分をDB反映で確認します"}
            )
            on_progress(
                {"phase": "write", "root": root, "done": 0, "total": total,
                 "current": "ファイル一覧をDBへ反映中..."}
            )
            # P5（`D-56`）: UPSERTで`files`が書き換わる前でないと「新規挿入」と
            # 「既存パスの更新」を区別できないため、書き込みより前に候補を集める。
            rename_started = time.monotonic()
            has_rename_candidates = self._prepare_rename_candidates(conn, root_id, cancel)
            rename_seconds = time.monotonic() - rename_started
            if cancel.is_cancelled():
                raise _ScanCancelledError
            write_started = time.monotonic()
            self._write_scan_entries_in_batches(
                conn, root, root_id, total, cancel, on_progress,
                verify_content_hashes=verify_content_hashes,
            )
            write_seconds = time.monotonic() - write_started
            if cancel.is_cancelled():
                raise _ScanCancelledError
            protect_needed = bool(scan_errors or skipped_count)
            if protect_needed:
                # 失敗したサブツリー、およびP1-aでmtime不変のため列挙しなかった
                # サブツリーは「見えない=削除」と判断しない。ほかの読み切れた
                # 範囲の削除は反映するため、古い結果を必要以上に残さない。
                #
                # `P1`(`Q-36`): 以前は削除候補それぞれについて保護パスの表を
                # `substr()`付きの相関サブクエリでSCANしており、削除候補×保護
                # パス件数の二乗コストだった。無変更のクイック更新では削除候補が
                # ほぼ全行、省略パス（`scan_skipped_paths`）がほぼ全ディレクトリに
                # なるため実際に踏む（202K行/2Kdirで27.5秒、倍増ごとに約4倍）。
                # 保護すべきfile_idを先に`files`の`(root_id, path)`索引の範囲検索
                # （外側が保護パス、内側がfiles索引の探索になる向き）で集め、
                # 削除はその補集合にした。区切りは`\`と`/`の両方を、完全一致と
                # 別に扱う（`path >= k||sep AND path < k||succ(sep)`。`succ('\\')`
                # は`']'`、`succ('/')`は`'0'`で、いずれも「区切りが続く行だけ」を
                # バイト順で正確に取る）。P5の対応付けも同じ保護集合を再利用する
                # （呼び出しは1回だけ、削除ステップまでscan_protectedを持ち回す）。
                self._protect_scan_subtrees(conn, root_id, cancel)
                _ensure_temp_capacity(conn)
            if has_rename_candidates:
                carry_started = time.monotonic()
                self._carry_over_renamed_files(conn, root_id, cancel, protected=protect_needed)
                rename_seconds += time.monotonic() - carry_started
            if cancel.is_cancelled():
                raise _ScanCancelledError
            # P2: 以前は`contents`と`files`
            # 両方のDELETEをまとめて`delete_seconds`一本で計測していた。無変更更新の
            # 内訳を規模付きで取るため、`contents`のDELETE（通常は0件を消すために
            # 毎回`scan_entries`との結合を評価するだけのO(N)）と`files`のDELETE
            # （クイック更新では保護分岐、P1）を別々に計測する（ログのみ、判定は変更しない）。
            contents_delete_started = time.monotonic()
            conn.execute(
                "DELETE FROM contents WHERE file_id IN (SELECT f.file_id FROM files f "
                "JOIN scan_entries s ON s.path=f.path WHERE f.root_id=? "
                "AND (f.is_dir=1 OR f.content_mtime IS NULL))",
                (root_id,),
            )
            contents_delete_seconds = time.monotonic() - contents_delete_started
            if cancel.is_cancelled():
                raise _ScanCancelledError
            files_delete_started = time.monotonic()
            if not protect_needed:
                conn.execute(
                    "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM scan_entries s WHERE s.path=files.path)",
                    (root_id,),
                )
            else:
                conn.execute(
                    "DELETE FROM files WHERE root_id=? AND NOT EXISTS "
                    "(SELECT 1 FROM scan_entries s WHERE s.path=files.path) "
                    "AND file_id NOT IN (SELECT file_id FROM scan_protected)",
                    (root_id,),
                )
                conn.execute("DROP TABLE IF EXISTS scan_protected")
            files_delete_seconds = time.monotonic() - files_delete_started
            logger.info(
                "P6 apply phase timing root=%r files=%d write=%.3fs "
                "contents_delete=%.3fs files_delete=%.3fs rename=%.3fs",
                root, total, write_seconds, contents_delete_seconds, files_delete_seconds,
                rename_seconds,
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            published_at = time.time()
            if scan_errors or skipped_count:
                # skipped_countだけの場合、totalは省略したサブツリーの既存ファイルを
                # 含まないため過少になる。scan_partialは検索結果の欠落可能性を示す
                # フラグ（D-05/D-10の重複ルート裁定にも使われる）なので、意図した
                # 省略であるskipped_countだけでは立てず、実際の走査失敗
                # （scan_errors）のときだけ立てる。
                conn.execute(
                    "UPDATE roots SET last_indexed_at=?, scan_partial=?, content_complete=0, "
                    "file_count=(SELECT COUNT(*) FROM files WHERE root_id=?) WHERE root_id=?",
                    (published_at, int(bool(scan_errors)), root_id, root_id),
                )
            else:
                conn.execute(
                    "UPDATE roots SET last_indexed_at=?, scan_partial=0, content_complete=0, "
                    "file_count=? WHERE root_id=?",
                    (published_at, total, root_id),
                )
            if quick_scan_state is not None:
                # 次回のクイック更新の可否判定に使う（設定が同じで、走査開始時刻から
                # 十分離れた mtime のディレクトリだけを既知として扱うため）。
                fingerprint, started_at = quick_scan_state
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                    (
                        _quick_scan_meta_key(root_id),
                        json.dumps({"fingerprint": fingerprint, "started_at": started_at}),
                    ),
                )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.commit()
            # ここで一覧は公開済み。以降の中断を "cancelled"（=前回の状態のまま）と
            # 報告すると嘘になるため、進捗ハンドラの割り込みを外してから補完する。
            conn.set_progress_handler(None, 0)
            # DB更新後にだけ未タグを小分けに補完する。手動タグ済みの行は触れない。
            # タグは付加情報であり、中断・失敗で残った未タグ行は
            # tags_initialized=0 のまま次回更新で補完される。
            # ここで例外を投げ返すと、一覧を公開済みなのに呼び出し側の
            # scan_applied が False のままとなり、status="error" / file_count=0 と
            # 「何も反映していない」体で報告してしまう。公開の事実を優先する。
            # 補完対象（未タグのファイル）を開始時に1回だけ数える（Q-25）。
            # 部分索引 idx_files_tag_backfill（D-30）は未タグ行だけを持つため、
            # 数える対象は未タグ行に限られ、無変更の更新では空の索引を引くだけになる。
            # D-30 が避けたのはバッチごとの全件再走査で、開始時1回の COUNT とは別。
            tag_total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM files "
                    "WHERE root_id=? AND is_dir=0 AND tags_initialized=0",
                    (root_id,),
                ).fetchone()[0]
            )
            if tag_total:
                on_progress(
                    {"phase": "tag", "root": root, "done": 0, "total": tag_total,
                     "current": "タグを補完中..."}
                )

            def _tag_progress(tagged: int) -> None:
                # write フェーズの done/total は借りない（単位が食い違う: 新規タグ付け
                # 行数と走査エントリ総数）。タグ補完の対象件数に対する進み具合を出す。
                on_progress(
                    {"phase": "tag", "root": root,
                     "done": min(tagged, tag_total), "total": tag_total,
                     "current": "タグを補完中..."}
                )

            # P2: 無変更更新ではtags_initialized=1の行しか無く
            # auto_tag_untaggedは1バッチ目のSELECTが空で即戻るため、通常はごく
            # 軽いはずという想定を、初回索引との対比で裏付けるために計測する。
            tag_started = time.monotonic()
            try:
                auto_tag_untagged(
                    conn, root_id,
                    is_cancelled=cancel.is_cancelled,
                    on_batch=_tag_progress,
                )
            except sqlite3.OperationalError:
                # 中断・容量・ロックなどタグ工程だけの失敗は、公開済みの一覧を
                # 巻き戻さず不完全通知に委ねる。破損（DatabaseError など）は
                # 握り潰さず送出し、通常のエラー経路で扱う。
                logger.exception("Tag backfill failed after publishing: %s", root)
                with contextlib.suppress(sqlite3.Error):
                    conn.rollback()
            logger.info(
                "P6 tag phase timing root=%r tag=%.3fs",
                root, time.monotonic() - tag_started,
            )
            on_progress(
                {"phase": "write", "root": root, "done": total, "total": total,
                 "current": "ファイル一覧の反映を完了しました"}
            )
            return "done"
        except (_ScanCancelledError, sqlite3.OperationalError) as exc:
            conn.rollback()
            if cancel.is_cancelled() or "interrupt" in str(exc).lower():
                return "cancelled"
            raise
        finally:
            conn.set_progress_handler(None, 0)

    # ------------------------------------------------------------ 内容フェーズ
    def _content_phase(
        self,
        conn,
        root: str,
        root_id: int,
        index_settings: IndexSettings,
        cancel: CancelToken,
        on_progress: OnProgress,
    ) -> int:
        exts = {e.lower().lstrip(".") for e in index_settings.content_extensions}
        max_bytes = index_settings.max_file_mb * 1024 * 1024
        if not self._sync_content_policy(
            conn, root, root_id, exts, max_bytes, cancel, on_progress
        ):
            return 0
        if not exts:
            return 0
        workers = max(1, index_settings.extraction_workers)
        network_gate = network_throttle.get_gate(root)
        # A process worker cannot share the in-memory per-host gate.  For a
        # network root, use the bounded daemon-thread executor so the permit
        # encloses the actual read and stays held if that I/O cannot stop.
        use_processes = workers > 1 and network_gate is None

        processed, fallback_to_threads, complete = self._extract_pass(
            conn,
            root,
            root_id,
            exts,
            max_bytes,
            workers,
            cancel,
            on_progress,
            gate=network_gate,
            use_processes=use_processes,
        )
        if fallback_to_threads and not cancel.is_cancelled():
            logger.warning("プロセス並列が利用できないため、スレッド並列で内容抽出を続行します")
            more, _, complete = self._extract_pass(
                conn,
                root,
                root_id,
                exts,
                max_bytes,
                workers,
                cancel,
                on_progress,
                gate=network_gate,
                use_processes=False,
            )
            processed += more

        if not complete and not cancel.is_cancelled():
            raise _ContentExtractionIncompleteError(
                "内容抽出を完了できませんでした。未処理分は次回更新で再実行されます。"
            )

        if (
            index_settings.optimize_fts_after_update
            and processed >= FTS_OPTIMIZE_MIN
            and not cancel.is_cancelled()
        ):
            on_progress(
                {
                    "phase": "content",
                    "root": root,
                    "done": processed,
                    "total": processed,
                    "current": "全文インデックスを最適化中...",
                }
            )
            conn.set_progress_handler(
                lambda: 1 if cancel.is_cancelled() else 0,
                1000,
            )
            try:
                conn.execute("INSERT INTO content_fts(content_fts) VALUES('optimize')")
                conn.commit()
            except sqlite3.Error as exc:
                # 最適化は任意処理。失敗しても索引自体は有効
                conn.rollback()
                if not (cancel.is_cancelled() or "interrupt" in str(exc).lower()):
                    logger.exception("FTS optimize failed")
            finally:
                conn.set_progress_handler(None, 0)
        incomplete = conn.execute(
            "SELECT 1 FROM files WHERE root_id=? "
            "AND content_status IN ('FAILED', 'TRUNCATED', 'SKIPPED') LIMIT 1",
            (root_id,),
        ).fetchone()
        if incomplete is not None and not cancel.is_cancelled():
            raise _ContentExtractionIncompleteError(
                "抽出失敗または上限による省略が残っています。"
            )
        return processed

    def _sync_content_policy(
        self,
        conn,
        root: str,
        root_id: int,
        exts: set[str],
        max_bytes: int,
        cancel: CancelToken,
        on_progress: OnProgress,
    ) -> bool:
        """設定変更時だけ対象外本文を削除し、旧SQLを再抽出対象へ戻す。"""
        sorted_exts = sorted(exts)
        policy = json.dumps(
            {"extensions": sorted_exts, "max_bytes": max_bytes},
            ensure_ascii=True,
            separators=(",", ":"),
        )
        row = conn.execute(
            "SELECT content_policy FROM roots WHERE root_id=?", (root_id,)
        ).fetchone()
        stored_policy = row["content_policy"] if row else None
        if stored_policy == policy:
            return True

        on_progress(
            {
                "phase": "content",
                "root": root,
                "done": 0,
                "total": 0,
                "current": "内容索引の対象設定を反映中...",
            }
        )
        conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if stored_policy is None:
                # v4以前で未対応だったSQLのSKIPPED状態や、開発版で誤復号した
                # 本文をバックグラウンド更新内で一度だけ無効化する。
                conn.execute(
                    "DELETE FROM contents WHERE file_id IN "
                    "(SELECT file_id FROM files WHERE root_id=? AND ext='sql')",
                    (root_id,),
                )
                conn.execute(
                    "UPDATE files SET content_status=NULL, content_mtime=NULL, content_error=NULL, "
                    "content_retry_at=NULL, content_failure_count=0 "
                    "WHERE root_id=? AND ext='sql' "
                    "AND (content_status IS NOT NULL OR content_mtime IS NOT NULL "
                    "OR content_error IS NOT NULL)",
                    (root_id,),
                )

            if sorted_exts:
                placeholders = ",".join("?" for _ in sorted_exts)
                ineligible = f"(ext NOT IN ({placeholders}) OR size>?)"
                params = (root_id, *sorted_exts, max_bytes)
            else:
                ineligible = "1"
                params = (root_id,)

            conn.execute(
                "DELETE FROM contents WHERE file_id IN "
                f"(SELECT file_id FROM files WHERE root_id=? AND is_dir=0 AND {ineligible})",
                params,
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.execute(
                "UPDATE files SET content_status=NULL, content_mtime=NULL, content_error=NULL, "
                "content_retry_at=NULL, content_failure_count=0 "
                f"WHERE root_id=? AND is_dir=0 AND {ineligible} "
                "AND (content_status IS NOT NULL OR content_mtime IS NOT NULL OR content_error IS NOT NULL)",
                params,
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.execute(
                "UPDATE roots SET content_policy=? WHERE root_id=?", (policy, root_id)
            )
            if cancel.is_cancelled():
                raise _ScanCancelledError
            conn.commit()
            return True
        except _ScanCancelledError:
            conn.rollback()
            return False
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if cancel.is_cancelled() or "interrupt" in str(exc).lower():
                return False
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.set_progress_handler(None, 0)

    def _extract_pass(
        self,
        conn,
        root: str,
        root_id: int,
        exts: set[str],
        max_bytes: int,
        workers: int,
        cancel: CancelToken,
        on_progress: OnProgress,
        *,
        gate: AdaptiveGate | None,
        use_processes: bool,
    ) -> tuple[int, bool, bool]:
        """未処理候補を抽出する。返り値は (処理件数, プール故障, 完了)。

        候補の `file_id` を、パスの開始時に 1 回の `INSERT ... SELECT` で TEMP 表
        （`content_candidates`）へ集め、以降はその表を主キー順に 1 件ずつ取る（R6、`Q-42`）。
        以前は 1 ファイルごとに `files` へ「候補の条件 ＋ `file_id>?` ＋ `ORDER BY file_id`」を
        発行していたため、`sqlite_stat1` の無い DB（「DB最適化」を押していない通常の状態）では
        `idx_files_root_ext` ＋一時 B-tree の並べ替えのプランになり、候補が一部の拡張子に偏る
        差分更新で件数の 2 乗になっていた。TEMP 表（writer 接続の `temp_store=FILE`）なので、
        候補の件数に比例する Python 側のメモリは持たない。パスの終わり（正常・候補なし・打ち切り・
        中止・`BrokenExecutor`）で必ず落とす。
        """
        retry_now = time.time()
        total = self._collect_content_candidates(conn, root_id, exts, max_bytes, retry_now)
        try:
            if total == 0:
                return 0, False, True
            return self._extract_candidates(
                conn, root, root_id, total, max_bytes, workers, cancel, on_progress,
                gate=gate, use_processes=use_processes,
            )
        finally:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("DROP TABLE IF EXISTS content_candidates")

    @staticmethod
    def _collect_content_candidates(
        conn, root_id: int, exts: set[str], max_bytes: int, retry_now: float
    ) -> int:
        """抽出の候補を TEMP 表 `content_candidates(file_id)` へ集め、件数を返す。

        候補の条件（拡張子・サイズ・`content_mtime`・`FAILED` の再試行時刻）は従来の SQL と同じ。
        `retry_now` はパスの開始時の 1 回だけ読む（途中で新たに再試行時刻が来た行を、同じパスの中で
        拾い直さない）。作り直しに備え、先に残りを落とす。
        """
        conn.execute("DROP TABLE IF EXISTS content_candidates")
        conn.execute("CREATE TEMP TABLE content_candidates(file_id INTEGER PRIMARY KEY)")
        placeholders = ",".join("?" for _ in exts)
        cursor = conn.execute(
            f"""
            INSERT INTO content_candidates(file_id)
            SELECT file_id FROM files
            WHERE root_id=? AND is_dir=0 AND ext IN ({placeholders}) AND size<=?
              AND (
                content_mtime IS NULL OR content_mtime<>mtime
                OR (content_status=? AND (content_retry_at IS NULL OR content_retry_at<=?))
              )
            """,
            (root_id, *exts, max_bytes, extractors.STATUS_FAILED, retry_now),
        )
        total = int(cursor.rowcount)
        # TEMP 表への書き込みで開いた暗黙のトランザクションを、抽出の前に閉じる。
        conn.commit()
        return total

    def _extract_candidates(
        self,
        conn,
        root: str,
        root_id: int,
        total: int,
        max_bytes: int,
        workers: int,
        cancel: CancelToken,
        on_progress: OnProgress,
        *,
        gate: AdaptiveGate | None,
        use_processes: bool,
    ) -> tuple[int, bool, bool]:
        """`content_candidates` の候補を抽出する（`_extract_pass` の本体）。

        前回つまずいたファイルの次から始めて一周する。毎回先頭から始めると、固まる・落ちるファイルが
        同じ場所で打ち切りを起こし、後ろのファイルが何度更新しても抽出されないため（D-65）。
        一周の終わりは、その周を始めたときの最後の候補に固定する。後から増えたファイルを先に回すと、
        そこで毎回打ち切られて先頭へ戻れないことがある。
        """
        resume_key = _content_resume_meta_key(root_id)
        row = conn.execute("SELECT value FROM meta WHERE key=?", (resume_key,)).fetchone()
        newest = conn.execute("SELECT MAX(file_id) FROM content_candidates").fetchone()[0]
        start_after, round_end = map(int, row["value"].split(":")) if row else (0, newest)
        # 取り出す順の (下限, 上限]。今の周の残り → 先頭へ戻った分 → 今の周の後に増えた分。
        ranges = deque([(start_after, round_end), (0, start_after), (round_end, newest)])
        last_file_id = ranges[0][0]
        resume: str | None = None  # このパスで打ち切った場所（`meta` に残す値）

        def resume_from(file_id: int, *, retry: bool = False) -> str:
            """次のパスを `file_id` の次（`retry` なら `file_id` 自身）から始めるための値。"""
            same_round = start_after < file_id <= round_end
            return f"{file_id - retry}:{round_end if same_round else newest}"

        def next_chunk() -> list[tuple[int, str, str, float]] | None:
            nonlocal last_file_id
            # `CROSS JOIN` は SQLite に結合順（候補表が外側、`files` は主キーで 1 件引く）を固定させる。
            # 普通の `JOIN` だと、`ANALYZE` 後に `files` を外側にして全行を読み、並べ替えるプランに
            # なり得る（候補表には統計が無い）。
            while ranges:
                rows = conn.execute(
                    """
                    SELECT f.file_id, f.path, f.ext, f.mtime
                    FROM content_candidates c CROSS JOIN files f ON f.file_id=c.file_id
                    WHERE c.file_id>? AND c.file_id<=?
                    ORDER BY c.file_id LIMIT ?
                    """,
                    (last_file_id, ranges[0][1], CONTENT_CHUNK),
                ).fetchall()
                if rows:
                    break
                ranges.popleft()
                last_file_id = ranges[0][0] if ranges else last_file_id
            else:
                return None
            last_file_id = rows[-1]["file_id"]
            return [(row["file_id"], row["path"], row["ext"], row["mtime"]) for row in rows]

        processed = 0
        pending_writes: list[tuple[int, float, str, str | None, str | None]] = []
        last_progress = time.monotonic()

        def flush() -> None:
            nonlocal pending_writes
            if not pending_writes:
                return
            # phase="write" は scan_entries->files のDB反映専用の別バーが使う（W1/W2）。
            # ここは内容抽出の結果をコミットしているだけなので、同じ done/total を
            # 使う emit() と揃えて phase="content" で報告する（そうしないと、
            # 抽出中に write バーの分母がこの関数のtotalへ書き換わってしまう）。
            on_progress(
                {
                    "phase": "content",
                    "root": root,
                    "done": processed,
                    "total": total,
                    "current": "抽出結果をDBへ反映中...",
                }
            )
            for file_id, mtime, status, text, error in pending_writes:
                if status in (
                    extractors.STATUS_OK,
                    extractors.STATUS_TRUNCATED,
                ) and text is not None:
                    conn.execute(
                        "INSERT INTO contents(file_id, text) VALUES(?, ?) "
                        "ON CONFLICT(file_id) DO UPDATE SET text=excluded.text",
                        (file_id, text),
                    )
                else:
                    conn.execute("DELETE FROM contents WHERE file_id=?", (file_id,))
                conn.execute(
                    "UPDATE files SET content_status=?, content_mtime=?, content_error=?, "
                    "content_retry_at=CASE WHEN ?='FAILED' THEN ? + MIN(?, ? * "
                    "(1 << MIN(7, content_failure_count))) ELSE NULL END, "
                    "content_failure_count=CASE WHEN ?='FAILED' THEN content_failure_count+1 ELSE 0 END "
                    "WHERE file_id=?",
                    (
                        status,
                        mtime,
                        error if status != extractors.STATUS_OK else None,
                        status,
                        time.time(),
                        CONTENT_RETRY_MAX_SEC,
                        CONTENT_RETRY_INITIAL_SEC,
                        status,
                        file_id,
                    ),
                )
            conn.commit()
            pending_writes = []

        try:
            executor = self._make_executor(workers, use_processes)
        except _ExtractionThreadCapacityError:
            logger.warning(
                "停止中の内容抽出threadが上限に達しているため、"
                "未処理分を次回更新へ回します"
            )
            return 0, False, False
        except (OSError, ValueError):
            logger.exception("抽出用 executor の作成に失敗しました")
            return 0, use_processes, False

        runtime_broken = False
        executor_closed = False
        # この executor を捨てたら立てる。ゲートの許可を待っているタスクはこれを見て
        # 抜け、抽出スレッドの枠を返す（捨てた後は誰も結果を読まない。Q-38）。
        executor_abandoned = threading.Event()
        active_workers = (
            executor.worker_count
            if isinstance(executor, _DaemonThreadPoolExecutor)
            else workers
        )
        # Keep at most one task per worker.  Futures do not expose whether a
        # queued task has started, so a larger window would make a timeout
        # indistinguishable from a failure of every queued file.
        window = active_workers
        in_flight: dict = {}
        current_path = ""
        source_exhausted = False
        # ワーカーが落ちたとき実行中だったファイル。原因を切り分けるため 1 件ずつ実行する（D-65）。
        suspects: deque[list[tuple[int, str, str, float]]] = deque()
        isolated: Future | None = None
        submitted = False  # 今の executor に 1 件でも投入できたか
        pool_broke = False  # submit 自体が BrokenExecutor になった
        crashes = 0

        def submit_more() -> None:
            nonlocal source_exhausted, isolated, submitted, pool_broke
            while not cancel.is_cancelled():
                if isolated in in_flight or len(in_flight) >= (1 if suspects else window):
                    return
                suspect = bool(suspects)
                chunk = suspects.popleft() if suspect else next_chunk()
                if chunk is None:
                    source_exhausted = True
                    return
                try:
                    if gate is None:
                        future = executor.submit(extractors.extract_batch, chunk, max_bytes)
                    else:
                        future = executor.submit(
                            _gated_extract_batch,
                            chunk,
                            max_bytes,
                            gate=gate,
                            cancel=cancel,
                            abandoned=executor_abandoned,
                        )
                except BrokenExecutor:
                    suspects.appendleft(chunk)  # 取り出した候補を失わない
                    pool_broke = True
                    return
                in_flight[future] = chunk
                submitted = True
                if suspect:
                    isolated = future

        def record(chunk, results) -> None:
            nonlocal processed, current_path
            current_path = chunk[-1][1]
            path_by_id = {file_id: path for file_id, path, _ext, _mtime in chunk}
            for file_id, mtime, status, text, error in results:
                error = _bounded_content_error(error)
                if status == extractors.STATUS_FAILED:
                    logger.warning(
                        "内容を読み取れませんでした: %s (%s)",
                        path_by_id.get(file_id, f"file_id={file_id}"),
                        error or "詳細不明",
                    )
                pending_writes.append((file_id, mtime, status, text, error))
            processed += len(results)

        def recover() -> bool:
            """落ちたプロセスプールを作り直し、実行中だった分を疑いに回す。False なら打ち切る。

            一度も投入できていないプールの故障は環境の問題とみなす。thread の経路は作り直さない。
            1 件だけを実行していて落ちたなら、作り直したプールが動くことを確かめてから
            そのファイルを FAILED にする（ワーカーが起動できない環境では FAILED にしない）。
            """
            nonlocal executor, executor_closed, executor_abandoned, submitted, pool_broke, crashes
            nonlocal resume
            if not (use_processes and submitted):
                return False
            crashes += 1
            logger.warning("内容抽出プロセスが停止したため、作り直して原因のファイルを切り分けます")
            alone = len(in_flight) == 1
            culprit = None
            for future, chunk in in_flight.items():
                error = future.exception() if future.done() else None
                if future.done() and error is None:
                    record(chunk, future.result())
                elif alone and len(chunk) == 1 and isinstance(error, BrokenExecutor):
                    culprit = chunk
                else:
                    suspects.extend([item] for item in chunk)
            in_flight.clear()
            executor_abandoned.set()
            self._discard_executor(executor)
            executor_closed = True
            try:
                executor = self._make_executor(workers, use_processes)
            except (OSError, ValueError):
                logger.exception("抽出用 executor の再作成に失敗しました")
                return False
            executor_closed = False
            executor_abandoned = threading.Event()
            submitted = pool_broke = False
            if not self._probe_executor(executor, max_bytes, cancel):
                self._discard_executor(executor)
                executor_closed = True
                return False
            if culprit is not None:
                record(culprit, [
                    (file_id, mtime, extractors.STATUS_FAILED, None, _WORKER_CRASH_ERROR)
                    for file_id, _path, _ext, mtime in culprit
                ])
            if crashes >= MAX_WORKER_CRASHES:
                logger.warning("内容抽出プロセスの停止が %d 回に達したため中断します", crashes)
                resume = (
                    resume_from(suspects[0][0][0], retry=True) if suspects else resume_from(last_file_id)
                )
                return False
            return True

        def emit(stalled: float) -> None:
            note = ""
            if stalled >= HEARTBEAT_INTERVAL * 3 and in_flight:
                # 完了が途絶えている＝どれかの抽出が長引いている
                sample = next(iter(in_flight.values()))[0][1]
                note = f"（処理中: {sample} … {stalled:.0f} 秒）"
            on_progress(
                {
                    "phase": "content",
                    "root": root,
                    "done": processed,
                    "total": total,
                    "current": note or current_path,
                    "stalled_sec": stalled,
                }
            )

        cancelled = False
        abandoned = False
        timed_out = False
        stall_abandons = 0
        last_completion = time.monotonic()
        try:
            submit_more()
            while in_flight or pool_broke:
                if cancel.is_cancelled():
                    cancelled = True
                    break
                done = set()
                if not pool_broke:
                    done, _pending = wait(in_flight, timeout=0.2, return_when=FIRST_COMPLETED)
                if pool_broke or any(isinstance(f.exception(), BrokenExecutor) for f in done):
                    if not recover():
                        cancelled = cancel.is_cancelled()
                        runtime_broken = not cancelled
                        break
                    done = set()
                    last_completion = time.monotonic()
                now = time.monotonic()
                for future in done:
                    record(in_flight.pop(future), future.result())
                    last_completion = now
                submit_more()
                if len(pending_writes) >= CONTENT_WRITE_BATCH:
                    flush()

                stalled = now - last_completion
                # 完了が途絶えたまま一定時間を超えたら、その窓（in-flight のチャンク）
                # だけを打ち切り、新しい executor で残りの候補を継続する。
                # 1 ファイルの詰まりで以降の全候補を取りこぼさないための処理。
                if stalled >= EXTRACT_STUCK_SEC and in_flight:
                    stuck_files = [f[1] for chunk in in_flight.values() for f in chunk]
                    resume = resume_from(next(iter(in_flight.values()))[0][0])
                    stall_abandons += 1
                    timed_out = True
                    logger.warning(
                        "内容抽出が %.1f 秒進まないため %d 件を打ち切って継続します: %s",
                        stalled, len(stuck_files), ", ".join(stuck_files[:5]),
                    )
                    for chunk in in_flight.values():
                        for file_id, _path, _ext, mtime in chunk:
                            pending_writes.append(
                                (
                                    file_id,
                                    mtime,
                                    extractors.STATUS_FAILED,
                                    None,
                                    "内容抽出が一定時間進まないため、この更新では打ち切りました",
                                )
                            )
                    in_flight.clear()
                    # 詰まったワーカーを含む executor は待たずに捨てる。書き込みは失敗し得るので、
                    # 必ず捨てた後に行う（先に書いて例外になると、後始末が詰まった抽出を待つ）。
                    executor_abandoned.set()
                    self._discard_executor(executor)
                    executor_closed = True
                    flush()
                    if source_exhausted and not suspects:
                        # 全候補はFAILEDとして確定済み。今回を不完全として
                        # 公開し、次回更新で同じmtimeでも再試行する。
                        break
                    if not use_processes:
                        # 実行中threadは安全に停止できない。新しいpoolを重ねず、
                        # 残りを次回更新へ回して内容索引を未完了にする。
                        abandoned = True
                        break
                    if stall_abandons > MAX_STALL_ABANDONS:
                        # 打ち切りが多すぎる（ストレージ全体の不調など）。
                        # 残りは content_mtime=NULL のまま次回リトライに回す。
                        logger.warning("内容抽出の打ち切りが多いため中断します（残りは次回更新で処理）")
                        abandoned = True
                        break
                    try:
                        executor = self._make_executor(workers, use_processes)
                        executor_closed = False
                        executor_abandoned = threading.Event()
                        submitted = False
                    except (OSError, ValueError):
                        logger.exception("抽出用 executor の再作成に失敗しました")
                        abandoned = True
                        break
                    last_completion = time.monotonic()
                    submit_more()
                    emit(0.0)
                    last_progress = time.monotonic()
                    continue

                interval = PROGRESS_INTERVAL if done else HEARTBEAT_INTERVAL
                if now - last_progress >= interval:
                    emit(stalled)
                    last_progress = now
        finally:
            # キャンセル時・打ち切り時は実行中タスクの完了を待たずに戻る
            # （UI を待たせない／ハング中タスクを待たない）。ワーカーは DB に
            # 触れないため、残タスクは安全に破棄される。DB への書き込みなどが例外に
            # なったときも、実行中の抽出が残っていれば待たない（固まっていると戻れない）。
            # 通常終了時は in_flight が空なので wait=True でも即座に返る。
            if not executor_closed:
                executor_abandoned.set()
                if cancelled or abandoned or in_flight:
                    self._discard_executor(executor)
                else:
                    executor.shutdown(wait=True, cancel_futures=True)
        if runtime_broken:
            # 落ちた候補を UI プロセスへ再投入すると、壊れた/毒性のある入力をアプリ本体で
            # 実行してしまうため、次回更新へ安全に回す。
            logger.warning("内容抽出 executor を使えないため中断します（次回更新で再試行します）")
        flush()
        complete = not (runtime_broken or abandoned or cancelled or timed_out or suspects)
        if resume is not None:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (resume_key, resume))
            conn.commit()
        return processed, False, complete

    @staticmethod
    def _probe_executor(executor: Executor, max_bytes: int, cancel: CancelToken) -> bool:
        """作り直した抽出プールが動くことを、空の抽出 1 回で確かめる（D-65）。"""
        deadline = time.monotonic() + EXTRACT_STUCK_SEC
        try:
            future = executor.submit(extractors.extract_batch, [], max_bytes)
            while not cancel.is_cancelled() and time.monotonic() < deadline:
                if wait([future], timeout=0.2).done:
                    future.result()
                    return True
        except Exception:
            logger.exception("作り直した抽出プロセスが動きません")
        return False

    @staticmethod
    def _discard_executor(executor: Executor) -> None:
        """待たずにexecutorを破棄し、子プロセスは明示的に終了する。"""
        processes = []
        if isinstance(executor, ProcessPoolExecutor):
            processes = list((getattr(executor, "_processes", None) or {}).values())
        executor.shutdown(wait=False, cancel_futures=True)
        for process in processes:
            if process.is_alive():
                process.terminate()
        for process in processes:
            process.join(timeout=1.0)

    @staticmethod
    def _make_executor(workers: int, use_processes: bool) -> Executor:
        if use_processes:
            # Qt スレッドと fork は相性が悪いため、常に spawn を使う
            ctx = multiprocessing.get_context("spawn")
            return ProcessPoolExecutor(max_workers=workers, mp_context=ctx)
        return _DaemonThreadPoolExecutor(max_workers=workers, thread_name_prefix="extract")

    # ------------------------------------------------------------ ユーティリティ --
    def remove_root(
        self,
        root_path: str,
        *,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        """ルートと索引データを原子的に削除し、削除量を返す。"""
        with self._held_operation_lock():
            return self._remove_root_locked(root_path, cancel=cancel, on_progress=on_progress)

    def _remove_root_locked(
        self,
        root_path: str,
        *,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        def note(step_index: int) -> None:
            if on_progress is not None:
                on_progress({
                    "phase": "remove", "root": root_path,
                    "done": step_index, "total": len(_REMOVE_STEPS),
                    "current": _REMOVE_STEPS[step_index],
                })

        def is_cancelled() -> bool:
            return cancel is not None and cancel.is_cancelled()

        size_before = self.database_size()
        if is_cancelled():
            return {
                "removed": False,
                "cancelled": True,
                "files": 0,
                "contents": 0,
                "size_before": size_before,
                "size_after": size_before,
                "reclaimable_bytes": 0,
            }
        conn = open_connection(self.db_path)
        files = 0
        contents = 0
        cancelled = False
        try:
            if cancel is not None:
                conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)
            # 件数取得から削除完了まで別の更新を割り込ませず、報告値と実際の
            # 削除対象を同じスナップショットにそろえる。
            note(0)
            if is_cancelled():
                raise _RemovalCancelledError
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT root_id FROM roots WHERE path=?", (root_path,)).fetchone()
            if row is None:
                conn.rollback()
                return {
                    "removed": False,
                    "files": 0,
                    "contents": 0,
                    "size_before": size_before,
                    "size_after": size_before,
                    "reclaimable_bytes": 0,
                }
            root_id = row["root_id"]
            files = int(
                conn.execute(
                    "SELECT COUNT(*) FROM files WHERE root_id=?",
                    (root_id,),
                ).fetchone()[0]
            )
            if is_cancelled():
                raise _RemovalCancelledError
            contents = int(
                conn.execute(
                    "SELECT COUNT(*) FROM contents WHERE file_id IN "
                    "(SELECT file_id FROM files WHERE root_id=?)",
                    (root_id,),
                ).fetchone()[0]
            )
            note(1)
            if is_cancelled():
                raise _RemovalCancelledError
            conn.execute(
                "DELETE FROM contents WHERE file_id IN (SELECT file_id FROM files WHERE root_id=?)",
                (root_id,),
            )
            if is_cancelled():
                raise _RemovalCancelledError
            conn.execute("DELETE FROM files WHERE root_id=?", (root_id,))
            if is_cancelled():
                raise _RemovalCancelledError
            conn.execute("DELETE FROM roots WHERE root_id=?", (root_id,))
            if is_cancelled():
                raise _RemovalCancelledError
            conn.commit()
            # ここから後は削除済みなので、遅れて届いた中止要求では結果を覆さない。
            conn.set_progress_handler(None, 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0])
            free_pages = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
            reclaimable_bytes = page_size * free_pages
            if on_progress is not None:
                on_progress({
                    "phase": "remove", "root": root_path,
                    "done": len(_REMOVE_STEPS), "total": len(_REMOVE_STEPS),
                    "current": "索引データの削除が完了しました",
                })
        except _RemovalCancelledError:
            conn.rollback()
            cancelled = True
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if is_cancelled() or "interrupt" in str(exc).lower():
                cancelled = True
            else:
                raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()
        size_after = self.database_size()
        if cancelled:
            return {
                "removed": False,
                "cancelled": True,
                "files": files,
                "contents": contents,
                "size_before": size_before,
                "size_after": size_after,
                "reclaimable_bytes": 0,
            }
        return {
            "removed": True,
            "cancelled": False,
            "files": files,
            "contents": contents,
            "size_before": size_before,
            "size_after": size_after,
            "reclaimable_bytes": reclaimable_bytes,
        }

    def relocate_root(
        self,
        old_path: str,
        new_path: str,
        *,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        """登録フォルダのパス変更に合わせて、索引（手動タグ・内容索引を含む）を移す（D-64）。"""
        with self._held_operation_lock():
            return self._relocate_root_locked(old_path, new_path, cancel=cancel, on_progress=on_progress)

    def _relocate_root_locked(
        self,
        old_path: str,
        new_path: str,
        *,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        def note(step_index: int, current: str) -> None:
            if on_progress is not None:
                on_progress({
                    "phase": "relocate", "root": new_path,
                    "done": step_index, "total": len(_RELOCATE_STEPS),
                    "current": current,
                })

        def check_cancel() -> None:
            if cancel is not None and cancel.is_cancelled():
                raise _RelocationCancelledError

        unmoved = {"moved": False, "cancelled": False, "files": 0}
        if old_path == new_path:
            return unmoved
        conn = open_connection(self.db_path)
        try:
            # 行数に比例する中間データを Python 側のメモリに置かない。
            conn.execute("PRAGMA temp_store=FILE")
            if cancel is not None:
                conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)
            note(0, _RELOCATE_STEPS[0])
            check_cancel()
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT root_id FROM roots WHERE path=?", (old_path,)).fetchone()
            if row is None:
                conn.rollback()
                return unmoved
            note(1, _RELOCATE_STEPS[1])
            check_cancel()
            # `roots.path` は設定にある綴りのまま、`files.path` は走査が正規化した綴りで入っている。
            files = self._move_root_rows(
                conn, row["root_id"], _walked_spelling(old_path), new_path, check_cancel
            )
            conn.commit()
            # ここから後は移動済みなので、遅れて届いた中止要求では結果を覆さない。
            conn.set_progress_handler(None, 0)
            note(len(_RELOCATE_STEPS), "索引の移動が完了しました")
        except (_RelocationCancelledError, sqlite3.OperationalError) as exc:
            conn.rollback()
            cancelled = cancel is not None and cancel.is_cancelled()
            if isinstance(exc, sqlite3.OperationalError) and not (
                cancelled or "interrupt" in str(exc).lower()
            ):
                raise
            return {"moved": False, "cancelled": True, "files": 0}
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()
        return {"moved": True, "cancelled": False, "files": files}

    @staticmethod
    def _move_root_rows(
        conn, old_id: int, old_path: str, new_path: str, check_cancel: Callable[[], None]
    ) -> int:
        """呼び出し元のトランザクション内で、旧ルートの行を新ルートへ移し、移した件数を返す。

        `root_id` と `path` は同時に書き換える（新パスが旧パスの配下のとき、同じ `root_id` の
        ままでは `UNIQUE(root_id, path)` が衝突し得る）。`file_id` は変えないので、タグ・
        内容・FTS はそのまま付いてくる。

        新旧の一方が他方の配下なら実体は動いていないので、新ルートの配下の行だけを移し、
        パスは先頭（新ルートの部分）の綴りをそろえるだけにする。入れ子でなければ、旧ルートの
        配下の行の先頭を新ルートへ置き換える。移さない行は旧ルートの行ごと残す（旧ルートを
        消すと CASCADE で失われるため）。
        """
        separators = "".join(_DIRECT_CHILD_SEPARATORS)
        nested = _is_below(new_path, old_path) or _is_below(old_path, new_path)
        # 移す行を選び、先頭を置き換える基準のルート（`_protect_subtrees_of` と同じ扱い）。
        base = (new_path if nested else old_path).rstrip(separators)
        conn.create_function("nodivra_path_identity", 1, _path_identity, deterministic=True)
        prefix = new_path if new_path.endswith(tuple(separators)) else new_path + separators[0]
        # `substr` と `length` はどちらも SQLite の文字数で数える（区切り 1 文字を飛ばす）。
        moved_path = "?||substr(o.path, length(?)+2)"
        if nested:  # 登録した綴り（大文字小文字・区切り）が行と違っても拾う。
            under = "nodivra_path_identity(substr(o.path, 1, ?))=? AND length(o.path)>?"
            under_params = (len(base) + 1, _path_identity(base + separators[0]), len(base) + 1)
        else:
            under = " OR ".join(
                f"(o.path>?||'{sep}' AND o.path<?||'{chr(ord(sep) + 1)}')"
                for sep in _DIRECT_CHILD_SEPARATORS
            )
            under_params = (base,) * (2 * len(_DIRECT_CHILD_SEPARATORS))

        existing = conn.execute("SELECT root_id FROM roots WHERE path=?", (new_path,)).fetchone()
        if existing is None:
            new_id = conn.execute(
                "INSERT INTO roots(path, last_indexed_at, scan_generation, content_policy, "
                "content_complete, content_available) "
                "SELECT ?, last_indexed_at, scan_generation, content_policy, content_complete, "
                "content_available FROM roots WHERE root_id=?",
                (new_path, old_id),
            ).lastrowid
        else:
            new_id = existing["root_id"]
            # 抽出設定が違うときはどれとも一致しない値にして、次の更新で対象外の本文だけを落とす
            # （NULL にすると SQL ファイルが無条件に再抽出される）。
            conn.execute(
                "UPDATE roots SET "
                "last_indexed_at=COALESCE(roots.last_indexed_at, o.last_indexed_at), "
                "content_policy=CASE WHEN roots.content_policy IS o.content_policy "
                "  THEN roots.content_policy ELSE '' END, "
                "content_complete=MIN(roots.content_complete, o.content_complete), "
                "content_available=MIN(roots.content_available, o.content_available) "
                "FROM roots AS o WHERE roots.root_id=? AND o.root_id=?",
                (new_id, old_id),
            )
            check_cancel()
        total = conn.execute("SELECT COUNT(*) FROM files WHERE root_id=?", (old_id,)).fetchone()[0]

        # 新側に同じ実体の行がある場合は、新側を残してタグだけを足し、旧行を消す。
        conn.execute(
            "CREATE TEMP TABLE relocate_targets (identity TEXT PRIMARY KEY, file_id INTEGER) WITHOUT ROWID"
        )
        conn.execute(
            "INSERT OR IGNORE INTO relocate_targets(identity, file_id) "
            "SELECT nodivra_path_identity(path), file_id FROM files WHERE root_id=?",
            (new_id,),
        )
        check_cancel()
        conn.execute("CREATE TEMP TABLE relocate_dups (old_id INTEGER PRIMARY KEY, new_id INTEGER)")
        conn.execute(
            "INSERT INTO relocate_dups(old_id, new_id) "
            # `CROSS JOIN` は結合順の固定（旧側を外側にし、新側は主キーで 1 件引く）。
            "SELECT o.file_id, n.file_id FROM files o "
            f"CROSS JOIN relocate_targets n ON n.identity=nodivra_path_identity({moved_path}) "
            f"WHERE o.root_id=? AND ({under})",
            (prefix, base, old_id, *under_params),
        )
        check_cancel()
        # 旧側どうしで移動後のパスが同じになる行（フォルダの綴りだけ違う古い行など）も1行にまとめる。
        # 移動後と同じ綴りの行を残す。
        conn.execute(
            "INSERT OR IGNORE INTO relocate_dups(old_id, new_id) "
            "SELECT file_id, kept_id FROM ("
            f"  SELECT o.file_id, FIRST_VALUE(o.file_id) OVER (PARTITION BY {moved_path} "
            f"    ORDER BY o.path={moved_path} DESC, o.file_id) AS kept_id "
            f"  FROM files o WHERE o.root_id=? AND ({under})"
            ") WHERE file_id<>kept_id",
            (prefix, base, prefix, base, old_id, *under_params),
        )
        check_cancel()
        conn.execute(
            "INSERT OR IGNORE INTO file_tags(file_id, tag_id) "
            "SELECT d.new_id, t.tag_id FROM relocate_dups d JOIN file_tags t ON t.file_id=d.old_id"
        )
        conn.execute(
            "UPDATE files SET tags_initialized=1 WHERE file_id IN (SELECT d.new_id FROM "
            "relocate_dups d JOIN files o ON o.file_id=d.old_id WHERE o.tags_initialized=1)"
        )
        check_cancel()
        conn.execute("DELETE FROM contents WHERE file_id IN (SELECT old_id FROM relocate_dups)")
        conn.execute("DELETE FROM files WHERE file_id IN (SELECT old_id FROM relocate_dups)")
        conn.execute("DROP TABLE relocate_dups")
        conn.execute("DROP TABLE relocate_targets")
        check_cancel()

        conn.execute(
            f"UPDATE files AS o SET root_id=?, path={moved_path} WHERE o.root_id=? AND ({under})",
            (new_id, prefix, base, old_id, *under_params),
        )
        check_cancel()
        remaining = conn.execute("SELECT COUNT(*) FROM files WHERE root_id=?", (old_id,)).fetchone()[0]
        if remaining:
            logger.info("Kept %d rows outside the relocated root: %s", remaining, old_path)
            # 移した分が欠けているので、登録し直されたときに完全な索引として扱わせない。
            conn.execute(
                "UPDATE roots SET file_count=?, scan_partial=1 WHERE root_id=?", (remaining, old_id)
            )
        else:
            conn.execute("DELETE FROM roots WHERE root_id=?", (old_id,))
        check_cancel()
        # 新しい場所はまだ確かめていない。次の更新は必ず完全な走査にする。
        conn.execute(
            "UPDATE roots SET scan_partial=1, "
            "file_count=(SELECT COUNT(*) FROM files WHERE root_id=?) WHERE root_id=?",
            (new_id, new_id),
        )
        conn.execute(
            "DELETE FROM meta WHERE key IN (?, ?)",
            (_quick_scan_meta_key(old_id), _quick_scan_meta_key(new_id)),
        )
        check_cancel()
        return total - remaining

    def remove_orphans(
        self,
        *,
        dry_run: bool = False,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        """実体（実ファイル・実フォルダ）が存在しない索引行を削除する（W4）。

        `dry_run=True` では判定だけ行い、何も削除しない。実行前に
        「何件消えるか」を確認ダイアログで見せるため
        （UI 側は同じ走査を dry-run と本実行の2回行うことになるが、
        削除前に必ず件数を見せるという安全要件を優先する）。

        安全策（`D-37` 参照）:
        - ルート自体が見えない（`os.path.isdir` が False）場合は、そのルートを
          丸ごとスキップする。USB/ネットワークの一時切断を「全部消えた」と
          誤判定しないため。この確認は開始時だけでなく、**各バッチの削除を
          確定する直前にも**行う（`Q-37`）。実行の途中で切断されると、以降の
          `lstat` はすべて `FileNotFoundError` になり、確認を省くと残りの行
          （手動タグを含む）を「実体なし」として消してしまう。見えなくなった
          場合はそのバッチを消さずにそのルートを打ち切り、`interrupted_roots`
          へ入れる（確定済みのバッチは保持される）。
        - `confirmed_orphans`（利用者が確認した件数）が設定されている本実行は、
          この実行で消した件数がそれを超えるバッチを消さずに全体を止め、
          `exceeded_confirmed` を立てる。確認後に状況が変わったまま、確認した
          より多くの索引を黙って消さないため。
        - 1 行ごとの判定は `os.lstat` で行う。`FileNotFoundError` だけを
          「実体無し」とし、`PermissionError` を含むそれ以外の `OSError` は
          「存在する」扱いにする（不明を削除側へ倒さない）。
        - 削除するのは Nodivra 自身の索引行のみ。実ファイル・実フォルダには
          一切触れない。
        - `ORPHAN_BATCH` 件ごとにコミットし、バッチの間でキャンセルできる。
          確定済みのバッチはキャンセル後も保持される（`optimize`/`write` の
          「全体で1トランザクション」とは異なる。孤児削除は各バッチが
          独立して正しいため、逐次確定してよい）。
        - バッチは `files` の `(root_id, path)` 索引の順（パス順）に取る（`Q-43`）。
          `file_id` の順だと、統計情報の無い DB ではバッチごとにルートの全行を
          並べ替える。順序が変わっても、各行を 1 回ずつ確かめる点と、確定の前に
          ルートの存在と確認件数を確かめ直す点は変わらない。
        """
        with self._held_operation_lock():
            return self._remove_orphans_locked(dry_run=dry_run, cancel=cancel, on_progress=on_progress)

    def _remove_orphans_locked(
        self,
        *,
        dry_run: bool = False,
        cancel: CancelToken | None = None,
        on_progress: OnProgress | None = None,
    ) -> dict:
        def is_cancelled() -> bool:
            return cancel is not None and cancel.is_cancelled()

        conn = open_connection(self.db_path)
        size_before = self.database_size()
        checked_total = 0
        deleted_total = 0
        orphans_total = 0
        skipped_roots: list[str] = []
        interrupted_roots: list[str] = []
        confirmed_limit = None if dry_run else self.confirmed_orphans
        exceeded_confirmed = False
        cancelled = False
        try:
            roots = conn.execute("SELECT root_id, path FROM roots ORDER BY root_id").fetchall()
            for root_row in roots:
                if is_cancelled():
                    cancelled = True
                    break
                root_id = int(root_row["root_id"])
                root_path = str(root_row["path"])
                if not os.path.isdir(root_path):
                    skipped_roots.append(root_path)
                    continue
                row_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM files WHERE root_id=?", (root_id,)
                    ).fetchone()[0]
                )
                if row_count == 0:
                    continue
                checked = 0
                deleted_in_root = 0
                # バッチのキーは `path`（`files` の `(root_id, path)` 自動索引の範囲検索）。
                # `file_id` で並べると、統計情報の無い DB ではバッチごとにルートの全行を
                # 読んで一時 B-tree で並べ替えてしまう（R7、`Q-43`）。`path` は索引の順で
                # そのまま取れ、並べ替えが要らない。パスは `NOT NULL` なので空文字列が先頭より前。
                last_path = ""
                while True:
                    if is_cancelled():
                        cancelled = True
                        break
                    batch = conn.execute(
                        "SELECT file_id, path FROM files WHERE root_id=? AND path>? "
                        "ORDER BY path LIMIT ?",
                        (root_id, last_path, ORPHAN_BATCH),
                    ).fetchall()
                    if not batch:
                        break
                    orphan_ids = [
                        int(entry["file_id"])
                        for entry in batch
                        if _entry_is_orphaned(str(entry["path"]))
                    ]
                    if is_cancelled():
                        cancelled = True
                        break
                    if orphan_ids and not os.path.isdir(root_path):
                        # このバッチの `lstat` 結果は、見えなくなった後のものかもしれない。
                        # 孤児として数えも消しもせず、このルートの確認を打ち切る。
                        logger.warning(
                            "Orphan check stopped: root became unreachable during the run: %s",
                            root_path,
                        )
                        interrupted_roots.append(root_path)
                        break
                    if (
                        orphan_ids
                        and confirmed_limit is not None
                        and deleted_total + len(orphan_ids) > confirmed_limit
                    ):
                        # 利用者が確認した件数を超える。超えるバッチは消さずに全体を止める。
                        logger.warning(
                            "Orphan removal stopped: found more than the %d confirmed items",
                            confirmed_limit,
                        )
                        orphans_total += len(orphan_ids)
                        exceeded_confirmed = True
                        break
                    if orphan_ids and not dry_run:
                        conn.executemany(
                            "DELETE FROM files WHERE file_id=?",
                            [(fid,) for fid in orphan_ids],
                        )
                        # root_status() は roots.file_count を表示するため、孤児削除後も
                        # 同じコミット内で実際の件数へそろえる。バッチごとに
                        # COUNT(*) し直すと大規模ルートで二乗的になるため、開始時に
                        # 得た正確な件数から、この実行で確定した削除数を引く。
                        deleted_in_root += len(orphan_ids)
                        conn.execute(
                            "UPDATE roots SET file_count=? WHERE root_id=?",
                            (row_count - deleted_in_root, root_id),
                        )
                    if is_cancelled():
                        conn.rollback()
                        cancelled = True
                        break
                    conn.commit()
                    if not dry_run:
                        deleted_total += len(orphan_ids)
                    orphans_total += len(orphan_ids)
                    checked += len(batch)
                    checked_total += len(batch)
                    last_path = str(batch[-1]["path"])
                    if on_progress is not None:
                        on_progress({
                            "phase": "orphan", "root": root_path,
                            "done": checked, "total": row_count,
                            "current": f"実体を確認中... ({checked:,}/{row_count:,})",
                        })
                if cancelled or exceeded_confirmed:
                    break
        finally:
            conn.close()
        return {
            "removed": not cancelled and not exceeded_confirmed,
            "cancelled": cancelled,
            "dry_run": dry_run,
            "checked": checked_total,
            "orphans": orphans_total,
            "deleted": deleted_total,
            "skipped_roots": skipped_roots,
            "interrupted_roots": interrupted_roots,
            "exceeded_confirmed": exceeded_confirmed,
            "size_before": size_before,
            "size_after": self.database_size(),
        }

    def database_size(self) -> int:
        """インデックス DB のディスク使用量（WAL を含む）をバイトで返す。"""
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path.with_name(self.db_path.name + suffix)
            with contextlib.suppress(OSError):
                total += p.stat().st_size
        return total

    def optimize_database(
        self,
        on_progress: OnProgress | None = None,
        cancel: CancelToken | None = None,
    ) -> dict:
        """インデックス DB を最適化する（FTS 統合・統計更新・断片化解消・WAL 切詰め）。

        VACUUM で削除跡の空き領域を回収し、ファイルの断片化を解消する。
        大きな DB では時間がかかるため、UI からはバックグラウンドで呼ぶ。
        インデックス更新と同時に実行してはならない（呼び出し側で排他する）。
        キャンセル時は実行中の SQLite 文を progress handler で中断し、
        完了済みの前段階だけを残した整合した状態で戻る。
        """
        with self._held_operation_lock():
            return self._optimize_database_locked(on_progress=on_progress, cancel=cancel)

    def _optimize_database_locked(
        self,
        on_progress: OnProgress | None = None,
        cancel: CancelToken | None = None,
    ) -> dict:
        def note(step_index: int) -> None:
            if on_progress is not None:
                on_progress({
                    "phase": "optimize", "root": "",
                    "done": step_index, "total": len(_OPTIMIZE_STEPS),
                    "current": _OPTIMIZE_STEPS[step_index],
                })

        def is_cancelled() -> bool:
            return cancel is not None and cancel.is_cancelled()

        size_before = self.database_size()
        if is_cancelled():
            return {
                "size_before": size_before,
                "size_after": size_before,
                "cancelled": True,
            }

        conn = open_connection(self.db_path)
        cancelled = False
        try:
            if cancel is not None:
                conn.set_progress_handler(lambda: 1 if cancel.is_cancelled() else 0, 1000)

            note(0)
            if is_cancelled():
                raise _OptimizationCancelledError
            try:
                # v4以前の差分方式で使っていた未参照インデックスを、明示的な
                # バックグラウンド最適化時にだけ削除する。
                conn.execute("DROP INDEX IF EXISTS idx_files_root_generation")
                conn.execute("INSERT INTO content_fts(content_fts) VALUES('optimize')")
                conn.commit()
            except sqlite3.Error as exc:
                if is_cancelled() or "interrupt" in str(exc).lower():
                    raise _OptimizationCancelledError from exc
                logger.exception("FTS optimize failed")
                conn.rollback()

            note(1)
            if is_cancelled():
                raise _OptimizationCancelledError
            conn.execute("ANALYZE")
            conn.commit()

            note(2)
            if is_cancelled():
                raise _OptimizationCancelledError
            conn.execute("VACUUM")

            note(3)
            if is_cancelled():
                raise _OptimizationCancelledError
            checkpoint = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            conn.commit()
            if on_progress is not None:
                on_progress({
                    "phase": "optimize", "root": "",
                    "done": len(_OPTIMIZE_STEPS), "total": len(_OPTIMIZE_STEPS),
                    "current": "DB最適化が完了しました",
                })
        except _OptimizationCancelledError:
            conn.rollback()
            cancelled = True
        except sqlite3.Error as exc:
            if is_cancelled() or "interrupt" in str(exc).lower():
                conn.rollback()
                cancelled = True
            else:
                conn.rollback()
                raise
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()
        checkpoint_busy = bool(checkpoint[0]) if "checkpoint" in locals() and checkpoint else False
        return self._optimize_result(size_before, cancelled, checkpoint_busy=checkpoint_busy)

    def _optimize_result(self, size_before: int, cancelled: bool, *, checkpoint_busy: bool = False) -> dict:
        return {
            "size_before": size_before,
            "size_after": self.database_size(),
            "cancelled": cancelled,
            "checkpoint_busy": checkpoint_busy,
        }

    def any_indexed(self, root_paths: list[str]) -> bool:
        """いずれかのルートがインデックス済みかを軽量に判定する（UI スレッド向け）。"""
        if not root_paths:
            return False
        placeholders = ",".join("?" for _ in root_paths)
        conn = open_connection(self.db_path)
        try:
            row = conn.execute(
                f"SELECT 1 FROM roots WHERE path IN ({placeholders})"
                " AND last_indexed_at IS NOT NULL LIMIT 1",
                root_paths,
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def indexed_root_paths(self, root_paths: list[str]) -> set[str]:
        """完走済みの索引を持つルートだけを返す軽量な状態 API。"""
        if not root_paths:
            return set()
        placeholders = ",".join("?" for _ in root_paths)
        conn = open_connection(self.db_path)
        try:
            rows = conn.execute(
                f"SELECT path FROM roots WHERE path IN ({placeholders}) "
                "AND last_indexed_at IS NOT NULL",
                root_paths,
            ).fetchall()
            return {str(row["path"]) for row in rows}
        finally:
            conn.close()

    def incomplete_content_roots(self, root_paths: list[str]) -> set[str]:
        """内容索引に未処理が残っているルートを返す（内容検索の警告用）。

        名前検索は公開済みでも、内容抽出が中断・未完了なら内容検索の結果は
        不完全になり得る。黙って欠落させないため、UI へ提示する。
        """
        if not root_paths:
            return set()
        placeholders = ",".join("?" for _ in root_paths)
        conn = open_connection(self.db_path)
        try:
            rows = conn.execute(
                f"SELECT path FROM roots WHERE path IN ({placeholders}) "
                "AND last_indexed_at IS NOT NULL "
                "AND (content_complete=0 OR content_available=0)",
                root_paths,
            ).fetchall()
            return {str(row["path"]) for row in rows}
        finally:
            conn.close()

    def root_status(self, root_paths: list[str]) -> dict[str, dict]:
        """各ルートのインデックス状態。UI のステータス表示用。"""
        conn = open_connection(self.db_path)
        try:
            out: dict[str, dict] = {}
            for path in root_paths:
                row = conn.execute(
                    "SELECT root_id, last_indexed_at, file_count, scan_partial, "
                    "content_complete, content_available "
                    "FROM roots WHERE path=?",
                    (path,),
                ).fetchone()
                if row is None or row["last_indexed_at"] is None:
                    out[path] = {"indexed": False}
                    continue
                # 上限まで取得できた本文も検索可能な索引件数に含める。
                content_row = conn.execute(
                    "SELECT COUNT(*) AS c FROM files WHERE root_id=? "
                    "AND content_status IN ('OK', 'TRUNCATED')",
                    (row["root_id"],),
                ).fetchone()
                out[path] = {
                    "indexed": True,
                    "last_indexed_at": row["last_indexed_at"],
                    "file_count": row["file_count"],
                    "content_count": content_row["c"],
                    "scan_partial": bool(row["scan_partial"]),
                    "content_complete": bool(row["content_complete"]),
                    "content_available": bool(row["content_available"]),
                }
            return out
        finally:
            conn.close()

    def list_tags(self) -> list[tuple[str, int]]:
        conn = open_connection(self.db_path)
        try:
            rows = conn.execute(
                "SELECT t.name, COUNT(ft.file_id) AS count FROM tags t "
                "LEFT JOIN file_tags ft ON ft.tag_id=t.tag_id "
                "GROUP BY t.tag_id ORDER BY t.name COLLATE NOCASE"
            ).fetchall()
            return [(str(row["name"]), int(row["count"])) for row in rows]
        finally:
            conn.close()


def _ensure_temp_capacity(
    conn: sqlite3.Connection,
    *,
    location: Path | None = None,
) -> None:
    """Abort before SQLite's disk-backed scan table exhausts the temp drive."""
    if location is not None:
        used = location.stat().st_size if location.exists() else 0
        temp_path = str(location.parent)
    else:
        page_count = int(conn.execute("PRAGMA temp.page_count").fetchone()[0])
        page_size = int(conn.execute("PRAGMA temp.page_size").fetchone()[0])
        used = page_count * page_size
        temp_path = None
    # テスト用の最小接続や古いSQLiteではdatabase_listを持たないことがある。
    with contextlib.suppress(Exception):  # noqa: BLE001 - capacity guard must retain its fallback
        rows = conn.execute("PRAGMA database_list").fetchall()
        for _seq, name, filename in rows:
            if name == "temp" and filename:
                temp_path = filename
                break
    # SQLiteが実際のTEMPファイルの場所を公開しない環境だけ、Pythonのtempdirへ戻す。
    free = shutil.disk_usage(temp_path or tempfile.gettempdir()).free
    # 同時に最大2件の走査スナップショットとwriter側のコピーが存在し得る。
    # 現在サイズの2倍を残し、空き領域を使い切る前に安全に失敗させる。
    reserve = max(TEMP_FREE_RESERVE, used * 2)
    if free < reserve:
        raise OSError(
            "インデックス走査用の一時領域が不足しています。"
            f" 一時使用量: {used / (1024 ** 2):.1f} MiB、"
            f"空き容量: {free / (1024 ** 2):.1f} MiB。"
            " 一時ドライブの空き容量を増やしてから再実行してください。"
        )

