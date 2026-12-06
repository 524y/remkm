from types import SimpleNamespace as NS

from evdev import ecodes as e

from remkm.translate import HotkeyDetector, KeyboardState, PointerTranslator, SharedButtons, TouchpadTranslator


def ev(t, c, v, ts=0.0):
    return NS(type=t, code=c, value=v, timestamp=lambda: ts)


class Sink:
    def __init__(self):
        self.out = []

    def mouse_rel(self, buttons=0, dx=0, dy=0, wheel=0, pan=0):
        self.out.append((buttons, dx, dy, wheel, pan))


def test_keyboard_state():
    k = KeyboardState()
    assert k.apply(e.KEY_LEFTSHIFT, 1) and k.mods == 0x02
    assert k.apply(e.KEY_A, 1) and k.keys == [0x04]
    assert not k.apply(e.KEY_A, 2)  # repeat は無視
    assert not k.apply(e.KEY_A, 1)
    assert k.apply(e.KEY_A, 0) and k.keys == []
    assert k.apply(e.KEY_LEFTSHIFT, 0) and k.mods == 0
    assert not k.apply(e.KEY_PROG1, 1)  # 未対応キー
    for c in (e.KEY_A, e.KEY_B, e.KEY_C, e.KEY_D, e.KEY_E, e.KEY_F, e.KEY_G):
        k.apply(c, 1)
    assert k.report_keys() == [0x01] * 6  # rollover
    k.apply(e.KEY_G, 0)
    assert k.report_keys() == [0x04, 0x05, 0x06, 0x07, 0x08, 0x09]


def test_jis_keys_mapped():
    k = KeyboardState()
    for c, u in ((e.KEY_RO, 0x87), (e.KEY_YEN, 0x89), (e.KEY_HENKAN, 0x8A), (e.KEY_MUHENKAN, 0x8B),
                 (e.KEY_KATAKANAHIRAGANA, 0x88), (e.KEY_ZENKAKUHANKAKU, 0x35)):
        k.clear()
        k.apply(c, 1)
        assert k.keys == [u]


def test_pointer_batches_on_syn():
    s, b = Sink(), SharedButtons()
    p = PointerTranslator(s, b)
    for x in (ev(e.EV_REL, e.REL_X, 3), ev(e.EV_REL, e.REL_Y, -2), ev(e.EV_REL, e.REL_WHEEL, 1)):
        p.handle(x)
    assert s.out == []
    p.handle(ev(e.EV_SYN, 0, 0))
    assert s.out == [(0, 3, -2, 1, 0)]
    p.handle(ev(e.EV_KEY, e.BTN_RIGHT, 1)); p.handle(ev(e.EV_SYN, 0, 0))
    p.handle(ev(e.EV_KEY, e.BTN_RIGHT, 0)); p.handle(ev(e.EV_SYN, 0, 0))
    assert s.out[1:] == [(2, 0, 0, 0, 0), (0, 0, 0, 0, 0)]


def test_shared_buttons_across_devices():
    b = SharedButtons()
    b.set(e.BTN_LEFT, 1); b.set(e.BTN_LEFT, 1)
    b.set(e.BTN_LEFT, 0)
    assert b.bits == 1
    b.set(e.BTN_LEFT, 0)
    assert b.bits == 0
    b.set(e.BTN_MIDDLE, 0)  # 押下なしの離し
    assert b.bits == 0


def _touch(tp, pts, fingers=e.BTN_TOOL_FINGER):
    tp.handle(ev(e.EV_KEY, e.BTN_TOUCH, 1)); tp.handle(ev(e.EV_KEY, fingers, 1))
    for x, y in pts:
        tp.handle(ev(e.EV_ABS, e.ABS_X, x)); tp.handle(ev(e.EV_ABS, e.ABS_Y, y)); tp.handle(ev(e.EV_SYN, 0, 0))
    tp.handle(ev(e.EV_KEY, e.BTN_TOUCH, 0)); tp.handle(ev(e.EV_KEY, fingers, 0)); tp.handle(ev(e.EV_SYN, 0, 0))


