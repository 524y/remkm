from remkm import winscript


def test_scripts_crlf_and_encoding():
    cmd = winscript.load("remkm.cmd")
    ps = winscript.load("clip.ps1")
    for data in (cmd, ps):
        assert b"\r\n" in data and b"\n" not in data.replace(b"\r\n", b"")
    cmd.decode("ascii")  # cmd.exe は OEM コードページで読む
    assert ps.startswith(b"\xef\xbb\xbf")  # Windows PowerShell 5.1 は BOM なしを CP932 として読む
    ps.decode("utf-8")


def test_fixed():
    assert winscript.fixed(True) == {n: winscript.load(n) for n in winscript.NAMES}
    assert winscript.fixed(False) == {n: None for n in winscript.NAMES}
