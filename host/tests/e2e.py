"""実機 E2E テスト（ESP32 のネイティブ USB をこの PC に接続した状態で実行）。

ESP32 が作る入力デバイスを EVIOCGRAB で独占して読み、送った操作と一致するか照合する。
独占するのでデスクトップには入力されない（keyd 等に掴まれているデバイスはスキップ）。

  sg input -c ".venv/bin/python host/tests/e2e.py"              # COM（UART）経由
  sg input -c ".venv/bin/python host/tests/e2e.py --port ble"   # BLE 経由（remkm.cli pair 済みで）

最初に ESP32 をリセットし、USB 構成を off → on → cdc と上げる（--no-reset で省く）。その後の試験は cdc で行う。
"""

from __future__ import annotations

import argparse
import glob
import os
import select
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import evdev  # noqa: E402
from evdev import ecodes as e  # noqa: E402

from remkm import keymap  # noqa: E402
from remkm import sync  # noqa: E402
from remkm import winscript  # noqa: E402
from remkm import protocol as P  # noqa: E402
from remkm.device import CH343_ID_GLOB, Device, DeviceError, is_ble_port, reset_device, wait_ready  # noqa: E402

UART: str | None = None  # COM（CH343）のポート。ESP32 を 2 台つないでいるときは --uart で選ぶ

VID = 0x303A
results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}  {detail}")


def find_inputs() -> dict[str, evdev.InputDevice]:
    """ESP32 が作る入力デバイスを役割ごとに: keyboard / mouse / abs / consumer"""
    out = {}
    for path in evdev.list_devices():
        d = evdev.InputDevice(path)
        if d.info.vendor != VID:
            continue
        caps = d.capabilities()
        keys, rels = set(caps.get(e.EV_KEY, [])), set(caps.get(e.EV_REL, []))
        absc = {c for c, _ in caps.get(e.EV_ABS, [])}
        if e.KEY_A in keys:
            out["keyboard"] = d
        elif e.REL_X in rels:
            out["mouse"] = d
        elif e.ABS_X in absc:
            out["abs"] = d
        elif e.KEY_VOLUMEUP in keys:
            out["consumer"] = d
        elif e.KEY_MICMUTE in keys:
            out["system"] = d
    # USB 構成 cdc（HID が 1 インターフェース）では、Linux は Consumer / System Control をキーボードと同じデバイスにまとめる
    kbd = out.get("keyboard")
    if kbd is not None:
        keys = set(kbd.capabilities().get(e.EV_KEY, []))
        if "consumer" not in out and e.KEY_VOLUMEUP in keys:
            out["consumer"] = kbd
        if "system" not in out and e.KEY_MICMUTE in keys:
            out["system"] = kbd
    return out


def drain(dev: evdev.InputDevice, timeout: float = 0.3) -> list:
    evs = []
    end = time.time() + timeout
    while True:
        r, _, _ = select.select([dev.fd], [], [], max(0, end - time.time()))
        if not r:
            return evs
        evs += [ev for ev in dev.read() if ev.type != e.EV_SYN and ev.type != e.EV_MSC]


class Collector:
    """evdev のバッファあふれを避けるため、別スレッドで読み続ける。"""

    def __init__(self, dev: evdev.InputDevice):
        self.dev, self.evs, self._stop = dev, [], False
        self._t = threading.Thread(target=self._run, daemon=True)
        self._t.start()

    def _run(self):
        while not self._stop:
            if select.select([self.dev.fd], [], [], 0.05)[0]:
                self.evs += [ev for ev in self.dev.read() if ev.type not in (e.EV_SYN, e.EV_MSC)]

    def stop(self, settle: float = 0.3) -> list:
        time.sleep(settle)
        self._stop = True
        self._t.join()
        return self.evs


def test_keyboard(dev: Device, kbd: evdev.InputDevice | None) -> None:
    print("[keyboard]")
    if kbd is None:
        check("keyboard grab", False, "キーボードを独占できない（keyd の [ids] で 303a:4a10/4a11/4a12 を除外してください）")
        return
    drain(kbd, 0.1)
    text = "Hello, remkm! The quick brown fox jumps over the lazy dog. 1234567890"
    col = Collector(kbd)
    for mods, key in keymap.text_to_strokes(text):
        dev.kbd(mods, [key]); time.sleep(0.004)
        dev.kbd(0, []); time.sleep(0.004)
    evs = col.stop(0.5)
    downs = [ev.code for ev in evs if ev.type == e.EV_KEY and ev.value == 1]
    expected = []
    for mods, key in keymap.text_to_strokes(text):
        if mods & keymap.MOD_LSHIFT:
            expected.append(e.KEY_LEFTSHIFT)
        expected.append(keymap.HID_TO_EV[key])
    check("type text", downs == expected, f"{len(downs)}/{len(expected)} key-downs")

    # JIS 固有キー
    jis = [0x87, 0x88, 0x89, 0x8A, 0x8B]
    for k in jis:
        dev.kbd(0, [k]); time.sleep(0.01); dev.kbd(0, []); time.sleep(0.01)
    downs = [ev.code for ev in drain(kbd, 0.3) if ev.type == e.EV_KEY and ev.value == 1]
    check("JIS keys", downs == [keymap.HID_TO_EV[k] for k in jis], str([e.KEY[c] for c in downs]))

    # 6 キー同時押し
    keys = [0x04, 0x05, 0x06, 0x07, 0x08, 0x09]
    dev.kbd(keymap.MOD_LCTRL, keys); time.sleep(0.05); dev.kbd(0, [])
    evs = drain(kbd, 0.3)
    downs = {ev.code for ev in evs if ev.type == e.EV_KEY and ev.value == 1}
    check("6KRO + modifier", downs == {e.KEY_LEFTCTRL, *[keymap.HID_TO_EV[k] for k in keys]})

    # キープアライブ: 押したまま沈黙 → 1 秒で解放されるか
    dev.kbd(0, [0x04])
    t0 = time.time()
    evs = drain(kbd, 1.8)
    ups = [ev for ev in evs if ev.type == e.EV_KEY and ev.code == e.KEY_A and ev.value == 0]
    dt = (ups[0].timestamp() - t0) if ups else None
    check("keepalive auto-release", bool(ups) and 0.9 < dt < 1.5, f"released after {dt:.2f}s" if dt else "not released")

    # LED（CapsLock）を書き込んで EVENT_LED が返るか
    leds = []
    dev.on_event = lambda t, p: leds.append(p[0]) if t == 0x81 else None
    kbd.set_led(e.LED_CAPSL, 1); time.sleep(0.2)
    kbd.set_led(e.LED_CAPSL, 0); time.sleep(0.2)
    dev.on_event = None
    check("LED report -> EVENT_LED", any(v & 0x02 for v in leds) and leds and not leds[-1] & 0x02, str(leds))


