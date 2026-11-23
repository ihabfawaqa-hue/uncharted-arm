# CPU overhead audit: U2 draw thread and guest write-fault path

Date: 2026-11-23. Read-only audit. Nothing was built, run, or edited; the shared lock was not touched.

Sources: `out/u1-translation/gow3gpu-source/gpu/shadps4/video_core/` (the patched snapshot, so line numbers refer to it), `gpu/shim/gow3_toggles.h`, `src/runtime_memory.c`, and `scripts/arm64/patch_gow3_gpu.py` and `scripts/arm64/run.sh`. The profile percentages are the figures given in the request and were not re-measured. Nothing below is measured unless it says so; "est." marks an estimate from code reading.

## Summary

- **GetDenseArena** is a linear fixpoint scan with a heap-allocated vector on every bind. An O(1) hint plus an ordered map removes most of the measured ~7 ms/flip. Low risk.
- **Write faults** come from re-arming protection on upload, so every CPU write to a page the GPU has read since its last write costs a signal. The default 256 KiB fault window trades signals for upload volume. On a guest thread, a fault that hits GPU-modified bytes blocks on a GPU-thread round trip that ends in a full `scheduler.Finish()`. This is the one path in the handler that can wait on the GPU. It is a hypothesis for part of the ~6 ms/frame until counted.
- **Per draw**, the motion-vector path copies the whole index buffer (up to 64 MB) before consulting the index-range cache, on hits as well as misses. Moving the copy into the miss path does not change behavior.
- **Diagnostics** on the hot path are not gated: `WaitTimer` reads the clock twice per wait, and some atomics run per page or per draw.
- **memcpy**: the largest avoidable volume is arena upload and readback staging. The UMA alias path that removes it is default off, and `run.sh` does not set it.

## 1. GetDenseArena (buffer_cache.cpp:1196-1226)

**Call frequency.** `GetArena` (buffer_cache.cpp:1100-1102) dispatches to `GetDenseArena` whenever sparse residency is unsupported. Callers per bind: `ObtainBuffer` (buffer_cache.cpp:920, and the watched-read path at :868), `ReadMemory` (:309), `DeferGuestCopy` (:475), `DownloadGuestRange` (:1011). For draws, `ObtainBuffer` is reached once per bound storage or texel buffer (rasterizer.cpp:3380), once per merged vertex range (:2969), and once for the index buffer (:3034). Dispatches follow the same path. The count per flip is not measured.

**Why each call is expensive.** On the common hit path, a request fully inside one arena still does this:
- `std::vector<DenseArena*> selected` (:1201) allocates on its first `push_back`.
- The `do { ... } while (changed)` loop (:1203-1217) rescans all of `dense_arenas` at least twice. Each candidate is checked with `std::ranges::find` over `selected` (:1206).
- Each `DenseArena` is a separate heap object behind a `unique_ptr`, so every scan is a pointer chase.
- The single-arena return (:1219-1221) comes only after the full scan.

The cost is O(N arenas) plus one malloc per bind, which is consistent with 11-14% self time.

**Proposal.**
- (a) **Hint.** Keep `last_hit` and `last_hit_gen` as members. At entry, if `last_hit_gen == dense_generation` and `last_hit` covers `[first_block, last_block]`, return `last_hit->buffer.get()`. `dense_generation` is bumped on every migration (buffer_cache.cpp:1291 and :1125), so the hint is invalidated correctly. Retired arenas stay alive through `DeferOperation` (:1377-1382), and the generation check guards the hint anyway.
- (b) **Ordered map.** Dense arenas are disjoint: the merge loop absorbs overlaps, and adjacent arenas stay separate. A `std::map<u64 start_block, DenseArena*>`, maintained at `push_back` (:1385) and at the `erase_if` (:1376-1381), gives O(log N) containment lookup. The migration path stays as it is for requests that span arenas.
- Also change `selected` to a `boost::container::small_vector` so the common case does not allocate.

**Expected saving.** Est. 6-7 ms/flip of the 7 ms measured. **Risk:** low. The new fast path is exactly the existing return condition (:1219-1221), and migration is untouched.

## 2. Memory tracker and write-fault path

### 2a. Why there are so many faults

