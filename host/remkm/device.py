"""ESP32-S3 remkm デバイスとのシリアル通信。"""

from __future__ import annotations

import collections
import glob
import queue
import struct
import threading
import time
from dataclasses import dataclass
from typing import NamedTuple

import serial

from . import protocol as P

DEFAULT_BAUD = 4_000_000
LEGACY_BAUDS = (2_000_000,)  # fw 0.4.0 以前
CH343_ID_GLOB = "/dev/serial/by-id/usb-1a86_*"


def find_port() -> str:
    ports = sorted(glob.glob(CH343_ID_GLOB))
    if not ports:
        raise RuntimeError("CH343 のシリアルポートが見つかりません（/dev/serial/by-id/usb-1a86_*）")
    return ports[0]


class DeviceError(Exception):
    pass


class DeviceTimeout(DeviceError):
    pass


WINDOW = 4         # 応答を待たずに送る要求の数（ESP32 の UART 受信バッファ 8 KiB に収まる範囲）
READ_CHUNK = 1023  # FS_READ 1 回の最大長（RESP の payload 1024 - status 1）


@dataclass
class Status:
    proto_ver: int
    usb_mounted: bool
    leds: int
    msc_enabled: bool
    media_owner: int  # 0=local, 1=remote
    disk_kib: int
    fw_ver: str


class FsEntry(NamedTuple):
    name: str
    size: int
    mtime: int | None  # FAT 日時（ローカル時刻を UTC とみなした epoch 秒）。v1 ファームでは None


class Device:
    def __init__(self, port: str | None = None, baud: int | None = None, on_log=None, on_event=None):
        self.port_name = port or find_port()
        ser = serial.Serial()
        ser.port = self.port_name
        ser.baudrate = baud or DEFAULT_BAUD
        ser.timeout = 0.05
        # 自動リセット回路（EN = RTS & !DTR, IO0 = DTR & !RTS）を動かさないため、
        # カーネルが open 時に設定する DTR=1, RTS=1 のまま変更しない。
        # 片方だけ先に下げると一瞬 EN/IO0 が L になりリセットされる。
        ser.dtr = True
        ser.rts = True
        ser.open()
        self.ser = ser
        self._seq = 0
        self._lock = threading.Lock()
        self._resp: dict[int, queue.Queue] = {}
        self._reader = P.FrameReader()
        self.on_log = on_log
        self.on_event = on_event
        self.leds = 0
        self.proto_ver: int | None = None
        self._stop = False
        self._thread = threading.Thread(target=self._rx_loop, daemon=True)
        self._thread.start()
        if baud is None:
            self._probe_baud()

    def _probe_baud(self) -> None:
        """既定の速度で応答がなければ旧ファームの速度を試す（どれもだめなら既定に戻す）。"""
        for b in (DEFAULT_BAUD, *LEGACY_BAUDS):
            self.ser.baudrate = b
            for _ in range(2):
                try:
                    self.request(P.PING, timeout=0.3)
                    return
                except DeviceError:
                    pass
        self.ser.baudrate = DEFAULT_BAUD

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
        status = data[0] if data else 1
        if status != 0:
            raise DeviceError(f"status={P.STATUS_NAMES.get(status, status)} (type=0x{ftype:02x})")
        return data[1:]

    def request(self, ftype: int, payload: bytes = b"", timeout: float = 2.0) -> bytes:
        seq, q = self._submit(ftype, payload)
        return self._wait(ftype, seq, q, timeout)

    def pipeline(self, ftype: int, payloads, done=None, window: int = WINDOW,
                 timeout: float = 2.0, retries: int = 3) -> list[bytes]:
        """応答を待たずに最大 window 個の要求を流し、応答を順に返す（冪等な要求専用）。

        応答が来なかった要求は再送する（フレームが壊れて捨てられた場合）。
        done(data) が True を返したらそれ以上は送らない（先読みした分の応答は捨てる）。
        """
        it = iter(payloads)
        pending: collections.deque = collections.deque()  # [payload, seq, queue, tries]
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
                pending.append([p, *self._submit(ftype, p), 0])

        try:
            fill()
            while pending:
                ent = pending[0]
                try:
                    d = self._wait(ftype, ent[1], ent[2], timeout)
                except DeviceTimeout:
                    if ent[3] >= retries:
                        raise
                    ent[1], ent[2] = self._submit(ftype, ent[0])
                    ent[3] += 1
                    continue
                pending.popleft()
                out.append(d)
                if done is not None and done(d):
                    break
                fill()
        finally:
            for ent in pending:
                self._resp.pop(ent[1], None)
        return out

    def _rx_loop(self) -> None:
        while not self._stop:
            try:
                # 1 バイト届くまで待ち、あとは届いている分だけ読む（read(4096) だと毎回 timeout まで待つ）
                chunk = self.ser.read(1)
                if chunk and self.ser.in_waiting:
                    chunk += self.ser.read(self.ser.in_waiting)
            except (serial.SerialException, OSError):
                break
            if not chunk:
                continue
            for ftype, seq, payload in self._reader.feed(chunk):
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

    def release_all(self) -> None:
        self.request(P.RELEASE_ALL)

    # --- control ---------------------------------------------------------
    def ping(self) -> Status:
        d = self.request(P.PING)
        ver, mounted, leds, msc, owner = d[:5]
        self.proto_ver = ver
        (kib,) = struct.unpack("<I", d[5:9])
        return Status(ver, bool(mounted), leds, bool(msc), owner, kib, d[9:].decode(errors="replace"))

    def msc_enable(self, enable: bool) -> None:
        self.request(P.MSC_ENABLE, bytes([1 if enable else 0]))

    def media(self, remote: bool) -> None:
        self.request(P.MEDIA, bytes([1 if remote else 0]))

    # --- files (media owner = local のときのみ) -------------------------
    def fs_list(self) -> list[FsEntry]:
        if self.proto_ver is None:
            self.ping()
        if self.proto_ver < 2:  # 旧形式: size, name_len, name（1 KiB で切り詰められる）
            d = self.request(P.FS_LIST)
            out, i = [], 0
            while i < len(d):
                size, nlen = struct.unpack("<IB", d[i:i + 5])
                out.append(FsEntry(d[i + 5:i + 5 + nlen].decode(errors="replace"), size, None))
                i += 5 + nlen
            return out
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
        """FAT の更新日時を設定する（v2 以降。mtime は FsEntry.mtime と同じ表現）。"""
        self.request(P.FS_UTIME, struct.pack("<I", mtime) + name.encode())

    def fs_read(self, name: str) -> bytes:
        nb = name.encode()

        def reqs():
            off = 0
            while True:  # サイズは不明なので先読みし、短い応答で止める
                yield struct.pack("<IH", off, READ_CHUNK) + nb
                off += READ_CHUNK

        return b"".join(self.pipeline(P.FS_READ, reqs(), done=lambda d: len(d) < READ_CHUNK))

    def fs_write(self, name: str, data: bytes) -> None:
        hdr = name.encode() + b"\x00"
        step = P.MAX_PAYLOAD - 4 - len(hdr)
        reqs = [struct.pack("<I", off) + hdr + data[off:off + step] for off in range(0, max(len(data), 1), step)]
        # offset 0 はファイルを作り直す（切り詰める）ので、先に単独で済ませる
        self.pipeline(P.FS_WRITE, reqs[:1])
        self.pipeline(P.FS_WRITE, reqs[1:])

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
