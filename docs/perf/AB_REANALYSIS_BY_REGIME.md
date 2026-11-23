# U2 carriage A/B re-analysis by regime

Read-only recomputation of existing `[flip-rate]` logs in `/private/tmp/uncharted-arm-*/launch.log`.
No game runs, builds, lock changes or source edits. Scratch script: `scratchpad/regime_an.py` and `scratchpad/agg.py`
(not in the repo). Builds on `docs/perf/BIMODALITY_ANALYSIS.md`.

## Why this re-analysis

`BIMODALITY_ANALYSIS.md` showed that every default run passes through three time-driven regimes:
plateau (about 30 fps, 33 ms), burst (about 55 fps, 17 ms median), and tail (about 17 fps, 58-60 ms).
Earlier A/B comparisons used flips 4000-6000. Those windows straddle regimes by different amounts in each run,
so the same config spans 23 to 40 fps (`ab2-def-c` 23.5 vs `ab2-def-a` 39.9; `ab2-sync-a` 39.7 vs `ab2-sync-c` 29.5).
This report scores each arm per regime instead.

## Method

- Time zero is the first logged flip of each run. Wall-clock seconds come from `mono_ms`.
- Frame interval `iv[f]` = `mono_ms[f+1] - mono_ms[f]`. Regime edges use a 60-flip rolling **median**
  (a median is used because a single stall moved one burst edge in the first pass; the mean-based pass is superseded):
  - Burst start: first time after 60 s where the rolling median is below 20 ms.
  - Burst end: first time after burst start where the rolling median is above 40 ms.
- Plateau window = [60 s, min(110 s, burst start)). Every default run has burst start at 116-123 s, so this is [60, 110).
- Burst window = [burst start, burst end). Tail window = [burst end, burst end + 40 s], clipped to the log end.
  `tail len` in the tables shows the length actually covered. Logs stop near flip 6100, so many tails are 20-36 s.
- fps = flips inside the window divided by window length.
- Paired difference: arm run *i* minus control run *i*, in chain order. Singleton arms are not paired.
  Arm and control means are over all runs in each group.

## Run inventory

Completed = reached flip 6000 or later, which is where every run script stops. Partial runs are dropped.

| Family | Control (arm) | Used | Excluded and why |
|---|---|---|---|
| mm (default baseline) | mm-def1..5 | 5 | none. mm-caff (caffeinate) reported as a singleton |
| UMA alias, uma-* | uma-off-1..3 (alias 0) | 3 + 3 | uma-on-5min kept as singleton (12955 flips) |
| UMA alias, tick-* | tick-off-a..c (alias 0) | 3 + 3 | none |
| deferred readback, ab2 | ab2-sync-a..c | 3 + 3 | ab2-d1/d3/d5 and ab2-o2/o4/o6 (2600-2800 or about 1000 flips, incomplete) |
| resolution, rs | rs-A1..A4 | 4 + 3 | rs-A1 had an xctrace attached from flip 4000 (kept, flagged) |
| tiny stale, ts | tsA1..3 | 3 + 3 | none |
| nowait, nw | nwA1..3 | 3 + 5 | nwB1..3, nwC, nwX share the same B config (nwX also sampled `ps -M`) |
| scopy alias 0 | scA1..3 | 3 + 3 | none |
| scopy alias 1 | scAa1..3 | 3 + 3 | none |
| pace | pace-r1A..D, r2A..D, r3A..B | 10 | pace-r3C and r3D never ran (chain stopped; see `pace/chain.log`) |
| singletons | trace-on, texdl-on, scopyT1 | 3 | no matched control |

Arm definitions come from the chain scripts. UMA alias on/off is `GOW3_UMA_ALIAS` 1 or 0 (`tick_ab.sh`).
Deferred is `GOW3_DEFERRED_READBACK=1`. Tiny stale is `UNCHARTED_TINY_STALE=1`.
Resolution 1080p is `GOW3_INTERNAL_WIDTH=1920 GOW3_INTERNAL_HEIGHT=1080`.
nowait B config is `GOW3_UMA_ALIAS=1 GOW3_UMA_NOWAIT=1 UNCHARTED_TINY_STALE=1 UNCHARTED_ASYNC_SMALL_READBACK=1 UNCHARTED_TRACE_DL=1`.
Scopy fast is `UNCHARTED_SCOPY_FAST=1`. Pace arms: B `GOW3_FRAMES_AHEAD=2`, C `GOW3_VBLANK_HZ=0`, D both.

