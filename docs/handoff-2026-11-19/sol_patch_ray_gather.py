# Sol (2026-11-20): U2 meshraycaster gather shader 0xc92150ba needs two workgroup barriers.
#
# Root cause per Sol: 0xa93740 is HandleResults in meshraycaster.cpp. Pass 19 (cs 0x308607aa) writes
# candidate hits, pass 20 (cs 0xc92150ba, 16-thread workgroup) gathers the closest hit per ray; lane 0
# writes a 64-byte candidate to workgroup memory, other lanes read it, lane 0 reuses it next
# iteration. SharedMemoryBarrierPass skips shaders with fewer than 64 threads, so no barriers are
# emitted and ray IDs are corrupted (896/1024 wrong on KosmicKrisp in a standalone test; 0 with the
# two barriers). Pass 21 (cs 0x6a6422a9) copies the 0x400 hit records into the CPU result array.
# Switch: UNCHARTED_U2_RAY_GATHER_BARRIERS=1 (default off pending a gameplay A/B).
#
# Call patch_u2_ray_gather_barriers(args.root) from patch_gow3_gpu.py main() after the existing
# shader-cache patches. _edit_once(path, old, new, label) must be the helper that exists in
# patch_gow3_gpu.py (exact-anchor replace, idempotent, SystemExit if the anchor is missing).

from pathlib import Path


def patch_u2_ray_gather_barriers(root: Path) -> None:
    passes = root / "shadps4/shader_recompiler/ir/passes/shared_memory_barrier_pass.cpp"
    _edit_once(
        passes, "#include <unordered_set>\n",
        "#include <algorithm>\n#include <cstdlib>\n#include <unordered_set>\n",
        "ray gather barrier includes",
    )
    anchor = (
        "    // The compiler can only omit barriers when the local workgroup size is the same as the HW\n"
    )
    _edit_once(
        passes, anchor,
        """    // U2 RayGather uses a 16-thread group and reuses the same LDS record every iteration.
    if (program.info.pgm_hash == 0xc92150ba && profile.needs_lds_barriers &&
        cs_info.workgroup_size == std::array<u32, 3>{16, 1, 1} && shared_memory_size >= 64) {
        static const bool enabled = [] {
            const char* value = std::getenv("UNCHARTED_U2_RAY_GATHER_BARRIERS");
            return value && value[0] == '1' && value[1] == '\\0';
        }();
        if (enabled) {
            using Type = IR::AbstractSyntaxNode::Type;
            IR::Block* writer_merge = nullptr;
            IR::Block* loop_continue = nullptr;
            for (const auto& node : program.syntax_list) {
                if (node.type == Type::Loop) {
                    loop_continue = node.data.loop.continue_block;
                } else if (node.type == Type::If &&
                           std::ranges::any_of(node.data.if_node.body->Instructions(),
                                               IsWriteShared)) {
                    writer_merge = node.data.if_node.merge;
                }
            }
            if (writer_merge && loop_continue && FindDivergentLoops(program.syntax_list).empty()) {
                EmitBarrierAtBlockStart(writer_merge);
                EmitBarrierAtBlockStart(loop_continue);
            }
            return;
        }
    }
""" + anchor,
        "U2 ray gather barrier insertion",
    )
    cache = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    anchor = "    return base + memory_version + bda_version + srt_version + u2_tsharp_version +\n"
    _edit_once(
        cache, anchor,
        """    const char* ray_gather = std::getenv("UNCHARTED_U2_RAY_GATHER_BARRIERS");
    const u32 ray_gather_version =
        ray_gather && ray_gather[0] == '1' && ray_gather[1] == '\\0' ? 0x80000000u : 0u;
    return ray_gather_version + base + memory_version + bda_version + srt_version + u2_tsharp_version +
""",
        "U2 ray gather shader cache version",
    )
