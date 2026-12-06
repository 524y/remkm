"""リモートのスクリプトとの CDC 上のメッセージ（script.py）と ScriptLink（偽のデバイスで）。"""

import base64
import threading
import time

import pytest

from remkm import protocol as P
from remkm import script as S
from remkm.device import DeviceError
from remkm.scriptlink import ScriptLink


def msgs(r, data):
    return [(m.cmd, m.args, m.body, m.error) for m in r.feed(data)]


# --- 行と本体 --------------------------------------------------------------------
def test_encode():
    assert S.encode("PING") == b"PING\n"
    assert S.encode("EJECT_FAIL", "in use") == b"EJECT_FAIL in use\n"
    assert S.encode_body(3, "CLIP", "", b"") == [b"END 3 e3b0c44298fc1c14 CLIP\n"]  # 空の本体（SHA-256 の先頭 16 桁）
    lines = S.encode_body(7, "FILE", "a.txt 5", b"x" * (S.CHUNK * 2 + 1))
    assert len(lines) == 4 and all(ln.startswith(b"PART 7 ") for ln in lines[:3])
    assert lines[-1] == f"END 7 {S.checksum(b'x' * (S.CHUNK * 2 + 1))} FILE a.txt 5\n".encode()
    assert max(map(len, lines)) < S.MAX_LINE


def test_reader_lines():
    r = S.Reader(max_line=16)
    assert msgs(r, b"HEL") == []
    assert msgs(r, b"LO 2 clip\r\nPI") == [("HELLO", "2 clip", None, None)]
    assert msgs(r, b"NG\n\nX\n") == [("PING", "", None, None), ("X", "", None, None)]
    # 長すぎる行は丸ごと捨て、次の行から読む
    assert msgs(r, b"CLIP " + b"A" * 20) == []
    assert r.receiving
    assert msgs(r, b"AAAA\nPONG\n") == [("PONG", "", None, None)]
    assert r.dropped == 1 and not r.receiving
    # ASCII でない行は捨てる
    assert msgs(r, "X あ\nPING\n".encode()) == [("PING", "", None, None)]
    r.feed(b"half")
    r.reset()
    assert msgs(r, b"PONG\n") == [("PONG", "", None, None)]


def test_reader_body_roundtrip_split_anywhere():
    body = "日本語\nと改行".encode() * 3000
    data = b"".join(S.encode_body(1, "CLIP", "", body))
    r = S.Reader()
    out = []
    for i in range(0, len(data), 7):  # どこで分かれて届いてもよい
        out += r.feed(data[i:i + 7])
        if i + 7 < len(data):
            assert r.receiving
    assert out == [S.Message("CLIP", "", body)]
    assert not r.receiving


def test_reader_interleave():
    """本体の途中に本体のないメッセージ・別の本体が挟まってもよい。"""
    a = S.encode_body(1, "A", "x", b"a" * (S.CHUNK + 10))
    b = S.encode_body(2, "B", "", b"bb")
    r = S.Reader()
    out = msgs(r, a[0] + b[0] + b"EJECT\n" + a[1] + b[1] + a[2])
    assert out == [("EJECT", "", None, None), ("B", "", b"bb", None), ("A", "x", b"a" * (S.CHUNK + 10), None)]


