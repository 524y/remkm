"""ESP32-S3 remkm デバイスとの通信（UART / BLE）。"""

from __future__ import annotations

import collections
import glob
import queue
import struct
import threading
import sys
import time
import traceback
import zlib
from dataclasses import dataclass, field
from typing import NamedTuple

import serial

from . import protocol as P

DEFAULT_BAUD = 4_000_000
MIN_PROTO = 9  # 扱うファームの下限（fw 0.13.0、BLE のボンドが複数台）。それより古いものは書き込み直してもらう
CH343_ID_GLOB = "/dev/serial/by-id/usb-1a86_*"


def _only_port(ports: list[str]) -> str:
    """CH343 が 1 つならそれ。複数なら、どれか分からないので選ばない（取り違えて別の ESP32 を操作しないように）。"""
    if len(ports) > 1:
        raise RuntimeError("ESP32 の COM ポートが複数つながっています。--port で指定してください: " + " ".join(ports))
    return ports[0]


def find_port() -> str:
    ports = sorted(glob.glob(CH343_ID_GLOB))
    if not ports:
        raise RuntimeError("CH343 のシリアルポートが見つかりません（/dev/serial/by-id/usb-1a86_*）")
    return _only_port(ports)


def is_ble_port(port: str | None) -> bool:
    return bool(port) and (port == "ble" or port.startswith("ble:"))


def default_port() -> str:
    """UART（CH343）があればそれを、なければペアリング済みの BLE を使う（UART 優先）。"""
    ports = sorted(glob.glob(CH343_ID_GLOB))
    if ports:
        return _only_port(ports)
    from . import ble
    paired = ble.find_paired()
    if paired:
        return f"ble:{paired[0]}"
    raise RuntimeError("CH343 のシリアルポートも、ペアリング済みの BLE の remkm も見つかりません")


def open_ble(port: str):
    from . import ble
    addr = port[4:] if port.startswith("ble:") else ""
    if not addr:
        paired = ble.find_paired()
        if not paired:
            raise RuntimeError("ペアリング済みの remkm がありません（remkm.cli pair を有線で実行）")
        addr = paired[0]
    return ble.BleTransport(addr)


class DeviceError(Exception):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status  # 応答の status（P.ST_*）。応答がなかった等は None


class DeviceTimeout(DeviceError):
    pass


class DeviceClosed(DeviceError):
    """受信が止まった（シリアルが外れた・BLE が切れた）あとの要求。"""


WINDOW = 4         # 応答を待たずに送る要求の数（ESP32 の UART 受信バッファ 8 KiB に収まる範囲）
READ_CHUNK = 1023  # FS_READ 1 回の最大長（RESP の payload 1024 - status 1）
ZBLOCK_MAX = 8192  # FS_*_Z 1 回の伸長後の最大長（ファームの ZFS_BLOCK_MAX）
Z_RESP_MAX = READ_CHUNK - 3  # FS_READ_Z 応答の data（flags, n の後）
Z_MIN_FILE = 2048  # これより小さいファイルは圧縮しない
CDC_CHUNK = P.MAX_PAYLOAD  # CDC_WRITE 1 回の最大長


@dataclass
class Status:
    proto_ver: int
    usb_mounted: bool
    leds: int
    usb_mode: int     # P.USB_KM / USB_KM_MSC / USB_KM_MSC_CDC、USB をまだ始めていなければ P.USB_NONE
    media_owner: int  # 0=local, 1=remote
    disk_kib: int
    cdc_dtr: bool     # リモートで CDC のポートが開かれている
    fw_ver: str
    # 項目を足すときは既定値付きでここに足し、parse_ping で fw_ver の後ろから読む

    @property
    def msc_enabled(self) -> bool:
        return self.usb_mode in (P.USB_KM_MSC, P.USB_KM_MSC_CDC)


def parse_ping(d: bytes) -> Status:
    """PING 応答の data を読む（docs/protocol.md の PING 応答。v7 以降の形）。
    項目は fw_ver の後ろに足していく。知らない後続の項目は読み飛ばす。"""
    ver, mounted, leds, mode, owner = d[:5]
    (kib,) = struct.unpack("<I", d[5:9])
    dtr, n = bool(d[9]), d[10]
    fw = d[11:11 + n]
    # 後ろに足した項目はここで d[11 + n:] から読む（短ければ既定値のまま）
    return Status(ver, bool(mounted), leds, mode, owner, kib, dtr, fw.decode(errors="replace"))


