# Audit validation 1: issues #1-#4 and the executive-verdict claims about them

Scope: SOL_AUDIT_PDF_TEXT.txt, issues #1 (1x1 autofocus RT readback), #2 (ReadBackSmallWrittenBuffers), #3 (GetDenseArena scan), #4 (migration double Finish), and the executive-verdict statements about them.

Method (read-only): no games run, no builds, lock file not touched, no source edited. Source read from out/u1-translation/gow3gpu-source/gpu/shadps4/video_core (staged) and scripts/arm64/patch_gow3_gpu.py. Binary checked with `strings` on out/u1-translation/gow3gpu-build-arm64/libgow3gpu.dylib (built 05:59:58, after the last staged source edits) and out/u2-translation/ps4_app. Logs recomputed with awk over /private/tmp/uncharted-arm-*/launch.log. Patch anchors tested by reading files with `python3 -I` (nothing written).

Verdicts: CONFIRMED, WRONG, PARTLY, UNVERIFIABLE.

## 1. Reconciling the 19.72 ms and 14.69 ms figures

- texdl-on launch.log has 5,399 `[texdl]` events, all addr=0x103a810000, trigger=rt, batch_pending=1. Whole-run mean wait_us = 19.720 ms (sum 106,468 ms).
- Flips in the log: 6,106 (flip-rate lines). Whole-run rate 0.884 events/flip.
- Window flips 4000-6000 (the method in U2_M2_FRAMERATE_REPORT.md section 2): 2,001 events, mean 14.697 ms. The user's "2000 events / 14.69 ms" is correct; 2,001 is the boundary count.
- Per-1000-flip buckets: 0-999: 292 events, 9.96 ms; 1000-1999: 1,001 events, 24.28 ms; 2000-2999: 1,000, 23.80 ms; 3000-3999: 1,000, 24.41 ms; 4000-4999: 1,000, 14.26 ms; 5000-5999: 1,000, 15.13 ms; 6000+: 106, 15.59 ms.
- Explanation: the audit's 19.72 ms is a whole-run mean dominated by a ~24 ms/call burst in flips 1000-3999. The steady-state value is ~14.7 ms. Both are arithmetically correct; the audit should state the window.
- Our other run: nwA1/A2/A3 (1x1 Finish present) give 5,392 / 5,399 / 5,343 calls at 17.0-17.3 ms/call, i.e. 92-93 s blocked per ~190 s run.

## 2. Claim table

