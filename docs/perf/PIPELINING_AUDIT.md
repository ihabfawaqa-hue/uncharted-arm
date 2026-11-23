# U2 GPU pipelining audit (read-only)

Date: 2026-11-23. Scope: guest command packets to Vulkan submit to present, in the GPU library (`out/u1-translation/gow3gpu-source/gpu/shadps4/video_core`, below "VC") and the VideoOut/GNM runtime (`out/u2-translation/runtime`). No game run, no build, no source edits, shared lock not touched.

Labels: **[C]** confirmed by code at file:line. **[M]** measured figure supplied in the brief (not re-measured here). **[H]** hypothesis, needs a run to confirm. Defaults are the code defaults; `scripts/arm64/run.sh` sets only the UNCHARTED_GAME_* and LOW_LATENCY variables (run.sh:87-89), so the GOW3 defaults below apply.

Path note: the adapter `gow3gpu_runtime_adapter.c` is not under `u1-translation/gow3gpu-source/gpu`. Copies are in `out/u2-clean/runtime/core/` and `out/u3-*/runtime/core/`.

## 1. How a frame flows

**Threads** [C]
- Guest CPU threads: `sceGnmSubmit*`, `sceGnmSubmitDone`, `sceVideoOutSubmitFlip` (`ps4_gnmdriver.c:1081, 1148`; `gnmdriver.cpp:2323, 2366, 2383`).
- `shadPS4:GpuCommandProcessor`: `Liverpool::Process` (`liverpool.cpp:138-230`). Decodes PM4, runs queued commands (`:119-136`), flushes at submit-done (`:204-205`), retires work (`:217-228`).
- `gow3:DrawRec` (stage B): `DrawPipe::Run` (`vk_draw_pipe.h:179-229`) records draws and runs EOP, WriteData and DMA in order (`liverpool.cpp:1347-1381`, `RunInOrder`).
- `gow3:VkRecorder`: replays recorded chunks into the command buffer (`vk_scheduler.cpp:487-536`).
- Copy threads (`Gow3Copy`): guest-memory copies (`gow3_copy.h`).
- `gow3:Present` / PresentThread: vblank loop (`driver.cpp:787-917`) and swap work (`driver.cpp:103-124`).
- U2 VideoOut wrapper vblank thread, 60 Hz (`ps4_videoout.c:110-160`).

**Queues** [C] Every submit goes to one `VkQueue` (`vk_scheduler.cpp:824, 849`). There are three schedulers (draw, present, flip; `vk_presenter.h:125-128`) with separate timelines. The draw scheduler is also the rasterizer's (`vk_presenter.cpp:137-139`). Presentation uses the present queue (`vk_swapchain.cpp:142`).

**Sequence per guest frame** [C]
1. Guest submits a DCB: `SubmitGfx` queues a task and increments `num_submits` (`liverpool.cpp:2022-2049`).
2. The GPU thread runs PM4. A direct draw is written as a packet into the 16 MB ring (`vk_rasterizer.cpp:864-989`, `vk_draw_pipe.h:149`). Stage B records it into the draw scheduler's open command buffer.
3. EOP packets run on stage B (`liverpool.cpp:333-365`). The label is written there (section 3).
4. `sceGnmSubmitDone` sets `submit_done` (`gnmdriver.cpp:2379-2392`, `liverpool.h:103-109`). The GPU thread then runs `OnSubmit` (drain, texture downloads, GC: `vk_rasterizer.cpp:2543-2552`), `Flush` (drain plus one `vkQueueSubmit`: `:2530-2536`, `liverpool.cpp:204-205`), a drain with `WaitDeferredSignals` (`:217-219`), and `work_retired`, which clears the guest's submission lock on the GpuIdle IRQ (`:223-228`).
5. `sceVideoOutSubmitFlip` goes to `driver.SubmitFlip` (`driver.cpp:722-746`), then `SendCommand` to the GPU thread (`:740`), which runs `SubmitFlipInternal` and `presenter.PrepareFrame` (`presenter.cpp:399-587`). PrepareFrame copies into the present frame, flushes (`:567`), and waits for frame N-1's `ready_tick` (`:579-584`).
6. The present path (`presenter.cpp:720-900`) acquires an image (`:744`), flushes the present scheduler (`:877`), and calls `swapchain.Present()` under `Scheduler::submit_mutex` (`:892-893`).