def _addr_str(b: bytes) -> str:
    """表記順の 6 バイト → AA:BB:CC:DD:EE:FF"""
    return ":".join(f"{x:02X}" for x in b)


class FsEntry(NamedTuple):
    name: str
    size: int
    mtime: int  # FAT 日時（ローカル時刻を UTC とみなした epoch 秒）


@dataclass
class BleStatus:
    req_link: int      # この要求が届いた経路（P.LINK_UART / P.LINK_BLE）
    active_link: int   # 入力を受け付けている経路
    uart_active: bool  # UART が直近に使われている（BLE からの操作は BUSY）
    connected: bool
    secure: bool
    bonds: int
    pair_left: int     # ペアリング受付の残り秒数
    mtu: int
    conn_itvl_ms: float
    address: str       # ESP32 の BLE アドレス
    max_bonds: int = 0           # ボンドできる手元 PC の数（v9）
    peer: str | None = None      # 接続中の手元 PC の識別アドレス
    bonded: list[str] = field(default_factory=list)  # ボンド済みの手元 PC の識別アドレス


class Device:
    """port: シリアルポート、"ble"（ペアリング済みの機器）、"ble:AA:BB:CC:DD:EE:FF"。
    省略時は UART（CH343）があれば UART、なければペアリング済みの BLE。
    transport を渡すとそれを使う（テスト用。Serial の read / write / in_waiting / close を持つもの）。"""

    def __init__(self, port: str | None = None, baud: int | None = None, on_log=None, on_event=None,
                 transport=None, on_disconnect=None):
        if transport is not None:
            ser = transport
            self.link = getattr(transport, "link", "uart")
        else:
            port = port or default_port()
            if is_ble_port(port):
                ser = open_ble(port)
                self.link = "ble"
            else:
                ser = serial.Serial()
                ser.port = port
                ser.baudrate = baud or DEFAULT_BAUD
                ser.timeout = 0.05
                # 自動リセット回路（EN = RTS & !DTR, IO0 = DTR & !RTS）を動かさないため、
                # カーネルが open 時に設定する DTR=1, RTS=1 のまま変更しない。
                # 片方だけ先に下げると一瞬 EN/IO0 が L になりリセットされる。
                ser.dtr = True
                ser.rts = True
                ser.open()
                self.link = "uart"
        self.port_name = ser.port
        self.ser = ser
        self._seq = 0
        self._lock = threading.Lock()
        self._resp: dict[int, queue.Queue] = {}
        self._reader = P.FrameReader()
        self.on_log = on_log
        self.on_event = on_event
        self.on_disconnect = on_disconnect  # on_disconnect(理由) を受信スレッドから呼ぶ（close() では呼ばない）
        self.closed: str | None = None      # 受信が止まった理由（止まっていなければ None）
        self.leds = 0
        self.cdc_dtr = False  # PING と EVENT_CDC_STATE で更新
        self.proto_ver: int | None = None
        self._stop = False
        self._thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._thread.start()

    # --- low level -------------------------------------------------------
    def close(self) -> None:
        self._stop = True
        self._thread.join(timeout=1)
        self.ser.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _next_seq(self) -> int:
        with self._lock:
            self._seq = (self._seq + 1) & 0xFF
            return self._seq

    def send(self, ftype: int, payload: bytes = b"") -> int:
        seq = self._next_seq()
        frame = P.encode_frame(ftype, seq, payload)
        with self._lock:
            self.ser.write(frame)
        return seq

    def _submit(self, ftype: int, payload: bytes) -> tuple[int, queue.Queue]:
        if self.closed:
            raise DeviceClosed(f"デバイスとの通信が切れています: {self.closed}")
        seq = self._next_seq()
        q: queue.Queue = queue.Queue()
        self._resp[seq] = q
        try:
            with self._lock:
                self.ser.write(P.encode_frame(ftype, seq, payload))
        except BaseException:
            self._resp.pop(seq, None)
            raise
        return seq, q

    def _wait(self, ftype: int, seq: int, q: queue.Queue, timeout: float) -> bytes:
        try:
            data = q.get(timeout=timeout)
        except queue.Empty:
            raise DeviceTimeout(f"応答タイムアウト (type=0x{ftype:02x})") from None
        finally:
            self._resp.pop(seq, None)
        if data is None:  # 受信が止まった（_rx_loop が応答待ちを起こした）
            raise DeviceClosed(f"デバイスとの通信が切れました: {self.closed} (type=0x{ftype:02x})")
        status = data[0] if data else 1
        if status != 0:
            raise DeviceError(f"status={P.STATUS_NAMES.get(status, status)} (type=0x{ftype:02x})", status)
        return data[1:]

    def request(self, ftype: int, payload: bytes = b"", timeout: float = 2.0) -> bytes:
        seq, q = self._submit(ftype, payload)
        return self._wait(ftype, seq, q, timeout)

    def pipeline(self, ftype: int | None, payloads, done=None, each=None, window: int = WINDOW,
                 timeout: float = 2.0, retries: int = 3) -> list[bytes]:
        """応答を待たずに最大 window 個の要求を流し、応答を順に返す（冪等な要求専用）。

        ftype が None なら payloads の要素は (ftype, payload)。
        応答が来なかった要求は再送する（フレームが壊れて捨てられた場合）。
        each(i, data) は i 番目の応答が届くたびに呼ぶ（payloads の生成を応答に合わせて変えられる）。
        done(data) が True を返したらそれ以上は送らない（先読みした分の応答は捨てる）。
        """
        it = iter(payloads)
        pending: collections.deque = collections.deque()  # [(ftype, payload), seq, queue, tries]
        out: list[bytes] = []
        more = True

        def fill() -> None:
            nonlocal more
            while more and len(pending) < window:
                try:
                    p = next(it)
                except StopIteration:
                    more = False
                    break
                fp = p if ftype is None else (ftype, p)
                pending.append([fp, *self._submit(*fp), 0])

        try:
            fill()
            while pending:
                ent = pending[0]
                try:
                    d = self._wait(ent[0][0], ent[1], ent[2], timeout)
                except DeviceTimeout:
                    if ent[3] >= retries:
                        raise
                    ent[1], ent[2] = self._submit(*ent[0])
                    ent[3] += 1
                    continue
                pending.popleft()
                if each is not None:
                    each(len(out), d)
                out.append(d)
                if done is not None and done(d):
                    break
                fill()
        finally:
            for ent in pending:
                self._resp.pop(ent[1], None)
        return out

    def _rx_loop(self) -> None:
        why = None
        while not self._stop:
            try:
                # 1 バイト届くまで待ち、あとは届いている分だけ読む（read(4096) だと毎回 timeout まで待つ）
                chunk = self.ser.read(1)
                if chunk and self.ser.in_waiting:
                    chunk += self.ser.read(self.ser.in_waiting)
            except (serial.SerialException, OSError) as ex:
                why = str(ex) or type(ex).__name__
                break
            if not chunk:
                continue
            for ftype, seq, payload in self._reader.feed(chunk):
                try:
                    self._dispatch(ftype, seq, payload)
                except Exception:  # noqa: BLE001  コールバックの例外で受信を止めない
                    print(f"remkm: イベント 0x{ftype:02x} の処理で例外", file=sys.stderr)
                    traceback.print_exc()
        if self._stop:
            return
        self.closed = why or "受信が止まった"
        for q in list(self._resp.values()):  # 応答待ちをタイムアウトまで待たせない
            q.put(None)
        if self.on_disconnect:
            try:
                self.on_disconnect(self.closed)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _dispatch(self, ftype: int, seq: int, payload: bytes) -> None:
        if ftype == P.RESP:
            q = self._resp.get(seq)
            if q:
                q.put(payload)
        elif ftype == P.LOG:
            if self.on_log:
                self.on_log(payload.decode(errors="replace"))
        else:
            if ftype == P.EVENT_LED and payload:
                self.leds = payload[0]
            elif ftype == P.EVENT_CDC_STATE and payload:
                self.cdc_dtr = bool(payload[0])
            if self.on_event:
                self.on_event(ftype, payload)

    # --- input -----------------------------------------------------------
    def kbd(self, mods: int, keys: list[int]) -> None:
        k = (list(keys) + [0] * 6)[:6]
        self.send(P.KBD, bytes([mods & 0xFF, *k]))

    def mouse_rel(self, buttons: int = 0, dx: int = 0, dy: int = 0, wheel: int = 0, pan: int = 0) -> None:
        clamp = lambda v, lo, hi: max(lo, min(hi, v))
        self.send(P.MOUSE_REL, struct.pack("<Bhhbb", buttons, clamp(dx, -32767, 32767),
                                           clamp(dy, -32767, 32767), clamp(wheel, -127, 127), clamp(pan, -127, 127)))

    def mouse_abs(self, buttons: int, x: int, y: int, wheel: int = 0, pan: int = 0) -> None:
        self.send(P.MOUSE_ABS, struct.pack("<BHHbb", buttons, max(0, min(32767, x)), max(0, min(32767, y)), wheel, pan))

    def consumer(self, usages: list[int]) -> None:
        u = (list(usages) + [0, 0])[:2]
        self.send(P.CONSUMER, struct.pack("<HH", *u))

    def system(self, usages: list[int]) -> None:
        u = (list(usages) + [0, 0])[:2]
        self.send(P.SYSTEM, bytes(u))

    def focus(self, target: int) -> None:
        """基板 LED の表示用に操作先を知らせる（P.FOCUS_LOCAL / FOCUS_REMOTE / FOCUS_NONE）。"""
        self.send(P.FOCUS, bytes([target]))

    def release_all(self) -> None:
        self.request(P.RELEASE_ALL)

    # --- control ---------------------------------------------------------
    def ping(self) -> Status:
        st = parse_ping(self.request(P.PING))
        if st.proto_ver < MIN_PROTO:
            raise DeviceError(f"ESP32 のファームが古すぎます（fw {st.fw_ver}、プロトコル v{st.proto_ver}。"
                              f"v{MIN_PROTO} 以降が必要）。firmware/ を書き込み直してください")
        self.proto_ver = st.proto_ver
        self.cdc_dtr = st.cdc_dtr
        return st

    def set_usb_mode(self, mode: int) -> int:
        """USB を始める・構成を上げる（P.USB_KM / USB_KM_MSC / USB_KM_MSC_CDC）。実際の構成を返す。
        構成は上げる方向にだけ変わり、今より低い mode を渡しても今のまま（下げるには ESP32 を再起動する）。
        上げるときはリモートで USB が一度抜けて付き直す（応答はその後。1 秒ほどかかる）。"""
        return self.request(P.MSC_ENABLE, bytes([mode]), timeout=10.0)[0]

    # --- CDC（v6 以降、USB 構成が CDC 付きのとき） ------------------------
    def cdc_write(self, data: bytes, timeout: float = 5.0) -> None:
        """リモートの CDC へ送る。ESP32 の送信バッファが一杯（BUSY）なら空くまで待って送り直す。
        リモートでポートが開かれていなければ DeviceError（status=P.ST_NOT_OPEN）。
        順序を保つため 1 フレームずつ応答を待って送る。"""
        for off in range(0, len(data), CDC_CHUNK):
            chunk = data[off:off + CDC_CHUNK]
            end = time.monotonic() + timeout
            while True:
                try:
                    self.request(P.CDC_WRITE, chunk)
                    break
                except DeviceError as ex:
                    if ex.status != P.ST_BUSY or time.monotonic() > end:
                        raise
                    time.sleep(0.005)

    def media(self, remote: bool) -> None:
        self.request(P.MEDIA, bytes([1 if remote else 0]))

    # --- BLE（v5 以降） --------------------------------------------------
    def ble_pair(self, host_addr: str | None = None) -> tuple[int, int]:
        """ESP32 にペアリングを受け付けさせる（UART からのみ）。(パスキー, 受付秒数) を返す。
        ボンドを 1 台足す（ほかのボンドは消さない）。host_addr を渡すと、それ以外の相手とのペアリングは ESP32 が取り消し、
        host_addr がボンド済みならそのボンドを消してから受け付ける。ボンドが上限なら DeviceError（status ST_NO_SPACE）。"""
        from .ble import addr_bytes
        self.ping()  # v8 までのファームはすべてのボンドを消してしまうので、版を確かめてから（古ければ DeviceError）
        d = self.request(P.BLE_PAIR, addr_bytes(host_addr) if host_addr else b"")
        passkey, window = struct.unpack("<IB", d[:5])
        return passkey, window

    def ble_unpair(self, host_addr: str | None = None) -> None:
        """ESP32 から host_addr のボンドを消す（その PC とつながっていれば切断。UART からのみ）。
        ボンドがなければ DeviceError（status ST_NOT_FOUND）。host_addr を省くとすべてのボンドを消す。"""
        from .ble import addr_bytes
        self.ping()  # v8 までのファームは host_addr を読まずにすべてのボンドを消すので、版を確かめてから
        self.request(P.BLE_UNPAIR, addr_bytes(host_addr) if host_addr else b"")

    def ble_status(self) -> BleStatus:
        d = self.request(P.BLE_STATUS)
        req, active, uart_active, conn, secure, bonds, left = d[:7]
        mtu, itvl = struct.unpack("<HH", d[7:11])
        b = BleStatus(req, active, bool(uart_active), bool(conn), bool(secure), bonds, left, mtu,
                      itvl * 1.25, _addr_str(d[12:18]))
        if len(d) >= 26:  # v9: max_bonds:u8  peer:u8[6]  n:u8  bonded:u8[6]*n
            b.max_bonds = d[18]
            b.peer = _addr_str(d[19:25]) if any(d[19:25]) else None
            b.bonded = [_addr_str(d[26 + 6 * i:32 + 6 * i]) for i in range(d[25]) if len(d) >= 32 + 6 * i]
        return b

    # --- files (media owner = local のときのみ) -------------------------
    def fs_list(self) -> list[FsEntry]:
        out: list[FsEntry] = []
        while True:
            d = self.request(P.FS_LIST, struct.pack("<H", len(out)))
            more, i, n0 = d[0], 1, len(out)
            while i < len(d):
                size, mtime, nlen = struct.unpack("<IIB", d[i:i + 9])
                out.append(FsEntry(d[i + 9:i + 9 + nlen].decode(errors="replace"), size, mtime))
                i += 9 + nlen
            if not more:
                return out
            if len(out) == n0:
                raise DeviceError("FS_LIST が進まない")

    def fs_utime(self, name: str, mtime: int) -> None:
        """FAT の更新日時を設定する（mtime は FsEntry.mtime と同じ表現）。"""
        self.request(P.FS_UTIME, struct.pack("<I", mtime) + name.encode())

    def _read_range(self, nb: bytes, buf: bytearray, start: int, end: int) -> None:
        offs = range(start, end, READ_CHUNK)
        for off, d in zip(offs, self.pipeline(P.FS_READ, [struct.pack("<IH", o, min(READ_CHUNK, end - o)) + nb
                                                           for o in offs])):
            if len(d) != min(READ_CHUNK, end - off):
                raise DeviceError("FS_READ: ファイルの長さが変わった")
            buf[off:off + len(d)] = d

    def fs_read(self, name: str, size: int | None = None) -> bytes:
        """size（fs_list の値）が分かっていれば、必要な範囲だけ要求し、v3 以降は圧縮して転送する。"""
        nb = name.encode()
        if size is None:
            def reqs():
                off = 0
                while True:  # サイズは不明なので先読みし、短い応答で止める
                    yield struct.pack("<IH", off, READ_CHUNK) + nb
                    off += READ_CHUNK

            return b"".join(self.pipeline(P.FS_READ, reqs(), done=lambda d: len(d) < READ_CHUNK))

        buf = bytearray(size)
        if size < Z_MIN_FILE:
            self._read_range(nb, buf, 0, size)
            return bytes(buf)

        # 圧縮: ESP32 の ROM の deflate は遅い（約 1.3 µs/バイト）ので、得をするのは 4 倍以上縮むデータ
        # （ログ等）だけ。最初の 4 ブロック分が 1 応答に収まればそのファイルは圧縮で読み、
        # 収まらなければ残りは通常の FS_READ にする。圧縮中は圧縮率に合わせてブロック長を変える
        state = {"block": 4 * Z_RESP_MAX}  # 0 なら通常の FS_READ
        issued: list[tuple[int, int, int]] = []  # (ftype, off, n)
        gaps: list[tuple[int, int]] = []

        def reqs():
            off = 0
            while off < size:
                if state["block"]:
                    n = min(state["block"], size - off)
                    issued.append((P.FS_READ_Z, off, n))
                    yield P.FS_READ_Z, struct.pack("<IH", off, n) + nb
                else:
                    n = min(READ_CHUNK, size - off)
                    issued.append((P.FS_READ, off, n))
                    yield P.FS_READ, struct.pack("<IH", off, n) + nb
                off += n

        def each(i: int, d: bytes) -> None:
            ftype, off, n = issued[i]
            if ftype == P.FS_READ:
                got = d
            else:
                flags, k = d[0], struct.unpack_from("<H", d, 1)[0]
                if flags & 1:
                    got = zlib.decompress(d[3:], -15)
                    if len(got) != k:
                        raise DeviceError("FS_READ_Z: 伸長後の長さが違う")
                    ratio = k / max(1, len(d) - 3)
                    if state["block"]:
                        state["block"] = max(Z_RESP_MAX, min(ZBLOCK_MAX, int(Z_RESP_MAX * ratio * 0.85)))
                else:  # 収まらなかった: 入るだけ生で返ってくる
                    got = d[3:3 + k]
                    state["block"] = 0
            buf[off:off + len(got)] = got
            if len(got) < n:
                gaps.append((off + len(got), off + n))

        self.pipeline(None, reqs(), each=each)
        for start, end in gaps:
            self._read_range(nb, buf, start, end)
        return bytes(buf)

    def _write_reqs(self, name: str, data: bytes) -> list[tuple[int, bytes]]:
        hdr = name.encode() + b"\x00"
        step = P.MAX_PAYLOAD - 4 - len(hdr)
        if len(data) < Z_MIN_FILE:
            return [(P.FS_WRITE, struct.pack("<I", off) + hdr + data[off:off + step])
                    for off in range(0, max(len(data), 1), step)]
        zmax = P.MAX_PAYLOAD - 6 - len(hdr)
        reqs, off = [], 0
        while off < len(data):
            n = min(ZBLOCK_MAX, len(data) - off)
            z = None
            for _ in range(4):  # 収まる長さまで縮める
                if n < 2 * step:
                    break
                c = zlib.compressobj(6, zlib.DEFLATED, -15)
                z = c.compress(data[off:off + n]) + c.flush()
                if len(z) <= zmax:
                    break
                n = int(n * zmax / len(z) * 0.95)
                z = None
            if z is not None:
                reqs.append((P.FS_WRITE_Z, struct.pack("<IH", off, n) + hdr + z))
            else:  # 縮まない
                n = min(step, len(data) - off)
                reqs.append((P.FS_WRITE, struct.pack("<I", off) + hdr + data[off:off + n]))
            off += n
        return reqs

    def fs_write(self, name: str, data: bytes) -> None:
        reqs = self._write_reqs(name, data)
        # offset 0 はファイルを作り直す（切り詰める）ので、先に単独で済ませる
        self.pipeline(None, reqs[:1])
        self.pipeline(None, reqs[1:])

    def fs_delete(self, name: str) -> None:
        self.request(P.FS_DELETE, name.encode())

    def fs_format(self) -> None:
        self.request(P.FS_FORMAT, timeout=10)


def wait_ready(dev: Device, timeout: float = 5.0) -> Status:
    end = time.time() + timeout
    while True:
        try:
            return dev.ping()
        except DeviceError:
            if time.time() > end:
                raise


def reset_device(port: str | None = None) -> None:
    """EN を一瞬 L にして ESP32 をリセットする（RTS=1 のまま DTR を 0 にする）。"""
    ser = serial.Serial()
    ser.port = port or find_port()
    ser.dtr = True
    ser.rts = True
    ser.open()
    ser.dtr = False
    time.sleep(0.1)
    ser.dtr = True
    ser.close()
