import os

import pytest

from remkm import sync as S


class FakeStorage:
    """DeviceStore 互換のメモリ上ストレージ。"""

    def __init__(self, files=None, marker=None):
        self.files = dict(files or {})
        self.marker = marker
        self.reads: list[str] = []

    def list(self):
        return {n: len(d) for n, d in self.files.items()}

    def read(self, name):
        self.reads.append(name)
        return self.files[name]

    def write(self, name, data):
        self.files[name] = data

    def delete(self, name):
        del self.files[name]

    def read_marker(self):
        return self.marker

    def write_marker(self, value):
        self.marker = value


class FakeDevice:
    def __init__(self, files, owner=1):
        self.files = dict(files)
        self.owner = owner
        self.media_calls: list[bool] = []

    def ping(self):
        return type("St", (), {"media_owner": self.owner})()

    def media(self, remote):
        self.media_calls.append(remote)
        self.owner = 1 if remote else 0

    def fs_list(self):
        assert self.owner == 0, "remote 中に FS を使った"
        return [(n, len(d)) for n, d in self.files.items()]

    def fs_read(self, name):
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
    dev.fs_read = lambda name: (_ for _ in ()).throw(RuntimeError("boom"))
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
    st.files["b"] = b"2"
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
    st.files["doc.txt"] = b"remote"
    write(tmp_path, "doc.txt", b"local")
    res = S.reconcile(st, loc, prefer="storage")
    (cname,) = res.conflicts
    assert cname.startswith("doc (conflict ") and cname.endswith(").txt")
    assert local_files(tmp_path) == st.files == {"doc.txt": b"remote", cname: b"local"}


def test_storage_unchanged_skips_reads(tmp_path):
    loc = S.LocalStore(str(tmp_path))
    write(tmp_path, "big", b"x" * 5000)
    st = FakeStorage()
    S.reconcile(st, loc, prefer="local")
    write(tmp_path, "new", b"n")
    st.reads.clear()
    res = S.reconcile(st, loc, prefer="local", storage_unchanged=True)
    assert st.reads == [] and res.to_storage == ["new"]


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