**Frames in flight** [C]
- GPU: after PrepareFrame(N) returns, frame N-1 is complete (`presenter.cpp:584`). One frame of GPU work is outstanding. `GOW3_FRAMES_AHEAD` defaults to 1 (`gow3_settings.h:74`).
- Guest: at most one submission ahead of command retirement (`gnmdriver.cpp:2383-2385` sets `submission_lock`; `liverpool.cpp:223-228` clears it).
- Presentation: `image_count = minImageCount + 1` (`vk_swapchain.cpp:263-266`), FIFO because `vsync` defaults to true (`gow3_settings.h:63`, `vk_swapchain.cpp:229`).

**vkQueueSubmit per flip** [C, estimated from call sites]: `S = 3 + F + W`.
- 1 at submit-done (`liverpool.cpp:205`).
- 1 in PrepareFrame (`presenter.cpp:567`).
- 1 in Present (`presenter.cpp:877`).
- F `Finish()` calls, each a submit plus a full wait (`scheduler.cpp:548-558`).
- W waits on a tick that is not yet submitted; the wait submits first (`scheduler.cpp:571-575`).

With the brief's counts (texture 1, DownloadMemory about 6, scalar copy 0.22, two per dense migration) F is about 7-8, so about 10-11 submits per flip [M]. Every submit runs `EndRendering` (`scheduler.cpp:759`), `SyncRecording` (`:766`), `WaitHostCopies` (`:770`), a counter query (`:875`) and a command-buffer begin (`:878`), all under the process-wide `submit_mutex` (`:696`). Submit sizes are not measurable without instrumentation. Each submit contains everything recorded since the previous one, so sizes shrink as F grows.

Direct submit cost is small: 157 us idle round trip, 67-76 us pipelined per submit [M] (`docs/UMA_ZERO_COPY_DESIGN.md:13`). Ten submits is about 0.7-1.6 ms per frame. The larger cost is structural: the GPU sits idle while the CPU is blocked in `Finish` and while it records the next segment.

## 2. Every GPU wait

**Full drains** (submit, then wait for all work recorded so far)

| # | Site | Triggered by | Expected per flip | Could become |
|---|---|---|---|---|
| F1 | `buffer_cache.cpp:771` in `DownloadMemory` (non-UMA) | `ReadMemory` (`:303-327`, 512 KB window), reached from `InvalidateMemory` on guest writes to GPU-modified memory (`:247-255`), guest read faults (`vk_rasterizer.cpp:4553`, `page_manager.cpp:100`), scalar-copy HLE (`vk_shader_hle.cpp:317-319`, default on), and `ReadBackSmallWrittenBuffers` (`vk_rasterizer.cpp:4587-4607`) | about 6 [M] | Tick wait on the last writer. The UMA branch already does this (`buffer_cache.cpp:677-705`) but needs `GOW3_UMA_ALIAS=1`, default off (`vk_instance.cpp:427`). Otherwise an async landing (`buffer_cache.cpp:452-464, 461`, `UNCHARTED_ASYNC_SMALL_READBACK`, default off). |
| F2 | `texture_cache.cpp:395` in `ProcessDownloadImages` (sync path) | `RunEventWriteEop` on each EOP with pending images (`liverpool.cpp:336`); `OnSubmit` (`vk_rasterizer.cpp:2543-2552`, `:4608-4610`) | about 1 [M] | Deferred readbacks, `GOW3_DEFERRED_READBACK=1`, default off (`texture_cache.h:462`). |
| F3 | `buffer_cache.cpp:1326` and `:1361` (dense migration) | `GetDenseArena` migration, two per event | per migration [M] | `:1361` (retiring old handles) can become `DeferOperation` keyed to the copy tick. `:1326` can become a tick wait on the copy. |
| F4 | `texture_cache.cpp:480` (sync `DownloadImageMemory`) | GC eviction of a GPU-modified image (`:1839`, via `RunGarbageCollector` in `OnSubmit`) | [H] only under VRAM pressure | Keep. The code notes the write-back must happen while pages are protected. |
| F5 | `liverpool.cpp:339` (`UnchartedCoalesce::End` then `Rasterizer::Finish`) | Only with `UNCHARTED_SYNC_COALESCE=1`, default off (`uncharted_coalesce.h`) | 0 | A/B: one drain per EOP. |
| F6 | Feature Finishes: `vk_scene_resolution.cpp:37,130`, `vk_object_motion.cpp:84,171`, `vk_temporal_upscaler.cpp:222,224,314,402,1369,1830`, `vk_fsr4.cpp:91` | Only when those passes run. Not checked which are active in U2. | [H] | Check which are active. |

