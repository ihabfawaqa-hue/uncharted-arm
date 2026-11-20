#!/usr/bin/env bash
# Launch a game in the background for agent test runs.
# Usage: scripts/arm64/launch_bg.sh <run dir> [VAR=value ...]
# Creates <run dir>/{dump,triggers}, an empty pad.ctl, sets the standard 2560x1440 test
# environment plus any VAR=value overrides, starts scripts/arm64/run.sh with output in
# <run dir>/launch.log, and prints the game's PID.
set -euo pipefail

[[ $# -ge 1 ]] || { echo "usage: $0 <run dir> [VAR=value ...]" >&2; exit 2; }
P="$1"; shift
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
mkdir -p "$P/dump" "$P/triggers"
[[ -e "$P/pad.ctl" ]] || : > "$P/pad.ctl"

export PS4_OUTPUT_WIDTH=2560 PS4_OUTPUT_HEIGHT=1440
export GOW3_OUTPUT_RES=2560x1440 GOW3_INTERNAL_WIDTH=2560 GOW3_INTERNAL_HEIGHT=1440
export GOW3_DUMP_DIR="$P/dump" GOW3_FRAME_DUMP_TRIGGER="$P/triggers/display" GOW3_FRAME_DUMP_MAX=400
export PS4_PAD_CTL="$P/pad.ctl" PS4_SAVEDATA_DIALOG_AUTO=0
# Test runs are silent by default; pass PS4_AUDIO_MUTE=0 to hear the game.
export PS4_AUDIO_MUTE=1
# Experimental low-latency sync (spin-before-block, condvar spin): off for test runs until proven;
# pass UNCHARTED_LOW_LATENCY_SYNC=1 to test it.
export UNCHARTED_LOW_LATENCY_SYNC="${UNCHARTED_LOW_LATENCY_SYNC:-0}"
# The game-mode block (App Nap activity + QoS/time-constraint threads) made a run never present a
# frame (flips=0) in the sync agent's repro; off for test runs until the culprit switch is fixed.
export UNCHARTED_GAME_ACTIVITY="${UNCHARTED_GAME_ACTIVITY:-0}"
export UNCHARTED_GAME_QOS="${UNCHARTED_GAME_QOS:-0}"
for kv in "$@"; do
  [[ "$kv" == *=* && "${kv%%=*}" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || { echo "bad VAR=value: $kv" >&2; exit 2; }
  export "$kv"
done
if [[ -n "${UNCHARTED_ARM64_BUILD_DIR:-}" && "$UNCHARTED_ARM64_BUILD_DIR" != /* ]]; then
  export UNCHARTED_ARM64_BUILD_DIR="$REPO_ROOT/$UNCHARTED_ARM64_BUILD_DIR"
fi

cd "$REPO_ROOT"
nohup scripts/arm64/run.sh > "$P/launch.log" 2>&1 &
echo "$!"
