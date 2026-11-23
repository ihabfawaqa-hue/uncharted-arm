# Audit validation 2: issues #5 to #12 (read-only)

Scope: claims in `docs/perf/SOL_AUDIT_PDF_TEXT.txt` for issues #5 (TBDR STORE/LOAD), #6 (scalar-copy HLE), #7 (UMA alias), #8 (ProcessCompute drains), #9 (eAllCommands barriers / pass splits), #10 (SIGSEGV write-fault path), #11 (VSync / frames-ahead), #12 (512 KB readback widening).

Trees checked:
- staged: `out/u1-translation/gow3gpu-source/gpu/shadps4/video_core` (the code the dylib was built from, dated 2026-11-23 05:59)
- built binaries: `out/u1-translation/gow3gpu-build-arm64/libgow3gpu.dylib`, `out/u2-translation/ps4_app`
- repo variant: `gpu/shadps4/video_core`
- patches: `scripts/arm64/patch_gow3_gpu.py` (modified 2026-11-23 09:52, i.e. after the dylib was built), `scripts/arm64/run.sh`
- logs: `/private/tmp/uncharted-arm-*/launch.log`

Method: `grep`/`strings` on the binaries, line reads of the staged source, and Python recomputation from logs. The one patch experiment (below) was run on copies under the scratchpad (`.../scratchpad/patchtest`, `.../scratchpad/fullpatch`); no source, build, lock file or game was touched.

Verdict key: CONFIRMED, PARTLY, WRONG, UNVERIFIABLE (no data on disk, or not testable without a run).

## Claim table

