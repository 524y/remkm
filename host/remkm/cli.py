"""remkm 確認用 CLI。

例:
  python -m remkm.cli ping
  python -m remkm.cli type "hello" [--layout jis|us]
  python -m remkm.cli move 100 50
  python -m remkm.cli abs 16384 16384
  python -m remkm.cli media local|remote
  python -m remkm.cli ls | put FILE [NAME] | get NAME [OUT] | rm NAME | format
  python -m remkm.cli pull [DIR] [--keep-local]   # 全ファイルを DIR（既定 ~/remkm-storage）へ上書きコピー
  python -m remkm.cli msc off|on|cdc  # USB を始める・構成を上げる（cdc: ストレージ＋仮想シリアル。下げるには reset）
  python -m remkm.cli cdc send [TEXT]  # リモートの仮想シリアルへ送る（TEXT 省略時は標準入力）
  python -m remkm.cli cdc cat          # リモートの仮想シリアルから届いたものを表示し続ける
  python -m remkm.cli focus local|remote|none [SEC]   # 基板 LED の表示確認（SEC 秒保持、既定 5）
  python -m remkm.cli log         # デバイスのログを表示し続ける
  python -m remkm.cli reset       # ESP32 をリセット（DTR パルス）
  python -m remkm.cli pair        # この PC を BLE でペアリング（ESP32 を手元 PC に USB(COM) でつないだ状態で）
  python -m remkm.cli unpair      # この PC のボンドを消す（手元 PC 側。COM がつながっていれば ESP32 側も）
  python -m remkm.cli unpair ADDR # ESP32 から別の手元 PC（BLE アドレス）のボンドを消す（COM 経由）
  python -m remkm.cli unpair --all  # ESP32 のボンドをすべて消す（COM 経由）
  python -m remkm.cli ble         # BLE の状態とボンド済みの手元 PC
  python -m remkm.cli --port ble ping   # BLE 経由で操作（--port 省略時は COM 優先、なければ BLE）
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from .device import Device
from . import keymap
from . import protocol as P
from . import sync
from . import winscript


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="remkm")
    ap.add_argument("--port", help="シリアルポート / ble / ble:AA:BB:CC:DD:EE:FF（省略時は COM 優先、なければ BLE）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ping")
    p = sub.add_parser("type"); p.add_argument("text")
    p.add_argument("--layout", choices=keymap.LAYOUTS, default="jis", help="リモート PC のキー配列")
    p = sub.add_parser("move"); p.add_argument("dx", type=int); p.add_argument("dy", type=int)
    p = sub.add_parser("abs"); p.add_argument("x", type=int); p.add_argument("y", type=int)
    p = sub.add_parser("click"); p.add_argument("button", type=int, nargs="?", default=1)
    p = sub.add_parser("media"); p.add_argument("owner", choices=["local", "remote"])
    sub.add_parser("ls")
    p = sub.add_parser("put"); p.add_argument("file"); p.add_argument("name", nargs="?")
    p = sub.add_parser("get"); p.add_argument("name"); p.add_argument("out", nargs="?")
    p = sub.add_parser("rm"); p.add_argument("name")
    sub.add_parser("format")
    p = sub.add_parser("pull", help="ストレージの全ファイルを DIR へコピー（media を一時的に local にする）")
    p.add_argument("dir", nargs="?", help=f"コピー先（既定: $REMKM_DIR か {sync.default_dir()}）")
    p.add_argument("--keep-local", action="store_true", help="終わっても media を remote に戻さない")
    p = sub.add_parser("focus"); p.add_argument("target", choices=["local", "remote", "none"])
    p.add_argument("sec", type=float, nargs="?", default=5.0)
    p = sub.add_parser("msc", help="USB を始める・構成を上げる: off=KM のみ / on=KM+ストレージ / cdc=KM+ストレージ+仮想シリアル"
                                   "（上げる方向にだけ変わる。下げるには reset）")
    p.add_argument("state", choices=list(P.USB_MODES))
    p = sub.add_parser("cdc", help="リモートの仮想シリアル（USB 構成が cdc のとき）")
    p.add_argument("action", choices=["send", "cat"])
    p.add_argument("text", nargs="?", help="send: 送る文字列（省略時は標準入力）")
    sub.add_parser("log")
    sub.add_parser("reset")
    sub.add_parser("pair", help="この PC を BLE でペアリング（COM 経由でパスキーを受け取り自動入力）")
    p = sub.add_parser("unpair", help="BLE のボンドを消す（省略時はこの PC のボンド）")
    p.add_argument("host", nargs="?", help="ESP32 から外す手元 PC の BLE アドレス（COM 経由）")
    p.add_argument("--all", action="store_true", help="ESP32 のボンドをすべて消す（COM 経由）")
    sub.add_parser("ble", help="BLE の状態とボンド済みの手元 PC")
    a = ap.parse_args(argv)

    if a.cmd == "reset":
        from .device import reset_device
        reset_device(a.port)
        return 0

    if a.cmd == "pair":
        return cmd_pair(a.port)
    if a.cmd == "unpair":
        return cmd_unpair(a.port, a.host, a.all)

    if a.cmd == "cdc":
        return cmd_cdc(a)

    owner_name = {0: "local", 1: "remote"}
    with Device(a.port, on_log=lambda s: print(f"[dev] {s}", file=sys.stderr)) as dev:
        if a.cmd in ("type", "move", "abs", "click") and dev.ping().usb_mode == P.USB_NONE:
            print("USB をまだ始めていません（手元アプリを起動するか remkm.cli msc off|on|cdc）", file=sys.stderr)
            return 1
        if a.cmd == "ping":
            s = dev.ping()
            print(f"fw={s.fw_ver} proto={s.proto_ver} usb_mounted={s.usb_mounted} leds=0x{s.leds:02x} "
                  f"msc={P.USB_MODE_NAMES.get(s.usb_mode, s.usb_mode)} media={owner_name.get(s.media_owner)} "
                  f"disk={s.disk_kib}KiB" + (f" cdc_open={s.cdc_dtr}" if s.usb_mode == P.USB_KM_MSC_CDC else ""))
        elif a.cmd == "type":
            for mods, key in keymap.text_to_strokes(a.text, a.layout):
                dev.kbd(mods, [key]); time.sleep(0.008)
                dev.kbd(0, []); time.sleep(0.008)
        elif a.cmd == "move":
            dev.mouse_rel(0, a.dx, a.dy)
        elif a.cmd == "abs":
            dev.mouse_abs(0, a.x, a.y)
        elif a.cmd == "click":
            b = 1 << (a.button - 1)
            dev.mouse_rel(b); time.sleep(0.03); dev.mouse_rel(0)
        elif a.cmd == "media":
            dev.media(a.owner == "remote")
        elif a.cmd == "ls":
            for ent in dev.fs_list():
                t = sync.from_fat(ent.mtime)
                ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-" * 19
                print(f"{ent.size:>10}  {ts}  {ent.name}")
        elif a.cmd == "put":
            with open(a.file, "rb") as f:
                dev.fs_write(a.name or os.path.basename(a.file), f.read())
        elif a.cmd == "get":
            data = dev.fs_read(a.name)
            if a.out:
                with open(a.out, "wb") as f:
                    f.write(data)
            else:
                sys.stdout.buffer.write(data)
        elif a.cmd == "rm":
            dev.fs_delete(a.name)
        elif a.cmd == "pull":
            directory = a.dir or sync.default_dir()
            t0 = time.monotonic()
            res = sync.pull(dev, directory, keep_local=a.keep_local, exclude=winscript.NAMES)
            dt = time.monotonic() - t0
            for name in res.copied:
                print(name)
            for name in res.skipped:
                print(f"skip (不正な名前): {name!r}", file=sys.stderr)
            print(f"{len(res.copied)} files, {res.nbytes} bytes -> {directory} "
                  f"({dt:.1f}s, {res.nbytes / 1024 / max(dt, 1e-3):.0f} KiB/s)", file=sys.stderr)
        elif a.cmd == "format":
            dev.fs_format()
        elif a.cmd == "focus":
            target = {"local": P.FOCUS_LOCAL, "remote": P.FOCUS_REMOTE, "none": P.FOCUS_NONE}[a.target]
            end = time.monotonic() + a.sec
            try:
                while time.monotonic() < end:  # ファームは 3 秒フレームが来ないと「手元アプリなし」に戻す
                    dev.focus(target)
                    time.sleep(1.0)
            except KeyboardInterrupt:
                pass
        elif a.cmd == "msc":
            mode = dev.set_usb_mode(P.USB_MODES[a.state])
            print(f"usb: {P.USB_MODE_NAMES.get(mode, mode)}"
                  + ("（下げるには reset）" if mode > P.USB_MODES[a.state] else ""))
        elif a.cmd == "ble":
            b = dev.ble_status()
            print(f"via={P.LINK_NAMES.get(b.req_link)} active={P.LINK_NAMES.get(b.active_link)} "
                  f"uart_active={b.uart_active} address={b.address}")
            print(f"connected={b.connected} secure={b.secure} bonds={b.bonds}/{b.max_bonds} pairing_left={b.pair_left}s"
                  + (f" mtu={b.mtu} interval={b.conn_itvl_ms:g}ms" if b.connected else ""))
            print_bonds(b)
        elif a.cmd == "log":
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
        time.sleep(0.05)  # 入力系フレームの送信完了待ち
    return 0


def cmd_cdc(a) -> int:
    from .device import DeviceError

    def on_event(ftype: int, payload: bytes) -> None:
        if a.action != "cat":
            return
        if ftype == P.EVENT_CDC:
            sys.stdout.buffer.write(payload)
            sys.stdout.buffer.flush()
        elif ftype == P.EVENT_CDC_STATE:
            state = "opened" if payload[:1] == b"\x01" else "closed"
            print(f"[cdc] {state} on remote", file=sys.stderr)

    with Device(a.port, on_log=lambda s: print(f"[dev] {s}", file=sys.stderr), on_event=on_event) as dev:
        st = dev.ping()
        if st.usb_mode != P.USB_KM_MSC_CDC:
            print("USB 構成が cdc ではありません（remkm.cli msc cdc で上げる）", file=sys.stderr)
            return 1
        if a.action == "send":
            data = a.text.encode() if a.text is not None else sys.stdin.buffer.read()
            try:
                dev.cdc_write(data)
            except DeviceError as ex:
                if ex.status == P.ST_NOT_OPEN:
                    print("リモートでポートが開かれていません（DTR=0）", file=sys.stderr)
                    return 1
                raise
        else:
            print(f"[cdc] {'opened' if st.cdc_dtr else 'closed'} on remote", file=sys.stderr)
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    return 0


def this_host() -> str | None:
    """この PC の Bluetooth アダプタのアドレス（BlueZ がなければ None）。"""
    from . import ble
    try:
        return ble.adapter_address()
    except Exception:  # noqa: BLE001
        return None


def print_bonds(b, host: str | None = None) -> None:
    """ESP32 にボンドしてある手元 PC の一覧。"""
    host = host or this_host()
    for a in b.bonded:
        notes = (["この PC"] if a == host else []) + (["接続中"] if a == b.peer else [])
        print(f"  bonded: {a}" + (f"（{'・'.join(notes)}）" if notes else ""))


def cmd_pair(port: str | None) -> int:
    from . import ble
    from .device import DeviceError, find_port, is_ble_port
    if is_ble_port(port):
        print("pair は COM（有線）経由でだけ行えます", file=sys.stderr)
        return 1
    host = ble.adapter_address()
    with Device(port or find_port()) as dev:
        b = dev.ble_status()
        addr = b.address
        try:
            passkey, window = dev.ble_pair(host)
        except DeviceError as ex:
            if ex.status != P.ST_NO_SPACE:
                raise
            print(f"ESP32 のボンドが上限（{b.max_bonds} 台）です。使わない手元 PC を "
                  f"`remkm.cli unpair ADDR` で外してから、もう一度実行してください:", file=sys.stderr)
            print_bonds(b, host)
            return 1
    print(f"ESP32 {addr} がペアリング受付中（{window} 秒）。手元 PC {host} からパスキーで接続します…", file=sys.stderr)
    ble.pair(addr, passkey)
    print(f"ペアリングしました: {addr}", file=sys.stderr)
    return 0


def cmd_unpair(port: str | None, target: str | None, all_: bool) -> int:
    """target も all_ もなければ、この PC のボンドを消す（手元 PC 側。COM がつながっていれば ESP32 側も）。
    target（別の手元 PC のアドレス）か all_ なら、COM 経由で ESP32 側のボンドを消す。"""
    from . import ble
    from .device import CH343_ID_GLOB, DeviceError, is_ble_port
    import glob
    com = not is_ble_port(port) and bool(port or glob.glob(CH343_ID_GLOB))
    if target or all_:
        if not com:
            print("ESP32 側のボンドは COM（有線）経由でだけ消せます", file=sys.stderr)
            return 1
        target = ble.norm_addr(target) if target else None
        with Device(port) as dev:
            esp = dev.ble_status().address
            try:
                dev.ble_unpair(target)
            except DeviceError as ex:
                if ex.status != P.ST_NOT_FOUND:
                    raise
                print(f"ESP32 {esp} に {target} のボンドはありません", file=sys.stderr)
                return 1
        print(f"ESP32 {esp} から" + (f" {target} の" if target else "すべての") + "ボンドを削除", file=sys.stderr)
        if (all_ or target == this_host()) and ble.remove(esp):
            print(f"この PC の {esp} のボンドを削除", file=sys.stderr)
        return 0
    if com:
        host = ble.adapter_address()
        with Device(port) as dev:
            esp = dev.ble_status().address
            try:
                dev.ble_unpair(host)
                print(f"ESP32 {esp} からこの PC（{host}）のボンドを削除", file=sys.stderr)
            except DeviceError as ex:
                if ex.status != P.ST_NOT_FOUND:
                    raise
                print(f"ESP32 {esp} にこの PC（{host}）のボンドはありません", file=sys.stderr)
        if ble.remove(esp):
            print(f"この PC の {esp} のボンドを削除", file=sys.stderr)
        return 0
    addrs = [ble.norm_addr(port[4:])] if port and port.startswith("ble:") else ble.find_paired()
    for addr in addrs:
        if ble.remove(addr):
            print(f"この PC の {addr} のボンドを削除", file=sys.stderr)
    print("COM が見つからないので ESP32 側のボンドはそのまま（この PC はもうつながらない。"
          "ESP32 の空きを戻すには、ほかの PC から COM 経由で `unpair ADDR`）", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
