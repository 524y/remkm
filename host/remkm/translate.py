"""evdev イベント → remkm の HID 送信への変換（デバイス I/O を持たない純粋ロジック）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from evdev import ecodes as e

from . import keymap

BTN_BITS = {e.BTN_LEFT: 0x01, e.BTN_RIGHT: 0x02, e.BTN_MIDDLE: 0x04, e.BTN_SIDE: 0x08, e.BTN_EXTRA: 0x10}


class Sink(Protocol):
    def kbd(self, mods: int, keys: list[int]) -> None: ...
    def mouse_rel(self, buttons: int = 0, dx: int = 0, dy: int = 0, wheel: int = 0, pan: int = 0) -> None: ...


@dataclass
class KeyboardState:
    mods: int = 0
    keys: list[int] = field(default_factory=list)  # 押した順の HID usage
    consumer: list[int] = field(default_factory=list)  # 押下中の Consumer usage
    consumer_changed: bool = False
    combos: dict[int, tuple[int, int]] = field(default_factory=dict)  # 特殊キー → (mods, usage)
    system_map: dict[int, int] = field(default_factory=dict)  # 特殊キー → System Control usage
    system: list[int] = field(default_factory=list)
    system_changed: bool = False
    _combo_mods: dict[int, int] = field(default_factory=dict)  # 押下中の特殊キーが足す修飾

    def apply(self, code: int, value: int) -> bool:
        """value: 1=down, 0=up, 2=repeat。キーボード状態が変われば True。
        マルチメディアキーは consumer に反映し consumer_changed を立てる（戻り値は False）。"""
        if value == 2:
            return False
        cu = keymap.EV_TO_CONSUMER.get(code)
        if cu is not None:
            if value and cu not in self.consumer:
                self.consumer.append(cu)
                self.consumer_changed = True
            elif not value and cu in self.consumer:
                self.consumer.remove(cu)
                self.consumer_changed = True
            return False
        su = None if code in self.combos else self.system_map.get(code)
        if su is not None:
            if value and su not in self.system:
                self.system.append(su)
                self.system_changed = True
            elif not value and su in self.system:
                self.system.remove(su)
                self.system_changed = True
            return False
        combo = self.combos.get(code)
        if combo is not None:
            cmods, usage = combo
            if value and code not in self._combo_mods:
                self._combo_mods[code] = cmods
                if usage not in self.keys:
                    self.keys.append(usage)
                return True
            if not value and code in self._combo_mods:
                self._combo_mods.pop(code)
                if usage in self.keys:
                    self.keys.remove(usage)
                return True
            return False
        if code in keymap.EV_TO_MOD:
            bit = keymap.EV_TO_MOD[code]
            old = self.mods
            self.mods = (self.mods | bit) if value else (self.mods & ~bit)
            return old != self.mods
        usage = keymap.EV_TO_HID.get(code)
        if usage is None:
            return False
        if value and usage not in self.keys:
            self.keys.append(usage)
            return True
        if not value and usage in self.keys:
            self.keys.remove(usage)
            return True
        return False

    def report_mods(self) -> int:
        m = self.mods
        for cm in self._combo_mods.values():
            m |= cm
        return m

    def report_keys(self) -> list[int]:
        # 7 キー以上は HID の ErrorRollOver（0x01 x6）
        return self.keys if len(self.keys) <= 6 else [0x01] * 6

    def report_system(self) -> list[int]:
        return self.system[-2:]

    def report_consumer(self) -> list[int]:
        return self.consumer[-2:]

    def pressed(self) -> bool:
        return bool(self.report_mods() or self.keys or self.consumer or self.system)

    def clear(self) -> None:
        self.mods = 0
        self.keys.clear()
        self.consumer.clear()
        self.consumer_changed = False
        self._combo_mods.clear()
        self.system.clear()
        self.system_changed = False


class PointerTranslator:
    """相対マウス（REL_*）を SYN 単位でまとめて送る。

    button_scroll=True（TrackPoint 等）のときは libinput の「ボタンスクロール」を再現する:
    中ボタンを押したまま動かすとスクロール、動かさずに離すと中クリック。
    """

    SCROLL_START = 3  # これ以上動いたらスクロール開始（デバイス単位）

    def __init__(self, sink: Sink, state: "SharedButtons", button_scroll: bool = False,
                 scroll_units: float = 12.0, natural: bool = False):
        self.sink, self.btn = sink, state
        self.dx = self.dy = self.wheel = self.pan = 0
        self.dirty = False
        self.button_scroll = button_scroll
        self.scroll_units = scroll_units
        self.sign = -1 if natural else 1
        self.mid_down = False
        self.scrolling = False
        self.moved = 0
        self.sx = self.sy = 0.0

    def _scroll_sync(self) -> None:
        """中ボタン押下中: 移動量をスクロールに変換。"""
        self.moved += abs(self.dx) + abs(self.dy)
        if not self.scrolling and self.moved >= self.SCROLL_START:
            self.scrolling = True
        if self.scrolling:
            self.sy += self.dy
            self.sx += self.dx
            wheel = pan = 0
            while abs(self.sy) >= self.scroll_units:
                step = 1 if self.sy > 0 else -1
                wheel -= step * self.sign  # 下へ動かす → 下スクロール（wheel 負）
                self.sy -= step * self.scroll_units
            while abs(self.sx) >= self.scroll_units:
                step = 1 if self.sx > 0 else -1
                pan += step * self.sign
                self.sx -= step * self.scroll_units
            if wheel or pan:
                self.sink.mouse_rel(self.btn.bits, 0, 0, wheel, pan)
        self.dx = self.dy = self.wheel = self.pan = 0
        self.dirty = False

    def handle(self, ev) -> None:
        if self.button_scroll and ev.type == e.EV_KEY and ev.code == e.BTN_MIDDLE and ev.value != 2:
            if ev.value:
                self.mid_down, self.scrolling, self.moved = True, False, 0
                self.sx = self.sy = 0.0
            else:
                self.mid_down = False
                if not self.scrolling:  # 動かさずに離した → 中クリック
                    self.btn.set(e.BTN_MIDDLE, 1)
                    self.sink.mouse_rel(self.btn.bits)
                    self.btn.set(e.BTN_MIDDLE, 0)
                    self.sink.mouse_rel(self.btn.bits)
                self.scrolling = False
            return
        if self.mid_down and ev.type == e.EV_SYN:
            self._scroll_sync()
            return
        if ev.type == e.EV_REL:
            if ev.code == e.REL_X:
                self.dx += ev.value
            elif ev.code == e.REL_Y:
                self.dy += ev.value
            elif ev.code == e.REL_WHEEL:
                self.wheel += ev.value
            elif ev.code == e.REL_HWHEEL:
                self.pan += ev.value
            else:
                return
            self.dirty = True
        elif ev.type == e.EV_KEY and ev.code in BTN_BITS and ev.value != 2:
            self.btn.set(ev.code, ev.value)
            self.dirty = True
        elif ev.type == e.EV_SYN and self.dirty:
            self.sink.mouse_rel(self.btn.bits, self.dx, self.dy, self.wheel, self.pan)
            self.dx = self.dy = self.wheel = self.pan = 0
            self.dirty = False


class TouchpadTranslator:
    """簡易タッチパッド: 1 本指で移動、2 本指で縦横スクロール、クリックパッドの押し込み（2 本指なら右クリック）。"""

    def __init__(self, sink: Sink, state: "SharedButtons", res_x: int, res_y: int, speed: float = 2.5,
                 scroll_mm: float = 3.0, natural: bool = True):
        self.sink, self.btn = sink, state
        self.sign = 1 if natural else -1  # natural: 指を下げると上へスクロール（コンテンツが指に付いてくる）
        self.kx = speed / max(res_x, 1) * 4  # 単位/mm → px
        self.ky = speed / max(res_y, 1) * 4
        self.scroll_unit_x = scroll_mm * max(res_x, 1)
        self.scroll_unit_y = scroll_mm * max(res_y, 1)
        self.x = self.y = None
        self.nx = self.ny = None
        self.fingers = 0
        self.touch = False
        self.click_code = None
        self.sx = self.sy = 0.0
        self.fx = self.fy = 0.0
        self.pending_btn = False

    def handle(self, ev) -> None:
        if ev.type == e.EV_ABS:
            if ev.code == e.ABS_X:
                self.nx = ev.value
            elif ev.code == e.ABS_Y:
                self.ny = ev.value
        elif ev.type == e.EV_KEY:
            if ev.code == e.BTN_TOUCH:
                self.touch = bool(ev.value)
                if not ev.value:
                    self.x = self.y = None
            elif ev.code == e.BTN_TOOL_FINGER and ev.value:
                self.fingers = 1
            elif ev.code == e.BTN_TOOL_DOUBLETAP and ev.value:
                self.fingers, self.x, self.y = 2, None, None
            elif ev.code in (e.BTN_TOOL_TRIPLETAP, e.BTN_TOOL_QUADTAP) and ev.value:
                self.fingers = 3
            elif ev.code == e.BTN_LEFT and ev.value != 2:
                if ev.value:
                    self.click_code = e.BTN_RIGHT if self.fingers == 2 else e.BTN_LEFT
                    self.btn.set(self.click_code, 1)
                elif self.click_code is not None:
                    self.btn.set(self.click_code, 0)
                    self.click_code = None
                self.pending_btn = True
        elif ev.type == e.EV_SYN:
            self._sync()

    def _sync(self) -> None:
        dx = dy = wheel = pan = 0
        if self.touch and self.nx is not None and self.ny is not None:
            if self.x is not None and self.y is not None:
                ddx, ddy = self.nx - self.x, self.ny - self.y
                if self.fingers >= 2:
                    self.sy += ddy
                    self.sx += ddx
                    while abs(self.sy) >= self.scroll_unit_y:
                        step = 1 if self.sy > 0 else -1
                        wheel += step * self.sign
                        self.sy -= step * self.scroll_unit_y
                    while abs(self.sx) >= self.scroll_unit_x:
                        step = 1 if self.sx > 0 else -1
                        pan -= step * self.sign
                        self.sx -= step * self.scroll_unit_x
                else:
                    self.fx += ddx * self.kx
                    self.fy += ddy * self.ky
                    dx, dy = int(self.fx), int(self.fy)
                    self.fx -= dx
                    self.fy -= dy
            self.x, self.y = self.nx, self.ny
        if dx or dy or wheel or pan or self.pending_btn:
            self.sink.mouse_rel(self.btn.bits, dx, dy, wheel, pan)
            self.pending_btn = False


class SharedButtons:
    """複数のポインティングデバイスのボタン状態を合成する。"""

    def __init__(self):
        self._held: dict[int, int] = {}

    def set(self, code: int, value: int) -> None:
        self._held[code] = self._held.get(code, 0) + (1 if value else -1)
        if self._held[code] <= 0:
            self._held.pop(code)

    @property
    def bits(self) -> int:
        b = 0
        for code in self._held:
            b |= BTN_BITS.get(code, 0)
        return b

    def clear(self) -> None:
        self._held.clear()


class HotkeyDetector:
    """指定キーの連続タップ（他キーを挟まない押下→離し）を数える。

    feed() は 2 回目と 3 回目のタップで回数（2 / 3）を返し、それ以外は 0。2 回目で決めるので、ダブルタップは待たずに使える。
    3 回目は「ダブルタップに続けてもう 1 回」として扱う（4 回目は新しい 1 回目）。タップの間隔は window の 2 倍まで。
    """

    def __init__(self, code: int, window: float = 0.4):
        self.code, self.window = code, window
        self._taps: list[float] = []
        self._down_at: float | None = None

    def feed(self, code: int, value: int, t: float) -> int:
        if value == 2:
            return 0
        if code != self.code:
            if value == 1:
                self._taps.clear()
                self._down_at = None
            return 0
        if value == 1:
            self._down_at = t
            return 0
        # release
        if self._down_at is None or t - self._down_at > self.window:
            self._taps.clear()
            self._down_at = None
            return 0
        self._down_at = None
        if self._taps and t - self._taps[-1] > self.window * 2:
            self._taps.clear()
        self._taps.append(t)
        n = len(self._taps)
        if n >= 3:
            self._taps.clear()
            return 3
        return n if n == 2 else 0


def line_to_strokes(line: str, layout: str) -> list[tuple[int, int]]:
    """端末の 1 行 → 送るキー (mods, usage) の列。末尾の改行は送らず、空行なら Enter だけを送る。

    打てない文字があれば ValueError（メッセージにその文字を並べる）。
    """
    text = line.rstrip("\r\n") or "\n"
    bad = keymap.unsupported_chars(text, layout)
    if bad:
        raise ValueError(" ".join(repr(c) for c in bad))
    return keymap.text_to_strokes(text, layout)


MODIFIER_CODES = frozenset(keymap.EV_TO_MOD)


class ComboDetector:
    """修飾キー＋キーの組み合わせ（例: 右 Ctrl＋右 Alt＋C）を検出する。

    combos: 名前 → (修飾キーの evdev コードの集合, キーの evdev コード)。指定した修飾キーだけが押されているときに
    キーを押すと名前を返す。そのキーの押下・リピート・解放は swallow() が True になる（リモートへ送らない）。
    """

    def __init__(self, combos: dict[str, tuple[frozenset[int], int]]):
        self.combos = combos
        self.held: set[int] = set()  # 押下中の修飾キー
        self.swallowed: set[int] = set()  # 組み合わせとして使ったキー（離すまで送らない）

    def feed(self, code: int, value: int) -> str | None:
        if code in MODIFIER_CODES:
            if value == 1:
                self.held.add(code)
            elif value == 0:
                self.held.discard(code)
            return None
        if value != 1:
            return None
        for name, (mods, key) in self.combos.items():
            if code == key and self.held == mods:
                self.swallowed.add(code)
                return name
        return None

    def swallow(self, code: int, value: int) -> bool:
        """feed() の後に呼ぶ。このイベントをリモートへ送らないなら True。"""
        if code not in self.swallowed:
            return False
        if value == 0:
            self.swallowed.discard(code)
        return True

    def clear(self) -> None:
        self.held.clear()
        self.swallowed.clear()


def parse_combo(spec: str) -> tuple[frozenset[int], int]:
    """"rightctrl+rightalt+c" → (修飾キーのコード集合, キーのコード)。最後が修飾キー以外、それより前が修飾キー。"""
    names = [s.strip().lower() for s in spec.split("+") if s.strip()]
    if len(names) < 2:
        raise ValueError(f"修飾キーとキーを + でつないでください: {spec!r}")
    codes = []
    for n in names:
        c = e.ecodes.get(f"KEY_{n.upper()}")
        if c is None:
            raise ValueError(f"キー名が分かりません: {n!r}（evdev の名前。例: rightctrl, leftalt, c）")
        codes.append(c)
    *mods, key = codes
    if any(c not in MODIFIER_CODES for c in mods) or key in MODIFIER_CODES:
        raise ValueError(f"修飾キー（ctrl / alt / shift / meta）＋キーの形にしてください: {spec!r}")
    return frozenset(mods), key
