import random

from remkm import protocol as P


def test_cobs_roundtrip():
    rnd = random.Random(1)
    for n in list(range(0, 600)) + [1024]:
        d = bytes(rnd.choice([0, 0, 1, 255, rnd.randrange(256)]) for _ in range(n))
        enc = P.cobs_encode(d)
        assert 0 not in enc
        assert P.cobs_decode(enc) == d


def test_cobs_long_nonzero_runs():
    # 254 バイトの非 0 連続の直後に 0 が来るケース（以前のエンコーダは 0 を落としていた）
    rnd = random.Random(2)
    cases = [b"\x01" * n + b"\x00" + b"\x02" * m for n in (253, 254, 255, 508, 509) for m in (0, 1, 300)]
    cases += [bytes(rnd.randrange(1, 256) for _ in range(rnd.randrange(0, 1100))) + b"\x00" * rnd.randrange(3)
              for _ in range(200)]
    cases += [bytes(rnd.randrange(256) for _ in range(1028)) for _ in range(300)]
    for d in cases:
        enc = P.cobs_encode(d)
        assert 0 not in enc
        assert P.cobs_decode(enc) == d
        assert len(enc) <= len(d) + len(d) // 254 + 1


def test_crc_check_value():
    assert P.crc16(b"123456789") == 0x29B1


def test_reader_resync_after_garbage():
    r = P.FrameReader()
    pl = bytes(range(256)) * 4
    f = P.encode_frame(1, 7, pl)
    got = r.feed(b"garbage\x00ESP-ROM\r\n" + f[:100]) + r.feed(f[100:] + P.encode_frame(0x80, 8, b"\x00"))
    assert got == [(1, 7, pl), (0x80, 8, b"\x00")]


def test_constants_match_firmware():
    """proto.h の enum・版と protocol.py の定数が一致する（プロトコルは 3 か所を同時に更新する決まり）。"""
    import pathlib
    import re
    h = (pathlib.Path(__file__).resolve().parents[2] / "firmware/main/proto.h").read_text()
    assert int(re.search(r"#define PROTO_VERSION (\d+)", h).group(1)) == P.PROTO_VERSION
    types = {k: int(v, 16) for k, v in re.findall(r"\bT_(\w+) = (0x[0-9A-Fa-f]+)", h)}
    status = {k: int(v) for k, v in re.findall(r"\bST_(\w+) = (\d+)", h)}
    assert types and status
    for name, val in types.items():
        assert getattr(P, name, None) == val, f"T_{name}"
    py_types = {k: v for k, v in vars(P).items() if re.fullmatch(r"[A-Z][A-Z0-9_]+", k) and isinstance(v, int)
                and 0x01 <= v <= 0xFF and k not in ("MAX_PAYLOAD", "PROTO_VERSION") and not k.startswith(("ST_", "USB_", "FOCUS_", "LINK_"))}
    assert set(py_types) <= set(types), set(py_types) - set(types)
    assert {v: k for k, v in status.items()} == P.STATUS_NAMES


def test_firmware_command_table_covers_host_types():
    """ホスト → デバイスの種別は、どれもファームの表（main.c の CMDS）に 1 行ずつある。"""
    import pathlib
    import re
    src = (pathlib.Path(__file__).resolve().parents[2] / "firmware/main/main.c").read_text()
    table = src[src.index("static const link_cmd_t CMDS[]"):]
    table = table[:table.index("};")]
    rows = re.findall(r"\{T_(\w+),", table)
    assert len(rows) == len(set(rows))
    h = (pathlib.Path(__file__).resolve().parents[2] / "firmware/main/proto.h").read_text()
    host_to_dev = {k for k, v in re.findall(r"\bT_(\w+) = (0x[0-9A-Fa-f]+)", h) if int(v, 16) < P.RESP}
    assert set(rows) == host_to_dev
