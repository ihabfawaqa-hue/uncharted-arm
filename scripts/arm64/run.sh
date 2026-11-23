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
GAME="${UNCHARTED_GAME:-u1}"
case "$GAME" in
  u1) DEFAULT_BUILD_DIR="$REPO_ROOT/out/u1-arm64" ;;
  u2) DEFAULT_BUILD_DIR="$REPO_ROOT/out/u2-translation" ;;
  u3) DEFAULT_BUILD_DIR="$REPO_ROOT/out/u3-translation" ;;
  *) printf 'UNCHARTED_GAME must be u1, u2 or u3\n' >&2; exit 1 ;;
esac
FIRST_BUILD_DIR="${UNCHARTED_ARM64_BUILD_DIR:-$DEFAULT_BUILD_DIR}"

# Game switching: when the running game calls sceSystemServiceLoadExec it writes a handoff file
# (line 1: guest path of the next executable, then its argv, one per line) and exits with 101.
# This loop then starts the build of that game. Build directories for the targets:
#   UNCHARTED_U1_BUILD_DIR (default out/u1-translation), UNCHARTED_U2_BUILD_DIR (out/u2-translation),
#   UNCHARTED_U3_BUILD_DIR (out/u3-translation).
handoff_build_dir() {
  case "$1" in
    u1) printf '%s\n' "${UNCHARTED_U1_BUILD_DIR:-$REPO_ROOT/out/u1-translation}" ;;
    u2) printf '%s\n' "${UNCHARTED_U2_BUILD_DIR:-$REPO_ROOT/out/u2-translation}" ;;
    u3) printf '%s\n' "${UNCHARTED_U3_BUILD_DIR:-$REPO_ROOT/out/u3-translation}" ;;
  esac
}

# Checks one game build and exports the environment for it.
prepare() {  # $1 = u1|u2|u3, $2 = build directory
  local game="$1" build_dir="$2" game_exe gpu_build_dir
  case "$game" in
    u1) game_exe=eboot.bin ;;
    u2) game_exe=big2-ps4_Shipping.elf ;;
    u3) game_exe=big3-ps4_Shipping.elf ;;
  esac
  BUILD_DIR="$build_dir"
  GAME_EXE="$game_exe"
  gpu_build_dir="${UNCHARTED_GOW3GPU_BUILD_DIR:-$BUILD_DIR/gow3gpu-build-arm64}"
  # U2/U3 builds do not build their own GPU adapter: fall back to the one built for U1.
  if [[ -z "${UNCHARTED_GOW3GPU_BUILD_DIR:-}" && ! -f "$gpu_build_dir/libgow3gpu.dylib" ]]; then
    for candidate in "$REPO_ROOT/out/u1-translation" "$REPO_ROOT/out/u1-arm64"; do
      if [[ -f "$candidate/gow3gpu-build-arm64/libgow3gpu.dylib" ]]; then
        gpu_build_dir="$candidate/gow3gpu-build-arm64"
        break
      fi
    done
  fi
  GPU_BUILD_DIR="$gpu_build_dir"

  [[ -f "$BUILD_DIR/ps4_app" ]] || { printf 'Build first with scripts/arm64/build.sh (missing %s/ps4_app)\n' "$BUILD_DIR" >&2; exit 1; }
  [[ -f "$GAME_DIR/$GAME_EXE" ]] || { printf 'Set UNCHARTED_GAME_DIR to the extracted CUSA02320 folder\n' >&2; exit 1; }
  [[ -f "$GPU_BUILD_DIR/libgow3gpu.dylib" ]] || { printf 'Missing GoW3 GPU adapter; run scripts/arm64/build.sh\n' >&2; exit 1; }

  export PS4_APP_DIR="$GAME_DIR"
  export PS4_OUTPUT_WIDTH="${PS4_OUTPUT_WIDTH:-2560}"
  export PS4_OUTPUT_HEIGHT="${PS4_OUTPUT_HEIGHT:-1440}"
  # The GoW3 adapter has a separate output-resolution selector for its upscaler and UI targets.
  # Keep it aligned with the Uncharted ARM64 output defaults instead of inheriting 1080p.
  export GOW3_OUTPUT_RES="${GOW3_OUTPUT_RES:-2560x1440}"
  export GOW3_INTERNAL_WIDTH="${GOW3_INTERNAL_WIDTH:-2560}"
  export GOW3_INTERNAL_HEIGHT="${GOW3_INTERNAL_HEIGHT:-1440}"
  export PS4_GOW3GPU_BACKEND=gow3gpu-vulkan
  export PS4_GOW3GPU_LIBRARY="${PS4_GOW3GPU_LIBRARY:-$GPU_BUILD_DIR/libgow3gpu.dylib}"
  export PS4_GOW3GPU_USER_DIR="${PS4_GOW3GPU_USER_DIR:-$HOME/Library/Application Support/UnchartedArm/CUSA02320}"
  # shadPS4 resolves its user paths during dylib load, before gow3gpu_init receives the config.
  # Set both names before dlopen so shader dumps and caches go to this title's persistent directory.
  export GOW3_GPU_USER_DIR="${GOW3_GPU_USER_DIR:-$PS4_GOW3GPU_USER_DIR}"
  export PS4_NO_DIALOGS="${PS4_NO_DIALOGS:-1}"
  export PS4_LANG="${PS4_LANG:-English}"
  export PS4_PRO="${PS4_PRO:-0}"
  # The ARM64 build applies a local guard change so unresolved SRT reads may use
  # the renderer's existing BDA guest-memory path for this experimental target.
  export GOW3_DIRECT_MEMORY_ACCESS="${GOW3_DIRECT_MEMORY_ACCESS:-1}"
  export GOW3_PRECISE_SHADER_MATH="${GOW3_PRECISE_SHADER_MATH:-0}"
  # Experimental runtime layers, off until proven (the game-mode block made a run never present a
  # frame; the low-latency sync layer is unmeasured). Override with =1 to test.
  export UNCHARTED_GAME_ACTIVITY="${UNCHARTED_GAME_ACTIVITY:-0}"
  export UNCHARTED_GAME_QOS="${UNCHARTED_GAME_QOS:-0}"
  export UNCHARTED_LOW_LATENCY_SYNC="${UNCHARTED_LOW_LATENCY_SYNC:-0}"

  # The Vulkan bridge used for this first ARM64 launch is installed by the GoW3 lab setup.
  if [[ -z "${VK_DRIVER_FILES:-}" ]]; then
    local icd="$HOME/Library/Application Support/GOW3Lab/runtime/current/kosmickrisp_icd.json"
    [[ -f "$icd" ]] && export VK_DRIVER_FILES="$icd"
  fi

  # Audit item 35: warn (never refuse) when this build tree is not the one its manifest describes.
  python3 "$REPO_ROOT/scripts/arm64/build_manifest.py" check --build-dir "$BUILD_DIR" --game "$GAME" \
    --game-elf "$GAME_DIR/$GAME_EXE" --gpu-lib "$GPU_BUILD_DIR/libgow3gpu.dylib" \
    --icd "${VK_DRIVER_FILES:-}" || true

  mkdir -p "$PS4_GOW3GPU_USER_DIR"
}