| # | Claim (audit location) | Evidence | Verdict |
|---|---|---|---|
| 1.1 | 1x1 R32F RT at 0x103a810000 causes a synchronous Finish, 19.72 ms avg over 5,399 calls | Recomputed: n=5,399, mean 19.720 ms, all at texture_cache.cpp:395 (`scheduler.Finish()` in ProcessDownloadImages, staged) | CONFIRMED as whole-run mean; steady-state is 14.7 ms (section 1) |
| 1.2 | "~13-20 ms/flip" blocked by this site | Whole run 106.5 s / 6,106 flips = 17.4 ms/flip; window 14.7 ms/flip | CONFIRMED as blocked time; WRONG as a frame-time saving (see 5) |
| 1.3 | UNCHARTED_TINY_STALE "already implemented at texture_cache.cpp:200, 354-386" | Flag at texture_cache.cpp:203-213 (comment 203, getenv 209); routing at 318-319; submit/land/bounded wait at 335-374. Symbol string present in built dylib | PARTLY: implemented, line numbers shifted by ~3-12 lines |
| 1.4 | Ready to enable by default for U2 | Default is OFF (env must equal '1'); scripts/arm64/run.sh never sets it (grep). Stale path still waits when more than 4 submits behind (texture_cache.cpp:361-374) | PARTLY: implemented, not a zero-wait path, not enabled |
| 1.5 | Cheap confirmation: run with TINY_STALE=1 and verify [texdl] wait drops to 0 | With TINY_STALE=1 the 1x1 copy bypasses the path that prints [texdl]; the line is simply absent, so the check is circular | WRONG as a test. Use blocked-site totals and A/B fps |
| 1.6 | Realistic risk Low: "1-frame autofocus latency matches real PS4" | No PS4 reference in repo; lag is up to 4 submits, not necessarily one frame | UNVERIFIABLE |
| 1.7 | 1x1 target is "crosshair depth / autofocus" | Capture out of /private/tmp/sol-work/u2-playable.mtqCXn/O1440-235442/captures/frame_20261122-235901_6.txt lines 5615-5641: #53 ps 0x9f801363 writes 32x32 (0x114ad60000) from a 1920x1080 D32S8 depth sample, buffer constant centre (0.5,0.5); #54 ps 0x0a15b09b reduces to 16x16 (0x114ad70000); #55 ps 0x784b6f74 reduces 16x16 to 1x1 R32Sfloat (0x103a810000). PC-port comment (gpu/shadps4/video_core/texture_cache/texture_cache.cpp:112-126) says the result is aim focus. Framerate report line 65 says the CPU consumer is still "Open" | PARTLY: a centre-depth reduction chain fits the name, but one captured frame does not prove the CPU reads it. Note the audit's "9f801363 writes 16x16" is wrong: it writes 32x32 |
| 1.8 | ReadBack and 1x1 queued on every RT bind (UnchartedTinyReadback) | FindRenderTarget texture_cache.cpp:1321-1326; UnchartedTinyReadback at 1264-1275 | CONFIRMED |
| 1.9 | Expected gain 13-20 ms/flip from removing this Finish | See section 5: removing it alone moved blocked time into the next Finish with zero fps change | WRONG as a standalone gain |
| 2.1 | ReadBackSmallWrittenBuffers at vk_rasterizer.cpp:4587-4605; liverpool.cpp:338; buffer_cache.cpp:319 512 KB window; :771 Finish | Matches: vk_rasterizer.cpp:4587; liverpool.cpp:336-338; WindowSize 313, DownloadMemory 319; Finish 771 | CONFIRMED |
| 2.2 | ~162 drains per 5 s on DrawRec | uma-off-1..3: median 296-302 small_written:ReadMemory calls per window (max ~600). 162 appears only in a handful of windows | WRONG |
| 2.3 | ~60-80 drains per 5 s on NdJobWorkerThread 1..5 | No small_written line on any thread except DrawRec in these logs | WRONG (not found) |
| 2.4 | ~5.6 ms/flip | small_written:ReadMemory DrawRec path: 1.81-1.84 ms/flip across uma-off-1..3, uma-on-1..3, texdl-on, trace-on (6,106-6,513 flips, 11-12 s each) | WRONG (about 3x high) |
| 2.5 | UNCHARTED_ASYNC_SMALL_READBACK=1 exists at buffer_cache.cpp:444-500 | Env read at 454, DeferGuestCopy 461-500, default OFF | CONFIRMED |
| 2.6 | Test "with an ungated option alongside" TINY_STALE | No ungated switch in staged source: only QueueGatedLabel (vk_rasterizer.h:149; liverpool.cpp:341-342). Ungated exists only in the PC port (BB_READBACK_SMALL_GATE, gpu/shadps4 vk_rasterizer.cpp ~2080-2108) | WRONG: the option needs new code |
| 2.7 | Removing small-buffer readback saves ~5.6 ms/flip | async-A1: EOP (1x1) 125.3 s + drains 13.6 s = 138.9 s blocked; async-B1 (landing:defer 46 events, drains 0): EOP 138.3 s. Total blocked unchanged; fps 36.1 (B1) vs 34.3 / 33.2 (A1/A2); B2 22.6 | PARTLY: drains removed, but the 1x1 Finish absorbed them; net gain not established |
| 2.8 | PC port "boosted U3 from 27 to 60 fps (gated capped at 46)" | Only in code comments (vk_rasterizer.cpp ~2080-2108: "U3 pub: 27 instead of 46 FPS"; gated "46 of 60"). Different game and port; no log here | UNVERIFIABLE |
| 3.1 | GetDenseArena O(N) double scan; arena vector allocated per call | GetDenseArena 1196; vector 1201; do/while 1203-1217; changed=true forces a second full pass on any hit | CONFIRMED |
| 3.2 | Unpatched in buffer_cache.cpp:1196-1220 | Patch not present: `dense_index` 0 occurrences in staged tree | CONFIRMED |
| 3.3 | patch_gow3_gpu.py:9270 is default OFF and unapplied | Definition at 9270; env gate at 9301 (default off); only definition, no caller. Its three anchors match the staged file exactly once (tested), so it would apply cleanly | CONFIRMED |
| 3.4 | KosmicKrisp lacks sparseResidencyBuffer (vk_instance.cpp:277-285) | Capability line is not logged in any launch.log. Dense path is active: 1,225-1,386 "[uc-uma] arena aliased" creations per run | UNVERIFIABLE (premise consistent with logs) |
| 3.5 | Scan covers "up to ~1,300+ arenas" | 1,225-1,386 is cumulative creations per run; only 586-657 unique guest addresses. Live count is never logged | WRONG as a live count |
| 3.6 | 11-14% of DrawRec self time | Source is a supplied profile not in repo (SOL_PROMPT_U2_60FPS.md:21; U2_M2_FRAMERATE_REPORT.md:52). No timer on GetDenseArena (bind-arena is a log event) | UNVERIFIABLE |
| 3.7 | ~2.5-4.0 ms/flip per bind | CPU_OVERHEAD_AUDIT.md gives est. 6-7 ms/flip of ~7 ms. Two docs disagree; neither measured | UNVERIFIABLE |
| 3.8 | Fix: O(1) hint plus ordered index, risk very low | Hit path returns the same arena the slow path returns when one arena contains the request. Equivalence needs disjoint arenas, which is asserted, not checked. Index updated at insert and erase points | PARTLY: sound in principle; add a debug assert for disjointness |
| 4.1 | Two Finish() calls in GetDenseArena at buffer_cache.cpp:1326 and :1361 | Both present (1326, 1361), both under `if (!selected.empty())` | CONFIRMED |
| 4.2 | Both Finish() run even under GOW3_UMA_ALIAS=1 with zero copy | Code: Finish at 1326 is unconditional; continue at 1339 only skips the copy | CONFIRMED by code. UMA logs carry no 1326 label (older revision), so not measured |
| 4.3 | First migration Finish blocked 1.00 s per 5 s window; 20 migrations of 50 ms each; launch.log:15567 | No launch.log has this at line 15567. In the six logs with migration labels (scA1, scB1, scA2, scB2, scAa1, scBa1): calls 726-897 per run (~20-22 per window), per-call mean 4.2-5.9 ms, largest window 0.51-0.69 s | WRONG (50 ms/call and 1.00 s window not reproduced) |
| 4.4 | 1-7 ms/flip | 1326 total 3.2-5.1 s per run = 0.67-0.80 ms/flip (scA1, scB1); 1361 ~0.01 ms/flip | WRONG (about 0.7 ms/flip) |
| 4.5 | UNCHARTED_TRACE_DENSE_ARENA=1 logs migrations | No "[uncharted-dense-arena]" line in any launch.log: never run | UNVERIFIABLE (experiment not done) |
| 4.6 | Replace both Finish with in-order barriers via UNCHARTED_DENSE_MIGRATION_QUEUE=1 | patch_u2_dense_migration_queue at patch_gow3_gpu.py:7774-7830, called at 9944. Its anchor matches the staged file once. But the switch string is absent from the staged tree and dylib (0 occurrences), so the patch is not applied. It replaces only the first Finish (1326); the second (1361) is untouched | PARTLY |
| 4.7 | Retirement already uses DeferOperation at line 1380 | DeferOperation at 1382 (line shift) | PARTLY (substance right) |
| 4.8 | DENSE_PREBIND migration restart at vk_rasterizer.cpp:3113-3130 | 3113-3130 is an unrelated copy-alias check. DENSE_PREBIND is at vk_rasterizer.cpp:2673-2680 and 2799 | WRONG (anchor) |
| 4.9 | Coarse 16-64 MB arenas eliminate 90%+ of migrations | No migration count measured | UNVERIFIABLE |

