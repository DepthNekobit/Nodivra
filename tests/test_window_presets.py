from __future__ import annotations

import pytest

from nodivra.ui.window_presets import (
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    WINDOW_PRESETS,
    aspect_ratio_for_size,
    fit_to_available,
    nearest_allowed_aspect,
    preset_by_key,
)


def test_presets_cover_16x9_and_4x3_in_three_sizes() -> None:
    assert len(WINDOW_PRESETS) == 6
    assert len({p.key for p in WINDOW_PRESETS}) == 6
    wide = [p for p in WINDOW_PRESETS if p.key.startswith("16x9")]
    standard = [p for p in WINDOW_PRESETS if p.key.startswith("4x3")]
    assert len(wide) == 3 and len(standard) == 3
    for preset in wide:
        assert preset.width * 9 == preset.height * 16
    for preset in standard:
        assert preset.width * 3 == preset.height * 4
    # 各比率で 大 > 中 > 小 になっている
    for group in (wide, standard):
        widths = [p.width for p in group]
        assert widths == sorted(widths, reverse=True)


def test_preset_that_fits_is_applied_unchanged() -> None:
    assert fit_to_available(1280, 720, 1920, 1080) == (1280, 720)


def test_preset_larger_than_screen_is_shrunk_and_keeps_aspect_ratio() -> None:
    width, height = fit_to_available(1920, 1080, 1280, 1000)
    assert (width, height) == (1280, 720)  # 幅で律速し、16:9 を保つ
    assert width <= 1280 and height <= 1000


def test_shrink_is_limited_by_the_tighter_screen_dimension() -> None:
    width, height = fit_to_available(1920, 1080, 1920, 540)
    assert (width, height) == (960, 540)  # 高さで律速する


@pytest.mark.parametrize(
    ("available_width", "available_height"),
    [(1024, 600), (800, 600), (640, 480), (500, 400)],
)
def test_fitted_size_never_exceeds_the_available_screen(
    available_width: int, available_height: int
) -> None:
    for preset in WINDOW_PRESETS:
        width, height = fit_to_available(
            preset.width, preset.height, available_width, available_height
        )
        assert width <= available_width
        assert height <= available_height


def test_aspect_ratio_is_kept_exactly_even_when_only_one_min_dimension_would_be_missed() -> None:
    """レビュー指摘の再現: 片方の軸だけ最小値未満でも縦横比を優先する。

    1280x720 を 800x600 の作業領域に収めると、幅基準で 800x450 が正しい。
    高さだけを 480 へ底上げすると比率が 16:9 から崩れるため、そうしない
    （MainWindow も固定の setMinimumSize() を設けず、この値をそのまま使う）。
    """
    assert fit_to_available(1280, 720, 800, 600) == (800, 450)


def test_result_may_fall_below_the_nominal_minimum_to_preserve_aspect_ratio() -> None:
    """縦横比の維持を優先するため、名目上の最小サイズより小さくなることもある。"""
    width, height = fit_to_available(1920, 1080, 700, 20_000)
    assert (width, height) == (700, 393)
    assert height < MIN_WINDOW_HEIGHT


def test_unknown_screen_size_keeps_the_requested_size() -> None:
    assert fit_to_available(1600, 900, 0, 0) == (1600, 900)


def test_broken_stored_size_falls_back_to_the_minimum() -> None:
    assert fit_to_available(0, 0, 1920, 1080) == (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
    assert fit_to_available(-10, -10, 1920, 1080) == (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)


def test_preset_lookup_by_key() -> None:
    assert preset_by_key("16x9_small").width == 1280
    assert preset_by_key("does-not-exist") is None


def test_nearest_allowed_aspect_normalizes_the_previous_default_to_16x9() -> None:
    assert nearest_allowed_aspect(1280, 820) == "16:9"
    assert aspect_ratio_for_size(1280, 820) == pytest.approx(16 / 9)


def test_nearest_allowed_aspect_recognizes_4x3() -> None:
    assert nearest_allowed_aspect(1100, 825) == "4:3"
    assert aspect_ratio_for_size(1100, 825) == pytest.approx(4 / 3)
