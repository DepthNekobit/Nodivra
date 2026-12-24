"""段階別の進捗表示パネル。

`D-53`（`D-43` を置き換え）: 操作が始まった時点で、その操作が使う工程の行を
すべて決まった順で配置し、操作が終わるまで行を出し入れしない。スクロール
領域（`QScrollArea`）は使わない。各行は自身の画面上の位置を、操作中に届く
どんな通知（複数ルートの交互通知、長いパス、サイドバー幅の変更など）でも
一切動かさない。

上限の分からない工程へ無限プログレスバーを置くと、進捗量があるように見えて
誤解を招くため、scan / metadata / tag は一行の状態表示だけにし、上限を持つ
工程だけを数値バーで描画する。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PhaseSpec:
    key: str
    label: str
    determinate: bool  # True の工程だけ、上限付きの数値バーを持つ


PHASES: tuple[PhaseSpec, ...] = (
    # 走査は総数を事前に知る手段が無い（数えるには2回走査することになる）。
    # バーは持たず、詳細欄に前回の件数を目安として併記する（Q-25）。
    PhaseSpec("scan", "走査", determinate=False),
    PhaseSpec("metadata", "差分確認", determinate=True),
    PhaseSpec("write", "DB反映", determinate=True),
    PhaseSpec("content", "内容索引", determinate=True),
    # 補完対象（未タグ行）は開始時に部分索引で1回だけ数える（Q-25）。
    PhaseSpec("tag", "タグ補完", determinate=True),
    PhaseSpec("optimize", "DB最適化", determinate=True),
    PhaseSpec("orphan", "孤児削除", determinate=True),
    PhaseSpec("remove", "索引削除", determinate=True),
    PhaseSpec("relocate", "索引移動", determinate=True),
)

_PHASE_BY_KEY = {phase.key: phase for phase in PHASES}

# 操作の種類ごとに、開始時に固定配置する工程（D-53 / S2）。
# ここに無い種類（例: 重複ファイルの照合）は工程の行を持たず、案内文だけで示す。
OPERATION_PHASES: dict[str, tuple[str, ...]] = {
    "refresh": ("scan", "metadata", "write", "content", "tag"),
    "optimize": ("optimize",),
    "orphan": ("orphan",),
    "remove": ("remove",),
    "relocate": ("relocate",),
}

_WAITING_TEXT = "待機中"

# 件数欄はこの桁数まで省略せずに出せる幅を取る。これを超える件数は概数で示す。
_COUNT_WIDTH_REFERENCE = "9,999,999 / 9,999,999"
_COUNT_FULL_LIMIT = 10_000_000


def _compact_count(value: int) -> str:
    if value >= 1_000_000_000:
        return f"{value / 1_000_000_000:.1f}G"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    return f"{value:,}"


def _count_text(done: int, total: int) -> str:
    """件数欄に出す文字列。上限を超える件数は概数にし、欄からはみ出させない。"""
    if max(done, total) < _COUNT_FULL_LIMIT:
        return f"{done:,} / {total:,}"
    return f"{_compact_count(done)} / {_compact_count(total)}"


class _FixedWidthLabel(QLabel):
    """基準の文字列が収まる幅に固定した一行ラベル。

    幅は実際に描画に使うフォント（スタイルシート適用後）で測る。生成直後の
    フォントで測ると、スタイルシートの太字・文字サイズが反映される前の値に
    なり、表示時に文字が欠ける。
    """

    def __init__(self, text: str, reference_texts: tuple[str, ...]) -> None:
        super().__init__(text)
        self._reference_texts = reference_texts
        self._fit_width()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.FontChange, QEvent.StyleChange):
            self._fit_width()

    def _fit_width(self) -> None:
        # QFontMetrics.size(TextSingleLine, ...) は QLabel.sizeHint() が内部で
        # 使う値と一致する（horizontalAdvance() は小数の文字幅を四捨五入し
        # 足りないことがあり、boundingRect(QRect(), flags, text) は無効な矩形を
        # 渡すと折り返し用の経路に入り環境によって過大な値を返すことがある）。
        metrics = QFontMetrics(self.font())
        text_width = max(
            metrics.size(int(Qt.TextSingleLine), text).width() for text in self._reference_texts
        )
        margins = self.contentsMargins()
        self.setFixedWidth(text_width + margins.left() + margins.right() + 2 * self.margin())


class _ElidedLabel(QLabel):
    """元の文字列をツールチップに残す、固定高の一行ラベル。"""

    def __init__(self) -> None:
        super().__init__("")
        self._full_text = ""
        self._display_text = ""
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setFixedHeight(max(18, self.sizeHint().height()))

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        # 改行が含まれる既存の進捗契約は保ったまま、表示だけを1行へ畳む。
        self._display_text = "  |  ".join(part.strip() for part in text.splitlines() if part.strip())
        self.setToolTip(text)
        self._render()

    def full_text(self) -> str:
        return self._full_text

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # 最小幅を文字列に連動させない。QLabel 既定の minimumSizeHint() は文字列の
        # 幅をそのまま返すため、件数欄との合計が行幅を超える環境（狭いサイドバー、
        # 全字形が 1em 幅で描かれる CI のフォント環境など）では、文字列が変わる
        # たびにレイアウトがこの欄を伸縮させ、右隣の件数欄まで動いてしまう（S1）。
        # 省略表示のラベルなので、幅が足りなければ省略記号だけになってよい。
        return QSize(0, super().minimumSizeHint().height())

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._render()

    def _render(self) -> None:
        width = max(1, self.contentsRect().width())
        super().setText(QFontMetrics(self.font()).elidedText(self._display_text, Qt.ElideMiddle, width))


class _PhaseRow:
    """1工程ぶんの行。工程名・（あれば）バー・詳細を1つの固定高の入れ物にまとめる。

    表示・非表示は `container` を単位に一括で切り替える。工程名やバーだけを
    個別に出し入れすると、行の一部だけが揃わない状態がありえるため。

    1行目は「工程名｜バー」、2行目は「詳細｜件数」の計2行に収める（S9:
    索引タブの最小高が縮小前を超えない）。件数をバーと同じ行に置くと、
    7桁の件数まで欠けずに出せる幅を取ったときにバーが短くなりすぎるため、
    バーと別の行（S6）に置く。
    """

    def __init__(self, spec: PhaseSpec, layout: QVBoxLayout) -> None:
        self.spec = spec
        self._applied = False
        self.container = QWidget()
        self.container.setObjectName("progressRow")
        outer_layout = QVBoxLayout(self.container)
        outer_layout.setContentsMargins(0, 0, 0, 0)
        outer_layout.setSpacing(1)

        head = QWidget()
        head_layout = QHBoxLayout(head)
        head_layout.setContentsMargins(0, 0, 0, 0)
        head_layout.setSpacing(6)

        # 全工程で同じ基準を使うため、どの行でも工程名の欄幅がそろう。
        self.title = _FixedWidthLabel(spec.label, tuple(phase.label for phase in PHASES))
        self.title.setObjectName("progressPhaseLabel")
        head_layout.addWidget(self.title)

        self.bar: QProgressBar | None = None
        if spec.determinate:
            self.bar = QProgressBar()
            self.bar.setObjectName("progressBar")
            self.bar.setTextVisible(False)
            head_layout.addWidget(self.bar, 1)
        else:
            head_layout.addStretch(1)

        outer_layout.addWidget(head)

        tail = QWidget()
        tail_layout = QHBoxLayout(tail)
        tail_layout.setContentsMargins(0, 0, 0, 0)
        tail_layout.setSpacing(6)

        self.detail = _ElidedLabel()
        self.detail.setObjectName("progressDetail")
        self.detail.setStyleSheet("font-size: 11px;")
        tail_layout.addWidget(self.detail, 1)

        self.count: QLabel | None = None
        if spec.determinate:
            self.count = _FixedWidthLabel("", (_COUNT_WIDTH_REFERENCE,))
            self.count.setObjectName("progressCount")
            self.count.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            tail_layout.addWidget(self.count)

        outer_layout.addWidget(tail)

        layout.addWidget(self.container)
        self.container.hide()

    def show_row(self) -> None:
        # S2: apply() でまだ触れられていない工程は「待機中」を示す
        # （空欄のまま出すと、通知漏れなのか未着手なのか区別できない）。
        if not self._applied:
            self.detail.set_full_text(_WAITING_TEXT)
        self.container.show()

    def is_visible(self) -> bool:
        return not self.container.isHidden()

    def reset(self) -> None:
        self.container.hide()
        self._applied = False
        if self.bar is not None:
            self.bar.setRange(0, 1)
            self.bar.setValue(0)
        self._set_count("")
        self.detail.set_full_text("")

    def _set_count(self, text: str, tooltip: str = "") -> None:
        if self.count is not None:
            self.count.setText(text)
            self.count.setToolTip(tooltip)

    def apply(self, *, detail: str, done: int | None = None, total: int | None = None) -> None:
        self._applied = True
        if self.bar is not None:
            if done is not None and total is not None:
                done, total = int(done), int(total)
                if total <= 0:
                    self.bar.setRange(0, 1)
                    self.bar.setValue(1)
                    self._set_count("―")
                else:
                    self.bar.setRange(0, total)
                    self.bar.setValue(max(0, min(done, total)))
                    self._set_count(_count_text(done, total), f"{done:,} / {total:,}")
            else:
                # 本来は上限を渡す工程だが、欠損しても無限バーには戻さない。
                self.bar.setRange(0, 1)
                self.bar.setValue(0)
                self._set_count("")
        self.detail.set_full_text(detail)


class ProgressPanel(QWidget):
    """工程ごとの状態を、操作の開始時に固定配置して表示する。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("progressPanel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        self._rows: dict[str, _PhaseRow] = {spec.key: _PhaseRow(spec, layout) for spec in PHASES}
        layout.addStretch(1)
        self.hide()

    def begin_operation(self, kind: str | None = None, *, content_enabled: bool = True) -> None:
        """操作の開始時に、その種類が使う工程の行だけをまとめて配置する。

        `kind` を省略した場合（直接 `ProgressPanel` を使う既存の呼び方との
        互換用）は、どの工程も事前配置しない。この場合は `apply()` が最初に
        触れた工程だけをその場で表示する、従来どおりの挙動になる。
        """
        for row in self._rows.values():
            row.reset()
        if kind is None:
            self.show()
            return
        phases = OPERATION_PHASES.get(kind, ())
        if kind == "refresh" and not content_enabled:
            phases = tuple(key for key in phases if key != "content")
        for key in phases:
            row = self._rows.get(key)
            if row is not None:
                row.show_row()
        if phases:
            self.show()
        else:
            # 工程の行を持たない操作（例: 重複ファイルの照合）。空の箱を見せない。
            self.hide()

    def apply(
        self,
        phase: str,
        *,
        detail: str,
        done: int | None = None,
        total: int | None = None,
    ) -> bool:
        """指定した phase の行だけを更新する。"""
        row = self._rows.get(phase)
        if row is None:
            logger.warning("progress_panel: 未知の phase を無視しました: %r", phase)
            return False
        if self.isHidden():
            self.begin_operation()
        row.show_row()
        row.apply(detail=detail, done=done, total=total)
        return True

    def hide_all(self) -> None:
        for row in self._rows.values():
            row.reset()
        self.hide()

    # --- テスト・診断用のアクセサ ---------------------------------------
    def bar(self, phase: str) -> QProgressBar | None:
        row = self._rows.get(phase)
        return row.bar if row else None

    def detail_text(self, phase: str) -> str:
        row = self._rows.get(phase)
        return row.detail.full_text() if row else ""

    def is_visible_phase(self, phase: str) -> bool:
        """行が表示状態かを返す（親が非表示でも使えるテスト用）。"""
        row = self._rows.get(phase)
        return bool(row and row.is_visible())
