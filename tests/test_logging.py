from __future__ import annotations

import logging

from nodivra.core import logging as app_logging


def test_logging_falls_back_when_the_configured_folder_is_unusable(
    tmp_path, monkeypatch
) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    fallback_base = tmp_path / "temporary"
    logger = logging.Logger("nodivra-test")

    monkeypatch.setattr(app_logging.logging, "getLogger", lambda: logger)
    monkeypatch.setattr(app_logging, "log_dir", lambda: blocked)
    monkeypatch.setattr(app_logging.tempfile, "gettempdir", lambda: str(fallback_base))

    result = app_logging.setup_logging()

    try:
        assert result.file_path is not None
        assert result.file_path.parent == fallback_base / "Nodivra" / "log"
        assert result.file_path.exists()
        assert "一時フォルダ" in result.warning
    finally:
        for handler in logger.handlers:
            handler.close()


def test_logging_continues_with_stream_only_when_both_file_locations_fail(
    monkeypatch,
) -> None:
    logger = logging.Logger("nodivra-test")
    monkeypatch.setattr(app_logging.logging, "getLogger", lambda: logger)
    monkeypatch.setattr(app_logging, "log_dir", lambda: app_logging.Path("preferred"))
    monkeypatch.setattr(app_logging.tempfile, "gettempdir", lambda: "temporary")
    monkeypatch.setattr(
        app_logging,
        "_add_file_handler",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("denied")),
    )

    result = app_logging.setup_logging()

    assert result.file_path is None
    assert "標準エラー" in result.warning
    assert any(isinstance(handler, logging.StreamHandler) for handler in logger.handlers)
