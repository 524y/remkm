"""キーコード変換。

- evdev キーコード（Linux）→ HID usage
- 文字 → (修飾キー, HID usage)（テキスト入力用。US / JIS 配列）
"""

from __future__ import annotations

from evdev import ecodes as e

MOD_LCTRL, MOD_LSHIFT, MOD_LALT, MOD_LGUI = 0x01, 0x02, 0x04, 0x08
MOD_RCTRL, MOD_RSHIFT, MOD_RALT, MOD_RGUI = 0x10, 0x20, 0x40, 0x80

EV_TO_MOD = {
    e.KEY_LEFTCTRL: MOD_LCTRL, e.KEY_LEFTSHIFT: MOD_LSHIFT, e.KEY_LEFTALT: MOD_LALT, e.KEY_LEFTMETA: MOD_LGUI,
    e.KEY_RIGHTCTRL: MOD_RCTRL, e.KEY_RIGHTSHIFT: MOD_RSHIFT, e.KEY_RIGHTALT: MOD_RALT, e.KEY_RIGHTMETA: MOD_RGUI,
}

EV_TO_HID: dict[int, int] = {}


def _build() -> None:
    m = EV_TO_HID
    for i, k in enumerate("abcdefghijklmnopqrstuvwxyz"):
        m[getattr(e, f"KEY_{k.upper()}")] = 0x04 + i
    for i, k in enumerate("1234567890"):
        m[getattr(e, f"KEY_{k}")] = 0x1E + i
    m.update({
        e.KEY_ENTER: 0x28, e.KEY_ESC: 0x29, e.KEY_BACKSPACE: 0x2A, e.KEY_TAB: 0x2B, e.KEY_SPACE: 0x2C,
        e.KEY_MINUS: 0x2D, e.KEY_EQUAL: 0x2E, e.KEY_LEFTBRACE: 0x2F, e.KEY_RIGHTBRACE: 0x30,
        e.KEY_BACKSLASH: 0x31, e.KEY_SEMICOLON: 0x33, e.KEY_APOSTROPHE: 0x34, e.KEY_GRAVE: 0x35,
        e.KEY_COMMA: 0x36, e.KEY_DOT: 0x37, e.KEY_SLASH: 0x38, e.KEY_CAPSLOCK: 0x39,
        e.KEY_SYSRQ: 0x46, e.KEY_SCROLLLOCK: 0x47, e.KEY_PAUSE: 0x48, e.KEY_INSERT: 0x49,
        e.KEY_HOME: 0x4A, e.KEY_PAGEUP: 0x4B, e.KEY_DELETE: 0x4C, e.KEY_END: 0x4D, e.KEY_PAGEDOWN: 0x4E,
        e.KEY_RIGHT: 0x4F, e.KEY_LEFT: 0x50, e.KEY_DOWN: 0x51, e.KEY_UP: 0x52,
        e.KEY_NUMLOCK: 0x53, e.KEY_KPSLASH: 0x54, e.KEY_KPASTERISK: 0x55, e.KEY_KPMINUS: 0x56,
        e.KEY_KPPLUS: 0x57, e.KEY_KPENTER: 0x58, e.KEY_KP1: 0x59, e.KEY_KP2: 0x5A, e.KEY_KP3: 0x5B,
        e.KEY_KP4: 0x5C, e.KEY_KP5: 0x5D, e.KEY_KP6: 0x5E, e.KEY_KP7: 0x5F, e.KEY_KP8: 0x60,
        e.KEY_KP9: 0x61, e.KEY_KP0: 0x62, e.KEY_KPDOT: 0x63, e.KEY_102ND: 0x64, e.KEY_COMPOSE: 0x65,
        e.KEY_KPEQUAL: 0x67,
        # 日本語キーボード
        e.KEY_RO: 0x87, e.KEY_KATAKANAHIRAGANA: 0x88, e.KEY_YEN: 0x89, e.KEY_HENKAN: 0x8A,
        e.KEY_MUHENKAN: 0x8B, e.KEY_HANGEUL: 0x90, e.KEY_HANJA: 0x91, e.KEY_ZENKAKUHANKAKU: 0x35,
    })
    for i in range(12):
        m[getattr(e, f"KEY_F{i + 1}")] = 0x3A + i
    for i in range(12):
        m[getattr(e, f"KEY_F{i + 13}")] = 0x68 + i


_build()

# マルチメディアキー: evdev → HID Consumer Page (0x0C) usage
EV_TO_CONSUMER: dict[int, int] = {
    e.KEY_VOLUMEUP: 0x0E9, e.KEY_VOLUMEDOWN: 0x0EA, e.KEY_MUTE: 0x0E2,
    e.KEY_PLAYPAUSE: 0x0CD, e.KEY_PLAYCD: 0x0B0, e.KEY_PAUSECD: 0x0B1, e.KEY_STOPCD: 0x0B7,
    e.KEY_NEXTSONG: 0x0B5, e.KEY_PREVIOUSSONG: 0x0B6, e.KEY_FASTFORWARD: 0x0B3, e.KEY_REWIND: 0x0B4,
    e.KEY_EJECTCD: 0x0B8, e.KEY_BRIGHTNESSUP: 0x06F, e.KEY_BRIGHTNESSDOWN: 0x070,
    e.KEY_CALC: 0x192, e.KEY_MAIL: 0x18A, e.KEY_WWW: 0x196, e.KEY_FILE: 0x194, e.KEY_CONFIG: 0x183,
    e.KEY_SEARCH: 0x221, e.KEY_HOMEPAGE: 0x223, e.KEY_BACK: 0x224, e.KEY_FORWARD: 0x225,
    e.KEY_REFRESH: 0x227, e.KEY_BOOKMARKS: 0x22A, e.KEY_SCREENLOCK: 0x19E,
}

