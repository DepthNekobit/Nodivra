# assets

アプリのアイコンをここに置く。

- ファイル名: `icon.ico`
- 形式: Windows ICO（複数解像度入りを推奨: 16 / 32 / 48 / 256 px）

`assets/icon.ico` が存在すると、自動で次の2か所に反映される。

- exe 本体のアイコン（`release.yml` の PyInstaller `--icon`）
- 実行時のウィンドウ / タスクバーアイコン（`app.py` の `setWindowIcon`）

ファイルが無い場合でもビルド・起動は問題なく動く（アイコン無しになるだけ）。