def test_mouse(dev: Device, mouse: evdev.InputDevice) -> None:
    print("[mouse rel]")
    drain(mouse, 0.1)
    for _ in range(10):
        dev.mouse_rel(0, 7, -3); time.sleep(0.002)
    evs = drain(mouse)
    sx = sum(ev.value for ev in evs if ev.type == e.EV_REL and ev.code == e.REL_X)
    sy = sum(ev.value for ev in evs if ev.type == e.EV_REL and ev.code == e.REL_Y)
    check("relative move sum", (sx, sy) == (70, -30), f"({sx},{sy})")

    dev.mouse_rel(0, 1000, 0)
    evs = drain(mouse)
    sx = sum(ev.value for ev in evs if ev.type == e.EV_REL and ev.code == e.REL_X)
    check("large move", sx == 1000, str(sx))

    dev.mouse_rel(0, 0, 0, wheel=-2, pan=3)
    evs = drain(mouse)
    w = sum(ev.value for ev in evs if ev.type == e.EV_REL and ev.code == e.REL_WHEEL)
    h = sum(ev.value for ev in evs if ev.type == e.EV_REL and ev.code == e.REL_HWHEEL)
    check("wheel / pan", (w, h) == (-2, 3), f"wheel={w} pan={h}")

    dev.mouse_rel(0b001); time.sleep(0.02); dev.mouse_rel(0)
    dev.mouse_rel(0b100); time.sleep(0.02); dev.mouse_rel(0)
    evs = drain(mouse)
    btn = [(ev.code, ev.value) for ev in evs if ev.type == e.EV_KEY]
    check("buttons", btn == [(e.BTN_LEFT, 1), (e.BTN_LEFT, 0), (e.BTN_MIDDLE, 1), (e.BTN_MIDDLE, 0)], str(btn))


def test_abs(dev: Device, absdev: evdev.InputDevice) -> None:
    print("[mouse abs]")
    drain(absdev, 0.1)
    caps = absdev.capabilities().get(e.EV_ABS, [])
    rng = {code: info.max for code, info in caps}
    check("abs range", rng.get(e.ABS_X) == 32767 and rng.get(e.ABS_Y) == 32767, str(rng))
    pos = {}
    for x, y in [(100, 200), (16384, 16384), (32767, 0)]:
        dev.mouse_abs(0, x, y)
        for ev in drain(absdev, 0.15):
            if ev.type == e.EV_ABS:
                pos[ev.code] = ev.value
        check(f"abs ({x},{y})", (pos.get(e.ABS_X), pos.get(e.ABS_Y)) == (x, y), str(pos))


def test_consumer(dev: Device, cons: evdev.InputDevice | None) -> None:
    print("[consumer]")
    if cons is None:
        check("consumer device", False, "Consumer Control デバイスが見つからない")
        return
    drain(cons, 0.1)
    col = Collector(cons)
    for usage in (0xE9, 0xEA, 0xCD, 0xB5):  # vol+, vol-, play/pause, next
        dev.consumer([usage]); time.sleep(0.02)
        dev.consumer([]); time.sleep(0.02)
    dev.consumer([0xE9, 0xE2]); time.sleep(0.02); dev.consumer([])
    evs = col.stop(0.3)
    downs = [ev.code for ev in evs if ev.type == e.EV_KEY and ev.value == 1]
    ups = [ev.code for ev in evs if ev.type == e.EV_KEY and ev.value == 0]
    exp = [e.KEY_VOLUMEUP, e.KEY_VOLUMEDOWN, e.KEY_PLAYPAUSE, e.KEY_NEXTSONG]
    check("consumer keys", downs[:4] == exp and set(downs[4:]) == {e.KEY_VOLUMEUP, e.KEY_MUTE} and len(ups) == 6,
          str([e.KEY[c] for c in downs]))


def test_system(dev: Device, sysdev: evdev.InputDevice | None) -> None:
    print("[system control]")
    if sysdev is None:
        check("system control device", False, "System Control デバイスが見つからない")
        return
    drain(sysdev, 0.1)
    col = Collector(sysdev)
    for usage in (0xA9, 0xB5):
        dev.system([usage]); time.sleep(0.02)
        dev.system([]); time.sleep(0.02)
    dev.system([0x81]); time.sleep(0.02); dev.system([])  # 電源(0x81)はファームウェアが拒否する
    evs = col.stop(0.3)
    seq = [(ev.code, ev.value) for ev in evs if ev.type == e.EV_KEY]
    check("mic mute / display toggle", seq == [(e.KEY_MICMUTE, 1), (e.KEY_MICMUTE, 0),
                                               (e.KEY_SWITCHVIDEOMODE, 1), (e.KEY_SWITCHVIDEOMODE, 0)], str(seq))


