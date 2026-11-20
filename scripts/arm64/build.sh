#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
GOW3_ROOT="${GOW3_ARM64_ROOT:-$HOME/Downloads/gow3-arm64-runtime-int}"
# UNCHARTED_GAME_DIR wins; otherwise the first known mount that holds eboot.bin is used.
GAME_DIR="${UNCHARTED_GAME_DIR:-}"
if [[ -z "$GAME_DIR" ]]; then
  for candidate in /Volumes/1TB/Uncharted_The_Nathan_Drake_Collection_CUSA02320_extracted/CUSA02320 \
                   /Volumes/disk4s1/Uncharted_The_Nathan_Drake_Collection_CUSA02320_extracted/CUSA02320; do
    if [[ -f "$candidate/eboot.bin" ]]; then GAME_DIR="$candidate"; break; fi
  done
  GAME_DIR="${GAME_DIR:-/Volumes/1TB/Uncharted_The_Nathan_Drake_Collection_CUSA02320_extracted/CUSA02320}"
fi
# UNCHARTED_GAME selects the collection executable: u1 (default, eboot.bin), u2 or u3.
# Each game is translated into its own build directory.
GAME="${UNCHARTED_GAME:-u1}"
case "$GAME" in
  u1) GAME_EXE=eboot.bin;             GAME_DATA=u1data; GAME_TITLE="Uncharted 1"; DEFAULT_BUILD_DIR="$REPO_ROOT/out/u1-arm64" ;;
  u2) GAME_EXE=big2-ps4_Shipping.elf; GAME_DATA=u2data; GAME_TITLE="Uncharted 2"; DEFAULT_BUILD_DIR="$REPO_ROOT/out/u2-translation" ;;
  u3) GAME_EXE=big3-ps4_Shipping.elf; GAME_DATA=u3data; GAME_TITLE="Uncharted 3"; DEFAULT_BUILD_DIR="$REPO_ROOT/out/u3-translation" ;;
  *) printf 'uncharted-arm: UNCHARTED_GAME must be u1, u2 or u3\n' >&2; exit 1 ;;
esac
BUILD_DIR="${UNCHARTED_ARM64_BUILD_DIR:-$DEFAULT_BUILD_DIR}"
JOBS="${JOBS:-4}"
RECOMP_BIN="${PS4_RECOMP_BIN:-$GOW3_ROOT/third_party/PS4Recomp/out/ps4-recomp}"
GPU_SOURCE="$GOW3_ROOT/third_party/gow3gpu/gpu"
GPU_PROJECT_SOURCE="$GOW3_ROOT/third_party/gow3gpu"
GPU_PROJECT_COPY="${UNCHARTED_GOW3GPU_SOURCE_DIR:-$BUILD_DIR/gow3gpu-source}"
GPU_SOURCE_COPY="$GPU_PROJECT_COPY/gpu"
GPU_BUILD_DIR="${UNCHARTED_GOW3GPU_BUILD_DIR:-$BUILD_DIR/gow3gpu-build-arm64}"

fail() { printf 'uncharted-arm: %s\n' "$*" >&2; exit 1; }

# Audit item 35: record the identity of this build tree (see build_manifest.py). run.sh compares it
# with what it is about to run and warns on a mismatch.
ICD_PATH="${VK_DRIVER_FILES:-$HOME/Library/Application Support/GOW3Lab/runtime/current/kosmickrisp_icd.json}"
record_manifest() {  # $1 = GPU library this tree is built against
  local gpu="$1" candidate
  # Same fallback as run.sh: a U2/U3 tree without its own adapter loads the U1 adapter.
  if [[ ! -f "$gpu" ]]; then
    for candidate in "$REPO_ROOT/out/u1-translation" "$REPO_ROOT/out/u1-arm64"; do
      [[ -f "$candidate/gow3gpu-build-arm64/libgow3gpu.dylib" ]] && { gpu="$candidate/gow3gpu-build-arm64/libgow3gpu.dylib"; break; }
    done
  fi
  python3 "$REPO_ROOT/scripts/arm64/build_manifest.py" write --build-dir "$BUILD_DIR" --game "$GAME" \
    --game-elf "$GAME_DIR/$GAME_EXE" --translator "$RECOMP_BIN" \
    --patch-script "$REPO_ROOT/scripts/arm64/patch_generated_runtime.py" \
    --patch-script "$REPO_ROOT/scripts/arm64/patch_gow3_gpu.py" \
    --app "$BUILD_DIR/ps4_app" --gpu-lib "$gpu" --icd "$ICD_PATH"
}