# Generic Desktop / System Control の usage（Linux は元のキーコードに戻す）
SYSTEM_USAGE: dict[int, int] = {
    e.KEY_MICMUTE: 0xA9,          # System Microphone Mute
    e.KEY_SWITCHVIDEOMODE: 0xB5,  # System Display Toggle Int/Ext Mode
}

# HID に OS 共通のキーが無い特殊キー → リモート OS のショートカット (mods, usage)
SPECIAL_COMBOS: dict[str, dict[int, tuple[int, int]]] = {
    "windows": {
        e.KEY_MICMUTE: (MOD_LGUI | MOD_LALT, 0x0E),   # Win+Alt+K（Windows 11 通話マイクミュート）
        e.KEY_SWITCHVIDEOMODE: (MOD_LGUI, 0x13),       # Win+P（表示切替）
    },
    "native": {},  # 置き換えない（SYSTEM_USAGE の HID usage で送る）
    "linux": {
        e.KEY_MICMUTE: (0, 0x6F),                      # F20 = XF86AudioMicMute
        e.KEY_SWITCHVIDEOMODE: (MOD_LGUI, 0x13),       # Super+P
    },
}

HID_TO_EV = {v: k for k, v in EV_TO_HID.items() if k != e.KEY_ZENKAKUHANKAKU}
MOD_TO_EV = {v: k for k, v in EV_TO_MOD.items()}

_PUNCT = {  # 文字 → (shift するか, HID usage)。英数字以外
    "us": {
        '-': (0, 0x2D), '_': (1, 0x2D), '=': (0, 0x2E), '+': (1, 0x2E), '[': (0, 0x2F), '{': (1, 0x2F),
        ']': (0, 0x30), '}': (1, 0x30), '\\': (0, 0x31), '|': (1, 0x31), ';': (0, 0x33), ':': (1, 0x33),
        "'": (0, 0x34), '"': (1, 0x34), '`': (0, 0x35), '~': (1, 0x35), ',': (0, 0x36), '<': (1, 0x36),
        '.': (0, 0x37), '>': (1, 0x37), '/': (0, 0x38), '?': (1, 0x38),
        '!': (1, 0x1E), '@': (1, 0x1F), '#': (1, 0x20), '$': (1, 0x21), '%': (1, 0x22), '^': (1, 0x23),
        '&': (1, 0x24), '*': (1, 0x25), '(': (1, 0x26), ')': (1, 0x27),
    },
    # JIS 配列。\ は「ろ」キー（Int1, 0x87）、| は ¥ キー（Int3, 0x89）の Shift、] は 0x32
    "jis": {
        '-': (0, 0x2D), '=': (1, 0x2D), '^': (0, 0x2E), '~': (1, 0x2E), '@': (0, 0x2F), '`': (1, 0x2F),
        '[': (0, 0x30), '{': (1, 0x30), ']': (0, 0x32), '}': (1, 0x32), ';': (0, 0x33), '+': (1, 0x33),
        ':': (0, 0x34), '*': (1, 0x34), ',': (0, 0x36), '<': (1, 0x36), '.': (0, 0x37), '>': (1, 0x37),
        '/': (0, 0x38), '?': (1, 0x38), '\\': (0, 0x87), '_': (1, 0x87), '|': (1, 0x89),
        '!': (1, 0x1E), '"': (1, 0x1F), '#': (1, 0x20), '$': (1, 0x21), '%': (1, 0x22), '&': (1, 0x23),
        "'": (1, 0x24), '(': (1, 0x25), ')': (1, 0x26),
    },
}
_COMMON = {' ': 0x2C, '\n': 0x28, '\t': 0x2B}
LAYOUTS = tuple(_PUNCT)


def char_to_stroke(c: str, layout: str = "us") -> tuple[int, int]:
    """文字 → (mods, HID usage)。layout はリモート PC のキー配列（us / jis）。"""
    if "a" <= c <= "z":
        return 0, 0x04 + ord(c) - ord("a")
    if "A" <= c <= "Z":
        return MOD_LSHIFT, 0x04 + ord(c) - ord("A")
    if "1" <= c <= "9":
        return 0, 0x1E + ord(c) - ord("1")
    if c == "0":
        return 0, 0x27
    if c in _COMMON:
        return 0, _COMMON[c]
    if c in _PUNCT[layout]:
        shift, usage = _PUNCT[layout][c]
        return (MOD_LSHIFT if shift else 0), usage
    raise ValueError(f"unsupported char: {c!r}")


def unsupported_chars(text: str, layout: str = "us") -> list[str]:
    """キー入力で打てない文字（日本語・制御文字など）。重複なし、出現順。"""
    bad: list[str] = []
    for c in text:
        try:
            char_to_stroke(c, layout)
        except ValueError:
            if c not in bad:
                bad.append(c)
    return bad


def text_to_strokes(text: str, layout: str = "us") -> list[tuple[int, int]]:
    return [char_to_stroke(c, layout) for c in text]