| # | Claim (audit) | Evidence | Verdict |
|---|---|---|---|
| 5.1 | BeginRendering hardcodes storeOp=eStore on color, depth and stencil | staged `vk_scheduler.cpp:105,115,124` | CONFIRMED (audit range 98-125 is close) |
| 5.2 | loadOp=eLoad unless cleared | `vk_scheduler.cpp:104,114,123` | CONFIRMED |
| 5.3 | Discard hints would be the fix; none exist | no storeOp=eDontCare anywhere; only loadOp eDontCare in `vk_scene_resolution.cpp:315` | CONFIRMED (fix needs new hazard tracking) |
| 5.4 | Store/reload on TBDR costs 2.0-4.5 ms GPU | no xctrace or Metal trace on disk; no bandwidth data | UNVERIFIABLE |
| 6.1 | HLE for 0x2d215c3b and 0x6a6422a9 at `vk_shader_hle.cpp:272-366` | hashes at `:269-270`; function `:272-372` | CONFIRMED |
| 6.2 | About 28.9 scalar copies per flip | `[scopy]` trace (scopyT1): 173,295 rows / 6,178 flip-rate lines = 28.05 per flip | PARTLY (28.0, not 28.9) |
| 6.3 | 0.22 GPU-sourced (Finish) per flip | 942 rows with src_gpu=1, 948 Finish counts: 0.15 per flip | WRONG (0.15) |
| 6.4 | Each call does a full 512 KB ReadMemory Finish | ReadMemory is only called when `src_gpu` (`:313-321`); the 512 KB window is at `buffer_cache.cpp:313-318`; Finish is at `buffer_cache.cpp:771` (once per download, not per copy). Wait cost: 15.6 s over the run, about 2.5 ms per flip, about 16 ms per Finish | PARTLY (Finish only for GPU-sourced copies) |
| 6.5 | "20.3 ms spike" in scopyT1 | 205 scopy calls waited at least 20 ms; max 57 ms | PARTLY |
| 6.6 | Forced DrainDrawPipe on every scalar copy (about 29 drains per flip) | staged `ExecuteScalarCopyHLE` has no DrainDrawPipe. The drain exists only in `patch_u2_pc_copy_order` (`patch_gow3_gpu.py:7147-7225`), which is gated on the env var and the two hashes, and is not in the staged source or the dylib | WRONG for the built binary |
| 6.7 | run.sh exports UNCHARTED_SCALAR_COPY_ORDERED=1 for U2 (run.sh:121) | export is at `run.sh:127` (line shifted). The string is absent from the dylib and ps4_app; only the patch script reads it | PARTLY (line wrong; the switch is inert in the current build) |
| 6.8 | UNCHARTED_SCOPY_FAST=1 exists as an opt-in | string present in dylib; code at `vk_shader_hle.cpp:261-267, 316-334` (exact-range download and invalidation, default off) | CONFIRMED |
| 7.1 | GOW3_UMA_ALIAS=1 regressed: 28.39 vs 28.67 fps | whole-run flip-rate means: off 30.83 (30.88, 28.94, 32.67), on 30.81 (30.87, 30.55, 31.03). Frame-stats means: off 30.94, on 31.03 | WRONG (no regression reproduced) |
| 7.2 | 78.7% of downloads at lag=0 (blocked) | trace-on: 11,787 of 14,984 `[uma-dl]` lines have lag=0 (78.7%); blocked count equals lag=0 count | CONFIRMED |
| 7.3 | 1,308 to 1,504 arenas aliased | A/B runs 1,308, 1,504, 1,326; trace run 1,386 | CONFIRMED |
| 7.4 | (a) still runs write-protect and SIGSEGV faults under UMA | UMA-on runs still show about 600-720 write faults/s vs 640-730 with UMA off | CONFIRMED (no reduction) |
| 7.5 | (b) still does 2x migration Finish() | code has two `scheduler.Finish()` in migration (`buffer_cache.cpp:1326, 1361`). Logs: 0 "Migrating arena" lines in all UMA runs | WRONG as a cause in these runs (code exists, not exercised) |
| 7.6 | (c) 1,300+ tiny arenas | count right; not tiny: median 208 KB, 20% at most 64 KB, 1 GB total | PARTLY |
| 7.7 | (d) boost::icl interval sets built per download | `UmaCoveredTick` builds `interval_set` per copy (`buffer_cache.cpp:613-629`) | CONFIRMED (cost not measured) |
| 7.8 | (new) UMA tick waits block the GPU thread | trace-on: 26.2 s of `[uma-dl]` wait in a 181 s span | NEW: 14.5% of wall time |
| 8.1 | Per-packet DrainDrawPipe(ReasonCompute) at liverpool.cpp:850 | staged line is 1667 (repo variant 1484); the drain is inside the `while (!acb.empty())` loop, one per packet (`1649-1667`) | PARTLY (per-packet confirmed, line wrong) |
| 8.2 | ProcessCompute runs on the GPU thread, so the drain is live | `Process` resumes queued tasks at `liverpool.cpp:185-187` on the GpuCommandProcessor thread; `DrainDrawPipe` is gated on `OnStageA()` (`vk_rasterizer.cpp:640, 656-658`) | CONFIRMED (live) |
| 8.3 | Process drains and waits at every submission end (line 218) | `liverpool.cpp:218` plus WaitDeferredSignals | CONFIRMED |
| 8.4 | Compute waits are 12-17% of Stage A wall time | 168 "Draw pipe" samples (ab2-*): compute share of drain wait median 2.7%, max 8.3%; compute drains 580-4,700/s | WRONG (about 2-8%) |
| 8.5 | UNCHARTED_COMPUTE_PACKET_DRAIN=1 by default is Low risk | switch absent from dylib and ps4_app. Patch (`patch_gow3_gpu.py:7724-7790`) skips drains for AcquireMem and EventWrite, which are cache and event ordering packets | Gain plausible only in part; risk is MEDIUM, not Low (AcquireMem/EventWrite skip is unsafe without a hazard argument). Nop and SetShReg into the compute window are reasonable |
| 9.1 | memory_barrier dstStageMask=eAllCommands, dstAccessMask=read|write | `vk_runtime.cpp:108-110` (audit said 104-106) | CONFIRMED |
| 9.2 | FlushBarriers always calls EndRendering | EndRendering at `vk_runtime.cpp:929` is reached only if a memory or image barrier is pending (`:916-927` returns early otherwise) | PARTLY |
| 9.3 | Pass splitting happens and costs store/reload | `Pass end` counts: vk_runtime.cpp:929 has 98.6 ends per flip (abab-A3, 5,620 flips), of which 74.6% resumed (about 74 resumed passes per flip; abab-B2 same, 75.2%) | CONFIRMED (measured) |
| 9.4 | BindTextures transitions every sampled texture with eAllCommands | eAllCommands at `vk_rasterizer.cpp:3676, 3682, 3690, 3915`; `Runtime::Transit` emits a barrier only if the image's state changes (`vk_runtime.cpp:244-251`) | PARTLY (conditional) |
| 9.5 | SubmitExecution fills wait_stage_masks with eAllCommands | `vk_scheduler.cpp:785` | CONFIRMED |
| 9.6 | Narrowing the stages is safe with medium risk | not testable here; the dst stage needs a per-consumer audit | UNVERIFIABLE (gain 1.5-3.5 ms not measured) |
| 10.1 | SIGSEGV write fault goes to OnWriteFault, then InvalidateMemory | `page_manager.cpp:84-96`, `vk_rasterizer.cpp:4535-4537` | CONFIRMED |
| 10.2 | InvalidateMemory unconditionally calls DrainDrawPipe | `vk_rasterizer.cpp:4527` | CONFIRMED in code, but a no-op off Stage A (`:656-658`). All 250 logged fault-trace lines are gpu=0 (guest thread), so no drain happens for them. "76 drains/s" WRONG for guest-thread faults |
| 10.3 | Each InvalidateMemory bumps guest_write_generation and invalidates the ring dedup | bump at `vk_rasterizer.cpp:4529`; dedup compares it at `:781` (dedup default ON, `:761-766`) | CONFIRMED |
| 10.4 | About 1,143 write faults/s | per-run means of `write faults/s`: off 643-731, on 597-720, trace-on 777 | WRONG (about 600-780/s) |
| 10.5 | Faults use 10.7% of a worker's CPU samples | no profile on disk | UNVERIFIABLE |
| 10.6 | 1,000-fault repeat loops at page_manager.cpp:138 | the loop occurs in logs (e.g. `uncharted-arm-uma-off-1/launch.log:13401`); the LOG_ERROR is at `page_manager.cpp:127` in staged | CONFIRMED behaviour, line PARTLY wrong |
| 10.7 | Host page is 16 KB; mprotect-based tracking | log "host page size 0x4000"; PM_PAGE_SIZE from TRACKER_BYTES_PER_PAGE | CONFIRMED |
| 10.8 | Skipping DrainDrawPipe when no overlap helps | sound in principle, but the drain is already a no-op on guest threads, so the gain is small | PARTLY (small gain) |
| 11.1 | Every launch.log shows Swapchain: VSync on (Fifo) | 288 of 289 logs; the 1 exception is VSync off (Immediate) | CONFIRMED |
| 11.2 | Mode selection at vk_swapchain.cpp:225-234 | lines 225-234 | CONFIRMED |
| 11.3 | Frames-ahead default 1, PrepareFrame waits (vk_presenter.cpp:569-586) | comment and code at `:569-586`; the Gow3Settings default was not located on disk | PARTLY |
| 11.4 | Switch default to Mailbox | the only VSync-off run negotiated Immediate, i.e. the driver offered no Mailbox. Mailbox would fall back to Immediate here | WRONG as a plan on this driver |
| 11.5 | VSync off (Mailbox/Immediate) gains frames | fps-vsync0-1 (Immediate) 18.4 fps vs fps-base-1 24.3 fps (single runs) | WRONG in these logs |
| 11.6 | FRAMES_AHEAD=2 is neutral once readbacks are async | fps-ahead0-1 21.5, fps-ahead2-1 21.5 (single runs) | CONFIRMED neutral in these logs |
| 12.1 | ReadMemory widens every readback to a 512 KB window | `buffer_cache.cpp:313-318` | CONFIRMED |
| 12.2 | Widening copies unrelated GPU-modified islands | only GPU-modified ranges are copied (`ForEachDownloadRange`, `gpu_modified_ranges`, `buffer_cache.cpp:636-650`); the cost is scanning and island copies, not the full window | PARTLY |
| 12.3 | memmove is about 9% of DrawRec samples | no profile on disk | UNVERIFIABLE |
| 12.4 | Constant ring invalidated on every generation bump | `vk_rasterizer.cpp:781` | CONFIRMED |
| 12.5 | Ring dedup hit rate | no GOW3_SPEC_STATS output in any log | UNVERIFIABLE |
| 12.6 | Exact-range readbacks remove the widening | DownloadGuestRange and InvalidateGuestRangeExact exist (SCOPY_FAST path) | CONFIRMED available; gain unmeasured |

