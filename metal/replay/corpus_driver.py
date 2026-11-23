#!/usr/bin/env python3
# corpus_driver.py - run fixed-MSL corpus compute kernels through the replay harness.
#
# Usage (run with -I):
#   python3 -I corpus_driver.py scalar [--seed N]   parity: 0x2d215c3b, 0x6a6422a9 vs CPU reference
#   python3 -I corpus_driver.py smoke NAME          smoke: 0xc92150ba or 0x43b8ee5e, synthetic inputs
#
# The MSL entry point is "main0" (spirv-cross renames SPIR-V "main"). Descriptor set 0 is an
# argument buffer at buffer(0) whose device-pointer members sit at id(k) (slot k, 8 bytes each),
# filled by the harness with --ptrs. The push constant (AuxData, 128 bytes) is buffer(1).
#
# AuxData layout (Metal, 16-byte aligned uint4s):
#   0 xoffset 4 yoffset 8 xscale 12 yscale (float)
#   16 ud_regs0 (x = element count used by the kernels' guard)  32 ud_regs1  48 ud_regs2  64 ud_regs3
#   80 buf_offsets0 (x: byte offset buf0 in bits 0-7, byte offset buf1 in bits 8-15, buf2 16-23)
#   96 buf_offsets1  112 buf_offsets2 (uint2)  120 motion_param  124 scene_size
import os
import random
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPLAY = os.path.join(HERE, "build", "replay")
MSL_DIR = os.path.join(HERE, "..", "corpus", "out_fixed", "msl")
OUT = os.path.join(HERE, "build", "corpus_driver")

SCALAR = {  # hash -> (msl file prefix, threads per group, description)
    "2d215c3b": ("0x000000002d215c3b_0__CUSA02320", 1),
    "6a6422a9": ("0x000000006a6422a9_0__CUSA02320", 64),
}
SMOKE = {
    "c92150ba": ("0x00000000c92150ba_0__CUSA02320", 16),
    "43b8ee5e": ("0x0000000043b8ee5e_0__CUSA02320", 64),  # 8x8 in x/y
}


def aux(count, buf0_off=0, buf1_off=0, buf2_off=0):
    """Pack AuxData (128 bytes)."""
    bo = (buf0_off & 0xFF) | ((buf1_off & 0xFF) << 8) | ((buf2_off & 0xFF) << 16)
    b = struct.pack("<4f", 0.0, 0.0, 1.0, 1.0)
    b += struct.pack("<4I", count, 0, 0, 0)       # ud_regs0
    b += struct.pack("<4I", 0, 0, 0, 0)           # ud_regs1
    b += struct.pack("<4I", 0, 0, 0, 0)           # ud_regs2
    b += struct.pack("<4I", 0, 0, 0, 0)           # ud_regs3
    b += struct.pack("<4I", bo, 0, 0, 0)          # buf_offsets0
    b += struct.pack("<4I", 0, 0, 0, 0)           # buf_offsets1
    b += struct.pack("<2I", 0, 0)                 # buf_offsets2
    b += struct.pack("<2I", 0, 0)                 # motion_param, scene_size
    assert len(b) == 128, len(b)
    return b


def write(path, data):
    with open(path, "wb") as f:
        f.write(data)
    return path


def run_replay(args):
    cmd = [REPLAY] + args
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return p.returncode, p.stdout