Protection is armed only on upload, and it is disarmed by the fault:
- **Arm.** `ForEachUploadRange` (memory_tracker.h:109) calls `ForEachModifiedRange<CPU, clear>` (region_manager.h:138-172). That clears the CPU-dirty bits and calls `UpdateProtection<true>` (region_manager.h:206-215), which goes to `UpdatePageWatchersForRegion` (page_manager.cpp:208), then `Protect` → `AddressSpace::Protect` (shim gow3gpu.cpp:361) → `runtime_memory_gpu_protect` (runtime_memory.c:806) → `host_protect` (runtime_memory.c:222, `mprotect` at :263), once per VMA run.
- **Disarm.** `GuestFaultSignalHandler` (page_manager.cpp:72) calls `OnWriteFault` → `InvalidateRegion` (memory_tracker.h:85), which marks the page CPU-dirty via `ChangeRegionState<CPU,true>` (region_manager.h:85). `UpdateProtection<false>` then unprotects it.

So a fault happens when the guest writes a page that was uploaded since its last write. Faults per frame are therefore about the number of 16 KiB pages (or 256 KiB windows, see below) that the guest writes and the GPU binds through the arena path within one frame.

**Which ranges.** Only buffers that take the arena path re-arm protection: read-only binds of 16 KiB or less go to the stream copy (buffer_cache.cpp:881), and above that the arena path is taken (`STREAM_THRESHOLD` = 16 KiB, buffer_cache.h:72). The constant ring copies with `CopySparseMemory` (rasterizer.cpp:3217-3230) are reads and do not re-arm protection, so ring constants are not the cause unless they also reach the arena path. The likely candidates are per-frame skinning or vertex output and large per-frame constant or storage buffers. The hot window `0x104xxxxxxx` (buffer_cache.cpp `NoteHotUse`) is the best starting region. The repository has no per-range fault data.

**Counter caveat.** `Gow3Stats::tracker_faults` counts pages (region_manager.h:245), and `gpu_signal_faults` counts only GPU-thread signals (page_manager.cpp:80). Guest-thread signals are not counted anywhere. The earlier 1143/s figure may therefore be pages rather than signals. Check which one before using it as a ratio.

**The window.** `ExtendWriteFault` (buffer_cache.cpp:291-300; region_manager.h:113-124) unprotects up to 256 KiB of not-GPU-modified pages per fault and marks them dirty (`cpu |= add`). A sequential fill then faults once per window, but every window is re-uploaded in full when bound, even if only a few bytes changed. `GOW3_FAULT_WINDOW=16` turns the window off (buffer_cache.cpp:293-294).

### 2b. What happens inside the handler

- **No draw-pipe wait on guest threads.** `OnWriteFault` → `InvalidateMemory` (vk_rasterizer.cpp:4521-4534) calls `DrainDrawPipe`, but that returns immediately unless the caller is the GPU command thread (vk_rasterizer.cpp:656-660). This corrects the working assumption that the handler waits on the draw pipe.
- **Possible blocking GPU round trip.** On guest threads `assume_locks` is false (page_manager.cpp:95). If the page holds GPU-modified bytes, `InvalidateRegion` calls `on_flush` (memory_tracker.h:85-100), which calls `ReadMemory(..., assume_locks=false)`. That goes to `liverpool->SendCommand<true>` (buffer_cache.cpp:303-327; liverpool.h:142-156), which blocks the guest thread on a semaphore until the GPU thread runs `DownloadMemory`. `DownloadMemory` ends in `scheduler.Finish()` (buffer_cache.cpp:771), a full GPU drain. `ResolveReadbacks` with pending readbacks has the same shape (texture_cache.cpp:190).

This is a hypothesis for part of the ~6 ms/frame. It requires a GPU-modified page that the guest then writes, and whether that is common in U2 is not known. Confirm with the counters in section 6.

### 2c. Options

| Option | What it changes | Est. saving | Risk |
|---|---|---|---|
| A. Count first | Per-1 MiB fault histogram; separate guest-thread signal counter; count of `on_flush` from fault threads and their wait time | None (measurement) | None |
| B. Smaller fault window (`GOW3_FAULT_WINDOW` 64 or 16) | Fewer dirty pages per fault, more signals | Unknown; trades signal time for upload bytes | Performance only |
| C. Fault-time download waits on a tick, not `Finish()` | The UMA path already does this with `uma_write_ticks` and `scheduler.Wait(tick)` (buffer_cache.cpp:~680-720) | Could remove the GPU-wide drain from each fault; split of the 6 ms unknown | Medium: needs complete per-range tick tracking and a fallback to `Finish()` |
| D. Batch re-protection to end of bind phase | Fewer `mprotect` calls and TLB shootdowns | Unknown | High: a page left writable can miss a guest write, so the next bind serves stale data |
| E. Hot pages (`GOW3_HOT_PAGES`, opt-in) | Leaves hot pages unprotected and re-uploads them every bind | Negative as tested | The code notes a regression (33 FPS, ~14k pages, region_manager.h:224-236) |
| F. Hardware-assisted tracking | userfaultfd write-protect is Linux-only (page_manager.cpp, under `__linux__`); Darwin has no soft-dirty bits; Mach exception ports cost the same trap | None practical on macOS | n/a |

