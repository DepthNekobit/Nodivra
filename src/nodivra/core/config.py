from __future__ import annotations

import dataclasses
import json
import logging
import os
from pathlib import Path

from nodivra.core.models import (
    AppConfig,
    IndexSettings,
    NameBackend,
    NameTarget,
    RootEntry,
    SearchSettings,
    UISettings,
)
from nodivra.core.paths import config_path, ensure_dir
from nodivra.core.performance import PROFILES, apply_profile, matching_profile

logger = logging.getLogger(__name__)

_NAME_TARGETS = {target.value for target in NameTarget}
_NAME_BACKENDS = {backend.value for backend in NameBackend}
_SETTING_CHOICES = {
    (SearchSettings, "default_name_target"): _NAME_TARGETS,
    (SearchSettings, "name_backend"): _NAME_BACKENDS,
    (UISettings, "theme"): {"dark", "light"},
    (IndexSettings, "performance_mode"): {"custom", "small", "medium", "large", "auto"},
}

CONFIG_VERSION = 2
_SQL_DEFAULT_VERSION = 2
_PRE_SQL_DEFAULT_CONTENT_EXTENSIONS = [
    "txt", "md", "csv", "json", "html", "css", "xml", "log",
    "py", "js", "ts", "ini", "yaml", "yml", "toml", "bat", "ps1",
    "docx", "xlsx", "pptx", "pdf",
]
# W7 でプレーンテキスト系拡張子を追加する直前の既定値
# （= 変更前の DEFAULT_CONTENT_EXTENSIONS のスナップショット）。
# これと完全一致する設定にだけ、新しく増えた分を追記する（カスタムには触れない）。
_PRE_W7_DEFAULT_CONTENT_EXTENSIONS = [
    "txt", "md", "csv", "json", "html", "css", "xml", "log",
    "py", "js", "ts", "ini", "yaml", "yml", "toml", "bat", "ps1", "sql",
    "docx", "xlsx", "pptx", "pdf",
]
# W7 で新しく追加された拡張子（models.py の PLAIN_TEXT_CONTENT_EXTENSIONS と同期させる）。
_W7_NEW_CONTENT_EXTENSIONS = [
    "cob", "cbl", "cpy", "pco",
    "c", "h", "cpp", "cc", "cxx", "hpp", "hh", "hxx", "inl",
    "cs", "csproj", "sln",
    "java", "jsp", "gradle", "properties",
    "go", "rs", "rb", "php", "swift", "kt", "scala", "sh", "pl", "vb", "vbs",
    "asm", "f90", "r", "lua", "dart",
]
_SETTING_RANGES = {
    (SearchSettings, "max_results"): (100, 100_000),
    (SearchSettings, "live_workers"): (1, 32),
    (IndexSettings, "max_file_mb"): (1, 512),
    (IndexSettings, "extraction_workers"): (1, 16),
    (IndexSettings, "scan_workers"): (1, 64),
    (UISettings, "ui_scale_percent"): (80, 150),
    (UISettings, "history_limit"): (0, 200),
    (UISettings, "snippet_context_chars"): (10, 500),
    # 壊れた値で復元不能な大きさにならないよう上下限を設ける（実画面への収まりは適用時に調整）。
    (UISettings, "window_width"): (640, 16_384),
    (UISettings, "window_height"): (480, 16_384),
}


def _valid_setting_value(value: object, default: object) -> bool:
    """設定値が dataclass の既定値と互換な型かを判定する。"""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list) and all(isinstance(item, str) for item in value)
    return isinstance(value, type(default))


def _load_section(cls, raw: object):
    """dataclass のフィールドに存在するキーだけ拾う。未知キーは無視、欠損は既定値。"""
    if not isinstance(raw, dict):
        return cls()
    defaults = cls()
    values = {}
    for field in dataclasses.fields(cls):
        if field.name not in raw:
            continue
        value = raw[field.name]
        value_is_valid = _valid_setting_value(value, getattr(defaults, field.name))
        limits = _SETTING_RANGES.get((cls, field.name))
        if value_is_valid and limits is not None:
            value_is_valid = limits[0] <= value <= limits[1]
        choices = _SETTING_CHOICES.get((cls, field.name))
        if value_is_valid and choices is not None:
            value_is_valid = value in choices
        if value_is_valid:
            values[field.name] = value
        else:
            logger.warning("config.json の %s.%s が不正なため既定値を使います", cls.__name__, field.name)
    return cls(**values)


def _string_list(raw: object) -> list[str]:
    """文字列だけを拾う。壊れた要素は落とし、設定全体は失わない。"""
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str)]


