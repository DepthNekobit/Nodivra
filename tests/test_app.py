from __future__ import annotations

import os
from types import SimpleNamespace

from nodivra import app as app_module
from nodivra.core.models import AppConfig
from nodivra.ui import main_window as main_window_module


def test_logging_initialization_failure_does_not_prevent_gui_start(
    tmp_path, monkeypatch
) -> None:
    shown = []
    warnings = []

    class _Application:
        def setApplicationName(self, name: str) -> None:  # noqa: N802
            self.name = name

        def setWindowIcon(self, _icon) -> None:  # noqa: N802
            pass

        def setStyleSheet(self, _stylesheet: str) -> None:  # noqa: N802
            pass

        def exec(self) -> int:
            return 17

    class _Window:
        def __init__(self, *, log_file_path=None) -> None:
            self.log_file_path = log_file_path

        def show(self) -> None:
            shown.append(True)

    class _Timer:
        @staticmethod
        def singleShot(_delay: int, callback) -> None:  # noqa: N802
            callback()

    application = _Application()
    monkeypatch.setattr(
        app_module,
        "setup_logging",
        lambda: (_ for _ in ()).throw(OSError("log path denied")),
    )
    monkeypatch.setattr(app_module, "QApplication", lambda _argv: application)
    monkeypatch.setattr(app_module, "QTimer", _Timer)
    monkeypatch.setattr(
        app_module,
        "QMessageBox",
        SimpleNamespace(
            warning=lambda _parent, title, message: warnings.append((title, message))
        ),
    )
    monkeypatch.setattr(app_module, "_install_excepthook", lambda *_args: None)
    monkeypatch.setattr(app_module, "resource_path", lambda _path: tmp_path / "missing.ico")
    monkeypatch.setattr(
        app_module,
        "ConfigManager",
        lambda: SimpleNamespace(load=lambda: AppConfig()),
    )
    monkeypatch.setattr(app_module.theme, "apply_theme", lambda _app, _theme: None)
    monkeypatch.setattr(main_window_module, "MainWindow", _Window)

    assert app_module.main() == 17
    assert shown == [True]
    assert warnings
    assert "ログ" in warnings[0][1]


def test_uncaught_exception_displays_and_opens_the_actual_log_folder(tmp_path, monkeypatch) -> None:
    log_file = tmp_path / "fallback" / "20260828.log"
    log_file.parent.mkdir()
    installed_handlers = []
    opened = []

    class _Application:
        marker = object()

        def thread(self):
            return self.marker

    class _Box:
        Critical = object()
        ActionRole = object()
        Ok = object()

        def __init__(self) -> None:
            self._clicked = None
            self.informative = ""

        def setIcon(self, _icon) -> None:  # noqa: N802
            pass

        def setWindowTitle(self, _title: str) -> None:  # noqa: N802
            pass

        def setText(self, _text: str) -> None:  # noqa: N802
            pass

        def setInformativeText(self, text: str) -> None:  # noqa: N802
            self.informative = text

        def addButton(self, text_or_button, _role=None):  # noqa: N802
            button = object()
            if text_or_button == "ログフォルダを開く":
                self.open_button = button
            return button

        def exec(self) -> None:
            self._clicked = self.open_button

        def clickedButton(self):  # noqa: N802
            return self._clicked

    app = _Application()
    boxes = []

    class _MessageBox(_Box):
        def __init__(self) -> None:
            super().__init__()
            boxes.append(self)

    monkeypatch.setattr(app_module, "QMessageBox", _MessageBox)
    monkeypatch.setattr(app_module.QThread, "currentThread", lambda: app.marker)
    monkeypatch.setattr(app_module, "qInstallMessageHandler", installed_handlers.append)
    monkeypatch.setattr(
        app_module.QDesktopServices, "openUrl", lambda url: opened.append(url) or True
    )

    app_module._install_excepthook(app, log_file)
    app_module.sys.excepthook(RuntimeError, RuntimeError("boom"), None)

    assert installed_handlers
    assert boxes and str(log_file) in boxes[0].informative
    assert len(opened) == 1
    assert os.path.normcase(opened[0].toLocalFile()) == os.path.normcase(str(log_file.parent))
