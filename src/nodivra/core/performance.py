"""端末性能に応じた、索引・検索の安全な既定値。"""

from __future__ import annotations

import os
from dataclasses import dataclass

from nodivra.core.models import AppConfig


@dataclass(frozen=True, slots=True)
class PerformanceProfile:
    key: str
    label: str
    scan_workers: int
    extraction_workers: int
    live_workers: int
    max_file_mb: int
    max_results: int


PROFILES = {
    "small": PerformanceProfile("small", "小規模 / 省メモリ", 4, 1, 2, 4, 2_000),
    "medium": PerformanceProfile("medium", "標準", 16, 4, 8, 8, 5_000),
    # ローカル NTFS では 32/16 I/O ワーカーに利点がなく、手動設定で必要時だけ増やせる。
    "large": PerformanceProfile("large", "大規模 / 高性能PC", 16, 8, 8, 32, 20_000),
}


# 3.0.1 までの `large`。3.0.2 はこの数値を移行なしで絞ったため、その版で設定画面を
# 「適用」した利用者は、この数値のまま `custom` に落ちている（Q-20）。`D-31` により
# 読み込み時には書き換えず、設定画面で利用者に更新を提案するためだけに使う。
LEGACY_LARGE_3_0_1 = PerformanceProfile("large", "大規模 / 高性能PC（3.0.1 まで）", 32, 8, 16, 32, 20_000)


def is_legacy_large_custom(config: AppConfig) -> bool:
    """`custom` の数値が 3.0.1 の `large` と完全に一致するか（1 つでも違えば利用者の値とみなす）。"""
    if config.index.performance_mode != "custom":
        return False
    legacy = LEGACY_LARGE_3_0_1
    return (
        config.index.scan_workers,
        config.index.extraction_workers,
        config.search.live_workers,
        config.index.max_file_mb,
        config.search.max_results,
    ) == (
        legacy.scan_workers,
        legacy.extraction_workers,
        legacy.live_workers,
        legacy.max_file_mb,
        legacy.max_results,
    )


def detected_profile() -> PerformanceProfile:
    """CPU と物理メモリの弱い方を採用する。psutil がない環境でも安全に動く。"""
    cores = os.cpu_count() or 1
    memory_bytes = 0
    try:
        import psutil  # type: ignore[import-not-found]

        memory_bytes = int(psutil.virtual_memory().total)
    except (ImportError, OSError):
        # 依存関係の導入前・制限環境では、CPUだけから保守的に判断する。
        pass
    cpu_tier = "small" if cores <= 2 else "medium" if cores <= 6 else "large"
    if not memory_bytes:
        return PROFILES[cpu_tier]
    gib = memory_bytes / (1024 ** 3)
    memory_tier = "small" if gib <= 4 else "medium" if gib <= 16 else "large"
    return PROFILES[min((cpu_tier, memory_tier), key=("small", "medium", "large").index)]


def matching_profile(config: AppConfig) -> str | None:
    """現在の5設定に完全一致するプロファイル名。手動変更は Custom (None)。"""
    values = (
        config.index.scan_workers,
        config.index.extraction_workers,
        config.search.live_workers,
        config.index.max_file_mb,
        config.search.max_results,
    )
    for key, profile in PROFILES.items():
        if values == (
            profile.scan_workers,
            profile.extraction_workers,
            profile.live_workers,
            profile.max_file_mb,
            profile.max_results,
        ):
            return key
    return None


def apply_profile(config: AppConfig, profile: PerformanceProfile) -> None:
    config.index.scan_workers = profile.scan_workers
    config.index.extraction_workers = profile.extraction_workers
    config.search.live_workers = profile.live_workers
    config.index.max_file_mb = profile.max_file_mb
    config.search.max_results = profile.max_results