def _load_roots(raw: object) -> list[RootEntry]:
    """登録ルートを項目単位で復旧する。不正値で意図せず走査を有効化しない。"""
    if not isinstance(raw, list):
        logger.warning("config.json の roots が不正なため無視します")
        return []
    roots: list[RootEntry] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not path.strip():
            continue
        key = os.path.normcase(os.path.normpath(path))
        if key in seen:
            continue
        seen.add(key)
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            logger.warning("config.json の roots[].enabled が不正なため無効として読み込みます")
            enabled = False
        label = item.get("label", "")
        if not isinstance(label, str):
            logger.warning("config.json の roots[].label が不正なため空に戻します")
            label = ""
        roots.append(RootEntry(path=path, enabled=enabled, label=label))
    return roots


def _stored_config_version(raw: dict) -> int:
    value = raw.get("config_version", 1)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return 1


class UnsupportedConfigVersionError(RuntimeError):
    """A newer config file must never be rewritten by an older application."""


class ConfigManager:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or config_path()
        self.load_warning: str | None = None
        self._save_blocked = False

    def load(self) -> AppConfig:
        self.load_warning = None
        self._save_blocked = False
        if not self.path.exists():
            return AppConfig()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            logger.exception("config.json の読み込みに失敗したため既定値で起動します: %s", self.path)
            self._block_save_after_load_failure("読み込めませんでした")
            return AppConfig()

        if not isinstance(raw, dict):
            logger.warning("config.json の形式が不正なため既定値で起動します: %s", self.path)
            self._block_save_after_load_failure("形式が不正です")
            return AppConfig()

        stored_version = _stored_config_version(raw)
        if stored_version > CONFIG_VERSION:
            self._save_blocked = True
            self.load_warning = (
                "この設定ファイルは新しいバージョンのNodivraで作成されています。"
                "設定を保護するため、このバージョンでは保存しません "
                f"(file={stored_version}, supported={CONFIG_VERSION})"
            )
            logger.error("%s: %s", self.load_warning, self.path)
            return AppConfig()

        raw_history = raw.get("search_history", [])
        if not isinstance(raw_history, list):
            logger.warning("config.json の search_history が不正なため無視します: %s", self.path)
            raw_history = []
        cfg = AppConfig(
            roots=_load_roots(raw.get("roots", [])),
            search=_load_section(SearchSettings, raw.get("search", {})),
            index=_load_section(IndexSettings, raw.get("index", {})),
            ui=_load_section(UISettings, raw.get("ui", {})),
            search_history=_string_list(raw_history),
        )
        if (
            _stored_config_version(raw) < _SQL_DEFAULT_VERSION
            and cfg.index.content_extensions == _PRE_SQL_DEFAULT_CONTENT_EXTENSIONS
        ):
            # 旧既定値をそのまま使っていた場合だけ新しい標準形式を追加する。
            # 項目を増減したカスタム設定には触れない。
            cfg.index.content_extensions.append("sql")
        if cfg.index.content_extensions == _PRE_W7_DEFAULT_CONTENT_EXTENSIONS:
            # 既定値のままの設定だけ、W7 で追加した拡張子を追記する。
            # 項目を増減したカスタム設定には触れない。
            cfg.index.content_extensions.extend(_W7_NEW_CONTENT_EXTENSIONS)
        _reapply_selected_profile(cfg)
        return cfg

    def _block_save_after_load_failure(self, reason: str) -> None:
        """壊れた設定を既定値の自動保存で上書きしない。"""
        self._save_blocked = True
        self.load_warning = (
            f"設定ファイルが{reason}。元ファイルを保護するため、この起動中は保存しません"
        )
        logger.error("%s: %s", self.load_warning, self.path)

    def save(self, config: AppConfig) -> None:
        if self._save_blocked:
            raise UnsupportedConfigVersionError(
                self.load_warning
                or "新しいバージョンの設定ファイルを上書きできません"
            )
        ensure_dir(self.path.parent)
        payload = dataclasses.asdict(config)
        payload["config_version"] = CONFIG_VERSION
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)


def _reapply_selected_profile(cfg: AppConfig) -> None:
    """プリセットを選んでいる設定は、読み込み時に常にそのプリセットの現在値にする。

    プリセット名が保存されている以上、利用者が求めているのは「その時点の
    プリセットの中身」ではなく「プリセットそのもの」。保存済みの数値ではなく
    名前を正とすることで、プリセットを調整するたびに設定移行と旧値テーブルを
    足す必要がなくなる（`main_window` が `auto` に対して既に行っている扱いと同じ）。

    `custom` は利用者が数値を直接指定した状態なので決して触れない。
    そのため 3.0.2 が `custom` へ書き換えてしまった設定は旧値のまま残るが、
    利用者が明示的に入力した値を黙って書き換えるよりは安全側に倒す。
    """
    mode = cfg.index.performance_mode
    if mode not in PROFILES:
        return
    profile = PROFILES[mode]
    if matching_profile(cfg) == mode:
        return
    apply_profile(cfg, profile)
    logger.info(
        "performance profile '%s' re-applied from the current preset "
        "(scan=%d, extract=%d, live=%d)",
        mode,
        profile.scan_workers,
        profile.extraction_workers,
        profile.live_workers,
    )