## 3. Executive-verdict claims that touch these issues

| # | Claim | Evidence | Verdict |
|---|---|---|---|
| E1 | 1x1 RT ~13 ms in the decomposition chart | 0.88 events/flip x 14.7-17.4 ms = 13-15 ms blocked | CONFIRMED as blocked time |
| E2 | Removing any single Finish moves blocked time to the next Finish (wait conservation) | ab2-def-a/b vs ab2-sync-a/b: 1x1 EOP path 104.5 s to 6.8 s; small_written:ReadMemory 11.3 s to 112.5 s; total blocked 115.7 s to 119.4 s; fps 36.58/36.60 (sync) vs 36.52/36.64 (def). Switch identity not recorded in logs; the def arm has no 1x1 Finish label | CONFIRMED (strong) |
| E3 | Removing all three readback families gives carriage 16.5-19 ms (52-60 fps); no-readback ceiling ~46 fps / 21.7 ms | Closest arms: nwB1/B2/B3 and nwC (no 1x1 Finish, no drains, GOW3_UMA_NOWAIT active, which skips waits and lets the CPU read stale data) = 34.6-38.9 fps; nwA baseline 31.8-32.9 fps. No run of 100 s or more near 46 fps | WRONG / UNVERIFIABLE: the best measured gain is about 4 ms/frame, and it reads stale data |
| E4 | Experiment 1 gives +10-16 ms (30 to 44-48 fps) | Best measured (E3 arms) gives about +4 ms/frame, with unsafe stale reads | WRONG (overstated about 3x) |
| E5 | Experiment 3 gives +3-6 ms (DrawRec -14% CPU, -2 to -5 ms Finish) | Components unmeasured (3.6, 3.7, 4.9) | UNVERIFIABLE |

