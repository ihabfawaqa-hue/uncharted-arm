#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""G0 item 1: correlated trace for guest 0x103a810000 (1x1 R32Sfloat, 512 tiled bytes).

Adds an env-gated diagnostic (UNCHARTED_TRACE_1X1=1, default off; one static bool check per hook
when off) to the staged GoW3 GPU source copy. Every line starts with "[uc-1x1]" and carries
CLOCK_MONOTONIC nanoseconds, so all stages share one clock:

  writer     first GPU write of each submission tick (render target or storage bind): the tick
             and the vs/ps shader hashes of the draw or dispatch being recorded (0 = unknown)
  download   the GPU copy of the image is recorded into the submission with this tick
  land       the bytes are published to guest RAM; kind= names how the GPU was known complete
             (sync_finish, coalesce_end, tiny_land, deferred_retire, mem_sync, mem_async)
  cpu_pc     CPU read faults on the 16 KiB page (phase 0 entry, 1 exit, host PC); the first entry
             after a land carries first_after_land=1
  eop_label  guest EOP label publication (address, value, size), printed only when a 1x1 event
             happened since the previous label

Idempotent: a file that already includes uncharted_trace_1x1.h is skipped. Every anchor must occur
exactly once; the script refuses (and writes nothing) otherwise. Usage:

  python3 scripts/arm64/g0_trace_1x1.py [--root <copy dir>]

