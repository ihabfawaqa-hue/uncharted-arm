# GPU-side scalar copy design (U2 shaders 0x2d215c3b and 0x6a6422a9)

Status: read-only design, 2026-11-23. Nothing was built, run, or edited outside this file. The shared lock was not touched.

Path convention: `S/` = `out/u1-translation/gow3gpu-source/gpu/shadps4/` (the staged tree that runs). `G/` = `out/u1-translation/gow3gpu-source/gpu/` (shim). Repo-root `gpu/` is cited as `repo gpu/`.
Tags: **[V]** verified by reading code, **[H]** hypothesis, not verified.

## 0. Findings that change the premise

1. **Default guest reads do not fault on GPU-dirty pages [V].** Default readbacks mode is `Relaxed` (`G/shim/core/emulator_settings.h:30`). Read protection of GPU-dirty pages (`readable = ~gpu`) is only applied in `Precise` (`S/video_core/buffer_cache/region_manager.h:101-107`, `206-218`). So the page-fault path (`S/video_core/page_manager.cpp:95-100`, which calls `Rasterizer::ReadMemory`) is not a sync point in the default config. Every CPU reader has to check pending state explicitly.
2. **The UMA tick-wait already exists [V].** `DownloadMemory` on an aliased arena skips the copy and `Finish()` and waits only for the tick that last wrote the range (`S/video_core/buffer_cache/buffer_cache.cpp:675-716`, `uma_write_ticks` at `buffer_cache.h:222`, recorded at `buffer_cache.cpp:939-942`). It is gated by `GOW3_UMA_ALIAS=1` (`buffer_cache.cpp:1247`, `vk_instance.cpp:426-428`), which also needs `VK_EXT_external_memory_host`. Default off. Whether KosmicKrisp exposes that extension was **not verified**.
3. **A non-aliased "copy now, land after tick T, no Finish" path exists [V].** `UnchartedLanding` and `DeferGuestCopy` (`buffer_cache.cpp:341-450`, `461-516`) submit with `SubmitForLanding()` (`buffer_cache.cpp:508`) and a worker writes guest memory after `WaitLanding(tick)` (`buffer_cache.cpp:394-399`). It is limited to size <= 64 (`buffer_cache.cpp:462`) and enabled only by `UNCHARTED_ASYNC_SMALL_READBACK`. The scalar copy HLE does not use it.
4. **The trees diverge [V].** Repo `gpu/` has a different bbport variant: a two-argument `DeferGuestCopy` and a deferred 64-dword raycaster copy (`repo gpu/shadps4/video_core/renderer_vulkan/vk_shader_hle.cpp:300-362`). The staged HLE (`vk_shader_hle.cpp:272-374`) has neither. This doc cites the staged tree. Confirm which tree the next build uses before implementing.

### Current path (staged tree)

- `vk_rasterizer.cpp:2262`: `ExecuteShaderHLE` returns true, so the dispatch is skipped. `BindResources` and `NoteSmallWrittenBuffers` (next lines) never run for these shaders, and no buffer is obtained for the destination.
- `vk_shader_hle.cpp:290-296`: count = min(dim_x * group, ud[6], num_records); size = count * 4 **contiguous**; sizes >= 1 MiB return false.
- `vk_shader_hle.cpp:313-321`: GPU-dirty source is downloaded with `ReadMemory`, which goes to `DownloadMemory` and, when not aliased, to `scheduler.Finish()` (`buffer_cache.cpp:771`).
- `vk_shader_hle.cpp:324-327`: `CopySparseMemory(src)` then `TryWriteBacking(dst)` (CPU copy into guest memory).
- `vk_shader_hle.cpp:333`: `InvalidateMemory(dst, true)`, then texture invalidation at `:342`.

## 1. Who reads each destination on the CPU