def test_reader_broken():
    r = S.Reader()
    lines = S.encode_body(1, "CLIP", "", b"abcdefgh" * 100)
    # Base64 として正しいまま化けた
    bad = bytearray(lines[0])
    bad[20] = ord("A") if bad[20] != ord("A") else ord("B")
    [(cmd, _, body, err)] = msgs(r, bytes(bad) + lines[1])
    assert cmd == "CLIP" and body is None and "合いません" in err
    # Base64 が壊れた
    [(_, _, body, err)] = msgs(r, b"PART 2 !!!\n" + S.encode_body(2, "CLIP", "", b"x")[-1])
    assert body is None and "壊れて" in err
    # PART の欠け（END だけ）
    [(_, _, body, err)] = msgs(r, lines[1])
    assert body is None and "合いません" in err
    # 大きすぎる
    r = S.Reader(max_body=10)
    [(_, _, body, err)] = msgs(r, b"".join(S.encode_body(3, "CLIP", "", b"x" * 11)))
    assert body is None and "大きすぎ" in err
    # END の形が足りない
    assert msgs(r, b"END 1 abc\n") == []
    # 組み立て途中は MAX_PENDING まで（古いものから捨てる）
    r = S.Reader()
    for i in range(S.MAX_PENDING + 1):
        r.feed(b"PART %d " % i + base64.b64encode(b"x") + b"\n")
    assert len(r.parts) == S.MAX_PENDING and "0" not in r.parts


def test_outbox_order():
    o = S.Outbox()
    assert not o and o.next() == (b"", [])
    o.put("BIG", "", b"x" * (S.CHUNK * 2 + 1), tag="big")
    o.put("SMALL", "", b"s", tag="small")
    o.put("HELLO", "2")
    o.put("EJECT", tag="eject")
    # 本体のないメッセージが先（まとめて）
    assert o.next() == (b"HELLO 2\nEJECT\n", ["eject"])
    d, t = o.next()
    assert d.startswith(b"PART 1 ") and t == []
    o.put("PONG")  # 本体の途中でも先に送る
    assert o.next() == (b"PONG\n", [])
    d, t = o.next()
    assert d.startswith(b"PART 1 ") and t == []
    d, t = o.next()  # 最後の PART と END は一緒
    assert d.startswith(b"PART 1 ") and b"\nEND 1 " in d and t == ["big"]
    d, t = o.next()
    assert d.startswith(b"PART 2 ") and d.endswith(b" SMALL\n") and t == ["small"]
    assert not o
    o.put("A", body=b"a", tag=1)
    o.put("B", tag=2)
    assert sorted(o.clear()) == [1, 2] and not o
    # 送った行は Reader で元に戻る
    o.put("CLIP", body=b"z" * 20000)
    r = S.Reader()
    out = []
    while o:
        out += r.feed(o.next()[0])
    assert out == [S.Message("CLIP", "", b"z" * 20000)]


# --- ScriptLink --------------------------------------------------------------------
class FakeDev:
    def __init__(self, delay=0.0):
        self.written = bytearray()
        self.writes: list[bytes] = []
        self.open = True
        self.delay = delay
        self.lock = threading.Lock()

    def cdc_write(self, data):
        if not self.open:
            raise DeviceError("NOT_OPEN", P.ST_NOT_OPEN)
        time.sleep(self.delay)
        with self.lock:
            self.written += data
            self.writes.append(bytes(data))

    def take(self) -> bytes:
        with self.lock:
            d = bytes(self.written)
            self.written.clear()
            return d


@pytest.fixture
def link():
    dev = FakeDev()
    notes = []
    ln = ScriptLink(lambda: dev, notes.append)
    ln.dev = dev
    ln.notes = notes
    yield ln
    ln.stop()


