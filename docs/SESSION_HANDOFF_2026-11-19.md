# Session handoff — Uncharted ARM64 port, 2026-11-19

Written for an AI assistant (e.g. ChatGPT) picking this work up cold. Permanent copies of the supporting files (Sol's full audit, the agent rules incl. the lock procedure, and the screenshot helper `shot.py`) are in `docs/handoff-2026-11-19/`; the `/private/tmp/...scratchpad/` paths below are temporary originals. Everything here was true when written; verify against the code and logs before relying on it ("the code is the authority").

## 0. State at end of 2026-11-19 session

Where this section disagrees with §4 or §7 below, this section is current. Facts were verified by agents on 2026-11-19.

**Build**
- `scripts/arm64/build.sh` is fixed. The `main()` guard now sits at the end of `scripts/arm64/patch_generated_runtime.py`.
- The direct-memory legacy switch (`patch_direct_mem_legacy_switch`, line 4892) and exact-release (`patch_direct_mem_exact_release`, line 4735) now combine into: `length == 0 || (uncharted_legacy_direct_mem() ? length > curr->size : length != curr->size)`.
- `out/u2-clean` and `out/u3-clean` build from scratch with `build.sh`.

**U2 Among Thieves (priority)**
- Logo, title, main menu and the New Game flow reach the opening level "A Rock and a Hard Place" (flip 2500+).
- `UNCHARTED_SRT_DEPENDENCY_ORDER` now defaults on (`=0` disables). Implemented in `patch_arm64_srt_dependency_order` (`scripts/arm64/patch_gow3_gpu.py:3392`). The roof speckle is gone.
- OPEN, terrain and environment missing: compute shader `0x43b8ee5e` writes an all-zero target at `0x11458f0000` (1920x1080 R16G16B16A16F), although its depth input `0x1132438000` and HDR input `0x11478e0000` are non-empty. 58 SRT reads of that shader stay unresolved. The shader is read by pass 33 (161 draws).
- OPEN, title flicker: not yet diagnosed.

**U3 Drake's Deception**
- Reaches the title, the menu and the difficulty screen, then a long loading spinner, then black. The cutscene is not reached.
- The old tree `out/u3-translation` froze at 100% CPU around flip 1200. `out/u3-clean` did not freeze.

**U1 Drake's Fortune**
- Reaches the Collection title. U1 gameplay has not been retested.
- U1 to U2 game switch: the U2 child shows a grey screen. HYPOTHESIS (not verified): the argv passed by the switch, `ispartofuccollection`, is wrong for U2.

**New this session**
- `patch_vfs_casefold` (`scripts/arm64/patch_generated_runtime.py:4929`). `UNCHARTED_VFS_CASEFOLD=0` disables it. It fixes 4 failed `Train_Wreck_b` texture opens. About 100 other failed opens in U2 are genuinely missing files, not case mismatches.

**Test procedure**
- Launch with `scripts/arm64/launch_bg.sh <fresh run dir> UNCHARTED_GAME=u2 UNCHARTED_ARM64_BUILD_DIR=out/u2-clean [VAR=value ...]`. Use a new run directory every time and kill only the PID it prints.
- Input: append lines to `<run dir>/pad.ctl` after launch. Format: `p <hexmask> <ms> [lx ly [rx ry]]` and `w <ms>`. Masks: Cross=4000, Circle=2000, Options=8, Up=10, Down=40.
- Screenshot: run `python3 -I` on the `shot.py` copy in `docs/handoff-2026-11-19/`, with the run directory and an output PNG path.
- Shared lock: `/private/tmp/uncharted-arm-game.lock`. Create it with `mkdir` as its own command, check `pgrep -x ps4_app` before any build or run, and remove it with `rmdir` as soon as the step ends. Only one game runs at a time.

**Constraints (unchanged)**
- Never modify the game files. Never touch the GoW3 repo or the GoW3 save. Nothing is committed. Keep the output at 2560x1440.

## 1. Goal and constraints

- Goal: make Uncharted: The Nathan Drake Collection (PS4, CUSA02320) **playable** on Apple Silicon via an ARM64 static recompilation. Three games: **u1** Drake's Fortune (`eboot.bin`, also the Collection menu), **u2** Among Thieves (`big2-ps4_Shipping.elf`), **u3** Drake's Deception (`big3-ps4_Shipping.elf`). Current priority (user's choice): **u2**.
- Host output must stay **2560×1440** (`PS4_OUTPUT_WIDTH/HEIGHT`, `GOW3_OUTPUT_RES`, `GOW3_INTERNAL_WIDTH/HEIGHT`).
- Never modify the game files (`/Volumes/1TB/Uncharted_The_Nathan_Drake_Collection_CUSA02320_extracted/CUSA02320`, read-only NTFS; scripts auto-detect it, it was briefly mounted at `/Volumes/disk4s1`).
- Never touch the user's God of War 3 save (`~/Library/Application Support/PS4Recomp/saves/God of War__ III Remastered [CUSA01623]`) or the GoW3 reference repo `/Users/ihabfawaqa/Downloads/gow3-arm64-runtime-int` (read-only reference; it supplies the recompiler, the runtime template and the original GPU library).
- Nothing is committed. Repo `/Users/ihabfawaqa/Downloads/uncharted-arm`, branch `main`. Do not commit, reset or discard without the user's say-so.
- The user works with coordinated sub-agents (they asked for Haiku at medium effort) and reads only their final reports. External reviewers (Gemini, "Sol") have produced analyses; Sol's audit is reproduced in §6.

## 2. How the port works

- `scripts/arm64/build.sh` (UNCHARTED_GAME=u1|u2|u3): translates the guest ELF with the PS4Recomp recompiler into `out/<game>-translation/code_NNN.s`, rsyncs the GoW3 host runtime into the tree, runs `scripts/arm64/patch_generated_runtime.py`, generates `build.ninja`, builds `ps4_app`. For u1 it also builds the GPU library. **Do not run build.sh on the existing trees casually**: it re-translates and `rsync --delete`s the runtime, discarding any hand-applied state (all changes are meant to be in the patch scripts, so a full rebuild should reproduce them, but that has not been verified end to end).
- Build trees: `out/u1-translation`, `out/u2-translation`, `out/u3-translation` (each with `ps4_app`), plus experimental `out/u2-nosleep`. Translated code: `code_NNN.s` → peephole → `code_NNN.opt.s` (what is assembled). Each guest x86 instruction appears as a `// 0x<addr>: <disasm>` comment; functions are `_fn_0x<addr>`; guest memory is x28-relative. Import table: `guest_modules.c`.
- GPU library: `out/u1-translation/gow3gpu-source/gpu` (heavily modified shadPS4 Vulkan renderer), built to `out/u1-translation/gow3gpu-build-arm64/libgow3gpu.dylib`, **shared by all three games**, running on the KosmicKrisp Vulkan-on-Metal driver (`~/Library/Application Support/GOW3Lab/runtime/current/`).
- All local changes are scripted:
  - `scripts/arm64/patch_generated_runtime.py` — runtime and guest-code patches (idempotent functions, registered per game in `main()`). Apply single functions with a python one-liner, then `ninja -C out/<game>-translation ps4_app`.
  - `scripts/arm64/patch_gow3_gpu.py` — GPU library patches; apply with `python3 scripts/arm64/patch_gow3_gpu.py --root out/u1-translation/gow3gpu-source/gpu`, build with `cmake --build out/u1-translation/gow3gpu-build-arm64 --parallel 4`.
  - `scripts/arm64/runtime/libSceVideodec2/ps4_videodec2.c` — FFmpeg movie decoder written for this port.
  - `scripts/arm64/run.sh` — launcher; now a relaunch loop for game switching (see §4).
  - `scripts/arm64/launch_bg.sh <run dir> [VAR=value ...]` — test launcher: standard 2560×1440 env, frame-dump trigger, pad control file, prints PID.
- Reference that WORKS on x86-64 PC: the upstream PC port in the same repo, `src/` (its own PS4 library implementations, `src/probe.c` game patches) and `gpu/shadps4`.
- Permissions: `.claude/settings.local.json` allows the cmake/ninja builds and `launch_bg.sh`.

## 3. Testing tools and conventions

- Shared machine lock: only one game at a time; hold `/private/tmp/uncharted-arm-game.lock` (create with `mkdir ... && echo LOCK_ACQUIRED || echo LOCK_BUSY` as its own command) for every build of ps4_app/dylib and every game run; release with `rmdir`. Agent rules file: `/private/tmp/claude-501/-Users-ihabfawaqa-Downloads-uncharted-arm/9415e299-7fe0-4f81-9c65-f4d586ba2864/scratchpad/agent_rules.md` (temp location; may be cleaned).
- Input: append lines to `<run dir>/pad.ctl` after launch: `p <hexmask> <ms> [lx ly [rx ry]]` (Cross=4000, Circle=2000, Options=8, Up=10, Down=40), `w <ms>`.
- Screenshot: `.../scratchpad/shot.py <run dir> <out.png>` (writes a half-size PNG of the host window; "no dump produced" = no frame presented).
- Useful opt-in env vars: `UNCHARTED_FLIP_RATE=1` (timestamp per flip), `UNCHARTED_TRACE_TICK_WORK=1` (GPU work per submission, dumped at a stall), `UNCHARTED_TRACE_SUBMIT_FENCE=1`, `UNCHARTED_TRACE_CS_INPUTS=<hex shader keys>`, `UNCHARTED_SKIP_CS=<hex keys>` (diagnostic only), `UNCHARTED_GNM_TRACE=1`, `UNCHARTED_COMPUTE_TRACE=1`, `UNCHARTED_WAIT_BT=1`, `UNCHARTED_CHECK_COPY_OVERLAP=1`, `UNCHARTED_TRACE_SRT=1`.
- Switches for new behaviour: `UNCHARTED_DENSE_PREBIND` (default on), `UNCHARTED_WORKGROUP_SPLIT=1` (opt-in, did not help), `UNCHARTED_EOP_LEGACY=1`, `UNCHARTED_LEGACY_SYNC=1`, `UNCHARTED_GNM_REAL_WAITS=1` (opt-in in source; see regression below), `UNCHARTED_LEGACY_GNM_WAITS=1`, `UNCHARTED_PATCH_EOP_TICK=0`, `UNCHARTED_JOB_LOCK_WAIT_MS=<ms>` (default 0), `UNCHARTED_PATCH_JOB_LOCK_WAIT=0`, `UNCHARTED_JOB_IDLE_SLEEP` (patch-time only).

## 4. Current state (as of this handoff)

### u2 Among Thieves (priority)
- Boots, plays the logo movie (~59 fps), shows title, main menu, Continue/New Game, offline notice.
- **Old wall (likely fixed):** in every run, ~1,000–1,200 frames in (title load) a GPU submission never completed ("semaphore wait stuck: ... wants tick N, counter N-1", sometimes "Device lost"). Capture showed: first outstanding submission submitted OK, no wait semaphores, fence and timeline both pending (GPU never finished it); it contained buffer copies (0x48 and 0x24000 bytes), compute dispatch 0x7d7e7206 (dims 4,1,1) and ~240 other records. Ruled out: loop bound (max 3 across 3,774 records), workgroup size (split didn't help), event routing, worker idle-sleep patch, 4K/16K page tracker, overlapping copies, Metal errors (none reported).
- **Fix that got past it:** `patch_dense_prebind` (Sol item 2): binding restarts when a dense-arena buffer migration happens mid-bind. One run with it reached 4,220 frames and the opening cinematic; the matching run without it froze at 1,204. **A verifier agent was running a 3-vs-3 A/B to confirm** — check its result (run dirs `/private/tmp/uncharted-arm-*`, look for `[flip-rate]` counts and "semaphore wait stuck").
- **Current problems (user-reported):** the title screen's lighting flickers; in the opening sequence only the train car and Nate render, the environment is missing (flat pale grey). A rendering agent was assigned Sol items 3, 5, 8, 10, 11, 12, 13 (SRT fallbacks returning zero / unresolved descriptors — 16 shaders took the fallback in one run, mostly fragment; dynamic BDA address bugs; shader cache key missing the direct-memory mode; DMA-patched dispatch sizes; PM4 wait/release failures; present wait stage).
- Gameplay control not yet verified.

### Regression to fix first
- Since a change for Sol item 28 (real `sceGnmInsertWaitFlipDone` / `sceGnmComputeWaitOnAddress` waits), u1/u2 stop at ~frame 1 with repeated "WaitRegMem stuck: mem 0x1f01000". The source now makes the real waits opt-in (`UNCHARTED_GNM_REAL_WAITS=1`), **but the binaries may not have been rebuilt yet**. Until confirmed, run with `UNCHARTED_LEGACY_GNM_WAITS=1`. Hypothesis: the game waits on the label of the buffer currently on screen, which only resets on the next flip.

### u1 Drake's Fortune
- Boots through logos, Collection title, game select, its own menus (a save "Ambushed" exists), starts the first level load, then historically hit the same GPU-stall signature. Not retested since the dense-prebind fix.
- **Game switching works:** `patch_system_service_loadexec` writes a handoff and exits; `run.sh` relaunches the chosen game (verified u1 → u2 reached u2's start-up code; the u2 screen after the switch was grey, possibly the regression above).

### u3 Drake's Deception
- Reaches its opening pub cutscene; skipping it (pause menu → Skip Movie) froze with the same GPU-stall signature. Not retested since the fixes.

## 5. Work completed today (all uncommitted; in the two patch scripts unless noted)
- Startup: GPU end-of-pipe events now carry data=id, routed per source (graphics 0x40, compute pipe N → N), compute RELEASE_MEM completions forwarded (`patch_gnm_eop_event_data`, `patch_eop_source_delivery`, `patch_eop_source_channel`).
- FFmpeg `libSceVideodec2` (tracked guest writes, handle generations, proper drain); unresolved-import routing (also scans `guest_modules_synth.s`); `sceSaveDataMount` routed.
- GPU write-back through an unprotected alias with a self-test; fault signal unblocked before recovery; migrated buffers retired not destroyed; texture readback writes outside the lock; tick-work and submission tracing; dense prebind; failed readback/submit/copy handling (Sol 4, 7, 15).
- Upstream patches ported by pattern: frame-begin `m_gfxEopTick` wait (all games; u2 at 0x55479a), job render-context wait (default off; the upstream render-context gate is not ported — Begin/End found at u2 0x596c97/0x596dcf). The null-job guard has no matching bytes in any game.
- Runtime sync/events (Sol 6, 18–22, 29): equeue one-entry-per-key with growth and refcounted delete, GNM event registration in place, semaphore timed-wake recheck, event-flag cancellation, CAS lazy init, Orbis error codes for `scePthread*`, cxa guard ordering, thread cancel semantics, VideoOut close drain, ordered compute doorbells.
- System libraries (Sol 33, 30, 31, 16, 32, 28): LoadExec handoff + run.sh loop; AIO wait-any/deadline/publication; VFS slot reuse and SaveDataMount2 rollback; direct-memory validation; AudioOut/AJM batch fixes; GNM real waits (now opt-in, see regression).
- pthread_condattr init/destroy; crash guards for unresolved GNM/Razor imports; iovcnt bounds; script game-dir detection.
- Diagnostics listed in §3.

Still open from Sol's audit: 3, 5, 8, 10–13 (rendering agent); 14, 23, 25, 26, 27, 34, 35 and gaps in 16/20/30 (a "remaining items" agent was started); 17 (16-byte-crossing access scheme) not started; 24 (STD/FCOS) investigated, sites appear unreachable.

## 6. Sol's audit (external read-only review), condensed
Full text: `/private/tmp/claude-501/-Users-ihabfawaqa-Downloads-uncharted-arm/9415e299-7fe0-4f81-9c65-f4d586ba2864/scratchpad/sol_audit.md` (temp location — copy it if needed). Key items: (1) copy/dispatch batch never completes in the Vulkan-on-Metal path; (2) dense-arena migration splits one dispatch's view of the same bytes; (3) compute command snapshots lose DMA-patched dispatch dimensions; (4) scheduler publishes ticks for failed submits; (5) residency callback re-enters submission under submit_mutex; (6) compute ring doorbell ordering/publication; (7) uploads publish stale data after failed reads; (8) PM4 wait/release failures; (9) trace limitations; (10) SRT fallback returns zero / unresolved descriptors; (11) dynamic BDA address and residency-bitmap bugs; (12) shader cache key omits direct-memory mode; (13) present wait stage; (14) u2 mesh-index crash at 0xa93d1a (seen only with shaders skipped); (15) DownloadMemory clears dirty ranges after failed writes; (16) direct-memory map/release; (17) 16-byte-crossing fixup; (18–22) equeue, semaphore, event-flag, lazy init/errno, cxa guard/cancel; (23) fiber validation; (24–27) translator gaps, silent INT 0x41 assertions, GoW3 peephole replacements, unbounded frame-begin wait; (28) GNM shims that bypass waits; (29) VideoOut clock/close; (30) AIO; (31) VFS slots; (32) AudioOut/AJM; (33) LoadExec; (34) lying stubs; (35) build artefact mixing.

## 7. Recommended next steps
1. Confirm the GNM-wait regression fix is built (u1/u2/u3 `ps4_app` newer than the source change) and that u2 reaches the title with no "WaitRegMem stuck" lines and no `UNCHARTED_LEGACY_GNM_WAITS`.
2. Read the verifier's A/B result for `UNCHARTED_DENSE_PREBIND`; if confirmed, keep it on.
3. Read the rendering agent's report; the missing environment and title flicker are the u2 blockers now.
4. Drive u2 into gameplay and check control (left stick moves Nate).
5. Retest u1's first level and u3's cutscene skip with the current builds.
6. Then consider a full clean rebuild per game with `build.sh` to confirm the patch scripts reproduce the trees (do it into new build dirs first, e.g. `UNCHARTED_ARM64_BUILD_DIR=out/u2-clean`).
7. Commit only when the user asks.