| # | Reader | Where [V] | Sync today |
|---|---|---|---|
| 1 | SRT walker, flattened user data (constant blocks, 0x2d215c3b) | `S/shader_recompiler/info.h:276-300` (`RefreshFlatBuf`), direct `CopySparseMemory` at `info.h:252`, `299`, `316`; called from `S/video_core/renderer_vulkan/vk_pipeline_cache.cpp:856`, `1443`, `1519` on pipeline lookup | None. Plain guest memcpy. |
| 2 | Guest code reading constant blocks | Not in repo. Guest binary. | None [H: relies on its own ordering] |
| 3 | Mesh raycaster `HandleResults` (guest `fn_0xa93740`, consumes 0x6a6422a9 output) | Guest binary. Documented in `docs/SESSION_HANDOFF_2026-11-20.md:18` and `repo gpu/.../vk_shader_hle.cpp:310-313`. | None [H] |
| 4 | `Rasterizer::ReadMemory` (common entry for fault and explicit reads) | `vk_rasterizer.cpp:4543-4556`. Calls `DrainDrawPipe()` **unconditionally** (`:4549`), then `buffer_cache.ReadMemory`. | Global: `DownloadMemory` drains **all** landings (`buffer_cache.cpp:631-633`) |
| 5 | Guest write fault | `vk_rasterizer.cpp:4535-4541` (`OnWriteFault`) then `ExtendWriteFault` (`buffer_cache.cpp:291-301`) | Write-protected pages only |
| 6 | EOP small readback | `vk_rasterizer.cpp:4587-4605`. Not reached for HLE dispatches (see above). | n/a |
| 7 | Diagnostics (`CopySparseMemory` under trace flags) | `vk_rasterizer.cpp:1766`, `2220-2366` | Trace only, ignore for correctness |
| 8 | Image writebacks that can overlap the destination | `texture_cache.cpp:109`, `338-408`, `482-488` | Own timeline [H: may alias dst] |

Note: `PendingWriteOverlaps` (`vk_rasterizer.cpp:714-736`) already tracks guest-visible pending writes, but keyed to the draw-pipe recording position (`Reached(position)`), not to a GPU tick. It is the pattern to copy, not a substitute.

## 2. Dependency tracking

**Record.** Each GPU-side copy inserts `[dst, dst+size) -> tick` into a `pending_copies` interval map, keeping the **max** tick per overlap. Use `scheduler.CurrentTick()` at record time, the same convention as `uma_write_ticks` (`buffer_cache.cpp:941`). Because `Scheduler::Wait` flushes when `tick >= CurrentTick()` (`vk_scheduler.cpp:569-573`), recording with the current tick is conservative.

**Lock.** `uma_write_ticks` has no lock today. `pending_copies` must be guarded by a mutex, following `scopy_trace_mutex` (`buffer_cache.h:224-225`), because readers run on other threads (`page_manager.cpp:100` passes `is_gpu_thread`, and the walker runs on pipeline worker threads, `vk_pipeline_cache.cpp:1443`).

**Wait.** `WaitCpuRead(addr, size)`: take the max tick over overlapping entries. If `!scheduler.IsFree(tick)` (`vk_scheduler.h:954`), call `scheduler.Wait(tick)`. Erase the overlapping entries. Ranges with no overlap return immediately, so unrelated frames never wait.

**Hooks.**
- **SRT walker:** before each `CopySparseMemory` in `info.h:252`, `299`, `316`, call a function pointer that `Rasterizer` installs. This keeps `shader_recompiler` free of `video_core` dependencies [H design].
- **`Rasterizer::ReadMemory`:** replace the global `DrainLandings()` in `DownloadMemory` (`buffer_cache.cpp:631-633`) with an overlap-only wait. Make `DrainDrawPipe()` (`vk_rasterizer.cpp:4549`) conditional on `PendingWriteOverlaps`.
- **Guest code (no hook in default mode):** two options. (a) Protect pending destination pages for guest reads, reusing the `Precise` mechanism (`region_manager.h:206-218`) scoped to pending pages. The first guest read faults into `page_manager.cpp:100`, which waits for the range and then unprotects. Cost: one fault per page. (b) Rely on the gated-label contract (`buffer_cache.h:126-127`, `ReserveGatedLabel`/`PushGatedLabel`), which publishes bytes before labels. This is correct only if the guest always reads after a label. **Not verified** for constant blocks or raycaster records.
- **HLE helpers:** with a GPU copy, no CPU read of the source is needed. The GPU reads the arena directly.