def find_block() -> str | None:
    out = subprocess.run(["lsblk", "-ndo", "NAME,VENDOR,MODEL,TRAN"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "usb" in line and "TinyUSB" in line:
            return "/dev/" + line.split()[0]
    return None


def test_storage(dev: Device) -> None:
    print("[storage]")
    st = dev.ping()
    if not st.msc_enabled:
        check("msc enabled", False, "MSC が無効")
        return
    dev.media(False)
    check("media -> local", dev.ping().media_owner == 0)
    try:
        dev.fs_delete("e2e.txt")
    except DeviceError:
        pass
    payload = os.urandom(3000) + "日本語ログ\n".encode()
    dev.fs_write("e2e.bin", payload)
    dev.fs_write("e2e.txt", "remote から見えるか\n".encode())
    names = {ent.name: ent.size for ent in dev.fs_list()}
    check("write/list", names.get("e2e.bin") == len(payload), str(names))
    check("read back", dev.fs_read("e2e.bin") == payload)
    try:
        dev.fs_read("nope.txt")
        check("not found", False)
    except DeviceError as ex:
        check("not found", "NOT_FOUND" in str(ex), str(ex))

    dev.media(True)
    check("media -> remote", dev.ping().media_owner == 1)
    try:
        dev.fs_list()
        check("fs busy while remote", False)
    except DeviceError as ex:
        check("fs busy while remote", "BUSY" in str(ex))

    blk = find_block()
    check("block device present", blk is not None, str(blk))
    if blk:
        # リモート側（この PC）から生読みし、FAT 上にファイル名があるか
        time.sleep(1.0)
        try:
            with open(blk, "rb") as f:
                img = f.read(256 * 1024)
            check("remote sees file (raw)", "E2E".encode() in img or b"e2e" in img)
        except PermissionError:
            print("  SKIP  remote raw read (権限なし: disk グループ外)")


def test_pull_sync(dev: Device) -> None:
    print("[pull / sync]")
    if not dev.ping().msc_enabled:
        check("msc enabled", False, "MSC が無効")
        return
    dev.media(False)
    store = sync.DeviceStore(dev)
    marker0 = store.read_marker()  # 利用者の同期状態を壊さないよう最後に戻す
    big = os.urandom(1024 * 1024)
    dev.fs_write("e2e-big.bin", big)
    dev.fs_write("e2e-日本語.txt", "こんにちは\n".encode())
    dev.media(True)
    try:
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "e2e-big.bin"), "wb") as f:
                f.write(b"old")  # 上書きされること
            t0 = time.monotonic()
            res = sync.pull(dev, d)
            dt = time.monotonic() - t0
            got = open(os.path.join(d, "e2e-big.bin"), "rb").read()
            check("pull overwrite", got == big)
            check("pull utf-8 name", open(os.path.join(d, "e2e-日本語.txt"), "rb").read() == "こんにちは\n".encode())
            check("pull restores remote", dev.ping().media_owner == 1)
            print(f"  info  pull {res.nbytes / 1024:.0f} KiB in {dt:.1f}s ({res.nbytes / 1024 / dt:.0f} KiB/s)")
            sync.pull(dev, d, keep_local=True)
            check("pull --keep-local", dev.ping().media_owner == 0)

        # 圧縮転送（v3）: 縮むデータ・縮まないデータの往復
        dev.media(False)
        logtxt = b"".join(b"2026-12-05 12:00:%02d INFO e2e line %d ok\n" % (i % 60, i) for i in range(12000))
        for label, blob in (("log", logtxt), ("random", os.urandom(300_000))):
            t0 = time.monotonic()
            dev.fs_write("e2e-z.bin", blob)
            tw = time.monotonic() - t0
            t0 = time.monotonic()
            back = dev.fs_read("e2e-z.bin", len(blob))
            tr = time.monotonic() - t0
            check(f"compressed roundtrip ({label})", back == blob and dev.fs_read("e2e-z.bin") == blob)
            print(f"  info  {label} {len(blob) // 1024} KiB: write {len(blob) / 1024 / tw:.0f} KiB/s, "
                  f"read {len(blob) / 1024 / tr:.0f} KiB/s")
        dev.fs_delete("e2e-z.bin")
        dev.media(True)

        # 1 応答に入りきらない数のファイル（FS_LIST のページ分割）と更新日時
        dev.media(False)
        many = [f"e2e-many-{i:03d}-{'x' * 40}.txt" for i in range(60)]
        for n in many:
            dev.fs_write(n, n.encode())
        listed = {ent.name for ent in dev.fs_list()}
        check("list paging (60 long names)", set(many) <= listed, f"{len(set(many) & listed)}/60")
        for n in many:
            dev.fs_delete(n)
        t = 1_700_000_000
        store.write("e2e-local.txt", b"mtime", mtime=t)
        ent = {e.name: e for e in dev.fs_list()}["e2e-local.txt"]
        check("utime / list mtime", sync.from_fat(ent.mtime) == t, f"{sync.from_fat(ent.mtime)}")
        dev.fs_delete("e2e-local.txt")

        with tempfile.TemporaryDirectory() as d:
            loc = sync.LocalStore(d)
            with open(os.path.join(d, "e2e-local.txt"), "wb") as f:
                f.write(b"from local")
            dev.fs_write(sync.MARKER, b"e2e-unknown")
            r = sync.reconcile(store, loc, prefer="local")
            check("sync first (untrusted, union)", not r.trusted and "e2e-local.txt" in r.to_storage
                  and "e2e-big.bin" in r.to_local, r.summary())
            check("sync pushed", dev.fs_read("e2e-local.txt") == b"from local")
            # ストレージ側で削除・変更（リモートでの操作の代わり）
            dev.fs_delete("e2e-big.bin")
            dev.fs_write("e2e-local.txt", b"edited on remote")
            r = sync.reconcile(store, loc, prefer="storage")
            check("sync delete -> local", r.trusted and not os.path.exists(os.path.join(d, "e2e-big.bin")), r.summary())
            check("sync modify -> local", open(os.path.join(d, "e2e-local.txt"), "rb").read() == b"edited on remote")
            r = sync.reconcile(store, loc, prefer="storage")
            check("diff sync reads nothing", r.reads == 0 and not r.changed(), f"reads={r.reads} {r.summary()}")
            # 印が消えた（リセット相当）ら削除を反映しない
            dev.fs_delete(sync.MARKER)
            dev.fs_delete("e2e-local.txt")
            r = sync.reconcile(store, loc, prefer="storage")
            check("sync after reset keeps local", not r.trusted and "e2e-local.txt" in r.to_storage, r.summary())
    finally:
        dev.media(False)
        for n in ("e2e-big.bin", "e2e-日本語.txt", "e2e-local.txt"):
            try:
                dev.fs_delete(n)
            except DeviceError:
                pass
        if marker0:
            store.write_marker(marker0)
        else:
            try:
                dev.fs_delete(sync.MARKER)
            except DeviceError:
                pass
        dev.media(True)