Recommended order: A, then C (if the counters show fault-time waits), then B. D is not recommended without A.

## 3. Per-draw CPU costs (top 15)

| # | Cost | Location | Change |
|---|---|---|---|
| 1 | Dense-arena scan and malloc per bind | buffer_cache.cpp:1196-1226 | Hint and ordered map (section 1) |
| 2 | Full index-buffer copy before the index-range cache lookup, on hits too | rasterizer.cpp:1542-1550; `IndexRange` vk_object_motion.h:40-42; `IndexRangeCache::Get` motion_history.h:77-94 | Move the copy into the scan callback. The cache revalidates by frame count, not by reading bytes, so behavior is unchanged |
| 3 | Bone-palette hash per small-skeleton buffer per motion draw | rasterizer.cpp:1515-1530 (`HashSparseMemory`) | Memo per buffer keyed on the guest-write generation |
| 4 | `GetParams` per stage per draw: unordered_map find, shared_ptr copy, epoch check | regs_shader.h:292-300; called at vk_pipeline_cache.cpp:849 and from `RefreshGraphicsStages` | Skip when `liverpool->gfx_reg_checksum` is unchanged (already used at :836) |
| 5 | `RefreshFlatBuf` per stage per draw: copies all user data, runs the walker, reads flat slots | vk_pipeline_cache.cpp:856; info.h:276-290 | Run only when raw user data changed (memcmp first) |
| 6 | Two `RefreshGraphicsStages` passes for motion-capable draws, plus a `ClassifyBuffer` loop over VS buffers each draw | vk_pipeline_cache.cpp:1057-1073, 1106 | Memo per VS hash |
| 7 | `PublishGraphics` and `PublishShaders` walk all pending entries each draw | vk_pipeline_cache.cpp:706, 759; called from `GetGraphicsPipeline` (:873-874) | Atomic "something finished" flag, or poll every N draws |
| 8 | Global texture-cache mutex on every texture bind | texture_cache.cpp:1096 (`FindImage`) | Per-thread memo of ImageId keyed on desc hash and generation (a `TextureViewMemo` toggle exists) |
| 9 | XXH3 over the sampler struct on every `GetSampler`, before the thread-cache test | texture_cache.cpp:1556 | Compare the thread slot first, hash only on miss |
| 10 | `InvalidateMemoryFromGPU` per written storage buffer takes the mutex and walks the page table | rasterizer.cpp:3393 → texture_cache.cpp:713-727 | Early return via a per-page image bitmap, or batch per draw |
| 11 | `ResolveReadbacks` and `FlushRetiredBacking` per `ObtainBuffer`, with a scope object built first | buffer_cache.cpp:860; texture_cache.cpp:97-100, 139-141 | Check the atomics before constructing the scope |
| 12 | Descriptors: pushConstants every draw; without push descriptors, `DescriptorHeap::Commit` and `updateDescriptorSets` every draw; push-descriptor path re-copies write structs into the record chunk | vk_pipeline_common.cpp:33, 41-72, 80-84 | Per-pipeline `VkDescriptorUpdateTemplate`; skip pushConstants when byte-equal to the last recorded value |
| 13 | Draw-pipe drains at every sync point (Draw, Dispatch, InvalidateMemory, ReadMemory, UnmapMemory, ProcessDownloadImages); each spins until stage B catches up | vk_rasterizer.cpp:656, 1235, 2039, 2165, 2482, 4527, 4549, 4610, 4641; vk_draw_pipe.h:106-125 | Use `drains_by_reason` (vk_draw_pipe.h:102) to remove drains not needed for ordering. Note that stage B spins 50-200 µs between packets (vk_draw_pipe.h:179-207), so part of "DrawPipe::Run self 12%" is idle spin, not work |
| 14 | Pool miss calls `work_semaphore->Refresh()`, a device query | vk_resource_pool.cpp:29-35 | Grow earlier instead of querying |
| 15 | Ungated stats on hot paths: `WaitTimer` clock reads (used in vk_scheduler.cpp:415-435, 482, 576); `tracker_faults` per page; `Gow3Stats::draws` per draw | gow3_toggles.h:135-142; region_manager.h:245; vk_rasterizer.cpp:1224 | Gate on `Gow3Stats::enabled` |

