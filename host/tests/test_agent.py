"""手元アプリの終了時のストレージ処理（StorageFollower.finish / Agent.shutdown / --on-exit）。"""

import os
import threading

import pytest

from remkm import agent as A
from remkm import sync as S
from remkm.device import FsEntry


class FakeDevice:
    """DeviceStore から使われる範囲の偽 ESP32。owner: 0=local, 1=remote。"""

    proto_ver = 5

    def __init__(self, files=None, owner=1):
        self.files = dict(files or {})
        self.owner = owner
        self.media_calls: list[bool] = []
        self.focus_calls: list[int] = []
        self.closed = False

    def media(self, remote):
        self.media_calls.append(remote)
        self.owner = 1 if remote else 0

    def _local(self):
        assert self.owner == 0, "remote 中に FS を使った"

    def fs_list(self):
        self._local()
        return [FsEntry(n, len(d), None) for n, d in self.files.items()]

    def fs_read(self, name, size=None):
        self._local()
        if name not in self.files:
            raise A.DeviceError("NOT_FOUND")
        return self.files[name]

    def fs_write(self, name, data):
        self._local()
        self.files[name] = bytes(data)

    def fs_utime(self, name, v):
        self._local()

    def fs_delete(self, name):
        self._local()
        del self.files[name]

    def focus(self, target):
        self.focus_calls.append(target)

    def release_all(self):
        pass

    def close(self):
        self.closed = True


class FakeAgent:
    def __init__(self, dev):
        self.dev = dev
        self.args = A.parse_args([])


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(A, "notify", lambda msg: None)


def local_files(d):
    return {n: open(os.path.join(d, n), "rb").read() for n in os.listdir(d)
            if n != S.STATE_FILE and not n.startswith(S.TMP_PREFIX)}


def write(d, name, data):
    with open(os.path.join(d, name), "wb") as f:
        f.write(data)


def test_on_exit_default_is_local():
    assert A.parse_args([]).on_exit == "local"
    assert A.parse_args(["--on-exit", "keep"]).on_exit == "keep"
    with pytest.raises(SystemExit):
        A.parse_args(["--on-exit", "bogus"])


def test_finish_local_syncs_and_hides(tmp_path):
    """リモート操作中に終了: リモートが書いた内容が手元に来て、media local で終わる。"""
    dev = FakeDevice({"from-remote.txt": b"r"}, owner=1)
    write(tmp_path, "from-local.txt", b"l")
    f = A.StorageFollower(FakeAgent(dev), str(tmp_path))
    f.finish("local")
    assert dev.media_calls == [False] and dev.owner == 0
    assert local_files(tmp_path) == {"from-remote.txt": b"r", "from-local.txt": b"l"}
    assert dev.files["from-local.txt"] == b"l"


def test_finish_remote_syncs_and_shows(tmp_path):
    dev = FakeDevice({}, owner=0)
    write(tmp_path, "a.txt", b"x")
    f = A.StorageFollower(FakeAgent(dev), str(tmp_path))
    f.finish("remote")
    assert dev.media_calls == [False, True] and dev.owner == 1
    assert dev.files["a.txt"] == b"x"


def test_finish_keep_does_nothing(tmp_path):
    dev = FakeDevice({"a.txt": b"x"}, owner=1)
    f = A.StorageFollower(FakeAgent(dev), str(tmp_path))
    f.finish("keep")
    assert dev.media_calls == [] and dev.owner == 1
    assert local_files(tmp_path) == {}


def test_finish_without_device(tmp_path):
    f = A.StorageFollower(FakeAgent(None), str(tmp_path))
    f.finish("local")  # 例外にならない
    assert not f.thread.is_alive()


def test_finish_waits_for_running_sync(tmp_path, monkeypatch):
    """同期中に終了しても、その同期が終わってから終了時の同期をする（同時に FS を触らない）。"""
    dev = FakeDevice({}, owner=0)
    started, release = threading.Event(), threading.Event()
    orig = S.reconcile
    calls = []

    def slow(storage, local, prefer):
        calls.append(prefer)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return orig(storage, local, prefer)

    monkeypatch.setattr(S, "reconcile", slow)
    f = A.StorageFollower(FakeAgent(dev), str(tmp_path))
    f.request(True)
    assert started.wait(5)
    threading.Timer(0.1, release.set).start()
    f.finish("local")
    assert calls == ["local", "storage"]
    assert dev.media_calls == [False, True, False] and dev.owner == 0


def test_finish_drops_pending_switch(tmp_path):
    """終了時は未処理の切替を捨て、on_exit の向きだけを処理する。"""
    dev = FakeDevice({}, owner=0)
    f = A.StorageFollower(FakeAgent(dev), str(tmp_path))
    with f.cv:  # スレッドが拾う前に stop させる
        f.target = True
        f.stopping = True
    f.finish("local")
    assert dev.media_calls == [False] and dev.owner == 0


def test_finish_reports_sync_error(tmp_path, monkeypatch):
    dev = FakeDevice({}, owner=1)
    msgs = []
    monkeypatch.setattr(A, "notify", msgs.append)

    def boom(*a, **k):
        raise A.DeviceError("timeout")

    monkeypatch.setattr(S, "reconcile", boom)
    A.StorageFollower(FakeAgent(dev), str(tmp_path)).finish("local")
    assert any("失敗" in m for m in msgs)


@pytest.mark.parametrize("on_exit,owner", [("local", 0), ("remote", 1), ("keep", 1)])
def test_shutdown_applies_on_exit(tmp_path, on_exit, owner):
    """Agent.shutdown: リモート操作中でも on_exit に従ってストレージを片付けてからデバイスを閉じる。"""
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    ag = A.Agent(A.parse_args(["--sync-dir", str(tmp_path), "--on-exit", on_exit]))
    ag.dev = dev
    ag.remote = True
    ag.storage = A.StorageFollower(ag, str(tmp_path))
    ag.shutdown()
    assert dev.owner == owner
    assert dev.closed and dev.focus_calls[-1] == A.P.FOCUS_NONE
    assert ("r.txt" in local_files(tmp_path)) == (on_exit != "keep")
