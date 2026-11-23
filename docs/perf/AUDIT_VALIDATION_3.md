# Audit validation 3: issues #13-#24, Section 3, Verification Ledger

Date: 2026-11-23. Read-only pass. Nothing was built, run, or edited, and the lock file was not touched.

Audited document: `docs/perf/SOL_AUDIT_PDF_TEXT.txt` (extracted from `docs/U2_60FPS_PERFORMANCE_AUDIT.pdf`).

Verdict key: CONFIRMED (matches source or log), WRONG (contradicted), PARTLY (direction right, number or scope wrong), UNVERIFIABLE (no evidence in repo or logs).

Line anchors in the audit have drifted. The "now" anchors below are the current lines in the staged tree `out/u1-translation/gow3gpu-source/gpu/shadps4/video_core` unless noted. Logs read: `/private/tmp/uncharted-arm-{uma-off-1,uma-off-2,uma-off-3,uma-on-1,uma-on-2,uma-on-3,texdl-on,trace-on,scopyT1,gm-off-1,series-2-allon-a1,m-base-1,repro-1,ll-base-1}/launch.log`.

Missing: `/private/tmp/uncharted-arm-V/launch.log`. Every audit claim that rests only on the V run (the 1080p question, the 8.94 vs 11.94 fps figure, the migration 1.00 s figure at "launch.log:15567") is UNVERIFIABLE.

Recomputation scripts (scratch, not part of the repo): `/private/tmp/claude-501/-Users-ihabfawaqa-Downloads-uncharted-arm/9415e299-7fe0-4f81-9c65-f4d586ba2864/scratchpad/{recompute,fps,intervals,sync,frame}.py`.

## Claim table

