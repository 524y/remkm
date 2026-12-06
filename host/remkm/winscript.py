"""リモート（Windows）用のスクリプト（windows/ の remkm.cmd・clip.ps1）。手元アプリが同期のときにストレージへ置く。

置くのは USB 構成が cdc（CDC あり）のときだけ。それ以外の構成では消す（使えないスクリプトを見せない）。
同期の対象外（sync.reconcile の fixed）なので、手元ディレクトリには持ってこない。
改行は CRLF にして置く（cmd.exe は LF だけの .cmd で行を読み違えることがある）。
"""

from __future__ import annotations

import os

NAMES = ("remkm.cmd", "clip.ps1")
_DIR = os.path.join(os.path.dirname(__file__), "windows")


def load(name: str) -> bytes:
    with open(os.path.join(_DIR, name), "rb") as f:
        data = f.read()
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


def fixed(cdc: bool) -> dict[str, bytes | None]:
    """sync.reconcile の fixed。cdc でなければ消す（None）。"""
    return {n: load(n) if cdc else None for n in NAMES}