## 3. Required changes

**BufferCache**
- Destination: `ObtainBuffer(dst, size, is_written=true)` (`buffer_cache.cpp:857`, marking at `:939-942`) already records GPU-dirty ranges. For the non-aliased path, add the pending-landing tick as well.
- Source: `ObtainBuffer(src, false)` should not need a readback. `SynchronizeMemory` (`buffer_cache.cpp:1471-1535`) contains uploads and texture readbacks only, with no `DownloadMemory`/`ReadMemory`/`Finish` (checked by grep) [V]. So a GPU-dirty source is read correctly from its arena.
- `uma_write_ticks`: put under the same mutex as `pending_copies`.
- `DownloadMemory` (`buffer_cache.cpp:629`): replace the `Finish()` at `:771` and the global drain at `:631-633` with overlap waits for scalar-copy ranges. Other callers unchanged.
- **InvalidateRegion write-back hazard [V].** `InvalidateRegion` downloads GPU-dirty pages before a CPU write (`memory_tracker.h:85-108`, `buffer_cache.cpp:247-256`). The default HLE path writes the guest copy (`vk_shader_hle.cpp:327`) and **then** calls `InvalidateMemory` (`:333`). Stale GPU bytes still marked dirty in the destination can then be written back over the fresh copy. The fast branch avoids this with `InvalidateGuestRangeExact` (`:331`, `buffer_cache.cpp:1019-1026`, which drops dirty bits without write-back). The GPU design must drop dirty bits exactly **before** queuing the copy.
- Arena migration calls `scheduler.Finish()` at `buffer_cache.cpp:1326`. It is a separate drain source, not per frame, but it affects alias setup.

**Dispatch path** (`vk_rasterizer.cpp:2262`)
- New branch behind `UNCHARTED_SCOPY_GPU=1`: obtain src and dst buffers, record one `CopyBuffer` of `count * 4` bytes (contiguous, as the HLE assumes at `vk_shader_hle.cpp:295`), insert the pending entry, return true.
- Barrier from shader write to transfer read [H]. Use the existing `runtime.FlushBarriers()` pattern (`vk_rasterizer.cpp`, the `needs_barrier` branch after `BindResources`). Confirm with `vk_barrier_tracker`.
- Replacing the shader with a plain copy changes semantics only if the shader is not a plain contiguous copy. The HLE assumes it is. **Not verified against the shader disassembly.** The verify mode in section 5 covers this.

**Guest fault handler**
- `page_manager.cpp:95-100` and `vk_rasterizer.cpp:4535-4541` (`OnWriteFault`): wait for overlapping pending ranges before `InvalidateMemory` and before `ExtendWriteFault` (`buffer_cache.cpp:291-301`). Otherwise the neighbourhood unprotect lets later CPU writes to a pending destination skip the fault.

## 4. Ordering hazards

- **RAW (writer to copy):** the writer is ~6 ticks earlier on the same queue. Queue order is enough only with the barrier in section 3 [H].
- **WAR (CPU write during a pending copy):** handled by the write-fault wait above. Without it, the GPU copy can overwrite a newer guest write.
- **WAW (two copies, same destination):** queue order preserves GPU order. The landing worker is FIFO (`buffer_cache.cpp:409-449`). The pending map must keep the **latest** tick, not the last inserted.
- **Write-back over fresh copy:** see InvalidateRegion above. Exact drop before queuing.
- **Thread safety:** pending map written on the draw thread, read from fault and walker threads. Mutex required.
- **Texture overlap:** `InvalidateMemoryFromGPU` runs at record time (`vk_shader_hle.cpp:342`), but image writebacks (`texture_cache.cpp:338-408`) can later write the same bytes on their own timeline [H]. Add these ranges to the pending check.
- **Flush side effect:** `Scheduler::Wait` on the current tick submits the open command buffer (`vk_scheduler.cpp:569-573`). Acceptable, but count it.

## 5. Staged plan (every stage default off)

