#!/bin/bash
# Self-test for the G1 replay harness: buffer-add kernel, CRC check, compare mode.
# Runs the kernel once from .metal source and once from the precompiled .metallib.
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
BIN="$HERE/build/replay"
SRC="$HERE/kernels/add.metal"
LIB="$HERE/build/add.metallib"
N=65536
WORK="$HERE/build/selftest"
FAILS=0

[ -x "$BIN" ] && [ -f "$LIB" ] || "$HERE/build.sh" >/dev/null || { echo "build failed"; exit 2; }
rm -rf "$WORK" && mkdir -p "$WORK"

BYTES=$((N * 4))

# Deterministic inputs; values are exact in float32, so expected sums are exact.
python3 -I - "$N" "$WORK" <<'PY'
import struct, sys, zlib
n, d = int(sys.argv[1]), sys.argv[2]
a = [i * 0.5 for i in range(n)]
b = [(n - i) * 0.25 for i in range(n)]
c = [x + y for x, y in zip(a, b)]
bad = list(c); bad[1234] += 1.0
def pack(v): return struct.pack('<%df' % n, *v)
open(d + '/a.bin', 'wb').write(pack(a))
open(d + '/b.bin', 'wb').write(pack(b))
open(d + '/expected.bin', 'wb').write(pack(c))
open(d + '/expected_bad.bin', 'wb').write(pack(bad))
print('EXPECTED crc32=0x%08x' % (zlib.crc32(pack(c)) & 0xffffffff))
PY
[ $? -eq 0 ] || { echo "input generation failed"; exit 2; }
EXP_CRC=$(python3 -I -c "import zlib,sys; print('0x%08x' % (zlib.crc32(open(sys.argv[1],'rb').read()) & 0xffffffff))" "$WORK/expected.bin")

check() {  # check NAME CONDITION(0=ok) MESSAGE
    if [ "$2" -eq 0 ]; then echo "PASS $1"; else echo "FAIL $1: $3"; FAILS=$((FAILS + 1)); fi
}

run_kernel() {  # run_kernel TAG SRC_OR_LIB_FLAG PATH
    local tag="$1" flag="$2" path="$3"
    "$BIN" "$flag" "$path" --kernel buf_add \
        --in "$WORK/a.bin" --in "$WORK/b.bin" --out "$WORK/out_$tag.bin:$BYTES" \
        --u32 "$N" --grid "$N" --warm 10 --iters 100 > "$WORK/log_$tag.txt" 2>&1
    return $?
}

for tag in src lib; do
    if [ "$tag" = src ]; then flag=--src; path="$SRC"; else flag=--lib; path="$LIB"; fi
    run_kernel "$tag" "$flag" "$path"; rc=$?
    check "run-$tag exit" "$rc" "exit=$rc, see $WORK/log_$tag.txt"
    got=$(grep "^CRC32 $WORK/out_$tag.bin " "$WORK/log_$tag.txt" | awk '{print $3}')
    check "crc-$tag" "$([ "$got" = "$EXP_CRC" ] && echo 0 || echo 1)" "got=$got expected=$EXP_CRC"
    grep -E '^(DEVICE|TIMING)' "$WORK/log_$tag.txt" | sed "s/^/[$tag] /"
done

"$BIN" --compare "$WORK/out_src.bin" "$WORK/expected.bin" --type f32 --tol 1e-6 > "$WORK/cmp_ok.txt"
check "compare-match" "$?" "$(cat "$WORK/cmp_ok.txt")"
cat "$WORK/cmp_ok.txt"

"$BIN" --compare "$WORK/out_src.bin" "$WORK/expected_bad.bin" --type f32 --tol 1e-6 > "$WORK/cmp_bad.txt"
rc=$?
check "compare-detects-mismatch" "$([ $rc -eq 1 ] && grep -q 'FIRST_MISMATCH index=1234 ' "$WORK/cmp_bad.txt" && echo 0 || echo 1)" "rc=$rc $(cat "$WORK/cmp_bad.txt")"
cat "$WORK/cmp_bad.txt"

if [ "$FAILS" -eq 0 ]; then echo "SELFTEST PASS"; exit 0; fi
echo "SELFTEST FAIL ($FAILS checks)"; exit 1
