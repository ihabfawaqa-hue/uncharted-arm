# G0 item 1: 0x103a810000 (1x1 R32Sfloat) trace, first run

Run: U2, work/g0-build dylib, UNCHARTED_TRACE_1X1=1, run dir /private/tmp/uncharted-arm-g0-1x1 (title 30.5 fps, gameplay 18.7 fps in the scoring windows).
Trace budget is 4000 lines per stage, so it covers only the first 4000 events (early part of the run), not the whole run.

- Writer: always the same draw, vs 0xf585649d / ps 0x784b6f74 (render target write), one per tick.
- Every land is kind=sync_finish (4000/4000): the GPU completion is awaited with a full Finish on the draw thread, no async path is taken by default.
- writer -> land: p50 23.2 ms, p95 25.6 ms, mean 21.6 ms, max 107.9 ms (n=3995). This is the whole wait from recording the pass to the bytes landing, including GPU work queued ahead of it.
- EOP label is published right after the land (about 20-60 us) and also once between download and land.
- cpu_pc: ZERO lines. No guest CPU read of the page ever faulted, because Relaxed readback mode does not read-protect GPU-dirty pages. The consumer PC is still unidentified; this needs either Precise mode on that one page or a hardware watchpoint / sampling of loads from the page.
- Consequence: whether the value can be consumed one frame late is still unproven. Next step: protect only 0x103a810000 for read and log the faulting PC, or diff the page contents per frame to see when the guest first uses the new value.