Note: the `tick` family is a second UMA-alias A/B, not a separate switch.

## Per-family results (mean over runs; paired diff vs control)

fps by regime. Burst and tail are mean over runs. "sd" is the sd of the paired differences.

| Family | Arm (n) vs control (n) | Plateau fps | Burst fps | Tail fps | Paired diff plateau / burst / tail (sd) |
|---|---|---|---|---|---|
| mm baseline | control (5) | 29.1 | 52.4 | 17.5 | |
| mm caffeinate | caff (1) vs control mean | 29.7 | 52.5 | 17.6 | +0.6 / +0.1 / +0.1 (single run, not paired) |
| UMA alias (uma-*) | on (3) vs off (3) | 30.0 vs 30.7 | 54.6 vs 55.1 | 15.3 vs 17.0 | -0.7 (0.1) / -0.5 (0.9) / -1.7 (0.8) |
| UMA alias (tick-*) | on (3) vs off (3) | 31.8 vs 30.7 | 55.0 vs 54.9 | 18.2 vs 17.2 | +1.1 (0.9) / 0.0 (0.6) / +1.0 (0.3) |
| deferred readback (ab2) | deferred (3) vs sync (3) | 32.5 vs 32.4 | 54.4 vs 55.0 | 18.0 vs 18.3 | +0.1 (0.1) / -0.5 (0.3) / -0.4 (0.5) |
| resolution (rs) | 1080p (3) vs A (4) | 30.6 vs 30.7 | 54.6 vs 54.6 | 17.2 vs 17.2 | -0.1 (0.1) / 0.0 (0.3) / -0.2 (0.1) |
| tiny stale (ts) | tinystale (3) vs A (3) | 31.0 vs 30.7 | 55.6 vs 55.0 | 17.2 vs 16.9 | +0.3 (0.0) / +0.6 (0.9) / +0.3 (0.1) |
| nowait (nw) | nowait-cfg (5) vs A (3) | 34.8 vs 30.7 | 55.6 vs 54.9 | 18.8 vs 17.0 | **+4.1 (0.4)** / +0.8 (0.1) / +1.3 (0.3) |
| scopy alias 0 | fast (3) vs A (3) | 30.6 vs 30.7 | 53.0 vs 55.0 | 17.0 vs 17.2 | 0.0 (0.1) / -2.0 (3.2) / -0.2 (0.3) |
| scopy alias 1 | fast (3) vs A (3) | 32.7 vs 31.6 | 55.5 vs 55.4 | 17.0 vs 17.5 | +1.1 (0.6) / +0.1 (0.1) / -0.5 (0.1) |
| pace | B / C / D vs A (see below) | not comparable | not comparable | not comparable | regime collapses (below) |

Singletons (no pairing, compare to the mm/uma controls only): trace-on plateau 31.0, burst 54.3, tail 17.3;
texdl-on 32.6 / 54.7 / 18.3; scopyT1 30.5 / 54.8 / 16.9; uma-on-5min 30.1 / 54.7 / 16.7 (5-minute run, same regimes).

### Nowait arms (detail)

- Plateau: all five B-config runs are 34.3-35.2 fps. Controls are 30.6-30.8. This is the only effect that is consistent
  in every pair (+3.5 to +4.6).
- Burst: 55.0-56.6 fps (mean 55.6), median interval 17 ms in every run. Controls are 54.2-56.0. The burst does **not**
  approach 60 fps. The 17 ms median is the 60 Hz vsync period, and the mean is pulled to 55-57 by a second mode near 20 ms.
  The burst is effectively at the display cap, so only the plateau and tail can move.
- Tail: 18.0-20.2 fps, median interval 46-51 ms (controls 56-60 ms). Tails of nwB1, nwB2 and nwC cover only 19-22 s.
- The "~46 fps" figure is a window artifact. Flips 4000-6000 for these runs give 45.6-46.7 fps (see the appendix, last column),
  but that window is partly burst. Whole-run mean from flip timestamps is about 38 fps. Per regime the rate is 35 / 56 / 19.
- The five switches (ALIAS, NOWAIT, TINY_STALE, ASYNC_SMALL_READBACK, TRACE_DL) are bundled and cannot be attributed. `UNCHARTED_TRACE_DL=1` is a trace knob, so the bundle may be
  faster with trace off. Retest each switch separately.

### Pace arms (not comparable)

