"""remkm 手元アプリ（Linux）。

ローカルモード: 入力デバイスを横取りせずに読み、ホットキーだけ監視する。
リモートモード: キーボード/マウス/タッチパッドを EVIOCGRAB で独占し、ESP32 経由でリモート PC へ送る。

  sg input -c ".venv/bin/python -m remkm.agent"     # input グループ反映前
  python -m remkm.agent --hotkey rightctrl

ホットキー（既定: 右 Ctrl のダブルタップ）でモード切替。Ctrl+C で終了（独占は自動で解除される）。

ローカルモード中にこの端末へ 1 行打って Enter すると、その文字列をリモート PC にキー入力する
（Enter 自体は送らない。空行の Enter で Enter を送る）。リモートのキー配列は --remote-layout（既定 jis）。

ストレージ（MSC）が有効なら、ストレージはキーボードの操作先についていく（--no-sync で無効）:
  ローカルへ戻る → media local にして、ストレージと手元ディレクトリを同期（衝突時はストレージ優先）
  リモートへ移る → 同期（衝突時は手元優先）してから media remote
ESP32 は起動直後 media local（リモートからはドライブが見えない）。手元アプリの同期が済んでから見せる。
終了時は最終同期してから --on-exit に従う: local（既定。リモートからは見えなくなる）/ remote（見せたまま）/
keep（同期せず今の状態のまま）。SIGKILL・切断などで終了処理が動かなかった場合は、次回起動時の同期で手元に来る
リモートのスクリプト（USB 構成 cdc のとき、scriptlink）が接続していれば、ローカルへ戻る（終了時の local も）前に
リモートで取り出してもらう（EJECT。--clip off でも行う）。
Windows のキャッシュに残った書き込みを確定させてから ESP32 側で使うため。取り出せなかった（ファイルを開いている等）ときは
ストレージをリモートに見せたまま同期しない。応答がなければ今までどおり強制的に local にする

USB 構成が cdc（remkm.cli msc cdc）なら、リモートで動くスクリプトとクリップボードのテキストを共有する（--clip）:
  manual（既定）: ホットキーのときだけ。切替のダブルタップに続けてもう 1 回タップ（3 回）すると、今まで操作していた側の
    クリップボードを切り替え先へ持っていく。切り替えずに送るときは 右 Ctrl＋右 Alt＋C（手元 → リモート）/ V（リモート → 手元）
  auto: どちらかでコピーすると相手にも入る（パスワードマネージャーからのコピーは送らない） / off: 使わない
"""

from __future__ import annotations

import argparse
import codecs
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time

import evdev
from evdev import ecodes as e

from . import keymap
from . import protocol as P
from . import clip
from . import clipboard
from . import sync
from . import winscript
from .clipboard import ClipShare
from .connection import Connection
from .device import Device, DeviceError, Status
from .script import Message
from .scriptlink import ScriptLink
from .translate import (ComboDetector, HotkeyDetector, KeyboardState, PointerTranslator, SharedButtons, TouchpadTranslator,
                        line_to_strokes, parse_combo)

ESP_VID = 0x303A
KEEPALIVE_SEC = 0.3
FOCUS_SEC = 1.0  # 基板 LED 用。ファームは 3 秒来ないと「手元アプリなし」表示
RESCAN_SEC = 2.0
TYPE_GAP_SEC = 0.008  # 端末からの文字入力: 押下・解放の間隔
ON_EXIT_CHOICES = ("local", "remote", "keep")  # 終了時のストレージ（--on-exit）
DEFAULT_USB_MODE = P.USB_KM_MSC_CDC  # --usb-mode を省略したとき、USB をまだ始めていない ESP32 で始める構成


def usb_mode_request(current: int, wanted: int | None) -> int | None:
    """接続時に ESP32 へ送る USB 構成（送らなくてよければ None）。

    構成は ESP32 の電源を切るまで保たれ、上げる方向（off → on → cdc）にだけ変わる。
    指定なし（wanted=None）: まだ始めていなければ既定の構成で始め、始めてあればその構成に合わせる。
    指定あり: 今より上なら上げる。今以下なら今のまま（下げられない）。"""
    if current == P.USB_NONE:
        return DEFAULT_USB_MODE if wanted is None else wanted
    if wanted is not None and wanted > current:
        return wanted
    return None
