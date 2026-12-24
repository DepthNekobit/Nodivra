from types import SimpleNamespace

import psutil
import pytest

from nodivra.core import performance
from nodivra.core.models import AppConfig


def test_profile_values_keep_io_parallelism_bounded() -> None:
    assert performance.PROFILES["small"] == performance.PerformanceProfile(
        "small", "小規模 / 省メモリ", 4, 1, 2, 4, 2_000
    )
    assert performance.PROFILES["medium"] == performance.PerformanceProfile(
        "medium", "標準", 16, 4, 8, 8, 5_000
    )
    assert performance.PROFILES["large"] == performance.PerformanceProfile(
        "large", "大規模 / 高性能PC", 16, 8, 8, 32, 20_000
    )


@pytest.mark.parametrize(
    ("logical_cpu", "ram_gib", "expected"),
    [
        (2, 32, "small"),
        (3, 32, "medium"),
        (6, 32, "medium"),
        (7, 32, "large"),
        (28, 4, "small"),
        (28, 16, "medium"),
        (28, 17, "large"),
    ],
)
def test_detected_profile_uses_the_more_conservative_cpu_or_ram_tier(
    monkeypatch, logical_cpu: int, ram_gib: int, expected: str
) -> None:
    monkeypatch.setattr(performance.os, "cpu_count", lambda: logical_cpu)
    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(total=ram_gib * 1024**3),
    )

    assert performance.detected_profile().key == expected


@pytest.mark.parametrize("profile_key", tuple(performance.PROFILES))
def test_apply_and_matching_profile_round_trip(profile_key: str) -> None:
    config = AppConfig()

    performance.apply_profile(config, performance.PROFILES[profile_key])

    assert performance.matching_profile(config) == profile_key
    config.search.max_results += 1
    assert performance.matching_profile(config) is None
