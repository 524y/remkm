"""remkm シリアルプロトコル v9（docs/protocol.md）のエンコード・デコード。"""

from __future__ import annotations

import struct

PROTO_VERSION = 9  # firmware/main/proto.h の PROTO_VERSION と同じ

# host -> device
KBD = 0x01
MOUSE_REL = 0x02
MOUSE_ABS = 0x03
RELEASE_ALL = 0x04
PING = 0x05
CONSUMER = 0x06
SYSTEM = 0x07
FOCUS = 0x08
MSC_ENABLE = 0x10
MEDIA = 0x11
FS_LIST = 0x20
FS_READ = 0x21
FS_WRITE = 0x22
FS_DELETE = 0x23
FS_FORMAT = 0x24
FS_UTIME = 0x25
FS_WRITE_Z = 0x26
FS_READ_Z = 0x27
BLE_PAIR = 0x30
BLE_UNPAIR = 0x31
BLE_STATUS = 0x32
CDC_WRITE = 0x40

# device -> host
RESP = 0x80
EVENT_LED = 0x81
LOG = 0x82
EVENT_USB = 0x83
EVENT_MEDIA = 0x84
EVENT_CDC = 0x85
EVENT_CDC_STATE = 0x86

FOCUS_LOCAL, FOCUS_REMOTE, FOCUS_NONE = 0, 1, 2
LINK_UART, LINK_BLE = 0, 1
LINK_NAMES = {LINK_UART: "uart", LINK_BLE: "ble"}

STATUS_NAMES = {0: "OK", 1: "ERR", 2: "BAD_REQUEST", 3: "BUSY", 4: "NOT_FOUND", 5: "NO_SPACE", 6: "DISABLED", 7: "DENIED",
                8: "NOT_OPEN"}
ST_BUSY = 3
ST_NOT_FOUND = 4
ST_NO_SPACE = 5
ST_NOT_OPEN = 8

# USB 構成（MSC_ENABLE の値）。上げる方向（off → on → cdc）にだけ変わる。USB_NONE は PING の usb_mode だけ（USB をまだ始めていない）
USB_KM, USB_KM_MSC, USB_KM_MSC_CDC = 0, 1, 2
USB_NONE = 0xFF
USB_MODE_NAMES = {USB_KM: "off", USB_KM_MSC: "on", USB_KM_MSC_CDC: "cdc", USB_NONE: "none"}
USB_MODES = {"off": USB_KM, "on": USB_KM_MSC, "cdc": USB_KM_MSC_CDC}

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
    block = bytearray()
    for b in data:
        if b == 0:
            out.append(len(block) + 1)
            out += block
            block.clear()
        else:
            block.append(b)
            if len(block) == 254:  # 0xFF ブロックは後ろに 0 を補わない
                out.append(255)
                out += block
                block.clear()
    out.append(len(block) + 1)
    out += block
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
