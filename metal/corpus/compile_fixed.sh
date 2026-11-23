#!/bin/bash
# Same gate as compile_all.sh, with fix_workgroup_alias.py applied to each SPIR-V
# before SPIRV-Cross. Writes to out_fixed/ and compile_log_fixed.tsv so the
# original gate output is left untouched.
# Usage: compile_fixed.sh [manifest.tsv]
set -u
CORPUS="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$CORPUS/../.." && pwd)"
MANIFEST="${1:-$CORPUS/manifest.tsv}"
SPIRV_CROSS=/usr/local/bin/spirv-cross
FIX="$CORPUS/fix_workgroup_alias.py"
OUT="$CORPUS/out_fixed"
LOG="$CORPUS/compile_log_fixed.tsv"
TMP="$OUT/spv"
mkdir -p "$OUT/msl" "$OUT/air" "$TMP"

printf 'hash\tstage\tsource_dir\tfix\tspirv_cross\tmetal\tresult\tfirst_error\n' > "$LOG"

pass=0; fail=0; total=0
while IFS=$'\t' read -r hash stage relpath size srcdir; do
  [ -z "$hash" ] && continue
  total=$((total+1))
  spv="$REPO/$relpath"
  name="$(basename "$relpath" .spv)"
  fixed="$TMP/$name.spv"
  msl="$OUT/msl/$name.metal"
  air="$OUT/air/$name.air"
  err=""; fix_status="ok"; sc_status="ok"; mt_status="ok"; result="PASS"

  fix_err="$(python3 -I "$FIX" "$spv" "$fixed" 2>&1 >/dev/null)"
  if [ $? -ne 0 ] || [ ! -s "$fixed" ]; then
    fix_status="fail"; result="FAIL"
    err="$(printf '%s\n' "$fix_err" | tail -1)"
  else
    sc_err="$("$SPIRV_CROSS" --msl --msl-version 30100 --msl-argument-buffers "$fixed" --output "$msl" 2>&1 >/dev/null)"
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
  fi
  err="$(printf '%s' "$err" | tr '\t\r\n' '   ' | cut -c1-300)"
  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$hash" "$stage" "$srcdir" "$fix_status" "$sc_status" "$mt_status" "$result" "$err" >> "$LOG"
  if [ "$result" = PASS ]; then pass=$((pass+1)); else fail=$((fail+1)); fi
  echo "$result $name"
done < <(tail -n +2 "$MANIFEST")

echo "total=$total pass=$pass fail=$fail" >&2