def test_touchpad_move_and_scroll():
    s, b = Sink(), SharedButtons()
    tp = TouchpadTranslator(s, b, res_x=40, res_y=40, speed=2.5, scroll_mm=3.0, natural=True)
    _touch(tp, [(1000, 1000), (1400, 1000)])  # 10mm 右
    assert sum(o[1] for o in s.out) == 100 and all(o[2] == 0 for o in s.out)
    s.out.clear()
    _touch(tp, [(1000, 1000), (1000, 1000 + 40 * 7)], fingers=e.BTN_TOOL_DOUBLETAP)  # 2 本指 7mm 下
    assert sum(o[3] for o in s.out) == 2 and sum(o[1] + o[2] for o in s.out) == 0  # natural: 上スクロール x2
    s.out.clear()
    tp2 = TouchpadTranslator(s, b, 40, 40, natural=False)
    _touch(tp2, [(1000, 1000), (1000, 1000 + 40 * 7)], fingers=e.BTN_TOOL_DOUBLETAP)
    assert sum(o[3] for o in s.out) == -2


def test_touchpad_click_two_finger_is_right():
    s, b = Sink(), SharedButtons()
    tp = TouchpadTranslator(s, b, 40, 40)
    tp.handle(ev(e.EV_KEY, e.BTN_TOUCH, 1)); tp.handle(ev(e.EV_KEY, e.BTN_TOOL_DOUBLETAP, 1))
    tp.handle(ev(e.EV_KEY, e.BTN_LEFT, 1)); tp.handle(ev(e.EV_SYN, 0, 0))
    tp.handle(ev(e.EV_KEY, e.BTN_LEFT, 0)); tp.handle(ev(e.EV_SYN, 0, 0))
    assert [o[0] for o in s.out] == [2, 0]


def test_hotkey_double_tap():
    h = HotkeyDetector(e.KEY_RIGHTCTRL, window=0.4)
    seq = [(1, 0.0), (0, 0.1), (1, 0.2), (0, 0.3)]
    assert [h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in seq] == [0, 0, 0, 2]
    # 3 回目は続けて 3、4 回目は新しい 1 回目（4・5 回目でまたダブルタップ）
    seq = [(1, 0.4), (0, 0.5), (1, 0.6), (0, 0.7), (1, 0.8), (0, 0.9)]
    assert [h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in seq] == [0, 3, 0, 0, 0, 2]
    # ダブルタップの後、間が空いた 3 回目は数えない
    h = HotkeyDetector(e.KEY_RIGHTCTRL, window=0.4)
    seq = [(1, 0.0), (0, 0.1), (1, 0.2), (0, 0.3), (1, 1.5), (0, 1.6)]
    assert [h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in seq] == [0, 0, 0, 2, 0, 0]
    # 間に他キー → 無効
    h = HotkeyDetector(e.KEY_RIGHTCTRL)
    for v, t in [(1, 0.0), (0, 0.1)]:
        h.feed(e.KEY_RIGHTCTRL, v, t)
    h.feed(e.KEY_C, 1, 0.15)
    assert not any(h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in [(1, 0.2), (0, 0.3)])
    # 長押し → 無効
    h = HotkeyDetector(e.KEY_RIGHTCTRL)
    assert not any(h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in [(1, 0.0), (0, 1.0), (1, 1.1), (0, 1.2)])
    # 間隔が空きすぎ → 無効
    h = HotkeyDetector(e.KEY_RIGHTCTRL)
    assert not any(h.feed(e.KEY_RIGHTCTRL, v, t) for v, t in [(1, 0.0), (0, 0.1), (1, 2.0), (0, 2.1)])


