"""リモートのスクリプトとの CDC 上のメッセージ（I/O なしの純粋ロジック）。仕様は docs/script-protocol.md。

1 行 1 メッセージ（LF 区切り、ASCII）。本体（バイト列）の付くメッセージは、本体を Base64 で PART の行に分けて送り、
最後の END の行でメッセージの名前と引数を送る:

  PART <id> <b64>                         本体の一部（CHUNK バイトずつ）
  END <id> <sum> <CMD> [<args>]           本体の終わりとメッセージ。sum は本体の SHA-256 の先頭 16 桁（小文字の 16 進）

本体のないメッセージは `<CMD> [<args>]` の 1 行。送る側は、本体の分割の合間に本体のないメッセージを先に送る
（大きな本体を送っている間も EJECT や PING が待たされない）。本体付きのメッセージどうしは順に送る。

Reader は受信側（バイト列 → Message の列）、Outbox は送信側（次に書くバイト列を決める）。
クリップボード（clip.py）や取り出しはこの上の機能で、メッセージの名前と本体だけを扱う。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from collections import deque
from dataclasses import dataclass

PROTO_VER = 2
CHUNK = 6 * 1024          # PART 1 行の本体（Base64 にする前）。BLE（約 22 KiB/s）で 1 行 0.4 秒弱
MAX_LINE = 64 * 1024      # これより長い行は捨てる
MAX_BODY = 4 << 20        # 1 つの本体の上限
MAX_PENDING = 4           # 組み立て途中の本体の数の上限（超えたら古いものから捨てる）
RESERVED = ("HELLO", "PING", "PONG", "PART", "END")  # この層が使う名前（機能は使わない）


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def encode(cmd: str, args: str = "") -> bytes:
    """本体のないメッセージの行。"""
    line = f"{cmd} {args}" if args else cmd
    return line.encode("ascii") + b"\n"


def encode_body(mid: int, cmd: str, args: str, body: bytes) -> list[bytes]:
    """本体付きのメッセージの行（PART…、END）。"""
    lines = [b"PART %d " % mid + base64.b64encode(body[off:off + CHUNK]) + b"\n"
             for off in range(0, len(body), CHUNK)]
    end = f"END {mid} {checksum(body)} {cmd}" + (f" {args}" if args else "")
    return lines + [end.encode("ascii") + b"\n"]


@dataclass(frozen=True)
class Message:
    cmd: str
    args: str = ""
    body: bytes | None = None  # 本体付きのメッセージなら本体（空もありうる）
    error: str | None = None   # 本体が壊れていた（検査値が合わない等）。body は None


class Reader:
    """CDC のバイト列 → Message の列。長すぎる行・ASCII でない行は捨てる（dropped に数える）。"""

    def __init__(self, max_line: int = MAX_LINE, max_body: int = MAX_BODY):
        self.max_line = max_line
        self.max_body = max_body
        self.buf = bytearray()
        self.skipping = False  # 長すぎる行の残りを捨てている
        self.parts: dict[str, list[bytes]] = {}  # id → 組み立て途中の本体（挿入順＝古い順）
        self.sizes: dict[str, int] = {}
        self.dropped = 0

    def reset(self) -> None:
        self.buf.clear()
        self.skipping = False
        self.parts.clear()
        self.sizes.clear()

    @property
    def receiving(self) -> bool:
        """行の途中か、本体の組み立て途中。"""
        return bool(self.buf) or self.skipping or bool(self.parts)

    def feed(self, data: bytes) -> list[Message]:
        out = []
        for line in self._lines(data):
            m = self._line(line)
            if m is not None:
                out.append(m)
        return out

    def _lines(self, data: bytes) -> list[str]:
        lines = []
        while data:
            i = data.find(b"\n")
            part, data = (data, b"") if i < 0 else (data[:i], data[i + 1:])
            if not self.skipping:
                self.buf += part
                if len(self.buf) > self.max_line:
                    self.buf.clear()
                    self.skipping = True
                    self.dropped += 1
            if i < 0:
                break
            if self.skipping:
                self.skipping = False
                continue
            line, self.buf = bytes(self.buf).rstrip(b"\r"), bytearray()
            try:
                s = line.decode("ascii")
            except UnicodeDecodeError:
                self.dropped += 1
                continue
            if s:
                lines.append(s)
        return lines

    def _line(self, s: str) -> Message | None:
        cmd, _, rest = s.partition(" ")
        if cmd == "PART":
            mid, _, b64 = rest.partition(" ")
            if not mid:
                self.dropped += 1
                return None
            if mid not in self.parts:
                while len(self.parts) >= MAX_PENDING:
                    self._discard(next(iter(self.parts)))
                    self.dropped += 1
                self.parts[mid] = []
                self.sizes[mid] = 0
            if self.parts[mid] is None:  # すでに壊れている（END で error にする）
                return None
            try:
                chunk = base64.b64decode(b64, validate=True)
            except binascii.Error:
                self.parts[mid] = None
                self.dropped += 1
                return None
            self.sizes[mid] += len(chunk)
            if self.sizes[mid] > self.max_body:
                self.parts[mid] = None
                return None
            self.parts[mid].append(chunk)
            return None
        if cmd == "END":
            fields = rest.split(" ", 3)
            if len(fields) < 3:
                self.dropped += 1
                return None
            mid, want, name = fields[:3]
            args = fields[3] if len(fields) > 3 else ""
            had = mid in self.parts
            chunks = self.parts.pop(mid, [])
            size = self.sizes.pop(mid, 0)
            if had and chunks is None:
                why = "大きすぎます" if size > self.max_body else "途中が壊れています"
                return Message(name, args, error=why)
            body = b"".join(chunks)
            if checksum(body) != want.lower():
                return Message(name, args, error="検査値が合いません（途中で化けた）")
            return Message(name, args, body)
        return Message(cmd, rest)

    def _discard(self, mid: str) -> None:
        self.parts.pop(mid, None)
        self.sizes.pop(mid, None)


@dataclass
class _Bulk:
    lines: deque
    tag: object


class Outbox:
    """送るメッセージの順番を決める（I/O なし）。

    本体のないメッセージは来た順に、本体付きより先に送る。本体付きのメッセージは 1 つずつ順に、PART 1 行ずつ送る。
    next() が返すのは (書くバイト列, 書き終えたら完了するもの tag のリスト)。
    """

    def __init__(self):
        self.small: deque = deque()   # (bytes, tag)
        self.bulk: deque = deque()    # _Bulk
        self.next_id = 1

    def put(self, cmd: str, args: str = "", body: bytes | None = None, tag: object = None) -> None:
        if body is None:
            self.small.append((encode(cmd, args), tag))
            return
        mid, self.next_id = self.next_id, self.next_id + 1
        self.bulk.append(_Bulk(deque(encode_body(mid, cmd, args, body)), tag))

    def __bool__(self) -> bool:
        return bool(self.small) or bool(self.bulk)

    def next(self) -> tuple[bytes, list]:
        """次に書くもの。本体のないメッセージはまとめて、なければ本体付きの次の 1 行（最後の PART と END は一緒に）。"""
        if self.small:
            data, tags = bytearray(), []
            while self.small:
                d, t = self.small.popleft()
                data += d
                if t is not None:
                    tags.append(t)
            return bytes(data), tags
        if self.bulk:
            b = self.bulk[0]
            data = b.lines.popleft()
            if len(b.lines) == 1:  # 残りは END だけ
                data += b.lines.popleft()
            if not b.lines:
                self.bulk.popleft()
                return data, [b.tag] if b.tag is not None else []
            return data, []
        return b"", []

    def clear(self) -> list:
        """全部捨てる。完了しなかった tag のリストを返す。"""
        tags = [t for _, t in self.small if t is not None] + [b.tag for b in self.bulk if b.tag is not None]
        self.small.clear()
        self.bulk.clear()
        return tags
