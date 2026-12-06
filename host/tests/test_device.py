"""Device の要求/応答・パイプライン・再送を、メモリ上の偽シリアル（簡易ファーム）で確かめる。"""

import queue
import struct
import zlib

import pytest

from remkm import device as D
from remkm import protocol as P


class FakeSerial:
    """FS_READ / FS_WRITE / PING に応答する。drop に入れた番号（0 始まり）の受信フレームは捨てる。"""

    files: dict[str, bytearray] = {}
    drop: set[int] = set()
    proto = 3
    cdc_open = True
    cdc_busy = 0  # この回数だけ CDC_WRITE に BUSY を返す
    cdc_rx = bytearray()

    def __init__(self):
        self.port = self.baudrate = self.timeout = None
        self.dtr = self.rts = True
        self.rx: queue.Queue = queue.Queue()
        self.reader = P.FrameReader()
        self.nframes = 0
        self.max_inflight = 0
        self.writes_seen: list[int] = []
        self.zwrites = 0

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
            if FakeSerial.proto >= 7:
                return (bytes([0, FakeSerial.proto, 1, 0, P.USB_KM_MSC_CDC, 0]) + struct.pack("<I", 4096)
                        + bytes([FakeSerial.cdc_open, 6]) + b"0.11.0" + b"\x05\x06")  # 後ろに将来の項目
            if FakeSerial.proto >= 6:
                return (bytes([0, FakeSerial.proto, 1, 0, P.USB_KM_MSC_CDC, 0]) + struct.pack("<I", 4096)
                        + bytes([FakeSerial.cdc_open]) + b"0.10.0")
            return bytes([0, FakeSerial.proto, 0, 0, 1, 0]) + struct.pack("<I", 4096) + b"t"
        if ftype == P.CDC_WRITE:
            if not FakeSerial.cdc_open:
                return bytes([P.ST_NOT_OPEN])
            if FakeSerial.cdc_busy:
                FakeSerial.cdc_busy -= 1
                return bytes([P.ST_BUSY])
            assert len(p) <= P.MAX_PAYLOAD
            FakeSerial.cdc_rx += p
            return b"\x00"
        if ftype == P.FS_READ:
            off, n = struct.unpack("<IH", p[:6])
            return b"\x00" + bytes(FakeSerial.files[p[6:].decode()][off:off + n])
        if ftype == P.FS_READ_Z:
            off, n = struct.unpack("<IH", p[:6])
            raw = bytes(FakeSerial.files[p[6:].decode()][off:off + min(n, 8192)])
            c = zlib.compressobj(6, zlib.DEFLATED, -15)
            z = c.compress(raw) + c.flush()
            if raw and len(z) <= 1023 - 1 - 3:
                return b"\x00" + struct.pack("<BH", 1, len(raw)) + z
            raw = raw[:1019]
            return b"\x00" + struct.pack("<BH", 0, len(raw)) + raw
        if ftype in (P.FS_WRITE, P.FS_WRITE_Z):
            hl = 4 if ftype == P.FS_WRITE else 6
            off = struct.unpack("<I", p[:4])[0]
            z = p.index(0, hl)
            name, data = p[hl:z].decode(), p[z + 1:]
            if ftype == P.FS_WRITE_Z:
                data = zlib.decompress(data, -15)
                assert len(data) == struct.unpack("<H", p[4:6])[0] and len(data) <= 8192
                self.zwrites += 1
            self.writes_seen.append(off)
            f = FakeSerial.files.setdefault(name, bytearray())
            if off == 0:
                f.clear()
            if len(f) < off:
                f.extend(b"\x00" * (off - len(f)))
            f[off:off + len(data)] = data
            return b"\x00"
        if ftype == P.BLE_PAIR:
            self.pair_req = p
            return b"\x00" + struct.pack("<IB", 123456, 60)
        if ftype == P.BLE_STATUS:
            return (b"\x00" + bytes([P.LINK_BLE, P.LINK_UART, 1, 1, 1, 1, 0]) + struct.pack("<HH", 517, 12)
                    + bytes([0, 0x44, 0x1B, 0xF6, 0xD2, 0x4F, 0xCE]))
        return b"\x02"


