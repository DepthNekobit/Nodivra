"""サービス層（Qt 非依存）を QThreadPool に載せるためのワーカー。"""

from __future__ import annotations

import logging
import sqlite3
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, Signal
from PySide6.QtGui import QImageReader

from nodivra.core.models import AppConfig, FileHit, NameTarget
from nodivra.search.matcher import Predicate
from nodivra.search.query import ParseResult
from nodivra.search.snippets import make_snippets
from nodivra.services.control import CancelToken
from nodivra.services.duplicates import DuplicateDetectionCancelledError, DuplicateService
from nodivra.services.index_search import IndexSearchService, SearchInterruptedError
from nodivra.services.indexer import Indexer
from nodivra.services.live_search import LiveSearchService
from nodivra.services.tags import file_tag_names, replace_tags
from nodivra.storage.db import open_connection

logger = logging.getLogger(__name__)


class LiveSearchSignals(QObject):
    batch = Signal(list)        # list[FileHit]
    progress = Signal(dict)
    finished = Signal(object)   # LiveSearchSummary
    error = Signal(str)


class LiveSearchWorker(QRunnable):
    def __init__(
        self,
        roots: list[str],
        predicate: Predicate,
        config: AppConfig,
        token: CancelToken,
        *,
        name_target: str = NameTarget.BOTH.value,
    ) -> None:
        super().__init__()
        self.roots = list(roots)
        self.predicate = predicate
        # 設定画面は検索中も開ける。pool 待ちの間に設定が変わっても、
        # 検索ボタンを押した時点の条件を一貫して使う。
        self.search_settings = deepcopy(config.search)
        self.token = token
        self.name_target = name_target
        self.signals = LiveSearchSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        s = self.search_settings
        ext_filter = None
        if s.ext_filter_enabled and s.ext_filter:
            ext_filter = {e.lower().lstrip(".") for e in s.ext_filter}
        try:
            kwargs = {
                "ext_filter": ext_filter,
                "max_results": s.max_results,
                "workers": s.live_workers,
                "include_hidden": s.include_hidden,
                "excluded_dirs": s.excluded_dirs,
                "name_target": self.name_target,
                "cancel": self.token,
                "on_batch": lambda hits: self.signals.batch.emit(hits),
                "on_progress": lambda p: self.signals.progress.emit(p),
            }
            if s.excluded_extensions:
                kwargs["excluded_extensions"] = s.excluded_extensions
            if s.excluded_globs:
                kwargs["excluded_globs"] = s.excluded_globs
            if s.excluded_regexes:
                kwargs["excluded_regexes"] = s.excluded_regexes
            summary = LiveSearchService().search(
                self.roots,
                self.predicate,
                **kwargs,
            )
            self.signals.finished.emit(summary)
        except Exception as exc:  # noqa: BLE001
            logger.exception("LiveSearchWorker failed")
            self.signals.error.emit(str(exc))


class IndexSearchSignals(QObject):
    finished = Signal(list)  # list[FileHit]
    missing_roots = Signal(list)
    cancelled = Signal()
    error = Signal(str)