## Build state (affects every "default on/off" claim)

- `scripts/arm64/patch_gow3_gpu.py` was modified at 09:52 today; `libgow3gpu.dylib` and the staged source were last written at 05:59. The dylib therefore predates the current patch script.
- `UNCHARTED_SCALAR_COPY_ORDERED`, `UNCHARTED_COMPUTE_PACKET_DRAIN`, `UNCHARTED_DENSE_MIGRATION_QUEUE`, `UNCHARTED_READBACK_EXACT_RANGES` appear in no binary and no staged source file; they appear only in the patch script and (one) in run.sh.
- Dry run of `patch_u2_pc_copy_order` on a scratchpad copy of the staged video_core tree: `SystemExit` ("Expected one PC copy anchor ... vk_rasterizer.cpp"). Its anchor `static bool ScalarCopyHleEnabled(` does not exist in either the staged or the repo tree.
- Full run of `patch_gow3_gpu.py --root` on a scratchpad copy of `~/Downloads/gow3-arm64-runtime-int/third_party/gow3gpu/gpu`: aborts with "could not find GuestFaultSignalHandler guard condition (trace) in page_manager.cpp". So `build.sh` cannot rebuild from the current scripts and tree as they stand.
- Consequence: run.sh exports (UNCHARTED_SCALAR_COPY_ORDERED=1 for U2) and the "default ON" patch-level switches do nothing in the binary that produced the logs.

