"""手元アプリの終了時のストレージ処理（StorageFollower.finish / Agent.shutdown / --on-exit）。"""

import os
import threading
import time
from types import SimpleNamespace

import pytest

from remkm import protocol as P
from remkm import agent as A
from remkm import sync as S
from remkm.device import FsEntry


class FakeDevice:
    """DeviceStore から使われる範囲の偽 ESP32。owner: 0=local, 1=remote。"""

    proto_ver = 8

    def __init__(self, files=None, owner=1, usb_mode=1):
        self.files = dict(files or {})
        self.owner = owner
        self.usb_mode = usb_mode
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

    def ping(self):
        return SimpleNamespace(media_owner=self.owner, usb_mode=self.usb_mode)

    def focus(self, target):
        self.focus_calls.append(target)

    def release_all(self):
        pass

    def close(self):
        self.closed = True


def make_follower(tmp_path, dev, link=None):
    return A.StorageFollower(str(tmp_path), lambda: dev, link)


class FakeLink:
    """ScriptLink の代わり（リモートのスクリプト）。

    reply: ok=取り出す（EVENT_MEDIA）/ fail=EJECT_FAIL / absent=EJECT_NONE（ドライブが見えない）/ none=応答なし
    connected: スクリプトが接続していて eject の機能を知らせてきた
    """

    def __init__(self, dev, reply="ok", connected=True):
        self.dev = dev
        self.reply = reply
        self.connected = connected
        self.follower = None
        self.ejects = 0

    def has(self, feature):
        return self.connected and feature == A.EJECT_FEATURE

    def request(self, cmd, args="", timeout=10.0):
        assert cmd == "EJECT"
        self.ejects += 1
        f = self.follower
        if self.reply == "ok":
            def done():
                self.dev.owner = 0
                f.on_media(0)
            threading.Timer(0.05, done).start()
        elif self.reply == "fail":
            threading.Timer(0.05, lambda: f.on_eject_fail("file is open")).start()
        elif self.reply == "absent":
            threading.Timer(0.05, lambda: f.on_eject_fail("drive not found", True)).start()
        return True


def follower(tmp_path, dev, reply="ok", connected=True):
    link = FakeLink(dev, reply, connected)
    f = make_follower(tmp_path, dev, link)
    link.follower = f
    return f, link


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
    f = make_follower(tmp_path, dev)
    f.finish("local")
    assert dev.media_calls == [False] and dev.owner == 0
    assert local_files(tmp_path) == {"from-remote.txt": b"r", "from-local.txt": b"l"}
    assert dev.files["from-local.txt"] == b"l"


def test_finish_remote_syncs_and_shows(tmp_path):
    dev = FakeDevice({}, owner=0)
    write(tmp_path, "a.txt", b"x")
    f = make_follower(tmp_path, dev)
    f.finish("remote")
    assert dev.media_calls == [False, True] and dev.owner == 1
    assert dev.files["a.txt"] == b"x"


def test_finish_keep_does_nothing(tmp_path):
    dev = FakeDevice({"a.txt": b"x"}, owner=1)
    f = make_follower(tmp_path, dev)
    f.finish("keep")
    assert dev.media_calls == [] and dev.owner == 1
    assert local_files(tmp_path) == {}


def test_finish_without_device(tmp_path):
    f = make_follower(tmp_path, None)
    f.finish("local")  # 例外にならない
    assert not f.thread.is_alive()


def test_finish_waits_for_running_sync(tmp_path, monkeypatch):
    """同期中に終了しても、その同期が終わってから終了時の同期をする（同時に FS を触らない）。"""
    dev = FakeDevice({}, owner=0)
    started, release = threading.Event(), threading.Event()
    orig = S.reconcile
    calls = []

    def slow(storage, local, prefer, fixed=None):
        calls.append(prefer)
        if len(calls) == 1:
            started.set()
            assert release.wait(5)
        return orig(storage, local, prefer, fixed)

    monkeypatch.setattr(S, "reconcile", slow)
    f = make_follower(tmp_path, dev)
    f.request(True)
    assert started.wait(5)
    threading.Timer(0.1, release.set).start()
    f.finish("local")
    assert calls == ["local", "storage"]
    assert dev.media_calls == [False, True, False] and dev.owner == 0


