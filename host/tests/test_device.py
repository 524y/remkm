"""Device の要求/応答・パイプライン・再送を、メモリ上の偽シリアル（簡易ファーム）で確かめる。"""

import queue
import struct

import pytest

from remkm import device as D
from remkm import protocol as P


class FakeSerial:
    """FS_READ / FS_WRITE / PING に応答する。drop に入れた番号（0 始まり）の受信フレームは捨てる。"""

    files: dict[str, bytearray] = {}
    drop: set[int] = set()

    def __init__(self):
        self.port = self.baudrate = self.timeout = None
        self.dtr = self.rts = True
        self.rx: queue.Queue = queue.Queue()
        self.reader = P.FrameReader()
        self.nframes = 0
        self.max_inflight = 0
        self.writes_seen: list[int] = []

    def open(self):
        pass

    def close(self):
        pass

    @property
    def in_waiting(self):
        return 0

    def read(self, n=1):
        try:
            return self.rx.get(timeout=0.01)
        except queue.Empty:
            return b""

    def write(self, data):
        for ftype, seq, payload in self.reader.feed(data):
            idx = self.nframes
            self.nframes += 1
            if idx in FakeSerial.drop:
                continue
            self.rx.put(P.encode_frame(P.RESP, seq, self.handle(ftype, payload)))

    def handle(self, ftype, p):
        if ftype == P.PING:
            return bytes([0, 2, 0, 0, 1, 0]) + struct.pack("<I", 4096) + b"t"
        if ftype == P.FS_READ:
            off, n = struct.unpack("<IH", p[:6])
            return b"\x00" + bytes(FakeSerial.files[p[6:].decode()][off:off + n])
        if ftype == P.FS_WRITE:
            (off,) = struct.unpack("<I", p[:4])
            z = p.index(0, 4)
            name, data = p[4:z].decode(), p[z + 1:]
            self.writes_seen.append(off)
            f = FakeSerial.files.setdefault(name, bytearray())
            if off == 0:
                f.clear()
            if len(f) < off:
                f.extend(b"\x00" * (off - len(f)))
            f[off:off + len(data)] = data
            return b"\x00"
        return b"\x02"


@pytest.fixture
def dev(monkeypatch):
    FakeSerial.files = {}
    FakeSerial.drop = set()
    monkeypatch.setattr(D.serial, "Serial", FakeSerial)
    d = D.Device("fake")
    yield d
    d.close()


def test_read_write_roundtrip_sizes(dev):
    for n in (0, 1, D.READ_CHUNK - 1, D.READ_CHUNK, D.READ_CHUNK + 1, 10_000):
        data = bytes((i * 7 + n) & 0xFF for i in range(n))
        dev.fs_write("f", data)
        assert bytes(FakeSerial.files["f"]) == data
        assert dev.fs_read("f") == data


def test_write_retries_lost_frame(dev):
    FakeSerial.drop = {3}  # 途中のチャンクが壊れて捨てられた
    data = bytes(range(256)) * 40
    dev.fs_write("f", data)
    assert bytes(FakeSerial.files["f"]) == data
    assert dev.ser.writes_seen[0] == 0 and dev.ser.writes_seen.count(0) == 1  # offset 0 は 1 回だけ


def test_read_retries_lost_frame(dev):
    FakeSerial.files["f"] = bytearray(bytes(range(256)) * 20)
    FakeSerial.drop = {1}
    assert dev.fs_read("f") == bytes(range(256)) * 20


def test_gives_up_after_retries(dev):
    FakeSerial.files["f"] = bytearray(b"x")
    FakeSerial.drop = set(range(100))
    with pytest.raises(D.DeviceTimeout):
        dev.pipeline(P.FS_READ, [struct.pack("<IH", 0, 10) + b"f"], timeout=0.05, retries=2)
    assert dev._resp == {}