@pytest.fixture
def dev(monkeypatch):
    FakeSerial.files = {}
    FakeSerial.drop = set()
    monkeypatch.setattr(D.serial, "Serial", FakeSerial)
    d = D.Device("fake")
    yield d
    d.close()


def text(n):
    words = b"remkm storage sync log line alpha beta gamma 0123456789 ".split()
    out, i = bytearray(), 0
    while len(out) < n:
        out += words[(i * 7) % len(words)] + (b"\n" if i % 9 == 0 else b" ")
        i += 1
    return bytes(out[:n])


@pytest.mark.parametrize("kind", ["text", "random", "mixed", "zeros"])
def test_compressed_roundtrip(dev, kind):
    import os
    n = 50_000
    data = {"text": text(n), "random": os.urandom(n), "zeros": bytes(n),
            "mixed": text(n // 2) + os.urandom(n // 4) + text(n // 4)}[kind]
    dev.fs_write("f", data)
    assert bytes(FakeSerial.files["f"]) == data
    assert dev.fs_read("f", len(data)) == data
    frames = dev.ser.nframes
    assert dev.fs_read("f") == data
    if kind in ("text", "zeros"):
        assert dev.ser.zwrites > 0
        assert frames < 40  # 非圧縮なら書き 50 + 読み 50 フレーム以上


def test_no_compression_on_old_firmware(dev, monkeypatch):
    FakeSerial.proto = 2
    try:
        dev.ping()
        dev.fs_write("f", text(20_000))
        assert dev.ser.zwrites == 0
        assert dev.fs_read("f", 20_000) == text(20_000)
    finally:
        FakeSerial.proto = 3


def test_read_write_roundtrip_sizes(dev):
    for n in (0, 1, D.READ_CHUNK - 1, D.READ_CHUNK, D.READ_CHUNK + 1, 10_000):
        data = bytes((i * 7 + n) & 0xFF for i in range(n))
        dev.fs_write("f", data)
        assert bytes(FakeSerial.files["f"]) == data
        assert dev.fs_read("f") == data
        assert dev.fs_read("f", n) == data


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


def test_ping_v5_and_v6(dev):
    st = dev.ping()
    assert (st.msc_enabled, st.usb_mode, st.cdc_dtr, st.fw_ver) == (True, P.USB_KM_MSC, False, "t")
    FakeSerial.proto = 6
    try:
        st = dev.ping()
        assert (st.proto_ver, st.usb_mounted, st.msc_enabled, st.usb_mode, st.cdc_dtr, st.disk_kib, st.fw_ver) == \
            (6, True, True, P.USB_KM_MSC_CDC, True, 4096, "0.10.0")
        assert dev.cdc_dtr
    finally:
        FakeSerial.proto = 3


def test_ping_v7_skips_unknown_trailing_fields(dev):
    FakeSerial.proto = 7
    try:
        st = dev.ping()
        assert (st.proto_ver, st.usb_mode, st.cdc_dtr, st.disk_kib, st.fw_ver) == (7, P.USB_KM_MSC_CDC, True, 4096, "0.11.0")
    finally:
        FakeSerial.proto = 3


def test_parse_ping_versions():
    head = bytes([1, 0, 2, 1]) + struct.pack("<I", 4096)
    st = D.parse_ping(bytes([5]) + head + b"0.9.0")
    assert (st.usb_mode, st.msc_enabled, st.cdc_dtr, st.fw_ver) == (P.USB_KM_MSC, True, False, "0.9.0")
    st = D.parse_ping(bytes([6]) + head + b"\x01" + b"0.10.2")
    assert (st.usb_mode, st.cdc_dtr, st.fw_ver) == (2, True, "0.10.2")
    st = D.parse_ping(bytes([7]) + head + b"\x01\x06" + b"0.11.0")
    assert (st.proto_ver, st.usb_mounted, st.leds, st.usb_mode, st.media_owner, st.cdc_dtr, st.fw_ver) == \
        (7, True, 0, 2, 1, True, "0.11.0")
    assert D.parse_ping(bytes([8]) + head + b"\x00\x06" + b"0.12.0" + bytes(20)).fw_ver == "0.12.0"


def test_cdc_write_chunks_and_busy_retry(dev):
    FakeSerial.cdc_rx = bytearray()
    FakeSerial.cdc_open, FakeSerial.cdc_busy = True, 3
    data = bytes(range(256)) * 9  # 2304 バイト → 3 フレーム
    dev.cdc_write(data)
    assert bytes(FakeSerial.cdc_rx) == data
    assert FakeSerial.cdc_busy == 0


def test_cdc_write_not_open(dev):
    FakeSerial.cdc_open = False
    try:
        with pytest.raises(D.DeviceError) as ei:
            dev.cdc_write(b"x")
        assert ei.value.status == P.ST_NOT_OPEN
    finally:
        FakeSerial.cdc_open = True


def test_cdc_state_event(dev):
    dev.ser.rx.put(P.encode_frame(P.EVENT_CDC_STATE, 0, b"\x01"))
    import time
    end = time.time() + 1
    while not dev.cdc_dtr and time.time() < end:
        time.sleep(0.01)
    assert dev.cdc_dtr


def test_ble_commands(dev):
    assert dev.ble_pair("14:5a:fc:2b:03:8c") == (123456, 60)
    assert dev.ser.pair_req == bytes([0x14, 0x5A, 0xFC, 0x2B, 0x03, 0x8C])  # 表記順
    dev.ble_pair()
    assert dev.ser.pair_req == b""
    b = dev.ble_status()
    assert (b.req_link, b.active_link, b.uart_active, b.connected, b.secure, b.bonds, b.pair_left) == \
        (P.LINK_BLE, P.LINK_UART, True, True, True, 1, 0)
    assert (b.mtu, b.conn_itvl_ms, b.address) == (517, 15.0, "44:1B:F6:D2:4F:CE")


def test_callback_exception_keeps_rx_running(dev, capsys):
    """on_event の例外で受信スレッドが止まらない（その後の要求にも応答が届く）。"""
    def boom(ftype, payload):
        raise RuntimeError("boom")

    dev.on_event = boom
    dev.ser.rx.put(P.encode_frame(P.EVENT_USB, 0, b"\x01\x00"))
    assert dev.ping().proto_ver == FakeSerial.proto
    assert dev.closed is None
    assert "boom" in capsys.readouterr().err


class BrokenSerial(FakeSerial):
    """要求を受け取った後、応答せずに外れる。"""

    def write(self, data):
        self.rx.put(OSError("unplugged"))

    def read(self, n=1):
        d = super().read(n)
        if isinstance(d, Exception):
            raise d
        return d


def test_disconnect_fails_pending_and_notifies():
    import time
    t = BrokenSerial()
    t.port = "x"
    gone = []
    d = D.Device(transport=t, on_disconnect=gone.append)
    start = time.monotonic()
    with pytest.raises(D.DeviceClosed):
        d.request(P.PING, timeout=2.0)
    assert time.monotonic() - start < 1.0  # タイムアウトまで待たない
    assert d.closed == "unplugged" and gone == ["unplugged"]
    with pytest.raises(D.DeviceClosed):
        d.ping()
    d.close()


def test_transport_without_baud_probe():
    """BLE の経路にはボーレートがないので、旧ファームの速度を探らない。"""
    t = FakeSerial()
    t.port = "ble:44:1B:F6:D2:4F:CE"
    t.link = "ble"
    with D.Device(transport=t) as d:
        assert d.link == "ble" and d.port_name == t.port
        assert t.nframes == 0
        assert d.ping().proto_ver == FakeSerial.proto


def test_port_selection(monkeypatch):
    assert D.is_ble_port("ble") and D.is_ble_port("ble:44:1B:F6:D2:4F:CE")
    assert not D.is_ble_port("/dev/ttyACM0") and not D.is_ble_port(None)
    monkeypatch.setattr(D.glob, "glob", lambda pat: ["/dev/serial/by-id/usb-1a86_x"])
    assert D.default_port() == "/dev/serial/by-id/usb-1a86_x"  # UART 優先
    from remkm import ble
    monkeypatch.setattr(D.glob, "glob", lambda pat: [])
    monkeypatch.setattr(ble, "find_paired", lambda: ["44:1B:F6:D2:4F:CE"])
    assert D.default_port() == "ble:44:1B:F6:D2:4F:CE"
    monkeypatch.setattr(ble, "find_paired", lambda: [])
    with pytest.raises(RuntimeError):
        D.default_port()