## Summary (what to trust, what to try)

1. Trustworthy: pass splits (issue 9: about 74 resumed passes per flip), the lag=0 UMA waits (78.7%, about 14.5% of wall time), hardcoded storeOp (issue 5), and the per-packet compute drain on the GPU thread (issue 8, live in the built code).
2. Not trustworthy: anything that says the ORDERED, COMPUTE_PACKET_DRAIN or DENSE_MIGRATION_QUEUE switches are active; the 28.39 vs 28.67 UMA regression; 1,143 faults/s; 12-17% compute waits; 0.22 Finish/flip; the migration Finish as a UMA cause; Mailbox as the fix.
3. Scalar-copy forced drain (issue 6) is not in the binary. The real scalar-copy cost is about 0.15 GPU-sourced Finish per flip (about 2.5 ms per flip of waits).
4. Safe-ish to try now (opt-in, exists in the binary, default off): UNCHARTED_SCOPY_FAST=1 with a material-flash check; GOW3_FRAMES_AHEAD=2 (measured neutral).
5. Worth an A/B: GOW3_UMA_ALIAS=1 (no regression in the logs), but the lag=0 waits remain; it should be paired with the readback fix before expecting gains.
6. Not safe as written: UNCHARTED_COMPUTE_PACKET_DRAIN=1 by default (skips drains for AcquireMem and EventWrite); storeOp=DontCare without hazard tracking; narrowing eAllCommands without a consumer audit.
7. Do not expect gains from VSync off here: the only run got Immediate, not Mailbox, and was slower (18.4 vs 24.3 fps, single runs).
8. Fix the build first: the patch script aborts on the current tree, so no new switch can be validated until `patch_gow3_gpu.py` runs clean and the dylib is rebuilt.
9. Per-run fps evidence is thin (one run per arm, except the UMA A/B at 3 runs); treat differences under about 1 fps as noise.