Checked and not a problem: trace hooks are gated by function-local static bools (`UNCHARTED_TRACE_*`, `GOW3_*`), so there is no per-draw `getenv`. The only per-frame `std::remove` is behind `GOW3_SCENE_DEBUG` (vk_rasterizer.cpp:1422). `Gow3Toggle::Disabled` is one relaxed atomic load (gow3_toggles.h:76).

**Attribution of the profile.** The end-of-pipe path (liverpool.cpp:333-363) runs `ProcessDownloadImages` (which drains, vk_rasterizer.cpp:4608-4611), `ReadBackSmallWrittenBuffers` (vk_rasterizer.cpp:4587-4606), and then `WaitHostCopies` and `WaitDeferredSignals`. Each small GPU-modified readback goes through `DownloadMemory`, which calls `scheduler.Finish()` (buffer_cache.cpp:771) because coalescing is opt-in and off by default (uncharted_coalesce.h, `End` returns early). So the 31% "RunEventWriteEop" is mostly time waiting for the GPU or stage B, not CPU work.

## 4. Costs from our patches and from the snapshot

"Patch" means text generated by `patch_gow3_gpu.py`. A grep of the generator found no match for the motion index copy, the ring vector, or the fault window, so those come from the gow3gpu-source snapshot.

| Item | Default in a U2 run | Where | Needed in U2? | Change |
|---|---|---|---|---|
| Dense-arena scan | Always on | buffer_cache.cpp:1196 (patch: patch_gow3_gpu.py:606, 8546-8585) | Yes (correct path) | Speed-up only; not opt-in |
| Fault window, 256 KiB | On | buffer_cache.cpp:291-300 (source) | Not shown: no measurement in the repo | Measure; consider 64 KiB or 16 KiB default |
| Motion index copy | On when camera tracking is on (`GOW3_UPSCALER` unset; vk_camera_motion.cpp:57-60) | rasterizer.cpp:1542-1550 (source) | Object motion yes; the copy on cache hits no | Move copy to miss path (no opt-in needed) |
| 864-byte gbuffer constant copies with `std::vector` | On with camera tracking | rasterizer.cpp:3217-3230, 3294-3302 (source) | Yes | Fixed-size storage; no heap allocation |
| Scalar-copy HLE | On for U2 (run.sh:127 sets ordered mode) | vk_shader_hle.cpp:272-345 (patch: :5723) | Yes (correctness port) | Its per-call `ReadMemory` drains the GPU (vk_shader_hle.cpp:319). `UNCHARTED_SCOPY_FAST` exists but is off (vk_shader_hle.cpp:261-266) |
| Small-written and tiny readbacks at EOP | On (patch: :6312, :6389) | liverpool.cpp:338; rasterizer.cpp:4587 | Yes for guest-visible results | Each range drains. Evaluate `UNCHARTED_SYNC_COALESCE=1` (off) |
| Whole-range image invalidation on scalar copy | On (patch: :6276) | vk_shader_hle.cpp:336-342 | Keep | Cheap relative to the drain |
| Dense pre-bind restart | On (patch: :2846) | rasterizer.cpp:2801-2805 | Keep | Rare; restarts only on migration |
| `WaitTimer` clock reads | On (patch sites: patch_gow3_gpu.py:6837-6851) | gow3_toggles.h:135; vk_scheduler.cpp:415-576 | No | Gate on `Gow3Stats::enabled` |
| Per-page and per-draw counters | On | region_manager.h:245; vk_rasterizer.cpp:1224 | No | Gate |
| UMA alias | Off (patch :8296); `run.sh` does not set `GOW3_UMA_ALIAS` | buffer_cache.cpp:1246-1248 (`UmaAliasRequested` and `UmaAliasImport`) | Would remove the memcpy in section 5 | Test on a build where `UmaAliasImport()` is true |
| Async fences | Off (liverpool.cpp:349) | liverpool.cpp:349-363 | n/a | None |

