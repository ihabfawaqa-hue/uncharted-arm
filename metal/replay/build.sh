#!/bin/bash
# Build the G1 replay harness and the self-test kernel (AIR + metallib).
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="$HERE/build"
mkdir -p "$OUT"

clang++ -fobjc-arc -std=c++17 -O2 -Wall -Wextra -Wno-unused-parameter \
    -framework Metal -framework Foundation \
    -o "$OUT/replay" "$HERE/replay_main.mm"

xcrun -sdk macosx metal -c "$HERE/kernels/add.metal" -o "$OUT/add.air"
xcrun -sdk macosx metallib "$OUT/add.air" -o "$OUT/add.metallib"

echo "built: $OUT/replay"
echo "built: $OUT/add.metallib"