def test_finish_drops_pending_switch(tmp_path):
    """終了時は未処理の切替を捨て、on_exit の向きだけを処理する。"""
    dev = FakeDevice({}, owner=0)
    f = make_follower(tmp_path, dev)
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
    make_follower(tmp_path, dev).finish("local")
    assert any("失敗" in m for m in msgs)


@pytest.mark.parametrize("on_exit,owner", [("local", 0), ("remote", 1), ("keep", 1)])
def test_shutdown_applies_on_exit(tmp_path, on_exit, owner):
    """Agent.shutdown: リモート操作中でも on_exit に従ってストレージを片付けてからデバイスを閉じる。"""
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    ag = A.Agent(A.parse_args(["--sync-dir", str(tmp_path), "--on-exit", on_exit]))
    ag.conn.attach(dev)
    ag.remote = True
    ag.storage = ag.new_storage()
    ag.shutdown()
    assert dev.owner == owner
    assert dev.closed and dev.focus_calls[-1] == A.P.FOCUS_NONE
    assert ("r.txt" in local_files(tmp_path)) == (on_exit != "keep")


def test_eject_before_local(tmp_path):
    """リモートに見せている状態でローカルへ戻る: スクリプトに取り出してもらってから同期する。"""
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    f, link = follower(tmp_path, dev, "ok")
    f.finish("local")
    assert link.ejects == 1 and dev.media_calls == [False] and dev.owner == 0
    assert local_files(tmp_path) == {"r.txt": b"r"}


def test_eject_not_needed(tmp_path):
    """すでに local・スクリプト未接続なら取り出しを頼まない。"""
    dev = FakeDevice({}, owner=0)
    f, link = follower(tmp_path, dev)
    f.finish("local")
    assert link.ejects == 0
    dev = FakeDevice({}, owner=1)
    f, link = follower(tmp_path, dev, connected=False)
    f.finish("local")
    assert link.ejects == 0 and dev.owner == 0


def test_eject_fail_keeps_remote(tmp_path, monkeypatch):
    """EJECT_FAIL: リモートに見せたまま同期しない。次にリモートへ移るときも触らない。"""
    msgs = []
    monkeypatch.setattr(A, "notify", msgs.append)
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    f, link = follower(tmp_path, dev, "fail")
    f._apply(False)
    assert dev.media_calls == [] and dev.owner == 1 and f.held
    assert any("file is open" in m for m in msgs)
    assert local_files(tmp_path) == {}
    f._apply(True)  # リモートへ戻る: media を切り替えない
    assert dev.media_calls == [] and not f.held
    link.reply = "ok"  # ファイルを閉じてから切り替え直す
    f._apply(False)
    assert dev.owner == 0 and local_files(tmp_path) == {"r.txt": b"r"}
    f.stop()


def test_eject_timeout_forces(tmp_path, monkeypatch):
    """スクリプトが応答しなければ、通知して今までどおり強制的に local にする。"""
    msgs = []
    monkeypatch.setattr(A, "notify", msgs.append)
    monkeypatch.setattr(A, "EJECT_TIMEOUT", 0.2)
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    f, link = follower(tmp_path, dev, "none")
    f.finish("local")
    assert link.ejects == 1 and dev.owner == 0 and any("応答しない" in m for m in msgs)
    assert local_files(tmp_path) == {"r.txt": b"r"}


def test_eject_aborted_by_switch_back(tmp_path, monkeypatch):
    """取り出しを待つ間にリモートへの切替が来たら、待つのをやめて次の切替に任せる。"""
    monkeypatch.setattr(A, "EJECT_TIMEOUT", 5)
    dev = FakeDevice({}, owner=1)
    f, link = follower(tmp_path, dev, "none")
    threading.Timer(0.1, lambda: f.request(True)).start()
    f.request(False)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not (link.ejects and dev.media_calls[-1:] == [True]):
        time.sleep(0.02)
    assert link.ejects == 1 and dev.media_calls == [False, True] and dev.owner == 1
    f.stop()