def test_agent_storage(dev: Device) -> None:
    """手元アプリの連動同期（入力デバイスは掴まず、モード切替だけ行う）。"""
    print("[agent storage follower]")
    if not dev.ping().msc_enabled:
        check("msc enabled", False, "MSC が無効")
        return
    from remkm import agent as A
    A.notify = lambda msg: print(f"  note  {msg}")  # デスクトップ通知を出さない

    def settle(f, timeout=60.0):
        end = time.time() + timeout
        while time.time() < end:
            with f.cv:
                if not f.busy and f.target is None:
                    return True
            time.sleep(0.05)
        return False

    dev.media(False)
    store = sync.DeviceStore(dev)
    marker0 = store.read_marker()
    names = ("e2e-agent.txt", "e2e-agent2.txt")
    with tempfile.TemporaryDirectory() as d:
        ag = A.Agent(A.parse_args(["--sync-dir", d]))
        ag.conn.attach(dev)
        ag.storage = ag.new_storage()
        try:
            ag.storage.request(False)  # 起動時: ローカル
            check("start: sync + media local", settle(ag.storage) and dev.ping().media_owner == 0)
            with open(os.path.join(d, names[0]), "wb") as f:
                f.write(b"local edit")
            ag.set_remote(True)
            ok = settle(ag.storage)
            check("to remote: media remote", ok and dev.ping().media_owner == 1)
            ag.set_remote(False)
            ok = settle(ag.storage)
            check("to local: media local", ok and dev.ping().media_owner == 0)
            check("pushed while switching", dev.fs_read(names[0]) == b"local edit")
            # リモートで作ったつもりのファイル → 次にローカルへ戻ったとき手元へ
            dev.fs_write(names[1], b"from remote")
            ag.set_remote(True); settle(ag.storage)
            ag.set_remote(False); settle(ag.storage)
            check("pulled on return", os.path.exists(os.path.join(d, names[1])))
            # 素早い往復でも最後の向きにそろう
            for _ in range(3):
                ag.set_remote(True); ag.set_remote(False)
            ag.set_remote(True)
            check("rapid toggles end remote", settle(ag.storage) and dev.ping().media_owner == 1)
            # 終了時（--on-exit）: リモート操作中に終了 → 同期して local
            with open(os.path.join(d, names[0]), "wb") as f:
                f.write(b"edited before exit")
            ag.storage.finish("local")
            check("on-exit local: media local", dev.ping().media_owner == 0)
            check("on-exit local: synced", dev.fs_read(names[0]) == b"edited before exit")
            ag.storage = ag.new_storage()
            with open(os.path.join(d, names[0]), "wb") as f:
                f.write(b"edited before exit 2")
            ag.storage.finish("remote")
            check("on-exit remote: media remote", dev.ping().media_owner == 1)
            ag.storage = ag.new_storage()
            ag.storage.finish("keep")
            check("on-exit keep: media unchanged", dev.ping().media_owner == 1)
            dev.media(False)
            check("on-exit remote: synced", dev.fs_read(names[0]) == b"edited before exit 2")
            ag.remote = False
        finally:
            ag.storage.stop()
            dev.media(False)
            for n in names:
                try:
                    dev.fs_delete(n)
                except DeviceError:
                    pass
            if marker0:
                store.write_marker(marker0)
            else:
                try:
                    dev.fs_delete(sync.MARKER)
                except DeviceError:
                    pass
            dev.media(True)


CDC_ID_GLOB = "/dev/serial/by-id/usb-remkm_*-if02"  # USB 構成 cdc の CDC（制御インターフェース 2）