Note on logs: wait labels are file:line from the build that wrote each log. Some logs (uma-*, ab2-*) use older line numbers; for example uma-on-1 labels texture_cache.cpp:313 as a wait, which is not a wait in the current source. Only the texdl-on, nw*, sc*, async-*, and ab2-* logs were mapped against the current source.

## 4. Other user-flagged items

- DownloadMemory "7.5-10 ms/flip": DrawRec path is 3.2-5.7 ms/flip (texdl-on 3.55, trace-on 4.10, uma-off-1 5.04, uma-off-2 5.74, uma-on-1 5.11, ab2-sync-a 3.23). The 7.2-8.4 figures appear only when all threads are summed (double counting; U2_M2_FRAMERATE_REPORT.md line 57 warns of this). ab2-def-a gives 19.7 ms/flip because the 1x1 queue drain moved into DownloadMemory. 10 ms/flip was not found; the window figure is 5.19 ms/flip.
- Frame-time reports from the framerate report (7.48-8.90 ms/flip) come from runs not in this log set: UNVERIFIABLE here.

## 5. Is the fix sound, and is the gain plausible?

- Issue #1 (TINY_STALE by default): implemented and harmless when off. Enabling it is a correctness change (copies land up to four submits late), not a free win. Standalone gain is about zero by the E2 evidence; the gain only appears when the other sync sites (small-buffer drains, migration) also go. Requires a valid A/B, not the [texdl] check.
- Issue #2 (async small readback): the staged path is gated only; there is no ungated switch. Drain removal is real (1.8 ms/flip) but absorbed by the 1x1 Finish when that one remains.
- Issue #3 (dense fast path): sound with a disjointness assert; gain unmeasured; 2.5-4 ms vs 6-7 ms estimates conflict.
- Issue #4 (migration queue): patch valid and invoked, but not applied to the staged tree; covers only half the Finish calls; measured migration cost is about 0.7 ms/flip, so the 1-7 ms claim is not plausible from our data.

## 6. Summary (10 lines, what is trustworthy)

1. The 1x1 readback at 0x103a810000 is real: 5,399 events, ~14.7 ms each in the steady window (19.7 ms whole-run mean).
2. Wait conservation is demonstrated: removing the 1x1 Finish alone left fps unchanged (36.6 vs 36.6) while ~101 s moved to the next Finish.
3. UNCHARTED_TINY_STALE exists in source and the dylib, is default OFF, and is not in run.sh; its wait is bounded, not zero.
4. The 1x1 target sits in a centre-depth reduction chain (9f801363 to 0a15b09b to 784b6f74) in one captured frame; the CPU consumer is not proven.
5. Small-buffer drains are ~300 per 5 s, costing ~1.8 ms/flip, not 162 drains and 5.6 ms/flip. No NdJob drains exist in the logs.
6. Migration Finish costs ~0.7 ms/flip; the "1.00 s window" and "50 ms each" claims are not reproduced (max window 0.69 s).
7. GetDenseArena's double scan is real code, but "1,300+ arenas" is cumulative creation count, and the 11-14% and 2.5-4 ms figures are unmeasured.
8. The ungated readback option the audit tells us to test does not exist in the staged source.
9. The 46 fps ceiling and the +10-16 ms Experiment 1 gain are not supported: the best measured arm is 34.6-38.9 fps and uses stale reads.
10. Several anchors and switch names are stale (vk_rasterizer.cpp:3113-3130 is unrelated; UNCHARTED_DENSE_MIGRATION_QUEUE is not in the built binary); re-anchor before acting.
