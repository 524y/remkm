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