EJECT_TIMEOUT = 10.0  # リモートのスクリプトに取り出しを頼んでから、ESP32 が local になるのを待つ時間
EJECT_FEATURE = "eject"  # HELLO で知らせる機能名（EJECT / EJECT_FAIL / EJECT_NONE）


def classify(dev: evdev.InputDevice) -> str | None:
    caps = dev.capabilities()
    keys = set(caps.get(e.EV_KEY, []))
    rels = set(caps.get(e.EV_REL, []))
    abs_codes = {c for c, _ in caps.get(e.EV_ABS, [])}
    if e.KEY_A in keys and e.KEY_Z in keys:
        return "keyboard"
    special = set(keymap.EV_TO_CONSUMER) | {e.KEY_MICMUTE, e.KEY_SWITCHVIDEOMODE}
    if keys & special and not keys & {e.KEY_POWER, e.KEY_SLEEP}:
        return "keyboard"  # マルチメディアキーだけのデバイス（Video Bus 等）
    if e.ABS_MT_POSITION_X in abs_codes and e.BTN_TOUCH in keys and e.BTN_TOOL_FINGER in keys:
        return "touchpad"
    if e.REL_X in rels and e.REL_Y in rels:
        return "mouse"
    return None


def notify(msg: str) -> None:
    print(msg, flush=True)
    if shutil.which("notify-send"):
        subprocess.Popen(["notify-send", "-a", "remkm", "-t", "1500", "remkm", msg],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class StorageFollower:
    """ストレージをキーボードの操作先に合わせて切り替え、手元ディレクトリと同期する（別スレッド）。

    切替が続いても最新の向きだけを処理する。同期中もキー入力は通常どおり送れる。

    ローカルへ戻るとき、リモートでストレージが見えていてスクリプトが接続していれば、先に取り出してもらう（_eject）。
    取り出せなければ（EJECT_FAIL）リモートに見せたままにし（held）、次にリモートへ移るときも触らない。
    """

    def __init__(self, directory: str, get_dev, link=None, verbose: bool = False):
        """get_dev: 今の Device（なければ None）を返す関数。link: リモートのスクリプトとの ScriptLink（取り出しを頼む）。"""
        self.directory = directory
        self.get_dev = get_dev
        self.link = link
        self.verbose = verbose
        self.target: bool | None = None  # True=remote
        self.cv = threading.Condition()
        self.busy = False
        self.stopping = False
        self.media_owner: int | None = None  # EVENT_MEDIA で知った media（取り出しの完了待ち用）
        self.ejecting = False
        self.eject_fail: str | None = None
        self.eject_none = False  # eject_fail は EJECT_NONE（取り出すものがない）
        self.held = False  # 取り出せなかったのでリモートに見せたままにしている
        self.last_eject: str | None = None  # 直前の _eject の結果（確認用）
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def request(self, remote: bool) -> None:
        with self.cv:
            self.target = remote
            self.cv.notify_all()

    def on_media(self, owner: int) -> None:
        """EVENT_MEDIA（Device の受信スレッドから）。"""
        with self.cv:
            self.media_owner = owner
            self.cv.notify_all()

    def on_eject_fail(self, reason: str, none: bool = False) -> None:
        """リモートのスクリプトが EJECT_FAIL（none: EJECT_NONE）を返した（ScriptLink のスレッドから）。"""
        with self.cv:
            if self.ejecting:
                self.eject_fail = reason
                self.eject_none = none
                self.cv.notify_all()
                return
        if not none:
            notify(f"リモートでストレージを取り出せませんでした: {reason}")

    def stop(self, timeout: float = 60.0) -> bool:
        """同期スレッドを止める（実行中の同期は終わるまで待つ。未処理の切替は捨てる）。止まれば True。"""
        with self.cv:
            self.stopping = True
            self.target = None
            self.cv.notify_all()
            if self.busy:
                print("ストレージの同期が終わるのを待っています…（もう一度 Ctrl+C で中断）", flush=True)
        self.thread.join(timeout)
        return not self.thread.is_alive()

    def finish(self, on_exit: str, timeout: float = 60.0) -> None:
        """終了時の処理。同期スレッドを止めてから、on_exit に従って最終同期する。

        local: 同期して media local（手元アプリがいない間は誰も同期しないので、リモートに見せない）
        remote: 同期して media remote / keep: 何もしない（media は今のまま）
        """
        if not self.stop(timeout):
            notify("ストレージの同期が終わらないため、終了時の同期をしません")
            return
        if on_exit == "keep":
            return
        if self.get_dev() is None:
            print("ESP32 に接続していないため、終了時の同期をしません", flush=True)
            return
        print("終了時の同期をしています…（もう一度 Ctrl+C で中断）", flush=True)
        try:
            self._apply(on_exit == "remote")
        except Exception as ex:  # noqa: BLE001
            notify(f"終了時のストレージ同期に失敗: {ex}")

    def _loop(self) -> None:
        while True:
            with self.cv:
                while self.target is None and not self.stopping:
                    self.cv.wait()
                if self.stopping:
                    return
                remote, self.target = self.target, None
                self.busy = True
            try:
                self._apply(remote)
            except Exception as ex:  # noqa: BLE001
                notify(f"ストレージ同期に失敗: {ex}")
            finally:
                with self.cv:
                    self.busy = False

    def _eject(self, dev) -> str:
        """リモートで取り出してもらう。ok / fail（EJECT_FAIL）/ none（EJECT_NONE: ドライブが見えていない）/
        timeout / skip（頼めない・不要）/ abort（逆向きの切替が来た）"""
        link = self.link
        if link is None or not link.has(EJECT_FEATURE) or dev.ping().media_owner != 1:
            return "skip"
        with self.cv:
            self.media_owner = 1
            self.eject_fail = None
            self.eject_none = False
            self.ejecting = True
        try:
            if not link.request("EJECT"):
                return "skip"
            end = time.monotonic() + EJECT_TIMEOUT
            with self.cv:
                while True:
                    if self.media_owner == 0:
                        return "ok"
                    if self.eject_fail is not None:
                        return "none" if self.eject_none else "fail"
                    if self.target is True:
                        return "abort"
                    left = end - time.monotonic()
                    if left <= 0:
                        break
                    self.cv.wait(min(left, 0.5))
            return "ok" if dev.ping().media_owner == 0 else "timeout"  # EVENT_MEDIA を取りこぼした場合
        finally:
            with self.cv:
                self.ejecting = False

    def _apply(self, remote: bool) -> None:
        dev = self.get_dev()
        if dev is None:
            return
        if remote and self.held:
            self.held = False
            if dev.ping().media_owner == 1:
                print("storage: 取り出せなかったストレージはリモートに見せたままです（同期しません）", flush=True)
                return
        if not remote:
            t = time.monotonic()
            r = self.last_eject = self._eject(dev)
            if r == "abort":
                return
            if r == "fail":
                self.held = True
                notify(f"リモートでストレージを取り出せませんでした: {self.eject_fail}。"
                       "リモートに見せたままにし、同期しません（ファイルを閉じてから切り替え直してください）")
                return
            self.held = False
            if r == "timeout":
                notify("リモートのスクリプトが取り出しに応答しないため、ストレージを強制的に切り替えます")
            elif r == "ok" and self.verbose:
                print(f"storage: リモートで取り出しました {time.monotonic() - t:.1f}s", flush=True)
            elif r == "none" and self.verbose:
                print(f"storage: リモートにドライブが見えていません（{self.eject_fail}）", flush=True)
        t0 = time.monotonic()
        dev.media(False)  # remote 中は FS を触れない。リモート側からは「メディアなし」になる
        # リモート用のスクリプトは CDC のある構成のときだけ置く（同期の対象外）
        fixed = winscript.fixed(dev.ping().usb_mode == P.USB_KM_MSC_CDC)
        res = sync.reconcile(sync.DeviceStore(dev), sync.LocalStore(self.directory),
                             prefer="local" if remote else "storage", fixed=fixed)
        dt = time.monotonic() - t0
        if res.changed() or res.conflicts or not res.trusted:
            extra = "" if res.trusted else "（ストレージが初期化されていたので削除は反映せず）"
            notify(f"ストレージ同期: {res.summary()}{extra} {dt:.1f}s")
        elif self.verbose:
            print(f"storage sync: 変更なし {dt:.1f}s（読んだファイル {res.reads}）", flush=True)
        for name in res.skipped:
            print(f"storage sync: 対象外 {name!r}（サブディレクトリ / FAT に置けない名前 / リモート用スクリプトと同じ名前）", flush=True)
        with self.cv:
            if self.target is not None and self.target != remote:
                return  # 同期中に逆向きの切替が来た。次の _apply に任せる
        if remote:
            dev.media(True)


class Agent:
    def __init__(self, args):
        self.args = args
        # 接続・再接続は Connection のスレッドが行う（BLE の接続待ちの間もホットキーが効くように）
        self.conn = Connection(self.open_device, self.on_connected, self.on_disconnected, self.on_connect_error)
        self.conn.subscribe(self.on_device_event)
        self.dev_lost = False  # 切断に入力のスレッドで対応する（リモートモードの解除）
        self.last_error: str | None = None
        self.remote = False
        self.inputs: dict[str, tuple[evdev.InputDevice, str, object]] = {}  # path -> (dev, kind, translator)
        self.grabbed: set[str] = set()
        self.kbd = KeyboardState(combos=keymap.SPECIAL_COMBOS[args.remote_os], system_map=keymap.SYSTEM_USAGE)
        self.buttons = SharedButtons()
        self.hotkey = HotkeyDetector(evdev.ecodes.ecodes[f"KEY_{args.hotkey.upper()}"], args.hotkey_window)
        self.lock = threading.RLock()
        self.last_sent = 0.0
        self.last_focus = 0.0
        self.stop = False
        self.storage: StorageFollower | None = None
        self.stdin_fd: int | None = sys.stdin.fileno() if sys.stdin and sys.stdin.isatty() else None
        self.stdin_dec = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.stdin_buf = ""
        # リモートのスクリプトとの CDC 上のやり取り。取り出し（EJECT）とクリップボードはこの上の機能
        self.link = ScriptLink(lambda: self.conn.dev, notify, self.log)
        self.link.register(EJECT_FEATURE, ("EJECT_FAIL", "EJECT_NONE"), on_message=self.on_eject_reply)
        self.clip: ClipShare | None = None
        self.switched = False  # 直前のダブルタップで切り替えられた（3 回目のタップでクリップボードを持っていく）
        self.clip_keys: ComboDetector | None = None
        if args.clip != "off":
            self.clip_keys = ComboDetector({"push": parse_combo(args.clip_push_key),
                                            "pull": parse_combo(args.clip_pull_key)})

    def start_clip(self) -> None:
        """クリップボード共有を始める（--clip が off でなく、手元のクリップボードが使えるとき）。"""
        if self.args.clip == "off" or self.clip is not None:
            return
        board, why = clipboard.detect()
        if board is None:
            notify(f"クリップボード共有を使いません: {why}")
            self.args.clip = "off"
            self.clip_keys = None
            return
        self.clip = ClipShare(self.args.clip, board, self.link, notify, self.log)
        print(f"clipboard: {self.args.clip}（{board.name}）{self.args.hotkey} を 3 回タップで切替＋クリップボードを持っていく。"
              f"切り替えずに 手元 → リモート {self.args.clip_push_key}、リモート → 手元 {self.args.clip_pull_key}", flush=True)

    @property
    def log(self):
        """詳細表示（-v）のときだけ出す関数。そうでなければ None。"""
        return (lambda m: print(m, flush=True)) if self.args.verbose else None

    # --- device（Connection のスレッドから呼ばれる） -----------------------
    @property
    def dev(self) -> Device | None:
        return self.conn.dev

    def new_storage(self) -> StorageFollower:
        return StorageFollower(self.args.sync_dir, lambda: self.conn.dev, self.link, self.args.verbose)

    def open_device(self, on_event, on_disconnect) -> Device:
        return Device(self.args.port, on_log=lambda s: print(f"[dev] {s}") if self.args.verbose else None,
                      on_event=on_event, on_disconnect=on_disconnect)

    def on_connected(self, dev: Device, st: Status) -> None:
        self.last_error = None
        print(f"connected: {dev.port_name} fw={st.fw_ver}", flush=True)
        if dev.link == "ble":
            # 無線で（再）接続したことは必ず知らせる（見知らぬ接続に気付けるように）
            notify(f"BLE で ESP32 に接続しました（{dev.port_name[4:]}）")
            b = dev.ble_status()
            if b.uart_active:
                notify("ESP32 は COM（有線）で使用中のため、BLE からの操作は受け付けられません")
        st = self.start_usb(dev, st)
        if st.msc_enabled and not self.args.no_sync and self.storage is None:
            self.storage = self.new_storage()
            print(f"storage: キーボードの操作先に連動（手元: {self.args.sync_dir}）", flush=True)
        if self.storage:
            self.storage.request(self.remote)
        if st.usb_mode == P.USB_KM_MSC_CDC:
            self.link.connected(st.cdc_dtr)
        else:
            self.link.disconnected()
            if self.clip:
                print("clipboard: USB 構成が cdc ではないので共有できません（--usb-mode cdc か remkm.cli msc cdc で上げる）",
                      flush=True)
        self.send_focus()

    def start_usb(self, dev: Device, st: Status) -> Status:
        """USB を始める・構成を上げる（usb_mode_request）。PING をやり直した Status を返す。"""
        wanted = P.USB_MODES[self.args.usb_mode] if self.args.usb_mode else None
        req = usb_mode_request(st.usb_mode, wanted)
        name = P.USB_MODE_NAMES.get
        if req is None:
            note = f"（{self.args.usb_mode} は下げられないので、下げるには remkm.cli reset）" \
                if wanted is not None and wanted < st.usb_mode else "（ESP32 の構成に合わせる）"
            print(f"usb: {name(st.usb_mode)}{note}", flush=True)
            return st
        before = st.usb_mode
        mode = dev.set_usb_mode(req)
        print(f"usb: {name(mode)}（" + ("開始" if before == P.USB_NONE else f"{name(before)} から上げた。リモートで付け直し")
              + "）", flush=True)
        return dev.ping()

    def on_disconnected(self, why: str) -> None:
        print(f"device lost: {why}", flush=True)
        self.link.disconnected()
        self.dev_lost = True

    def on_connect_error(self, why: str) -> None:
        if why != self.last_error:  # 同じ理由は繰り返さない（再試行のたびに出さない）
            print(f"device not available: {why}", flush=True)
        self.last_error = why

    def on_eject_reply(self, m: Message) -> None:
        """EJECT_FAIL / EJECT_NONE（ScriptLink のスレッドから）。"""
        none = m.cmd == "EJECT_NONE"
        self.on_eject_fail(m.args or ("ドライブなし" if none else "理由不明"), none)

    def on_eject_fail(self, reason: str, none: bool = False) -> None:
        if self.storage:
            self.storage.on_eject_fail(reason, none)
        elif not none:
            notify(f"リモートでストレージを取り出せませんでした: {reason}")

    def on_device_event(self, ftype: int, payload: bytes) -> None:
        if ftype == P.EVENT_USB and len(payload) >= 2 and self.args.verbose:
            print(f"remote usb: mounted={payload[0]} suspended={payload[1]}")
        elif ftype == P.EVENT_MEDIA and payload:
            if self.storage:
                self.storage.on_media(payload[0])
            notify("ストレージ: " + ("リモート PC に提示中" if payload[0] else "ローカル側（ESP32）で使用中"))
        elif ftype in (P.EVENT_CDC, P.EVENT_CDC_STATE):
            self.link.on_device_event(ftype, payload)

    def send(self, fn) -> None:
        """fn(dev) で今の Device に送る。失敗したら Connection に知らせる（閉じてつなぎ直すのはあちら）。"""
        dev = self.conn.dev
        if dev is None:
            return
        try:
            fn(dev)
            self.last_sent = time.monotonic()
        except (OSError, DeviceError) as ex:
            self.conn.lost(dev, str(ex))

    # --- input devices --------------------------------------------------
    def rescan(self) -> None:
        current = set(evdev.list_devices())
        for path in list(self.inputs):
            if path not in current:
                self.forget(path)
        for path in current:
            if path in self.inputs:
                continue
            try:
                d = evdev.InputDevice(path)
            except OSError:
                continue
            if d.info.vendor == ESP_VID or (self.args.only and d.name not in self.args.only):
                d.close()
                continue
            kind = classify(d)
            if kind is None:
                d.close()
                continue
            if kind == "keyboard":
                tr = None
            elif kind == "mouse":
                stick = e.INPUT_PROP_POINTING_STICK in d.input_props()
                tr = PointerTranslator(self, self.buttons, button_scroll=stick and not self.args.no_button_scroll,
                                       scroll_units=self.args.stick_scroll_units)
            else:
                ax = dict(d.capabilities()[e.EV_ABS])
                tr = TouchpadTranslator(self, self.buttons, ax[e.ABS_X].resolution or 40,
                                        ax[e.ABS_Y].resolution or 40, speed=self.args.touchpad_speed,
                                        natural=not self.args.no_natural_scroll)
            self.inputs[path] = (d, kind, tr)
            extra = " (中ボタン+移動でスクロール)" if getattr(tr, "button_scroll", False) else ""
            print(f"input: {kind:8} {path} {d.name}{extra}", flush=True)
            if self.remote:
                self.grab(path)

    def forget(self, path: str) -> None:
        d, _, _ = self.inputs.pop(path)
        self.grabbed.discard(path)
        try:
            d.close()
        except OSError:
            pass

    def grab(self, path: str) -> None:
        d = self.inputs[path][0]
        try:
            d.grab()
            self.grabbed.add(path)
        except OSError:
            pass  # 他プロセス（keyd 等）が独占中。そちらの仮想デバイス経由で届く

    def ungrab_all(self) -> None:
        for path in list(self.grabbed):
            try:
                self.inputs[path][0].ungrab()
            except (OSError, KeyError):
                pass
        self.grabbed.clear()

    # --- mode -----------------------------------------------------------
    def set_remote(self, on: bool, reason: str = "") -> None:
        with self.lock:
            if on == self.remote:
                return
            if on:
                if self.conn.dev is None:
                    self.conn.kick()
                    notify("ESP32 に接続していないためリモートに切り替えられません（接続を試みています）")
                    return
                self.kbd.clear()
                self.buttons.clear()
                self.remote = True
                for path in self.inputs:
                    self.grab(path)
                self.send_focus()
                notify("▶ リモート PC を操作中" + (f"（{reason}）" if reason else ""))
                if self.storage:
                    self.storage.request(True)
            else:
                self.remote = False
                self.ungrab_all()
                self.kbd.clear()
                self.buttons.clear()
                dev = self.conn.dev
                if dev:
                    try:
                        dev.release_all()
                    except (OSError, DeviceError):
                        pass
                self.send_focus()
                notify("◀ ローカル PC に戻りました" + (f"（{reason}）" if reason else ""))
                if self.storage and not self.stop:
                    self.storage.request(False)

    # --- Sink for translators --------------------------------------------
    def kbd_send(self) -> None:
        self.send(lambda d: d.kbd(self.kbd.report_mods(), self.kbd.report_keys()))

    def mouse_rel(self, buttons=0, dx=0, dy=0, wheel=0, pan=0) -> None:
        if self.remote:
            self.send(lambda d: d.mouse_rel(buttons, dx, dy, wheel, pan))

    # --- event loop -----------------------------------------------------
    def handle(self, path: str, ev) -> None:
        d, kind, tr = self.inputs[path]
        if kind == "keyboard" and ev.type == e.EV_KEY:
            taps = self.hotkey.feed(ev.code, ev.value, ev.timestamp())
            if self.clip_keys:
                combo = self.clip_keys.feed(ev.code, ev.value)
                if combo and self.clip:
                    (self.clip.push if combo == "push" else self.clip.pull)()
                if self.clip_keys.swallow(ev.code, ev.value) and self.remote:
                    return  # 組み合わせに使ったキーはリモートへ送らない（修飾キーは送ったまま）
            if self.remote:
                if self.kbd.apply(ev.code, ev.value):
                    self.kbd_send()
                if self.kbd.consumer_changed:
                    self.kbd.consumer_changed = False
                    self.send(lambda d: d.consumer(self.kbd.report_consumer()))
                if self.kbd.system_changed:
                    self.kbd.system_changed = False
                    self.send(lambda d: d.system(self.kbd.report_system()))
            if taps == 2:
                before = self.remote
                self.set_remote(not self.remote)
                self.switched = self.remote != before
            elif taps == 3 and self.switched and self.clip:
                # ダブルタップに続けてもう 1 回: 今まで操作していた側のクリップボードを切り替え先へ持っていく
                (self.clip.push if self.remote else self.clip.pull)()
            return
        if self.remote and tr is not None:
            tr.handle(ev)

    @staticmethod
    def warn_no_keyboard() -> None:
        import glob
        if glob.glob("/dev/input/event*") and not evdev.list_devices():
            print("警告: /dev/input/event* を開く権限がありません（input グループが現セッションに未反映）。\n"
                  "  再ログインするか sg input -c \"... -m remkm.agent\" で起動してください", flush=True)
        else:
            print("警告: キーボードが見つかりません。ホットキーで切り替えられません", flush=True)

    # --- text input from the terminal -------------------------------------
    def read_stdin(self) -> None:
        data = os.read(self.stdin_fd, 65536)
        if not data:  # EOF（Ctrl+D）。以後は読まない
            self.stdin_fd = None
            return
        self.stdin_buf += self.stdin_dec.decode(data)
        *lines, self.stdin_buf = self.stdin_buf.split("\n")
        for line in lines:
            self.type_line(line)

    def type_line(self, line: str) -> None:
        if self.remote:
            print("リモート操作中は文字列を送りません（ローカルに戻ってから入力してください）", flush=True)
            return
        try:
            strokes = line_to_strokes(line, self.args.remote_layout)
        except ValueError as ex:
            print(f"送信しません: キー入力できない文字があります: {ex}", flush=True)
            return
        if self.conn.dev is None:
            self.conn.kick()
            print("ESP32 に接続していないため送りません（接続を試みています）", flush=True)
            return
        with self.lock:
            for mods, key in strokes:
                self.send(lambda d: d.kbd(mods, [key]))
                time.sleep(TYPE_GAP_SEC)
                self.send(lambda d: d.kbd(0, []))
                time.sleep(TYPE_GAP_SEC)
                if self.conn.dev is None:
                    return
        print("→ Enter" if not line.strip("\r") else f"→ {len(strokes)} 文字", flush=True)

    def send_focus(self, target: int | None = None) -> None:
        if target is None:
            target = P.FOCUS_REMOTE if self.remote else P.FOCUS_LOCAL
        self.last_focus = time.monotonic()
        self.send(lambda d: d.focus(target))

    def keepalive(self) -> None:
        if self.remote and self.conn.dev and time.monotonic() - self.last_sent > KEEPALIVE_SEC:
            self.kbd_send()
        if self.conn.dev and time.monotonic() - self.last_focus > FOCUS_SEC:
            self.send_focus()

    def run(self) -> int:
        self.start_clip()
        self.conn.start()
        self.conn.wait_connected(1.0)  # UART ならすぐつながる（起動時の表示の順をそろえる）。BLE は待たずに進む
        self.rescan()
        if not any(kind == "keyboard" for _, kind, _ in self.inputs.values()):
            self.warn_no_keyboard()
        hk = self.args.hotkey
        print(f"ready. ホットキー: {hk} をダブルタップでリモート/ローカル切替（Ctrl+C で終了）", flush=True)
        if self.stdin_fd is not None:
            print(f"ローカルモード中: 1 行打って Enter でリモートに文字入力（Enter は送らない。空行で Enter。"
                  f"配列 {self.args.remote_layout}）", flush=True)
        next_scan = time.monotonic() + RESCAN_SEC
        while not self.stop:
            fds = {d.fd: path for path, (d, _, _) in self.inputs.items()}
            if self.stdin_fd is not None:
                fds[self.stdin_fd] = None
            try:
                r, _, _ = select.select(list(fds), [], [], 0.1)
            except (OSError, ValueError):
                r = []
                self.rescan()
            for fd in r:
                path = fds[fd]
                if path is None:
                    self.read_stdin()
                    continue
                try:
                    for ev in self.inputs[path][0].read():
                        self.handle(path, ev)
                except (OSError, KeyError):
                    if path in self.inputs:
                        print(f"input removed: {path}", flush=True)
                        self.forget(path)
            if self.dev_lost:  # 切断された（つなぎ直しは Connection が行う）
                self.dev_lost = False
                if self.remote:
                    self.set_remote(False, reason="デバイス切断")
            self.keepalive()
            now = time.monotonic()
            if now >= next_scan:
                next_scan = now + RESCAN_SEC
                self.rescan()
        return 0

    def shutdown(self) -> None:
        self.stop = True
        if self.remote:
            self.set_remote(False, reason="終了")  # 入力の独占を先に解く（同期を待つ間も手元で使えるように）
        self.ungrab_all()
        if self.storage:
            try:
                self.storage.finish(self.args.on_exit)
            except KeyboardInterrupt:
                print("終了時の同期を中断しました（次回起動時の同期で手元にそろいます）", flush=True)
        if self.clip:
            self.clip.stop()
        self.link.stop()  # 終了時の同期（リモートでの取り出し）の後で止める
        dev = self.conn.dev
        if dev:
            try:
                dev.focus(P.FOCUS_NONE)
                time.sleep(0.02)
            except (OSError, DeviceError):
                pass
        self.conn.stop()


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="remkm-agent")
    ap.add_argument("--port", help="シリアルポート / ble / ble:AA:BB:CC:DD:EE:FF（省略時は COM 優先、なければ BLE）")
    ap.add_argument("--hotkey", default="rightctrl", help="ダブルタップで切替えるキー（evdev 名, 例: rightctrl, scrolllock）。3 回タップで切替＋クリップボードを持っていく")
    ap.add_argument("--hotkey-window", type=float, default=0.4)
    ap.add_argument("--remote-os", choices=sorted(keymap.SPECIAL_COMBOS), default="native",
                    help="マイクミュート/表示切替キーの送り方: windows=Win+Alt+K/Win+P, linux=F20/Super+P, "
                         "native=HID System Control（0xA9/0xB5）のまま")
    ap.add_argument("--remote-layout", choices=keymap.LAYOUTS, default="jis",
                    help="端末から文字列を送るときのリモート PC のキー配列")
    ap.add_argument("--touchpad-speed", type=float, default=2.5)
    ap.add_argument("--no-natural-scroll", action="store_true", help="タッチパッドのスクロールを従来方向にする")
    ap.add_argument("--no-button-scroll", action="store_true", help="TrackPoint の中ボタンスクロールを無効化")
    ap.add_argument("--stick-scroll-units", type=float, default=12.0,
                    help="TrackPoint スクロール 1 段あたりの移動量（小さいほど速い）")
    ap.add_argument("--only", action="append", help="この名前の入力デバイスだけ使う（複数指定可）")
    ap.add_argument("--usb-mode", choices=list(P.USB_MODES),
                    help="USB 構成: off=キーボード・マウスのみ、on=+ストレージ、cdc=+仮想シリアル（クリップボード共有）。"
                         "ESP32 の電源を入れてから最初の接続で USB を始める（省略時 cdc）。その後は ESP32 の構成に合わせ、"
                         "指定が上のときだけ上げる（下げるには remkm.cli reset）",
                    default=None)
    ap.add_argument("--sync-dir", default=sync.default_dir(),
                    help="ストレージと同期する手元ディレクトリ（既定: $REMKM_DIR か ~/remkm-storage）")
    ap.add_argument("--no-sync", action="store_true",
                    help="ストレージを操作先に連動させない（media は remkm.cli media で手動切替）")
    ap.add_argument("--on-exit", choices=ON_EXIT_CHOICES, default="local",
                    help="終了時のストレージ: local=同期してリモートに見せない（既定）、remote=同期してリモートに見せる、"
                         "keep=同期せず今のまま")
    ap.add_argument("--clip", choices=clip.MODES, default="manual",
                    help="クリップボード共有（USB 構成 cdc とリモートのスクリプトが必要）: manual=ホットキーのときだけ（既定）、"
                         "auto=コピーするたびに相手へ、off=使わない")
    ap.add_argument("--clip-push-key", default="rightctrl+rightalt+c",
                    help="手元のクリップボードをリモートへ送るキー（evdev 名を + でつなぐ）")
    ap.add_argument("--clip-pull-key", default="rightctrl+rightalt+v",
                    help="リモートのクリップボードを手元へ持ってくるキー")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    agent = Agent(args)
    signal.signal(signal.SIGTERM, lambda *_: setattr(agent, "stop", True))
    try:
        return agent.run()
    except KeyboardInterrupt:
        return 0
    finally:
        agent.shutdown()


if __name__ == "__main__":
    sys.exit(main())