| # | Audit claim | Verdict | Evidence |
|---|---|---|---|
| 13a | `vk_pipeline_common.cpp:26-72`: every draw serializes descriptor writes into RecordChunk, then replays pushDescriptorSetKHR | CONFIRMED (deferred path only) | Lines 26-47 copy writes into `scheduler.RecordData` only when `IsRecordingDeferred()`. Otherwise line 17-21 records the call directly. Push descriptors are present on this device (no "unavailable" warning in any log). |
| 13b | pushDescriptorSetKHR / KosmicKrisp cost per draw, about 1-2 ms/flip | UNVERIFIABLE | No Instruments profile in the repo. |
| 13c | setVertexInputEXT emitted per draw at `vk_rasterizer.cpp:3135-3168` | WRONG | The call is at `vk_rasterizer.cpp:2847`, inside `EmitVertexBuffers` (2833). It is gated on `instance.IsVertexInputDynamicState()` (2842). The log says `vk_instance.cpp:314 ... Extension VK_EXT_vertex_input_dynamic_state unavailable.` in all 5 U2 logs checked. So the vertex-input half of #13 never runs on this device. |
| 14a | SubmitExecution order: EndRendering, SyncRecording, WaitHostCopies, queue submit, Refresh, Invalidate | CONFIRMED | `vk_scheduler.cpp:759` EndRendering, `:766` SyncRecording, `:770` WaitHostCopies, `:824` vkQueueSubmit, `:875` `work_semaphore.Refresh()`, `:878` AllocateWorkerCommandBuffers, which calls `dynamic_state.Invalidate()` at `:638`. |
| 14b | Sync round trip 157 us; pipelined 67-76 us per submit | CONFIRMED (design doc) | `docs/UMA_ZERO_COPY_DESIGN.md:13`. Not re-measured. |
| 14c | 4-6+ submits per flip | PARTLY | Leaf `scheduler.SyncRecording` runs 18,675 times in uma-on-3, which is 3.1 per flip (6,106 flips). That suggests about 3 submits per flip. `GOW3_SUBMIT_TRACE` was not in any log, so this is inferred. |
| 14d | `work_semaphore.Refresh()` right after submit is redundant | CONFIRMED | `vk_semaphore.cpp:48-66` is a `getSemaphoreCounterValue` query. `Wait()` refreshes on demand (`:73`, `:141`), so removing the call after submit is safe. |
| 14e | Removing it plus Finish fixes gains 0.8-1.8 ms/flip | WRONG (overstated) | Total `SyncRecording` is 0.64 ms/flip inclusive. One counter query per submit (about 3 per flip) should be tens of microseconds. Realistic gain is at most about 0.1-0.2 ms/flip. |
| 14f | Removing the 3 Finish families collapses submits to 1-2 per flip | UNVERIFIABLE | `SyncRecording` and `WaitHostCopies` run in every submit, so they survive any Finish removal. |
| 15a | Present path: eAllCommands to eTransfer barrier, clearColorImage on full swapchain, second barrier, blitImage, third barrier | CONFIRMED | `vk_presenter.cpp:~776-850`. Clear at `:808`, unconditional. Blit at `:815`, letterboxed by `MakeImageBlitFit` (`:123`). Post barrier `eTransfer` to `eAllCommands` at `:846-847`. |
| 15b | Clear is redundant when the blit covers the full swapchain (16:9 on 2560x1440) | CONFIRMED | The blit fully overwrites the swapchain when the aspect matches, so skipping the clear and its barrier is safe in that case. |
| 15c | Narrow the post barrier to eBottomOfPipe | PARTLY | The barrier to eBottomOfPipe is the overlay-only `to_present` barrier (`:861-862`), with source `eColorAttachmentOutput`. The post-blit barrier goes to eAllCommands. |
| 15d | Presenter cost 0.6-1.2 ms GPU per frame | UNVERIFIABLE (likely high) | No Metal trace. Clearing 2560x1440 RGBA8 is about 14.7 MB of writes, roughly 0.1-0.2 ms bandwidth-bound. |
| 16a | `run.sh:89` GOW3_PRECISE_SHADER_MATH=0 is default | CONFIRMED (line moved) | `run.sh:84`. The default is fast math on KosmicKrisp (`vk_pipeline_cache.cpp:342-346`). |
| 16b | UNCHARTED_FAST_COMPUTE_MATH A/B is available | WRONG as stated | The switch exists only in `scripts/arm64/patch_gow3_gpu.py:7590-7602`. It is absent from the staged source and from `libgow3gpu.dylib` and `ps4_app` (`strings` count 0). It needs a rebuild with the patch applied. |
| 16c | Flag was "toggled off in Variant V" | UNVERIFIABLE | Requires the missing V log. |
| 16d | `AllocateWorkerCommandBuffers` calls `dynamic_state.Invalidate()` on every submit | CONFIRMED | `vk_scheduler.cpp:638`, reached from `:878`. |
| 16e | Invalidate re-emits about 15 Vulkan dynamic-state commands | UNVERIFIABLE | `Invalidate()` sets 30 dirty flags (`vk_scheduler.h:404-440`). How many become commands depends on the state. |
| 16f | vk_presenter.cpp:160-185 relates to shader compile warmup, and steady-state compiles are 0 | CONFIRMED | Lines 160-185 are warmup at startup. Sampled Frame stats lines show "0 shader/pipeline compiles". |
| 17a | No sparse residency buffers (`vk_instance.cpp:277-285`) | CONFIRMED | Log: `vk_instance.cpp:284 CreateDevice: Vulkan sparse buffer residency is unavailable; BufferCache will use resident-range VkBuffers`. |
| 17b | eGeneral fallback if VK_EXT_attachment_feedback_loop_layout is absent | WRONG as applied | No "unavailable" warning names the feedback-loop extensions. `vk_instance.cpp:348-350` enables them. |
| 17c | D32S8 and MSAA backing-swap overhead | UNVERIFIABLE | No `backing_swaps` counter in the logs. |
| 17d | GOW3_INTERNAL 2560x1440 may not render U2 at 1080p (V shows scene color at 1920x1080) | UNVERIFIABLE (question stays open) | The V log is missing. The current U2 log (uma-on-3) states `Scene resolution: raster 2560x1440, half-resolution targets 1280x720, UI 1920x1080 (live)`. That contradicts the audit's default assumption, so the guest internal resolution must be measured directly. |
| 18a | run.sh disables both UNCHARTED_GAME_ACTIVITY and UNCHARTED_GAME_QOS | CONFIRMED | `run.sh:87-88` (audit said 91-93). |
| 18b | Time-constraint policy is set on the vblank thread (ps4_pad.m:980-985) | CONFIRMED | `ps4_pad.m:973-986`, called from `uncharted_game_mode_thread("vblank")` (`ps4_pad.m:998`), which `ps4_videoout.c:112` invokes. That path is gated by UNCHARTED_GAME_QOS. |
| 18c | Disabling the block also disables NSActivityLatencyCritical | PARTLY | Activity has its own gate, UNCHARTED_GAME_ACTIVITY (`ps4_pad.m:953`). It is turned off only because run.sh sets it separately. Two switches, not one block. |
| 18d | Disabling the block drops USER_INTERACTIVE on DrawRec, GpuCommandProcessor and VkRecorder | WRONG | These threads call `Gow3Threads::MakeCritical()` (`vk_draw_pipe.h:181`, `liverpool.cpp:140`, `vk_scheduler.cpp:489`), which sets QOS_CLASS_USER_INTERACTIVE with no game-mode gate (`gow3_threads.h:58-61`). Log `gm-off-1` (game mode off) thread dump shows `gow3:DrawRec`, `shadPS4:GpuCommandProcessor`, `gow3:VkRecorder`, `gow3:Copy0`, `gow3:Copy1` all at `qos=user-interactive`. |
| 18e | The block affects guest main, vblank, Frame Submission, FlipHandler and GPU Interrupts Handler threads | CONFIRMED | Gated by UNCHARTED_GAME_QOS (`ps4_pad.m:1111`), applied from `ps4_threading.c:267`. |
| 18f | The time-constraint policy caused the boot stall (flips=0) | PARTLY / not isolated | `gm-off-1` (block off) also reaches frame 120 with flips=0. `m-base-1` and `repro-1` (block on) also have 0 flips. `series-2-allon-a1` (block on) presents 5,133 flips. The stall is not reproducibly tied to the block. |
| 18g | Re-enable ACTIVITY=1 and QoS for GPU threads for 0.5-2 ms/flip | PARTLY | GPU render threads already run at user-interactive, so QoS work gains nothing there. Only the App Nap and timer-coalescing effect of ACTIVITY=1 is a real lever. It needs an isolated A/B (ACTIVITY=1 alone, QOS=0). Gain UNVERIFIABLE. |
| 19a | Vblank thread ticks at 60 Hz (ps4_videoout.c:110-145) | CONFIRMED | `ps4_videoout.c:110-118`, absolute deadlines at 1/60 s. |
| 19b | Flips route directly to VideoOutDriver::SubmitFlip when gow3gpu_videoout_active(), bypassing the min-duration pacing | CONFIRMED | `ps4_videoout.c:575-600`. |
| 19c | U2 may call sceVideoOutSetFlipRate(1) (30 Hz) | WRONG for these runs | `ps4_videoout.c:432` logs `[videoout] SetFlipRate(handle, rate)` whenever the rate changes from the default 0 (`:242`). The string appears in none of the 5 U2 logs checked. U2 keeps 60 Hz. |
| 19d | Frames snap to 30 Hz | CONFIRMED as observed, cause open | Inter-flip interval histogram. uma-off-1: 30.8% of intervals in 11-20 ms, 41.2% in 29-40 ms. texdl-on: 32.6% and 46.1%. trace-on: 32.3% and 43.8%. The double-vblank snap is real, but it is not caused by SetFlipRate. |
| 20a | Wake-to-run latency is about 6-8 us | UNVERIFIABLE from repo | The 11-20 handoff records the wake-latency agent but no number. The figure is given in the task context. |
| 20b | Guest job workers use 2-3% CPU each | WRONG (in the sampled dumps) | 30 `[gm-threads]` samples for NdJob workers across logs show CPU 0.0-0.2%. |
| 20c | UNCHARTED_WAIT_SPIN and UNCHARTED_LOW_LATENCY_SYNC default to 0 | CONFIRMED | `ps4_pad.m:1091-1093` (default off), `run.sh:89` sets 0. Recommendation to keep them off is correct. |
| 21a | ResolveReadbacks called from buffer_cache.cpp:860, 954, 1500, 1545 | CONFIRMED (shifted) | Now `:860`, `:952`, `:1501`, `:1543`. |
| 21b | UnchartedSync::Scope and FlushRetiredBacking run before the deferred_readbacks early return (texture_cache.cpp:133-136) | CONFIRMED (shifted) | `texture_cache.cpp:139-142`. Call order is as described. |
| 21c | 515,318 calls per 5 s on DrawRec | CONFIRMED | uma-on-3 `[uncharted-sync] ... texture:ResolveReadbacks thread=DrawRec calls=515318 total_ms=15.72`. |
| 21d | 308k-515k calls per 5 s, about 2,500 per flip | PARTLY | Run totals: uma-on-1 8.05M, uma-on-2 5.11M, uma-on-3 7.73M. Per flip that is about 1,300, 830 and 1,270. Not 2,500. |
| 21e | Cost 8.8-15.7 ms per 5 s, 0.2-0.5 ms per flip | WRONG (magnitude) | Summed DrawRec time per run is 271, 186 and 284 ms, or 0.03-0.05 ms per flip. The reported total includes the instrumentation Scope itself. |
| 22a | ps4_pad.m:489, 646 uncached getenv in scePadReadState | CONFIRMED (shifted) | `ps4_pad.m:460` and `:663`, both inside `scePadReadState` (`:458`). Cost is microseconds per poll, not 0.2-0.5 ms/flip. |
| 22b | ps4_videoout.c:586 uncached getenv per flip | CONFIRMED (shifted) | `ps4_videoout.c:585`. One call per flip, negligible. |
| 22c | vk_rasterizer.cpp:3378 scheduler.CurrentTick() per bind, ungated | CONFIRMED (shifted) | `vk_rasterizer.cpp:3356`, not gated by the trace flag. Cost is trivial. |
| 22d | Duplicate UnchartedTickWork::Record in liverpool.cpp | CONFIRMED (shifted) as text, WRONG as overhead | `liverpool.cpp:311/318` and `:501/508`. `Record` and `Watch` return early on cached static flags (`vk_tick_work.h:45-46, 75, 91, 121`), so each duplicate costs a branch. |
| 22e | vk_rasterizer atomic stores and UnchartedSkipPs on every draw | CONFIRMED (shifted) | Stores at `:3001`. `UnchartedSkipPs` at `:1391`. Relaxed stores are negligible. |
| 22f | Unconditional fprintf and fflush on UMA arena creation (buffer_cache.cpp:1255) | PARTLY | It sits inside the UMA-alias branch (`buffer_cache.cpp:1254-1258`). It runs about 1,300 times per UMA run, not per flip, and it does not run in default uma-off runs (0 `arena aliased` lines). |
| 22g | Hooks add 0.2-0.5 ms per flip in total | WRONG | Combined per-flip cost of these hooks is well under 0.1 ms. |
| 23a | CollectRingBindings acquire-loads guest_write_generation per lookup | CONFIRMED | `vk_rasterizer.cpp:781`. |
| 23b | Generation is bumped by unrelated page faults or scalar copies | PARTLY | Bumped by `fetch_add` at `vk_rasterizer.cpp:4529` on every CPU-write notification (the write-fault path). Broad, as described. |
| 23c | UNCHARTED_SCALAR_COPY_WHOLE_RANGE=1 locks the texture cache and scans images on every copy | PARTLY | Default is ON (`vk_shader_hle.cpp:335-341`). The lock and scan cost is not measured. Turning it off is a correctness change (PC #38), so it is not a free win. |
| 23d | GOW3_PREP_WORKERS=0 kept off; W run 21.65 to 13.75 fps | UNVERIFIABLE | No W log in the repo. |
| 23e | Total 0.2-0.6 ms per flip | UNVERIFIABLE | No measurement. |
| 24a | Drift 31.35 to 23.02 to 31.65 across uma-off-1..3 | WRONG (not reproduced) | Flip-timestamp whole-run means: 30.88, 28.94, 32.67 fps. 5 s window medians: 30.08, 29.68, 30.18. Lowest 5 s window is about 16 fps. |
| 24b | 15-35% run-to-run variance | PARTLY | Whole-run means across the three uma-off runs span about 12%. The large swings are 5 s windows that quantize to 30 Hz, not drift. |
| 24c | Swap activity observed | CONFIRMED (now) | `vm.swapusage: total 6144M used 5139.6M`. Free pages are about 80 MB. |
| 24d | Fanless throttling from 20 W to 10 W | UNVERIFIABLE | No powermetrics log. `pmset -g therm` right now: "No thermal warning level has been recorded". No throttling is recorded. |
| 24e | GOW3_GC_BUDGET_MB as a swap mitigation | CONFIRMED (exists) | Present in `libgow3gpu.dylib` (`strings` count 1). Effect not measured. |

Additional audit numbers checked in the logs:

| Audit claim | Verdict | Evidence |
|---|---|---|
| 1x1 R32F RT: 19.72 ms avg over 5,399 calls | CONFIRMED | Recomputed from texdl-on: 5,399 lines, mean 19.72 ms. Per flip that is about 17.4 ms. Staged anchor differs by build (`texture_cache.cpp:313` in uma-on-3, `:327` in texdl-on). |
| GOW3_UMA_ALIAS=1: 78.7% lag=0, 11,787 of 14,984, 26.2 s blocked | CONFIRMED | Recomputed from trace-on: 11,787 lag=0 (78.7%), blocked sum 26,199.9 ms. |
| 1,225-1,504 aliased arenas per run | CONFIRMED (range wording) | uma-on-1 1,308; uma-on-2 1,504; uma-on-3 1,326. Off runs 0. 1,225 is texdl-on and 1,386 is trace-on. |
| Off mean 28.67 fps, on mean 28.39 fps | UNVERIFIABLE / not reproduced | From flip timestamps: off 30.83, on 30.82. The audit's values cannot be reproduced from these logs. |
| ReadBackSmallWrittenBuffers about 5.6 ms per flip, about 162 drains per 5 s | WRONG (magnitude) | uma-on-3 inclusive path 1.81 ms per flip (232,659 calls over the run). The 162 figure is not reproduced. |
| scalar_copy_hle ReadMemory 3.3-4.5 ms per flip | PARTLY | 2.9 ms per flip (uma-on-3), 1.7 (texdl-on). |
| eOp ProcessDownloadImages path | CONFIRMED | 16.8 ms per flip inclusive (uma-on-3). |
| Frame stats write faults about 1,143 per s | PARTLY | Medians 540-966 per s across runs. Max 1,479 (uma-on-3). |
| Frame stats FPS | CONFIRMED | Medians 29.5-32.2 fps. |
| GetDenseArena O(N) double scan at buffer_cache.cpp:1196-1220 | CONFIRMED | Function begins at `:1196`. |
| patch_dense_arena_fast default OFF and unapplied | CONFIRMED | Absent from the staged source, `libgow3gpu.dylib` and `ps4_app`. |
| ProcessCompute drains per packet (liverpool.cpp:850) | CONFIRMED (shifted) | Loop at `liverpool.cpp:1649-1667`, `DrainDrawPipe(ReasonCompute)` every iteration. |
| run.sh enables UNCHARTED_SCALAR_COPY_ORDERED=1 for U2 (run.sh:121) | CONFIRMED in run.sh, NO-OP in the built binary | `run.sh:127` sets it. The reader `IsOrderedScalarCopy` exists only in `patch_gow3_gpu.py:7176`. Neither the dylib nor `ps4_app` contains the string. So the claimed per-copy DrainDrawPipe does not happen in the current build. |
| UNCHARTED_COMPUTE_PACKET_DRAIN, UNCHARTED_DENSE_ARENA_FAST, UNCHARTED_DENSE_MIGRATION_QUEUE recommended in experiments | WRONG as available knobs | Only in `patch_gow3_gpu.py`. Absent from the built binaries. |
| BeginRendering hardcodes eStore | CONFIRMED | `vk_scheduler.cpp:105, 115, 124`. |
| VSync on (Fifo) by default | CONFIRMED | `gow3_settings.h:63` `vsync{true}`, `vk_swapchain.cpp:229`. |
| GOW3_FRAMES_AHEAD default 1 | CONFIRMED (comment) | `vk_presenter.cpp:569`. Default logic not traced. |
| UNCHARTED_TINY_STALE "already implemented, default on" | PARTLY | Implemented, but default OFF (`texture_cache.cpp:203-209`), and run.sh does not set it. The 1x1 wait is live in every default run. |
| PC port defaults ungated async small readbacks (BB_READBACK_SMALL_DEFER=1, GATE=0) | CONFIRMED | `vk_rasterizer.cpp:2092-2105`: defer on unless `=0`, gate on only when `=1`. |
| PC port 27 to 60 fps (U3), gated capped at 46 | UNVERIFIABLE | Code comments say "27 instead of 46" and "46 of 60". No U3 log in the repo. |
| U2 calls sceVideoOutSetFlipRate(1) | WRONG for these runs | See 19c. |

## Section 3 benchmark protocol review

Sound parts:
- Fixed checkpoints (carriage and wreckage), no camera orbit, no xctrace during timing, interleaved ABAB order, cooldown between arms, and never rebuilding mid-block.
- Flip-rate telemetry is usable. The `[flip-rate] flip=N mono_ms=T` lines reproduce per-run FPS and interval histograms.

Problems:
1. The promotion rule cannot pass its own test. With 5 pairs the exact two-sided minimum p-value is 0.0625 for either a sign test or a Wilcoxon test (2/32). So "Wilcoxon p-level with 4/5 sign agreement" (sign-test p = 0.375) can never reach p<0.05. Use at least 6 pairs (minimum p = 0.031) or report a bootstrap confidence interval on the paired difference.
2. The hygiene gate `vm.swapusage < 512 MB used` fails right now: 5,139.6 MB used of 6,144 MB. The machine must be cleared before any protocol run, and the gate is what should stop a run.
3. The audit's own A/B numbers (28.67 vs 28.39 fps, and the 23.02 fps arm) cannot be reproduced from the logs the audit cites. The protocol's data-recording step should be run on the audit's raw logs before those numbers are used for decisions.
4. Thermal state is supposed to be logged, but the audit's "throttling" claim has no powermetrics data in the repo. Log `pmset -g therm` into each run's output.

## Verification Ledger review

- Code Verified rows: almost all are confirmed by the current source. Line anchors drifted by 1 to 60 lines, and the ProcessCompute anchor moved from `:850` to `:1649-1667`.
- Log Measured rows: the 19.72 ms, 78.7%, 26.2 s, and 1,308-1,504 numbers reproduce. The FPS A/B numbers and the 23.02 fps arm do not.
- Two Code Verified rows assume a switch is live when it is not in the built binary: `UNCHARTED_SCALAR_COPY_ORDERED` (run.sh) and `UNCHARTED_COMPUTE_PACKET_DRAIN` (Exp 4). Their effect is currently zero until the patch is applied and the dylib is rebuilt.
- The "U2 calls sceVideoOutSetFlipRate(1)" hypothesis is falsified by the logs (no SetFlipRate lines).
- The "thermal throttling" hypothesis has no supporting log and no current thermal warning.

## Ten-line summary

1. Trustworthy: the 1x1 R32F readback is the largest verified stall (about 15-17 ms per flip, 5,399 calls, mean 19.72 ms). The UMA lag=0 pathology (78.7%, 26.2 s) is real. Both are measured in logs.
2. Trustworthy: the presenter clear/blit/barrier sequence, the unconditional eStore, `Invalidate()` per submit, VSync Fifo default, and the absence of sparse residency are all confirmed in code and logs.
3. Wrong: the render threads (DrawRec, GpuCommandProcessor, VkRecorder) are already USER_INTERACTIVE with the game-mode block off, so #18's QoS fix does not help them. Only the App Nap effect of UNCHARTED_GAME_ACTIVITY is a lever.
4. Wrong: setVertexInputEXT is never emitted on this device (VK_EXT_vertex_input_dynamic_state is unavailable in every log), so #13's vertex half is zero.
5. Wrong: U2 does not set 30 Hz (no SetFlipRate lines). The 30 Hz-snap pattern in the intervals is real but its cause is open. VSync-off A/B is the right test.
6. Overstated: ResolveReadbacks, ReadBackSmallWrittenBuffers, the hooks in #22, and the submit/Refresh costs in #14 are 3-10 times smaller than stated. None is worth more than about 0.1-0.2 ms per flip.
7. Not active in the built binary: UNCHARTED_SCALAR_COPY_ORDERED, UNCHARTED_FAST_COMPUTE_MATH, UNCHARTED_COMPUTE_PACKET_DRAIN, UNCHARTED_DENSE_ARENA_FAST. Their A/B tests are no-ops until a rebuild applies `patch_gow3_gpu.py`.
8. Unverified: the 1080p question (V log missing), the 6-8 us wake latency (no repo record), presenter and push-descriptor GPU costs (no traces), the thermal drift.
9. Protocol flaw: 5-pair promotion rule cannot reach p<0.05. Hygiene gate currently fails (5.1 of 6.1 GB swap used).
10. Cheap safe wins, in order: (a) A/B the existing opt-in switches UNCHARTED_TINY_STALE=1 and UNCHARTED_ASYNC_SMALL_READBACK=1 (both present in the dylib) on the 1x1 readback, which is the largest verified cost; (b) VSync-off A/B to test the 30 Hz snap; (c) isolated UNCHARTED_GAME_ACTIVITY=1 A/B; (d) skip the presenter clear when the blit covers the swapchain; (e) inline the ResolveReadbacks early return and remove the post-submit Refresh; (f) cache the getenv calls in ps4_pad.m. Items (d)-(f) are tiny, but they are safe.