def test_cdc(dev: Device) -> None:
    """CDC の中継（リモート側の仮想シリアル＝この PC の ttyACM）と DTR の通知。"""
    print("[cdc]")
    import serial
    st = dev.ping()
    if st.usb_mode != P.USB_KM_MSC_CDC:
        check("usb mode cdc", False, f"USB 構成が cdc ではない（{P.USB_MODE_NAMES.get(st.usb_mode)}。remkm.cli msc cdc）")
        return
    ports = glob.glob(CDC_ID_GLOB)
    check("cdc tty present", len(ports) == 1, str(ports))
    if len(ports) != 1:
        return
    events: list[tuple[int, bytes]] = []
    dev.on_event = lambda t, p: events.append((t, p)) if t in (P.EVENT_CDC, P.EVENT_CDC_STATE) else None

    def wait_for(cond, timeout=2.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return cond()

    def states():
        return [p[0] for t, p in events if t == P.EVENT_CDC_STATE]

    def received():
        return b"".join(p for t, p in events if t == P.EVENT_CDC)

    try:
        check("closed: ping dtr=0", not st.cdc_dtr)
        try:
            dev.cdc_write(b"nobody")
            check("closed: CDC_WRITE は NOT_OPEN", False)
        except DeviceError as ex:
            check("closed: CDC_WRITE は NOT_OPEN", ex.status == P.ST_NOT_OPEN, str(ex))

        tty = serial.Serial(ports[0], timeout=0.05)  # 開くと DTR=1
        try:
            check("open: EVENT_CDC_STATE 1", wait_for(lambda: states()[-1:] == [1]), str(states()))
            check("open: ping dtr=1", dev.ping().cdc_dtr)
            tty.reset_input_buffer()

            # 手元 → リモート（0x00 を含む任意のバイト列）。リモートが読まないと止まる（tty のバッファが埋まる）ので並行して読む
            for n in (1, 1024, 50_000):
                data = os.urandom(n)
                got = bytearray()

                def read_n():
                    end = time.time() + 10
                    while len(got) < n and time.time() < end:
                        got.extend(tty.read(n - len(got)))

                th = threading.Thread(target=read_n)
                th.start()
                t0 = time.monotonic()
                dev.cdc_write(data)
                th.join()
                dt = time.monotonic() - t0
                check(f"local -> remote {n} B", bytes(got) == data, f"{len(got)}/{n}")
                if n >= 50_000:
                    print(f"  info  local -> remote {n / 1024 / dt:.0f} KiB/s")

            # リモート → 手元
            for n in (1, 1024, 50_000):
                events.clear()
                data = os.urandom(n)
                t0 = time.monotonic()
                tty.write(data)
                ok = wait_for(lambda: len(received()) >= n, 10)
                dt = time.monotonic() - t0
                check(f"remote -> local {n} B", ok and received() == data, f"{len(received())}/{n}")
                if n >= 50_000:
                    print(f"  info  remote -> local {n / 1024 / dt:.0f} KiB/s")

            # 双方向を同時に（行単位のやり取りの代わり）
            events.clear()
            up, down = os.urandom(20_000), os.urandom(20_000)
            got = bytearray()

            def reader():
                end = time.time() + 10
                while len(got) < len(down) and time.time() < end:
                    got.extend(tty.read(len(down) - len(got)))

            th = threading.Thread(target=reader)
            th.start()
            tty.write(up)
            dev.cdc_write(down)
            th.join()
            ok = wait_for(lambda: len(received()) >= len(up), 10)
            check("both directions at once", ok and received() == up and bytes(got) == down,
                  f"up {len(received())}/{len(up)} down {len(got)}/{len(down)}")
        finally:
            events.clear()
            tty.close()  # 閉じると DTR=0
        check("close: EVENT_CDC_STATE 0", wait_for(lambda: states()[-1:] == [0]), str(states()))
        check("close: ping dtr=0", not dev.ping().cdc_dtr)
        try:
            dev.cdc_write(b"stale")
            check("close: CDC_WRITE は NOT_OPEN", False)
        except DeviceError as ex:
            check("close: CDC_WRITE は NOT_OPEN", ex.status == P.ST_NOT_OPEN, str(ex))
        # 開き直すと、閉じている間のものは届かない
        with serial.Serial(ports[0], timeout=0.3) as tty:
            wait_for(lambda: dev.ping().cdc_dtr)
            dev.cdc_write(b"fresh")
            check("reopen: fresh data only", tty.read(100) == b"fresh")
    finally:
        dev.on_event = None


class MemBoard:
    """手元のクリップボードの代わり（利用者のクリップボードは触らない）。set すると実物と同じく変化を通知する。"""
    name = "memory"

    def __init__(self, text=None):
        self.text = text
        self.on_change = None

    def get(self):
        return self.text

    def types(self):
        return ["text/plain"]

    def set(self, text):
        self.text = text
        if self.on_change:
            self.on_change()

    def copy(self, text):  # 手元でコピーした
        self.text = text
        if self.on_change:
            self.on_change()

    def watch(self, on_change):
        self.on_change = on_change

        class W:
            name = "memory"

            def stop(self):
                pass
        return W()


MSC_ID_GLOB = "/dev/disk/by-id/usb-TinyUSB_*_Storage_*"


def msc_disk() -> str | None:
    """リモート（この PC）から見た ESP32 のストレージのブロックデバイス（/dev/sdX）。"""
    found = glob.glob(MSC_ID_GLOB)
    return os.path.realpath(found[0]) if len(found) == 1 else None


def msc_size() -> int:
    disk = msc_disk()
    try:
        with open(f"/sys/class/block/{os.path.basename(disk)}/size") as f:
            return int(f.read())
    except (OSError, TypeError, ValueError):
        return 0


def udisks_eject() -> str | None:
    """リモート側の「取り出し」（udisks の Drive.Eject → SCSI START STOP UNIT）。失敗なら理由。"""
    disk = msc_disk()
    if disk is None:
        return "disk not found"
    r = subprocess.run(["udisksctl", "info", "-b", disk], capture_output=True, text=True)
    drive = next((ln.split(":", 1)[1].strip().strip("'") for ln in r.stdout.splitlines()
                  if ln.strip().startswith("Drive:")), None)
    if not drive or drive == "/":
        return "drive not found"
    r = subprocess.run(["gdbus", "call", "--system", "--dest", "org.freedesktop.UDisks2", "--object-path", drive,
                        "--method", "org.freedesktop.UDisks2.Drive.Eject", "{}"], capture_output=True, text=True)
    return None if r.returncode == 0 else (r.stderr.strip() or "eject failed")[:200]


class FakeScript:
    """リモートのスクリプト（clip.ps1）の代わり: CDC の tty で行プロトコル（docs/script-protocol.md）を話す。
    CLIP_GET には今の text を CLIP で返す。"""

    def __init__(self, path: str, text: str = "", auto: bool = False, eject_fail: str | None = None):
        import serial
        from remkm import clip as C
        from remkm import script as S
        self.C = C
        self.S = S
        self.tty = serial.Serial(path, timeout=0.05)  # 開くと DTR=1
        self.text = text
        self.auto = auto
        self.eject_fail = eject_fail  # EJECT に EJECT_FAIL で答える（None なら udisks で本当に取り出す）
        self.eject_none = False  # EJECT に EJECT_NONE で答える（ドライブが見えていないふり）
        self.msgs: list[tuple[str, str]] = []
        self.reader = S.Reader()
        self.next_id = 1
        self.wlock = threading.Lock()
        self.stop = False
        self.th = threading.Thread(target=self._loop, daemon=True)
        self.th.start()

    def _loop(self):
        while not self.stop:
            try:
                data = self.tty.read(4096)
            except Exception:  # noqa: BLE001
                return
            for m in self.reader.feed(data):
                self.msgs.append((m.cmd, m.args))
                if m.cmd == "HELLO":
                    self.send(self.S.encode("HELLO", f"{self.S.PROTO_VER} clip eject"))
                elif m.cmd == "CLIP_GET":
                    self.send_clip(self.text)
                elif m.cmd == "CLIP" and m.body is not None:
                    self.text = self.C.decode_text(m.body)
                elif m.cmd == "EJECT" and self.eject_none:
                    self.send(self.S.encode("EJECT_NONE", "drive not found"))
                elif m.cmd == "EJECT":
                    why = self.eject_fail or udisks_eject()
                    if why:
                        self.send(self.S.encode("EJECT_FAIL", why))

    def send(self, data: bytes) -> None:
        with self.wlock:
            self.tty.write(data)

    def clip_lines(self, text: str) -> bytes:
        mid, self.next_id = self.next_id, self.next_id + 1
        return b"".join(self.S.encode_body(mid, "CLIP", "", self.C.encode_text(text)))

    def send_clip(self, text: str) -> None:
        self.send(self.clip_lines(text))

    def got(self, cmd: str) -> list[str]:
        return [a for c, a in self.msgs if c == cmd]

    def close(self):
        self.stop = True
        self.th.join(15)  # 送っている途中なら書き終えるまで（BLE で 200 KB は約 4 秒）
        self.tty.close()


def test_agent_clip(dev: Device) -> None:
    """クリップボード共有（手元アプリの ClipShare ⇔ ScriptLink ⇔ CDC ⇔ 偽スクリプト）。"""
    print("[agent clipboard]")
    st = dev.ping()
    ports = glob.glob(CDC_ID_GLOB)
    if st.usb_mode != P.USB_KM_MSC_CDC or len(ports) != 1:
        check("usb mode cdc", False, "USB 構成が cdc ではない（remkm.cli msc cdc）")
        return
    from evdev import InputEvent
    from remkm import agent as A
    from remkm import clip as C
    from remkm import script as S
    from remkm.clipboard import ClipShare
    notes: list[str] = []
    A.notify = lambda msg: (notes.append(msg), print(f"  note  {msg}"))

    def wait_for(cond, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.01)
        return cond()

    def start(mode, board):
        ag = A.Agent(A.parse_args(["--clip", mode]))
        ag.conn.attach(dev)
        ag.link.notify = A.notify
        ag.clip = ClipShare(mode, board, ag.link, A.notify)
        ag.link.connected(dev.ping().cdc_dtr)
        ag.clip.wait_idle()
        return ag

    def finish(ag):
        ag.clip.stop()
        ag.link.stop()

    def key(ag, code, value):
        ag.handle("kbd", InputEvent(0, 0, e.EV_KEY, code, value))

    # --- manual ---
    board = MemBoard("手元のテキスト\n2 行目")
    ag = start("manual", board)

    class NoInput:  # 掴む・放すだけの入力デバイスの代わり
        def grab(self): pass
        def ungrab(self): pass
        def close(self): pass
    ag.inputs["kbd"] = (NoInput(), "keyboard", None)
    script = None
    try:
        notes.clear()
        ag.clip.push()
        ag.clip.wait_idle()
        check("manual: not connected → 通知", any("接続していません" in n for n in notes), str(notes))
        script = FakeScript(ports[0], text="リモートのテキスト\n日本語")
        check("manual: HELLO / CLIP_MODE", wait_for(lambda: script.got("CLIP_MODE") == ["manual"])
              and script.got("HELLO") == [f"{S.PROTO_VER} eject clip"], str(script.msgs))
        check("HELLO from script: features", wait_for(lambda: ag.link.has("clip") and ag.link.has("eject")))
        # ホットキー（右 Ctrl＋右 Alt＋C）で手元 → リモート
        for code, v in ((e.KEY_RIGHTCTRL, 1), (e.KEY_RIGHTALT, 1), (e.KEY_C, 1), (e.KEY_C, 0),
                        (e.KEY_RIGHTALT, 0), (e.KEY_RIGHTCTRL, 0)):
            key(ag, code, v)
        check("manual: push (hotkey)", wait_for(lambda: script.text == "手元のテキスト\n2 行目"), repr(script.text))
        # 右 Ctrl＋右 Alt＋V でリモート → 手元（偽スクリプトの内容は push で上書きされているので設定し直す）
        script.text = "リモートのテキスト\n日本語"
        for code, v in ((e.KEY_RIGHTCTRL, 1), (e.KEY_RIGHTALT, 1), (e.KEY_V, 1), (e.KEY_V, 0),
                        (e.KEY_RIGHTALT, 0), (e.KEY_RIGHTCTRL, 0)):
            key(ag, code, v)
        check("manual: pull (hotkey)", wait_for(lambda: board.text == "リモートのテキスト\n日本語"), repr(board.text))
        # 右 Ctrl 3 回: 切り替えて、今まで操作していた側のクリップボードを持っていく
        # （リモートへ移ると 3 回目の右 Ctrl がリモートへ送られる。main で ESP32 のキーボードを掴んでいる）
        t = [10.0]

        def tap3():
            for _ in range(3):
                for v in (1, 0):
                    t[0] += 0.05
                    ag.handle("kbd", InputEvent(int(t[0]), int(t[0] % 1 * 1e6), e.EV_KEY, e.KEY_RIGHTCTRL, v))
        board.text = "持っていく（手元）"
        tap3()
        check("triple tap: to remote + push", ag.remote and wait_for(lambda: script.text == "持っていく（手元）"),
              repr(script.text))
        script.text = "持っていく（リモート）"
        tap3()
        check("triple tap: to local + pull", not ag.remote and wait_for(lambda: board.text == "持っていく（リモート）"),
              repr(board.text))
        script.text = "リモートのテキスト\n日本語"
        board.text = "リモートのテキスト\n日本語"
        # 頼んでいない CLIP は入れない
        script.send_clip("unsolicited")
        time.sleep(0.5)
        check("manual: unsolicited CLIP ignored", board.text == "リモートのテキスト\n日本語")
        # PING → PONG
        script.send(b"PING\n")
        check("PING → PONG", wait_for(lambda: script.got("PONG") == [""]), str(script.msgs[-3:]))
        # 大きめのテキスト（両方向）
        big = ("あいうえお abc\n" * 20000)[:200_000]
        board.text = big
        t0 = time.monotonic()
        ag.clip.push()
        ok = wait_for(lambda: script.text == big, 90)
        dt = time.monotonic() - t0
        check(f"push {len(big.encode()) // 1024} KiB", ok)
        wire = len(script.clip_lines(big))
        print(f"  info  push {wire / 1024 / dt:.0f} KiB/s（Base64 込み）")
        # 大きな本体を送っている間も、本体のないメッセージは先に届く（分割の合間に送る）
        board.text = "追い越し" + big[4:]
        n0 = len(script.got("CLIP"))
        ag.clip.push()
        time.sleep(0.2)
        t0 = time.monotonic()
        ag.link.send("E2E_NOOP")
        ok = wait_for(lambda: script.got("E2E_NOOP"), 10)
        dt_small = time.monotonic() - t0
        first = len(script.got("CLIP")) == n0
        wait_for(lambda: len(script.got("CLIP")) == n0 + 1, 90)
        check("small message overtakes big CLIP", ok and first, f"{dt_small:.2f}s")
        print(f"  info  overtake {dt_small:.2f}s")
        script.text = big[::-1]
        t0 = time.monotonic()
        ag.clip.pull()
        ok = wait_for(lambda: board.text == big[::-1], 90)
        dt = time.monotonic() - t0
        check(f"pull {len(big.encode()) // 1024} KiB", ok)
        print(f"  info  pull {wire / 1024 / dt:.0f} KiB/s（Base64 込み）")
        # 上限を超えるものは送らない
        notes.clear()
        n0 = len(script.got("CLIP"))
        board.text = "a" * (C.MAX_TEXT + 1)
        ag.clip.push()
        ag.clip.wait_idle()
        check("push too large → 送らず通知", any("大きすぎ" in n for n in notes) and len(script.got("CLIP")) == n0)
        # スクリプトが閉じると、送らずに通知
        script.close()
        script = None
        check("close: session disconnected", wait_for(lambda: not ag.clip.session.connected and not ag.link.is_open))
        notes.clear()
        board.text = "after close"
        ag.clip.push()
        ag.clip.wait_idle()
        check("close: push → 通知", any("接続していません" in n for n in notes), str(notes))
    finally:
        if script:
            script.close()
        finish(ag)
        dev.on_event = None

    # --- auto ---
    board = MemBoard("before")
    ag = start("auto", board)
    script = None
    try:
        script = FakeScript(ports[0], auto=True)
        check("auto: CLIP_MODE auto", wait_for(lambda: script.got("CLIP_MODE") == ["auto"]), str(script.msgs))
        board.copy("手元でコピー")
        check("auto: local → remote", wait_for(lambda: script.text == "手元でコピー"), repr(script.text))
        n0 = len(script.got("CLIP"))
        script.send_clip("リモートでコピー\r\nCRLF")
        check("auto: remote → local", wait_for(lambda: board.text == "リモートでコピー\nCRLF"), repr(board.text))
        time.sleep(0.5)
        ag.clip.wait_idle()
        check("auto: 送り返さない", len(script.got("CLIP")) == n0, str(script.got("CLIP")[n0:])[:80])
        board.copy("手元でコピー")  # 前に送った内容でも、間に別の内容を受け取っていれば送る
        check("auto: local → remote again", wait_for(lambda: len(script.got("CLIP")) == n0 + 1))
    finally:
        if script:
            script.close()
        finish(ag)
        dev.on_event = None


def test_agent_eject(dev: Device) -> None:
    """ローカルへ戻る前のリモートでの取り出し（EJECT → 偽スクリプトが udisks で取り出す → EVENT_MEDIA）。"""
    print("[agent eject before local]")
    st = dev.ping()
    ports = glob.glob(CDC_ID_GLOB)
    if st.usb_mode != P.USB_KM_MSC_CDC or len(ports) != 1 or msc_disk() is None:
        check("usb mode cdc + disk", False, "USB 構成が cdc ではない・ストレージが見えない")
        return
    from remkm import agent as A
    notes: list[str] = []
    A.notify = lambda msg: (notes.append(msg), print(f"  note  {msg}"))

    def wait_for(cond, timeout=10.0):
        end = time.time() + timeout
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.05)
        return cond()

    def settle(f, timeout=60.0):
        return wait_for(lambda: not f.busy and f.target is None, timeout)

    def to_remote(ag):
        ag.storage.request(True)
        # リモート（この PC のカーネル）がメディアを認識してから取り出す
        return settle(ag.storage) and dev.ping().media_owner == 1 and wait_for(lambda: msc_size() > 0)

    dev.media(False)
    store = sync.DeviceStore(dev)
    marker0 = store.read_marker()
    name = "e2e-eject.txt"
    script = None
    with tempfile.TemporaryDirectory() as d:
        # --clip off: 取り出しはクリップボード共有と関係なく ScriptLink で頼む
        ag = A.Agent(A.parse_args(["--sync-dir", d, "-v", "--clip", "off"]))
        ag.conn.attach(dev)
        ag.link.notify = A.notify
        ag.storage = ag.new_storage()
        try:
            ag.storage.request(False)
            settle(ag.storage)
            # スクリプトなし: 今までどおり ESP32 側で local にする
            ok = to_remote(ag)
            ag.storage.request(False)
            check("no script: forced local", ok and settle(ag.storage) and dev.ping().media_owner == 0
                  and ag.storage.last_eject == "skip", str(ag.storage.last_eject))
            script = FakeScript(ports[0])
            ag.link.connected(dev.ping().cdc_dtr)
            check("script connected", wait_for(lambda: ag.link.has("eject")))
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"before eject")
            ok = to_remote(ag)
            ag.storage.request(False)
            ok = ok and settle(ag.storage)
            check("eject: EJECT → udisks → local", ok and script.got("EJECT") == [""]
                  and ag.storage.last_eject == "ok" and dev.ping().media_owner == 0, str(ag.storage.last_eject))
            check("eject: remote sees no media", wait_for(lambda: msc_size() == 0))
            check("eject: synced", dev.fs_read(name) == b"before eject")
            check("scripts placed (cdc), not in sync dir",
                  all(dev.fs_read(n) == winscript.load(n) for n in winscript.NAMES)
                  and not any(os.path.exists(os.path.join(d, n)) for n in winscript.NAMES))
            # EJECT_NONE（リモートにドライブが見えていない）: 待たずに ESP32 側で local にする
            ok = to_remote(ag)
            script.eject_none = True
            t = time.time()
            ag.storage.request(False)
            ok = ok and settle(ag.storage)
            check("EJECT_NONE: local without waiting", ok and ag.storage.last_eject == "none"
                  and dev.ping().media_owner == 0 and time.time() - t < A.EJECT_TIMEOUT, str(ag.storage.last_eject))
            script.eject_none = False
            # 取り出せない（ファイルを開いている）: リモートに見せたまま、同期しない
            ok = to_remote(ag)
            with open(os.path.join(d, name), "wb") as f:
                f.write(b"after fail")
            script.eject_fail = "file is open"
            notes.clear()
            ag.storage.request(False)
            ok = ok and settle(ag.storage)
            check("EJECT_FAIL: stays remote", ok and ag.storage.last_eject == "fail" and ag.storage.held
                  and dev.ping().media_owner == 1 and msc_size() > 0, str(ag.storage.last_eject))
            check("EJECT_FAIL: notified", any("file is open" in n for n in notes), str(notes))
            ag.storage.request(True)
            check("EJECT_FAIL: back to remote untouched", settle(ag.storage) and not ag.storage.held
                  and dev.ping().media_owner == 1)
            ag.storage.request(False)  # まだ開いている
            settle(ag.storage)
            script.eject_fail = None  # 閉じてから切り替え直す
            ag.storage.request(True)
            settle(ag.storage)
            ag.storage.request(False)
            ok = settle(ag.storage)
            check("retry after close: local + synced", ok and ag.storage.last_eject == "ok"
                  and dev.ping().media_owner == 0 and dev.fs_read(name) == b"after fail", str(ag.storage.last_eject))
            # 終了時（--on-exit local）も取り出してもらう
            ok = to_remote(ag)
            n0 = len(script.got("EJECT"))
            ag.storage.finish("local")
            check("on-exit local: ejected", ok and len(script.got("EJECT")) == n0 + 1
                  and ag.storage.last_eject == "ok" and dev.ping().media_owner == 0, str(ag.storage.last_eject))
        finally:
            if script:
                script.close()
            ag.storage.stop()
            ag.link.stop()
            dev.on_event = None
            dev.media(False)
            for n in (name, *winscript.NAMES):
                try:
                    dev.fs_delete(n)
                except DeviceError:
                    pass
            if marker0:
                store.write_marker(marker0)
            else:
                try:
                    dev.fs_delete(sync.MARKER)
                except DeviceError:
                    pass
            dev.media(True)


