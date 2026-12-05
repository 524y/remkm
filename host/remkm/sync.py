"""ESP32 ストレージと手元ディレクトリのコピー・同期。

- pull(): ストレージの全ファイルを手元へ上書きコピー（削除はしない）
- reconcile(): 前回同期時の一覧（ベース）との 3 方向比較で、両側を同じ内容にそろえる。
  削除も反映し、両側で変更されていれば prefer 側を採用してもう一方を「衝突コピー」として残す。

ストレージは RAM ディスクなので ESP32 のリセットで空になる。ストレージに印ファイル（MARKER）を置き、
印が手元の状態ファイルと一致しないときはベースを信用せず、削除を反映しない（和集合でそろえる）。

ストアは list() -> {name: size}, read(name), write(name, data), delete(name) を持つ。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field

from .device import Device, DeviceError

MARKER = ".remkm-id"           # ストレージ側の印
STATE_FILE = ".remkm-sync.json"  # 手元ディレクトリ側の状態
TMP_PREFIX = ".remkm-tmp-"
FAT_BAD_CHARS = set('"*/:<>?\\|')
MAX_NAME_BYTES = 199  # firmware の valid_name()
_UMASK = os.umask(0)
os.umask(_UMASK)


def default_dir() -> str:
    return os.path.expanduser(os.environ.get("REMKM_DIR") or "~/remkm-storage")


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fat_name_ok(name: str) -> bool:
    """ストレージ（FAT, ルート直下）に置ける名前か。"""
    return (0 < len(name.encode()) <= MAX_NAME_BYTES and name not in (".", "..")
            and not any(c in FAT_BAD_CHARS or ord(c) < 0x20 for c in name)
            and not name.endswith((" ", ".")))


def local_name_ok(name: str) -> bool:
    """手元に書いてよい名前か（リモートが書いた名前は信用しない）。"""
    return (bool(name) and name not in (".", "..") and "/" not in name and "\0" not in name
            and name not in (STATE_FILE,) and not name.startswith(TMP_PREFIX))


# --- stores ---------------------------------------------------------------
class LocalStore:
    def __init__(self, root: str):
        self.root = root
        self.skipped: list[str] = []  # ストレージに置けない名前・サブディレクトリ

    def list(self) -> dict[str, int]:
        os.makedirs(self.root, exist_ok=True)
        out: dict[str, int] = {}
        seen: set[str] = set()
        self.skipped = []
        for ent in sorted(os.scandir(self.root), key=lambda e: e.name):
            if ent.name == STATE_FILE or ent.name.startswith(TMP_PREFIX):
                continue
            if not ent.is_file(follow_symlinks=False):
                self.skipped.append(ent.name + ("/" if ent.is_dir() else ""))
                continue
            # FAT は大文字小文字を区別しないので、衝突する 2 つ目以降は扱わない
            if not fat_name_ok(ent.name) or ent.name.casefold() in seen:
                self.skipped.append(ent.name)
                continue
            seen.add(ent.name.casefold())
            out[ent.name] = ent.stat(follow_symlinks=False).st_size
        return out

    def path(self, name: str) -> str:
        if not local_name_ok(name):
            raise ValueError(f"不正なファイル名: {name!r}")
        return os.path.join(self.root, name)

    def read(self, name: str) -> bytes:
        with open(self.path(name), "rb") as f:
            return f.read()

    def write(self, name: str, data: bytes) -> None:
        dst = self.path(name)
        os.makedirs(self.root, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, dir=self.root)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o666 & ~_UMASK)  # mkstemp は 0600 で作る
            os.replace(tmp, dst)  # 途中で失敗しても中途半端なファイルを残さない
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def delete(self, name: str) -> None:
        try:
            os.unlink(self.path(name))
        except FileNotFoundError:
            pass


class DeviceStore:
    """ESP32 のストレージ（media owner = local のときのみ使える）。"""

    def __init__(self, dev: Device):
        self.dev = dev

    def list(self) -> dict[str, int]:
        return {n: s for n, s in self.dev.fs_list() if n != MARKER}

    def read(self, name: str) -> bytes:
        return self.dev.fs_read(name)

    def write(self, name: str, data: bytes) -> None:
        self.dev.fs_write(name, data)

    def delete(self, name: str) -> None:
        self.dev.fs_delete(name)

    def read_marker(self) -> str | None:
        try:
            return self.dev.fs_read(MARKER).decode(errors="replace").strip() or None
        except DeviceError as ex:
            if "NOT_FOUND" in str(ex):
                return None
            raise

    def write_marker(self, value: str) -> None:
        self.dev.fs_write(MARKER, value.encode())


# --- pull -----------------------------------------------------------------
@dataclass
class PullResult:
    copied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    nbytes: int = 0


def pull_files(src, dst: LocalStore) -> PullResult:
    """src（ストレージ）の全ファイルを dst へ上書きコピーする。"""
    res = PullResult()
    for name in sorted(src.list()):
        if not local_name_ok(name):
            res.skipped.append(name)
            continue
        data = src.read(name)
        dst.write(name, data)
        res.copied.append(name)
        res.nbytes += len(data)
    return res


def pull(dev: Device, directory: str, keep_local: bool = False) -> PullResult:
    """media を local にしてストレージの全ファイルを directory へコピーし、元が remote なら戻す。"""
    was_remote = dev.ping().media_owner == 1
    if was_remote:
        dev.media(False)
    try:
        return pull_files(DeviceStore(dev), LocalStore(directory))
    finally:
        if was_remote and not keep_local:
            dev.media(True)


# --- reconcile --------------------------------------------------------------
@dataclass
class SyncResult:
    to_local: list[str] = field(default_factory=list)      # 手元へコピー
    to_storage: list[str] = field(default_factory=list)    # ストレージへコピー
    deleted_local: list[str] = field(default_factory=list)
    deleted_storage: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)     # 作った衝突コピーの名前
    skipped: list[str] = field(default_factory=list)
    trusted: bool = True  # False: ベースを信用せず削除を反映しなかった（リセット後など）

    def changed(self) -> bool:
        return bool(self.to_local or self.to_storage or self.deleted_local or self.deleted_storage)

    def summary(self) -> str:
        parts = []
        for label, items in (("→手元", self.to_local), ("→ストレージ", self.to_storage),
                             ("手元削除", self.deleted_local), ("ストレージ削除", self.deleted_storage),
                             ("衝突", self.conflicts), ("対象外", self.skipped)):
            if items:
                parts.append(f"{label} {len(items)}")
        return "、".join(parts) or "変更なし"


def conflict_name(name: str, when: float | None = None) -> str:
    stem, ext = os.path.splitext(name)
    if not stem:  # ".bashrc" のような名前
        stem, ext = name, ""
    ts = time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
    return f"{stem} (conflict {ts}){ext}"


def plan(a: dict[str, str], b: dict[str, str], base: dict[str, str] | None):
    """3 方向比較。a が優先側。返り値は [(op, name)]。

    op: "a>b" a の内容を b へ、"b>a" b の内容を a へ、"del_a" / "del_b" 削除、
        "conflict" 両側で変更（a を採用し、b の内容を衝突コピーとして両側に残す）。
    base が None ならベース不明として扱い、削除は一切しない。
    """
    ops = []
    base = base or {}
    for name in sorted(set(a) | set(b)):
        ha, hb, ho = a.get(name), b.get(name), base.get(name)
        if ha == hb:
            continue
        if ha == ho:        # a は前回のまま → b の変更を採用
            ops.append(("b>a", name) if hb is not None else ("del_a", name))
        elif hb == ho:      # b は前回のまま → a の変更を採用
            ops.append(("a>b", name) if ha is not None else ("del_b", name))
        elif ha is None:    # a で削除、b で変更 → 変更を残す
            ops.append(("b>a", name))
        elif hb is None:
            ops.append(("a>b", name))
        else:
            ops.append(("conflict", name))
    return ops


class _Snap:
    """ストアのハッシュ一覧。読んだ内容はコピーに再利用する。"""

    def __init__(self, store, known: dict[str, dict] | None = None):
        self.store = store
        self.data: dict[str, bytes] = {}
        self.hashes: dict[str, str] = {}
        for name, size in store.list().items():
            k = (known or {}).get(name)
            if k is not None and k.get("size") == size:
                self.hashes[name] = k["sha256"]
            else:
                self.data[name] = store.read(name)
                self.hashes[name] = sha256(self.data[name])

    def get(self, name: str) -> bytes:
        if name not in self.data:
            self.data[name] = self.store.read(name)
        return self.data[name]


def load_state(directory: str) -> dict:
    try:
        with open(os.path.join(directory, STATE_FILE), encoding="utf-8") as f:
            st = json.load(f)
        if isinstance(st, dict) and isinstance(st.get("files"), dict):
            return st
    except (OSError, ValueError):
        pass
    return {}


def save_state(directory: str, state: dict) -> None:
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, dir=directory)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, os.path.join(directory, STATE_FILE))


def reconcile(storage, local: LocalStore, prefer: str, storage_unchanged: bool = False) -> SyncResult:
    """ストレージと手元をそろえる。prefer は衝突時に採用する側（"storage" / "local"）。

    storage は DeviceStore 互換（read_marker / write_marker を持つ）。
    storage_unchanged=True なら、前回同期からストレージが変わっていない前提で
    サイズが一致するファイルは読まずにベースのハッシュを使う（media がずっと local だった場合）。
    """
    assert prefer in ("storage", "local")
    directory = local.root
    state = load_state(directory)
    sid = state.get("storage_id")
    marker = storage.read_marker()
    trusted = bool(sid) and marker == sid
    base_full: dict[str, dict] = state.get("files", {}) if trusted else {}
    base = {n: v["sha256"] for n, v in base_full.items()} if trusted else None

    s = _Snap(storage, base_full if (trusted and storage_unchanged) else None)
    loc = _Snap(local)
    a, b = (s, loc) if prefer == "storage" else (loc, s)
    res = SyncResult(trusted=trusted, skipped=list(local.skipped))
    res.skipped += [n for n in s.hashes if not local_name_ok(n)]
    for n in res.skipped:
        s.hashes.pop(n, None)

    def copy(src: _Snap, dst: _Snap, name: str, data: bytes | None = None) -> None:
        data = src.get(name) if data is None else data
        dst.store.write(name, data)
        dst.data[name] = data
        dst.hashes[name] = sha256(data)
        (res.to_local if dst is loc else res.to_storage).append(name)

    def delete(side: _Snap, name: str) -> None:
        side.store.delete(name)
        side.hashes.pop(name, None)
        (res.deleted_local if side is loc else res.deleted_storage).append(name)

    for op, name in plan(a.hashes, b.hashes, base):
        if op == "a>b":
            copy(a, b, name)
        elif op == "b>a":
            copy(b, a, name)
        elif op == "del_a":
            delete(a, name)
        elif op == "del_b":
            delete(b, name)
        else:  # conflict: a を採用し、b の内容は衝突コピーとして両側に置く
            loser = b.get(name)
            cname = conflict_name(name)
            copy(b, a, cname, loser)
            copy(a, b, cname, loser)
            copy(a, b, name)
            res.conflicts.append(cname)

    new_id = sid if trusted else (sid or uuid.uuid4().hex)
    if marker != new_id:
        storage.write_marker(new_id)
    sizes = local.list()
    save_state(directory, {
        "storage_id": new_id,
        "files": {n: {"size": sizes[n], "sha256": h} for n, h in loc.hashes.items() if n in sizes},
    })
    return res