## 5. memcpy and copy volume per flip

Nothing here is measured. The counters that give the numbers are `Gow3Stats::buffer_upload_bytes` (`GOW3_FRAME_STATS`), `GOW3_BUFFER_STATS` (stream and arena bytes per 256 MiB region), `UnchartedScopyTrace::download_bytes` (`UNCHARTED_TRACE_SCOPY`), and `g_gow3_ring_bytes` (`GOW3_SPEC_STATS`).

- **Arena upload, direct path.** `CopySparseMemory` from guest into the arena's host-visible staging for each CPU-dirty range, per bind (buffer_cache.cpp:1471-1508). Volume is the dirty ranges, including window amplification from section 2. One copy.
- **Arena upload, staged path.** Copy into `UploadCopies` staging, then GPU `CopyBuffer` (buffer_cache.cpp:1521-1528, `UploadCopies` at :1536). Two copies. The UMA path skips the upload (buffer_cache.cpp:1521) and the migration copy (:1339).
- **Readbacks.** `DownloadMemory` copies GPU to a HostCached staging buffer, then copies to guest (write-back, buffer_cache.cpp:~735-765). Two copies per byte. `ReadMemory` widens each request to a 512 KiB window (buffer_cache.cpp:313-318), so a small read can download 512 KiB.
- **Stream copies.** Read-only binds of 16 KiB or less are copied into the stream buffer per bind (buffer_cache.cpp:881-905). Only the constant ring dedups (rasterizer.cpp:745-800, `GOW3_RING_DEDUP` on).
- **Fault-window amplification.** Up to 256 KiB uploaded per fault (section 2).
- **Motion index copy.** Up to 64 MB per indexed motion draw (rasterizer.cpp:1542). This is the largest single per-draw copy and is fully avoidable on cache hits.
- **Scalar-copy HLE.** Two copies of `count * 4` bytes, small.

Avoidable on unified memory: upload and readback staging (two copies each), which is roughly half of arena traffic if the alias works. Whether `instance.UmaAliasImport()` holds on this driver was not verified.

## 6. Ranked optimisations (at most 10)

| Rank | Change | Expected saving | Risk |
|---|---|---|---|
| 1 | O(1) dense-arena hint and ordered map (section 1) | Est. 6-7 ms/flip | Low |
| 2 | Move motion index copy into the miss path (item 2) | Unmeasured; up to one index-buffer copy per indexed motion draw | None (behavior unchanged) |
| 3 | Add counters first: guest-thread signals, fault-time `on_flush` count and wait, SendCommand wait from the fault path, arena binds per flip, index-copy bytes | 0 ms; required before 4 and 5 | None |
| 4 | Fault-time download waits on the tick that wrote the range, not `Finish()` (section 2c, C) | Part of the ~6 ms/frame handler; split unknown | Medium |
| 5 | Fault window 256 KiB to 64 or 16 KiB, decided by counters (section 2c, B) | Net unknown: fewer signals, more upload | Performance only |
| 6 | Pipeline-key memo: skip `GetParams`, `RefreshFlatBuf`, and the second `RefreshGraphicsStages` when `gfx_reg_checksum` is unchanged (items 4-6) | Unmeasured | Low-medium |
| 7 | Evaluate `UNCHARTED_SYNC_COALESCE=1` for the EOP readback path (targets the 31%) | Unmeasured; may remove most of the EOP wait | Medium (ordering of readbacks and labels) |
| 8 | Texture bind memo: `FindImage` memo and sampler compare-before-hash (items 8-9) | Unmeasured | Medium |
| 9 | Remove per-draw publish walks and ungated stats (items 7, 15) | Small; tens of µs per frame | None |
| 10 | Draw-pipe drain audit using `drains_by_reason`, and spin tuning (item 13) | Unknown; part of the 12% is idle spin | Low-medium |

Not in the top 10: enabling the UMA alias to remove the copies in section 5. It may save the most copy volume, but its support on this driver is unverified and it changes memory ownership, so it needs its own test.

## Limits

- Nothing was built or run, so every saving above is an estimate unless it cites the profile.
- The `AddressSpace` implementation is the shim (gow3gpu.cpp:361) over `runtime_memory.c`. No Darwin-specific code was found in the snapshot.
- Correctness of any option was not assessed beyond the risk notes.