def usb_pids() -> set[int]:
    """この PC に見えている ESP32 の USB の PID（sysfs）。"""
    out = set()
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            with open(d) as f:
                if int(f.read(), 16) != VID:
                    continue
            with open(os.path.join(os.path.dirname(d), "idProduct")) as f:
                out.add(int(f.read(), 16))
        except (OSError, ValueError):
            pass
    return out


def wait_pids(want: set[int], timeout: float = 8.0) -> set[int]:
    end = time.monotonic() + timeout
    while (got := usb_pids()) != want and time.monotonic() < end:
        time.sleep(0.2)
    return got


def test_usb_modes() -> None:
    """リセット直後は USB を始めていない（JTAG も見えない）。MSC_ENABLE で off → on → cdc と上がり、下げる要求は無視される。
    リセットは CH343 で行うので COM がつながっているときだけ。終わると cdc。"""
    print("[usb modes]")
    if not glob.glob(CH343_ID_GLOB):
        print("  (COM がないので省略)")
        return
    reset_device(UART)
    time.sleep(1.5)
    with Device(UART) as dev:
        st = wait_ready(dev)
        check("reset: usb not started", st.usb_mode == P.USB_NONE and not st.usb_mounted, str(st))
        check("reset: nothing on USB", wait_pids(set(), 3) == set(), str(usb_pids()))
        for mode, pid in ((P.USB_KM, 0x4A10), (P.USB_KM_MSC, 0x4A11), (P.USB_KM_MSC_CDC, 0x4A12)):
            name = P.USB_MODE_NAMES[mode]
            got = dev.set_usb_mode(mode)
            check(f"{name}: mode", got == mode and dev.ping().usb_mode == mode, P.USB_MODE_NAMES.get(got))
            check(f"{name}: PID {pid:04X}", wait_pids({pid}) == {pid}, str([f"{p:04X}" for p in usb_pids()]))
        got = dev.set_usb_mode(P.USB_KM)
        check("off after cdc: stays cdc", got == P.USB_KM_MSC_CDC and dev.ping().usb_mode == P.USB_KM_MSC_CDC)
        time.sleep(1.0)
        check("off after cdc: still 4A12", usb_pids() == {0x4A12})


