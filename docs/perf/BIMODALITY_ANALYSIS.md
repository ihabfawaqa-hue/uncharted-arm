# U2 carriage flip-rate bimodality: per-run or within-run?

Read-only analysis of existing `[flip-rate]` logs. No game runs, builds, lock changes or source edits.
Scripts (scratch, not in repo): `scratchpad/bimodal_an.py`, `scratchpad/events_an.py`, plus the inline
histogram and stall scripts described at the end.

## Data and method

- Source: `/private/tmp/uncharted-arm-<run>/launch.log`, lines `[flip-rate] flip=N mono_ms=T`.
- `mono_ms` is milliseconds since boot. Boot is `kern.boottime` = 2026-11-13 22:53:31. Checked against the
  file mtime of `mm-def1` (last flip matches within 1 s).
- Time zero for each run is the first flip logged (`flip=1`), not the process start.
- Rates use 250-flip windows from flip 1000 onward. Regime boundaries (burst start and end) are the first
  60-flip rolling mean frame time below 20 ms (after flip 2500) and then above 40 ms.
- Excluded: `pace-r3A` (incomplete chain run). Pace arms C and D (`GOW3_VBLANK_HZ=0`, shows `480 Hz`) are
  listed separately because they are not default config.
- Coverage: 6 mm-def, 6 ab2, 6 ts, 6 tick, 7 rs, 8 nw, 6 uma, 8 pace, trace-on, texdl-on.

## Result 1: the timeline has three regimes, and every default run follows it

Typical default run (`ab2-def-a`, `mm-def1`), 250-flip windows from flip 1000:

```
ab2-def-a  28-34 fps plateau -> 54-60 fps burst (flips ~4373-5744) -> 17-19 fps tail (flips 5744-6111)
mm-def1    27-30 fps plateau -> 52-57 fps burst (flips ~3750-5080) -> 17 fps tail
```

Regime boundaries in wall-clock time from first flip:

| Boundary | Default-config runs | Notes |
|---|---|---|
| Plateau to burst | 121-122.5 s (sd 3.8 s overall) | Same wall time in every run. The flip number at the switch ranges 3750-4670. |
| Burst to tail | 134 s, 141-144 s, or 145-148 s | Three groups. Burst lasts about 12 s, 18-19 s or 24-25 s. |

## Result 2: the two groups are the burst-end time, not the first 2 minutes

The 4000-6000 window only sees the burst if it ends after flip 6000. Its rate therefore reflects when the
burst ends.

- Burst ends at about 134 s (for example `ab2-def-c`, `tsA2`, `tsA3`, `tsB2`, `tsB3`, `tick-off-c`,
  `tick-on-b`). Flip 4000-6000 is about 23 fps.
- Burst ends at about 146-147 s (for example `ab2-def-a/b`, `ab2-sync-a/b`, `mm-def*`, `rs-A1/2`,
  `tick-on-c`). Flip 4000-6000 is about 39-40 fps (mm runs are lower: lower plateau puts their burst end at flip 5080-5370, so the window is only partly burst, 26.7-32.2 fps).
- Burst-end flip numbers are not fixed (for example 4821-5762 in the ab2 and ts families), so this is not
  scene content tied to flip count.

So the 23 vs 39 split is a wall-clock burst-end effect inside the run. It is not a bimodal interval
distribution.

## Result 3: the interval histograms are not bimodal at 16.7/33.3 ms

1 ms bins, flips in each regime (`ab2-def-a` in brackets):

| Regime | Median | Peak (1 ms bins) | Share in 16.7+-1.5 / 33.3+-1.5 / 50 / 66.7 |
|---|---|---|---|
| Plateau | 30 ms [30] (slow-plateau runs 33-35) | 28-36 ms, broad | 0 / 0-40% / 0 / 0-1% |
| Burst | 17 ms [17] | 16-17 ms, with a second bump at 20-21 ms | 55-69% / 0 / 0 / 0 |
| Tail | 56-60 ms [56] | 55-63 ms, broad | 0 / 0 / 0-23% / 0-7% |

Whole-run histograms are therefore three unimodal peaks (about 17, 30 and 58 ms), not bimodal at
multiples of 16.7 or 33.3 ms. The tail sits between 3 and 4 vblanks and is not vblank-quantised. The
plateau peaks at about 30 ms in fast-plateau runs and 33-36 ms in slow-plateau runs. Log timestamps are at
`sceVideoOutSubmitFlip`, not at display, so a few ms of jitter is expected.

