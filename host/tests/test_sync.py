import os
import time

import pytest

from remkm import sync as S
from remkm.device import FsEntry


class FakeStorage:
    """DeviceStore 互換のメモリ上ストレージ。"""

    """stamp は (サイズ, 書き込み番号)。stamps=False で v1 ファーム相当（stamp なし）。"""

    def __init__(self, files=None, marker=None, stamps=True):
        self.files = {}
        self.ver: dict[str, int] = {}
        self.mtimes: dict[str, float] = {}
        self.n = 0
        self.stamps = stamps
        for k, v in (files or {}).items():
            self.write(k, v)
        self.marker = marker
        self.reads: list[str] = []

    def list(self):
        return {n: S.Meta(len(d), self.mtimes.get(n), (len(d), self.ver[n]) if self.stamps else None)
                for n, d in self.files.items()}

    def read(self, name):
        self.reads.append(name)
        return self.files[name]

    def write(self, name, data, mtime=None):
        self.n += 1
        self.files[name] = data
        self.ver[name] = self.n
        if mtime is not None:
            self.mtimes[name] = mtime

    def delete(self, name):
        del self.files[name]

    def read_marker(self):
        return self.marker

    def write_marker(self, value):
        self.marker = value


class FakeDevice:
    def __init__(self, files, owner=1, mtime=None):
        self.files = dict(files)
        self.owner = owner
        self.mtime = mtime
        self.media_calls: list[bool] = []

    def ping(self):
        return type("St", (), {"media_owner": self.owner})()

    def media(self, remote):
        self.media_calls.append(remote)
        self.owner = 1 if remote else 0

    def fs_list(self):
        assert self.owner == 0, "remote 中に FS を使った"
        return [FsEntry(n, len(d), self.mtime) for n, d in self.files.items()]

    def fs_read(self, name, size=None):
        assert self.owner == 0
        return self.files[name]


def local_files(d):
    return {n: open(os.path.join(d, n), "rb").read() for n in os.listdir(d)
            if n != S.STATE_FILE and not n.startswith(S.TMP_PREFIX)}


def write(d, name, data):
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


# --- pull ------------------------------------------------------------------
def test_pull_overwrites_and_restores_remote(tmp_path):
    write(tmp_path, "a.txt", b"old")
    write(tmp_path, "keep.txt", b"local only")
    dev = FakeDevice({"a.txt": b"new", "日本語.bin": b"\x00\x01", S.MARKER: b"id"}, owner=1)
    res = S.pull(dev, str(tmp_path))
    assert sorted(res.copied) == ["a.txt", "日本語.bin"]
    assert local_files(tmp_path) == {"a.txt": b"new", "日本語.bin": b"\x00\x01", "keep.txt": b"local only"}
    assert dev.media_calls == [False, True] and dev.owner == 1


def test_pull_file_mode_follows_umask(tmp_path):
    S.pull(FakeDevice({"a": b"1"}, owner=0), str(tmp_path))
    assert os.stat(tmp_path / "a").st_mode & 0o777 == 0o666 & ~S._UMASK


def test_pull_keep_local(tmp_path):
    dev = FakeDevice({"a": b"1"}, owner=1)
    S.pull(dev, str(tmp_path), keep_local=True)
    assert dev.media_calls == [False] and dev.owner == 0


def test_pull_when_already_local_does_not_switch(tmp_path):
    dev = FakeDevice({"a": b"1"}, owner=0)
    S.pull(dev, str(tmp_path / "new" / "dir"))
    assert dev.media_calls == []
    assert local_files(tmp_path / "new" / "dir") == {"a": b"1"}


