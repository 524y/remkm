"""CDC のリモート → 手元の化けを調べる（docs/TODO.md）。連番（4 バイトのビッグエンディアン）を ttyACM に書き、EVENT_CDC と比べる。

  .venv/bin/python -I host/tests/cdc_seq.py [PORT|ble:ADDR] [回数]

COM ポートを使うほかのプロセス（手元アプリ・CLI）は止めておく。
"""
import glob, os, struct, sys, time
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import serial
from remkm import protocol as P
from remkm.device import Device
port = sys.argv[1] if len(sys.argv) > 1 else None
N, ROUNDS = 50000, int(sys.argv[2]) if len(sys.argv) > 2 else 15
events = []
frames = []
with Device(port) as dev:
    def on_ev(t, p):
        if t == P.EVENT_CDC:
            events.append(bytes(p)); frames.append(len(p))
    dev.on_event = on_ev
    tty = serial.Serial(glob.glob("/dev/serial/by-id/usb-remkm_*-if02")[0], timeout=0.05)
    time.sleep(0.5)
    data = b"".join(struct.pack(">I", i) for i in range(N // 4))
    bad = 0
    for r in range(ROUNDS):
        events.clear(); frames.clear()
        tty.write(data)
        end = time.time() + 15
        while sum(map(len, events)) < len(data) and time.time() < end:
            time.sleep(0.01)
        time.sleep(0.3)
        got = b"".join(events)
        if got == data:
            print(f"round {r}: ok ({len(frames)} frames)"); continue
        bad += 1
        print(f"round {r}: MISMATCH len={len(got)}/{len(data)} frames={len(frames)} sizes={sorted(set(frames))}")
        # 4 バイトの連番として読み、どこで飛ぶか
        al = len(got) // 4 * 4
        nums = [struct.unpack(">I", got[i:i+4])[0] for i in range(0, al, 4)]
        first = next((i for i, v in enumerate(nums) if v != i), None)
        print("  first diff at word", first, "context:", nums[max(0, (first or 0) - 3):(first or 0) + 8])
        # 連続区間を列挙
        runs, s = [], 0
        for i in range(1, len(nums) + 1):
            if i == len(nums) or nums[i] != nums[i-1] + 1:
                runs.append((nums[s], nums[i-1], i - s)); s = i
        print("  runs (start,end,len):", runs[:12])
        off = 0
        for k, f in enumerate(frames):
            if off <= (first or 0) * 4 < off + f:
                print(f"  frame #{k} offset {off} size {f}; neighbours", frames[max(0,k-3):k+4]); break
            off += f
    tty.close()
    print("bad", bad, "/", ROUNDS)
