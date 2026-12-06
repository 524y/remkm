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
    proto = 9
    usb_mode = P.USB_KM_MSC_CDC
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
            return (bytes([0, FakeSerial.proto, 1, 0, FakeSerial.usb_mode, 0]) + struct.pack("<I", 4096)
                    + bytes([FakeSerial.cdc_open, 6]) + b"0.12.0" + b"\x05\x06")  # 後ろに将来の項目
        if ftype == P.MSC_ENABLE:  # 上げる方向にだけ変わる
            if FakeSerial.usb_mode == P.USB_NONE or p[0] > FakeSerial.usb_mode:
                FakeSerial.usb_mode = p[0]
            return bytes([0, FakeSerial.usb_mode])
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
        if ftype == P.BLE_UNPAIR:
            self.unpair_req = p
            return b"\x04" if p == bytes(6) else b"\x00"  # 00:00:00:00:00:00 は NOT_FOUND
        if ftype == P.BLE_STATUS:
            host = bytes([0x14, 0x5A, 0xFC, 0x2B, 0x03, 0x8C])
            other = bytes([0xA0, 0xB1, 0xC2, 0xD3, 0xE4, 0xF5])
            return (b"\x00" + bytes([P.LINK_BLE, P.LINK_UART, 1, 1, 1, 2, 0]) + struct.pack("<HH", 517, 12)
                    + bytes([0, 0x44, 0x1B, 0xF6, 0xD2, 0x4F, 0xCE])
                    + bytes([3]) + host + bytes([2]) + other + host)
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


def test_old_firmware_is_rejected(dev):
    FakeSerial.proto = 8
    try:
        with pytest.raises(D.DeviceError, match="古すぎ"):
            dev.ping()
    finally:
        FakeSerial.proto = 9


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


def test_ping_skips_unknown_trailing_fields(dev):
    st = dev.ping()
    assert (st.proto_ver, st.usb_mounted, st.usb_mode, st.msc_enabled, st.cdc_dtr, st.disk_kib, st.fw_ver) == \
        (9, True, P.USB_KM_MSC_CDC, True, FakeSerial.cdc_open, 4096, "0.12.0")


def test_parse_ping():
    head = bytes([1, 0, P.USB_NONE, 1]) + struct.pack("<I", 4096)
    st = D.parse_ping(bytes([8]) + head + b"\x00\x06" + b"0.12.0" + bytes(20))
    assert (st.proto_ver, st.usb_mounted, st.leds, st.usb_mode, st.msc_enabled, st.media_owner, st.cdc_dtr, st.fw_ver) == \
        (8, True, 0, P.USB_NONE, False, 1, False, "0.12.0")


def test_set_usb_mode_only_goes_up(dev):
    FakeSerial.usb_mode = P.USB_NONE
    try:
        assert dev.ping().usb_mode == P.USB_NONE
        assert dev.set_usb_mode(P.USB_KM) == P.USB_KM
        assert dev.set_usb_mode(P.USB_KM_MSC_CDC) == P.USB_KM_MSC_CDC
        assert dev.set_usb_mode(P.USB_KM_MSC) == P.USB_KM_MSC_CDC  # 下げる要求は今のまま
    finally:
        FakeSerial.usb_mode = P.USB_KM_MSC_CDC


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
        (P.LINK_BLE, P.LINK_UART, True, True, True, 2, 0)
    assert (b.mtu, b.conn_itvl_ms, b.address) == (517, 15.0, "44:1B:F6:D2:4F:CE")
    assert (b.max_bonds, b.peer, b.bonded) == (3, "14:5A:FC:2B:03:8C", ["A0:B1:C2:D3:E4:F5", "14:5A:FC:2B:03:8C"])
    dev.ble_unpair("a0:b1:c2:d3:e4:f5")
    assert dev.ser.unpair_req == bytes([0xA0, 0xB1, 0xC2, 0xD3, 0xE4, 0xF5])
    dev.ble_unpair()
    assert dev.ser.unpair_req == b""
    with pytest.raises(D.DeviceError) as ei:
        dev.ble_unpair("00:00:00:00:00:00")
    assert ei.value.status == P.ST_NOT_FOUND


def test_ble_commands_refuse_old_firmware(dev):
    """v8 までのファームは BLE_UNPAIR の相手を読まずに全部消す・BLE_PAIR で全部消すので、送る前に断る。"""
    FakeSerial.proto = 8
    dev.ser.unpair_req = dev.ser.pair_req = None
    try:
        with pytest.raises(D.DeviceError, match="古すぎ"):
            dev.ble_unpair("a0:b1:c2:d3:e4:f5")
        with pytest.raises(D.DeviceError, match="古すぎ"):
            dev.ble_pair("14:5a:fc:2b:03:8c")
    finally:
        FakeSerial.proto = 9
    assert dev.ser.unpair_req is None and dev.ser.pair_req is None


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


def test_open_sends_nothing():
    """開いただけでは何も送らない（UART でも旧ファームの速度を探らない）。"""
    for link in ("uart", "ble"):
        t = FakeSerial()
        t.port = "x"
        t.link = link
        with D.Device(transport=t) as d:
            assert d.link == link and d.port_name == "x"
            assert t.nframes == 0
            assert d.ping().proto_ver == FakeSerial.proto


def test_port_selection(monkeypatch):
    assert D.is_ble_port("ble") and D.is_ble_port("ble:44:1B:F6:D2:4F:CE")
    assert not D.is_ble_port("/dev/ttyACM0") and not D.is_ble_port(None)
    monkeypatch.setattr(D.glob, "glob", lambda pat: ["/dev/serial/by-id/usb-1a86_x"])
    assert D.default_port() == "/dev/serial/by-id/usb-1a86_x"  # UART 優先
    monkeypatch.setattr(D.glob, "glob", lambda pat: ["/dev/serial/by-id/usb-1a86_y", "/dev/serial/by-id/usb-1a86_x"])
    for f in (D.default_port, D.find_port):  # 複数あればどれか選ばない（別の ESP32 を操作しないように）
        with pytest.raises(RuntimeError, match="--port"):
            f()
    from remkm import ble
    monkeypatch.setattr(D.glob, "glob", lambda pat: [])
    monkeypatch.setattr(ble, "find_paired", lambda: ["44:1B:F6:D2:4F:CE"])
    assert D.default_port() == "ble:44:1B:F6:D2:4F:CE"
    monkeypatch.setattr(ble, "find_paired", lambda: [])
    with pytest.raises(RuntimeError):
        D.default_port()
