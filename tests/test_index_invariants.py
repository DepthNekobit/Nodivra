"""登録フォルダの操作をどの順番で行っても守ることを、ランダムな操作列で確かめる。

個々の操作の細かい結果ではなく、利用者から見て破ってはいけない約束だけを毎回調べる:

1. 手動タグは、登録し続けているフォルダのファイルから勝手に外れない
2. 登録フォルダのファイルが索引に欠けているときは、必ず「未索引」か「走査が未完了」と分かる
3. 登録していないフォルダのファイルは、重複検出に出ない

失敗したときは、表示される操作列をそのまま再現手順として使える。
"""

from __future__ import annotations

import os
import random
from pathlib import Path

import pytest

from nodivra.core.models import IndexSettings, SearchSettings
from nodivra.services.control import CancelToken
from nodivra.services.duplicates import DuplicateService
from nodivra.services.indexer import Indexer
from nodivra.services.tags import file_tag_names, replace_tags
from nodivra.storage.db import open_connection

FILES = ("docs/a.txt", "docs/b.txt", "docs/sub/c.txt", "docs/sub/d.txt",
         "docs/sub/deep/e.txt", "docs/side/f.txt", "other/g.txt")


def _under(path: str, root: str) -> bool:
    return os.path.normpath(path).startswith(os.path.normpath(root).rstrip(os.sep) + os.sep)


