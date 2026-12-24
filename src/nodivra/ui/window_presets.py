"""ウィンドウサイズプリセット（16:9 と 4:3 の 大・中・小 の 6 種類）。

適用時は必ず利用可能な画面領域へ収める。プリセットは大きめの値を含むため、
小さなノート PC やタスクバー・スケーリングのある環境では、そのまま適用すると
画面外へはみ出してウィンドウを操作できなくなるため。
"""

from __future__ import annotations

from dataclasses import dataclass

# ウィンドウとして成立する最小サイズ。これ以上は縮めない。
MIN_WINDOW_WIDTH = 640
MIN_WINDOW_HEIGHT = 480

_ALLOWED_ASPECTS: dict[str, float] = {
    "16:9": 16 / 9,
    "4:3": 4 / 3,
}


@dataclass(frozen=True, slots=True)
class WindowPreset:
    key: str
    label: str
    width: int
    height: int


WINDOW_PRESETS: tuple[WindowPreset, ...] = (
    WindowPreset("16x9_large", "16:9 大（1920×1080）", 1920, 1080),
    WindowPreset("16x9_medium", "16:9 中（1600×900）", 1600, 900),
    WindowPreset("16x9_small", "16:9 小（1280×720）", 1280, 720),
    WindowPreset("4x3_large", "4:3 大（1440×1080）", 1440, 1080),
    WindowPreset("4x3_medium", "4:3 中（1280×960）", 1280, 960),
    WindowPreset("4x3_small", "4:3 小（1024×768）", 1024, 768),
)


def fit_to_available(
    width: int,
    height: int,
    available_width: int,
    available_height: int,
) -> tuple[int, int]:
    """縦横比を保ったまま、利用可能な画面領域に収まるサイズへ調整する。

    画面情報が取得できない場合（0 以下）は要求値をそのまま返す。
    幅・高さそれぞれへ独立に最小値を適用すると、片方だけが最小値未満になった
    ときに縦横比が崩れる（例: 1280x720 を 800x600 に収めると、正しくは
    800x450 だが、高さだけ 480 へ底上げすると 800x480 になり比率が狂う）。
    そのため単一の縮小率だけを使う。呼び出し側（MainWindow）も固定の
    `setMinimumSize()` は設けない。設けると、ここで保った比率を Qt が
    resize() の場で底上げして壊してしまうため。
    """
    if width <= 0 or height <= 0:
        return MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT
    if available_width <= 0 or available_height <= 0:
        return width, height

    scale = min(1.0, available_width / width, available_height / height)
    return int(width * scale), int(height * scale)


def preset_by_key(key: str) -> WindowPreset | None:
    for preset in WINDOW_PRESETS:
        if preset.key == key:
            return preset
    return None


def nearest_allowed_aspect(width: int, height: int) -> str:
    """任意サイズに最も近い、許可された縦横比の名前を返す。"""
    if width <= 0 or height <= 0:
        return "16:9"
    actual = width / height
    return min(_ALLOWED_ASPECTS, key=lambda key: abs(actual - _ALLOWED_ASPECTS[key]))


def aspect_ratio_for_size(width: int, height: int) -> float:
    """任意サイズを正規化するときに使う許可済み縦横比を返す。"""
    return _ALLOWED_ASPECTS[nearest_allowed_aspect(width, height)]


def constrain_to_allowed_aspect(
    width: int, height: int, aspect: str, *, anchor: str = "width"
) -> tuple[int, int]:
    """指定した16:9または4:3へ丸める。

    既定（`anchor="width"`）は幅を保って高さを導く。上下の枠だけをドラッグする
    手動リサイズでは幅が変わらないため、`anchor="height"`を渡すと高さを保って
    幅を導く（そうしないと、幅基準の丸めが常に前回と同じ高さへ戻し、
    上下ハンドルでのリサイズが効かなくなる）。
    """
    ratio = _ALLOWED_ASPECTS.get(aspect, _ALLOWED_ASPECTS["16:9"])
    if anchor == "height":
        if height <= 0:
            return round(MIN_WINDOW_HEIGHT * ratio), MIN_WINDOW_HEIGHT
        return max(1, round(height * ratio)), height
    if width <= 0:
        return MIN_WINDOW_WIDTH, round(MIN_WINDOW_WIDTH / ratio)
    return width, max(1, round(width / ratio))
