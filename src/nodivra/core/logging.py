from __future__ import annotations

import contextlib
import logging
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from nodivra.core.paths import ensure_dir, log_dir

KEEP_LOG_FILES = 10


@dataclass(frozen=True, slots=True)
class LoggingSetupResult:
    file_path: Path | None
    warning: str = ""


def setup_logging() -> LoggingSetupResult:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        with contextlib.suppress(Exception):
            handler.close()

    formatter = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    sh = logging.StreamHandler()
    sh.setFormatter(formatter)
    root.addHandler(sh)

    preferred = log_dir()
    try:
        file_path = _add_file_handler(root, formatter, preferred)
        return LoggingSetupResult(file_path=file_path)
    except OSError as exc:
        preferred_error = exc

    fallback = Path(tempfile.gettempdir()) / "Nodivra" / "log"
    try:
        file_path = _add_file_handler(root, formatter, fallback)
    except OSError as fallback_error:
        warning = (
            f"ログ保存先を利用できませんでした: {preferred} ({preferred_error})\n"
            f"一時ログ保存先も利用できないため、この起動中は画面外の標準エラーだけへ"
            f"記録します: {fallback} ({fallback_error})"
        )
        root.warning(warning)
        return LoggingSetupResult(file_path=None, warning=warning)

    warning = (
        f"通常のログ保存先を利用できなかったため、一時フォルダへ記録します。\n"
        f"通常: {preferred} ({preferred_error})\n一時: {file_path}"
    )
    root.warning(warning)
    return LoggingSetupResult(file_path=file_path, warning=warning)


def _add_file_handler(
    root: logging.Logger,
    formatter: logging.Formatter,
    folder: Path,
) -> Path:
    ensure_dir(folder)
    _prune_old_logs(folder)
    file_path = folder / datetime.now().strftime("%Y%m%d_%H%M%S.log")
    handler = logging.FileHandler(file_path, encoding="utf-8")
    handler.setFormatter(formatter)
    root.addHandler(handler)
    return file_path


def _prune_old_logs(folder: Path) -> None:
    logs = sorted(folder.glob("*.log"))
    for old in logs[: max(0, len(logs) - (KEEP_LOG_FILES - 1))]:
        with contextlib.suppress(OSError):
            old.unlink()
