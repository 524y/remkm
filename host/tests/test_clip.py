"""クリップボード共有のメッセージ・状態（clip.py）と ClipShare（偽のデバイス・クリップボードで）。"""

import base64
import threading
import time

import pytest

from remkm import clip as C
from remkm import protocol as P
from remkm.clipboard import ClipShare
from remkm.device import DeviceError


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def sends(actions):
    return b"".join(a.data for a in actions if isinstance(a, C.Send))


def sets(actions):
    return [a.text for a in actions if isinstance(a, C.SetLocal)]


def notes(actions, quiet=None):
    return [a.msg for a in actions if isinstance(a, C.Notify) and (quiet is None or a.quiet == quiet)]


# --- 行 -----------------------------------------------------------------------
def test_encode_decode_roundtrip():
    text = "日本語\nと改行\r\nと 空白\t"
    line = C.encode_clip(text)
    assert line.endswith(b"\n") and line.startswith(b"CLIP ")
    line.decode("ascii")
    assert C.decode_clip(line[5:-1].decode()) == "日本語\nと改行\nと 空白\t"  # CRLF は LF にそろえる
    assert C.encode_clip("") == b"CLIP e3b0c44298fc1c14\n"  # 空のテキスト（SHA-256 の先頭 16 桁）
    assert C.decode_clip("e3b0c44298fc1c14") == ""
    # 検査値: 無い・合わない（Base64 として正しいまま化けた）
    with pytest.raises(ValueError, match="検査値がありません"):
        C.decode_clip(b64("abc"))
    good = C.encode_clip("abcdefgh")[5:-1].decode()
    s, _, b = good.partition(" ")
    with pytest.raises(ValueError, match="合いません"):
        C.decode_clip(f"{s} {b64('abcdefgX')}")
    assert C.decode_clip(f"{s.upper()} {b}") == "abcdefgh"
    with pytest.raises(ValueError):
        C.decode_clip("0123456789abcdef あ")
    with pytest.raises(ValueError):
        C.decode_clip("0123456789abcdef abc")  # パディングが足りない
    with pytest.raises(ValueError):
        C.encode_clip("a" * (C.MAX_TEXT + 1))
    assert len(C.encode_clip("a" * C.MAX_TEXT)) < C.MAX_LINE


def test_line_reader_split_and_limits():
    r = C.LineReader(max_line=16)
    assert r.feed(b"HEL") == []
    assert r.feed(b"LO 1\r\nPI") == [("HELLO", "1")]
    assert r.feed(b"NG\n\nGET\n") == [("PING", ""), ("GET", "")]
    # 長すぎる行は丸ごと捨て、次の行から読む
    assert r.feed(b"CLIP " + b"A" * 20) == []
    assert r.feed(b"AAAA\nPONG\n") == [("PONG", "")]
    assert r.dropped == 1
    # ASCII でない行は捨てる
    assert r.feed("CLIP あ\nPING\n".encode()) == [("PING", "")]
    r.feed(b"half")
    r.reset()
    assert r.feed(b"PONG\n") == [("PONG", "")]


# --- ClipSession ----------------------------------------------------------------
def opened(mode):
    s = C.ClipSession(mode)
    out = s.open()
    assert sends(out) == b"HELLO 1\nMODE " + mode.encode() + b"\n"
    return s


def test_not_connected():
    s = C.ClipSession("manual")
    assert sends(s.push("x")) == b"" and notes(s.push("x"))
    assert sends(s.pull(0)) == b""
    assert C.ClipSession("auto").local_changed("x") == []
    assert s.close() == []  # 開いていなければ通知しない


def test_manual_push_always_sends():
    s = opened("manual")
    out = s.push("こんにちは")
    assert sends(out) == C.encode_clip("こんにちは")
    assert notes(out, quiet=False)
    assert sends(s.push("こんにちは")) == C.encode_clip("こんにちは")  # 同じ内容でもホットキーなら送る
    assert sends(s.push("")) == b"" and notes(s.push(None), quiet=False)
    assert s.local_changed("other") == []  # manual は手元の変化では送らない
    out = s.push("a" * (C.MAX_TEXT + 1))
    assert sends(out) == b"" and "大きすぎ" in notes(out)[0]