def wait_inputs(timeout: float = 10.0) -> dict[str, evdev.InputDevice]:
    """USB を始めた直後は入力デバイスが出てくるまで待つ（キーボード・マウス・絶対ポインタがそろうまで）。"""
    end = time.monotonic() + timeout
    while True:
        inputs = find_inputs()
        if {"keyboard", "mouse", "abs"} <= inputs.keys() and glob.glob(CDC_ID_GLOB) or time.monotonic() > end:
            return inputs
        time.sleep(0.3)


def test_link(dev: Device) -> None:
    """経路の応答時間と、BLE 使用時の UART 優先。"""
    print(f"[link: {dev.link}]")
    rtts = []
    for _ in range(20):
        t0 = time.perf_counter()
        dev.ping()
        rtts.append((time.perf_counter() - t0) * 1000)
    rtts.sort()
    print(f"  ping rtt: median {rtts[len(rtts) // 2]:.1f} ms, max {rtts[-1]:.1f} ms")
    b = dev.ble_status()
    print(f"  ble bonds {b.bonds}/{b.max_bonds}: {', '.join(b.bonded) or '-'}")
    check("ble: ボンドの一覧（v9）", b.max_bonds == 3 and len(b.bonded) == b.bonds <= b.max_bonds, str(b))
    if dev.link != "ble":
        try:  # ボンドのない相手を外そうとすると NOT_FOUND（ほかのボンドは消えない）
            dev.ble_unpair("02:00:00:00:00:01")
            check("ble: ボンドのない相手の BLE_UNPAIR は NOT_FOUND", False)
        except DeviceError as ex:
            check("ble: ボンドのない相手の BLE_UNPAIR は NOT_FOUND", ex.status == P.ST_NOT_FOUND, str(ex))
        check("ble: BLE_UNPAIR（相手指定）でほかのボンドは消えない", dev.ble_status().bonded == b.bonded)
        return
    print(f"  mtu={b.mtu} interval={b.conn_itvl_ms:g}ms")
    check("ble: secure link", b.connected and b.secure and b.req_link == P.LINK_BLE)
    check("ble: 接続中の相手がボンドの一覧にある", b.peer is not None and b.peer in b.bonded, str(b))
    try:
        dev.ble_pair()
        check("ble: BLE_PAIR は BLE から拒否", False)
    except DeviceError as ex:
        check("ble: BLE_PAIR は BLE から拒否", "DENIED" in str(ex), str(ex))  # v7 から UART 優先の BUSY より先
    if not glob.glob(CH343_ID_GLOB):
        return
    with Device(UART) as uart:  # UART でフレームを送ると、その後 3 秒は BLE からの操作を受け付けない
        uart.focus(P.FOCUS_NONE)
        time.sleep(0.1)
        try:
            dev.release_all()
            check("ble: UART 使用中は BUSY", False)
        except DeviceError as ex:
            check("ble: UART 使用中は BUSY", "BUSY" in str(ex), str(ex))
        check("ble: PING は UART 使用中でも可", dev.ping().proto_ver >= 8)
    time.sleep(3.2)
    dev.release_all()
    check("ble: UART が止まると BLE で操作できる", dev.ble_status().active_link == P.LINK_BLE)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", help="シリアルポート / ble（省略時は COM 優先）")
    ap.add_argument("--uart", help="COM（CH343）のポート（ESP32 を 2 台つないでいるときに、ネイティブ USB もつないだ方を選ぶ）")
    ap.add_argument("--no-reset", action="store_true", help="ESP32 をリセットしない（USB 構成の上げ方の試験を省く）")
    args = ap.parse_args()
    global UART
    UART = args.uart or (args.port if args.port and not is_ble_port(args.port) else None)
    args.port = args.port or UART
    if not args.no_reset:
        test_usb_modes()
    with Device(args.port) as dev:  # USB をまだ始めていなければ cdc で始める
        st = wait_ready(dev, 30)
        if st.usb_mode != P.USB_KM_MSC_CDC:
            print("usb:", P.USB_MODE_NAMES[dev.set_usb_mode(P.USB_KM_MSC_CDC)])
    inputs = wait_inputs()
    print("inputs:", {k: v.path for k, v in inputs.items()})
    grabbed = {}
    for role, d in inputs.items():
        if any(g is d for g in grabbed.values()):  # 同じデバイスが複数の役割を持つ（USB 構成 cdc）
            grabbed[role] = d
            continue
        try:
            d.grab()
            grabbed[role] = d
        except OSError:
            print(f"  ({role} {d.path} は他プロセスが使用中)")
    try:
        with Device(args.port) as dev:
            st0 = dev.ping()
            print("ping:", st0)
            test_link(dev)
            test_keyboard(dev, grabbed.get("keyboard"))
            test_consumer(dev, grabbed.get("consumer"))
            test_system(dev, grabbed.get("system"))
            if "mouse" in grabbed:
                test_mouse(dev, grabbed["mouse"])
            if "abs" in grabbed:
                test_abs(dev, grabbed["abs"])
            test_storage(dev)
            test_pull_sync(dev)
            test_agent_storage(dev)
            test_cdc(dev)
            test_agent_clip(dev)
            test_agent_eject(dev)
            dev.media(bool(st0.media_owner))  # 試験前の media に戻す
            dev.release_all()
    finally:
        for d in {id(d): d for d in grabbed.values()}.values():
            try:
                d.ungrab()
            except OSError:
                pass
    fails = [r for r in results if not r[1]]
    print(f"\n{len(results) - len(fails)}/{len(results)} passed")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