def test_eject_none_switches_without_waiting(tmp_path, monkeypatch):
    """EJECT_NONE: リモートにドライブが見えていない。通知せず、タイムアウトを待たずに local にして同期する。"""
    msgs = []
    monkeypatch.setattr(A, "notify", msgs.append)
    monkeypatch.setattr(A, "EJECT_TIMEOUT", 5)
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    f, link = follower(tmp_path, dev, "absent")
    t = time.monotonic()
    f._apply(False)
    assert time.monotonic() - t < 2
    assert f.last_eject == "none" and not f.held and dev.owner == 0
    assert local_files(tmp_path) == {"r.txt": b"r"}
    assert not any("取り出せません" in m for m in msgs), msgs
    f.stop()


def test_scripts_placed_only_with_cdc(tmp_path):
    """USB 構成が cdc なら Windows 用スクリプトをストレージに置き、手元には持ってこない。cdc でなければ消す。"""
    from remkm import winscript
    dev = FakeDevice({}, owner=0, usb_mode=2)
    f = make_follower(tmp_path, dev)
    f._apply(True)
    for n in winscript.NAMES:
        assert dev.files[n] == winscript.load(n)
    assert local_files(tmp_path) == {}
    dev.usb_mode = 1
    f._apply(False)
    assert not any(n in dev.files for n in winscript.NAMES)
    assert local_files(tmp_path) == {}
    f.stop()


def test_agent_eject_via_script_link(tmp_path, monkeypatch):
    """--clip off でも、ScriptLink を通してリモートのスクリプトに取り出しを頼み、EJECT_FAIL を受け取る。"""
    from remkm import script as Sc
    msgs = []
    monkeypatch.setattr(A, "notify", msgs.append)
    dev = FakeDevice({"r.txt": b"r"}, owner=1)
    dev.written = bytearray()
    dev.cdc_write = lambda data: dev.written.extend(data)
    ag = A.Agent(A.parse_args(["--sync-dir", str(tmp_path), "--clip", "off"]))
    ag.conn.attach(dev)
    ag.storage = ag.new_storage()
    try:
        ag.on_device_event(A.P.EVENT_CDC_STATE, b"\x01")
        ag.on_device_event(A.P.EVENT_CDC, b"HELLO 2 eject\n")
        ag.link.wait_idle()
        assert bytes(dev.written) == b"HELLO 2 eject\n" and ag.link.has("eject")
        dev.written.clear()

        def reply():  # EJECT が書かれたら EJECT_FAIL を返す
            deadline = time.monotonic() + 3
            while b"EJECT\n" not in dev.written and time.monotonic() < deadline:
                time.sleep(0.01)
            ag.on_device_event(A.P.EVENT_CDC, Sc.encode("EJECT_FAIL", "file is open"))
        threading.Thread(target=reply, daemon=True).start()
        ag.storage._apply(False)
        assert ag.storage.last_eject == "fail" and ag.storage.held and dev.owner == 1
        assert any("file is open" in m for m in msgs)
    finally:
        ag.storage.stop()
        ag.link.stop()


def test_usb_mode_request():
    """接続時の USB 構成: 未開始なら始める（省略時は既定）、始めてあれば合わせる、指定が上のときだけ上げる。"""
    N, KM, MSC, CDC = P.USB_NONE, P.USB_KM, P.USB_KM_MSC, P.USB_KM_MSC_CDC
    assert A.usb_mode_request(N, None) == A.DEFAULT_USB_MODE == CDC
    assert A.usb_mode_request(N, KM) == KM
    assert A.usb_mode_request(KM, None) is None
    assert A.usb_mode_request(MSC, None) is None
    assert A.usb_mode_request(KM, MSC) == MSC
    assert A.usb_mode_request(MSC, CDC) == CDC
    assert A.usb_mode_request(CDC, KM) is None  # 下げない
    assert A.usb_mode_request(MSC, MSC) is None
