"""アプリの実行時ディレクトリの解決。

設定・DB・ログはユーザーデータディレクトリに置く。
ソースツリーや exe の隣を汚さない。
環境変数 NODIVRA_HOME で任意の場所に切り替えられる（ポータブル運用向け）。
旧 FILESEARCHER_HOME と既存の FileSearcher データディレクトリも読み継ぐ。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "Nodivra"
LEGACY_APP_DIR_NAME = "FileSearcher"
HOME_ENV_VAR = "NODIVRA_HOME"
LEGACY_HOME_ENV_VAR = "FILESEARCHER_HOME"


def data_dir() -> Path:
    override = os.environ.get(HOME_ENV_VAR) or os.environ.get(LEGACY_HOME_ENV_VAR)
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        app_base = Path(base)
        current = app_base / APP_DIR_NAME
        legacy = app_base / LEGACY_APP_DIR_NAME
        # 新しい保存先をまだ作っていない既存利用者は、設定と索引を非破壊で読み継ぐ。
        return legacy if not current.exists() and legacy.exists() else current
    # 開発用（macOS/Linux）
    base = Path.home() / ".config"
    current = base / APP_DIR_NAME.lower()
    legacy = base / LEGACY_APP_DIR_NAME.lower()
    return legacy if not current.exists() and legacy.exists() else current


def config_path() -> Path:
    return data_dir() / "config.json"


def db_path() -> Path:
    return data_dir() / "index.sqlite"


def log_dir() -> Path:
    """ログの出力先。

    `NODIVRA_HOME`/`FILESEARCHER_HOME` の明示指定は最優先で従来どおり
    `data_dir()/log` を使う（ポータブル運用の既存契約を壊さない）。
    それ以外で PyInstaller onedir 配布として凍結実行されている場合は、
    exe の隣にできる `_internal` フォルダの下へ出す
    （`_internal` が無い＝onefile 等の別配布形態のときは data_dir() のまま）。
    """
    if os.environ.get(HOME_ENV_VAR) or os.environ.get(LEGACY_HOME_ENV_VAR):
        return data_dir() / "log"
    if getattr(sys, "frozen", False):
        internal = Path(sys.executable).resolve().parent / "_internal"
        if internal.is_dir():
            return internal / "log"
    return data_dir() / "log"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    return path


def resource_path(relative: str) -> Path:
    """同梱リソース（アイコン等）の絶対パス。

    PyInstaller で凍結実行しているときは展開先 (_MEIPASS)、
    開発実行のときはリポジトリルートを基準に解決する。
    """
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        base = Path(sys._MEIPASS)
    else:
        base = Path(__file__).resolve().parents[3]
    return base / relative
