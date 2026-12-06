"""ESP32 との接続の管理（手元アプリ用）。

接続・再接続は専用のスレッドで行う。BLE の接続待ち（10 秒以上かかることがある）の間も、
入力のスレッドはホットキーやキー入力を処理し続けられる。

Device を作り直す・閉じるのはこのスレッドだけ。他のスレッドは `dev` で今の Device（なければ None）を
受け取って使い、失敗したら `lost(dev, 理由)` で知らせる（別の Device に替わっていれば無視される）。
閉じた Device を使うと DeviceError（DeviceClosed）になるので、取り出した後に切れても壊れない。

イベント（EVENT_*）は `subscribe` で登録した関数へ、Device の受信スレッドから配る。
"""

from __future__ import annotations

import threading
import time
import traceback
from typing import Callable

from .device import Device, Status

RETRY_SEC = 3.0  # 接続できなかったときの再試行間隔


class Connection:
    """open_device(on_event, on_disconnect) -> Device: Device を開く関数（ポートの選び方は呼び出し側）。

    on_connected(dev, status): 接続して PING が通った直後に、このスレッドから呼ぶ。`dev` はもう使える。
      例外を投げたら接続は失敗として扱う（閉じて再試行）。
    on_disconnected(理由): 使えていた Device を閉じた後に、このスレッドから呼ぶ。
    on_error(理由): 接続できなかったとき（再試行の前）に呼ぶ。
    """

    def __init__(self, open_device: Callable[..., Device],
                 on_connected: Callable[[Device, Status], None] | None = None,
                 on_disconnected: Callable[[str], None] | None = None,
                 on_error: Callable[[str], None] | None = None,
                 retry_sec: float = RETRY_SEC):
        self.open_device = open_device
        self.on_connected = on_connected
        self.on_disconnected = on_disconnected
        self.on_error = on_error
        self.retry_sec = retry_sec
        self._dev: Device | None = None
        self._handlers: list[Callable[[int, bytes], None]] = []
        self._cv = threading.Condition()
        self._lost: tuple[Device, str] | None = None
        self._retry_at = 0.0
        self._stopping = False
        self._thread: threading.Thread | None = None

    # --- どのスレッドからでも -----------------------------------------------
    @property
    def dev(self) -> Device | None:
        return self._dev

    def subscribe(self, handler: Callable[[int, bytes], None]) -> None:
        """イベント（ftype, payload）を受け取る関数を登録する（Device の受信スレッドから呼ばれる）。"""
        self._handlers.append(handler)

    def lost(self, dev, why: str) -> None:
        """dev が使えなくなった（書き込み失敗・応答なし・受信停止）。今の Device なら閉じて再接続する。"""
        with self._cv:
            if dev is self._dev and dev is not None and self._lost is None:
                self._lost = (dev, why)
                self._cv.notify_all()

    def kick(self) -> None:
        """未接続なら、再試行の間隔を待たずにすぐ接続を試みる。"""
        with self._cv:
            self._retry_at = 0.0
            self._cv.notify_all()

    def wait_connected(self, timeout: float) -> Device | None:
        end = time.monotonic() + timeout
        with self._cv:
            while self._dev is None and not self._stopping:
                left = end - time.monotonic()
                if left <= 0:
                    break
                self._cv.wait(left)
            return self._dev

    # --- 起動・停止 -----------------------------------------------------------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="remkm-conn", daemon=True)
        self._thread.start()

    def attach(self, dev) -> None:
        """開いてある Device を使う（スレッドは動かさない。テスト・E2E 用）。"""
        dev.on_event = self._on_event
        self._dev = dev

    def stop(self, timeout: float = 5.0) -> None:
        """再接続をやめて Device を閉じる。"""
        with self._cv:
            self._stopping = True
            self._cv.notify_all()
        if self._thread:
            self._thread.join(timeout)
        dev, self._dev = self._dev, None
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass

    # --- 接続のスレッド ---------------------------------------------------------
    def _on_event(self, ftype: int, payload: bytes) -> None:
        for h in list(self._handlers):
            try:
                h(ftype, payload)
            except Exception:  # noqa: BLE001  1 つの失敗で他へ配るのを止めない
                traceback.print_exc()

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._stopping and self._lost is None and \
                        (self._dev is not None or time.monotonic() < self._retry_at):
                    timeout = None if self._dev is not None else self._retry_at - time.monotonic()
                    self._cv.wait(timeout)
                if self._stopping:
                    return
                lost, self._lost = self._lost, None
            if lost is not None:
                self._drop(lost[1])
                continue  # すぐにつなぎ直す
            self._connect()

    def _drop(self, why: str) -> None:
        dev = self._dev
        with self._cv:
            self._dev = None
        if dev is not None:
            try:
                dev.close()
            except Exception:  # noqa: BLE001
                pass
        if self.on_disconnected:
            try:
                self.on_disconnected(why)
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _connect(self) -> None:
        dev = None
        try:
            dev = self.open_device(on_event=self._on_event,
                                   on_disconnect=lambda why: self.lost(dev, why))
            st = dev.ping()
        except Exception as ex:  # noqa: BLE001
            if dev is not None:
                dev.close()
            self._failed(str(ex) or type(ex).__name__)
            return
        with self._cv:
            if self._stopping:
                dev.close()
                return
            self._dev = dev
            self._cv.notify_all()
        try:
            if self.on_connected:
                self.on_connected(dev, st)
        except Exception as ex:  # noqa: BLE001
            self._drop(f"接続直後の処理に失敗: {ex}")
            self._failed(str(ex) or type(ex).__name__)

    def _failed(self, why: str) -> None:
        with self._cv:
            self._retry_at = time.monotonic() + self.retry_sec
        if self.on_error:
            self.on_error(why)