class IndexSearchWorker(QRunnable):
    def __init__(
        self,
        db_path: Path,
        roots: list[str],
        *,
        name_parsed: ParseResult | None = None,
        content_parsed: ParseResult | None = None,
        name_target: str = NameTarget.BOTH.value,
        ext_filter: set[str] | None,
        tag_filter: set[str] | None = None,
        limit: int,
    ) -> None:
        super().__init__()
        self.db_path = db_path
        self.roots = roots
        self.name_parsed = name_parsed
        self.content_parsed = content_parsed
        self.name_target = name_target
        self.ext_filter = ext_filter
        self.tag_filter = tag_filter
        self.limit = limit
        self.signals = IndexSearchSignals()
        self._service = IndexSearchService(db_path)
        self._cancelled = False
        # 検索と同じスナップショットで判定した「内容索引が未完了のルート」。
        # 結果を提示する側がこれを見て、不完全さを明示する。
        self.incomplete_content_roots: set[str] = set()
        self.incomplete_scan_roots: set[str] = set()

    def cancel(self) -> None:
        """実行中のクエリを中断する（UI スレッドから呼び出し可）。"""
        self._cancelled = True
        self._service.interrupt()

    def run(self) -> None:
        if self._cancelled:
            self.signals.cancelled.emit()
            return
        try:
            if self.name_parsed is not None and self.content_parsed is not None:
                hits = self._service.search_combined(
                    name_parsed=self.name_parsed,
                    content_parsed=self.content_parsed,
                    root_paths=self.roots,
                    ext_filter=self.ext_filter,
                    tag_filter=self.tag_filter,
                    name_target=self.name_target,
                    limit=self.limit,
                )
            elif self.content_parsed is not None:
                hits = self._service.search_content(
                    self.content_parsed,
                    self.roots,
                    ext_filter=self.ext_filter,
                    tag_filter=self.tag_filter,
                    limit=self.limit,
                )
            else:
                hits = self._service.search_names(
                    self.name_parsed,
                    self.roots,
                    ext_filter=self.ext_filter,
                    tag_filter=self.tag_filter,
                    name_target=self.name_target,
                    limit=self.limit,
                )
            if self._cancelled:
                self.signals.cancelled.emit()
                return
            if self._service.last_missing_roots:
                self.signals.missing_roots.emit(self._service.last_missing_roots)
                return
            self.incomplete_content_roots = set(self._service.last_incomplete_content_roots)
            self.incomplete_scan_roots = set(
                getattr(self._service, "last_incomplete_scan_roots", set())
            )
            self.signals.finished.emit(hits)
        except SearchInterruptedError:
            self.signals.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexSearchWorker failed")
            self.signals.error.emit(str(exc))


class IndexRefreshSignals(QObject):
    progress = Signal(dict)
    finished = Signal(list)  # list[RootRefreshSummary]
    error = Signal(str)


class IndexRefreshWorker(QRunnable):
    def __init__(
        self,
        db_path: Path,
        roots: list[str],
        config: AppConfig,
        *,
        content_enabled: bool,
        token: CancelToken,
    ) -> None:
        super().__init__()
        self.db_path = db_path
        self.roots = list(roots)
        # 設定ダイアログは更新中も開ける。実行途中で同じ dataclass を読み直すと
        # ルートごとに異なる除外・内容索引ポリシーが混在するため、開始時点を固定する。
        self.search_settings = deepcopy(config.search)
        self.index_settings = deepcopy(config.index)
        self.content_enabled = content_enabled
        self.token = token
        self.signals = IndexRefreshSignals()

    def run(self) -> None:
        try:
            summaries = Indexer(self.db_path).refresh(
                self.roots,
                self.search_settings,
                self.index_settings,
                content_enabled=self.content_enabled,
                cancel=self.token,
                on_progress=lambda p: self.signals.progress.emit(p),
            )
            self.signals.finished.emit(summaries)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexRefreshWorker failed")
            self.signals.error.emit(str(exc))


class IndexOptimizeSignals(QObject):
    progress = Signal(dict)
    finished = Signal(dict)  # {cancelled, size_before, size_after}
    cancelled = Signal(dict)
    error = Signal(str)


