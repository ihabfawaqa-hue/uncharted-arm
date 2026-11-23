# Audit validation 4: headline numbers, decomposition, wait conservation, ceilings

Scope: read-only validation of `docs/perf/SOL_AUDIT_PDF_TEXT.txt` (the external audit extracted from `docs/U2_60FPS_PERFORMANCE_AUDIT.pdf`). No game was run, no build was made, the game lock was not touched, and no source was edited. All numbers below were recomputed from existing logs, traces and summaries. Helper scripts live in the scratchpad: `/private/tmp/claude-501/-Users-ihabfawaqa-Downloads-uncharted-arm/9415e299-7fe0-4f81-9c65-f4d586ba2864/scratchpad/rate_survey.py`, `gpu_busy.py`, `gpu_union.py`, `gpu_iv.py`.

Measurement conventions used throughout:
- "Window" = flips 4000 to 6000 (2000 flips), taken from `[flip-rate] flip=N mono_ms=T` lines in each `launch.log`. fps = 2000 / ((T6000 - T4000) / 1000).
- "DrawRec blocked %" = sum of `kind=leaf ... thread=DrawRec total_ms` lines inside the window divided by window wall time. These are 5 s summary windows, so this is only a wall-time proxy (see caveat C2).

## 0. Verdict in one paragraph

The audit's qualitative story (synchronous EOP readbacks dominate DrawRec, the 1x1 RT and small-buffer Finishes are the largest sites, UMA aliasing regressed) is supported by the logs. Several headline numbers are not. The "no-readback ceiling" arm is not a no-readback arm: it is a UMA-alias, no-wait, tiny-stale, async-small-readback combination, and it moves the blocked time to a landing thread rather than removing it. Its 46 fps is 3 of 4 runs, and one run of the same config gave 30.8 fps. The "current carriage" range omits the 37 to 40 fps arms. The "GPU busy" percentages come from two busy metrics that disagree by about 35 points in the wreckage scene, so "raw Metal GPU work 41 to 55 ms/frame" is a busy-time estimate with a 42 to 97 ms spread, not a measured work figure. The decomposition table's Experiment gains sum to about twice the claimed total gap, so the table as written is internally inconsistent. The "27 to 60 fps" PC-port claim is not in the repository. The repository supports 27 to 46 fps (one pair) and 28 to 36 to 48 fps, on a different game and build.

## 1. Cover numbers: recomputed

