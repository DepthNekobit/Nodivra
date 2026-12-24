"""Bounded-memory filesystem walker used by live search and indexing."""

from __future__ import annotations

import fnmatch
import logging
import os
import queue
import re
import stat as stat_module
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field

from nodivra.core.models import FileHit
from nodivra.services import network_throttle
from nodivra.services.control import CancelToken
from nodivra.services.network_throttle import AdaptiveGate, GateUnresponsiveError

_HIDDEN_ATTR = getattr(stat_module, "FILE_ATTRIBUTE_HIDDEN", 0x2)
_REPARSE_TAG_MOUNT_POINT = getattr(stat_module, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
_REPARSE_TAG_SYMLINK = getattr(stat_module, "IO_REPARSE_TAG_SYMLINK", 0xA000000C)
_SCAN_BATCH_SIZE = 512
_MAX_SCAN_WORKERS = 64
_TASKS_PER_WORKER = 4
_BATCHES_PER_WORKER = 2
_WORKER_JOIN_GRACE_SECONDS = 0.25

# Python cannot forcibly stop a thread that is blocked inside a filesystem
# call.  A process-wide permit pool keeps repeated cancellations from creating
# an unbounded number of abandoned daemon threads.  A permit is held until the
# worker really exits, including after the iterator has returned to its caller.
_SCAN_THREAD_PERMITS = threading.BoundedSemaphore(_MAX_SCAN_WORKERS)

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class ScanBatch:
    """Entries discovered from one directory, capped to a bounded size."""

    dir_path: str
    files: list[FileHit] = field(default_factory=list)
    error_count: int = 0
    # 削除を安全に狭めるため、読み切れなかったディレクトリだけを伝える。
    error_paths: list[str] = field(default_factory=list)
    dir_count: int = 1
    # P1-a: クイック更新でmtime不変のため列挙しなかったディレクトリ。
    # 省略したディレクトリ自身と、その直下の行だけを「削除しない」保護に使う（R4。サブツリー
    # 全体を守る error_paths とは違い、その下のディレクトリは必ず見に行かれる）。失敗ではなく
    # 意図した省略なので別枠で伝える（利用者への通知文言を分けるため）。
    skipped_paths: list[str] = field(default_factory=list)
    # Q-38: 接続先が応答しない（許可を握った読み取りが戻らない）ため読めなかった。
    # error_count / error_paths にも含まれる（削除の保護は通常のエラーと同じ）。
    unresponsive: bool = False


@dataclass(slots=True)
class _OpenDirectory:
    path: str
    iterator: object
    scope_root_key: str
    files: list[FileHit] = field(default_factory=list)
    error_count: int = 0
    error_paths: list[str] = field(default_factory=list)
    unresponsive: bool = False


@dataclass(frozen=True, slots=True)
class _RootScope:
    path: str
    logical_key: str


def _is_hidden(entry: os.DirEntry, include_hidden: bool) -> bool:
    if include_hidden:
        return False
    if entry.name.startswith("."):
        return True
    if os.name != "nt":
        return False
    try:
        return bool(getattr(entry.stat(follow_symlinks=False), "st_file_attributes", 0) & _HIDDEN_ATTR)
    except OSError:
        return False


def _is_link_or_junction_stat(stat_result) -> bool:
    """`lstat`の結果が、シンボリックリンクまたはジャンクション（再解析点）か。

    `_is_cycle_risk`と同じ判定を、`DirEntry`ではなく`os.lstat`の結果に対して行う。
    クイック更新が既知のパスを個別に確かめるとき、`DirEntry`は無く、`os.stat`は
    リンク先をたどってしまうため、先にこれで見分ける（`Q-39`）。
    """
    if stat_module.S_ISLNK(stat_result.st_mode):
        return True
    tag = getattr(stat_result, "st_reparse_tag", 0)
    return tag in (_REPARSE_TAG_MOUNT_POINT, _REPARSE_TAG_SYMLINK)


def _link_stat(path: str):
    """`path`がリンク・ジャンクションなら`os.lstat`の結果、そうでなければ`None`。"""
    result = os.lstat(path)
    return result if _is_link_or_junction_stat(result) else None


def _is_cycle_risk(entry: os.DirEntry) -> bool:
    if os.name != "nt":
        return False
    # A stat failure is a real scan error, not a silent reason to skip a
    # subtree.  The caller records it so deletion is deferred safely.
    tag = getattr(entry.stat(follow_symlinks=False), "st_reparse_tag", 0)
    return tag in (_REPARSE_TAG_MOUNT_POINT, _REPARSE_TAG_SYMLINK)


def _entry_ext(name: str) -> str:
    stem, _sep, tail = name.rpartition(".")
    return tail.lower() if stem else ""


def _close_scandir(iterator: object) -> None:
    close = getattr(iterator, "close", None)
    if close is not None:
        with suppress(OSError):
            close()


def _mtime_matches(recorded: float, current: float) -> bool:
    """P1-a: ディレクトリの既知mtimeと、今読み直したmtimeを比較する。

    Windowsでは同じディレクトリに対して`os.DirEntry.stat()`（scandir()の列挙
    時点でOS側にキャッシュされた値。`known_dir_mtimes`の記録元）と、独立した
    `os.stat()`呼び出し（この関数が比較する側）が、実測でミリ秒未満のオーダーで
    恒久的に食い違うことを確認した（一時的なsettle待ちでは解決しない。CIで
    複数ディレクトリ・複数回にわたり再現）。整数秒への切り捨てで吸収する
    （FAT32等の2秒粒度の記録媒体とも整合する、mtime比較の一般的な粒度）。
    """
    return int(recorded) == int(current)


def _logical_path_key(path: str) -> str:
    """Return a lexical boundary identity without touching the filesystem."""
    normalized = os.path.normpath(path)
    return os.path.normcase(normalized) if os.name == "nt" else normalized


def _logical_is_strict_descendant(candidate: str, root: str) -> bool:
    if candidate == root:
        return False
    try:
        return os.path.commonpath((candidate, root)) == root
    except ValueError:
        # Different Windows drives/UNC shares have no common path.
        return False


def _prepare_root_scopes(
    roots: list[str],
    *,
    cancel: CancelToken | None = None,
) -> tuple[list[_RootScope], dict[str, frozenset[str]]]:
    """Deduplicate logical roots and assign lexical children to one owner.

    Registered roots are identified by normalized display path, matching the
    persistent index contract.  Junction, symlink, drive-letter, and UNC aliases
    therefore remain separate logical roots.  Each lexical child adds at most
    one boundary, keeping resident metadata linear in the root count.
    """
    scopes: list[_RootScope] = []
    seen: set[str] = set()
    for root in roots:
        if cancel is not None and cancel.is_cancelled():
            break
        normalized = os.path.normpath(root)
        logical_key = _logical_path_key(normalized)
        if logical_key in seen:
            continue
        seen.add(logical_key)
        scopes.append(
            _RootScope(
                path=normalized,
                logical_key=logical_key,
            )
        )

    mutable_boundaries: dict[str, set[str]] = {
        scope.logical_key: set() for scope in scopes
    }
    for child in scopes:
        if cancel is not None and cancel.is_cancelled():
            break
        ancestors = [
            candidate
            for candidate in scopes
            if _logical_is_strict_descendant(
                child.logical_key,
                candidate.logical_key,
            )
        ]
        if not ancestors:
            continue
        # All ancestors of one path are nested; the longest key is nearest.
        owner = max(ancestors, key=lambda candidate: len(candidate.logical_key))
        mutable_boundaries[owner.logical_key].add(child.logical_key)

    return scopes, {
        scope_key: frozenset(boundaries)
        for scope_key, boundaries in mutable_boundaries.items()
    }


def iter_scan_batches(
    roots: list[str],
    *,
    excluded_dirs: list[str],
    excluded_extensions: list[str] | None = None,
    excluded_globs: list[str] | None = None,
    excluded_regexes: list[str] | None = None,
    include_hidden: bool,
    workers: int,
    cancel: CancelToken,
    known_dir_mtimes: dict[str, float] | None = None,
    known_dir_paths: Iterable[str] | None = None,
) -> Iterator[ScanBatch]:
    """Walk roots concurrently with queues bounded by the worker count.

    Workers enqueue a small number of child directories.  When the task queue is
    full they descend inline, retaining only the current path depth rather than a
    directory-wide child list.  Result batches are bounded too, so a slow
    consumer cannot make memory grow with the index size.

    A known directory that is a symlink or a junction is never opened by the
    quick check (`Q-39`): ``os.stat`` would follow it and its target's mtime
    never matches the link's own recorded one, so it would be enumerated as if
    it were a real directory.  Only the link's own row is re-emitted, exactly
    as a full scan registers it (P9).

    `known_dir_mtimes` (P1-a, quick update): maps a previously indexed
    directory's exact path (matched verbatim against the paths this walker
    itself produces, not case-folded or otherwise normalized; a spelling
    that does not match exactly is simply treated as unknown and scanned in
    full) to its mtime as last recorded.  When a directory being opened
    matches this map and its current `stat().st_mtime` is unchanged, this
    skips `os.scandir()` for it entirely (the caller is told via
    `ScanBatch.skipped_paths` to leave that directory's own row and its direct
    children's rows alone; R4) and instead schedules its previously known
    direct subdirectories for their own individual check, without ever discovering
    or re-stating files inside it.  A directory's own mtime does not change
    when an existing child file's *content* is overwritten in place, so this
    cannot detect that case; it only detects additions, removals, and
    renames of direct children.  Pass `None` (the default) to always do a
    full live enumeration, matching prior behaviour exactly.

    `known_dir_paths` (R4, `Q-40`): every previously indexed directory of the
    root, including those left out of `known_dir_mtimes` because their mtime
    lies inside the caller's racy window.  When a directory is skipped, *all*
    of its known direct subdirectories are scheduled for their own check,
    skippable or not; one that is not in `known_dir_mtimes` is simply
    enumerated (and its own row re-emitted, like any child reached from a
    skipped parent).  A skipped parent's direct children are therefore always
    either skipped themselves or listed afresh, which is what lets the indexer
    protect only the skipped directory and its direct children rather than its
    whole subtree.  Defaults to the keys of `known_dir_mtimes`.
    """
    if cancel.is_cancelled():
        return
    root_scopes, scope_boundaries = _prepare_root_scopes(roots, cancel=cancel)
    if cancel.is_cancelled():
        return
    if not root_scopes:
        return
    # P1-a: 既知ディレクトリの一覧から「親→直下の子ディレクトリ」の対応を
    # 一度だけ作る。ファイル本体は保持しない（ディレクトリのpath文字列だけ
    # なので、ディレクトリ数に比例するだけでファイル総数には依存しない）。
    # `files.path`の他の比較と同様、大文字小文字は区別しない正規化はせず
    # 完全一致で扱う（過去に記録された時点と綴りが変わっていれば、単純に
    # 「既知ではない」として通常どおり列挙し直す。安全側に倒れる）。
    known_children_by_parent: dict[str, list[str]] = {}
    if known_dir_mtimes:
        for known_path in (known_dir_paths if known_dir_paths is not None else known_dir_mtimes):
            parent = os.path.dirname(known_path)
            known_children_by_parent.setdefault(parent, []).append(known_path)
    # ネットワークルート（UNC/マップドライブ）だけ、接続先ごとに共有する可変の
    # 同時実行ゲートを通す。ローカルルートは None のままで、以下のゲート適用箇所は
    # すべて no-op になる。
    scope_gates: dict[str, AdaptiveGate | None] = {
        scope.logical_key: network_throttle.get_gate(scope.path) for scope in root_scopes
    }
    try:
        worker_count = int(workers)
    except (TypeError, ValueError):
        worker_count = 1
    worker_count = min(_MAX_SCAN_WORKERS, max(1, worker_count))
    excluded = {entry.casefold() for entry in excluded_dirs}
    excluded_exts = {entry.lower().lstrip(".") for entry in (excluded_extensions or [])}
    glob_patterns = [pattern.casefold() for pattern in (excluded_globs or [])]
    regex_patterns = []
    for pattern in excluded_regexes or []:
        try:
            regex_patterns.append(re.compile(pattern, re.IGNORECASE))
        except re.error:
            logger.warning("Ignoring invalid exclusion regex: %r", pattern)

    def excluded_by_rule(path: str, name: str, *, is_dir: bool) -> bool:
        """名前・相対パスのどちらにもglob/regexを適用し、設定は全ルート共通にする。"""
        folded_name = name.casefold()
        normalized_path = path.replace("\\", "/")
        if not is_dir and _entry_ext(name) in excluded_exts:
            return True
        if glob_patterns:
            # P12: casefold()はglob_patternsの件数に関わらずエントリ毎に
            # 一定回数で済むよう、パターンのループの外で一度だけ計算する。
            folded_path = normalized_path.casefold()
            if any(
                fnmatch.fnmatchcase(folded_name, pattern)
                or fnmatch.fnmatchcase(folded_path, pattern)
                for pattern in glob_patterns
            ):
                return True
        return any(pattern.search(name) or pattern.search(normalized_path) for pattern in regex_patterns)
    # (path, scope_root_key, from_skip). from_skip は「省略された親から予約された
    # 既知の子ディレクトリ」を示す。その子は親の列挙で FileHit を得ていないため、
    # mtime 不一致で再列挙するときは自分自身の行も更新する必要がある。
    task_queue: queue.Queue[tuple[str, str, bool]] = queue.Queue(
        maxsize=max(1, worker_count * _TASKS_PER_WORKER)
    )
    result_queue: queue.Queue[ScanBatch] = queue.Queue(
        maxsize=max(1, worker_count * _BATCHES_PER_WORKER)
    )
    stop = threading.Event()
    all_done = threading.Event()
    state_lock = threading.Lock()
    outstanding = 0
    roots_seeded = False

    def should_stop() -> bool:
        return stop.is_set() or cancel.is_cancelled()

    def adjust_outstanding(delta: int) -> None:
        nonlocal outstanding
        with state_lock:
            outstanding += delta
            if roots_seeded and outstanding == 0:
                all_done.set()

    def try_schedule(path: str, scope_root_key: str, *, from_skip: bool = False) -> bool:
        nonlocal outstanding
        if should_stop():
            return False
        # Count first so a fast consumer cannot finish before it is visible.
        with state_lock:
            outstanding += 1
        try:
            task_queue.put_nowait((path, scope_root_key, from_skip))
            return True
        except queue.Full:
            with state_lock:
                outstanding -= 1
            return False

    def mark_roots_seeded() -> None:
        nonlocal roots_seeded
        with state_lock:
            roots_seeded = True
            if outstanding == 0:
                all_done.set()

    def emit(batch: ScanBatch) -> bool:
        while not should_stop():
            try:
                result_queue.put(batch, timeout=0.05)
                return True
            except queue.Full:
                continue
        return False

    def flush_directory(state: _OpenDirectory, *, complete: bool) -> bool:
        if not (state.files or state.error_count or complete):
            return True
        batch = ScanBatch(
            dir_path=state.path,
            files=state.files,
            error_count=state.error_count,
            error_paths=state.error_paths,
            dir_count=1 if complete else 0,
            unresponsive=state.unresponsive,
        )
        state.files = []
        state.error_count = 0
        state.error_paths = []
        state.unresponsive = False
        return emit(batch)

    def emit_unresponsive(path: str) -> int:
        """応答しない接続先のディレクトリを、読めなかったエラーとして記録する（Q-38）。

        許可を取れずに待ち続けると、キャンセルしない限り走査が終わらない。
        エラーパスに入れるので、配下の既存の行は削除から保護される（`D-51`）。
        """
        logger.warning("Network host is unresponsive; not reading %s", path)
        if emit(
            ScanBatch(
                dir_path=path, error_count=1, error_paths=[path], dir_count=1, unresponsive=True
            )
        ):
            return push_handled
        return push_stopped

    # push_directory return states.  "handled" is an open error that was
    # already emitted to the consumer.
    push_stopped = 0
    push_handled = 1
    push_opened = 2

    def push_directory(
        stack: list[_OpenDirectory], path: str, scope_root_key: str, *, from_skip: bool = False
    ) -> int:
        if should_stop():
            return push_stopped
        gate = scope_gates.get(scope_root_key)
        self_hit: FileHit | None = None

        if known_dir_mtimes is not None and (path in known_dir_mtimes or from_skip):
            # R4: 省略した親から予約された子は、既知のmtimeの表に無くても（窓の内側のため外れて
            # いても）ここで自分のmtimeを確かめ、行を返してから列挙する。親が省略されたため、
            # 親の列挙による行も得られないからである。
            # P1-a: 完全なscandir()（全エントリの列挙と各エントリのstat）の代わりに、
            # ディレクトリ自身への軽量なstat()一回でmtimeを確認する。既存の
            # scandir()経路と同じ方法でゲート（AdaptiveGate）を通す。
            check_acquired = False
            if gate is not None:
                try:
                    if not gate.acquire(should_stop=should_stop):
                        return push_stopped
                except GateUnresponsiveError:
                    return emit_unresponsive(path)
                check_acquired = True
            check_started = time.monotonic()
            stat_failed = False
            current_mtime: float | None = None
            link_stat = None
            try:
                # `os.stat`はリンク・ジャンクションの先をたどるため、記録済みの（リンク自身の）
                # mtimeと必ず食い違い、リンク先を列挙してしまう（Q-39）。先に見分ける。
                link_stat = _link_stat(path)
                if link_stat is None:
                    current_mtime = os.stat(path).st_mtime
            except OSError:
                stat_failed = True
                if check_acquired:
                    gate.record_error()
            else:
                if check_acquired:
                    gate.record_success(time.monotonic() - check_started)
            finally:
                if check_acquired:
                    gate.release()
            if link_stat is not None:
                # P9と同じ扱い: リンク自身の行だけを登録し、中へは入らない。親が省略
                # されたためこの行は親の列挙では出てこないので、ここで出しておく。
                # `skipped_paths`には入れない（リンク先の配下を保護しないため）。
                link_hit = FileHit(
                    path, os.path.basename(path), "", os.path.dirname(path), 0,
                    link_stat.st_mtime, is_dir=True,
                )
                if not emit(ScanBatch(dir_path=path, files=[link_hit], dir_count=0)):
                    return push_stopped
                return push_handled
            known_mtime = known_dir_mtimes.get(path)
            if known_mtime is not None and not stat_failed and _mtime_matches(known_mtime, current_mtime):
                if not emit(ScanBatch(dir_path=path, skipped_paths=[path], dir_count=1)):
                    return push_stopped
                # 既知の直下の子ディレクトリだけを個別に予約する。ファイル本体は
                # 一切読まないため、このディレクトリの子ファイルの追加・削除・
                # リネームはここでは検知されない（親のmtime不変を確認済みなので
                # 直下の子ファイル一覧は変わっていないはずという前提）。子ディレ
                # クトリ側は自分自身のmtimeを個別に再確認するので、孫以下の変更
                # はそちらで正しく検知される。
                for child_path in known_children_by_parent.get(path, []):
                    if should_stop():
                        return push_stopped
                    if try_schedule(child_path, scope_root_key, from_skip=True):
                        continue
                    # タスクキューが満杯の場合は、通常経路の呼び出し元と同じく
                    # この場で（現在のワーカーのスタック上に）開いてしまう。
                    # 変化していた子はここで stack に積まれるので、呼び出し元は
                    # push_handled を「stack が空」とは解釈してはならない。
                    if push_directory(stack, child_path, scope_root_key, from_skip=True) == push_stopped:
                        return push_stopped
                return push_handled
            # mtimeが変化していた、またはstat()自体が失敗した場合は、下の
            # 通常のscandir()経路にフォールスルーする（stat失敗はscandir()の
            # 失敗として通常のエラー記録に委ねる）。
            if from_skip and not stat_failed:
                # 省略された親から予約された子は、親の列挙による FileHit を
                # 持たない。ここで自分の行を更新しておかないと、次回以降も
                # 古い mtime と不一致のまま毎回フル走査され、省略へ戻れない。
                self_hit = FileHit(
                    path, os.path.basename(path), "", os.path.dirname(path), 0, current_mtime, is_dir=True
                )

        acquired = False
        if gate is not None:
            try:
                if not gate.acquire(should_stop=should_stop):
                    # Cancelled while waiting for a permit: never held one, so
                    # there is nothing to release.
                    return push_stopped
            except GateUnresponsiveError:
                return emit_unresponsive(path)
            acquired = True
        started = time.monotonic()
        try:
            iterator = os.scandir(path)
        except OSError:
            iterator = None
            if acquired:
                gate.record_error()
        else:
            if acquired:
                gate.record_success(time.monotonic() - started)
        finally:
            if acquired:
                gate.release()
        if iterator is None:
            # 受け渡しはキューの空き待ちになり得るので、許可を返した後で行う。
            if emit(ScanBatch(dir_path=path, error_count=1, error_paths=[path], dir_count=1)):
                return push_handled
            return push_stopped
        opened = _OpenDirectory(path=path, iterator=iterator, scope_root_key=scope_root_key)
        if self_hit is not None:
            opened.files.append(self_hit)
        stack.append(opened)
        return push_opened

    def process_tree(start_path: str, scope_root_key: str, from_skip: bool = False) -> None:
        stack: list[_OpenDirectory] = []
        # push_handled でも、省略分岐がキュー満杯時に変化した子を stack へ
        # 積んでいることがある。空の stack は下の while が自然に抜けるので、
        # ここで早期 return してよいのは中断のときだけ。
        if push_directory(stack, start_path, scope_root_key, from_skip=from_skip) == push_stopped:
            return
        try:
            while stack and not should_stop():
                state = stack[-1]
                # 途中の受け渡しは、許可を何も持っていないここでだけ行う。受け渡しは消費側を
                # 待つことがあり、消費側（ハッシュ検証）は同じゲートの許可を待つため、許可を
                # 持ったまま待つと互いに進めなくなる。待ち時間も応答時間に含めない。
                # 1回の繰り返しで増える行は最大1件なので、1バッチは上限を超えない。
                if len(state.files) >= _SCAN_BATCH_SIZE and not flush_directory(
                    state, complete=False
                ):
                    return
                gate = scope_gates.get(state.scope_root_key)
                # next() is what actually performs the directory-enumeration
                # fetch for a network target (os.scandir()'s open call alone
                # does not fetch every entry up front), so it must be gated
                # too, not just push_directory()'s initial scandir() open.
                acquired = False
                if gate is not None:
                    try:
                        if not gate.acquire(should_stop=should_stop):
                            return
                    except GateUnresponsiveError:
                        # このディレクトリの残りは読めない。読めた分は出し、
                        # ディレクトリ自体をエラーとして記録して次へ進む。
                        logger.warning("Network host is unresponsive; stopped reading %s", state.path)
                        state.error_count += 1
                        state.error_paths.append(state.path)
                        state.unresponsive = True
                        _close_scandir(state.iterator)
                        stack.pop()
                        if not flush_directory(state, complete=True):
                            return
                        continue
                    acquired = True
                started = time.monotonic()
                try:
                    entry = next(state.iterator)
                except StopIteration:
                    if acquired:
                        gate.record_success(time.monotonic() - started)
                        gate.release()
                    _close_scandir(state.iterator)
                    stack.pop()
                    if not flush_directory(state, complete=True):
                        return
                    continue
                except OSError:
                    if acquired:
                        gate.record_error()
                        gate.release()
                    state.error_count += 1
                    state.error_paths.append(state.path)
                    _close_scandir(state.iterator)
                    stack.pop()
                    if not flush_directory(state, complete=True):
                        return
                    continue
                except BaseException:
                    # 想定外の失敗でも、許可を持ったまま worker() のエラー受け渡しへ進まない。
                    if acquired:
                        gate.release()
                    raise

                # The permit acquired above stays held through this entry's
                # processing below (attribute checks + stat()): one gated
                # unit of work per discovered entry, covering both learning
                # about it and examining it.
                had_error = False
                did_real_stat = False
                released = False
                try:
                    # P9 (レビュー指摘で修正): ディレクトリを指す
                    # シンボリックリンクは、`is_dir(follow_symlinks=False)`
                    # （下のブランチ）が真にならない場合がある。リンクそのもの
                    # は「ディレクトリ」ではなく「リンク」という別種別として
                    # 報告されるためで、その場合は後続の
                    # `is_file(follow_symlinks=False)` も真にならず、通常の
                    # 分岐だけではエントリ自体が完全に見えなくなる
                    # （ジャンクションは`_is_cycle_risk`が拾えていたが、
                    # ディレクトリシンボリックリンクは拾えていなかった）。
                    # そのため通常のディレクトリ/ファイル判定より先に
                    # `is_symlink()`で検出し、リンク先がディレクトリの場合は
                    # ここで登録して中へは入らない。リンク先がファイル、また
                    # は壊れたリンクで解決できない場合は、下の通常の判定
                    # （＝実質的に何もヒットせずスキップされる）へ委ねる。
                    try:
                        is_link = entry.is_symlink()
                    except OSError:
                        is_link = False
                    if is_link:
                        try:
                            link_is_dir = entry.is_dir(follow_symlinks=True)
                        except OSError:
                            link_is_dir = False
                        if link_is_dir:
                            if entry.name.casefold() in excluded or excluded_by_rule(
                                entry.path, entry.name, is_dir=True
                            ) or _is_hidden(
                                entry, include_hidden
                            ):
                                continue
                            stat = entry.stat(follow_symlinks=False)
                            did_real_stat = True
                            state.files.append(
                                FileHit(
                                    entry.path,
                                    entry.name,
                                    "",
                                    state.path,
                                    0,
                                    stat.st_mtime,
                                    is_dir=True,
                                )
                            )
                            # 循環を避けるため中へは入らない（エントリ自体は
                            # 上で登録済みなので名前検索には出てくる）。
                            continue

                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.casefold() in excluded or excluded_by_rule(
                            entry.path, entry.name, is_dir=True
                        ) or _is_hidden(
                            entry, include_hidden
                        ):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                        did_real_stat = True
                        state.files.append(
                            FileHit(
                                entry.path,
                                entry.name,
                                "",
                                state.path,
                                0,
                                stat.st_mtime,
                                is_dir=True,
                            )
                        )
                        if _is_cycle_risk(entry):
                            # 上のsymlink事前検出で通常は捕まえきるが、環境
                            # 依存の抜け穴に備えた保険として残す。
                            continue
                        # A separately requested descendant owns its subtree.
                        # The ancestor may still publish the directory entry,
                        # but must not enumerate the same contents.  Only the
                        # explicit-root key set is retained, so memory does not
                        # grow with the number of scanned directories.
                        entry_key = _logical_path_key(entry.path)
                        if entry_key in scope_boundaries[scope_root_key]:
                            continue
                        if not try_schedule(entry.path, scope_root_key):
                            if should_stop():
                                return
                            # Release this entry's permit before push_directory()
                            # acquires its own for the scandir() open below: the
                            # gate is not reentrant, so a worker holding both
                            # would wait on itself forever once the limit is 1.
                            if acquired:
                                gate.record_success(time.monotonic() - started)
                                gate.release()
                                released = True
                            if push_directory(stack, entry.path, scope_root_key) == push_stopped:
                                return
                        continue

                    if not entry.is_file(follow_symlinks=False) or excluded_by_rule(
                        entry.path, entry.name, is_dir=False
                    ) or _is_hidden(
                        entry, include_hidden
                    ):
                        continue
                    stat = entry.stat(follow_symlinks=False)
                    did_real_stat = True
                    state.files.append(
                        FileHit(
                            entry.path,
                            entry.name,
                            _entry_ext(entry.name),
                            state.path,
                            stat.st_size,
                            stat.st_mtime,
                        )
                    )
                except OSError:
                    had_error = True
                    state.error_count += 1
                    # P10 (D-27改訂): ここは1エントリぶんの`is_dir`/`stat`失敗
                    # であり、`scandir()`自体や`next()`の失敗（別のexcept節、
                    # 常にディレクトリ単位で正しい）とは異なる。親ディレクトリ
                    # （`state.path`）ではなく、実際に失敗したエントリ自身
                    # （`entry.path`）を記録することで、1エントリの失敗が
                    # 兄弟エントリの削除まで巻き込まないようにする。
                    # `entry.path`/`entry.name`はscandir()が返した時点の情報
                    # で、`is_dir()`/`stat()`が失敗しても読める。
                    state.error_paths.append(entry.path)
                finally:
                    if acquired and not released:
                        if had_error:
                            gate.record_error()
                        elif did_real_stat:
                            gate.record_success(time.monotonic() - started)
                        gate.release()
        finally:
            for state in stack:
                _close_scandir(state.iterator)

    def worker() -> None:
        while not should_stop():
            try:
                path, scope_root_key, from_skip = task_queue.get(timeout=0.05)
            except queue.Empty:
                if all_done.is_set():
                    return
                continue
            try:
                process_tree(path, scope_root_key, from_skip)
            except Exception:  # noqa: BLE001 - preserve scan safety on worker failure
                logger.exception("Filesystem scan worker failed: %s", path)
                emit(ScanBatch(dir_path=path, error_count=1, error_paths=[path], dir_count=0))
            finally:
                task_queue.task_done()
                adjust_outstanding(-1)

    def worker_with_permit() -> None:
        try:
            worker()
        finally:
            _SCAN_THREAD_PERMITS.release()

    threads: list[threading.Thread] = []
    root_index = 0
    try:
        for index in range(worker_count):
            if not _SCAN_THREAD_PERMITS.acquire(blocking=False):
                break
            try:
                thread = threading.Thread(
                    target=worker_with_permit,
                    name=f"scan_{index}",
                    daemon=True,
                )
                thread.start()
            except BaseException:
                _SCAN_THREAD_PERMITS.release()
                raise
            threads.append(thread)

        if len(threads) < worker_count:
            logger.warning(
                "Started %d/%d filesystem scan workers; blocked prior workers "
                "still hold the process-wide capacity",
                len(threads),
                worker_count,
            )
        if not threads:
            for scope in root_scopes:
                if should_stop():
                    break
                yield ScanBatch(dir_path=scope.path, error_count=1, error_paths=[scope.path], dir_count=0)
            return

        while not should_stop():
            while root_index < len(root_scopes):
                scope = root_scopes[root_index]
                if not try_schedule(scope.path, scope.logical_key):
                    break
                root_index += 1
            if root_index == len(root_scopes) and not roots_seeded:
                mark_roots_seeded()

            if all_done.is_set():
                try:
                    batch = result_queue.get_nowait()
                except queue.Empty:
                    break
                yield batch
                continue
            try:
                batch = result_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            yield batch
    finally:
        stop.set()
        # A UNC/scandir/stat call can block outside Python indefinitely.  Give
        # cooperative workers a short shared grace period, then return control
        # to cancellation/close callers.  A blocked daemon keeps its global
        # permit until it really exits, bounding abandoned workers across
        # repeated searches.
        deadline = time.monotonic() + _WORKER_JOIN_GRACE_SECONDS
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(remaining)
        abandoned = sum(thread.is_alive() for thread in threads)
        if abandoned:
            logger.warning(
                "%d filesystem scan worker(s) did not stop within %.2fs; "
                "their capacity remains reserved until exit",
                abandoned,
                _WORKER_JOIN_GRACE_SECONDS,
            )