class IndexOptimizeWorker(QRunnable):
    """インデックス DB の最適化（VACUUM 等）をバックグラウンドで実行する。"""

    def __init__(self, db_path: Path, token: CancelToken | None = None) -> None:
        super().__init__()
        self.db_path = db_path
        self.token = token or CancelToken()
        self.signals = IndexOptimizeSignals()

    def cancel(self) -> None:
        """安全な中断点で最適化を止めるよう要求する。"""
        self.token.cancel()

    def run(self) -> None:
        try:
            result = Indexer(self.db_path).optimize_database(
                on_progress=lambda p: self.signals.progress.emit(p),
                cancel=self.token,
            )
            if result.get("cancelled"):
                self.signals.cancelled.emit(result)
            else:
                self.signals.finished.emit(result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexOptimizeWorker failed")
            self.signals.error.emit(str(exc))


class IndexOrphanRemoveSignals(QObject):
    progress = Signal(dict)
    finished = Signal(dict)  # {cancelled, dry_run, checked, orphans, deleted, skipped_roots, ...}
    error = Signal(str)


class IndexOrphanRemoveWorker(QRunnable):
    """実体の無い索引行を検出・削除する（W4）。

    `dry_run=True` で確認ダイアログ用の件数だけを数える呼び出しにも使う。
    """

    def __init__(
        self, db_path: Path, *, dry_run: bool = False, confirmed_orphans: int | None = None
    ) -> None:
        super().__init__()
        self.db_path = db_path
        self.dry_run = dry_run
        # 本実行では、確認ダイアログで利用者が見た件数。これを超える削除は止める（Q-37）。
        self.confirmed_orphans = confirmed_orphans
        self.token = CancelToken()
        self.signals = IndexOrphanRemoveSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        try:
            indexer = Indexer(self.db_path)
            if self.confirmed_orphans is not None:
                indexer.confirmed_orphans = self.confirmed_orphans
            result = indexer.remove_orphans(
                dry_run=self.dry_run,
                cancel=self.token,
                on_progress=lambda payload: self.signals.progress.emit(payload),
            )
            self.signals.finished.emit(result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexOrphanRemoveWorker failed")
            self.signals.error.emit(str(exc))


class IndexRemoveSignals(QObject):
    progress = Signal(dict)
    finished = Signal(dict)
    cancelled = Signal(dict)
    error = Signal(str)


class IndexRemoveWorker(QRunnable):
    """登録ルートの索引データを UI スレッド外で削除する。"""

    def __init__(self, db_path: Path, root_path: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.root_path = root_path
        self.token = CancelToken()
        self.signals = IndexRemoveSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        try:
            result = Indexer(self.db_path).remove_root(
                self.root_path,
                cancel=self.token,
                on_progress=lambda payload: self.signals.progress.emit(payload),
            )
            if result.get("cancelled"):
                self.signals.cancelled.emit(result)
            else:
                self.signals.finished.emit(result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexRemoveWorker failed")
            self.signals.error.emit(str(exc))


class IndexRelocateSignals(QObject):
    progress = Signal(dict)
    finished = Signal(dict)
    cancelled = Signal(dict)
    error = Signal(str)


class IndexRelocateWorker(QRunnable):
    """登録フォルダのパス変更に合わせた索引の移動を UI スレッド外で行う（D-64）。"""

    def __init__(self, db_path: Path, old_path: str, new_path: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.old_path = old_path
        self.new_path = new_path
        self.token = CancelToken()
        self.signals = IndexRelocateSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        try:
            result = Indexer(self.db_path).relocate_root(
                self.old_path,
                self.new_path,
                cancel=self.token,
                on_progress=lambda payload: self.signals.progress.emit(payload),
            )
            if result.get("cancelled"):
                self.signals.cancelled.emit(result)
            else:
                self.signals.finished.emit(result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexRelocateWorker failed")
            self.signals.error.emit(str(exc))


class IndexBulkRemoveSignals(QObject):
    progress = Signal(dict)
    finished = Signal(list)
    cancelled = Signal(list)
    error = Signal(str, list)


class IndexBulkRemoveWorker(QRunnable):
    """選択された複数ルートの索引だけを順に削除する。"""

    def __init__(self, db_path: Path, root_paths: list[str]) -> None:
        super().__init__()
        self.db_path = db_path
        self.root_paths = list(root_paths)
        self.token = CancelToken()
        self.signals = IndexBulkRemoveSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        results: list[dict] = []
        total = len(self.root_paths)
        try:
            for current, root_path in enumerate(self.root_paths, start=1):
                if self.token.is_cancelled():
                    self.signals.cancelled.emit(results)
                    return

                def report(payload: dict, *, current=current) -> None:
                    # "current"/"total" は payload 自身が段階内の進捗テキスト/件数
                    # として使う（W1）。一括削除内での「何個目のルートか」は
                    # 別名で載せ、同名キーで上書きしないようにする。
                    progress = dict(payload)
                    progress.update({"root_index": current, "root_total": total})
                    self.signals.progress.emit(progress)

                result = Indexer(self.db_path).remove_root(
                    root_path,
                    cancel=self.token,
                    on_progress=report,
                )
                results.append(result)
                if result.get("cancelled"):
                    self.signals.cancelled.emit(results)
                    return
            self.signals.finished.emit(results)
        except Exception as exc:  # noqa: BLE001
            logger.exception("IndexBulkRemoveWorker failed")
            self.signals.error.emit(str(exc), results)


class SnippetSignals(QObject):
    finished = Signal(int, list)  # request_id, list[SnippetItem]
    error = Signal(str)


class SnippetWorker(QRunnable):
    def __init__(
        self,
        request_id: int,
        db_path: Path,
        hit: FileHit,
        terms: list[str],
        context_chars: int,
    ) -> None:
        super().__init__()
        self.request_id = request_id
        self.db_path = db_path
        self.hit = hit
        self.terms = terms
        self.context_chars = context_chars
        self.signals = SnippetSignals()

    def run(self) -> None:
        try:
            text = IndexSearchService(self.db_path).content_text(self.hit)
            snippets = make_snippets(text, self.terms, context=self.context_chars)
            self.signals.finished.emit(self.request_id, snippets)
        except Exception as exc:  # noqa: BLE001
            logger.exception("SnippetWorker failed")
            self.signals.error.emit(str(exc))


class IncompleteContentSignals(QObject):
    finished = Signal(dict)  # {status: (list[FileHit], truncated: bool)}
    cancelled = Signal()
    error = Signal(str)


class IncompleteContentWorker(QRunnable):
    """内容索引が未完了な行の列挙をUIスレッド外で行う（大規模インデックスでの応答停止を防ぐ）。"""

    def __init__(self, db_path: Path, roots: list[str], *, limit: int) -> None:
        super().__init__()
        self.db_path = db_path
        self.roots = roots
        self.limit = limit
        self.signals = IncompleteContentSignals()
        self._service = IndexSearchService(db_path)
        self._cancelled = False

    def cancel(self) -> None:
        """列挙中の SQLite クエリを中断する。"""
        self._cancelled = True
        self._service.interrupt()

    def run(self) -> None:
        if self._cancelled:
            self.signals.cancelled.emit()
            return
        try:
            results = self._service.incomplete_content(self.roots, limit=self.limit)
            if self._cancelled:
                self.signals.cancelled.emit()
                return
            self.signals.finished.emit(results)
        except SearchInterruptedError:
            self.signals.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("IncompleteContentWorker failed")
            self.signals.error.emit(str(exc))


class ImagePreviewSignals(QObject):
    finished = Signal(int, object)  # request_id, QImage
    error = Signal(int, str)


class ImagePreviewWorker(QRunnable):
    """画像をUIスレッド外で、安全な表示サイズへ縮小して読み込む。"""

    def __init__(self, request_id: int, path: str, *, max_size: QSize) -> None:
        super().__init__()
        self.request_id = request_id
        self.path = path
        self.max_size = max_size
        self.signals = ImagePreviewSignals()

    def run(self) -> None:
        try:
            reader = QImageReader(self.path)
            reader.setAutoTransform(True)
            source_size = reader.size()
            if not source_size.isValid():
                raise RuntimeError("画像の大きさを取得できませんでした")
            target_size = source_size.scaled(self.max_size, Qt.KeepAspectRatio)
            reader.setScaledSize(target_size)
            image = reader.read()
            if image.isNull():
                raise RuntimeError(reader.errorString() or "画像を読み込めませんでした")
            self.signals.finished.emit(self.request_id, image)
        except Exception as exc:  # noqa: BLE001
            logger.exception("ImagePreviewWorker failed")
            self.signals.error.emit(self.request_id, str(exc))


class RootStatusSignals(QObject):
    finished = Signal(dict)
    error = Signal(str)  # 「未作成」と区別する


class RootStatusWorker(QRunnable):
    """サイドバーのインデックス状態表示を UI スレッド外で取得する。"""

    def __init__(self, db_path: Path, roots: list[str]) -> None:
        super().__init__()
        self.db_path = db_path
        self.roots = roots
        self.signals = RootStatusSignals()

    def run(self) -> None:
        try:
            indexer = Indexer(self.db_path)
            status = indexer.root_status(self.roots)
            # DB サイズは特別キー __db__ に載せて渡す（各ルートの状態と区別）
            status["__db__"] = {"size": indexer.database_size()}
            status["__tags__"] = {"items": indexer.list_tags()}
        except Exception as exc:  # noqa: BLE001
            logger.exception("RootStatusWorker failed")
            self.signals.error.emit(str(exc))
            return
        self.signals.finished.emit(status)


class DuplicateSignals(QObject):
    finished = Signal(object)  # DuplicateDetectionResult
    cancelled = Signal()
    error = Signal(str)


class DuplicateWorker(QRunnable):
    def __init__(self, db_path: Path, roots: list[str]) -> None:
        super().__init__()
        self.db_path = db_path
        self.roots = roots
        self.token = CancelToken()
        self.signals = DuplicateSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        try:
            self.signals.finished.emit(DuplicateService(self.db_path).detect(self.roots, cancel=self.token))
        except DuplicateDetectionCancelledError:
            self.signals.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("DuplicateWorker failed")
            self.signals.error.emit(str(exc))


def _file_is_still_at(conn: sqlite3.Connection, file_id: int, path: str) -> bool:
    """`file_id` は索引の作り直しで別のファイルに再利用され得るので、パスも照合する。"""
    row = conn.execute("SELECT path FROM files WHERE file_id=?", (file_id,)).fetchone()
    return row is not None and row["path"] == path


class TagLoadSignals(QObject):
    finished = Signal(list)  # list[str]
    stale = Signal()         # 索引が変わり、対象の行が無い・別のファイルになった
    cancelled = Signal()
    error = Signal(str)


class TagLoadWorker(QRunnable):
    """編集を始めるファイルの現在のタグを UI スレッド外で読む。"""

    def __init__(self, db_path: Path, file_id: int, path: str) -> None:
        super().__init__()
        self.db_path = db_path
        self.file_id = file_id
        self.path = path
        self.token = CancelToken()
        self.signals = TagLoadSignals()

    def cancel(self) -> None:
        self.token.cancel()

    def run(self) -> None:
        if self.token.is_cancelled():
            self.signals.cancelled.emit()
            return
        try:
            conn = open_connection(self.db_path)
            try:
                conn.execute("BEGIN")  # パスの照合とタグの読み出しを同じ時点にする
                found = _file_is_still_at(conn, self.file_id, self.path)
                names = file_tag_names(conn, self.file_id) if found else []
            finally:
                conn.close()
            if found:
                self.signals.finished.emit(names)
            else:
                self.signals.stale.emit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("TagLoadWorker failed")
            self.signals.error.emit(str(exc))


class TagSaveSignals(QObject):
    finished = Signal()
    stale = Signal()
    error = Signal(str)


class TagSaveWorker(QRunnable):
    """タグの置き換えを UI スレッド外で書く。

    利用者が入力した内容を失わないため、中止の口は持たない（終了時も書き終わりを待つ）。
    """

    def __init__(self, db_path: Path, file_id: int, path: str, names: list[str]) -> None:
        super().__init__()
        self.db_path = db_path
        self.file_id = file_id
        self.path = path
        self.names = list(names)
        self.signals = TagSaveSignals()

    def run(self) -> None:
        try:
            conn = open_connection(self.db_path)
            try:
                # 先に書き込みロックを取り、照合から確定まで行が入れ替わらないようにする。
                conn.execute("BEGIN IMMEDIATE")
                found = _file_is_still_at(conn, self.file_id, self.path)
                if found:
                    replace_tags(conn, self.file_id, self.names)
                    conn.commit()
            finally:
                conn.close()  # 未確定の変更はここで取り消される
            if found:
                self.signals.finished.emit()
            else:
                self.signals.stale.emit()
        except Exception as exc:  # noqa: BLE001
            logger.exception("TagSaveWorker failed")
            self.signals.error.emit(str(exc))
