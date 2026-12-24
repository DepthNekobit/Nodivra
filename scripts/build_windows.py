"""Windows 配布版（onefolder）を dist/Nodivra に作る。

PyInstaller でビルドし、使わない Qt モジュールを除いて、同梱物のライセンス文を加える。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "dist" / "Nodivra"

# アプリが使わないのに PyInstaller が入れるもの。仮想キーボードは LGPL では配布できない
# （GPL-3.0 か商用のみ）。Qml/Quick はその依存、Pdf は画像プラグインの依存でしかない。
UNUSED_QT = (
    "plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll",
    "plugins/imageformats/qpdf.dll",
    "Qt6VirtualKeyboard*.dll",
    "Qt6Qml*.dll",
    "Qt6Quick*.dll",
    "Qt6Pdf*.dll",
)
BUNDLED = ("PySide6", "shiboken6", "psutil", "pypdf", "pyinstaller")


def build() -> None:
    icon = ROOT / "assets" / "icon.ico"
    args = ["--noconfirm", "--windowed", "--name", "Nodivra", "--paths", "src"]
    if icon.exists():
        args += [f"--icon={icon}", f"--add-data={icon};assets"]
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", *args, "src/nodivra/__main__.py"], cwd=ROOT, check=True
    )


def remove_unused_qt() -> None:
    qt = APP / "_internal" / "PySide6"
    for pattern in UNUSED_QT:
        for path in qt.glob(pattern):
            path.unlink()
            print("removed", path.relative_to(APP))


def _license_of(package: str) -> Path:
    for entry in metadata.files(package) or []:
        if entry.name.upper().startswith(("LICENSE", "COPYING")):
            return Path(str(entry.locate()))
    raise FileNotFoundError(f"{package} のライセンス文が見つかりません")


def add_licenses() -> None:
    target = APP / "licenses"
    shutil.copytree(ROOT / "licenses", target, dirs_exist_ok=True)
    shutil.copy(ROOT / "LICENSE", APP / "LICENSE.txt")
    shutil.copy(Path(sys.base_prefix) / "LICENSE.txt", target / "Python-LICENSE.txt")
    shutil.copy(_license_of("psutil"), target / "psutil-LICENSE.txt")
    shutil.copy(_license_of("pypdf"), target / "pypdf-LICENSE.txt")
    shutil.copy(_license_of("pyinstaller"), target / "PyInstaller-COPYING.txt")
    versions = [f"Python {sys.version.split()[0]}"]
    versions += [f"{name} {metadata.version(name)}" for name in BUNDLED]
    (target / "VERSIONS.txt").write_text("\n".join(versions) + "\n", encoding="utf-8")


if __name__ == "__main__":
    build()
    remove_unused_qt()
    add_licenses()