**Tick waits** (already bounded to an older tick)

| # | Site | Triggered by | Expected per flip | Note |
|---|---|---|---|---|
| T1 | `presenter.cpp:579-584` | Frame N-1 `ready_tick`, every flip (frames-ahead = 1) | 1 [C] | `GOW3_FRAMES_AHEAD=2` is a valid value (`gow3_graphics.h:52`); 0 disables. A/B candidate. |
| T2 | `presenter.cpp:921-922` (`GetRenderFrame` `waitForFences(present_done)`) | Reached from PrepareFrame (`:432`) and PrepareBlankFrame (`:593`), so on the GPU thread | 1 | Waits for the previous present of that image slot. Bounded by display pacing [H]. |
| T3 | `texture_cache.cpp:180` (`ResolveReadbacks`) | Pending readback tick, via `ObtainBuffer` (`buffer_cache.cpp:859`) | per bound readback image [H] | Already tick-based. Count with `GOW3_FRAME_STATS`. |
| T4 | `fault_manager.cpp:91-93` | Fault-buffer area tick in `OnSubmit` | 1 when faults occur | Older tick already. |
| T5 | `buffer_cache.cpp:692` (UMA) | Alias only | 0 by default | Keep. |
| T6 | `scheduler.cpp:571-575` | Wait on a tick not yet submitted: extra submit | [H] | Submit only when the tick is actually open. |
| T7 | `vk_swapchain.cpp:111` (acquire, infinite timeout) | On the present thread (`presenter.cpp:744`) | 1 | Display pacing, off the GPU thread. |

**Host-copy and guest-visible waits** (CPU side, but they block the submitting thread)

| # | Site | Triggered by | Expected | Note |
|---|---|---|---|---|
| H1 | `scheduler.cpp:770` (`WaitHostCopies`, in `scheduler.cpp:424-437`) | Every submit | per submit | Waits for every copy, not only those the submission reads. |
| H2 | `liverpool.cpp:483` (`SignalFlip`), `:492-493` (WriteData), `:519-520` (EOS), `:219` (retirement) | Flip, WriteData, EOS | per flip plus per WriteData | Each waits for all deferred signals. |
| H3 | `buffer_cache.cpp:327` and `texture_cache.cpp:190` (`SendCommand<true>`) | Guest read fault on GPU-modified memory | per guest read [H] | The guest thread blocks until the GPU thread drains and downloads, which means F1 and F2 run on the guest's critical path. |
| H4 | `liverpool.cpp:1449-1545` (`WaitRegMem` on the GPU thread) | Unmet memory or register wait | count via `Gow3Stats::regmem_waits` | Drains stage B when unmet (`:1478-1479`). `PendingFenceValue` (`:1465`) hides most waits. |
| G1 | `gnmdriver.cpp:2323, 2366, 2383` (`WaitGpuIdle`) | `submission_lock` until command retirement (`liverpool.cpp:217-228`) | per submit call | Retirement includes the stage-B drain and copy waits, so every guest submit waits for them. |
| G2 | `presenter.cpp:713-714, 892-893` (`swapchain.Present()` under `submit_mutex`) | Every flip | per flip | Every Finish or Flush on another thread waits behind `presentKHR`. Move Present outside the lock, after checking that `presentKHR` cannot block there. |

## 3. EOP labels, guest fences and flip pacing

**Labels are CPU-timed** [C]. `SignalEop` writes the guest label when the CPU reaches the EOP on stage B (`liverpool.cpp:306-329, 333-365`). It does not wait for the GPU. The only waits before a label are for host copies and deferred signals (`:358-362`). So the guest can see an EOP as complete while earlier draws are still queued. GPU lifetime safety therefore rests on the emulator: `DeferOperation` (`scheduler.h:969`) and tick-tagged pools (`vk_resource_pool.cpp`). I did not verify every resource class. This is a correctness risk to check, not a direct source of idle time.

**Guest waits** [C/H]. Guest-side fence polls use `usleep(50/100)` by default. The spin variant `UNCHARTED_WAIT_SPIN` is off by default (`patch_generated_runtime.py`, around lines 3634-3735). Each poll adds up to about 100 us, and sleeping threads lose the frame. Minor.

