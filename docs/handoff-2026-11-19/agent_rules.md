# Shared rules for agents working on the Uncharted ARM64 port

Repo: /Users/ihabfawaqa/Downloads/uncharted-arm (branch main, lots of uncommitted work). NEVER commit, push, stash, reset or discard. Never touch the game volume (/Volumes/1TB/...) or /Users/ihabfawaqa/Downloads/gow3-arm64-runtime-int (read-only reference), or "~/Library/Application Support/PS4Recomp/saves/God of War__ III Remastered [CUSA01623]".

## Reading
Read only what you need: grep and line ranges. Never read whole logs, code_*.s files, or large sources. Do not re-read what you have already seen unless an edit fails to match or a build error points there.

## How changes are made
- Host runtime changes: idempotent patch functions in scripts/arm64/patch_generated_runtime.py (existing style: read file, return early if already applied — or give an upgrade path when changing already-patched code —, exact-anchor replace, raise SystemExit if the anchor is missing; register in main() for every game it applies to). Apply ONLY your functions to the trees with a python one-liner, e.g. `cd /Users/ihabfawaqa/Downloads/uncharted-arm && python3 -c "import sys; sys.path.insert(0,'scripts/arm64'); from pathlib import Path; import patch_generated_runtime as p; [p.patch_xxx(Path(d)) for d in ('out/u1-translation','out/u2-translation','out/u3-translation')]"` (check each function's argument: some take the tree root, some a file path). Then `ninja -C out/u2-translation ps4_app` (and u1/u3 when your change applies there).
- GPU library changes: idempotent patch functions in scripts/arm64/patch_gow3_gpu.py, applied with `python3 scripts/arm64/patch_gow3_gpu.py --root out/u1-translation/gow3gpu-source/gpu` (running it twice must change nothing), built with `cmake --build out/u1-translation/gow3gpu-build-arm64 --parallel 4`. One dylib serves all three games.
- NEVER run scripts/arm64/build.sh on out/u1-translation, out/u2-translation or out/u3-translation (it re-translates and rsyncs --delete over the trees).
- Other agents edit the same two patch scripts at the same time. Add NEW functions; make small targeted edits; never rewrite, reorder or revert functions you did not write. If an edit's anchor no longer matches, re-read just that region.
- New behaviour that could regress should have an environment-variable switch (document it in your report). Diagnostics must be opt-in and cost nothing when off.

## Shared machine lock (strict)
Only one game may run at a time, and rebuilding ps4_app or libgow3gpu.dylib breaks a running game. Hold the lock for every ninja/cmake build step and every game run:
1. As its OWN command: `mkdir /private/tmp/uncharted-arm-game.lock && echo LOCK_ACQUIRED || echo LOCK_BUSY`
2. Proceed only after LOCK_ACQUIRED and with `pgrep -x ps4_app` printing nothing. If a ps4_app is running without the lock, the user may be playing: do not touch it, wait.
3. On LOCK_BUSY, wait without ending your turn: commands of at most 90 s, e.g. `for i in $(seq 9); do [ -d /private/tmp/uncharted-arm-game.lock ] || break; sleep 10; done; ls -d /private/tmp/uncharted-arm-game.lock 2>/dev/null; pgrep -x ps4_app`, up to 60 minutes. The lock is stale only if no ps4_app, cmake or ninja has been running for 2+ minutes.
4. Release with `rmdir /private/tmp/uncharted-arm-game.lock` as soon as the step ends. Do all reading and editing WITHOUT the lock.
If a build or launch command is denied by the permission system, report that and stop; do not work around it.

## Running a game
Launch with the helper (it sets the standard 2560x1440 test environment and prints the PID):
`scripts/arm64/launch_bg.sh /private/tmp/uncharted-arm-<topic>-<N> UNCHARTED_GAME=u2 UNCHARTED_ARM64_BUILD_DIR=out/u2-translation [MORE_VAR=value ...]`
Use a FRESH run directory every time. Kill only the PID it printed. Keep each run under 10 minutes. No single sleep over 100 s.
- Input: append lines to <run dir>/pad.ctl AFTER launch: `p <hexmask> <ms> [lx ly [rx ry]]` (Cross=4000, Circle=2000, Options=8, d-pad Up=10, Down=40; sticks 0..255, 128 centre), `w <ms>`.
- Screenshot: `python3 -I /private/tmp/claude-501/-Users-ihabfawaqa-Downloads-uncharted-arm/9415e299-7fe0-4f81-9c65-f4d586ba2864/scratchpad/shot.py <run dir> <run dir>/<name>.png`, then view the PNG with the Read tool. "no dump produced" = no frame presented within 10 s.
- Among Thieves (u2) baseline today: logo movie, then the title ("Press X to Begin"), then about 1,000-1,200 frames in (title load) frames stop for good: "semaphore wait stuck: thread ... wants tick N, counter N-1", sometimes "Device lost". Useful opt-in traces already in the build: UNCHARTED_FLIP_RATE=1 ("[flip-rate] flip=N mono_ms=T"), UNCHARTED_TRACE_TICK_WORK=1 (work per GPU tick, dumped at the stall), UNCHARTED_TRACE_CS_INPUTS=<hex shader keys>, UNCHARTED_GNM_TRACE=1, UNCHARTED_COMPUTE_TRACE=1, UNCHARTED_WAIT_BT=1.
- Path to gameplay: title → Cross → main menu → Cross (New Game / Continue) → Cross on the offline notice → Cross (game mode) → Cross (difficulty) → opening; Options opens a pause menu with "Skip Movie" (d-pad Down then Cross). One press per step, screenshot after each.

## Report
Your final message is the only thing the coordinator reads. Mark every claim DEMONSTRATED (code you read, a log line, a screenshot you viewed) or HYPOTHESIS. Give file:line, patch function names, environment switches, build results, run directories and log line numbers.
