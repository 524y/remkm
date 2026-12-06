"""クリップボード共有: 手元アプリとリモートのスクリプトの間の CDC 上のメッセージと状態（I/O なしの純粋ロジック）。

形式は 1 行 1 メッセージ（LF 区切り、ASCII）。テキストは UTF-8 を Base64 にして送る（docs/design-clipboard.md）。

  HELLO <ver>       両方    接続直後に送る。ver が違えば警告
  MODE <mode>       手元 →  manual / auto（スクリプトが自分のクリップボードを監視するか）
  CLIP <sum> [<b64>] 両方   クリップボードのテキスト（改行は LF）。sum は UTF-8 の SHA-256 の先頭 16 桁（小文字の 16 進）。
                            CDC が化けることがあるので（docs/TODO.md）、合わなければ捨てる。b64 が無ければテキストなし
  GET               手元 →  リモートのクリップボードを CLIP で送ってほしい（manual のホットキー）
  EJECT             手元 →  ストレージを取り出してほしい（ローカルへ戻る前。取り出せば ESP32 が EVENT_MEDIA を送る）
  EJECT_FAIL <理由> → 手元  取り出せなかった（ファイルを開いている等）
  EJECT_NONE <理由> → 手元  取り出すものがない（ドライブが見えていない）。待たずに切り替えてよい
  PING / PONG       両方    生存確認

ClipSession は I/O をしない。入力（接続・受信・ホットキー・手元の変化）を受けて、
やること（Send / SetLocal / Notify / EjectFailed）のリストを返す。呼び出し側（clipboard.ClipShare）が実行する。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
from dataclasses import dataclass

PROTO_VER = 1
MODES = ("off", "manual", "auto")
MAX_TEXT = 1 << 20  # UTF-8 で 1 MiB まで。超えたら送らずに通知
MAX_LINE = 4 * ((MAX_TEXT + 2) // 3) + 64  # これより長い行は捨てる
GET_TIMEOUT = 3.0  # GET を送ってから CLIP を待つ時間（秒）。行の途中が届き続けている間は延ばす（BLE は約 60 KiB/s）
SECRET_TYPES = ("x-kde-passwordManagerHint",)  # パスワードマネージャーが付ける印。auto では送らない


# --- 行の組み立て・解釈 ---------------------------------------------------------
def encode(cmd: str, arg: str | None = None) -> bytes:
    line = cmd if arg is None else f"{cmd} {arg}"
    return line.encode("ascii") + b"\n"


def checksum(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def encode_clip(text: str) -> bytes:
    """CLIP の行。改行は LF にそろえる。大きすぎれば ValueError。"""
    data = normalize(text).encode("utf-8")
    if len(data) > MAX_TEXT:
        raise ValueError(f"テキストが大きすぎます（{len(data)} バイト、上限 {MAX_TEXT}）")
    b64 = base64.b64encode(data).decode("ascii")
    return encode("CLIP", f"{checksum(data)} {b64}" if b64 else checksum(data))


def decode_clip(arg: str) -> str:
    """CLIP の引数 → テキスト。壊れていれば（検査値が合わない・無い等）ValueError。"""
    want, _, b64 = arg.partition(" ")
    if len(want) != 16:
        raise ValueError("検査値がありません")
    try:
        data = base64.b64decode(b64, validate=True)
    except binascii.Error as ex:
        raise ValueError(f"Base64 が壊れています: {ex}") from None
    if len(data) > MAX_TEXT:
        raise ValueError(f"テキストが大きすぎます（{len(data)} バイト）")
    if checksum(data) != want.lower():
        raise ValueError("検査値が合いません（途中で化けた）")
    return normalize(data.decode("utf-8", errors="replace"))


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n")


def text_hash(text: str) -> bytes:
    return hashlib.sha256(normalize(text).encode("utf-8")).digest()


def is_secret(types: list[str]) -> bool:
    return any(t in SECRET_TYPES for t in types)


class LineReader:
    """CDC のバイト列 → (cmd, arg) の列。arg は無ければ ""。長すぎる行・ASCII でない行は捨てる。"""

    def __init__(self, max_line: int = MAX_LINE):
        self.max_line = max_line
        self.buf = bytearray()
        self.skipping = False  # 長すぎる行の残りを捨てている
        self.dropped = 0

    def reset(self) -> None:
        self.buf.clear()
        self.skipping = False

    def feed(self, data: bytes) -> list[tuple[str, str]]:
        out = []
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
            if not s:
                continue
            cmd, _, arg = s.partition(" ")
            out.append((cmd, arg))
        return out


# --- 状態 ---------------------------------------------------------------------
@dataclass(frozen=True)
class Send:
    data: bytes


@dataclass(frozen=True)
class SetLocal:
    text: str


@dataclass(frozen=True)
class EjectFailed:
    reason: str
    none: bool = False  # EJECT_NONE（取り出すものがない。失敗ではない）


@dataclass(frozen=True)
class Notify:
    msg: str
    quiet: bool = False  # True: 詳細表示（-v）のときだけ出す


class ClipSession:
    """1 つのリモート（スクリプト）とのやり取りの状態。

    - 送り合いが続かないよう、最後にやり取りした（送った・受け取った）内容のハッシュを覚え、同じ内容は auto で送らない
    - manual では、GET を送ってから GET_TIMEOUT 以内に来た CLIP だけを手元に入れる（頼んでいないものは入れない）
    """

    def __init__(self, mode: str):
        if mode not in ("manual", "auto"):
            raise ValueError(mode)
        self.mode = mode
        self.connected = False  # リモートでポートが開かれている（DTR）
        self.remote_ver: int | None = None
        self.last: bytes | None = None
        self.get_deadline: float | None = None
        self.reader = LineReader()

    # --- 接続 ---
    def open(self) -> list:
        """リモートでポートが開かれた（DTR=1）。"""
        self.connected = True
        self.remote_ver = None
        self.get_deadline = None
        self.reader.reset()
        return [Send(encode("HELLO", str(PROTO_VER)) + encode("MODE", self.mode)),
                Notify("クリップボード: リモートのスクリプトが接続しました", quiet=True)]

    def close(self) -> list:
        was = self.connected
        self.connected = False
        self.get_deadline = None
        self.reader.reset()
        return [Notify("クリップボード: リモートのスクリプトが切断しました", quiet=True)] if was else []

    # --- 手元から ---
    def push(self, text: str | None) -> list:
        """ホットキー: 手元のクリップボードをリモートへ（同じ内容でも送る）。"""
        if not self.connected:
            return [Notify("クリップボード: リモートのスクリプトが接続していません")]
        if not text:
            return [Notify("クリップボード: 手元のクリップボードにテキストがありません")]
        return self._send_clip(text, f"クリップボードをリモートへ送りました（{len(text)} 文字）")

    def pull(self, now: float) -> list:
        """ホットキー: リモートのクリップボードを手元へ（GET を送って CLIP を待つ）。"""
        if not self.connected:
            return [Notify("クリップボード: リモートのスクリプトが接続していません")]
        self.get_deadline = now + GET_TIMEOUT
        return [Send(encode("GET"))]

    def local_changed(self, text: str | None, types: list[str] = ()) -> list:
        """auto: 手元のクリップボードが変わった。前回やり取りした内容と同じなら送らない。"""
        if self.mode != "auto" or not self.connected or not text:
            return []
        if is_secret(list(types)):
            return [Notify("クリップボード: パスワードマネージャーからのコピーは送りません", quiet=True)]
        if text_hash(text) == self.last:
            return []
        return self._send_clip(text, f"クリップボードをリモートへ（{len(text)} 文字）", quiet=True)

    def _send_clip(self, text: str, done: str, quiet: bool = False) -> list:
        try:
            line = encode_clip(text)
        except ValueError as ex:
            return [Notify(f"クリップボード: 送りません: {ex}")]
        self.last = text_hash(text)
        return [Send(line), Notify(done, quiet=quiet)]

    def eject(self) -> list:
        """ストレージの取り出しを頼む。スクリプトが接続していなければ何もしない（[]）。"""
        return [Send(encode("EJECT"))] if self.connected else []

    def tick(self, now: float) -> list:
        if self.get_deadline is not None and now > self.get_deadline:
            self.get_deadline = None
            return [Notify("クリップボード: リモートから応答がありません")]
        return []

    # --- リモートから ---
    def feed(self, data: bytes, now: float) -> list:
        out = []
        for cmd, arg in self.reader.feed(data):
            out += self._message(cmd, arg, now)
        if self.get_deadline is not None and self.reader.buf:  # 大きな CLIP の途中。届いている間は待つ
            self.get_deadline = max(self.get_deadline, now + GET_TIMEOUT)
        return out

    def _message(self, cmd: str, arg: str, now: float) -> list:
        if cmd == "HELLO":
            try:
                self.remote_ver = int(arg.split()[0])
            except (ValueError, IndexError):
                self.remote_ver = -1
            if self.remote_ver != PROTO_VER:
                return [Notify(f"クリップボード: リモートのスクリプトの版が違います（{arg!r}、手元 {PROTO_VER}）。"
                               "スクリプトを起動し直してください")]
            return []
        if cmd == "PING":
            return [Send(encode("PONG"))]
        if cmd == "CLIP":
            return self._clip(arg, now)
        if cmd == "EJECT_FAIL":
            return [EjectFailed(arg or "理由不明")]
        if cmd == "EJECT_NONE":
            return [EjectFailed(arg or "ドライブなし", none=True)]
        return []  # PONG・知らないメッセージ

    def _clip(self, arg: str, now: float) -> list:
        requested = self.get_deadline is not None and now <= self.get_deadline
        if requested:
            self.get_deadline = None
        elif self.mode != "auto":
            return [Notify("クリップボード: 頼んでいない CLIP を無視しました", quiet=True)]
        try:
            text = decode_clip(arg)
        except ValueError as ex:
            return [Notify(f"クリップボード: 受け取った内容が壊れています: {ex}")]
        if not text:
            return [Notify("クリップボード: リモートのクリップボードにテキストがありません")] if requested else []
        h = text_hash(text)
        if not requested and h == self.last:
            return []
        self.last = h
        msg = f"リモートのクリップボードを手元にコピーしました（{len(text)} 文字）"
        return [SetLocal(text), Notify(msg, quiet=not requested)]
