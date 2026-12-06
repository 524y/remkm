"""Connection（接続・再接続のスレッド）を偽の Device で確かめる。"""

import threading
import time

from remkm.connection import Connection


class FakeDev:
    def __init__(self, on_event, on_disconnect, fail_ping=False):
        self.on_event = on_event
        self.on_disconnect = on_disconnect
        self.fail_ping = fail_ping
        self.closed = False

    def ping(self):
        if self.fail_ping:
            raise OSError("no response")
        return "status"

    def close(self):
        self.closed = True


def wait_for(cond, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.005)
    return cond()


class Harness:
    def __init__(self, plan=(), retry_sec=0.05, on_connected=None):
        """plan: 開くたびに使う動作（"ok" / "open_fail" / "ping_fail"）。尽きたら "ok"。"""
        self.plan = list(plan)
        self.opened: list[FakeDev] = []
        self.log: list[tuple] = []
        self.conn = Connection(self.open, on_connected or (lambda d, st: self.log.append(("up", d, st))),
                               lambda why: self.log.append(("down", why)),
                               lambda why: self.log.append(("err", why)), retry_sec=retry_sec)

    def open(self, on_event, on_disconnect):
        what = self.plan.pop(0) if self.plan else "ok"
        if what == "open_fail":
            raise RuntimeError("port not found")
        d = FakeDev(on_event, on_disconnect, fail_ping=what == "ping_fail")
        self.opened.append(d)
        return d

    def kinds(self):
        return [x[0] for x in self.log]


def test_connects_in_background():
    h = Harness()
    h.conn.start()
    try:
        assert h.conn.wait_connected(2.0) is h.opened[0]
        assert wait_for(lambda: h.kinds() == ["up"])
        assert h.log[0][2] == "status"
    finally:
        h.conn.stop()
    assert h.opened[0].closed and h.conn.dev is None


def test_retries_after_failures():
    h = Harness(["open_fail", "ping_fail", "ok"])
    h.conn.start()
    try:
        assert h.conn.wait_connected(2.0) is not None
        assert h.kinds() == ["err", "err", "up"]
        assert h.opened[0].closed  # PING が通らなかった方は閉じる
    finally:
        h.conn.stop()


def test_lost_reconnects_and_ignores_stale_reports():
    h = Harness()
    h.conn.start()
    try:
        first = h.conn.wait_connected(2.0)
        h.conn.lost(first, "write failed")
        assert wait_for(lambda: h.conn.dev is not None and h.conn.dev is not first)
        assert first.closed
        assert h.kinds() == ["up", "down", "up"] and h.log[1][1] == "write failed"
        h.conn.lost(first, "stale")  # 古い Device の失敗は今の接続に影響しない
        time.sleep(0.1)
        assert h.conn.dev is h.opened[1] and h.kinds() == ["up", "down", "up"]
    finally:
        h.conn.stop()


def test_rx_stop_triggers_reconnect():
    """Device の受信が止まった（on_disconnect）ときもつなぎ直す。"""
    h = Harness()
    h.conn.start()
    try:
        first = h.conn.wait_connected(2.0)
        first.on_disconnect("unplugged")
        assert wait_for(lambda: len(h.opened) == 2 and h.conn.dev is h.opened[1])
        assert ("down", "unplugged") in h.log
    finally:
        h.conn.stop()


def test_events_go_to_all_subscribers():
    h = Harness()
    got1, got2 = [], []
    h.conn.subscribe(lambda t, p: got1.append((t, p)))

    def bad(t, p):
        raise RuntimeError("boom")
    h.conn.subscribe(bad)
    h.conn.subscribe(lambda t, p: got2.append((t, p)))
    h.conn.start()
    try:
        d = h.conn.wait_connected(2.0)
        d.on_event(0x81, b"\x02")
        assert got1 == got2 == [(0x81, b"\x02")]
    finally:
        h.conn.stop()


def test_on_connected_failure_drops_and_retries():
    calls = []

    def on_connected(d, st):
        calls.append(d)
        if len(calls) == 1:
            raise OSError("ble_status failed")

    h = Harness(on_connected=on_connected)
    h.conn.start()
    try:
        assert wait_for(lambda: len(calls) == 2)
        assert h.opened[0].closed and h.conn.dev is h.opened[1]
    finally:
        h.conn.stop()


def test_kick_retries_immediately():
    h = Harness(["open_fail"], retry_sec=60)
    h.conn.start()
    try:
        assert wait_for(lambda: h.kinds() == ["err"])
        assert h.conn.wait_connected(0.1) is None
        h.conn.kick()
        assert h.conn.wait_connected(2.0) is not None
    finally:
        h.conn.stop()


def test_slow_open_does_not_block_callers():
    """接続に時間がかかっている間も dev / lost / kick はすぐ返る（入力のスレッドを止めない）。"""
    gate = threading.Event()
    h = Harness()
    real_open = h.open

    def slow_open(on_event, on_disconnect):
        gate.wait(2.0)
        return real_open(on_event, on_disconnect)

    h.conn.open_device = slow_open
    h.conn.start()
    try:
        t = time.monotonic()
        assert h.conn.dev is None
        h.conn.kick()
        h.conn.lost(None, "x")
        assert time.monotonic() - t < 0.05
        gate.set()
        assert h.conn.wait_connected(2.0) is not None
    finally:
        h.conn.stop()