- **S0, measure (no code change):** `UNCHARTED_TRACE_SCOPY=1` already prints `wait_us`, `fin`, `dlb` per call (`vk_shader_hle.cpp:117-131`). `GOW3_FRAME_STATS` reports drain sites (`vk_rasterizer.cpp:656-672`). `[uc-uma-dl]` counters (`buffer_cache.cpp:598-607`). Confirm which readers account for the 0.22 flushes per flip.
- **S1, scoped waits (`UNCHARTED_SCOPY_PENDING=1`):** pending map, overlap waits in `ReadMemory`/`DownloadMemory`, walker hook, fault-handler wait. Still the CPU copy. Correctness-only change, measurable on the existing HLE path.
- **S2, GPU copy plus landing (`UNCHARTED_SCOPY_GPU=1`, non-aliased):** GPU `CopyBuffer` into the destination arena, then a download copy into staging submitted with `SubmitForLanding()`, landed by the worker after `WaitLanding(tick)`. No draw-thread `Finish`. This extends `DeferGuestCopy` past 64 bytes.
- **S3, aliased destination (`GOW3_UMA_ALIAS=1`):** the copy writes guest memory directly, no landing. Requires 16 KiB-aligned ranges (`buffer_cache.cpp:1159-1191`) and the extension. Fall back to S2 otherwise.
- **S4, guest-read protection for pending pages:** only if S2/S3 cannot prove label coverage for guest reads.
- **S5, default on:** only after S1-S3 pass the tests below.

## 6. Test plan

- **Byte equality (verify mode, `UNCHARTED_SCOPY_VERIFY=1`):** run the CPU copy and the GPU copy for each call, compare at landing, log mismatches with pgm hash and range. This also tests the contiguity assumption.
- **Stale write-back:** force a delay in the landing worker and check that the destination after the frame equals the last written value. Include the InvalidateRegion path.
- **Race coverage:** `GOW3_READBACKS=Precise` vs `Relaxed`. Count `trace_fault` events and confirm no new reads of unlanded bytes.
- **Frame equality:** frame hashes over N flips, HLE off, S1, S2, S3. Any difference is a regression until explained.
- **Measure:** ms/flip, draw-thread blocked %, scheduler waits by caller (`WaitDiagnostics`), `[scopy]` `wait_us` distribution, `[uc-uma-dl]` blocked ms, guest read/write fault counts, `GOW3_FRAME_STATS` drain sites. The user runs the game; this design does not.

## 7. Estimate (not measured)

- Current cost of the flush-needing calls: about 3.3 ms per flip, as you reported (0.22 calls per flip ending in `Finish`).
- Upper bound if all of it goes: 3.3 ms per flip, about 20% of a 16.7 ms frame.
- Realistic [H]: 1.0 to 2.5 ms per flip. The consumers (walker at pipeline lookup, raycaster reads) still need tick T. Because the writer is ~6 ticks earlier, T is close to the current tick, so consumers wait for writer-to-copy GPU latency instead of the whole queue tail. Savings come from not draining the queue, not from eliminating the dependency.
- Added GPU work: about 0.8 MB of copies per flip (4 x 196,608 B) plus about 25 small copies. Negligible.
- The 63% draw-thread blocked figure includes other drains. Only the HLE-attributed share is in scope here.

## 8. Risks

- **Extension availability:** `VK_EXT_external_memory_host` on KosmicKrisp is unverified. Without it S3 is impossible, and S2 pays download bandwidth.
- **Silent corruption under Relaxed:** a guest read without a label sees stale bytes. This is the worst failure mode and is why S4 exists.
- **Walker hook on worker threads:** `vk_pipeline_cache.cpp:1443` runs under `sigsetjmp` on a worker. Waiting there for a tick whose submission is pending on the draw thread could deadlock [H]. Check `Scheduler::Wait` callers from worker threads first.
- **Semantics drift:** the contiguous copy is an HLE assumption, not checked against the shader.
- **Tree divergence:** repo `gpu/` and the staged tree differ (section 0, item 4). A fix in one does not reach the other.