Default root: work/gow3gpu-source-g0 next to this script's repository.
"""
import argparse
import sys
from pathlib import Path

HEADER_REL = "gpu/shadps4/video_core/uncharted_trace_1x1.h"
INCLUDE = '#include "video_core/uncharted_trace_1x1.h"\n'

HEADER_TEXT = r'''// SPDX-License-Identifier: GPL-2.0-or-later
// uncharted-arm G0 diagnostic, opt-in with UNCHARTED_TRACE_1X1=1 (default off). Every hook is one
// function-local static bool check when off. Guest address 0x103a810000 (1x1 R32Sfloat, 512 tiled
// bytes). All lines start with "[uc-1x1]" and carry CLOCK_MONOTONIC nanoseconds (ns=).
#pragma once
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>

namespace UnchartedTrace1x1 {

inline constexpr uint64_t kWatchAddr = 0x103a810000ull;

inline bool On() {
    static const bool on = [] {
        const char* env = std::getenv("UNCHARTED_TRACE_1X1");
        return env && env[0] == '1';
    }();
    return on;
}

inline uint64_t NowNs() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<uint64_t>(ts.tv_sec) * 1000000000ull + static_cast<uint64_t>(ts.tv_nsec);
}

// Line budget per stage: 0 writer, 1 download, 2 land, 3 cpu_pc, 4 eop_label.
inline bool Budget(int slot) {
    static std::atomic<uint32_t> used[5]{};
    return used[slot].fetch_add(1, std::memory_order_relaxed) < 4000;
}

struct Shaders {
    uint64_t vs;
    uint64_t ps;
};
// Shaders of the draw or dispatch being recorded on this thread (set before any bind).
inline thread_local Shaders cur_shaders{0, 0};

inline std::atomic<uint64_t> last_writer_tick{0};
inline std::atomic<uint64_t> last_writer_vs{0};
inline std::atomic<uint64_t> last_writer_ps{0};
inline std::atomic<uint64_t> last_download_tick{0};
inline std::atomic<bool> armed_after_land{false};
inline std::atomic<uint64_t> events{0}; // 1x1 events, used to print EOP labels selectively

inline void SetShaders(uint64_t vs, uint64_t ps) {
    if (!On()) {
        return;
    }
    cur_shaders = Shaders{vs, ps};
}

// A GPU write to the image (kind = "rt" or "storage"). Logged once per submission tick.
inline void NoteWriter(uint64_t addr, uint64_t tick, const char* kind) {
    if (!On() || addr != kWatchAddr) {
        return;
    }
    const uint64_t prev = last_writer_tick.exchange(tick, std::memory_order_relaxed);
    last_writer_vs.store(cur_shaders.vs, std::memory_order_relaxed);
    last_writer_ps.store(cur_shaders.ps, std::memory_order_relaxed);
    if (prev == tick) {
        return;
    }
    events.fetch_add(1, std::memory_order_relaxed);
    if (!Budget(0)) {
        return;
    }
    std::fprintf(stderr,
                 "[uc-1x1] ns=%llu stage=writer kind=%s tick=%llu vs=%#llx ps=%#llx\n",
                 static_cast<unsigned long long>(NowNs()), kind,
                 static_cast<unsigned long long>(tick),
                 static_cast<unsigned long long>(cur_shaders.vs),
                 static_cast<unsigned long long>(cur_shaders.ps));
    std::fflush(stderr);
}

// The GPU copy of the image is recorded into the submission that signals `tick`.
inline void NoteDownload(uint64_t addr, uint64_t size, uint64_t tick, const char* kind) {
    if (!On() || addr != kWatchAddr) {
        return;
    }
    last_download_tick.store(tick, std::memory_order_relaxed);
    events.fetch_add(1, std::memory_order_relaxed);
    if (!Budget(1)) {
        return;
    }
    std::fprintf(stderr,
                 "[uc-1x1] ns=%llu stage=download kind=%s tick=%llu size=%llu "
                 "writer_tick=%llu writer_vs=%#llx writer_ps=%#llx\n",
                 static_cast<unsigned long long>(NowNs()), kind,
                 static_cast<unsigned long long>(tick), static_cast<unsigned long long>(size),
                 static_cast<unsigned long long>(last_writer_tick.load(std::memory_order_relaxed)),
                 static_cast<unsigned long long>(last_writer_vs.load(std::memory_order_relaxed)),
                 static_cast<unsigned long long>(last_writer_ps.load(std::memory_order_relaxed)));
    std::fflush(stderr);
}

// The bytes of the image are published to guest RAM. The GPU is known complete here by the
// mechanism named in kind; the tick is the last download tick of this address.
inline void NoteLand(uint64_t addr, uint64_t size, const char* kind) {
    if (!On() || addr != kWatchAddr) {
        return;
    }
    armed_after_land.store(true, std::memory_order_relaxed);
    events.fetch_add(1, std::memory_order_relaxed);
    if (!Budget(2)) {
        return;
    }
    std::fprintf(stderr, "[uc-1x1] ns=%llu stage=land kind=%s tick=%llu size=%llu\n",
                 static_cast<unsigned long long>(NowNs()), kind,
                 static_cast<unsigned long long>(last_download_tick.load(std::memory_order_relaxed)),
                 static_cast<unsigned long long>(size));
    std::fflush(stderr);
}

// Read fault on the page of the watched address; phase 0 at entry, 1 after ReadMemory.
inline void NoteCpuFault(const void* pc, uint64_t addr, unsigned page_bits, bool gpu, int phase,
                         bool handled) {
    if (!On() || (addr >> page_bits) != (kWatchAddr >> page_bits)) {
        return;
    }
    const bool first = phase == 0 && armed_after_land.exchange(false, std::memory_order_relaxed);
    if (!Budget(3)) {
        return;
    }
    std::fprintf(stderr,
                 "[uc-1x1] ns=%llu stage=cpu_pc phase=%d pc=%p addr=%#llx gpu=%d handled=%d "
                 "first_after_land=%d\n",
                 static_cast<unsigned long long>(NowNs()), phase, pc,
                 static_cast<unsigned long long>(addr), gpu ? 1 : 0, handled ? 1 : 0,
                 first ? 1 : 0);
    std::fflush(stderr);
}

// EOP label publication: printed only when a 1x1 event happened since the previous label.
inline void NoteEopLabel(uint64_t addr, uint64_t value, uint32_t bytes) {
    if (!On()) {
        return;
    }
    static std::atomic<uint64_t> logged_at{0};
    const uint64_t now_events = events.load(std::memory_order_relaxed);
    if (logged_at.exchange(now_events, std::memory_order_relaxed) == now_events) {
        return;
    }
    if (!Budget(4)) {
        return;
    }
    std::fprintf(stderr,
                 "[uc-1x1] ns=%llu stage=eop_label addr=%#llx value=%#llx bytes=%u "
                 "last_download_tick=%llu last_writer_tick=%llu\n",
                 static_cast<unsigned long long>(NowNs()), static_cast<unsigned long long>(addr),
                 static_cast<unsigned long long>(value), bytes,
                 static_cast<unsigned long long>(last_download_tick.load(std::memory_order_relaxed)),
                 static_cast<unsigned long long>(last_writer_tick.load(std::memory_order_relaxed)));
    std::fflush(stderr);
}

} // namespace UnchartedTrace1x1
'''


def L(*lines):
    """Joins source lines with newlines (no trailing newline; see normalize)."""
    return "\n".join(lines)


def normalize(anchor: str, replacement: str) -> str:
    """Makes the replacement end with a newline exactly when the anchor does."""
    body = replacement.rstrip("\n")
    return body + "\n" if anchor.endswith("\n") else body


# (relative path, [(anchor, replacement), ...]). Each anchor must occur exactly once in the file.
EDITS = {
    "gpu/shadps4/video_core/texture_cache/texture_cache.cpp": [
        (
            L('#include "video_core/uncharted_sync_trace.h"'),
            L('#include "video_core/uncharted_sync_trace.h"', '#include "video_core/uncharted_trace_1x1.h"'),
        ),
        # GPU writer, storage bind.
        (
            "        image.gpu_write_tick = scheduler.CurrentTick();\n        if (readback_linear_images",
            L(
                "        image.gpu_write_tick = scheduler.CurrentTick();",
                '        UncTrace1x1::NoteWriter(image.info.guest_address, image.gpu_write_tick, "storage");',
                "        if (readback_linear_images",
            ),
        ),
        # GPU writer, render target bind.
        (
            "    image.gpu_write_tick = scheduler.CurrentTick();\n    if (readback_linear_images",
            L(
                "    image.gpu_write_tick = scheduler.CurrentTick();",
                '    UncTrace1x1::NoteWriter(image.info.guest_address, image.gpu_write_tick, "rt");',
                "    if (readback_linear_images",
            ),
        ),
        # Download recorded into the current submission.
        (
            "    runtime.DownloadImage(&image, download.buffer, std::span{&image_download, 1});\n"
            "    return PendingDownload{",
            L(
                "    runtime.DownloadImage(&image, download.buffer, std::span{&image_download, 1});",
                '    UncTrace1x1::NoteDownload(image.info.guest_address, download_size, scheduler.CurrentTick(), "record");',
                "    return PendingDownload{",
            ),
        ),
        # CPU-side download (DownloadImageMemory): sync and async landings.
        (
            "    runtime.DownloadImage(&image, download.buffer, std::span{&image_download, 1});\n"
            "    if (sync) {\n        scheduler.Finish();\n        download.Invalidate();",
            L(
                "    runtime.DownloadImage(&image, download.buffer, std::span{&image_download, 1});",
                '    UncTrace1x1::NoteDownload(image.info.guest_address, download_size, scheduler.CurrentTick(), "memory");',
                "    if (sync) {",
                "        scheduler.Finish();",
                '        UncTrace1x1::NoteLand(image.info.guest_address, download_size, "mem_sync");',
                "        download.Invalidate();",
            ),
        ),
        (
            "            [this, device_addr = image.info.guest_address, download, download_size] {\n"
            "                download.Invalidate();",
            L(
                "            [this, device_addr = image.info.guest_address, download, download_size] {",
                '                UncTrace1x1::NoteLand(device_addr, download_size, "mem_async");',
                "                download.Invalidate();",
            ),
        ),
        # Landing after the tick is known complete (default synchronous readback path).
        (
            "    for (const PendingDownload& download : pending) {\n        download.staging.Invalidate();",
            L(
                "    for (const PendingDownload& download : pending) {",
                '        UncTrace1x1::NoteLand(download.guest_address, download.size, "sync_finish");',
                "        download.staging.Invalidate();",
            ),
        ),
        # Landing at the end of a coalesced event.
        (
            "            for (const PendingDownload& download : *keep) {\n                download.staging.Invalidate();",
            L(
                "            for (const PendingDownload& download : *keep) {",
                '                UncTrace1x1::NoteLand(download.guest_address, download.size, "coalesce_end");',
                "                download.staging.Invalidate();",
            ),
        ),
        # Landing of the UNCHARTED_TINY_STALE queue (only after IsFree or a bounded wait).
        (
            "        const auto land = [this](const PendingDownload& download) {\n"
            "            download.staging.Invalidate();",
            L(
                "        const auto land = [this](const PendingDownload& download) {",
                '            UncTrace1x1::NoteLand(download.guest_address, download.size, "tiny_land");',
                "            download.staging.Invalidate();",
            ),
        ),
        # Landing of the deferred readback path (GOW3_DEFERRED_READBACK), after RetireReadbacks.
        (
            "    for (const auto& write : writes) {\n"
            "        Core::Memory::Instance()->TryWriteBacking(write.address, write.bytes.data(),",
            L(
                "    for (const auto& write : writes) {",
                '        UncTrace1x1::NoteLand(write.address, write.bytes.size(), "deferred_retire");',
                "        Core::Memory::Instance()->TryWriteBacking(write.address, write.bytes.data(),",
            ),
        ),
    ],
    "gpu/shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp": [
        (
            L('#include "video_core/renderer_vulkan/vk_tick_work.h"'),
            L('#include "video_core/renderer_vulkan/vk_tick_work.h"', '#include "video_core/uncharted_trace_1x1.h"'),
        ),
        (
            "void Rasterizer::DrawRecord(const GraphicsPipeline* pipeline, const PreparedDraw* used_prepared,\n"
            "                            bool is_indexed, u32 index_offset) {\n",
            L(
                "void Rasterizer::DrawRecord(const GraphicsPipeline* pipeline, const PreparedDraw* used_prepared,",
                "                            bool is_indexed, u32 index_offset) {",
                "    if (UncTrace1x1::On()) {",
                "        const auto* uc_ps = pipeline->GetStages()[u32(Shader::SwStage::Fragment)];",
                "        UncTrace1x1::SetShaders(pipeline->GetStage(Shader::SwStage::Vertex).pgm_hash,",
                "                                uc_ps ? uc_ps->pgm_hash : 0);",
                "    }",
            ),
        ),
        (
            "void Rasterizer::DrawIndirectRecord(const GraphicsPipeline* pipeline, bool is_indexed,\n"
            "                                    const IndirectDraw& indirect) {\n",
            L(
                "void Rasterizer::DrawIndirectRecord(const GraphicsPipeline* pipeline, bool is_indexed,",
                "                                    const IndirectDraw& indirect) {",
                "    if (UncTrace1x1::On()) {",
                "        const auto* uc_ps = pipeline->GetStages()[u32(Shader::SwStage::Fragment)];",
                "        UncTrace1x1::SetShaders(pipeline->GetStage(Shader::SwStage::Vertex).pgm_hash,",
                "                                uc_ps ? uc_ps->pgm_hash : 0);",
                "    }",
            ),
        ),
        (
            "void Rasterizer::DispatchRecord(const ComputePipeline* pipeline) {\n",
            L(
                "void Rasterizer::DispatchRecord(const ComputePipeline* pipeline) {",
                "    if (UncTrace1x1::On()) {",
                "        UncTrace1x1::SetShaders(pipeline->GetStage(Shader::SwStage::Compute).pgm_hash, 0);",
                "    }",
            ),
        ),
        (
            "void Rasterizer::DispatchIndirectRecord(const ComputePipeline* pipeline, VAddr address,\n"
            "                                        u32 size) {\n",
            L(
                "void Rasterizer::DispatchIndirectRecord(const ComputePipeline* pipeline, VAddr address,",
                "                                        u32 size) {",
                "    if (UncTrace1x1::On()) {",
                "        UncTrace1x1::SetShaders(pipeline->GetStage(Shader::SwStage::Compute).pgm_hash, 0);",
                "    }",
            ),
        ),
    ],
    "gpu/shadps4/video_core/page_manager.cpp": [
        (
            L('#include "video_core/uncharted_fault_trace.h"'),
            L('#include "video_core/uncharted_fault_trace.h"', '#include "video_core/uncharted_trace_1x1.h"'),
        ),
        # CPU read fault on a protected page: entry and exit around ReadMemory (the existing
        # fault/readback path).
        (
            "            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);\n",
            L(
                "            if (UnchartedTrace1x1::On()) {",
                "                UnchartedTrace1x1::NoteCpuFault(Common::GetRip(context), addr,",
                "                                                TRACKER_PAGE_BITS, is_gpu_thread, 0, false);",
                "            }",
                "            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);",
                "            if (UnchartedTrace1x1::On()) {",
                "                UnchartedTrace1x1::NoteCpuFault(Common::GetRip(context), addr,",
                "                                                TRACKER_PAGE_BITS, is_gpu_thread, 1, handled);",
                "            }",
            ),
        ),
    ],
    "gpu/shadps4/video_core/amdgpu/liverpool.cpp": [
        (
            L('#include "video_core/renderdoc.h"'),
            L('#include "video_core/renderdoc.h"', '#include "video_core/uncharted_trace_1x1.h"'),
        ),
        # EOP label publication: the guest label is written here.
        (
            "            return memory->TryWriteBacking(guest_address, &data, num_bytes);\n",
            L(
                "            UncTrace1x1::NoteEopLabel(guest_address, data, num_bytes);",
                "            return memory->TryWriteBacking(guest_address, &data, num_bytes);",
            ),
        ),
    ],
}

# The header's own namespace is UnchartedTrace1x1; the call sites use the UncTrace1x1 /
# UnchartedTrace1x1 spellings above, so alias both names in the header.
HEADER_ALIASES = "\nnamespace UncTrace1x1 = UnchartedTrace1x1;\n"


def plan(root: Path):
    """Validates every anchor first and returns [(path, new_text)] for files still to patch."""
    writes = []
    header = root / HEADER_REL
    header_text = HEADER_TEXT.replace("} // namespace UnchartedTrace1x1\n",
                                      "} // namespace UnchartedTrace1x1\n" + HEADER_ALIASES)
    if header.exists():
        if header.read_text(encoding="utf-8") != header_text:
            raise SystemExit(f"refusing: {header} exists with different content")
    else:
        writes.append((header, header_text))
    for rel, edits in EDITS.items():
        path = root / rel
        if not path.is_file():
            raise SystemExit(f"missing target file: {path}")
        src = path.read_text(encoding="utf-8")
        if INCLUDE in src:
            print(f"skip (already applied): {rel}")
            continue
        for anchor, _ in edits:
            count = src.count(anchor)
            if count != 1:
                raise SystemExit(f"anchor not unique in {rel} (found {count}):\n{anchor}")
        new = src
        for anchor, replacement in edits:
            new = new.replace(anchor, normalize(anchor, replacement), 1)
        writes.append((path, new))
    return writes


def main() -> int:
    default_root = Path(__file__).resolve().parents[2] / "work" / "gow3gpu-source-g0"
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", type=Path, default=default_root,
                    help="GPU source copy to patch (default: work/gow3gpu-source-g0)")
    args = ap.parse_args()
    root = args.root.resolve()
    if not (root / "gpu" / "shadps4" / "video_core").is_dir():
        raise SystemExit(f"not a GoW3 GPU source copy: {root}")
    writes = plan(root)
    for path, text in writes:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"patched: {path}")
    print(f"g0_trace_1x1: {len(writes)} file(s) written under {root}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
