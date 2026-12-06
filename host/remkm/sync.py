"""ESP32 ストレージと手元ディレクトリのコピー・同期。

- pull(): ストレージの全ファイルを手元へ上書きコピー（削除はしない）
- reconcile(): 前回同期時の一覧（ベース）との 3 方向比較で、両側を同じ内容にそろえる。
  削除も反映し、両側で変更されていれば prefer 側を採用してもう一方を「衝突コピー」として残す。

ストレージは RAM ディスクなので ESP32 のリセットで空になる。ストレージに印ファイル（MARKER）を置き、
印が手元の状態ファイルと一致しないときはベースを信用せず、削除を反映しない（和集合でそろえる）。

差分同期: 同期のたびに両側の stamp（ストレージ: サイズ + FAT の更新日時、手元: サイズ + mtime_ns + inode）を
状態ファイルに記録し、次回 stamp が同じファイルは読まずに前回のハッシュを使う。
FAT の日時は 2 秒単位なので、2 秒以内に同じサイズで書き換えられると変更を見逃しうる。

固定ファイル（fixed）: リモート用のスクリプトなど、手元アプリがストレージに置くファイル。同期の対象外で、
手元ディレクトリの同名のファイルは扱わない（対象外）。内容が違えば上書きし、値が None なら消す。

ストアは list() -> {name: Meta}, read(name), write(name, data, mtime), delete(name) を持つ。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from typing import NamedTuple

from .device import Device, DeviceError

MARKER = ".remkm-id"           # ストレージ側の印
STATE_FILE = ".remkm-sync.json"  # 手元ディレクトリ側の状態
TMP_PREFIX = ".remkm-tmp-"
FAT_BAD_CHARS = set('"*/:<>?\\|')
MAX_NAME_BYTES = 199  # firmware の valid_name()
_UMASK = os.umask(0)
os.umask(_UMASK)
FAT_MIN = calendar.timegm((1981, 1, 1, 0, 0, 0))  # これより前の FAT 日時は「時計未設定」とみなす


class Meta(NamedTuple):
    size: int
    mtime: float | None   # 実時刻の epoch 秒（不明なら None）
    stamp: tuple | None   # 変更検出用。None なら毎回読む


def to_fat(t: float) -> int | None:
    """実時刻 → FAT 日時（ローカル時刻を UTC とみなした epoch 秒）。"""
    v = calendar.timegm(time.localtime(t))
    return v if v >= FAT_MIN else None


def from_fat(v: int | None) -> float | None:
    if v is None or v < FAT_MIN:
        return None
    return time.mktime(time.gmtime(v)[:8] + (-1,))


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

    def list(self) -> dict[str, Meta]:
        os.makedirs(self.root, exist_ok=True)
        out: dict[str, Meta] = {}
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
            st = ent.stat(follow_symlinks=False)
            out[ent.name] = Meta(st.st_size, st.st_mtime, (st.st_size, st.st_mtime_ns, st.st_ino))
        return out

    def path(self, name: str) -> str:
        if not local_name_ok(name):
            raise ValueError(f"不正なファイル名: {name!r}")
        return os.path.join(self.root, name)

    def read(self, name: str) -> bytes:
        with open(self.path(name), "rb") as f:
            return f.read()

    def write(self, name: str, data: bytes, mtime: float | None = None) -> None:
        dst = self.path(name)
        os.makedirs(self.root, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=TMP_PREFIX, dir=self.root)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.chmod(tmp, 0o666 & ~_UMASK)  # mkstemp は 0600 で作る
            if mtime is not None:
                os.utime(tmp, (mtime, mtime))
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

    def list(self) -> dict[str, Meta]:
        out = {e.name: Meta(e.size, from_fat(e.mtime), None if e.mtime is None else (e.size, e.mtime))
               for e in self.dev.fs_list() if e.name != MARKER}
        self._sizes = {n: m.size for n, m in out.items()}
        return out

    def read(self, name: str) -> bytes:
        # 一覧のサイズが分かれば、必要な範囲だけ（圧縮して）読む
        return self.dev.fs_read(name, getattr(self, "_sizes", {}).get(name))

    def write(self, name: str, data: bytes, mtime: float | None = None) -> None:
        self.dev.fs_write(name, data)
        v = None if mtime is None else to_fat(mtime)
        if v is not None and (self.dev.proto_ver or 0) >= 2:
            self.dev.fs_utime(name, v)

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


def pull_files(src, dst: LocalStore, exclude=()) -> PullResult:
    """src（ストレージ）の全ファイルを dst へ上書きコピーする。exclude の名前（固定ファイル）は持ってこない。"""
    res = PullResult()
    ex = {n.casefold() for n in exclude}
    for name, meta in sorted(src.list().items()):
        if name.casefold() in ex:
            continue
        if not local_name_ok(name):
            res.skipped.append(name)
            continue
        data = src.read(name)
        dst.write(name, data, meta.mtime)
        res.copied.append(name)
        res.nbytes += len(data)
    return res


def pull(dev: Device, directory: str, keep_local: bool = False, exclude=()) -> PullResult:
    """media を local にしてストレージの全ファイルを directory へコピーし、元が remote なら戻す。"""
    was_remote = dev.ping().media_owner == 1
    if was_remote:
        dev.media(False)
    try:
        return pull_files(DeviceStore(dev), LocalStore(directory), exclude)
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
    reads: int = 0        # 内容を読んだストレージ上のファイル数（差分同期の効き具合）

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
    """ストアのハッシュ一覧。stamp が前回と同じファイルは読まない。読んだ内容はコピーに再利用する。

    exclude（casefold した名前）のファイルは扱わない（excluded に入れる）。
    """

    def __init__(self, store, known: dict[str, tuple[list, str]] | None = None, exclude: set[str] = frozenset()):
        self.store = store
        self.data: dict[str, bytes] = {}
        self.hashes: dict[str, str] = {}
        self.all_meta = store.list()
        self.meta = {n: m for n, m in self.all_meta.items() if n.casefold() not in exclude}
        self.excluded = sorted(n for n in self.all_meta if n not in self.meta)
        self.read_count = 0
        for name, m in self.meta.items():
            k = (known or {}).get(name)
            if k is not None and m.stamp is not None and list(m.stamp) == k[0]:
                self.hashes[name] = k[1]
            else:
                self.hashes[name] = sha256(self.get(name))

    def get(self, name: str) -> bytes:
        if name not in self.data:
            self.data[name] = self.store.read(name)
            self.read_count += 1
        return self.data[name]

    def mtime(self, name: str) -> float | None:
        m = self.meta.get(name)
        return m.mtime if m else None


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


def reconcile(storage, local: LocalStore, prefer: str, fixed: dict[str, bytes | None] | None = None) -> SyncResult:
    """ストレージと手元をそろえる。prefer は衝突時に採用する側（"storage" / "local"）。

    storage は DeviceStore 互換（read_marker / write_marker を持つ）。
    fixed: ストレージに置く固定ファイル {名前: 内容}（None なら消す）。同期の対象外（モジュールの説明）。
    """
    fixed = fixed or {}
    reserved = {n.casefold() for n in fixed}
    assert prefer in ("storage", "local")
    directory = local.root
    state = load_state(directory)
    files: dict[str, dict] = state.get("files", {})
    sid = state.get("storage_id")
    marker = storage.read_marker()
    trusted = bool(sid) and marker == sid
    base = {n: v["sha256"] for n, v in files.items()} if trusted else None

    def known(side: str) -> dict[str, tuple[list, str]]:
        return {n: (v[side], v["sha256"]) for n, v in files.items() if v.get(side)}

    s = _Snap(storage, known("storage") if trusted else None, reserved)
    loc = _Snap(local, known("local"), reserved)
    a, b = (s, loc) if prefer == "storage" else (loc, s)
    res = SyncResult(trusted=trusted, skipped=list(local.skipped) + loc.excluded)
    res.skipped += [n for n in s.hashes if not local_name_ok(n)]
    for n in res.skipped:
        s.hashes.pop(n, None)

    def copy(src: _Snap, dst: _Snap, name: str, data: bytes | None = None, mtime: float | None = None) -> None:
        if data is None:
            data, mtime = src.get(name), src.mtime(name)
        dst.store.write(name, data, mtime)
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
            loser, lmt = b.get(name), b.mtime(name)
            cname = conflict_name(name)
            copy(b, a, cname, loser, lmt)
            copy(a, b, cname, loser, lmt)
            copy(a, b, name)
            res.conflicts.append(cname)
    res.reads = s.read_count
    fixed_state = _place_fixed(storage, s, fixed, state.get("fixed", {}) if trusted else {})

    new_id = sid if trusted else (sid or uuid.uuid4().hex)
    if marker != new_id:
        storage.write_marker(new_id)
    # 書き込み後の stamp を記録する（次回、変わっていないファイルを読まずに済ませる）
    lmeta = local.list() if res.changed() or res.conflicts else loc.meta
    s_changed = res.changed() or res.conflicts or fixed_state is None
    smeta = storage.list() if s_changed else s.all_meta
    if fixed_state is None:
        fixed_state = {n: {"sha256": sha256(d), "storage": list(smeta[n].stamp)}
                       for n, d in fixed.items() if d is not None and n in smeta and smeta[n].stamp is not None}
    out = {}
    for n, h in loc.hashes.items():
        if n not in lmeta:
            continue
        e = {"sha256": h, "local": list(lmeta[n].stamp)}
        sm = smeta.get(n)
        if sm is not None and sm.stamp is not None and s.hashes.get(n) == h:
            e["storage"] = list(sm.stamp)
        out[n] = e
    save_state(directory, {"storage_id": new_id, "files": out, "fixed": fixed_state})
    return res


def _place_fixed(storage, s: _Snap, fixed: dict[str, bytes | None], known: dict) -> dict | None:
    """固定ファイルを置く・消す。書き換えなければ状態（{名前: {sha256, storage}}）を、書き換えたら None を返す。

    前回置いたときの stamp と内容のハッシュが同じなら読まずに済ませる。
    """
    on_storage = {n.casefold(): n for n in s.excluded}
    out = {}
    wrote = False
    for name, data in fixed.items():
        cur = on_storage.get(name.casefold())
        if data is None:
            if cur is not None:
                storage.delete(cur)
                wrote = True
            continue
        h = sha256(data)
        m = s.all_meta.get(cur) if cur else None
        k = known.get(name)
        if cur == name and m is not None and m.stamp is not None and k and k.get("sha256") == h \
                and k.get("storage") == list(m.stamp):
            out[name] = k
            continue
        if cur == name and m is not None and m.size == len(data) and sha256(storage.read(name)) == h:
            if m.stamp is not None:
                out[name] = {"sha256": h, "storage": list(m.stamp)}
            continue
        if cur is not None and cur != name:  # 大文字小文字だけ違う名前で残っている
            storage.delete(cur)
        storage.write(name, data, None)
        wrote = True
    return None if wrote else out