The `Stall:` lines in the slow-drop run (`ab2-def-c`) and the fast-drop run (`ab2-def-a`) report the same
GPU work in the plateau, about 29-31 ms of GPU ticks per frame. Plateau frames are GPU-paced, not
vblank-paced. The tail shows about 42-43 ms of GPU ticks in a 56-67 ms frame.

## Result 4: per-run component is real but small

- Plateau level (flips 1000 to bump) differs by about 5 fps across identical-config runs: `mm-def1`
  27.7 fps, `mm-caff` 29.5 fps, `ab2-def-a` 32.4 fps, `tsA1` 30.3 fps.
- It is larger across config families: `nwB1-3` and `nwC` 34-35 fps (UMA alias off, NOWAIT, TINY_STALE,
  ASYNC_SMALL_READBACK, TRACE_DL on) vs `nwA1-3` 30.4 fps (`GOW3_UMA_ALIAS=0`). Both families ran at
  overlapping times, so this is config, not time of day.
- Headers are identical across runs. Swapchain is VSync Fifo, GPU Apple M2, the same thread QoS dumps (12
  per run, all `interactive`/`default`). The only header difference is `VideoOut: vblank 480 Hz` in
  arms C and D. Thread core placement is not logged, so placement cannot be ruled out from logs.

## Result 5: start-time correlation (partial)

- Thermal log (`therm_mon.log`, 09:14:43 to 09:43:57, 308 samples) shows `therm:no-warning` throughout.
  Thermal throttling is not supported.
- The mm-def block (09:15-09:37) shows a monotone trend. Idle CPU (60 s window after start) rises from
  49.5% to 61-64%, and plateau rises from 27.7 to 29.5 fps. This is suggestive (n=6), not conclusive. The
  first run in the block, with the lowest idle CPU (49.5%, load 4.5), is the slowest.
- Pace runs (09:45-10:20) have the lowest default-arm plateaus (`pace-r1A` 26.2, `pace-r2A` 27.0,
  `pace-r2B` 24.1). The therm log stops at 09:43:57, so their load cannot be checked. This is consistent
  with a machine-busy window but unverified.
- The ts chain (04:47-05:09) shows the 134 s burst-end group for four of six runs in one window. Groups
  appear to cluster by time, which suggests machine state rather than a coin flip per run. The ab2 and
  tick runs show the same mix at other times.
- Log-line context around the bump and drop (+-40 lines) shows no obvious trigger. Pad input
  (`pad.ctl`, three `p 4000 250 ...` entries) is over in about 12 s and cannot explain a switch at 122 s.

## Ranked likely causes

1. Within-run, game-side or wall-clock timed event: the burst to tail switch is set by real time (about
   122 s and 134-147 s after first flip), not flip count. This drives the 23 vs 39 split. Confidence high
   that the switch is time-driven. Mechanism unknown.
2. Per-session machine state (background load, WindowServer and Gemini/ChatGPT CPU). This plausibly
   shifts plateau level by about 5 fps and may set which burst-end group a run lands in. Partly supported
   (mm block), not confirmed for the ts or pace clusters.
3. Per-run config difference (nw, ts-B, ab2-def's DEFERRED_READBACK, pace arms). Explains plateau shifts
   between families, not the 23 vs 39 split inside a family.
4. Thread placement or QoS: thread QoS is identical in headers. Untested (no per-thread placement logged).
5. vsync phase lock: weak. Intervals are not vblank-quantised, so a phase lock is not the mechanism.
   Thermal: ruled out (no warnings).

## Cheapest confirming experiments

1. Decide time-driven vs load-driven: launch two default runs back to back with a CPU load of about 4 busy
   cores started at t=0 and stopped at t=100 s (for example `yes >/dev/null` x4, killed after 100 s). If
   the burst start (about 122 s) and burst end (134-147 s) move with the load, the cause is environmental.
   If they stay fixed, the cause is a game timeline.
2. Thread placement: during a slow-drop run and a fast-drop run, sample `ps -M <pid>` or `top -H -pid <pid>`
   every 5 s over flips 4000-6000 (read-only), and log the per-thread CPU% and the GPU thread's state
   alongside `pmset -g therm`. Compare the GPU interrupt and frame threads.
3. Make the metric wall-clock-based: report fps for a fixed window after first flip (for example 130-150 s)
   or per regime, not for flips 4000-6000. Flip 4000-6000 is not a stable window because the switch times
   move with the plateau rate.

## Caveats

- Log timestamps are at submit, not display.
- The pad script has no input timestamps, and `triggers/` is empty in every run, so input timing is not
  confirmed.
- Pace arms C and D use a `480 Hz` vblank override and are not comparable to default runs.
- `nw*`, `ts*` and `ab2*` families differ in env config; the default group is `mm-def*` plus `ab2-def*`.
