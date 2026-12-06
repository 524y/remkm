"""クリップボード共有: リモートのスクリプトとのクリップボードのやり取りの状態（I/O なしの純粋ロジック）。

CDC 上の通信（行・本体の分割・検査値・HELLO）は script.py / scriptlink.py の層が受け持ち、ここはその上の機能。
使うメッセージ（docs/script-protocol.md の「クリップボード」）:

  CLIP_MODE <mode>   手元 →  manual / auto（スクリプトが自分のクリップボードを監視するか）
  CLIP（本体）        両方    クリップボードのテキスト（UTF-8、改行は LF）。本体が空ならテキストなし
  CLIP_GET           手元 →  リモートのクリップボードを CLIP で送ってほしい（manual のホットキー）

ClipSession は I/O をしない。入力（接続・受信・ホットキー・手元の変化）を受けて、
やること（Send / SetLocal / Notify）のリストを返す。呼び出し側（clipboard.ClipShare）が実行する。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from .script import Message

FEATURE = "clip"  # HELLO で知らせる機能名
COMMANDS = ("CLIP",)  # 受け取るメッセージ
MODES = ("off", "manual", "auto")
MAX_TEXT = 1 << 20  # UTF-8 で 1 MiB まで。超えたら送らずに通知
GET_TIMEOUT = 3.0  # CLIP_GET を送ってから CLIP を待つ時間（秒）。受け取っている途中の間は延ばす（BLE は約 60 KiB/s）
SECRET_TYPES = ("x-kde-passwordManagerHint",)  # パスワードマネージャーが付ける印。auto では送らない


def normalize(text: str) -> str:
    return text.replace("\r\n", "\n")


def encode_text(text: str) -> bytes:
    """CLIP の本体。改行は LF にそろえる。大きすぎれば ValueError。"""
    data = normalize(text).encode("utf-8")
    if len(data) > MAX_TEXT:
        raise ValueError(f"テキストが大きすぎます（{len(data)} バイト、上限 {MAX_TEXT}）")
    return data


def decode_text(body: bytes) -> str:
    if len(body) > MAX_TEXT:
        raise ValueError(f"テキストが大きすぎます（{len(body)} バイト）")
    return normalize(body.decode("utf-8", errors="replace"))


def text_hash(text: str) -> bytes:
    return hashlib.sha256(normalize(text).encode("utf-8")).digest()


def is_secret(types: list[str]) -> bool:
    return any(t in SECRET_TYPES for t in types)


# --- やること -------------------------------------------------------------------
@dataclass(frozen=True)
class Notify:
    msg: str
    quiet: bool = False  # True: 詳細表示（-v）のときだけ出す


@dataclass(frozen=True)
class Send:
    cmd: str
    args: str = ""
    body: bytes | None = None
    done: Notify | None = None  # 書き終えたら出す通知


@dataclass(frozen=True)
class SetLocal:
    text: str


class ClipSession:
    """1 つのリモート（スクリプト）とのクリップボードのやり取りの状態。

    - 送り合いが続かないよう、最後にやり取りした（送った・受け取った）内容のハッシュを覚え、同じ内容は auto で送らない
    - manual では、CLIP_GET を送ってから GET_TIMEOUT 以内に来た CLIP だけを手元に入れる（頼んでいないものは入れない）
    """

    def __init__(self, mode: str):
        if mode not in ("manual", "auto"):
            raise ValueError(mode)
        self.mode = mode
        self.connected = False  # リモートでポートが開かれている（DTR）
        self.last: bytes | None = None
        self.get_deadline: float | None = None

    # --- 接続 ---
    def open(self) -> list:
        """リモートでポートが開かれた（DTR=1）。HELLO は通信の層が先に送っている。"""
        self.connected = True
        self.get_deadline = None
        return [Send("CLIP_MODE", self.mode)]

    def close(self) -> list:
        self.connected = False
        self.get_deadline = None
        return []

    # --- 手元から ---
    def push(self, text: str | None) -> list:
        """ホットキー: 手元のクリップボードをリモートへ（同じ内容でも送る）。"""
        if not self.connected:
            return [Notify("クリップボード: リモートのスクリプトが接続していません")]
        if not text:
            return [Notify("クリップボード: 手元のクリップボードにテキストがありません")]
        return self._send_clip(text, f"クリップボードをリモートへ送りました（{len(text)} 文字）")

    def pull(self, now: float) -> list:
        """ホットキー: リモートのクリップボードを手元へ（CLIP_GET を送って CLIP を待つ）。"""
        if not self.connected:
            return [Notify("クリップボード: リモートのスクリプトが接続していません")]
        self.get_deadline = now + GET_TIMEOUT
        return [Send("CLIP_GET")]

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
            body = encode_text(text)
        except ValueError as ex:
            return [Notify(f"クリップボード: 送りません: {ex}")]
        self.last = text_hash(text)
        return [Send("CLIP", body=body, done=Notify(done, quiet=quiet))]

    def tick(self, now: float, receiving: bool = False) -> list:
        """receiving: 通信の層が何かを受け取っている途中（大きな CLIP の途中かもしれないので待つ）。"""
        if self.get_deadline is None:
            return []
        if receiving:
            self.get_deadline = max(self.get_deadline, now + GET_TIMEOUT)
            return []
        if now > self.get_deadline:
            self.get_deadline = None
            return [Notify("クリップボード: リモートから応答がありません")]
        return []

    # --- リモートから ---
    def message(self, m: Message, now: float) -> list:
        if m.cmd != "CLIP":
            return []
        requested = self.get_deadline is not None and now <= self.get_deadline
        if requested:
            self.get_deadline = None
        elif self.mode != "auto":
            return [Notify("クリップボード: 頼んでいない CLIP を無視しました", quiet=True)]
        if m.error is not None or m.body is None:
            return [Notify(f"クリップボード: 受け取った内容が壊れています: {m.error or '本体がありません'}")]
        try:
            text = decode_text(m.body)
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