def scalar_case(name, tpg, seed, buf0_off, buf1_off, total, count, rng):
    """One parity case. dst is pre-filled with random bits so untouched lanes are compared too."""
    msl_prefix, tg = SCALAR[name]
    msl = os.path.join(MSL_DIR, msl_prefix + ".metal")
    d0, d1 = buf0_off // 4, buf1_off // 4
    src_words = d0 + total
    dst_words = d1 + total
    src = [rng.getrandbits(32) for _ in range(src_words)]
    dst = [rng.getrandbits(32) for _ in range(dst_words)]
    # CPU reference (same semantics as the MSL: lane i < count copies dword i+d0 -> i+d1)
    expected = list(dst)
    for i in range(count):
        expected[i + d1] = src[i + d0]
    tag = "%s_o%d_%d_c%d" % (name, buf0_off, buf1_off, count)
    base = os.path.join(OUT, tag)
    src_b = write(base + ".src.bin", struct.pack("<%dI" % src_words, *src))
    dst_b = write(base + ".dst_init.bin", struct.pack("<%dI" % dst_words, *dst))
    exp_b = write(base + ".expected.bin", struct.pack("<%dI" % dst_words, *expected))
    aux_b = write(base + ".aux.bin", aux(count, buf0_off, buf1_off))
    out_b = base + ".gpu.bin"
    # Shader wants: buffer(0) = descriptor argument buffer (src, dst), buffer(1) = push constants.
    # Resources live at high indices (unused by the kernel) so buffer(0)/(1) stay free.
    dst_bytes = dst_words * 4
    # Kernel grid: one dispatch thread per (group, lane). Total threads = total.
    args = [
        "--src", msl, "--kernel", "main0",
        "--at", "5", "--in", src_b,                 # resource 0: src (not a buffer(0)/(1) slot)
        "--at", "6", "--out", out_b + ":" + str(dst_bytes), "--init", dst_b,  # resource 1: dst
        "--ptrs", "0:0,1",                          # argument buffer at buffer(0): {src, dst}
        "--at", "1", "--in", aux_b,                 # push constants at buffer(1)
        "--grid", str(total), "--tg", str(tg),
        "--warm", "0", "--iters", "1",
    ]
    rc, log = run_replay(args)
    rep = os.path.join(OUT, tag + ".replay.log")
    write(rep, log.encode())
    if rc != 0:
        return False, "replay rc=%d (see %s)" % (rc, rep)
    rc, cmp = run_replay(["--compare", out_b, exp_b, "--type", "u32"])
    line = [l for l in cmp.splitlines() if l.startswith("COMPARE") or l.startswith("FIRST")]
    return rc == 0, "; ".join(line)


def run_scalar(seed):
    os.makedirs(OUT, exist_ok=True)
    rng = random.Random(seed)
    results = []
    # total threads and count: count < total exercises the guard; a partial last group too.
    cases = [
        ("2d215c3b", 0, 0, 1024, 700),
        ("2d215c3b", 16, 32, 1024, 700),  # non-zero packed offsets (bytes)
        ("6a6422a9", 0, 0, 1024, 900),    # 16 groups x 64 lanes, guard inside group
        ("6a6422a9", 16, 32, 1024, 900),
        ("6a6422a9", 0, 0, 1024, 1024),   # full coverage
    ]
    all_ok = True
    for name, o0, o1, total, count in cases:
        ok, msg = scalar_case(name, SCALAR[name][1], seed, o0, o1, total, count, rng)
        all_ok = all_ok and ok
        results.append("%s %s off=%d/%d total=%d count=%d: %s" % (
            "PASS" if ok else "FAIL", name, o0, o1, total, count, msg))
    print("\n".join(results))
    print("SCALAR PARITY " + ("PASS" if all_ok else "FAIL"))
    return 0 if all_ok else 1


