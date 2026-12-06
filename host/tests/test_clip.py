"""クリップボード共有の状態（clip.py）と ClipShare（偽のデバイス・クリップボードで、ScriptLink の上で）。"""

import time

from remkm import clip as C
from remkm import protocol as P
from remkm import script as S
from remkm.clipboard import ClipShare
from remkm.scriptlink import ScriptLink
from test_script import FakeDev


def clip_msg(text, error=None):
    return S.Message("CLIP", "", None if error else C.encode_text(text), error)


def sends(actions):
    return [(a.cmd, a.args, a.body) for a in actions if isinstance(a, C.Send)]


def sets(actions):
    return [a.text for a in actions if isinstance(a, C.SetLocal)]


def notes(actions, quiet=None):
    return [a.msg for a in actions if isinstance(a, C.Notify) and (quiet is None or a.quiet == quiet)]


def clip_send(text):
    return [("CLIP", "", C.encode_text(text))]


# --- 本体 ---------------------------------------------------------------------
def test_encode_decode():
    assert C.encode_text("日本語\r\nと改行") == "日本語\nと改行".encode()  # CRLF は LF にそろえる
    assert C.decode_text("a\r\nb".encode()) == "a\nb"
    assert C.decode_text(b"\xff") == "\ufffd"
    assert len(C.encode_text("a" * C.MAX_TEXT)) == C.MAX_TEXT
    try:
        C.encode_text("a" * (C.MAX_TEXT + 1))
        assert False
    except ValueError as ex:
        assert "大きすぎ" in str(ex)


# --- ClipSession ----------------------------------------------------------------
def opened(mode):
    s = C.ClipSession(mode)
    assert sends(s.open()) == [("CLIP_MODE", mode, None)]
    return s


def test_not_connected():
    s = C.ClipSession("manual")
    assert sends(s.push("x")) == [] and notes(s.push("x"))
    assert sends(s.pull(0)) == []
    assert C.ClipSession("auto").local_changed("x") == []
    assert s.close() == []


def test_manual_push_always_sends():
    s = opened("manual")
    out = s.push("こんにちは")
    assert sends(out) == clip_send("こんにちは")
    assert out[0].done and not out[0].done.quiet  # 書き終えたら知らせる
    assert sends(s.push("こんにちは")) == clip_send("こんにちは")  # 同じ内容でもホットキーなら送る
    assert sends(s.push("")) == [] and notes(s.push(None), quiet=False)
    assert s.local_changed("other") == []  # manual は手元の変化では送らない
    out = s.push("a" * (C.MAX_TEXT + 1))
    assert sends(out) == [] and "大きすぎ" in notes(out)[0]


def test_manual_pull():
    s = opened("manual")
    # 頼んでいない CLIP は入れない
    assert sets(s.message(clip_msg("unsolicited"), 0)) == []
    assert sends(s.pull(10)) == [("CLIP_GET", "", None)]
    out = s.message(clip_msg("リモート\r\n2行目"), 11)
    assert sets(out) == ["リモート\n2行目"] and notes(out, quiet=False)
    # 1 回の CLIP_GET に 1 回だけ
    assert sets(s.message(clip_msg("again"), 11.5)) == []
    # 空なら手元を変えずに知らせる
    s.pull(20)
    out = s.message(clip_msg(""), 20.1)
    assert sets(out) == [] and "テキストがありません" in notes(out)[0]
    # 遅れて来た CLIP は入れない。タイムアウトを知らせる
    s.pull(30)
    assert notes(s.tick(30 + C.GET_TIMEOUT - 0.1)) == []
    assert "応答がありません" in notes(s.tick(30 + C.GET_TIMEOUT + 0.1))[0]
    assert s.tick(40) == []
    assert sets(s.message(clip_msg("late"), 34)) == []
    # 大きな CLIP が GET_TIMEOUT を超えて届き続けても（受け取っている途中の間は）待つ
    s.pull(40)
    t = 40.0
    for _ in range(10):
        t += 1.0
        assert s.tick(t, receiving=True) == []
    assert sets(s.message(clip_msg("big"), t + 1)) == ["big"]
    # 壊れた CLIP（検査値は通信の層が確かめる）
    s.pull(60)
    out = s.message(clip_msg("x", error="検査値が合いません（途中で化けた）"), 60.1)
    assert sets(out) == [] and "合いません" in notes(out)[0]
    # CLIP 以外は扱わない
    assert s.message(S.Message("OTHER"), 0) == []


