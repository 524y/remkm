"""ble.py の I/O を伴わない部分。"""

import pytest

from remkm import ble


def test_split_chunks():
    assert ble.split_chunks(b"", 512) == []
    assert ble.split_chunks(bytes(1030), 512) == [bytes(512), bytes(512), bytes(6)]
    assert ble.split_chunks(b"abc", 0) == [b"a", b"b", b"c"]


def test_addr():
    assert ble.norm_addr(" 44-1b-f6-d2-4f-ce ") == "44:1B:F6:D2:4F:CE"
    assert ble.addr_bytes("44:1B:F6:D2:4F:CE") == bytes([0x44, 0x1B, 0xF6, 0xD2, 0x4F, 0xCE])
    for bad in ("44:1B:F6:D2:4F", "44:1B:F6:D2:4F:CG", "441BF6D24FCE"):
        with pytest.raises(ValueError):
            ble.norm_addr(bad)


def test_agent_only_answers_target_device():
    a = ble._PasskeyAgent(42, "44:1B:F6:D2:4F:CE")
    with pytest.raises(ble.DBusError):
        a.passkey_for("/org/bluez/hci0/dev_11_22_33_44_55_66")
    assert not a.used
    assert a.passkey_for("/org/bluez/hci0/dev_44_1B_F6_D2_4F_CE") == 42 and a.used
