"""クリップボード共有の I/O: 手元のクリップボード（外部コマンド）と、CDC でのリモートとのやり取り（ClipShare）。

手元のクリップボード:
  Wayland: wl-paste / wl-copy（wl-clipboard）。変化の検出は wl-paste --watch（wlroots の data-control が要る）、
           無ければ KDE の Klipper の D-Bus シグナル（gdbus monitor）
  X11:     xclip（変化の検出は 0.5 秒ごとの読み出し）
メッセージと状態は clip.py（I/O なし）。
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import threading
import time

from . import clip as C
from . import protocol as P
from .device import DeviceError

CMD_TIMEOUT = 3.0
POLL_SEC = 0.5


class Watcher:
    """変化の通知を受けるための子プロセス（1 行出るたびに on_change）か、読み出しのポーリング。"""

    def __init__(self, on_change, argv: list[str] | None = None, match: str | None = None,
                 poll=None, name: str = ""):
        self.name = name
        self.stopping = False
        self.proc = None
        if argv:
            self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True, errors="replace")
            target = lambda: self._read(on_change, match)
        else:
            target = lambda: self._poll(on_change, poll)
        threading.Thread(target=target, daemon=True).start()

    def _read(self, on_change, match) -> None:
        for line in self.proc.stdout:
            if self.stopping:
                return
            if match is None or match in line:
                on_change()

    def _poll(self, on_change, read) -> None:
        last = read()
        while not self.stopping:
            time.sleep(POLL_SEC)
            cur = read()
            if cur != last:
                last = cur
                on_change()

    def alive(self) -> bool:
        return self.proc is None or self.proc.poll() is None

    def stop(self) -> None:
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(1)
            except subprocess.TimeoutExpired:
                self.proc.kill()


def _run(argv: list[str], data: bytes | None = None) -> subprocess.CompletedProcess | None:
    try:
        return subprocess.run(argv, input=data, stdout=subprocess.PIPE if data is None else subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=CMD_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _decode(r: subprocess.CompletedProcess | None) -> str | None:
    if r is None or r.returncode != 0 or len(r.stdout) > C.MAX_TEXT * 4:
        return None
    return r.stdout.decode("utf-8", errors="replace")


class WaylandClipboard:
    name = "wl-clipboard"

    def get(self) -> str | None:
        return _decode(_run(["wl-paste", "--no-newline", "--type", "text"]))

    def types(self) -> list[str]:
        r = _run(["wl-paste", "--list-types"])
        return r.stdout.decode(errors="replace").split() if r and r.returncode == 0 else []

    def set(self, text: str) -> None:
        r = _run(["wl-copy", "--type", "text/plain;charset=utf-8"], text.encode("utf-8"))
        if r is None or r.returncode != 0:
            raise OSError("wl-copy に失敗しました")

    def watch(self, on_change) -> Watcher | None:
        w = Watcher(on_change, ["wl-paste", "--watch", "echo"], name="wl-paste --watch")
        time.sleep(0.3)  # data-control が無いと wl-paste はすぐ終わる
        if w.alive():
            return w
        w.stop()
        if shutil.which("gdbus"):
            r = _run(["gdbus", "introspect", "--session", "--dest", "org.kde.klipper", "--object-path", "/klipper"])
            if r and r.returncode == 0 and b"clipboardHistoryUpdated" in r.stdout:
                return Watcher(on_change, ["gdbus", "monitor", "--session", "--dest", "org.kde.klipper",
                                           "--object-path", "/klipper"],
                               match="clipboardHistoryUpdated", name="Klipper")
        return None


class X11Clipboard:
    name = "xclip"

    def get(self) -> str | None:
        return _decode(_run(["xclip", "-selection", "clipboard", "-o", "-t", "UTF8_STRING"]))

    def types(self) -> list[str]:
        r = _run(["xclip", "-selection", "clipboard", "-o", "-t", "TARGETS"])
        return r.stdout.decode(errors="replace").split() if r and r.returncode == 0 else []

    def set(self, text: str) -> None:
        r = _run(["xclip", "-selection", "clipboard", "-i", "-t", "UTF8_STRING"], text.encode("utf-8"))
        if r is None or r.returncode != 0:
            raise OSError("xclip に失敗しました")

    def watch(self, on_change) -> Watcher | None:
        return Watcher(on_change, poll=self.get, name="xclip のポーリング")


def detect():
    """使える手元のクリップボードを返す。無ければ (None, 理由)。"""
    if os.environ.get("WAYLAND_DISPLAY"):
        if shutil.which("wl-paste") and shutil.which("wl-copy"):
            return WaylandClipboard(), ""
        return None, "wl-clipboard（wl-paste / wl-copy）がありません"
    if os.environ.get("DISPLAY"):
        if shutil.which("xclip"):
            return X11Clipboard(), ""
        return None, "xclip がありません"
    return None, "デスクトップのセッションではありません（WAYLAND_DISPLAY / DISPLAY が無い）"


class ClipShare:
    """リモートのスクリプトとクリップボードをやり取りする（別スレッド。入力の処理を止めない）。

    get_dev: 今の Device（無ければ None）を返す関数。notify: 利用者への通知。
    on_eject_fail: リモートが EJECT_FAIL / EJECT_NONE を返したとき (理由, none) を渡して呼ぶ（None なら通知だけ）。
    Device の受信スレッドからは on_device_event、接続のスレッド（Connection）からは connected / disconnected、
    入力のスレッドからは push / pull、
    ストレージの同期スレッドからは eject を呼ぶ。
    """

    def __init__(self, mode: str, board, get_dev, notify, log=None, on_eject_fail=None):
        self.session = C.ClipSession(mode)
        self.board = board
        self.get_dev = get_dev
        self.notify = notify
        self.log = log  # 詳細表示（-v）。None なら quiet な通知は出さない
        self.on_eject_fail = on_eject_fail
        self.q: queue.Queue = queue.Queue()
        self.stopping = False
        self.watcher = None
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        if mode == "auto":
            self.watcher = board.watch(lambda: self.q.put(("changed",)))
            if self.watcher is None:
                notify("クリップボード: 手元のクリップボードの変化を検出できません（wl-paste --watch も Klipper も使えない）。"
                       "手元 → リモートはホットキーでだけ送ります")
            elif log:
                log(f"clip: 手元の変化の検出に {self.watcher.name} を使います")

    # --- 他のスレッドから -----------------------------------------------------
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

    def push(self) -> None:
        self.q.put(("push",))

    def pull(self) -> None:
        self.q.put(("pull",))

    def eject(self, timeout: float = 10.0) -> bool:
        """リモートのスクリプトにストレージの取り出しを頼む（送り終わるまで待つ）。送れたら True。

        スクリプトが接続していない・送れなかったときは False（呼び出し側は取り出しを待たない）。
        """
        if self.stopping or not self.session.connected:
            return False
        box = {"done": threading.Event(), "sent": False}
        self.q.put(("eject", box))
        return box["done"].wait(timeout) and box["sent"]

    def wait_idle(self, timeout: float = 10.0) -> bool:
        """キューが空になるまで待つ（テスト用）。"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.q.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    def stop(self) -> None:
        self.stopping = True
        if self.watcher:
            self.watcher.stop()
        self.q.put(("stop",))
        self.thread.join(2)

    # --- 作業スレッド ---------------------------------------------------------
    def _loop(self) -> None:
        while not self.stopping:
            try:
                item = self.q.get(timeout=0.2)
            except queue.Empty:
                self._do(self.session.tick(time.monotonic()))
                continue
            try:
                if item[0] == "eject":
                    actions = self.session.eject()
                    item[1]["sent"] = bool(actions) and self._do(actions)
                else:
                    self._do(self._handle(item))
            except Exception as ex:  # noqa: BLE001
                self.notify(f"クリップボード: エラー: {ex}")
            finally:
                if item[0] == "eject":
                    item[1]["done"].set()
                self.q.task_done()

    def _handle(self, item) -> list:
        s = self.session
        now = time.monotonic()
        kind = item[0]
        if kind == "data":
            return s.feed(item[1], now)
        if kind == "state":
            if item[1]:
                return s.open()
            return s.close()
        if kind == "push":
            return s.push(self.board.get() if s.connected else None)
        if kind == "pull":
            return s.pull(now)
        if kind == "changed":
            if s.mode != "auto" or not s.connected:
                return []
            types = self.board.types()
            return s.local_changed(self.board.get(), types)
        return s.tick(now)

    def _do(self, actions: list) -> bool:
        """actions を実行する。送れずに途中でやめたら False。"""
        for a in actions:
            if isinstance(a, C.Send):
                dev = self.get_dev()
                try:
                    if dev is None:
                        raise DeviceError("ESP32 に接続していません", P.ST_NOT_OPEN)
                    dev.cdc_write(a.data)
                except DeviceError as ex:
                    if ex.status == P.ST_NOT_OPEN:  # 続き（「送りました」の通知など）は捨てる
                        self.session.close()
                        self.notify("クリップボード: リモートのスクリプトが接続していません")
                    else:
                        self.notify(f"クリップボード: 送れませんでした: {ex}")
                    return False
                except OSError as ex:
                    self.notify(f"クリップボード: 送れませんでした: {ex}")
                    return False
            elif isinstance(a, C.SetLocal):
                try:
                    self.board.set(a.text)
                except OSError as ex:
                    self.notify(f"クリップボード: 手元に設定できませんでした: {ex}")
            elif isinstance(a, C.EjectFailed):
                if self.on_eject_fail:
                    self.on_eject_fail(a.reason, a.none)
                elif not a.none:
                    self.notify(f"リモートでストレージを取り出せませんでした: {a.reason}")
            elif isinstance(a, C.Notify):
                if not a.quiet:
                    self.notify(a.msg)
                elif self.log:
                    self.log(a.msg)
        return True