**Flip pacing** [C unless marked].
- Vblank period: `GetVblankFrequency()` returns 60 unless `GOW3_VBLANK_HZ` is set (`core/emulator_settings.h:36-41`). Frame limit: `GetFrameLimit()` returns 0 when vblank is 60 (`:44-48`), so the intake is vblank-locked.
- Intake: `immediate_flips = frame_limit != 0` (`driver.cpp:825`). With frame_limit 0, the loop takes one request per tick (`:847-870`) and then sleeps to the next tick (`:917`). A frame ready 1 ms after a tick waits 16.7 ms. Flip intervals should cluster at multiples of 16.67 ms. This is the most likely contributor to 22-35 flips/s with the GPU at 46% [H]. Confirm with `UNCHARTED_FLIP_RATE=1` (`ps4_videoout.c` flip path) as a histogram.
- Two clocks: in gow3 mode the U2 wrapper's vblank thread still runs (`ps4_videoout.c:110-160`) and its `sceVideoOutWaitVblank` (`:986-1005`) is driven by it. The driver's vblank count (`driver.cpp:885`) is a separate thread. Their phases are independent, adding up to one tick of jitter [H]. Confirm which `WaitVblank` the guest binds.
- No 33 ms or 16.6 ms cap was found in the runtime or the patch scripts. The only cap is the vblank period. `gow3_graphics.h:77-82` refers to an engine timestep clamp whose source document is not in this repo.

## 4. Metal / KosmicKrisp specifics

- **Pass ends** [C]: every copy, fill, inline write, image copy, download, upload and blit ends the open render pass (`vk_runtime.cpp:119, 215, 230, 282, 315, 341, 447, 492`; `scheduler.cpp:196-219`). Each end is a Metal encoder end. The next draw re-begins with a load.
- **Stores** [C]: all attachments use `storeOp = eStore` (`scheduler.cpp:105, 115, 124`) and `loadOp = eLoad` unless cleared. Transient targets are never `DontCare`, so they are stored. On a tile-based GPU this costs bandwidth and time per pass [H].
- **Barriers** [C]: `FlushBarriers` runs at every submit (`vk_rasterizer.cpp:86-89`) and before copies that touch accessed buffers (`vk_runtime.cpp:176-185`). The image-access hook joins the bind helper before image changes (`vk_runtime.h:108-112`, `vk_rasterizer.cpp:85`).
- **Per-draw descriptors** [C]: each draw records push constants and a descriptor bind. The heap path calls `updateDescriptorSets` on the device per draw (`vk_pipeline_common.cpp:30-84`). The cost on KosmicKrisp is unmeasured [H].
- **Semaphores** [M]: the timeline is backed by IOSurfaceSharedEvent. Each `Semaphore::Wait` is a round trip (`vk_semaphore.cpp:67-130`), and `Refresh` is a counter query (`:48-62`).
- **Draw-prep workers** [C]: `DefaultWorkerCount()` returns 0 on Apple (`vk_draw_prep.cpp:50-62`), so no scanner and no workers start. All PM4-to-pipeline work stays on the GPU thread. The comment records 0 as the best measured setting on an earlier build. Re-measure.

## 5. Ten likely causes of GPU idle (46% busy), ranked