def run_smoke(name):
    if name not in SMOKE:
        print("unknown smoke shader: " + name)
        return 2
    os.makedirs(OUT, exist_ok=True)
    msl_prefix, tg = SMOKE[name]
    msl = os.path.join(MSL_DIR, msl_prefix + ".metal")
    rng = random.Random(0xC0DE)
    base = os.path.join(OUT, "smoke_" + name)
    if name == "c92150ba":
        # ssbo_1: dword[0] and dword[1] bound the loop (min of the two); keep them small.
        words1 = [rng.getrandbits(16) for _ in range(4096)]
        words1[0] = 3
        words1[1] = 4
        words2 = [rng.getrandbits(32) for _ in range(8192)]
        out_words = 16384
        aux_b = write(base + ".aux.bin", aux(16))
        args = [
            "--src", msl, "--kernel", "main0",
            "--at", "5", "--in", write(base + ".s1.bin", struct.pack("<4096I", *words1)),
            "--at", "6", "--in", write(base + ".s2.bin", struct.pack("<8192I", *words2)),
            "--at", "7", "--out", base + ".out.bin:%d" % (out_words * 4),
            "--ptrs", "0:0,1,2",
            "--at", "1", "--in", aux_b,
            "--grid", "64", "--tg", str(tg),
            "--warm", "0", "--iters", "1",
        ]
        # Resource order (In/Out only): s1=0, s2=1, out=2; aux is an In but carries no pointer.
        rc, log = run_replay(args)
        write(base + ".replay.log", log.encode())
        out = base + ".out.bin"
    elif name == "43b8ee5e":
        # Descriptor set 0 (spirv-cross ids): 0 ssbo_1, 1 srt_flatbuf, 2 bda_pagetable,
        # 3 fault_buffer, 4-7 cs_img0..3 (cs_img3 is write-only), 8 cs_samp0, 9 spvBufferSizeConstants.
        # Kernel buffer(25) is the same size table. The only MSL store is cs_img3.write, so the
        # output is that texture (dumped as RGBA32F texels). Grid 32x32 of 8x8 groups.
        W = H = 64
        ssbo1 = [rng.randrange(16) for _ in range(4096)]
        srt = [rng.randrange(16) for _ in range(256)]
        bda = [rng.randrange(16) for _ in range(1024)]
        fault_bytes = 16384
        aux_b = write(base + ".aux.bin", aux(64))
        f = lambda n, v: write(base + "." + n, struct.pack("<%dI" % len(v), *v))
        b_ssbo1 = f("ssbo1.bin", ssbo1)
        b_srt = f("srt.bin", srt)
        b_bda = f("bda.bin", bda)
        sizes = [len(ssbo1) * 4, len(srt) * 4, len(bda) * 4, fault_bytes] + [0] * 28
        b_sizes = f("sizes.bin", sizes)
        out_tex = base + ".cs_img3.bin"
        args = [
            "--src", msl, "--kernel", "main0",
            "--at", "5", "--in", b_ssbo1,                       # r0 ssbo_1
            "--at", "6", "--in", b_srt,                         # r1 srt_flatbuf
            "--at", "7", "--in", b_bda,                         # r2 bda_pagetable
            "--at", "8", "--out", base + ".fault.bin:%d" % fault_bytes,  # r3 fault_buffer
            "--at", "9", "--in", b_sizes,                       # r4 size table
            "--ptrs", "0:r0,r1,r2,r3,t%dx%d,t%dx%d,t%dx%d,t%dx%d@%s,s,r4" % (
                W, H, W, H, W, H, W, H, out_tex),
            "--at", "1", "--in", aux_b,                         # push constants
            "--at", "25", "--in", b_sizes,                      # buffer(25) size table
            "--grid", "32,32", "--tg", "8,8",
            "--warm", "0", "--iters", "1",
        ]
        rc, log = run_replay(args)
        write(base + ".replay.log", log.encode())
        print(log.strip())
        if rc != 0:
            print("SMOKE FAIL %s rc=%d (log %s.replay.log)" % (name, rc, base))
            return 1
        # Texels: compare against the deterministic initial pattern the harness writes.
        init = [float((q * 2654435761) % 997) / 997.0 for q in range(W * H * 4)]
        with open(out_tex, "rb") as fh:
            got = fh.read()
        vals = struct.unpack("<%df" % (W * H * 4), got)
        changed = sum(1 for a, b in zip(vals, init) if a != b)
        nz_fault = sum(1 for x in struct.unpack("<%dI" % (fault_bytes // 4), open(base + ".fault.bin", "rb").read()) if x)
        print("SMOKE OK %s outputs produced: cs_img3 texels changed %d of %d floats; fault_buffer nonzero dwords %d; no GPU error"
              % (name, changed, W * H * 4, nz_fault))
        return 0
    print(log.strip())
    if rc != 0:
        print("SMOKE FAIL %s rc=%d (log %s.replay.log)" % (name, rc, base))
        return 1
    with open(out, "rb") as f:
        data = f.read()
    nz = sum(1 for i in range(0, len(data), 4) if data[i:i + 4] != b"\0\0\0\0")
    print("SMOKE OK %s outputs produced: %d of %d dwords nonzero, no GPU error" % (name, nz, len(data) // 4))
    return 0


def main(argv):
    if len(argv) >= 2 and argv[1] == "scalar":
        seed = 0x5C0B1
        if "--seed" in argv:
            seed = int(argv[argv.index("--seed") + 1], 0)
        return run_scalar(seed)
    if len(argv) >= 3 and argv[1] == "smoke":
        return run_smoke(argv[2])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