[[ "$(uname -s)" == Darwin ]] || fail "the ARM64 runtime build currently targets macOS"
[[ "$(uname -m)" == arm64 ]] || fail "run this on Apple Silicon (arm64)"
[[ -f "$GAME_DIR/$GAME_EXE" ]] || fail "no $GAME_EXE at UNCHARTED_GAME_DIR: $GAME_DIR"
[[ -d "$GAME_DIR/sce_module" && -d "$GAME_DIR/$GAME_DATA" ]] || fail "GAME_DIR is not the extracted CUSA02320 folder"
[[ -d "$GOW3_ROOT/runtime" && -f "$GOW3_ROOT/tools/generate_build_ninja.py" ]] || fail "set GOW3_ARM64_ROOT to the GoW3 ARM64 runtime checkout"
[[ -d "$GPU_SOURCE" ]] || fail "missing GoW3 GPU source at $GPU_SOURCE"
command -v cmake >/dev/null || fail "cmake is required"
command -v ninja >/dev/null || fail "ninja is required"
command -v python3 >/dev/null || fail "python3 is required"
command -v rsync >/dev/null || fail "rsync is required"

if [[ ! -x "$RECOMP_BIN" ]]; then
  command -v go >/dev/null || fail "Go is required to build PS4Recomp"
  mkdir -p "$(dirname "$RECOMP_BIN")"
  (cd "$GOW3_ROOT/third_party/PS4Recomp" && go build -o "$RECOMP_BIN" .)
fi

mkdir -p "$BUILD_DIR"
printf '\n== Translating %s for ARM64 ==\n' "$GAME_TITLE"
# UNCHARTED_SKIP_TRANSLATE=1 reuses the code_*.s already in the build directory (patch + relink only).
if [[ "${UNCHARTED_SKIP_TRANSLATE:-0}" != 1 ]]; then
  "$RECOMP_BIN" --compile=false --app-dir "$GAME_DIR" --out "$BUILD_DIR" "$GAME_DIR/$GAME_EXE"
fi

# The generated guest code remains local. Copy only the GoW3 runtime and its build tools,
# then patch the generated entry point to use the shared Vulkan bridge and an overridable /app0.
rsync -a --delete "$GOW3_ROOT/runtime/" "$BUILD_DIR/runtime/"
rsync -a --delete "$GOW3_ROOT/gpu/" "$BUILD_DIR/gpu/"
rsync -a --delete "$GOW3_ROOT/3rdparty/" "$BUILD_DIR/3rdparty/"
mkdir -p "$BUILD_DIR/third_party/gow3gpu/gpu" "$BUILD_DIR/tools"
cp "$GPU_SOURCE/gow3gpu.h" "$BUILD_DIR/third_party/gow3gpu/gpu/gow3gpu.h"
cp -p "$GOW3_ROOT/tools/generate_build_ninja.py" "$BUILD_DIR/tools/"
cp -p "$GOW3_ROOT/tools/peephole_guest_code.py" "$BUILD_DIR/tools/"
# Audit item 26: GoW3's NATIVE_BODIES (keyed only by guest address) and its TSO site list describe
# GoW3 code. Disable them in the build copy so GoW3 bodies never replace Uncharted functions, and
# use an empty site list (every 16-byte-crossing check is then dropped and the SIGBUS fixup
# handles crossings, as in any function outside the list).
python3 - "$BUILD_DIR/tools/peephole_guest_code.py" <<'PY'
import sys
from pathlib import Path
path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8")
marker = "UNCHARTED_NATIVE_BODIES_DISABLED"
if marker not in text:
    anchor = 'if __name__ == "__main__":'
    if text.count(anchor) != 1:
        raise SystemExit(f"{path}: anchor missing: {anchor}")
    text = text.replace(anchor, f"# {marker}: Uncharted build copy, GoW3 native bodies are not used.\n"
                                "NATIVE_BODIES = {}\n\n" + anchor, 1)
    path.write_text(text, encoding="utf-8")