def test_link_hello_and_features(link):
    got, events = [], []
    link.register("clip", ("CLIP",), on_message=got.append,
                  on_open=lambda: events.append("open"), on_close=lambda: events.append("close"))
    link.register("eject", ("EJECT_FAIL",), on_message=got.append)
    with pytest.raises(ValueError):
        link.register("x", ("PING",))
    link.connected(True)
    link.wait_idle()
    assert link.dev.take() == b"HELLO 2 clip eject\n" and events == ["open"]
    assert link.is_open and not link.ready
    link.on_device_event(P.EVENT_CDC, b"HELLO 2 eject clip future\n")
    link.wait_idle()
    assert link.ready and link.has("eject") and not link.has("other")
    # PING には PONG。知らないメッセージは無視
    link.on_device_event(P.EVENT_CDC, b"PING\nUNKNOWN 1\nEJECT_FAIL in use\n")
    link.wait_idle()
    assert link.dev.take() == b"PONG\n"
    assert [(m.cmd, m.args) for m in got] == [("EJECT_FAIL", "in use")]
    # 本体付き
    link.on_device_event(P.EVENT_CDC, b"".join(S.encode_body(1, "CLIP", "", "あ".encode())))
    link.wait_idle()
    assert got[-1] == S.Message("CLIP", "", "あ".encode())
    # 版が違う
    link.on_device_event(P.EVENT_CDC, b"HELLO 1\n")
    link.wait_idle()
    assert not link.ready and not link.has("eject") and "版が違います" in link.notes[-1]
    # 切断
    link.on_device_event(P.EVENT_CDC_STATE, b"\x00")
    link.wait_idle()
    assert events == ["open", "close"] and not link.is_open


def test_link_send(link):
    done = []
    link.send("X", on_done=lambda ok, why: done.append((ok, why)))
    link.wait_idle()
    assert done == [(False, "リモートのスクリプトが接続していません")] and link.dev.take() == b""
    with pytest.raises(ValueError):
        link.send("HELLO")
    with pytest.raises(UnicodeEncodeError):
        link.send("X", "あ")
    link.connected(True)
    link.wait_idle()
    link.dev.take()
    assert link.request("EJECT")
    assert link.dev.take() == b"EJECT\n"
    link.send("CLIP", body=b"abc", on_done=lambda ok, why: done.append((ok, why)))
    link.wait_idle()
    assert done[-1] == (True, "") and link.dev.take() == b"".join(S.encode_body(1, "CLIP", "", b"abc"))
    # リモートが閉じていた（NOT_OPEN）: 送れなかったことを知らせ、切断として扱う
    link.dev.open = False
    link.send("CLIP", body=b"x", on_done=lambda ok, why: done.append((ok, why)))
    link.wait_idle()
    assert done[-1] == (False, "リモートのスクリプトが接続していません") and not link.is_open
    assert not link.request("EJECT", timeout=1)
    # ESP32 に再接続（PING の dtr=1）すると HELLO から
    link.dev.open = True
    link.connected(True)
    link.wait_idle()
    assert link.dev.take() == b"HELLO 2\n"


def test_link_small_messages_overtake_big_body(link):
    """大きな本体を送っている間も、本体のないメッセージ（EJECT など）は待たされない。"""
    link.dev.delay = 0.02  # 1 回の書き込みに 20 ms（PART 1 行）
    link.connected(True)
    link.wait_idle()
    big_done = threading.Event()
    link.send("CLIP", body=b"x" * (S.CHUNK * 50), on_done=lambda ok, why: big_done.set())
    time.sleep(0.1)
    t = time.monotonic()
    assert link.request("EJECT")
    assert time.monotonic() - t < 0.2 and not big_done.is_set()
    big_done.wait(5)
    w = link.dev.writes
    i = w.index(b"EJECT\n")
    assert w[i - 1].startswith(b"PART ") and w[i + 1].startswith(b"PART ")
    # 届いた側で元に戻る
    r = S.Reader()
    out = r.feed(b"".join(w))
    assert [m.cmd for m in out] == ["HELLO", "EJECT", "CLIP"] and out[-1].body == b"x" * (S.CHUNK * 50)


def test_link_receiving(link):
    link.connected(True)
    link.on_device_event(P.EVENT_CDC, b"PART 1 eHh4\n")
    link.wait_idle()
    assert link.receiving
    link.on_device_event(P.EVENT_CDC, b"END 1 " + S.checksum(b"xxx").encode() + b" CLIP\n")
    link.wait_idle()
    assert not link.receiving
    link.on_device_event(P.EVENT_CDC, b"PART 2 eHh4\n")
    link.disconnected()
    link.wait_idle()
    assert not link.receiving
