import multiprocessing

from nodivra.app import main

# 内容抽出は ProcessPoolExecutor(spawn) を使う。spawn の子プロセスは
# メインモジュールを import するため、ガードなしで main() を呼ぶと
# 子プロセスが GUI を二重起動してしまう。freeze_support() は
# PyInstaller 等で凍結した Windows 実行ファイルに必須。
if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
