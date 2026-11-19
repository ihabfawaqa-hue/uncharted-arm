# Sol reply 2 (verbatim substance, pasted by the user 2026-11-19)

## 1. Certain: 0x43b8ee5e loses a sampled-image descriptor during shader translation. Likely: that loss contributes to the zero HDR output.
1. Certain, highest-ranked defect: a GPU-selected T# (texture descriptor) is resolved as a CPU-selected Vulkan binding. In the pre-patch IR, %1898-%1905 read the eight dwords of a T# at SGPR[0:1] + 0x70d0 + 32*i, i depends on ReadFirstLane. All eight reads have flat slot zero. They feed ImageHandle %1931 then ImageSampleRaw %1937. SharpLocationFromSource converts slot zero to UNKNOWN_LOCATION and ImageResource::GetSharp returns a null image when Fetch fails. The SPIR-V scalar BDA fallback cannot repair a Vulkan image binding. The output ImageWrite comes from a different handle whose eight dwords ARE statically resolved. (resource_patching_pass.cpp:182, shader_recompiler/resource.h:129)
2. Likely: the other 50 unresolved IR reads use base SGPR[0:1] + 224*i with immediate dword offsets 28-75. Offsets are constant, the base is dynamic; increasing flatten depth/table size will not help. A wrong effective address or wrong page-table length can take DefineGetBdaPointer's bounds exit before it marks a fault, so zero fault batches do not prove in-range reads. (spirv_emit_context.cpp:1231)
3. Guess: a subgroup-width mismatch can change i before either memory path runs (ballot + ReadFirstLane; compute pipeline requests subgroup size 64 only if supported, vk_compute_pipeline.cpp:36). Log the effective subgroup size and inspect the selected index first.
Capture correction: in frame_20261119-191240_1.txt the 161-draw consumer of 0x11458f0000 is pass #22 (sample at line 3103); pass #33 has one draw. Every byte of the dumped 0x11458f0000 is zero (writer #10 at line 2044).

## 2. Likely quickest A/B: give the unresolved sample a real T# at ImageResource::GetSharp (opt-in, one verified table entry; full fix later in PatchImageSharp + BindTextures as an array of image descriptors indexed by i). Applied twice to scratch copies, Clang syntax-checked, NOT run in-game. Register after existing SRT and BDA patches in patch_gow3_gpu.py. Verify with separate fresh shader-cache dirs, GOW3_DIRECT_MEMORY_ACCESS=1: once with UNCHARTED_U2_SRT_PROBE_INDEX unset, once set to a valid decimal entry; recapture #10 and the HDR image sampled by #22; require a new sampled texture in 0x43b8ee5e's capture record, then compare HDR pixels.

```python
from pathlib import Path


def _edit_u2_srt(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text:
        return
    if text.count(old) != 1:
        raise SystemExit(f"{path}: expected one U2 dynamic SRT anchor")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def patch_u2_dynamic_srt_probe(root: Path) -> None:
    gpu = root / "shadps4"
    resource = gpu / "shader_recompiler/resource.h"
    _edit_u2_srt(resource, "#pragma once\n", "#pragma once\n\n#include <cstdlib>\n")
    _edit_u2_srt(resource, "struct ImageResource {\n", r'''// Debug substitution for the single dynamic T# in U2 CS 0x43b8ee5e.
inline long U2DynamicTsharpProbeIndex() {
    static const long index = [] {
        const char* value = std::getenv("UNCHARTED_U2_SRT_PROBE_INDEX");
        if (!value || !*value) {
            return -1L;
        }
        char* end{};
        const long n = std::strtol(value, &end, 10);
        return end != value && !*end && n >= 0 && n <= 65535 ? n : -1L;
    }();
    return index;
}

struct ImageResource {
''')
    _edit_u2_srt(resource, """        if (!Fetch(info.FlatUserData().data(), &image)) {
            return AmdGpu::Image::Null(is_depth);
        }
""", """        if (!Fetch(info.FlatUserData().data(), &image)) {
            if (info.pgm_hash != 0x43b8ee5e || is_written || is_r128) {
                return AmdGpu::Image::Null(is_depth);
            }
            const long index = U2DynamicTsharpProbeIndex();
            if (index < 0) {
                return AmdGpu::Image::Null(is_depth);
            }
            static_assert(sizeof(AmdGpu::Image) == 32);
            image = info.template ReadUdReg<AmdGpu::Image>(
                0, (0x70d0u + static_cast<u32>(index) * 32u) / sizeof(u32));
            if (!image.Address() || !image.Valid()) {
                return AmdGpu::Image::Null(is_depth);
            }
        }
""")
    cache = gpu / "video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    _edit_u2_srt(cache, """    return base + memory_version + bda_version + srt_version +
           (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""", """    const long u2_tsharp_index = Shader::U2DynamicTsharpProbeIndex();
    const u32 u2_tsharp_version = u2_tsharp_index < 0
                                      ? 0u
                                      : 100000u + 10000u * static_cast<u32>(u2_tsharp_index);
    return base + memory_version + bda_version + srt_version + u2_tsharp_version +
           (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""")
```

