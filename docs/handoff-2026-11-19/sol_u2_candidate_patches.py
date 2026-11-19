"""Register the functions in their respective Uncharted patch scripts."""

from pathlib import Path


def _replace_exact(path: Path, old: str, new: str) -> None:
    source = path.read_text(encoding="utf-8")
    if new in source:
        return
    if source.count(old) != 1:
        raise SystemExit(f"{path}: expected one patch anchor")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_arm64_srt_dependency_order(root: Path) -> None:
    """GPU patch. Run after patch_bda_switches()."""
    shader = root / "shadps4/shader_recompiler/ir/passes"
    _replace_exact(
        shader / "srt.h",
        "#pragma once\n",
        """#pragma once

#include <cstdlib>
""",
    )
    _replace_exact(
        shader / "srt.h",
        "namespace Shader {\n\nusing PFN_SrtWalker",
        """namespace Shader {

inline bool UnchartedSrtDependencyOrderEnabled() {
    static const bool enabled = [] {
        const char* value = std::getenv("UNCHARTED_SRT_DEPENDENCY_ORDER");
        return value && value[0] == '1' && value[1] == '\\0';
    }();
    return enabled;
}

using PFN_SrtWalker""",
    )

    path = shader / "flatten_extended_userdata_pass.cpp"
    source = path.read_text(encoding="utf-8")
    marker = "    // UNCHARTED_SRT_DEPENDENCY_ORDER: retry after the pointer slots exist."
    if marker not in source:
        start = """    bool unresolved = false;
    std::map<std::pair<u32, u32>, u16> slot_of;
    info.flat_user_data_reads.clear();

    for (IR::Block* const block : program.post_order_blocks) {"""
        end = """    info.srt_info.walker_func = nullptr;"""
        if source.count(start) != 1:
            raise SystemExit(f"{path}: ARM64 SRT scan start anchor missing")
        first = source.index(start)
        last = source.find(end, first)
        if last < 0:
            raise SystemExit(f"{path}: ARM64 SRT scan end anchor missing")
        old = source[first:last]
        if old.count("inst.SetFlags(it->second);") != 1:
            raise SystemExit(f"{path}: unexpected ARM64 SRT scan body")
        new = """    std::map<std::pair<u32, u32>, u16> slot_of;
    info.flat_user_data_reads.clear();
    const auto flatten_read = [&](IR::Inst& inst) -> bool {
        const IR::Value index = inst.Arg(1);
        IR::Inst* const base = inst.Arg(0).TryInst();
        u32 sgpr = 0;
        u32 base_dword_offset = 0;
        u16 parent_slot = 0xFFFF;
        if (!index.IsImmediate() ||
            !TryGetUserDataAddress(base, sgpr, base_dword_offset, parent_slot) ||
            index.U32() > std::numeric_limits<u32>::max() - base_dword_offset) {
            return false;
        }

        const u32 base_id = parent_slot == 0xFFFF ? sgpr : (0x10000u | parent_slot);
        const std::pair<u32, u32> key{base_id, base_dword_offset + index.U32()};
        auto it = slot_of.find(key);
        if (it == slot_of.end()) {
            // The runtime reserves 0xffff as the missing-parent sentinel.
            if (next_slot >= std::numeric_limits<u16>::max()) {
                return false;
            }
            const auto slot = static_cast<u16>(next_slot++);
            it = slot_of.emplace(key, slot).first;
            info.flat_user_data_reads.push_back({sgpr, key.second, slot, parent_slot});
        }
        inst.SetFlags(it->second);
        return true;
    };

    std::vector<IR::Inst*> pending;
    for (IR::Block* const block : program.post_order_blocks) {
        for (IR::Inst& inst : block->Instructions()) {
            if (inst.GetOpcode() == IR::Opcode::ReadConst && !flatten_read(inst)) {
                pending.push_back(&inst);
            }
        }
    }

    // UNCHARTED_SRT_DEPENDENCY_ORDER: retry after the pointer slots exist.
    if (UnchartedSrtDependencyOrderEnabled()) {
        const size_t original_count = pending.size();
        while (!pending.empty() &&
               std::erase_if(pending, [&](IR::Inst* inst) { return flatten_read(*inst); })) {
        }
        if (original_count != pending.size()) {
            LOG_INFO(Render_Recompiler, "ARM64 SRT dependency retry {:#x}: resolved {}, remaining {}",
                     info.pgm_hash, original_count - pending.size(), pending.size());
        }
    }
    const bool unresolved = !pending.empty();

"""
        _replace_exact(path, old, new)
    _replace_exact(path, "#include <map>\n", "#include <map>\n#include <vector>\n")

    serializer = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    _replace_exact(
        serializer,
        '#include "shader_recompiler/info.h"\n',
        '#include "shader_recompiler/info.h"\n#include "shader_recompiler/ir/passes/srt.h"\n',
    )
    _replace_exact(
        serializer,
        """    return base + memory_version + bda_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""",
        """    const u32 srt_version = Shader::UnchartedSrtDependencyOrderEnabled() ? 6000u : 0u;
    return base + memory_version + bda_version + srt_version +
           (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""",
    )


def patch_u2_train_cubemap_case(root: Path) -> None:
    """Generated-runtime patch. Register for u2 after patch_vfs_slot_reuse()."""
    path = root / "runtime/kernel/vfs/ps4_vfs.c"
    old = """    // 3. Default /data handling"""
    source = path.read_text(encoding="utf-8")
    if "UNCHARTED_U2_TRAIN_CUBEMAP_CASE" in source:
        return
    app0_check = "    // 2. Default /app0 handling\n"
    if source.count(app0_check) != 1 or source.count(old) != 1:
        raise SystemExit(f"{path}: expected one default /app0 resolution block")
    start = source.index(app0_check)
    end = source.index(old, start)
    block = source[start:end]
    anchor = """        return 0;
    }
"""
    if block.count(anchor) != 1:
        raise SystemExit(f"{path}: expected one default /app0 return")
    addition = r'''        // Exact aliases for the four case-mismatched U2 environment probes.
        static const char prefix[] = "u2data/cubemap/train-wreck-b/Train_Wreck_b_0";
        const char *option = getenv("UNCHARTED_U2_TRAIN_CUBEMAP_CASE");
        if (option && strcmp(option, "1") == 0 &&
            strncmp(subpath, prefix, sizeof(prefix) - 1) == 0) {
            const char *suffix = subpath + sizeof(prefix) - 1;
            if (*suffix >= '1' && *suffix <= '4' && strcmp(suffix + 1, ".dds") == 0 &&
                access(host_path, F_OK) != 0) {
                char *filename = strrchr(host_path, '/') + 1;
                const size_t offset = (size_t)(filename - host_path);
                char lower[sizeof("train_wreck_b_01.dds")];
                snprintf(lower, sizeof(lower), "train_wreck_b_0%c.dds", *suffix);
                char original[sizeof(lower)];
                memcpy(original, filename, sizeof(original));
                memcpy(host_path + offset, lower, sizeof(lower));
                if (access(host_path, F_OK) != 0) {
                    memcpy(host_path + offset, original, sizeof(original));
                } else {
                    fprintf(stderr, "[uncharted-vfs] U2 cubemap case: %s -> %s\n",
                            subpath, lower);
                }
            }
        }
'''
    _replace_exact(path, block, block.replace(anchor, addition + anchor, 1))