def test_auto_loop_prevention():
    s = opened("auto")
    out = s.local_changed("A")
    assert sends(out) == clip_send("A") and out[0].done.quiet
    assert s.local_changed("A") == []  # 同じ内容は送らない
    # リモートから来たものを手元に入れる → 手元の変化として戻ってきても送り返さない
    assert sets(s.message(clip_msg("B"), 0)) == ["B"]
    assert s.local_changed("B") == []
    # リモートが同じものを送ってきても入れ直さない
    assert sets(s.message(clip_msg("B"), 0)) == []
    # CRLF と LF は同じ内容として扱う
    assert sets(s.message(clip_msg("x\r\ny"), 0)) == ["x\ny"]
    assert s.local_changed("x\ny") == []
    assert s.local_changed("") == [] and s.local_changed(None) == []
    # パスワードマネージャーの印があれば送らない
    out = s.local_changed("secret", ["text/plain", "x-kde-passwordManagerHint"])
    assert sends(out) == [] and notes(out, quiet=True)
    # auto でもホットキーの CLIP_GET は使える
    assert sends(s.pull(0)) == [("CLIP_GET", "", None)]
    assert sets(s.message(clip_msg("x\ny"), 0.1)) == ["x\ny"]  # 頼んだものは同じ内容でも入れる


def test_close_cancels_get():
    s = opened("manual")
    s.pull(0)
    s.close()
    assert sends(s.push("x")) == []
    s.open()
    assert sets(s.message(clip_msg("y"), 0.2)) == []  # 切断前の CLIP_GET は無効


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


def make(mode, board, dev=None):
    dev = dev or FakeDev()
    msgs = []
    link = ScriptLink(lambda: dev, msgs.append)
    cs = ClipShare(mode, board, link, msgs.append)
    return cs, link, dev, msgs


def stop(cs):
    cs.stop()
    cs.link.stop()


def body_lines(text, mid):
    return b"".join(S.encode_body(mid, "CLIP", "", C.encode_text(text)))


def test_clipshare_manual():
    board = FakeBoard("手元のテキスト")
    cs, link, dev, msgs = make("manual", board)
    try:
        cs.push()
        cs.wait_idle()
        assert "接続していません" in msgs[-1] and dev.take() == b""
        link.on_device_event(P.EVENT_CDC_STATE, b"\x01")
        cs.wait_idle()
        assert dev.take() == b"HELLO 2 clip\nCLIP_MODE manual\n"
        cs.push()
        cs.wait_idle()
        assert dev.take() == body_lines("手元のテキスト", 1)
        assert "送りました" in msgs[-1]
        cs.pull()
        cs.wait_idle()
        assert dev.take() == b"CLIP_GET\n"
        data = body_lines("リモートのテキスト", 9)
        link.on_device_event(P.EVENT_CDC, data[:7])  # 行が分かれて届く
        link.on_device_event(P.EVENT_CDC, data[7:])
        cs.wait_idle()
        assert board.set_calls == ["リモートのテキスト"]
        # リモートが閉じていた（NOT_OPEN）なら、送れなかったことだけ知らせる
        dev.open = False
        msgs.clear()
        cs.push()
        cs.wait_idle()
        assert len(msgs) == 1 and "接続していません" in msgs[0], msgs
        assert not cs.session.connected
        # ESP32 に再接続（PING の dtr=1）すると HELLO から
        dev.open = True
        link.connected(True)
        cs.wait_idle()
        assert dev.take() == b"HELLO 2 clip\nCLIP_MODE manual\n"
    finally:
        stop(cs)


def test_clipshare_auto():
    board = FakeBoard("before")
    cs, link, dev, msgs = make("auto", board)
    try:
        board.on_change()  # 接続前の変化は送らない
        link.connected(True)
        cs.wait_idle()
        dev.take()
        board.text = "copied"
        board.on_change()
        cs.wait_idle()
        assert dev.take() == body_lines("copied", 1)
        link.on_device_event(P.EVENT_CDC, body_lines("from remote", 1))
        cs.wait_idle()
        time.sleep(0.05)
        cs.wait_idle()
        assert board.text == "from remote"
        assert dev.take() == b""  # 自分で設定した内容は送り返さない
        link.disconnected()
        cs.wait_idle()
        board.text = "after"
        board.on_change()
        cs.wait_idle()
        assert dev.take() == b""
    finally:
        stop(cs)


def test_clipshare_pull_waits_for_big_body():
    """CLIP_GET の返事が GET_TIMEOUT を超えて届き続けても、届いている間は待つ。"""
    board = FakeBoard()
    cs, link, dev, msgs = make("manual", board)
    try:
        link.connected(True)
        cs.pull()
        cs.wait_idle()
        data = body_lines("x" * 100, 1)
        link.on_device_event(P.EVENT_CDC, data[:10])
        orig = C.GET_TIMEOUT
        C.GET_TIMEOUT = 0.3
        try:
            cs.session.get_deadline = time.monotonic() + 0.3
            time.sleep(0.8)
            assert not any("応答がありません" in m for m in msgs), msgs
            link.on_device_event(P.EVENT_CDC, data[10:])
            cs.wait_idle()
            assert board.set_calls == ["x" * 100]
        finally:
            C.GET_TIMEOUT = orig
    finally:
        stop(cs)