prepare "$GAME" "$FIRST_BUILD_DIR"

# Handoff file for this run; the runtime writes it before exiting with 101.
HANDOFF="${UNCHARTED_LOADEXEC_FILE:-$HOME/Library/Application Support/UnchartedArm/loadexec.$$}"
mkdir -p "$(dirname "$HANDOFF")"
export UNCHARTED_LOADEXEC_FILE="$HANDOFF"

APP_ARGS=("$@")
child=""
stopping=0
# Stopping this script (launch_bg.sh kill, Ctrl-C) stops the running game as well.
trap 'stopping=1; [[ -n "$child" ]] && kill -TERM "$child" 2>/dev/null || true' TERM INT HUP

while true; do
  rm -f "$HANDOFF"
  cd "$BUILD_DIR"
  # U2 consumes scalar-copy results while preparing subsequent shader resources.
  # Match the PC renderer's ordering before walking those tables.
  scalar_copy_ordered_default=0
  if [[ "$GAME" == u2 ]]; then
    scalar_copy_ordered_default=1
  fi
  UNCHARTED_SCALAR_COPY_ORDERED="${UNCHARTED_SCALAR_COPY_ORDERED:-$scalar_copy_ordered_default}" \
    ./ps4_app ${APP_ARGS[@]+"${APP_ARGS[@]}"} &
  child=$!
  status=0
  wait "$child" || status=$?
  if [[ "$stopping" -eq 1 ]]; then
    wait "$child" 2>/dev/null || true
    exit "$status"
  fi
  if [[ "$status" -ne 101 || ! -s "$HANDOFF" ]]; then
    exit "$status"
  fi

  # Read the handoff: the guest path first, then the argv. ps4_app gets the path as argv[0] and
  # the remaining guest arguments after it.
  target_path=""
  handoff_args=()
  line_no=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    if (( line_no == 0 )); then
      target_path="$line"
    else
      handoff_args+=("$line")
    fi
    line_no=$((line_no + 1))
  done < "$HANDOFF"
  case "$(basename "$target_path")" in
    eboot.bin)              next_game=u1 ;;
    big2-ps4_Shipping.elf)  next_game=u2 ;;
    big3-ps4_Shipping.elf)  next_game=u3 ;;
    *) printf 'STOP: sceSystemServiceLoadExec asked for an unknown executable: %s\n' "$target_path" >&2; exit 1 ;;
  esac
  printf '[run.sh] game switch: %s -> %s (%s)\n' "$GAME" "$next_game" "$target_path"
  GAME="$next_game"
  # A direct launch passes no arguments. The collection's extra argument (ispartofuccollection) makes the
  # child skip the logo movie and stay grey (measured), so the child gets none unless asked for.
  APP_ARGS=()
  if [[ "${UNCHARTED_KEEP_LOADEXEC_ARGV:-0}" == "1" ]]; then
    APP_ARGS=("$target_path")
    if (( ${#handoff_args[@]} > 1 )); then
      APP_ARGS+=("${handoff_args[@]:1}")
    fi
  fi
  prepare "$GAME" "$(handoff_build_dir "$GAME")"
done
