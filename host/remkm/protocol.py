"""remkm シリアルプロトコル v1（docs/protocol.md）のエンコード・デコード。"""

from __future__ import annotations

import struct

# host -> device
KBD = 0x01
MOUSE_REL = 0x02
MOUSE_ABS = 0x03
RELEASE_ALL = 0x04
PING = 0x05
CONSUMER = 0x06
SYSTEM = 0x07
MSC_ENABLE = 0x10
MEDIA = 0x11
FS_LIST = 0x20
FS_READ = 0x21
FS_WRITE = 0x22
FS_DELETE = 0x23
FS_FORMAT = 0x24

# device -> host
RESP = 0x80
EVENT_LED = 0x81
LOG = 0x82
EVENT_USB = 0x83
EVENT_MEDIA = 0x84

STATUS_NAMES = {0: "OK", 1: "ERR", 2: "BAD_REQUEST", 3: "BUSY", 4: "NOT_FOUND", 5: "NO_SPACE", 6: "DISABLED"}

MAX_PAYLOAD = 1024


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def cobs_encode(data: bytes) -> bytes:
    out = bytearray()
    idx = 0
    while True:
        block = bytearray()
        while idx < len(data) and data[idx] != 0 and len(block) < 254:
            block.append(data[idx])
            idx += 1
        if idx < len(data) and data[idx] == 0:
            out.append(len(block) + 1)
            out += block
            idx += 1
            if idx == len(data):
                out.append(1)  # trailing zero
                break
        elif len(block) == 254:
            out.append(255)
            out += block
            if idx == len(data):
                break
        else:
            out.append(len(block) + 1)
            out += block
            break
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    out = bytearray()
    idx = 0
    while idx < len(data):
        code = data[idx]
        if code == 0:
            raise ValueError("zero in COBS data")
        idx += 1
        end = idx + code - 1
        if end > len(data):
            raise ValueError("truncated COBS block")
        out += data[idx:end]
        idx = end
        if code != 255 and idx < len(data):
            out.append(0)
    return bytes(out)


def encode_frame(ftype: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError("payload too large")
    body = bytes([ftype, seq & 0xFF]) + payload
    body += struct.pack("<H", crc16(body))
    # 先頭にも区切りを付け、直前のゴミ（起動ログ等）と分離する
    return b"\x00" + cobs_encode(body) + b"\x00"


def decode_frame(raw: bytes) -> tuple[int, int, bytes] | None:
    """区切り 0x00 を除いたフレームを解析。不正なら None。"""
    try:
        body = cobs_decode(raw)
    except ValueError:
        return None
    if len(body) < 4 or len(body) > MAX_PAYLOAD + 4:
        return None
    (crc,) = struct.unpack("<H", body[-2:])
    if crc16(body[:-2]) != crc:
        return None
    return body[0], body[1], body[2:-2]


class FrameReader:
    """バイト列を流し込み、完成したフレームを取り出す。"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[tuple[int, int, bytes]]:
        frames = []
        self._buf += data
        while True:
            pos = self._buf.find(0)
            if pos < 0:
                if len(self._buf) > 4 * MAX_PAYLOAD:
                    self._buf.clear()
                break
            raw = bytes(self._buf[:pos])
            del self._buf[: pos + 1]
            if raw:
                f = decode_frame(raw)
                if f is not None:
                    frames.append(f)
        return frames