PY
# Hot 16-byte-crossing sites measured for this game (scripts/arm64/data/tso_sites_${GAME}.txt, one
# guest address per line, the rest after '#' is a comment) keep their inline check in the generated
# code, so those accesses no longer fault (SIGBUS, ~2 us each). UNCHARTED_TSO_SITES=0 keeps the
# old empty list.
TSO_SITES_DATA="$REPO_ROOT/scripts/arm64/data/tso_sites_${GAME}.txt"
if [[ "${UNCHARTED_TSO_SITES:-1}" != 0 && -f "$TSO_SITES_DATA" ]]; then
  cp "$TSO_SITES_DATA" "$BUILD_DIR/tools/tso_crossing_sites.txt"
else
  : > "$BUILD_DIR/tools/tso_crossing_sites.txt"
fi

python3 "$REPO_ROOT/scripts/arm64/patch_generated_runtime.py" \
  --root "$BUILD_DIR" --game-dir "$GAME_DIR" --width 2560 --height 1440 --game "$GAME"
python3 "$BUILD_DIR/tools/generate_build_ninja.py" --root "$BUILD_DIR" \
  --output "$BUILD_DIR/build.ninja"

printf '\n== Building the Uncharted ARM64 app ==\n'
ninja -C "$BUILD_DIR" -j "$JOBS" ps4_app

# U2/U3 reuse the adapter built for U1 (run.sh finds it) unless UNCHARTED_SKIP_GPU_BUILD=0.
if [[ "${UNCHARTED_SKIP_GPU_BUILD:-$([[ "$GAME" == u1 ]] && echo 0 || echo 1)}" == 1 ]]; then
  record_manifest "$BUILD_DIR/gow3gpu-build-arm64/libgow3gpu.dylib"
printf '\nBuilt: %s/ps4_app (GPU adapter build skipped)\n' "$BUILD_DIR"
  printf 'Run with: UNCHARTED_GAME=%s %s/scripts/arm64/run.sh\n' "$GAME" "$REPO_ROOT"
  exit 0
fi

printf '\n== Building the GoW3 Vulkan runtime adapter ==\n'
rsync -a --delete --exclude=.git "$GPU_PROJECT_SOURCE/" "$GPU_PROJECT_COPY/"
python3 "$REPO_ROOT/scripts/arm64/patch_gow3_gpu.py" --root "$GPU_SOURCE_COPY"
if [[ -f "$GPU_BUILD_DIR/CMakeCache.txt" ]]; then
  CACHED_SOURCE="$(sed -n 's/^CMAKE_HOME_DIRECTORY:INTERNAL=//p' "$GPU_BUILD_DIR/CMakeCache.txt")"
  [[ "$CACHED_SOURCE" == "$GPU_SOURCE_COPY" ]] || fail "GPU build directory was configured from $CACHED_SOURCE; choose a fresh UNCHARTED_GOW3GPU_BUILD_DIR"
fi
cmake -S "$GPU_SOURCE_COPY" -B "$GPU_BUILD_DIR" -G Ninja \
  -DCMAKE_BUILD_TYPE=Release -DGOW3_LTO=OFF
cmake --build "$GPU_BUILD_DIR" --parallel "$JOBS"

record_manifest "$GPU_BUILD_DIR/libgow3gpu.dylib"
printf '\nBuilt: %s/ps4_app\nGPU:   %s/libgow3gpu.dylib\n' "$BUILD_DIR" "$GPU_BUILD_DIR"
printf 'Run with: %s/scripts/arm64/run.sh\n' "$REPO_ROOT"