def test_manual_pull():
    s = opened("manual")
    # 頼んでいない CLIP は入れない
    assert sets(s.feed(C.encode_clip("unsolicited"), 0)) == []
    assert sends(s.pull(10)) == b"GET\n"
    out = s.feed(C.encode_clip("リモート\r\n2行目"), 11)
    assert sets(out) == ["リモート\n2行目"] and notes(out, quiet=False)
    # 1 回の GET に 1 回だけ
    assert sets(s.feed(C.encode_clip("again"), 11.5)) == []
    # 空なら手元を変えずに知らせる
    s.pull(20)
    out = s.feed(C.encode_clip(""), 20.1)
    assert sets(out) == [] and "テキストがありません" in notes(out)[0]
    # 遅れて来た CLIP は入れない。タイムアウトを知らせる
    s.pull(30)
    assert notes(s.tick(30 + C.GET_TIMEOUT - 0.1)) == []
    assert "応答がありません" in notes(s.tick(30 + C.GET_TIMEOUT + 0.1))[0]
    assert s.tick(40) == []
    assert sets(s.feed(C.encode_clip("late"), 34)) == []
    # 大きな CLIP が GET_TIMEOUT を超えて届き続けても、頼んだものとして入れる
    s.pull(40)
    line = C.encode_clip("big")
    t = 40.0
    for i in range(len(line) - 1):
        t += 1.0
        s.feed(line[i:i + 1], t)
        assert s.tick(t) == []
    assert sets(s.feed(line[-1:], t + 1)) == ["big"]
    # 壊れた CLIP
    s.pull(50)
    assert "壊れて" in notes(s.feed(b"CLIP !!!\n", 50.1))[0]
    s.pull(60)
    line = bytearray(C.encode_clip("x" * 300))
    line[100] = ord("A") if line[100] != ord("A") else ord("B")  # Base64 として正しいまま化ける
    out = s.feed(bytes(line), 60.1)
    assert sets(out) == [] and "合いません" in notes(out)[0]


def test_auto_loop_prevention():
    s = opened("auto")
    assert sends(s.local_changed("A")) == C.encode_clip("A")
    assert s.local_changed("A") == []  # 同じ内容は送らない
    # リモートから来たものを手元に入れる → 手元の変化として戻ってきても送り返さない
    assert sets(s.feed(C.encode_clip("B"), 0)) == ["B"]
    assert s.local_changed("B") == []
    # リモートが同じものを送ってきても入れ直さない
    assert sets(s.feed(C.encode_clip("B"), 0)) == []
    # CRLF と LF は同じ内容として扱う
    assert sets(s.feed(C.encode_clip("x\r\ny"), 0)) == ["x\ny"]
    assert s.local_changed("x\ny") == []
    assert s.local_changed("") == [] and s.local_changed(None) == []
    # パスワードマネージャーの印があれば送らない
    out = s.local_changed("secret", ["text/plain", "x-kde-passwordManagerHint"])
    assert sends(out) == b"" and notes(out, quiet=True)
    # auto でもホットキーの GET は使える
    assert sends(s.pull(0)) == b"GET\n"
    assert sets(s.feed(C.encode_clip("x\ny"), 0.1)) == ["x\ny"]  # 頼んだものは同じ内容でも入れる


def test_messages():
    s = opened("manual")
    assert sends(s.feed(b"PING\n", 0)) == b"PONG\n"
    assert s.feed(b"PONG\nUNKNOWN x\n", 0) == []
    assert s.feed(b"HELLO 1\n", 0) == [] and s.remote_ver == 1
    assert "版が違います" in notes(s.feed(b"HELLO 2\n", 0))[0]
    assert "版が違います" in notes(s.feed(b"HELLO\n", 0))[0]
    assert s.feed(b"EJECT_FAIL file is open\n", 0) == [C.EjectFailed("file is open")]
    assert s.feed(b"EJECT_FAIL\n", 0) == [C.EjectFailed("理由不明")]
    assert s.feed(b"EJECT_NONE drive not found\n", 0) == [C.EjectFailed("drive not found", none=True)]
    # 切断で GET・読みかけの行を捨てる
    s.pull(0)
    s.feed(C.encode_clip("x")[:-1], 0)
    assert notes(s.close(), quiet=True)
    assert sends(s.push("x")) == b""
    s.open()
    assert s.feed(b"\nPING\n", 0.1)
    assert sets(s.feed(C.encode_clip("y"), 0.2)) == []  # 切断前の GET は無効


