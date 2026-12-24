from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class NameBackend(StrEnum):
    """名前検索のバックエンド。"""

    LIVE = "LIVE"      # インデックス不要。その場でフォルダを走査する
    INDEX = "INDEX"    # インデックス済み DB から即時検索


class NameTarget(StrEnum):
    """名前検索の対象（W3）。"""

    FILE = "FILE"      # ファイルのみ（files.is_dir=0）
    FOLDER = "FOLDER"  # フォルダのみ（files.is_dir=1）
    BOTH = "BOTH"      # 両方（絞り込みなし）


@dataclass(slots=True)
class RootEntry:
    path: str
    enabled: bool = True
    label: str = ""  # 表示名（空ならパスをそのまま表示）

    def display_name(self) -> str:
        return self.label or self.path


@dataclass(slots=True)
class FileHit:
    path: str
    name: str
    ext: str
    parent: str
    size: int
    mtime: float
    is_dir: bool = False
    # インデックス検索で、重複ルートのどの版から返した結果かを保持する。
    # ライブ検索には DB 上の出所がないため None のまま。
    source_root_id: int | None = None
    source_file_id: int | None = None
    # 内容索引の状態（OK/FAILED/TRUNCATED/SKIPPED）。通常の検索結果では
    # 使わず、W5 の未完了一覧でだけ埋める（他の呼び出し元は None のまま）。
    content_status: str | None = None
    # 内容索引が未完了になった理由。W5-full の診断一覧でのみ埋める。
    content_error: str | None = None


# 既定で走査から除外するディレクトリ名（ユーザーが設定で編集できる）
DEFAULT_EXCLUDED_DIRS = [
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    "node_modules",
    ".venv",
    "venv",
    "$RECYCLE.BIN",
    "System Volume Information",
]

# 標準ライブラリだけでプレーンテキストとして抽出する拡張子。
PLAIN_TEXT_CONTENT_EXTENSIONS = (
    "txt", "md", "csv", "json", "html", "css", "xml", "log",
    "py", "js", "ts", "ini", "yaml", "yml", "toml", "bat", "ps1", "sql",
    # COBOL。Windows 版で扱う想定は CP932 / Unicode で、EBCDIC は対象外
    # （既存のデコード推定が utf-8 の強制フォールバックで「化けたまま成功」
    # してしまうため。EBCDIC を扱う場合は別途デコーダの追加検討が要る）。
    "cob", "cbl", "cpy", "pco",
    # C / C++
    "c", "h", "cpp", "cc", "cxx", "hpp", "hh", "hxx", "inl",
    # C#
    "cs", "csproj", "sln",
    # Java
    "java", "jsp", "gradle", "properties",
    # その他の主要言語
    "go", "rs", "rb", "php", "swift", "kt", "scala", "sh", "pl", "vb", "vbs",
    "asm", "f90", "r", "lua", "dart",
)

# 内容インデックスの既定対象拡張子
DEFAULT_CONTENT_EXTENSIONS = [
    *PLAIN_TEXT_CONTENT_EXTENSIONS,
    "docx", "xlsx", "pptx", "pdf",
]

# services.extractors.extract() が実際に内容を取り出せる拡張子の全体集合。
# UI 側（フィルタボタンのツールチップ等）が「内容検索に対応しているか」を
# 判定するための公開定数。extractors.py の分岐（TEXT_EXTENSIONS + OOXML/PDF）
# と必ず一致させること。
CONTENT_EXTRACTABLE_EXTENSIONS = frozenset(PLAIN_TEXT_CONTENT_EXTENSIONS) | {
    "docx", "xlsx", "pptx", "pdf",
}


@dataclass(slots=True)
class SearchSettings:
    default_name_target: str = NameTarget.BOTH.value
    name_backend: str = NameBackend.LIVE.value
    max_results: int = 5000
    live_workers: int = 8
    include_hidden: bool = False
    excluded_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_EXCLUDED_DIRS))
    # グローバルな走査除外。既存のフォルダ名指定と違い、ファイルにも適用する。
    excluded_extensions: list[str] = field(default_factory=list)
    excluded_globs: list[str] = field(default_factory=list)
    excluded_regexes: list[str] = field(default_factory=list)
    ext_filter_enabled: bool = False
    ext_filter: list[str] = field(default_factory=list)
    incremental_index_search: bool = True


@dataclass(slots=True)
class IndexSettings:
    content_extensions: list[str] = field(default_factory=lambda: list(DEFAULT_CONTENT_EXTENSIONS))
    max_file_mb: int = 8
    extraction_workers: int = 4
    scan_workers: int = 16
    optimize_fts_after_update: bool = False
    auto_refresh_on_launch: bool = False
    # サイドバーの「ファイル内容も索引する」。手動の更新と起動時の自動更新の両方が従う。
    content_enabled: bool = True
    # 同サイズ・同mtimeでも内容がすり替わる媒体向け。全ファイルをハッシュするため既定はオフ。
    verify_content_hashes: bool = False
    # auto は端末ごと・起動ごとに再計算し、保存されている数値は使用しない。
    performance_mode: str = "custom"
    # P1-a: 差分更新時、ディレクトリのmtimeが前回と変わっていなければその
    # 配下を再列挙しない（ネットワークドライブの往復回数を削減）。名前の
    # 追加・削除・変更は検知するが、既存ファイルの内容だけを書き換えた
    # 変更はディレクトリ自身のmtimeを更新しないため検知できない。既定は
    # 完全更新（オフ）。
    quick_update: bool = False


@dataclass(slots=True)
class UISettings:
    theme: str = "dark"  # dark / light
    ui_scale_percent: int = 100
    history_limit: int = 20
    suggestions_enabled: bool = True
    snippet_context_chars: int = 60
    snippet_panel_visible: bool = True
    # ウィンドウサイズ。プリセット適用と手動リサイズの結果を保持し、次回起動で復元する。
    window_width: int = 1280
    window_height: int = 656


@dataclass(slots=True)
class AppConfig:
    roots: list[RootEntry] = field(default_factory=list)
    search: SearchSettings = field(default_factory=SearchSettings)
    index: IndexSettings = field(default_factory=IndexSettings)
    ui: UISettings = field(default_factory=UISettings)
    search_history: list[str] = field(default_factory=list)