- Pace control A runs were slower than the other families (plateau 25.7, 27.5, 29.7). Burst median in r2A and r3A is 24 ms
  (41 fps), not 17 ms, so the 20 ms detector does not find a 55 fps burst in these runs.
- Collapses: in three completed runs (pace-r1C, pace-r2B, pace-r2D) the frame time jumps to 66-106 ms at 70-80 s,
  so the 60-110 s plateau window is contaminated. pace-r1C has no burst at all. pace-r1D and pace-r2A have tails of 6.7 and 9.6 fps.
- With these failures, per-arm plateau means are A 27.6, B 24.4, C 24.5 (n=2), D 24.7 (n=2). None of these supports
  a conclusion. Pace arms C and D are not run in default config and are not comparable to the rest.

## Which earlier conclusions survive

| Earlier claim | Result by regime | Verdict |
|---|---|---|
| Stale tiny readback neutral | plateau +0.3, burst +0.6 (sd 0.9), tail +0.3 | **Survives** |
| UMA alias neutral/slower | uma-* tail -1.7, tick-* tail +1.0 (opposite sign); plateau and burst within 1 fps | **Neutral survives; "slower" does not.** The tail effect has the opposite sign in the two UMA-alias families |
| Deferred readback neutral | plateau +0.1, burst -0.5, tail -0.4 | **Survives** |
| 1080p resolution equal | plateau -0.1, burst 0.0, tail -0.2 | **Survives** |
| Nowait about 46 fps | per regime 34.8 / 55.6 / 18.8; the 46 is the flips 4000-6000 window | **Does not survive as stated.** Nowait raises the plateau by about 4 fps and tail by about 1, and the burst does not change |
| Pace arms | collapses at 70-80 s in 3 runs; A baseline differs from other families | **Inconclusive** |
| Scopy fast arms (no earlier claim restated here) | alias 0: plateau 0.0, burst -2.0 (driven by scB1 at 19 ms median), tail -0.2; alias 1: +1.1 / +0.1 / -0.5 | **Neutral.** A tail effect in a first mean-based pass (scB1 at 30 fps) was a burst-edge error, corrected by the median-based edges |
| Burst-end groups at about 134 s and about 146 s | 17 of 58 non-pace runs end at 130-136 s; the rest at 140-148 s; within-family, not config | **Survives** (BIMODALITY_ANALYSIS.md Result 2) |

Flip candidates (overall neutral, but one regime moves):
- nowait bundle: plateau +4.1 in every pair. This is the largest regime effect in the set.
- UMA alias on, tick-* family: plateau +1.1 and tail +1.0, but sd 0.9 and the sister family is the opposite sign on tail. Weak.
- Scopy fast, alias 1: plateau +1.1 (sd 0.6), burst and tail unchanged. Weak.

## Burst timing

- Burst start 115-123 s after first flip. The uma-* runs start earlier (115-117 s) than tick, ts, scopy and ab2 runs (120-123 s).
- Burst end 130-148 s. Groups: about 134 s (burst length 11-13 s) in 17 of 58 non-pace runs, and 145-148 s (length 24-25 s)
  in most of the rest.
- Burst fps 54-57 in every default and nowait run; median interval 17 ms.
- Tail 16-20 fps, median 55-60 ms in default runs; tail is faster only in nowait arms.

## Ranked retest list (regime-aware windows)

1. **Nowait switches, one at a time** with ALIAS=1: test `UNCHARTED_TRACE_DL=0` and `GOW3_UMA_NOWAIT` alone. Measure plateau 60-110 s; this is the only proven lever (+4 fps).
2. **Nowait + ASYNC_SMALL_READBACK** only, without TINY_STALE, to isolate which of the four changes the plateau.
3. **UMA alias on vs off**, 6 pairs in each family, with plateau 60-110 s and tail as its own metric. Neutral so far; resolve the tail sign.
4. **Tick-on (alias 1) plateau**: +1.1 with sd 0.9; repeat with at least 6 pairs.
5. **Scopy fast, alias 1**: +1.1 plateau, sd 0.6; low priority.
6. **Pace B (FRAMES_AHEAD=2)**: plateau -8 to +0 between reps. Repeat only with a collapse guard (flag runs with a 70-110 s frame-time jump).
7. **Pace C/D (VBLANK_HZ=0)**: 2 of 4 completed C/D runs collapse at 70-80 s (r1C, r2D), and r1D has a 6.7 fps tail. Investigate the collapse before retesting; low priority.
8. Deferred readback, tiny stale, 1080p: neutral, drop from retest.

