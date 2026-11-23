# Research prompt for Sol: find every problem keeping Uncharted 2 (ARM64 port) below 60 fps

Paste everything below the line into Sol with the repository checked out.

---

You are auditing an Apple Silicon port of Uncharted 2: Among Thieves (PS4 build, `big2-ps4_Shipping.elf`) in the repo `uncharted-arm`. The game is statically recompiled from x86-64 to ARM64. The GPU layer is a shadPS4-derived Vulkan renderer running on KosmicKrisp (Vulkan on Metal) on an M2 MacBook Air. Goal: 60 fps in U2 at 2560x1440 output. Only U2 matters. Do not propose work on other titles.

Read first, in this order: `docs/SESSION_HANDOFF_2026-11-20.md`, `docs/SESSION_HANDOFF_2026-11-22_U2_RENDERING.md`, `docs/UMA_ZERO_COPY_DESIGN.md`, `scripts/arm64/patch_gow3_gpu.py` (all GPU patches), `scripts/arm64/patch_generated_runtime.py` (runtime patches). The patched GPU source is in `out/u1-translation/gow3gpu-source/gpu/shadps4/video_core` (buffer_cache, texture_cache, renderer_vulkan, amdgpu/liverpool.cpp). The reference PC port of the same renderer (God of War III, same GPU layer, read-only) is `~/Downloads/gow3-arm64-runtime-int`; compare against it, do not modify it.

## Measured facts (carriage scene, flips 4000-6000, default config)

- About 22-35 flips/s, drifting downward over long test chains (possible thermal or memory pressure on a fanless M2 Air; unverified).
- GPU is only about 46% busy (Metal System Trace). Not pixel-bound: 1080p internal and 1440p internal give the same rate.
- Draw thread (`DrawRec`) is blocked about 63% of the time. 55% of its samples are `Scheduler::Finish`, 47% in `Semaphore::Wait` through IOSurfaceSharedEvent (kernel trap).
- Blocked sites per flip (thread-summed ms): `ProcessDownloadImages` Finish for one 1x1 R32Sfloat render target at guest 0x103a810000, about 13; `DownloadMemory` Finish about 5.6; dense-arena migration Finish about 1-7.
- Scalar-copy HLE (compute shaders 0x2d215c3b and 0x6a6422a9 emulated on the CPU): 28.9 calls per flip; only 0.22 per flip end in a Finish (about 3.3 ms/flip), and each of those has a truly GPU-written source (a pass about 6 ticks earlier).
- Removing every CPU-side readback wait (diagnostic switches, picture corrupts) only reaches about 46 flips/s with GPU about 61% busy.
- Single-wait removal always moves the stall to the next wait (deferred texture readback, stale tiny readback, tick-wait downloads, async small readback, fast scalar copy all measured neutral).
- UMA aliasing of buffer arenas (`GOW3_UMA_ALIAS=1`) works but was slower (about 24 vs 30 flips/s) in the last A/B.
- Guest main thread is idle (frame pacing sleep); guest job workers use 2-3% each; TSO fixups are not hot. Guest write-fault handler (SIGSEGV page tracking) is about 10.7% of one worker's samples. `BufferCache::GetDenseArena` self time is 11-14% of DrawRec. memmove in readbacks about 9%.
- Run-to-run noise is 15-35%.

## What I want from you

A ranked, evidence-backed list of EVERY issue that could be costing frame time or serialising CPU and GPU in this pipeline, including small ones. For each: file and line, mechanism, estimated ms per frame, how to confirm it cheaply (counter, trace, A/B), and the fix with risk. Cover at least:

1. Frame pipelining: how many frames can be in flight, where the draw thread, command processor, recorder and present thread wait on each other, `Scheduler` tick/submit model, EOP label handling (`RunEventWriteEop`), why a full `Finish` is used instead of tick waits, per-submit command-buffer size and count, whether KosmicKrisp submit/wait overhead (IOSurfaceSharedEvent, about 157 us round trip) multiplies by submit count.
2. Why the engine needs GPU results several times per frame (mesh raycaster, constant-block copy shaders, 1x1 render target) and which of those could be consumed one frame late as on real PS4 hardware, or run on the GPU with the result landing lazily.
3. Buffer-cache and memory-tracker overhead (`GetDenseArena`, `UpdateDenseBdaPageTable`, `SynchronizeMemory`, 4 MB regions, write-protect faults and re-protection each frame, `OnWriteFault`, `InvalidateMemory`), uploads and copies that Apple's unified memory makes unnecessary, and why UMA aliasing was slower.
4. Shader and pipeline costs: pipeline cache misses, shader recompile stalls, descriptor set updates per draw, push constants, specialisation, `ExecuteShaderHLE` fallbacks, compute dispatches emulated on the CPU.
5. Vulkan-on-Metal specifics: render pass load/store actions, barriers that become full flushes, image layout transitions, secondary command buffers, argument buffers, MSAA/depth formats, tile memory, anything that defeats Apple's tile-based deferred renderer; features that KosmicKrisp emulates slowly.
6. CPU side: thread priorities and QoS on Apple Silicon (performance vs efficiency cores), spin or sleep granularity in guest synchronisation shims, lock contention, `usleep`/vblank timing, flip-rate pacing, whether the game's own frame limiter (30 fps cap, vsync, 16.6/33.3 ms pacing) or our vblank emulation is holding the rate (check flip pacing logic and `sceVideoOutSubmitFlip`/`sceVideoOutWaitVblank` handling).
7. Measurement hygiene: thermal throttling, memory pressure (swap activity seen during one profile), other processes, sampling overhead. Propose a reliable benchmark protocol (fixed scene, warm-up, interleaved arms, 5+ runs, CPU/GPU frequency and thermal logging).
8. Anything in our own patches (`patch_gow3_gpu.py`, `patch_generated_runtime.py`) that adds per-draw or per-flip cost: tracing hooks left on, sync traces, extra locks, extra copies, conservative fixes ported from the PC port that are not needed in U2.

Finish with a prioritised plan of at most 8 experiments, each with its expected gain, its cheapest confirming measurement, and the order that maximises the chance of reaching 60 fps. State clearly which claims you verified in the code and which are hypotheses. Mark if you believe 60 fps is not reachable on this hardware with this renderer structure, and what the achievable ceiling is.