| Rank | Cause | Evidence | Confirm (existing switch, no run needed to plan) | Fix |
|---|---|---|---|---|
| 1 | Full Finish on every guest-visible download (F1) | `buffer_cache.cpp:771`; [M] DownloadMemory about 6 per flip; 55% of DrawRec in Finish | `GOW3_SUBMIT_TRACE=1` attributes each submit by stack (`scheduler.cpp:651-692`). `GOW3_FRAME_STATS` gives drain sites. | Validate `GOW3_UMA_ALIAS=1` (tick-wait branch, `buffer_cache.cpp:677-705`). Meanwhile async landing. |
| 2 | Per-EOP small-readback Finish, one per buffer of 64 bytes or less | `vk_rasterizer.cpp:4561-4607`, default on. Each download is one Finish. | `GOW3_SUBMIT_TRACE` stacks through `ReadBackSmallWrittenBuffers`. A/B `UNCHARTED_ASYNC_SMALL_READBACK=1`. | Land at the existing label gate (`QueueGatedLabel`, `liverpool.cpp:341-343`). |
| 3 | Texture download Finish at every EOP and OnSubmit (F2) | `texture_cache.cpp:395`, `liverpool.cpp:336`, `vk_rasterizer.cpp:2543-2552` | `UNCHARTED_TRACE_TEXDL=1`. A/B `GOW3_DEFERRED_READBACK=1`. | Deferred readbacks. |
| 4 | Finish on stage B stalls DrawRec; stage A then blocks at drains and the 16 MB ring fills | `vk_draw_pipe.h:106-125, 155-165`; drain sites `liverpool.cpp:132, 959, 1478`, `vk_rasterizer.cpp:2544` | Drains by reason (`vk_draw_pipe.h:102-103`) under `GOW3_FRAME_STATS`. | Remove F1-F3 from stage B. |
| 5 | Pipeline depth of one frame, plus the retirement lock | `presenter.cpp:579-584`; `gnmdriver.cpp:2383`; `liverpool.cpp:217-228` | A/B `GOW3_FRAMES_AHEAD=2` (`gow3_graphics.h:52`). | Set 2. Consider partial submits at submit-done. |
| 6 | Flip intake quantized to vblank (`frame_limit` 0) | `driver.cpp:825, 847-870`; `emulator_settings.h:36-48` | Histogram from `UNCHARTED_FLIP_RATE=1`. A/B `GOW3_VBLANK_HZ=0` (480 Hz intake, immediate flips, cap at refresh or 120). | Set 0, after checking the timing comment: frame timing changes. |
| 7 | Two unsynchronized 60 Hz clocks in gow3 mode | `ps4_videoout.c:110-160`; `driver.cpp:787-917` | `PS4_VBLANK_LOG=1` (`ps4_videoout.c:119`) against flip time. | Drive guest vblank from the driver tick. |
| 8 | Submit fixed costs and `submit_mutex` held across `presentKHR` | `scheduler.cpp:696`; `presenter.cpp:713-714, 892-893`; about 10 submits per flip | `GOW3_SUBMIT_TRACE` count; `submit_lock_ns` in the benchmark CSV (`driver.cpp:370-393`). | Fewer submits (items 1-3). Move Present outside the lock. |
| 9 | Pass churn and full attachment stores on Metal | `vk_runtime.cpp` list (section 4); `scheduler.cpp:105-124` | `GOW3_PERF_DIAG` pass census (`ReportPassEnds`, `vk_scheduler.h:759-761`). `GOW3_METAL_PASS_LABELS=1` with Metal System Trace (`vk_scheduler.h:743-748`). | Move copies out of passes. Use `DontCare` where the attachment is not read later. |
| 10 | Stage-B CPU work: prep workers off on Apple, per-draw descriptor calls | `vk_draw_prep.cpp:50-62`; `vk_pipeline_common.cpp:30-84` | Spec and Ring stats per frame (`driver.cpp:600-625`). DrawRec versus GPU-thread CPU time. | A/B `GOW3_PREP_WORKERS=2` to 4. Cache descriptor sets. |

Items 1-4 are the likely sources of the measured DrawRec blocking (63%, 55% in Finish) [M, H on attribution]. Items 5-7 are the likely reasons GPU time is left idle between frames [H]. Items 8-10 are second order.

Also worth noting, not ranked: `SendCommand<true>` from guest read faults (H3), `WaitHostCopies` on every submit (H1), and `WaitRegMem` drains (H4).

## 6. Next steps (not run)

- Attribute the roughly 10 submits per flip by caller: run once with `GOW3_SUBMIT_TRACE=1` and `GOW3_FRAME_STATS=1`.
- A/B one toggle at a time: `UNCHARTED_ASYNC_SMALL_READBACK=1`, `GOW3_DEFERRED_READBACK=1`, `GOW3_FRAMES_AHEAD=2`, `GOW3_VBLANK_HZ=0`, `GOW3_UMA_ALIAS=1` (after the probe checks in `docs/UMA_ZERO_COPY_DESIGN.md`). Removing the small-readback path causes brightness flicker and untextured weapons (`vk_rasterizer.cpp:4559-4560`), so keep it as a measurement, not a fix.
- Doc drift: `docs/UMA_ZERO_COPY_DESIGN.md` cites an older layout (for example DownloadMemory at `buffer_cache.cpp:303-370`; it is now at `:629-775`).