def test_trackpoint_button_scroll():
    s, b = Sink(), SharedButtons()
    p = PointerTranslator(s, b, button_scroll=True, scroll_units=10)
    p.handle(ev(e.EV_KEY, e.BTN_MIDDLE, 1)); p.handle(ev(e.EV_SYN, 0, 0))
    for _ in range(5):  # 下へ 5 x 5 = 25
        p.handle(ev(e.EV_REL, e.REL_Y, 5)); p.handle(ev(e.EV_SYN, 0, 0))
    p.handle(ev(e.EV_REL, e.REL_X, 12)); p.handle(ev(e.EV_SYN, 0, 0))
    p.handle(ev(e.EV_KEY, e.BTN_MIDDLE, 0)); p.handle(ev(e.EV_SYN, 0, 0))
    assert all(o[0] == 0 and o[1] == 0 and o[2] == 0 for o in s.out)  # ボタン・移動は出ない
    assert sum(o[3] for o in s.out) == -2 and sum(o[4] for o in s.out) == 1


def test_trackpoint_middle_click_without_move():
    s, b = Sink(), SharedButtons()
    p = PointerTranslator(s, b, button_scroll=True)
    p.handle(ev(e.EV_KEY, e.BTN_MIDDLE, 1)); p.handle(ev(e.EV_SYN, 0, 0))
    p.handle(ev(e.EV_REL, e.REL_X, 1)); p.handle(ev(e.EV_SYN, 0, 0))  # 微小な揺れは許容
    p.handle(ev(e.EV_KEY, e.BTN_MIDDLE, 0)); p.handle(ev(e.EV_SYN, 0, 0))
    assert [o[0] for o in s.out] == [4, 0]


def test_trackpoint_normal_move_and_left_button():
    s, b = Sink(), SharedButtons()
    p = PointerTranslator(s, b, button_scroll=True)
    p.handle(ev(e.EV_KEY, e.BTN_LEFT, 1)); p.handle(ev(e.EV_REL, e.REL_X, 4)); p.handle(ev(e.EV_SYN, 0, 0))
    p.handle(ev(e.EV_KEY, e.BTN_LEFT, 0)); p.handle(ev(e.EV_SYN, 0, 0))
    assert s.out == [(1, 4, 0, 0, 0), (0, 0, 0, 0, 0)]


def test_consumer_keys():
    k = KeyboardState()
    assert not k.apply(e.KEY_VOLUMEUP, 1) and k.consumer_changed and k.report_consumer() == [0xE9]
    k.consumer_changed = False
    k.apply(e.KEY_VOLUMEUP, 2)
    assert not k.consumer_changed
    k.apply(e.KEY_MUTE, 1)
    assert k.report_consumer() == [0xE9, 0xE2]
    k.apply(e.KEY_VOLUMEUP, 0); k.apply(e.KEY_MUTE, 0)
    assert k.report_consumer() == [] and not k.pressed()


def test_special_combo_keys():
    from remkm import keymap
    k = KeyboardState(combos=keymap.SPECIAL_COMBOS["windows"])
    assert k.apply(e.KEY_MICMUTE, 1)
    assert k.report_mods() == 0x08 | 0x04 and k.report_keys() == [0x0E]  # Win+Alt+K
    assert k.apply(e.KEY_MICMUTE, 0) and k.report_mods() == 0 and k.report_keys() == []
    k.apply(e.KEY_LEFTSHIFT, 1)
    k.apply(e.KEY_SWITCHVIDEOMODE, 1)
    assert k.report_mods() == 0x02 | 0x08 and k.report_keys() == [0x13]  # Shift+Win+P
    k.apply(e.KEY_SWITCHVIDEOMODE, 0)
    assert k.report_mods() == 0x02
    k = KeyboardState(combos=keymap.SPECIAL_COMBOS["linux"])
    k.apply(e.KEY_MICMUTE, 1)
    assert k.report_mods() == 0 and k.report_keys() == [0x6F]  # F20


def test_native_system_keys():
    from remkm import keymap
    k = KeyboardState(combos=keymap.SPECIAL_COMBOS["native"], system_map=keymap.SYSTEM_USAGE)
    assert not k.apply(e.KEY_MICMUTE, 1) and k.system_changed and k.report_system() == [0xA9]
    assert k.report_keys() == [] and k.report_mods() == 0
    k.apply(e.KEY_MICMUTE, 0)
    assert k.report_system() == []
    # combo が定義されている OS では combo が優先
    k = KeyboardState(combos=keymap.SPECIAL_COMBOS["windows"], system_map=keymap.SYSTEM_USAGE)
    k.apply(e.KEY_SWITCHVIDEOMODE, 1)
    assert k.report_system() == [] and k.report_keys() == [0x13]