Recommended measure for every future A/B: plateau fps over [60, 110) s, burst start and end from the rolling median,
burst fps, and tail fps over the next 40 s. Never use flips 4000-6000.

## Appendix: per-run values

Columns: plateau = fps over [60,110) s; burst = [start,end) from the rolling median; tail len = seconds covered.
"old" = the flips 4000-6000 fps used by the earlier A/B tables.

| run | family/arm | flips | plateau fps | burst start-end (s) | burst fps | burst median ms | tail fps | tail len s | old fps 4000-6000 |
|---|---|---|---|---|---|---|---|---|---|
| mm-def1 | mm/ctrl | 6082 | 28.0 | 119.1-144.9 | 51.9 | 18.0 | 17.2 | 40.0 | 26.7 |
| mm-def2 | mm/ctrl | 6023 | 29.4 | 121.8-146.2 | 51.6 | 18.0 | 17.7 | 40.0 | 28.2 |
| mm-def3 | mm/ctrl | 6057 | 29.4 | 121.9-146.2 | 52.2 | 17.0 | 17.5 | 40.0 | 30.3 |
| mm-def4 | mm/ctrl | 6058 | 29.3 | 122.0-146.7 | 52.3 | 17.0 | 17.5 | 40.0 | 30.4 |
| mm-def5 | mm/ctrl | 6056 | 29.5 | 121.7-146.4 | 54.1 | 17.0 | 17.7 | 40.0 | 32.2 |
| mm-caff | mm/caffeinate | 6063 | 29.7 | 121.6-147.3 | 52.5 | 17.0 | 17.6 | 39.0 | 32.3 |
| uma-off-1 | uma/off | 6513 | 30.4 | 115.4-140.7 | 54.5 | 17.0 | 17.0 | 40.0 | 31.3 |
| uma-off-2 | uma/off | 6137 | 30.9 | 117.1-130.6 | 56.2 | 17.0 | 17.1 | 40.0 | 23.0 |
| uma-off-3 | uma/off | 6109 | 30.7 | 117.3-142.0 | 54.5 | 17.0 | 16.9 | 40.0 | 31.6 |
| uma-on-1 | uma/on | 6187 | 29.8 | 116.8-143.5 | 54.5 | 17.0 | 14.4 | 40.0 | 29.2 |
| uma-on-2 | uma/on | 6145 | 30.1 | 116.2-141.3 | 54.5 | 17.0 | 16.5 | 40.0 | 27.7 |
| uma-on-3 | uma/on | 6106 | 30.0 | 117.1-142.0 | 54.8 | 17.0 | 15.1 | 40.0 | 28.2 |
| uma-on-5min | uma/on (5 min) | 12955 | 30.1 | 116.3-140.6 | 54.7 | 17.0 | 16.7 | 40.0 | 29.8 |
| tick-off-a | tick/off | 6132 | 30.5 | 120.2-145.0 | 54.8 | 17.0 | 17.1 | 40.0 | 33.2 |
| tick-off-b | tick/off | 6103 | 30.7 | 121.9-146.4 | 54.7 | 17.0 | 17.2 | 36.0 | 34.0 |
| tick-off-c | tick/off | 6146 | 30.8 | 122.1-134.0 | 55.3 | 17.0 | 17.3 | 40.0 | 23.0 |
| tick-on-a | tick/on | 6191 | 31.0 | 122.1-146.7 | 54.7 | 17.0 | 18.0 | 36.0 | 35.6 |
| tick-on-b | tick/on | 6176 | 31.1 | 122.1-133.8 | 55.5 | 17.0 | 17.9 | 40.0 | 24.1 |
| tick-on-c | tick/on | 6132 | 33.1 | 121.8-146.0 | 54.7 | 17.0 | 18.8 | 21.3 | 39.6 |
| ab2-sync-a | ab2/sync | 6123 | 32.9 | 121.9-146.4 | 54.7 | 17.0 | 19.4 | 20.9 | 39.7 |
| ab2-sync-b | ab2/sync | 6132 | 33.1 | 122.1-146.6 | 54.9 | 17.0 | 18.1 | 20.9 | 39.9 |
| ab2-sync-c | ab2/sync | 6190 | 31.2 | 122.3-140.8 | 55.4 | 17.0 | 17.6 | 40.0 | 29.5 |
| ab2-def-a | ab2/deferred | 6112 | 33.1 | 121.9-147.6 | 53.9 | 17.0 | 18.5 | 19.8 | 39.9 |
| ab2-def-b | ab2/deferred | 6133 | 33.1 | 122.1-147.1 | 54.1 | 17.0 | 18.3 | 20.2 | 40.1 |
| ab2-def-c | ab2/deferred | 6130 | 31.4 | 122.2-134.0 | 55.3 | 17.0 | 17.2 | 40.0 | 23.5 |
| rs-A1 | rs/A (xctrace) | 6144 | 30.7 | 122.0-147.2 | 54.4 | 17.5 | 17.4 | 36.3 | 34.9 |
| rs-A2 | rs/A | 6147 | 30.7 | 121.7-146.7 | 54.4 | 17.0 | 17.5 | 36.6 | 34.8 |
| rs-A3 | rs/A | 6202 | 30.8 | 122.1-143.7 | 55.0 | 17.0 | 17.3 | 40.0 | 31.0 |
| rs-A4 | rs/A | 6176 | 30.5 | 121.8-146.6 | 54.5 | 17.0 | 16.8 | 40.0 | 33.8 |
| rs-B1 | rs/1080p | 6144 | 30.6 | 122.3-147.1 | 54.6 | 17.0 | 17.4 | 36.5 | 34.4 |
| rs-B2 | rs/1080p | 6187 | 30.7 | 121.9-146.0 | 54.6 | 18.0 | 17.1 | 40.0 | 33.4 |
| rs-B3 | rs/1080p | 6154 | 30.6 | 122.0-146.9 | 54.6 | 17.0 | 17.1 | 36.5 | 34.7 |
| tsA1 | ts/A | 6163 | 30.6 | 118.7-143.7 | 54.3 | 17.0 | 17.1 | 40.0 | 32.5 |
| tsA2 | ts/A | 6115 | 30.7 | 122.2-134.4 | 55.4 | 17.0 | 16.9 | 40.0 | 22.7 |
| tsA3 | ts/A | 6124 | 30.8 | 122.5-134.1 | 55.4 | 17.0 | 16.8 | 40.0 | 22.6 |
| tsB1 | ts/tiny-stale | 6123 | 30.9 | 121.7-140.9 | 56.1 | 17.0 | 17.4 | 40.0 | 29.2 |
| tsB2 | ts/tiny-stale | 6180 | 31.1 | 122.1-134.4 | 55.5 | 17.0 | 17.0 | 40.0 | 23.3 |
| tsB3 | ts/tiny-stale | 6166 | 31.1 | 122.4-134.2 | 55.3 | 17.0 | 17.1 | 40.0 | 23.1 |
| nwA1 | nw/A | 6147 | 30.7 | 121.0-145.8 | 54.2 | 17.0 | 17.1 | 40.0 | 33.2 |
| nwA2 | nw/A | 6173 | 30.6 | 121.7-145.9 | 54.6 | 17.0 | 17.1 | 40.0 | 33.6 |
| nwA3 | nw/A | 6116 | 30.8 | 121.9-141.7 | 56.0 | 17.0 | 16.9 | 40.0 | 29.2 |
| nwB1 | nw/nowait-cfg | 6365 | 34.6 | 121.9-147.0 | 55.0 | 17.0 | 18.7 | 20.4 | 46.7 |
| nwB2 | nw/nowait-cfg | 6372 | 35.2 | 122.0-145.5 | 55.5 | 17.0 | 18.4 | 22.0 | 45.6 |
| nwB3 | nw/nowait-cfg | 6125 | 34.3 | 121.6-136.1 | 56.6 | 17.0 | 18.0 | 40.0 | 30.8 |
| nwC | nw/nowait-cfg | 6450 | 35.1 | 121.2-147.0 | 55.5 | 17.0 | 20.2 | 18.8 | 46.7 |
| nwX | nw/nowait-cfg (ps) | 9076 | 34.6 | 122.2-147.5 | 55.4 | 17.0 | 18.4 | 40.0 | 46.5 |
| scA1 | scopy0/A | 6106 | 30.7 | 121.2-141.8 | 55.9 | 17.0 | 16.9 | 40.0 | 29.5 |
| scA2 | scopy0/A | 6120 | 30.5 | 122.2-147.6 | 53.7 | 17.0 | 17.4 | 35.1 | 34.5 |
| scA3 | scopy0/A | 6110 | 30.7 | 121.9-133.7 | 55.3 | 17.0 | 17.1 | 40.0 | 22.6 |
| scB1 | scopy0/fast | 6103 | 30.6 | 123.0-144.2 | 49.4 | 19.0 | 17.0 | 40.0 | 27.1 |
| scB2 | scopy0/fast | 6162 | 30.6 | 122.1-146.6 | 54.5 | 17.0 | 16.9 | 40.0 | 33.5 |
| scB3 | scopy0/fast | 6122 | 30.7 | 122.9-134.7 | 55.2 | 17.0 | 17.0 | 40.0 | 22.6 |
| scAa1 | scopy1/A | 6178 | 31.2 | 122.9-134.8 | 55.4 | 17.0 | 17.3 | 40.0 | 24.0 |
| scAa2 | scopy1/A | 6107 | 32.2 | 123.2-134.8 | 55.6 | 17.0 | 17.6 | 40.0 | 24.9 |
| scAa3 | scopy1/A | 6153 | 31.6 | 123.1-134.8 | 55.3 | 17.0 | 17.6 | 40.0 | 24.5 |
| scBa1 | scopy1/fast | 6121 | 33.1 | 123.2-135.0 | 55.5 | 17.0 | 16.8 | 40.0 | 24.7 |
| scBa2 | scopy1/fast | 6157 | 32.7 | 122.9-134.6 | 55.4 | 17.0 | 17.2 | 40.0 | 24.5 |
| scBa3 | scopy1/fast | 6167 | 32.4 | 122.9-134.7 | 55.5 | 17.0 | 17.1 | 40.0 | 23.8 |
| pace-r1A | pace r1/A | 6051 | 25.7 | 121.4-148.7 | 48.4 | 19.0 | 16.0 | 40.0 | 22.3 |
| pace-r1B | pace r1/B | 6031 | 24.2 | 98.1-123.7 | 52.8 | 18.0 | 15.2 | 40.0 | 14.0 |
| pace-r1C | pace r1/C | 6029 | 18.5 | none (collapse ~70 s) | NA | NA | NA | NA | 14.0 |
| pace-r1D | pace r1/D | 6054 | 29.3 | 122.7-126.0 | 48.3 | 21.0 | 6.7 | 40.0 | 15.1 |
| pace-r2A | pace r2/A | 6045 | 27.5 | 122.0-165.5 | 40.8 | 24.0 | 9.6 | 40.0 | 23.6 |
| pace-r2B | pace r2/B | 6061 | 19.1 | 127.0-170.1 | 36.3 | 24.0 | 16.5 | 40.0 | 22.2 |
| pace-r2C | pace r2/C | 6024 | 30.4 | 121.4-164.1 | 43.9 | 23.0 | 16.8 | 3.8 | 42.4 |
| pace-r2D | pace r2/D | 6059 | 20.1 | none (collapse ~80 s) | NA | NA | NA | NA | 16.1 |
| pace-r3A | pace r3/A | 6082 | 29.7 | 121.5-none | NA | NA | NA | NA | 50.4 |
| pace-r3B | pace r3/B | 6077 | 29.8 | 122.0-162.6 | 44.0 | 24.0 | 14.8 | 15.9 | 37.8 |
| trace-on | single | 6138 | 31.0 | 120.7-145.6 | 54.3 | 17.0 | 17.3 | 35.7 | 34.8 |
| texdl-on | single | 6106 | 32.6 | 120.7-145.2 | 54.7 | 17.0 | 18.3 | 26.0 | 37.3 |
| scopyT1 | single | 6178 | 30.5 | 121.0-146.0 | 54.8 | 17.0 | 16.9 | 40.0 | 34.0 |

## Caveats

- Log timestamps are at submit, not display. A few ms of jitter is expected.
- Run-to-run plateau spread in one config is about 2 fps (for example mm-def1 28.0, mm-def5 29.5), so differences under about 1.5 fps are inside noise. Most pairs have n=3.
- Machine state moved over the session. The pace chain (09:45-10:25) and the ts/ab2/nw/scopy blocks sat in different machine windows.
  Pace A baselines are lower than default baselines for that reason.
- Burst-end group membership is not fixed to flip count. It is a per-run wall-clock effect (see BIMODALITY_ANALYSIS.md).
- Pace runs use a different regime signature (24 ms burst, collapses). They are reported, not averaged into default conclusions.
- This report scores regimes. It does not prove mechanisms. The cheapest discriminating test is still the load-injection test in BIMODALITY_ANALYSIS.md.
