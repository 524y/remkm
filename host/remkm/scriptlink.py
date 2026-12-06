"""リモートのスクリプトとのやり取り（CDC 上の行プロトコル、docs/script-protocol.md）の I/O。

ScriptLink は CDC の通信路を受け持つ（別スレッド）。HELLO・PING はここで扱い、それ以外のメッセージは名前ごとに
登録した機能（クリップボード・ストレージの取り出しなど）へ渡す。メッセージの形式と送る順番は script.py（I/O なし）。

スレッド:
  Device の受信スレッドから on_device_event、接続のスレッド（Connection）から connected / disconnected、
  どのスレッドからでも send / request を呼んでよい。登録した関数（on_message・on_open・on_close・送信の完了）は
  ScriptLink のスレッドから呼ぶので、すぐに戻ること（時間のかかる処理は機能側のスレッドへ回す）。
"""

from __future__ import annotations

import queue
import threading
import time
import traceback
from dataclasses import dataclass
from typing import Callable

from . import protocol as P
from . import script as S
from .device import DeviceError


@dataclass
class _Feature:
    name: str
    on_open: Callable[[], None] | None
    on_close: Callable[[], None] | None


class ScriptLink:
    """get_dev: 今の Device（無ければ None）を返す関数。notify: 利用者への通知。log: 詳細表示（-v）。None なら出さない。"""

    def __init__(self, get_dev, notify, log=None):
        self.get_dev = get_dev
        self.notify = notify
        self.log = log
        self.is_open = False        # リモートでポートが開かれている（DTR）
        self.remote_ver: int | None = None
        self.remote_features: frozenset[str] = frozenset()
        self.receiving = False      # 行・本体を受け取っている途中（ほかのスレッドから読むだけ）
        self.reader = S.Reader()
        self.outbox = S.Outbox()
        self.handlers: dict[str, Callable[[S.Message], None]] = {}
        self.features: list[_Feature] = []
        self.q: queue.Queue = queue.Queue()
        self.stopping = False
        self.thread = threading.Thread(target=self._loop, name="remkm-script", daemon=True)
        self.thread.start()

    # --- 機能の登録（スレッドを使い始める前に） ------------------------------------
    def register(self, name: str, commands=(), on_message=None, on_open=None, on_close=None) -> None:
        """機能を登録する。name は HELLO で相手に知らせる名前（"" なら知らせない）。
        commands のメッセージを on_message(Message) で受け取る。on_open / on_close はスクリプトの接続・切断。"""
        for cmd in commands:
            if cmd in S.RESERVED or cmd in self.handlers:
                raise ValueError(f"{cmd} は登録できません")
            self.handlers[cmd] = on_message
        self.features.append(_Feature(name, on_open, on_close))

    # --- どのスレッドからでも -------------------------------------------------------
    @property
    def ready(self) -> bool:
        """スクリプトが接続していて、同じ版の HELLO が届いている。"""
        return self.is_open and self.remote_ver == S.PROTO_VER

    def has(self, feature: str) -> bool:
        """スクリプトがその機能を持っている（HELLO で知らせてきた）。"""
        return self.ready and feature in self.remote_features

    def on_device_event(self, ftype: int, payload: bytes) -> None:
        if ftype == P.EVENT_CDC:
            self.q.put(("data", payload))
        elif ftype == P.EVENT_CDC_STATE and payload:
            self.q.put(("state", bool(payload[0])))

    def connected(self, dtr: bool) -> None:
        """ESP32 に（再）接続した。dtr: PING の cdc_dtr。"""
        self.q.put(("state", dtr))

    def disconnected(self) -> None:
        self.q.put(("state", False))

    def send(self, cmd: str, args: str = "", body: bytes | None = None, on_done=None) -> None:
        """メッセージを送る（待たない）。on_done(ok, 理由) を書き終えたとき・送れなかったときに呼ぶ。
        本体のないメッセージは、ほかの本体付きのメッセージの途中にでも先に送る。"""
        if cmd in S.RESERVED:
            raise ValueError(f"{cmd} は送れません")
        (cmd + args).encode("ascii")  # ASCII でなければここで UnicodeEncodeError
        self.q.put(("send", cmd, args, body, on_done))

    def request(self, cmd: str, args: str = "", timeout: float = 10.0) -> bool:
        """送って、書き終えるまで待つ。書けたら True。"""
        if self.stopping:
            return False
        done = threading.Event()
        box = [False]

        def fin(ok, _why):
            box[0] = ok
            done.set()
        self.send(cmd, args, on_done=fin)
        return done.wait(timeout) and box[0]

    def idle(self) -> bool:
        return self.q.unfinished_tasks == 0 and not self.outbox

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """受け取ったものを処理し、送るものを書き終えるまで待つ（テスト用）。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.idle():
                return True
            time.sleep(0.01)
        return False

    def stop(self) -> None:
        self.stopping = True
        self.q.put(("stop",))
        self.thread.join(2)

    # --- ScriptLink のスレッド --------------------------------------------------------
    def _loop(self) -> None:
        while True:
            try:
                item = self.q.get(timeout=0.2) if not self.outbox else self.q.get_nowait()
            except queue.Empty:
                item = None
            if item is not None:  # 受け取ったもの・頼まれたものを先に片付けてから 1 回書く
                try:
                    if item[0] == "stop":
                        self._fail_all("止めました")
                        return
                    self._handle(item)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                finally:
                    self.q.task_done()
                continue
            if self.outbox:
                self._write()

    def _handle(self, item) -> None:
        kind = item[0]
        if kind == "data":
            for m in self.reader.feed(item[1]):
                self._message(m)
            self.receiving = self.reader.receiving
        elif kind == "state":
            if item[1]:
                self._open()
            else:
                self._close()
        elif kind == "send":
            _, cmd, args, body, on_done = item
            if not self.is_open:
                self._done(on_done, False, "リモートのスクリプトが接続していません")
            else:
                self.outbox.put(cmd, args, body, on_done)

    def _open(self) -> None:
        """リモートでポートが開かれた（DTR=1）。ESP32 に再接続したときも呼ばれる（スクリプトが替わっているかもしれない）。"""
        if self.is_open:
            self._close(quiet=True)
        self.is_open = True
        self.reader.reset()
        names = " ".join(f.name for f in self.features if f.name)
        self.outbox.put("HELLO", f"{S.PROTO_VER} {names}".strip())
        self._log("script: リモートのスクリプトが接続しました")
        for f in self.features:
            self._call(f.on_open)

    def _close(self, quiet: bool = False) -> None:
        if not self.is_open:
            return
        self.is_open = False
        self.remote_ver = None
        self.remote_features = frozenset()
        self.reader.reset()
        self.receiving = False
        self._fail_all("リモートのスクリプトが接続していません")
        if not quiet:
            self._log("script: リモートのスクリプトが切断しました")
        for f in self.features:
            self._call(f.on_close)

    def _message(self, m: S.Message) -> None:
        if m.cmd == "HELLO":
            words = m.args.split()
            try:
                self.remote_ver = int(words[0])
            except (ValueError, IndexError):
                self.remote_ver = -1
            self.remote_features = frozenset(words[1:])
            if self.remote_ver != S.PROTO_VER:
                self.notify(f"リモートのスクリプトの版が違います（{m.args!r}、手元 {S.PROTO_VER}）。"
                            "ストレージの remkm.cmd からスクリプトを起動し直してください")
            else:
                self._log(f"script: 版 {self.remote_ver}（{' '.join(sorted(self.remote_features)) or '機能なし'}）")
            return
        if m.cmd == "PING":
            self.outbox.put("PONG")
            return
        h = self.handlers.get(m.cmd)
        if h is not None:  # PONG・知らないメッセージは無視する（後で足せるように）
            self._call(h, m)

    def _write(self) -> None:
        data, tags = self.outbox.next()
        dev = self.get_dev()
        try:
            if dev is None:
                raise DeviceError("ESP32 に接続していません", P.ST_NOT_OPEN)
            dev.cdc_write(data)
        except (DeviceError, OSError) as ex:
            not_open = isinstance(ex, DeviceError) and ex.status == P.ST_NOT_OPEN
            why = "リモートのスクリプトが接続していません" if not_open else f"送れませんでした: {ex}"
            for t in tags:
                self._done(t, False, why)
            if not_open:
                self._close()
            else:
                self._fail_all(why)  # 途中まで送った本体の続きは役に立たない
            return
        for t in tags:
            self._done(t, True, "")

    def _fail_all(self, why: str) -> None:
        for t in self.outbox.clear():
            self._done(t, False, why)

    def _done(self, on_done, ok: bool, why: str) -> None:
        if on_done is not None:
            self._call(on_done, ok, why)

    def _call(self, fn, *a) -> None:
        if fn is None:
            return
        try:
            fn(*a)
        except Exception:  # noqa: BLE001  1 つの機能の失敗で止めない
            traceback.print_exc()

    def _log(self, msg: str) -> None:
        if self.log:
            self.log(msg)