# --- ClipShare（作業スレッド） ---------------------------------------------------
class FakeBoard:
    name = "fake"

    def __init__(self, text=None, types=()):
        self.text = text
        self.type_list = list(types)
        self.set_calls = []
        self.on_change = None

    def get(self):
        return self.text

    def types(self):
        return self.type_list

    def set(self, text):
        self.set_calls.append(text)
        self.text = text
        if self.on_change:
            self.on_change()  # 実物と同じく、自分で設定しても変化として通知される

    def watch(self, on_change):
        self.on_change = on_change

        class W:
            name = "fake"

            def stop(self):
                pass
        return W()


class FakeDev:
    def __init__(self):
        self.written = bytearray()
        self.open = True
        self.lock = threading.Lock()

    def cdc_write(self, data):
        if not self.open:
            raise DeviceError("NOT_OPEN", P.ST_NOT_OPEN)
        with self.lock:
            self.written += data


def make(mode, board, dev):
    msgs = []
    cs = ClipShare(mode, board, lambda: dev, msgs.append)
    return cs, msgs


def test_clipshare_manual():
    board, dev = FakeBoard("手元のテキスト"), FakeDev()
    cs, msgs = make("manual", board, dev)
    try:
        cs.push()
        cs.wait_idle()
        assert "接続していません" in msgs[-1] and dev.written == b""
        cs.on_device_event(P.EVENT_CDC_STATE, b"\x01")
        cs.push()
        cs.wait_idle()
        assert bytes(dev.written) == b"HELLO 1\nMODE manual\n" + C.encode_clip("手元のテキスト")
        dev.written.clear()
        cs.pull()
        cs.wait_idle()
        assert bytes(dev.written) == b"GET\n"
        line = C.encode_clip("リモートのテキスト")
        cs.on_device_event(P.EVENT_CDC, line[:7])  # 行が分かれて届く
        cs.on_device_event(P.EVENT_CDC, line[7:])
        cs.wait_idle()
        assert board.set_calls == ["リモートのテキスト"]
        # リモートが閉じていた（NOT_OPEN）なら、送れなかったことだけ知らせる
        dev.open = False
        msgs.clear()
        cs.push()
        cs.wait_idle()
        assert len(msgs) == 1 and "接続していません" in msgs[0]
        assert not cs.session.connected
        # ESP32 に再接続（PING の dtr=1）すると HELLO から
        dev.open = True
        dev.written.clear()
        cs.connected(True)
        cs.wait_idle()
        assert bytes(dev.written).startswith(b"HELLO 1\n")
    finally:
        cs.stop()


def test_clipshare_auto():
    board, dev = FakeBoard("before"), FakeDev()
    cs, msgs = make("auto", board, dev)
    try:
        board.on_change()  # 接続前の変化は送らない
        cs.connected(True)
        cs.wait_idle()
        dev.written.clear()
        board.text = "copied"
        board.on_change()
        cs.wait_idle()
        assert bytes(dev.written) == C.encode_clip("copied")
        dev.written.clear()
        cs.on_device_event(P.EVENT_CDC, C.encode_clip("from remote"))
        cs.wait_idle()
        time.sleep(0.05)
        cs.wait_idle()
        assert board.text == "from remote"
        assert dev.written == b""  # 自分で設定した内容は送り返さない
        cs.disconnected()
        board.text = "after"
        board.on_change()
        cs.wait_idle()
        assert dev.written == b""
    finally:
        cs.stop()


def test_eject():
    s = C.ClipSession("manual")
    assert s.eject() == []  # スクリプトが接続していなければ送らない
    s.open()
    assert sends(s.eject()) == b"EJECT\n"