def test_char_to_stroke_layouts():
    from remkm import keymap
    S = keymap.MOD_LSHIFT
    assert keymap.char_to_stroke("a", "jis") == (0, 0x04)
    assert keymap.char_to_stroke("Z", "jis") == (S, 0x1D)
    assert keymap.char_to_stroke("0", "jis") == (0, 0x27)
    # 配列で変わる記号
    assert keymap.char_to_stroke("@", "us") == (S, 0x1F)
    assert keymap.char_to_stroke("@", "jis") == (0, 0x2F)
    assert keymap.char_to_stroke('"', "jis") == (S, 0x1F)
    assert keymap.char_to_stroke(":", "jis") == (0, 0x34)
    assert keymap.char_to_stroke("\\", "jis") == (0, 0x87)
    assert keymap.char_to_stroke("_", "jis") == (S, 0x87)
    assert keymap.char_to_stroke("|", "jis") == (S, 0x89)
    assert keymap.char_to_stroke("]", "jis") == (0, 0x32)
    # 印字可能な ASCII はどちらの配列でもすべて打てる
    printable = "".join(chr(c) for c in range(0x20, 0x7F))
    for layout in keymap.LAYOUTS:
        assert keymap.unsupported_chars(printable, layout) == []
        # 同じキーに 2 文字が割り当たっていない
        strokes = keymap.text_to_strokes(printable, layout)
        assert len(set(strokes)) == len(strokes)
    assert keymap.unsupported_chars("aあ\x01あ", "jis") == ["あ", "\x01"]


def test_line_to_strokes():
    import pytest
    from remkm.translate import line_to_strokes
    assert line_to_strokes("ab\n", "jis") == [(0, 0x04), (0, 0x05)]  # 改行は送らない
    assert line_to_strokes("", "jis") == [(0, 0x28)]                # 空行は Enter
    assert line_to_strokes("\r", "jis") == [(0, 0x28)]
    with pytest.raises(ValueError, match="'あ'"):
        line_to_strokes("aあ", "jis")


def test_combo_detector():
    import pytest
    from evdev import ecodes as e
    from remkm.translate import ComboDetector, parse_combo
    assert parse_combo("rightctrl+rightalt+c") == (frozenset({e.KEY_RIGHTCTRL, e.KEY_RIGHTALT}), e.KEY_C)
    for bad in ("c", "rightctrl+nosuchkey", "c+rightctrl", "rightctrl+leftshift"):
        with pytest.raises(ValueError):
            parse_combo(bad)
    d = ComboDetector({"push": parse_combo("rightctrl+rightalt+c"), "pull": parse_combo("rightctrl+rightalt+v")})

    def feed(code, value):
        return d.feed(code, value), d.swallow(code, value)

    assert feed(e.KEY_C, 1) == (None, False)  # 修飾なし
    assert feed(e.KEY_C, 0) == (None, False)
    feed(e.KEY_RIGHTCTRL, 1)
    assert feed(e.KEY_C, 1) == (None, False)  # 修飾が足りない
    feed(e.KEY_C, 0)
    feed(e.KEY_RIGHTALT, 1)
    assert feed(e.KEY_C, 1) == ("push", True)
    assert feed(e.KEY_C, 2) == (None, True)  # リピートも送らない
    feed(e.KEY_RIGHTALT, 0)  # 修飾を先に離しても、C の解放は送らない
    assert feed(e.KEY_C, 0) == (None, True)
    assert feed(e.KEY_C, 1) == (None, False)
    feed(e.KEY_C, 0)
    feed(e.KEY_RIGHTALT, 1)
    assert feed(e.KEY_V, 1) == ("pull", True)
    feed(e.KEY_V, 0)
    feed(e.KEY_LEFTSHIFT, 1)  # 余計な修飾があれば組み合わせにしない
    assert feed(e.KEY_C, 1) == (None, False)