## 3. Diagnostic: CPU logs the dispatch's SGPR root and candidate bytes (actual per-subgroup index exists only on GPU). With the trace off it does no reads/formatting. Launch with UNCHARTED_TRACE_U2_DYNAMIC_SRT=1 UNCHARTED_DUMP_SRT_IR=1 GOW3_CAPTURE_FLIP_BOUNDARY=1, trigger on the train shot, grep `\[u2-srt\]|Sharp source was not flatenned|43b8ee5e`. Join each unresolved IR read to one of the two logged address families. ok=1 proves the CPU can read that address at dispatch; not that the GPU selected that index. GPU-side follow-up if needed: one debug-buffer record from a selected workgroup with i, computed address, page, page_count, loaded value.

```python
def patch_u2_dynamic_srt_trace(root: Path) -> None:
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    old = """    const auto& cs = pipeline->GetStage(Shader::SwStage::Compute);
    // gow3: GOW3_DIAGNOSTIC_PASS_SUBMIT:"""
    _edit_u2_srt(path, old, r'''    const auto& cs = pipeline->GetStage(Shader::SwStage::Compute);
    if (cs.pgm_hash == 0x43b8ee5e) {
        static const bool trace = [] {
            const char* value = std::getenv("UNCHARTED_TRACE_U2_DYNAMIC_SRT");
            return value && value[0] == '1' && value[1] == '\0';
        }();
        static bool logged = false;
        if (trace && !logged && FrameCapture::Active()) {
            logged = true;
            const auto& ud = cs_program.user_data;
            const u64 root = (u64(ud[0]) | (u64(ud[1]) << 32)) & 0xffffffffffffull;
            const long probe = Shader::U2DynamicTsharpProbeIndex();
            const u64 index = probe < 0 ? 0 : static_cast<u64>(probe);
            const auto dump = [&](const char* kind, u64 addr) {
                std::array<u32, 8> data{};
                const bool ok = memory->CopySparseMemory(
                    addr, reinterpret_cast<u8*>(data.data()), sizeof(data));
                std::fprintf(stderr,
                             "[u2-srt] %s sgpr0:1 root=%#llx probe_i=%llu addr=%#llx ok=%d",
                             kind, static_cast<unsigned long long>(root),
                             static_cast<unsigned long long>(index),
                             static_cast<unsigned long long>(addr), ok);
                for (const u32 word : data) {
                    std::fprintf(stderr, " %08x", word);
                }
                std::fputc('\n', stderr);
            };
            dump("constant-root", root);
            dump("subgroup-i*224 scalar-base", root + 224 * index);
            dump("subgroup-i*224 scalar-offset-28dw", root + 224 * index + 28 * 4);
            dump("subgroup-i*32+0x70d0 sampled-T#", root + 0x70d0 + 32 * index);
        }
    }
    // gow3: GOW3_DIAGNOSTIC_PASS_SUBMIT:''')
```

## 4. Guess (title flicker): a VideoOut slot is handed off/released before the correct generation of its final writer is complete. First code: VideoOutDriver::SubmitFlipInternal (resolves guest index to buffer.address_left, calls PrepareFrame), VideoOutDriver::Flip (queued request + previous-slot release), Presenter::Present (waits on frame ready semaphore and tick) (core/libraries/videoout/driver.cpp:730, vk_presenter.cpp:859). Existing U2 luma samples already show a brightness jump in the guest display buffer, so a host-window race alone cannot explain it. No evidence the U3 loading spinner shares the cause.
Decisive logging: correlate 16 consecutive flips by flip_arg and a monotonically increasing slot generation. Log requested index, guest address, previous index, label value and reset site, last writer tick, prepare-copy tick, frame-ready tick, swapchain image index. Take a small pixel checksum of the guest image after its last writer and of the prepared frame after the ready tick. Black guest checksum tied to one slot => upstream rendering/handoff; good guest checksum then black prepared frame => copy/layout/ready wait. If GOW3_IMMEDIATE_BUFFER_RELEASE is enabled, rerun with it off as the single switch.
