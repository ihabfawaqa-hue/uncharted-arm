"""Screenshot helper for the Uncharted ARM64 runs.

Usage: python3 -I shot.py <run dir P> <out.png>
Touches P/triggers/display, waits for the game's next host-window dump in P/dump
(output_NNN_WxH.raw, BGRA), and writes a half-size PNG. Prints the non-black fraction.
Exit status 1 and "no dump produced" means the game presented no frame within 10 s.
Needs the game launched with GOW3_DUMP_DIR=P/dump and GOW3_FRAME_DUMP_TRIGGER=P/triggers/display.
"""
import os
import struct
import sys
import time
import zlib

P, out = sys.argv[1], sys.argv[2]
dump = os.path.join(P, "dump")
os.makedirs(dump, exist_ok=True)
os.makedirs(os.path.join(P, "triggers"), exist_ok=True)
before = set(os.listdir(dump))
open(os.path.join(P, "triggers", "display"), "w").close()
new = []
for _ in range(40):
    time.sleep(0.25)
    new = sorted(f for f in set(os.listdir(dump)) - before if f.startswith("output_"))
    if new:
        break
else:
    sys.exit("no dump produced")
time.sleep(0.5)
name = new[-1]
w, h = map(int, name.split("_")[2].split(".")[0].split("x"))
b = open(os.path.join(dump, name), "rb").read()
rgb = bytearray(w * h * 3)
rgb[0::3] = b[2::4]
rgb[1::3] = b[1::4]
rgb[2::3] = b[0::4]
w2, h2 = w // 2, h // 2
small = bytearray(w2 * h2 * 3)
for y in range(h2):
    row = rgb[(2 * y) * w * 3:(2 * y) * w * 3 + w * 3]
    for c in range(3):
        small[y * w2 * 3 + c:(y + 1) * w2 * 3:3] = row[c::6][:w2]
raw = b"".join(b"\0" + bytes(small[y * w2 * 3:(y + 1) * w2 * 3]) for y in range(h2))


def chunk(tag, data):
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


with open(out, "wb") as f:
    f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w2, h2, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))
nonblack = sum(1 for i in range(0, len(b) - 3, 4 * 97) if b[i] | b[i + 1] | b[i + 2]) / (len(b) / 4 / 97)
print(f"{name} {w}x{h} nonblack={nonblack:.3f} -> {out}")