def test_pull_restores_remote_on_error(tmp_path):
    dev = FakeDevice({"a": b"1"}, owner=1)
    dev.fs_read = lambda name, size=None: (_ for _ in ()).throw(RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        S.pull(dev, str(tmp_path))
    assert dev.owner == 1


def test_pull_skips_unsafe_names(tmp_path):
    dev = FakeDevice({"..": b"x", S.STATE_FILE: b"x", "ok": b"y"}, owner=0)
    res = S.pull(dev, str(tmp_path))
    assert res.copied == ["ok"] and sorted(res.skipped) == sorted(["..", S.STATE_FILE])


# --- plan ------------------------------------------------------------------
def test_plan_cases():
    base = {"same": "1", "a_mod": "1", "b_mod": "1", "a_del": "1", "b_del": "1", "both": "1",
            "a_del_b_mod": "1", "both_del": "1"}
    a = {"same": "1", "a_mod": "2", "b_mod": "1", "b_del": "1", "both": "2", "new_a": "9"}
    b = {"same": "1", "a_mod": "1", "b_mod": "2", "a_del": "1", "both": "3", "a_del_b_mod": "2", "new_b": "8"}
    ops = dict((n, op) for op, n in S.plan(a, b, base))
    assert ops == {"a_mod": "a>b", "b_mod": "b>a", "a_del": "del_b", "b_del": "del_a", "both": "conflict",
                   "a_del_b_mod": "b>a", "new_a": "a>b", "new_b": "b>a"}


def test_plan_without_base_never_deletes():
    ops = S.plan({"x": "1", "c": "1"}, {"y": "2", "c": "2"}, None)
    assert ops == [("conflict", "c"), ("a>b", "x"), ("b>a", "y")]


# --- reconcile ---------------------------------------------------------------
def test_first_sync_is_union_and_writes_marker(tmp_path):
    write(tmp_path, "l.txt", b"L")
    st = FakeStorage({"s.txt": b"S"})
    res = S.reconcile(st, S.LocalStore(str(tmp_path)), prefer="storage")
    assert not res.trusted
    assert st.files == {"s.txt": b"S", "l.txt": b"L"}
    assert local_files(tmp_path) == st.files
    assert st.marker and S.load_state(str(tmp_path))["storage_id"] == st.marker


def test_deletions_and_changes_propagate(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a", b"1")
    write(tmp_path, "b", b"1")
    write(tmp_path, "c", b"1")
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    # リモートで a を削除・b を変更、手元で c を削除
    del st.files["a"]
    st.write("b", b"2")
    os.unlink(tmp_path / "c")
    res = S.reconcile(st, loc, prefer="storage")
    assert res.trusted
    assert sorted(res.deleted_local) == ["a"] and res.to_local == ["b"] and res.deleted_storage == ["c"]
    assert st.files == local_files(tmp_path) == {"b": b"2"}


def test_reset_storage_does_not_delete_local(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a", b"1")
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    st2 = FakeStorage()  # ESP32 リセットで空になった
    res = S.reconcile(st2, loc, prefer="storage")
    assert not res.trusted and res.deleted_local == []
    assert local_files(tmp_path) == {"a": b"1"} and st2.files == {"a": b"1"}


def test_conflict_keeps_both(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "doc.txt", b"base")
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    st.write("doc.txt", b"remote")
    write(tmp_path, "doc.txt", b"local")
    res = S.reconcile(st, loc, prefer="storage")
    (cname,) = res.conflicts
    assert cname.startswith("doc (conflict ") and cname.endswith(").txt")
    assert local_files(tmp_path) == st.files == {"doc.txt": b"remote", cname: b"local"}


def test_unchanged_files_are_not_read(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "big", b"x" * 5000)
    write(tmp_path, "b", b"b")
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    write(tmp_path, "new", b"n")
    st.reads.clear()
    res = S.reconcile(st, loc, prefer="storage")
    assert st.reads == [] and res.reads == 0 and res.to_storage == ["new"]
    # 同じサイズでも stamp が変われば読む
    st.write("b", b"B")
    st.reads.clear()
    res = S.reconcile(st, loc, prefer="storage")
    assert st.reads == ["b"] and res.to_local == ["b"]
    assert open(tmp_path / "b", "rb").read() == b"B"


def test_local_change_same_size_detected(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a", b"1")
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    os.unlink(tmp_path / "a")
    write(tmp_path, "a", b"2")  # 同じサイズ・別 inode
    res = S.reconcile(st, loc, prefer="local")
    assert res.to_storage == ["a"] and st.files["a"] == b"2"


def test_without_stamps_always_reads(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a", b"1")
    st = FakeStorage(stamps=False)
    S.reconcile(st, loc, prefer="local")
    st.reads.clear()
    res = S.reconcile(st, loc, prefer="storage")
    assert st.reads == ["a"] and not res.changed()


def test_mtime_is_carried_both_ways(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a", b"1")
    os.utime(tmp_path / "a", (1_700_000_000, 1_700_000_000))
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    assert st.mtimes["a"] == 1_700_000_000
    st.write("b", b"2", mtime=1_600_000_000)
    S.reconcile(st, loc, prefer="storage")
    assert os.stat(tmp_path / "b").st_mtime == 1_600_000_000


def test_pull_sets_mtime_from_storage(tmp_path):
    raw = S.to_fat(1_700_000_001)
    S.pull(FakeDevice({"a": b"1"}, owner=0, mtime=raw), str(tmp_path))
    assert os.stat(tmp_path / "a").st_mtime == S.from_fat(raw)


def test_fat_time_roundtrip():
    t = 1_733_000_000  # 偶数秒
    assert S.from_fat(S.to_fat(t)) == t
    assert S.to_fat(0) is None and S.from_fat(0) is None and S.from_fat(None) is None
    # FAT 日時はローカル時刻をそのまま UTC として持つ
    assert time.gmtime(S.to_fat(t))[:6] == time.localtime(t)[:6]


def test_local_names_not_allowed_on_fat_are_skipped(tmp_path):
    write(tmp_path, "what?.txt", b"1")
    write(tmp_path, "ok.txt", b"1")
    write(tmp_path, "OK.TXT", b"2")  # FAT では ok.txt と同じ名前
    os.mkdir(tmp_path / "sub")
    st = FakeStorage()
    res = S.reconcile(st, S.LocalStore(str(tmp_path)), prefer="local")
    assert set(st.files) == {"OK.TXT"}
    assert sorted(res.skipped) == ["ok.txt", "sub/", "what?.txt"]


def test_conflict_name_hidden_file():
    assert S.conflict_name(".bashrc", 0).startswith(".bashrc (conflict ")


# --- 固定ファイル（リモート用のスクリプト） -------------------------------------------
FIXED = {"remkm.cmd": b"@echo off\r\n", "clip.ps1": b"\xef\xbb\xbf# ps\r\n"}


def test_fixed_files_placed_and_not_synced(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "a.txt", b"A")
    write(tmp_path, "CLIP.ps1", b"local file with a reserved name")
    st = FakeStorage({"s.txt": b"S"})
    res = S.reconcile(st, loc, prefer="local", fixed=FIXED)
    assert st.files == {"a.txt": b"A", "s.txt": b"S", **FIXED}
    assert "CLIP.ps1" in res.skipped and "CLIP.ps1" not in res.to_storage
    # 手元へは持ってこない（手元の同名ファイルもそのまま）
    assert local_files(tmp_path) == {"a.txt": b"A", "s.txt": b"S", "CLIP.ps1": b"local file with a reserved name"}
    # 2 回目: 変わっていなければ読まず・書かない
    n, st.reads = st.n, []
    res = S.reconcile(st, loc, prefer="storage", fixed=FIXED)
    assert st.n == n and st.reads == [] and not res.changed()


def test_fixed_files_rewritten_when_changed(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local", fixed=FIXED)
    st.write("clip.ps1", b"edited on the remote")  # リモートで書き換えられた
    res = S.reconcile(st, loc, prefer="storage", fixed=FIXED)
    assert st.files["clip.ps1"] == FIXED["clip.ps1"] and local_files(tmp_path) == {} and not res.changed()
    new = dict(FIXED, **{"clip.ps1": b"v2"})  # 手元アプリの更新
    S.reconcile(st, loc, prefer="local", fixed=new)
    assert st.files["clip.ps1"] == b"v2"


def test_fixed_files_after_storage_reset(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local", fixed=FIXED)
    st2 = FakeStorage()  # リセットで空
    S.reconcile(st2, loc, prefer="storage", fixed=FIXED)
    assert st2.files == FIXED


def test_fixed_none_removes(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local", fixed=FIXED)
    S.reconcile(st, loc, prefer="local", fixed={n: None for n in FIXED})
    assert st.files == {} and local_files(tmp_path) == {}


def test_pull_excludes(tmp_path):
    dev = FakeDevice({"a.txt": b"A", "clip.ps1": b"x"}, owner=0)
    res = S.pull(dev, str(tmp_path), exclude=("Clip.ps1",))
    assert res.copied == ["a.txt"] and local_files(tmp_path) == {"a.txt": b"A"}