| Audit claim | Recomputed from raw data | Verdict |
|---|---|---|
| Current carriage 22 to 35 fps (28.6 to 45.5 ms) | Baseline-labelled arms, window fps: nwA1 33.2, nwA2 33.6, nwA3 29.2; rs-A1..A4 34.9, 34.8, 31.0, 33.8; uma-off-1..3 31.4, 23.0, 31.7; tsA1..A3 32.5, 22.7, 22.6; ab2-sync-a..c 39.7, 39.9, 29.5. Other arms: texdl-on 37.3; ab2-def-a/b 39.9, 40.1 (c 23.5). Baseline range is 22.6 to 39.9, median about 32. | Top of range is wrong (40 fps appears, identical config). 23 to 40 is the honest envelope. |
| DrawRec blocked about 63% | Baseline arms 64.8% to 72.7% (rs-A4 64.8, uma-on-3 65.6, nwA1 69.2, nwA3 69.3, tsA1 72.7). | Slightly low; the central value is about 68%. |
| GPU about 46% active | 46.3% over a 17.2 s trace (`scratchpad/gpu_state.xml`). The run that produced it is not recorded in its directory, so it cannot be tied to a flip window. | Single sample, unattributed. |
| No-readback ceiling about 46 fps, 21.7 ms | nwB1 46.7 fps (21.4 ms), nwB2 45.6 (21.9), nwC 46.7 (21.4), nwX 46.5 (21.5); mean 46.4 fps, 21.6 ms. nwB3 30.8 fps (32.5 ms). | Numerically right for 4 of 5 runs. The arm is not "no readback" (see section 3). |
| 61% GPU active, about 13.2 ms GPU work | nwX: 60.8% busy over a 20.8 s trace. 0.608 x 21.5 ms = 13.1 ms. | Arithmetic correct. This is GPU busy time, not work (section 2). |
| 19.72 ms top stall, 5,399 calls in texdl-on | All 5,399 `[texdl]` calls span flips 1 to 6106 (boot and load included); their mean is 19.72 ms. Inside the 4000 to 6000 window there are 2,000 calls (exactly one per flip), mean 14.7 ms, sum 29.4 s, which is 14.7 ms per flip, about 55% of the 26.8 ms frame. Max 63 ms. | The 19.72 ms is a whole-run mean that mixes boot and scene. Use 14.7 ms (window). |
| Realistic ceiling 48 to 58 carriage, 30 to 38 wreckage | No run measures this. It is built from hypothesis gains (Experiments 2 to 8 in the audit) plus the no-readback arm. | Unsupported as a measured number. Independent estimate in section 5. |
| Wreckage 8.9 to 12.2 fps | fire-steady (V) 8.94; wreckage 11.15; fire-after-trace 11.94 (from `u2-playable.mtqCXn/V1440-232618/*activity.json`). | Correct. |
| Wreckage 50.5% GPU active | `V1440-232618/wreckage-metal.xml`: 50.53% busy over a 9.66 s span. Fire (`E1440-002514/fire-metal.xml`): 52.4% over 8.95 s. | Correct for the Metal state trace. But see the IOAccelerator conflict below. |
| Raw Metal GPU work 41 to 55 ms/frame | 0.505 x (1000 / 11.94) = 42.3 ms; 0.505 x (1000 / 8.94) = 56.5 ms. So the busy-time range is 42 to 57 ms (the audit's 55 is slightly low). | Busy-time per frame, not work. Overstated as "raw work" (section 2). |

Conflict that the audit does not mention: the IOAccelerator counter (`ioreg -r -c IOAccelerator`, sampled at 1 Hz into `*-activity.json`) reports "Device Utilization %" of 86% mean (range 81 to 94) for wreckage and 83% for fire-steady, and 92 to 94% in menus that run at 17 to 24 fps. The same counter is high in every scene, so it saturates and is not a per-frame work proxy. At 86% the wreckage busy estimate becomes 0.86 x 84 to 112 ms = 72 to 97 ms per frame. The 50.5% Metal state figure and the 86% counter cannot both describe GPU occupancy in the same scene. This must be resolved before any "GPU-bound by X ms" claim is made.

Other data-quality notes on the cover:
- The 4000 to 6000 window rates in the table above come from runs whose launch.log has every flip. Several runs (for example `uncharted-arm-runE`, `slot-2`, `srt-s1`, `abab-B3`) have 10,000 to 300,000 flips and were not used for the window.
- Many runs in `/private/tmp` (profiling, skipcs, skipps, udfull, srt, slot, pace) carry diagnostic flags and run at 9 to 25 fps. They must not be counted as "current carriage". The audit's range appears to use only the baseline-like arms, which is the right idea, but it then drops the 37 to 40 fps arms.

## 2. GPU busy percentages versus GPU milliseconds

- What the trace reports: `metal-gpu-state-intervals` rows with `Active`/`Idle` state and durations. Active is a device-level state, not a per-channel work count.
- Per-channel intervals (`metal-gpu-intervals`, `gpu_intervals.xml`) overlap almost completely: the union of Compute, Vertex and Fragment intervals each covers about 99.7% of the 17.2 s span, while the state trace for the same run reads 46.3% active. So the per-channel intervals do not measure work and cannot be summed into GPU ms. The audit does not use them, but it should not use them later either.
- Busy time is wall time. It equals GPU work only if (a) the GPU clock is constant, (b) channels do not overlap, and (c) there is no throttling. A fanless M2 Air violates (a) and (c) by its nature, and channel overlap is visible in the data. So "13.2 ms of pure Metal GPU work" should be called "13 ms of GPU-busy time per frame at the clock in effect during the trace".
- Stability check: the same carriage scene gives 60.8% busy in nwX (13.1 ms per frame) and 46.3% in the other trace (about 15.4 ms per frame at 33.3 ms). That 2 ms gap is the noise floor of this method, and it is larger than the "+10 to 16 ms" and "+1.5 to 3.5 ms" per-experiment numbers that depend on it.
- The trace durations are short (9 to 21 s) and some were captured with `xctrace` attached. The audit itself says attaching `xctrace` cost about 25% of fps (8.94 vs 11.94). The nwX trace was attached at flip 4000 with a 20 s limit, so it covers roughly flips 4000 to 4900 of the 2000-flip window. It is not a full-window measurement.

## 3. Decomposition chart: arithmetic and what the arms actually are

3a. Arithmetic checks
- 33.3 ms = 30.0 fps. The baseline arms span 22.6 to 39.9 fps (28.6 to 44.2 ms). 33.3 ms is near the median of the baseline arms and is a fair central value.
- 21.7 ms = 46.1 fps. Matches the four nwB/nwC/nwX runs (21.4 to 21.9 ms).
- 16.8 ms with GPU about 72%: 0.72 x 16.8 = 12.1 ms, not the chart's "TBDR-tuned GPU (~11.1 ms)". 11.1 ms corresponds to 66%. The chart uses 11.1, 11.4 and 13.2 for overlapping GPU segments. These labels cannot all be right.
- Stacking problem: the chart presents "1x1 RT (about 13 ms)" (a CPU wait) and "Active Metal GPU (about 13.2 ms)" as adjacent stacked segments. A wait for the GPU to drain is the GPU's busy time. They overlap; adding them double-counts up to about 13 ms of the 33.3 ms bar.
- Experiment 1: "+10 to 16 ms (30 to 44 to 48 fps)". 33.3 to 22.7 ms (44 fps) is 10.6 ms; 33.3 to 20.8 ms (48 fps) is 12.5 ms. The gain for the stated fps is therefore 10.6 to 12.5 ms, and the upper value of 16 ms (58 fps) contradicts the stated target.
- Sum of the audit's experiment table: the low ends sum to 22.5 ms, the high ends to 43.5 ms, midpoints to about 33 ms. The claimed total gap from 33.3 to 16.8 is 16.5 ms. Even the low ends exceed the total gap by about 40%. The table cannot be additive. Either the gains overlap (wait conservation, which the audit invokes, predicts this) or the target is wrong. The audit does not say which, and as written the post-fix target is not derivable from its own table.

3b. What the no-wait arm really is. From `scratchpad/nw_chain.sh`:
- A (baseline): `GOW3_UMA_ALIAS=0`
- B and the nwX/nwC equivalents: `GOW3_UMA_ALIAS=1 GOW3_UMA_NOWAIT=1 UNCHARTED_TINY_STALE=1 UNCHARTED_ASYNC_SMALL_READBACK=1 UNCHARTED_TRACE_DL=1`

So it is not "all waits removed". It is three families changed at once (UMA waits skipped, 1x1 stale, small readbacks landed asynchronously) with the scalar-copy path and the buffer_cache sites at lines 1254/1279 still synchronous. Per-thread blocked time in the window:
- nwA1/A2/A3 (baseline): DrawRec 69%, GpuCommandProcessor 6 to 7%.
- nwB1/B2/nwC/nwX: DrawRec 3.5 to 4.2%, `landing` thread 74 to 89%, GpuCommandProcessor 11 to 12%.
- nwB3 (30.8 fps): DrawRec still 24% (buffer_cache.cpp:1279 at 21%), landing 74%.

So the blocked time was not removed. It was moved to a `landing` thread. In three of four runs the frame rate rose because the landing wait is off the DrawRec critical path. In nwB3 the DrawRec-side wait remained, and the rate stayed at baseline. That is exactly the pattern a critical-path model predicts, and it is not evidence for "no readback costs nothing".

Second caveat: the `nowait` path skips waits, so data consumed by the CPU may be stale. The prompt reports a corrupted picture for this arm. The fps of that arm therefore counts work that may be incorrect, and it must not be used as a ceiling without a picture check on every run.

## 4. Wait conservation: is it supported?

What the measurements show:

1. Single-site removal, tiny-stale (ts A/B pairs, three pairs, all in the 22 to 33 fps mode):
   - tsA: DrawRec 68.5 to 72.7% blocked; texture_cache.cpp:374 (1x1 RT) 33 to 44%; buffer_cache.cpp:742 21 to 25%. fps 32.5, 22.7, 22.6.
   - tsB (`UNCHARTED_TINY_STALE=1`): DrawRec 65.6 to 68.4%; the 1x1 site drops to zero; buffer_cache.cpp:742 rises to 55 to 60%. fps 29.2, 23.3, 23.1.
   - This is the clearest evidence in the set. Removing one synchronous site leaves the DrawRec blocked total unchanged and the blocked time reappears at the next Finish, with no fps change. This supports wait conservation for sequential Finish sites. Three pairs is a small sample, and all were in the slow mode.

2. Deferred readback (`GOW3_DEFERRED_READBACK=1`, ab2-def vs ab2-sync): fps pairs 39.9/39.7, 40.1/39.9, 23.5/29.5. No gain. Neutral to slightly negative, consistent with the wait being moved rather than removed.

3. Multi-family removal (nwB/nwC/nwX): DrawRec blocked falls to 4 to 24% and fps rises to 46 in three of four runs. This is not what strict conservation predicts. Conservation says the blocked time should reappear on DrawRec. It reappears on the landing thread instead, which is only partly on the critical path. So the correct statement is: conservation holds for DrawRec-side sequential Finishes; when the wait is moved to a thread the frame does not wait for, the gain is real, but not reliable (1 of 4 runs did not gain).

4. Bimodality: identical configs produce 23 fps and 40 fps runs (ab2-def-c vs ab2-def-a/b; tsA2/A3 vs A1). Flip intervals in the slow mode cluster at 58 to 63 ms (about 79% of time in intervals over 52 ms in tsA2), against 16 to 21 ms in the fast mode. That bimodality is larger than most of the per-experiment effects the audit ranks, so single runs cannot rank experiments under 40%.

Consequence for the audit's Experiment 1 as a test. The audit's Experiment 1 (`UNCHARTED_TINY_STALE=1` + `UNCHARTED_ASYNC_SMALL_READBACK=1` + `UNCHARTED_SCOPY_FAST=1`) is not a clean test of wait conservation:
- It changes three things at once, so a gain (or no gain) cannot be attributed to a family.
- SCOPY_FAST changes the transfer itself (exact range instead of the 512 KB window). It is a workload change, not only a wait removal.
- It leaves the UMA sites at buffer_cache.cpp:742/1254/1279 synchronous, which the single-site test (point 1) shows will absorb any freed blocked time. Prediction under conservation: Experiment 1 is neutral in fps and the blocked time moves to 742 or 1279. The audit's success criterion ("[texdl] wait drops to 0") does not test that prediction; it only confirms the site moved.
- It is not interleaved over enough pairs. The audit's own protocol (section 3 of the audit) asks for 5 ABAB pairs; the audit has no measured run of Experiment 1.

What would prove the conservation claim:
- A factorial over the sync sites, with UMA aliasing off for all arms (UMA alias itself regressed): {none, tiny-stale, async-small, tiny-stale + async-small, + scalar-copy fast}, 5 ABAB pairs each, reporting window fps, DrawRec blocked % and the per-site shift. Prediction if conservation holds: each single removal is neutral; fps rises only when the last synchronous Finish on DrawRec is removed.
- A mechanistic test: tag each sync wait with the command-buffer ID it is waiting for, and the GPU completion time of that ID (from Metal command-buffer completion handlers or the `gpu-intervals` cmdbuffer-id column). If consecutive DrawRec waits return at the same GPU completion event, they are waiting for the same queue drain, and removing one cannot help. This directly tests the mechanism the audit proposes.
- Note: the nwB arms cannot prove conservation by themselves. They are multi-family, UMA-skipping and possibly corrupted.

## 5. The PC-port claim (27 to 60 fps with BB_READBACK_SMALL_DEFER=1, GATE=0)

Evidence in the repository:
- Commit `e818cc2` (PR #449, 2026-10-21), message: "U3 London pub 28 FPS against 36 to 48 with the landing thread, 27 against 46 in a first pair, with the other run of the pair at the same time." So: sync 27 to 28 fps; landing thread 36 to 48 fps; one pair 27 to 46.
- `gpu/shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp` (around lines 2090 to 2108): one comment says the read back "waits for the whole GPU queue (U3 pub: 27 instead of 46 FPS ...)" and another says gated "loses the overlap with the GPU: U3 pub 46 of 60 FPS". So 60 appears only as a ceiling in a comment. No log, commit or document in the repository records a 60 fps measurement.
- Internal inconsistency: the same comment block attributes 46 fps to the ungated landing (commit) and to the gated mode (second comment).

Verdict: the audit's "boosted U3 from 27 to 60 fps" is not supported. The best-supported statement is "27 to 46 fps in one pair, and 28 to 36 to 48 with the landing thread." The claim also does not transfer to U2 as stated: it is U3 on the Windows PC port with native Vulkan, not U2 on KosmicKrisp/Metal, and the ARM `UNCHARTED_ASYNC_SMALL_READBACK` default is off and was not measured alone for U2. The nwB arms are the only U2 measurement that includes this family, and they also changed UMA behaviour.

## 6. Realistic ceiling on a fanless M2 Air: independent estimate

Carriage (1080p internal, 1440p output):
- Current measured envelope: 23 to 40 fps, median about 32.
- Best measured arm: 46 fps (21.5 ms), with about 8.5 ms per frame unaccounted for by GPU busy time. With GPU busy at about 13 ms per frame, 60 fps (16.7 ms) would need near-perfect CPU and GPU overlap and a GPU-busy reduction or stable clocks.
- The audit's 48 to 58 fps band is at the optimistic end of what the data can support. My estimate is 40 to 50 fps sustained, with 50 to 55 fps possible after the single-site and vsync-slot issues are fixed. 60 fps is not supported by any measurement in the repository.
- Thermal: the audit's 20 W to 10 W throttling figure is not measured in the repository. The 23 vs 40 fps modes occur within minutes on identical configs and may be thermal, vsync phase, or background load. No `pmset -g therm` or `powermetrics` log is in the repository to tell them apart.

Wreckage (1080p internal):
- Busy time per frame: 42 to 57 ms by the Metal state trace, or 72 to 97 ms by the IOAccelerator counter. Under the state trace, the GPU alone caps the frame at 17 to 24 fps even with perfect overlap. Under the counter the cap is 10 to 14 fps.
- My estimate: 12 to 20 fps at 1080p now. 25 to 35 fps needs a resolution reduction (810 to 900p internal plus upscaling) or a GPU-work cut of at least 35 to 40%. The audit's 30 to 38 fps at 1080p is not reachable from the listed hypothesis gains (each is +1.5 to 3 ms). Experiment 8's resolution step is the only one that addresses the magnitude.

Why the audit's reasoning is only partly sound:
- The "wait conservation" argument is correct for DrawRec-side sequential Finishes (section 4, point 1). It is not a reason the no-wait ceiling is trustworthy.
- The ceiling uses the 46 fps arm, which has the caveats in section 3.
- The arithmetic in section 3a shows the table double counts.

## 7. Measurements that would settle the open points

1. Full-window GPU busy: one `xctrace` attach per run, covering flips 4000 to 6000 (not 20 s), on the same config as the flip measurement; reconcile with the IOAccelerator counter in the same run.
2. Per-frame GPU work: sum `MTLCommandBuffer.gpuStartTime`/`gpuEndTime` per presented frame from the submit path, which gives GPU milliseconds rather than busy time.
3. Critical path, not thread sums: per-frame timestamps for DrawRec start/end, the GPU completion of frame N, the landing thread, and present. This answers whether the landing wait is on the frame's critical path.
4. The factorial and command-buffer test in section 4, with 5 ABAB pairs and UMA alias off.
5. Thermal and mode: `pmset -g therm` and `powermetrics --samplers gpu_power,thermal -i 1000` for a 10-minute carriage run, to test whether the 23 and 40 fps modes track thermal state.
6. U2 A/B for the PC readback flags, measured alone, with a picture check on every run.

## 8. Caveats on this validation

- C1: Per-run configuration is known only for the nw, ts and ab2 chains (from their scripts). Some runs with 37 to 49 fps (for example `u2-skip-both-1`, `stick-1`) have no recorded flags and are not used in the conclusions.
- C2: `kind=leaf` lines are 5 s summary windows and are not disjoint across sites. The ab2 runs sum to more than 100% of DrawRec wall time (up to 156%), so per-site percentages in those runs are unreliable. The baseline and nw arms are below 75%, which is plausible, and are used with that caveat.
- C3: The `[texdl]` and `[uma-dl]` lines are per call. Summing them into ms per flip is valid for DrawRec only if calls do not overlap, which holds for a single thread.
- C4: The 46.3% GPU trace (scratchpad `gpu_state.xml`) cannot be tied to a flip window, so the 46% figure is not a validated baseline.
- C5: `V1440-232618/wreckage-metal.xml` shares a directory with `wreckage-activity.json` (11.15 fps, with flip numbers) and `fire-steady-activity.json` (8.94 fps). No timestamp links the trace to a specific flip range, so the 50.5% busy figure is not tied to the 11.15 fps run. The 8.94 and 11.94 values are fire-scene runs, not the same run as the wreckage trace.
