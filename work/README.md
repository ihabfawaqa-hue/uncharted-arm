# Metal RFC rev3 work area (branch metal-rfc3)
- ../metal/ : native Metal track (work_record schema, replay harness, shader corpus). Standalone, no game needed.
- work/gow3gpu-source-g0 : COPY of the staged GPU source for G0 tracing. Never edit out/ in the main checkout.
- Game runs and GPU dylib builds must take the shared lock /private/tmp/uncharted-arm-game.lock.
- Design: docs/U2_RENDERER_METAL_DESIGN_REV3.pdf (text in docs/perf/ if extracted).
