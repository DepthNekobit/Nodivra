# 同梱ソフトウェアのライセンス / Third-party notices

Nodivra 本体は MIT License です（`LICENSE`）。Windows 配布版には、次のソフトウェアが
それぞれのライセンスのもとで含まれます。

| ソフトウェア | ライセンス | 全文 | 入手元 |
|---|---|---|---|
| Qt 6 | LGPL-3.0 | `LGPL-3.0.txt`, `GPL-3.0.txt` | https://download.qt.io/official_releases/qt/ |
| PySide6 / Shiboken6 | LGPL-3.0 | 同上 | https://download.qt.io/official_releases/QtForPython/ |
| Python（OpenSSL・SQLite・libffi などを含む） | PSF License ほか | `Python-LICENSE.txt` | https://www.python.org/ |
| psutil | BSD-3-Clause | `psutil-LICENSE.txt` | https://github.com/giampaolo/psutil |
| pypdf | BSD-3-Clause | `pypdf-LICENSE.txt` | https://github.com/py-pdf/pypdf |
| PyInstaller（起動部分） | GPL-2.0 と配布例外 | `PyInstaller-COPYING.txt` | https://pyinstaller.org/ |

使用した正確な版は、配布版の `licenses/VERSIONS.txt` にあります。

Qt と PySide6 は改変せず、動的リンクで使用しています。利用者は `_internal\PySide6` と
`_internal\shiboken6` の DLL を、互換性のある自分のビルドに差し替えられます。
Qt 自体が含む第三者コードの一覧は https://doc.qt.io/qt-6/licenses-used-in-qt.html にあります。
