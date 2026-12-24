"""アプリのエントリポイント。"""

from __future__ import annotations

import logging
import platform
import sys
import traceback

from PySide6.QtCore import QThread, QTimer, QUrl, qInstallMessageHandler
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from nodivra import __version__
from nodivra.core.config import CONFIG_VERSION, ConfigManager
from nodivra.core.logging import LoggingSetupResult, setup_logging
from nodivra.core.paths import db_path, log_dir, resource_path
from nodivra.storage.db import SCHEMA_VERSION
from nodivra.ui import theme

logger = logging.getLogger(__name__)
_qt_message_handler = None


def _install_excepthook(app: QApplication, log_file_path=None) -> None:
    global _qt_message_handler

    def show_error(exc_value) -> None:
        message = f"予期しないエラーが発生しました。\n\n{exc_value}"
        if log_file_path is None:
            QMessageBox.critical(
                None,
                "予期しないエラー",
                message + "\n\nログは標準エラーだけへ記録されています。",
            )
            return
        box = QMessageBox()
        box.setIcon(QMessageBox.Critical)
        box.setWindowTitle("予期しないエラー")
        box.setText(message)
        box.setInformativeText(f"ログ: {log_file_path}")
        open_button = box.addButton("ログフォルダを開く", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is open_button:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_file_path.parent)))

    def handle(exc_type, exc_value, exc_tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        logger.error("Uncaught exception:\n%s", text)
        # GUI スレッド以外からのダイアログ表示はクラッシュ要因になるため避ける
        if QThread.currentThread() is app.thread():
            show_error(exc_value)

    sys.excepthook = handle

    def handle_qt_message(_mode, context, message) -> None:
        source = f"{context.file}:{context.line}" if context.file else "Qt"
        logger.warning("Qt message (%s): %s", source, message)

    # PySide 側の寿命だけに頼らず、アプリ終了まで Python の参照を保つ。
    _qt_message_handler = handle_qt_message
    qInstallMessageHandler(_qt_message_handler)


def main() -> int:
    try:
        log_setup = setup_logging()
    except Exception as exc:  # noqa: BLE001 - logging failure must not prevent GUI startup
        logging.basicConfig(level=logging.INFO)
        log_setup = LoggingSetupResult(
            file_path=None,
            warning=f"ログの初期化に失敗しました。この起動中はファイルへ記録できません: {exc}",
        )
        logger.exception("Logging setup failed; continuing without a log file")
    logger.info("Nodivra start (log: %s)", log_setup.file_path or "stderr only")
    logger.info(
        "env: os=%s python=%s nodivra=%s schema=%s config_version=%s db=%s log_dir=%s",
        platform.platform(),
        platform.python_version(),
        __version__,
        SCHEMA_VERSION,
        CONFIG_VERSION,
        db_path(),
        log_dir(),
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Nodivra")
    icon_path = resource_path("assets/icon.ico")
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    _install_excepthook(app, log_setup.file_path)

    config = ConfigManager().load()
    theme.apply_theme(app, config.ui.theme)

    from nodivra.ui.main_window import MainWindow

    window = MainWindow(log_file_path=log_setup.file_path)
    window.show()
    if log_setup.warning:
        QTimer.singleShot(
            0,
            lambda message=log_setup.warning: QMessageBox.warning(
                window,
                "ログ保存先の警告",
                message,
            ),
        )
    code = app.exec()
    logger.info("Nodivra exit code=%s", code)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
