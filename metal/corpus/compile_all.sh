#!/bin/bash
# G1 compile gate: SPIR-V corpus -> MSL (SPIRV-Cross) -> AIR (xcrun metal).
# Reads metal/corpus/manifest.tsv, writes metal/corpus/out/ and metal/corpus/compile_log.tsv.
# Usage: compile_all.sh [manifest.tsv]
set -u
CORPUS="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$CORPUS/../.." && pwd)"
MANIFEST="${1:-$CORPUS/manifest.tsv}"
SPIRV_CROSS=/usr/local/bin/spirv-cross
OUT="$CORPUS/out"
LOG="$CORPUS/compile_log.tsv"
mkdir -p "$OUT/msl" "$OUT/air"

printf 'hash\tstage\tsource_dir\tspirv_cross\tmetal\tresult\tfirst_error\n' > "$LOG"

pass=0; fail=0; total=0
while IFS=$'\t' read -r hash stage relpath size srcdir; do
  [ -z "$hash" ] && continue
  total=$((total+1))
  spv="$REPO/$relpath"
  name="$(basename "$relpath" .spv)"
  msl="$OUT/msl/$name.metal"
  air="$OUT/air/$name.air"
  err=""; sc_status="ok"; mt_status="ok"; result="PASS"

  sc_err="$("$SPIRV_CROSS" --msl --msl-version 30100 --msl-argument-buffers "$spv" --output "$msl" 2>&1 >/dev/null)"
  if [ $? -ne 0 ] || [ ! -s "$msl" ]; then
    sc_status="fail"; result="FAIL"
    err="$(printf '%s\n' "$sc_err" | grep -m1 -iE 'error|exception|assert' || printf '%s\n' "$sc_err" | head -1)"
    [ -z "$err" ] && err="spirv-cross produced no output"
  else
    mt_err="$(xcrun -sdk macosx metal -c -std=metal3.1 "$msl" -o "$air" 2>&1)"
    if [ $? -ne 0 ]; then
      mt_status="fail"; result="FAIL"
      err="$(printf '%s\n' "$mt_err" | grep -m1 'error:' || printf '%s\n' "$mt_err" | head -1)"
    fi
  fi
  err="$(printf '%s' "$err" | tr '\t\r\n' '   ' | cut -c1-300)"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$hash" "$stage" "$srcdir" "$sc_status" "$mt_status" "$result" "$err" >> "$LOG"
  if [ "$result" = PASS ]; then pass=$((pass+1)); else fail=$((fail+1)); fi
  echo "$result $name"
done < <(tail -n +2 "$MANIFEST")

echo "total=$total pass=$pass fail=$fail" >&2