class _World:
    def __init__(self, base: Path, rng: random.Random) -> None:
        self.base = base / "disk"
        self.db = base / "index.sqlite"
        self.rng = rng
        self.indexer = Indexer(self.db)
        self.registered: list[str] = []  # 設定にある綴りのまま
        self.tags: dict[str, str] = {}  # ファイル名（一意）→ 付いているはずの手動タグ
        self.used: list[str] = []  # 登録したことのある綴り。登録し直す操作に使う
        self.steps: list[str] = []
        self.moves = 0
        self.clock = 1_000_000
        for relative in FILES:
            path = self.base / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("same", encoding="utf-8")  # 全部が互いに重複
        for folder in (self.base, *(p for p in self.base.rglob("*") if p.is_dir())):
            self._age(folder)

    def _age(self, folder: Path) -> None:
        """変わったばかりのフォルダはクイック更新が省略しないので、更新日時を古くする（毎回別の値）。"""
        self.clock += 100
        os.utime(folder, (self.clock, self.clock))

    # --- 状態 ---
    def _files(self, root: str) -> set[str]:
        return {str(p) for p in Path(os.path.normpath(root)).rglob("*.txt")}

    def _rows(self, root: str) -> dict[str, tuple[int, set[str]]]:
        """登録フォルダの索引にあるファイル: パス → (file_id, タグ名)。"""
        conn = open_connection(self.db)
        try:
            rows = conn.execute(
                "SELECT f.file_id, f.path FROM files f JOIN roots r USING(root_id) "
                "WHERE r.path=? AND f.is_dir=0", (root,),
            ).fetchall()
            return {row["path"]: (row["file_id"], set(file_tag_names(conn, row["file_id"]))) for row in rows}
        finally:
            conn.close()

    def _spelled(self, path: str) -> str:
        """古い設定に残り得る、同じ場所を指す正規化されていない綴り。"""
        head, tail = os.path.split(path)
        return self.rng.choice([path, path + os.sep, os.sep.join((head, ".", tail))])

    def _free(self, path: str, ignore: str | None = None) -> bool:
        path = os.path.normpath(path)
        return not any(
            os.path.normpath(r) == path or _under(path, r) or _under(r, path)
            for r in self.registered if r != ignore
        )

    # --- 操作（実行できないときは None、できたら説明を返す） ---
    def add(self) -> str | None:
        again = [p for p in self.used if os.path.isdir(p) and self._free(p)]
        folders = [str(p) for p in self.base.rglob("*") if p.is_dir() and self._free(str(p))]
        if again and self.rng.random() < 0.7:
            path = self.rng.choice(again)
        elif folders:
            path = self._spelled(self.rng.choice(sorted(folders)))
        else:
            return None
        self.registered.append(path)
        self.used.append(path)
        return f"登録 {path}"

    def refresh(self) -> str | None:
        if not self.registered:
            return None
        quick = self.rng.random() < 0.5
        self.indexer.refresh(
            list(self.registered), SearchSettings(), IndexSettings(extraction_workers=1, quick_update=quick),
            content_enabled=False, cancel=CancelToken(), on_progress=lambda _payload: None,
        )
        return f"更新 quick={quick}"

    def tag(self) -> str | None:
        rows = [(p, i) for root in self.registered for p, (i, _names) in self._rows(root).items()]
        if not rows:
            return None
        chosen = self.rng.sample(sorted(rows), min(3, len(rows)))
        name = f"手動{len(self.steps)}"
        conn = open_connection(self.db)
        try:
            for path, file_id in chosen:
                replace_tags(conn, file_id, [name])
                self.tags[os.path.basename(path)] = name
            conn.commit()
        finally:
            conn.close()
        return f"タグ {name} → {[path for path, _file_id in chosen]}"

    def _edit(self, old: str, new: str) -> str:
        self.indexer.relocate_root(old, new)
        self.registered[self.registered.index(old)] = new
        return f"パス編集 {old} → {new}"

    def narrow(self) -> str | None:
        pairs = [(r, str(p)) for r in self.registered
                 for p in Path(os.path.normpath(r)).rglob("*") if p.is_dir()]
        if not pairs:
            return None
        old, new = self.rng.choice(sorted(pairs))
        self._forget_tags(self._files(old) - self._files(new))
        return self._edit(old, new)

    def _forget_tags(self, files: set[str]) -> None:
        """登録から外れたファイルのタグは、登録し直しても戻るとは約束しない（`Q-49`）。"""
        for file in files:
            self.tags.pop(os.path.basename(file), None)

    def widen(self) -> str | None:
        pairs = [(r, os.path.dirname(os.path.normpath(r))) for r in self.registered]
        pairs = [(r, p) for r, p in pairs if _under(p, str(self.base)) and self._free(p, ignore=r)]
        return self._edit(*self.rng.choice(sorted(pairs))) if pairs else None

    def _has_other_index(self, root: str) -> bool:
        conn = open_connection(self.db)
        try:
            others = [row["path"] for row in conn.execute("SELECT path FROM roots WHERE path<>?", (root,))]
        finally:
            conn.close()
        return any(
            os.path.normpath(other) == os.path.normpath(root) or _under(other, root) or _under(root, other)
            for other in others
        )

    def move(self) -> str | None:
        """エクスプローラーで改名したフォルダに合わせて、登録パスを編集する。"""
        # 登録を外した索引が残る場所は改名しない（登録外の間の変化は、次の更新まで分からなくてよい）。
        movable = [r for r in self.registered if not self._has_other_index(r)]
        if not movable:
            return None
        old = self.rng.choice(sorted(movable))
        self.moves += 1
        new = f"{os.path.normpath(old)}-{self.moves}"
        os.rename(os.path.normpath(old), new)
        self._age(Path(new).parent)
        return self._edit(old, new)

    def unregister(self) -> str | None:
        if not self.registered:
            return None
        path = self.rng.choice(sorted(self.registered))
        delete = self.rng.random() < 0.5
        self._forget_tags(self._files(path))
        self.registered.remove(path)
        if delete:
            self.indexer.remove_root(path)
        return f"登録を外す {path} 索引も削除={delete}"

    # --- 守ること ---
    def manual_tags_stay(self) -> None:
        for root in self.registered:
            for path, (_file_id, names) in self._rows(root).items():
                expected = self.tags.get(os.path.basename(path))
                assert expected is None or not os.path.exists(path) or expected in names, (
                    f"手動タグが外れた: {path}"
                )

    def missing_files_are_announced(self) -> None:
        for root in self.registered:
            missing = self._files(root) - set(self._rows(root))
            status = self.indexer.root_status([root])[root]
            assert not missing or not status["indexed"] or status["scan_partial"], (
                f"欠けているのに知らせていない: {sorted(missing)}"
            )

    def duplicates_stay_inside_registered_folders(self) -> None:
        for group in DuplicateService(self.db).detect(self.registered):
            for path in group.paths:
                assert any(_under(path, root) for root in self.registered), (
                    f"登録していないフォルダのファイルが出た: {path}"
                )


OPERATIONS = (
    "add", "add", "refresh", "refresh", "refresh", "tag", "narrow", "narrow", "widen", "move", "unregister",
)
SEQUENCE_LENGTH = 25


def _operations(rng: random.Random) -> list[str]:
    """よくある流れ（登録 → 更新 → タグ付け）から始め、その後はランダムに操作する。"""
    return ["add", "refresh", "tag", *rng.choices(OPERATIONS, k=SEQUENCE_LENGTH)]


PROMISES = (
    _World.manual_tags_stay,
    _World.missing_files_are_announced,
    _World.duplicates_stay_inside_registered_folders,
)


@pytest.mark.parametrize("seed", range(40))
def test_promises_hold_after_any_sequence_of_folder_operations(tmp_path, seed) -> None:
    world = _World(tmp_path, random.Random(seed))
    for operation in _operations(world.rng):
        done = getattr(world, operation)()
        if done is None:
            continue
        world.steps.append(done)
        broken = []
        for promise in PROMISES:
            try:
                promise(world)
            except AssertionError as exc:
                broken.append(str(exc).splitlines()[0])
        assert not broken, "\n".join([*broken, "操作の順番:", *world.steps])
