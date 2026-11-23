#!/usr/bin/env python3
"""Patch GoW3 GPU code for Uncharted ARM64 SRT and image-resource handling."""

from __future__ import annotations

import argparse
import re
from pathlib import Path


OLD = '''        if (build->info.flat_user_data_unresolved) {
            throw std::runtime_error(fmt::format(
                "unsupported ARM64 nested/dynamic SRT read in {} shader {:#x}",
                build->info.hw_stage, build->info.pgm_hash));
        }'''
NEW = '''        if (build->info.flat_user_data_unresolved &&
            !EmulatorSettings.IsDirectMemoryAccessEnabled()) {
            throw std::runtime_error(fmt::format(
                "unsupported ARM64 nested/dynamic SRT read in {} shader {:#x}; "
                "set GOW3_DIRECT_MEMORY_ACCESS=1 to try the guest-memory fallback",
                build->info.hw_stage, build->info.pgm_hash));
        }'''
FALLBACK = '''    if (flatbuf_off_dw == 0) {
        return ctx.OpFunctionCall(ctx.U32[1], ctx.read_const_dynamic, addr, offset);
    }'''
FIRST_DRAW_RESOURCE_TRACE_HELPERS = '''static std::atomic<bool> uncharted_first_draw_resource_trace_claimed{false};
static std::atomic<bool> uncharted_first_draw_resource_trace_active{false};

static bool UnchartedFirstDrawResourceTraceEnabled() {
    static const bool enabled = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_FIRST_DRAW_RESOURCES");
        return value && *value && *value != '0';
    }();
    return enabled;
}

static bool UnchartedFirstDrawResourceTraceActive() {
    return uncharted_first_draw_resource_trace_active.load(std::memory_order_relaxed);
}

'''
FIRST_DRAW_RESOURCE_TRACE_NAMESPACE_MARKER = '''namespace Vulkan {

static Shader::PushData MakeUserData'''
IMAGE_MERGE_OLD = '''            return desc.sharp_fetch == existing.sharp_fetch && desc.is_array == existing.is_array &&
                   desc.mip_fallback_mode == existing.mip_fallback_mode &&
                   desc.constant_mip_index == existing.constant_mip_index &&
                   desc.post_op == existing.post_op;'''
IMAGE_MERGE_NEW = '''            const auto has_unknown_location = [](const auto& fetch) {
                for (u32 i = 0; i < fetch.N; ++i) {
                    if ((fetch.load_mask & (1u << i)) && fetch.offsets[i] == UNKNOWN_LOCATION) {
                        return true;
                    }
                }
                return false;
            };
            // Unknown ARM64 SRT locations cannot identify equal guest images safely. Also keep
            // sampled, storage and atomic uses separate: Vulkan requires different descriptor
            // and SPIR-V image types for these access classes.
            return !has_unknown_location(desc.sharp_fetch) &&
                   !has_unknown_location(existing.sharp_fetch) &&
                   desc.sharp_fetch == existing.sharp_fetch && desc.is_depth == existing.is_depth &&
                   desc.is_atomic == existing.is_atomic && desc.is_array == existing.is_array &&
                   desc.is_written == existing.is_written && desc.is_r128 == existing.is_r128 &&
                   desc.mip_fallback_mode == existing.mip_fallback_mode &&
                   desc.constant_mip_index == existing.constant_mip_index &&
                   desc.post_op == existing.post_op;'''
IR_DUMP_GUARD_OLD = '''    if (!EmulatorSettings.IsDumpShaders()) {
        return;
    }'''
IR_DUMP_GUARD_NEW = '''    const char* uncharted_dump = std::getenv("UNCHARTED_DUMP_SRT_IR");
    const bool dump_unresolved_srt = uncharted_dump && *uncharted_dump &&
                                     info.pgm_hash == 0x43b8ee5e;
    if (!EmulatorSettings.IsDumpShaders() && !dump_unresolved_srt) {
        return;
    }'''
ARM64_FLATTEN_HELPER = '''namespace Optimization {

namespace {

bool TryGetUserDataAddress(IR::Inst* base, u32& sgpr, u32& base_dword_offset, u16& parent_slot) {
    parent_slot = 0xFFFF;
    if (!base || base->GetOpcode() != IR::Opcode::CompositeConstructU32x2) {
        return false;
    }
    IR::Inst* low = base->Arg(0).TryInst();
    IR::Inst* high = base->Arg(1).TryInst();
    if (!low || !high) {
        return false;
    }
    const auto is_ud = [](IR::Inst* value) {
        return value && value->GetOpcode() == IR::Opcode::GetUserData;
    };
    const auto is_rc = [](IR::Inst* value) {
        return value && value->GetOpcode() == IR::Opcode::ReadConst && value->Flags<u16>() != 0;
    };
    if (is_ud(low) && is_ud(high)) {
        sgpr = static_cast<u32>(low->Arg(0).ScalarReg());
        const u32 high_sgpr = static_cast<u32>(high->Arg(0).ScalarReg());
        if (high_sgpr != sgpr + 1) {
            return false;
        }
        base_dword_offset = 0;
        return true;
    }
    if (is_rc(low) && is_rc(high)) {
        const u16 p_lo = low->Flags<u16>();
        const u16 p_hi = high->Flags<u16>();
        if (p_hi != p_lo + 1) {
            return false;
        }
        parent_slot = p_lo;
        sgpr = 0;
        base_dword_offset = 0;
        return true;
    }
    if (low->GetOpcode() != IR::Opcode::IAdd32 || high->GetOpcode() != IR::Opcode::IAdd32) {
        return false;
    }
    IR::Inst* ud_low = nullptr;
    IR::Value byte_offset;
    if (is_ud(low->Arg(0).TryInst()) && low->Arg(1).IsImmediate()) {
        ud_low = low->Arg(0).Inst();
        byte_offset = low->Arg(1);
    } else if (is_ud(low->Arg(1).TryInst()) && low->Arg(0).IsImmediate()) {
        ud_low = low->Arg(1).Inst();
        byte_offset = low->Arg(0);
    }

    if (ud_low && (byte_offset.U32() & 3u) == 0) {
        IR::Inst* ud_high = nullptr;
        IR::Inst* carry = nullptr;
        for (u32 i = 0; i < 2; ++i) {
            IR::Inst* candidate = high->Arg(i).TryInst();
            if (is_ud(candidate)) {
                ud_high = candidate;
            } else if (candidate && candidate->GetOpcode() == IR::Opcode::SelectU32) {
                carry = candidate;
            }
        }
        if (ud_high && carry) {
            sgpr = static_cast<u32>(ud_low->Arg(0).ScalarReg());
            if (static_cast<u32>(ud_high->Arg(0).ScalarReg()) == sgpr + 1 &&
                carry->Arg(1).IsImmediate() && carry->Arg(1).U32() == 1 &&
                carry->Arg(2).IsImmediate() && carry->Arg(2).U32() == 0) {
                IR::Inst* overflow = carry->Arg(0).TryInst();
                if (overflow && overflow->GetOpcode() == IR::Opcode::ULessThan32 &&
                    overflow->Arg(0).TryInst() == low && overflow->Arg(1).TryInst() == ud_low) {
                    base_dword_offset = byte_offset.U32() / sizeof(u32);
                    return true;
                }
            }
        }
    }

    IR::Inst* rc_low = nullptr;
    IR::Value rc_byte_offset;
    if (is_rc(low->Arg(0).TryInst()) && low->Arg(1).IsImmediate()) {
        rc_low = low->Arg(0).Inst();
        rc_byte_offset = low->Arg(1);
    } else if (is_rc(low->Arg(1).TryInst()) && low->Arg(0).IsImmediate()) {
        rc_low = low->Arg(1).Inst();
        rc_byte_offset = low->Arg(0);
    }

    if (rc_low && (rc_byte_offset.U32() & 3u) == 0) {
        IR::Inst* rc_high = nullptr;
        IR::Inst* carry = nullptr;
        for (u32 i = 0; i < 2; ++i) {
            IR::Inst* candidate = high->Arg(i).TryInst();
            if (is_rc(candidate)) {
                rc_high = candidate;
            } else if (candidate && candidate->GetOpcode() == IR::Opcode::SelectU32) {
                carry = candidate;
            }
        }
        if (rc_high && carry) {
            const u16 p_lo = rc_low->Flags<u16>();
            const u16 p_hi = rc_high->Flags<u16>();
            if (p_hi == p_lo + 1 &&
                carry->Arg(1).IsImmediate() && carry->Arg(1).U32() == 1 &&
                carry->Arg(2).IsImmediate() && carry->Arg(2).U32() == 0) {
                IR::Inst* overflow = carry->Arg(0).TryInst();
                if (overflow && overflow->GetOpcode() == IR::Opcode::ULessThan32 &&
                    overflow->Arg(0).TryInst() == low && overflow->Arg(1).TryInst() == rc_low) {
                    parent_slot = p_lo;
                    sgpr = 0;
                    base_dword_offset = rc_byte_offset.U32() / sizeof(u32);
                    return true;
                }
            }
        }
    }

    return false;
}

} // namespace

void FlattenExtendedUserdataPass(IR::Program& program) {'''
ARM64_FLATTEN_MARKER = '''namespace Optimization {

void FlattenExtendedUserdataPass(IR::Program& program) {'''
ARM64_FLATTEN_CONDITION_OLD = '''            if (!ptr_lo || ptr_lo->GetOpcode() != IR::Opcode::GetUserData ||
                !index.IsImmediate()) {
                unresolved = true;
                continue;
            }

            const u32 sgpr = static_cast<u32>(ptr_lo->Arg(0).ScalarReg());
            const std::pair<u32, u32> key{sgpr, index.U32()};'''
ARM64_FLATTEN_CONDITION_NEW = '''            u32 sgpr = 0;
            u32 base_dword_offset = 0;
            u16 parent_slot = 0xFFFF;
            if (!index.IsImmediate() ||
                !TryGetUserDataAddress(base, sgpr, base_dword_offset, parent_slot) ||
                index.U32() > std::numeric_limits<u32>::max() - base_dword_offset) {
                unresolved = true;
                continue;
            }

            const u32 base_id = (parent_slot == 0xFFFF) ? sgpr : (0x10000u | parent_slot);
            const std::pair<u32, u32> key{base_id, base_dword_offset + index.U32()};'''
ARM64_FLATTEN_PTR_DECL = '''            IR::Inst* const ptr_lo = base &&
                    base->GetOpcode() == IR::Opcode::CompositeConstructU32x2
                ? base->Arg(0).TryInst()
                : nullptr;
'''
ARM64_FLAT_READ_OLD = "info.flat_user_data_reads.push_back({sgpr, index.U32(), slot});"
ARM64_FLAT_READ_NEW = "info.flat_user_data_reads.push_back({sgpr, key.second, slot, parent_slot});"
TRACE_HELPER = '''static bool uncharted_trace_srt_shader(const Shader::Info& info) {
    const char* enabled = std::getenv("UNCHARTED_TRACE_SRT");
    return enabled && *enabled && info.pgm_hash == 0x43b8ee5e;
}

'''
COMPILE_MODULE_TRACE = '''    if (uncharted_trace_srt_shader(info)) {
        std::fprintf(stderr,
                     "[uncharted-arm] SRT compile: before TranslateProgram stage=%u hash=0x%llx\\n",
                     static_cast<unsigned>(info.hw_stage),
                     static_cast<unsigned long long>(info.pgm_hash));
        std::fflush(stderr);
    }
'''
RECOMP_TRACE = '''    const auto trace_srt = [&info](const char* phase) {
        const char* enabled = std::getenv("UNCHARTED_TRACE_SRT");
        if (!enabled || !*enabled || info.pgm_hash != 0x43b8ee5e) {
            return;
        }
        std::fprintf(stderr, "[uncharted-arm] SRT trace: TranslateProgram %s\\n", phase);
        std::fflush(stderr);
    };
'''


def patch_keyboard_bridge(path: Path) -> None:
    """Forward SDL window keys to the guest pad handler in the ARM64 host."""
    source = path.read_text(encoding="utf-8")
    includes = '#include <SDL3/SDL.h>\n'
    extra_includes = includes + '#include <atomic>\n#include <cstdint>\n'
    if '#include <atomic>\n#include <cstdint>\n' not in source:
        if source.count(includes) != 1:
            raise SystemExit(f"could not find SDL include in {path}")
        source = source.replace(includes, extra_includes, 1)

    namespace_marker = 'namespace Frontend {\n'
    bridge = '''namespace {

using Gow3GpuKeyboardCallback = void (*)(uint16_t key_code, int is_down);
std::atomic<Gow3GpuKeyboardCallback> g_keyboard_callback{nullptr};

int mac_key_code(SDL_Scancode scancode) {
    switch (scancode) {
    case SDL_SCANCODE_A: return 0;
    case SDL_SCANCODE_S: return 1;
    case SDL_SCANCODE_D: return 2;
    case SDL_SCANCODE_F: return 3;
    case SDL_SCANCODE_H: return 4;
    case SDL_SCANCODE_G: return 5;
    case SDL_SCANCODE_Z: return 6;
    case SDL_SCANCODE_X: return 7;
    case SDL_SCANCODE_C: return 8;
    case SDL_SCANCODE_V: return 9;
    case SDL_SCANCODE_B: return 11;
    case SDL_SCANCODE_Q: return 12;
    case SDL_SCANCODE_W: return 13;
    case SDL_SCANCODE_E: return 14;
    case SDL_SCANCODE_R: return 15;
    case SDL_SCANCODE_Y: return 16;
    case SDL_SCANCODE_T: return 17;
    case SDL_SCANCODE_1: return 18;
    case SDL_SCANCODE_2: return 19;
    case SDL_SCANCODE_3: return 20;
    case SDL_SCANCODE_4: return 21;
    case SDL_SCANCODE_5: return 23;
    case SDL_SCANCODE_6: return 22;
    case SDL_SCANCODE_7: return 26;
    case SDL_SCANCODE_8: return 28;
    case SDL_SCANCODE_9: return 25;
    case SDL_SCANCODE_0: return 29;
    case SDL_SCANCODE_U: return 32;
    case SDL_SCANCODE_I: return 34;
    case SDL_SCANCODE_O: return 31;
    case SDL_SCANCODE_P: return 35;
    case SDL_SCANCODE_J: return 38;
    case SDL_SCANCODE_K: return 40;
    case SDL_SCANCODE_L: return 37;
    case SDL_SCANCODE_N: return 45;
    case SDL_SCANCODE_M: return 46;
    case SDL_SCANCODE_SPACE: return 49;
    case SDL_SCANCODE_RETURN: return 36;
    case SDL_SCANCODE_ESCAPE: return 53;
    case SDL_SCANCODE_BACKSPACE: return 51;
    case SDL_SCANCODE_TAB: return 48;
    case SDL_SCANCODE_LEFT: return 123;
    case SDL_SCANCODE_RIGHT: return 124;
    case SDL_SCANCODE_DOWN: return 125;
    case SDL_SCANCODE_UP: return 126;
    case SDL_SCANCODE_F5: return 96;
    case SDL_SCANCODE_F9: return 101;
    case SDL_SCANCODE_KP_8: return 91;
    case SDL_SCANCODE_KP_2: return 84;
    case SDL_SCANCODE_KP_5: return 87;
    case SDL_SCANCODE_KP_4: return 86;
    case SDL_SCANCODE_KP_6: return 88;
    case SDL_SCANCODE_PAGEUP: return 116;
    case SDL_SCANCODE_PAGEDOWN: return 121;
    case SDL_SCANCODE_HOME: return 115;
    case SDL_SCANCODE_END: return 119;
    case SDL_SCANCODE_LCTRL: return 59;
    case SDL_SCANCODE_LSHIFT: return 56;
    case SDL_SCANCODE_RSHIFT: return 60;
    default: return -1;
    }
}

} // namespace

extern "C" __attribute__((visibility("default")))
void gow3gpu_set_keyboard_callback(Gow3GpuKeyboardCallback callback) {
    g_keyboard_callback.store(callback, std::memory_order_release);
}

'''
    if bridge not in source:
        if source.count(namespace_marker) != 1:
            raise SystemExit(f"could not find frontend namespace in {path}")
        source = source.replace(namespace_marker, bridge + namespace_marker, 1)

    key_marker = '''        switch (event.type) {
        case SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED:
'''
    key_switch = '''        switch (event.type) {
        case SDL_EVENT_KEY_DOWN:
        case SDL_EVENT_KEY_UP: {
            const int key_code = mac_key_code(event.key.scancode);
            const auto callback = g_keyboard_callback.load(std::memory_order_acquire);
            if (key_code >= 0 && callback) {
                if (const char* trace = std::getenv("UNCHARTED_INPUT_TRACE"); trace && *trace) {
                    std::fprintf(stderr,
                                 "[uncharted-arm] SDL key scancode=%d mac=%d down=%d repeat=%d\\n",
                                 static_cast<int>(event.key.scancode), key_code,
                                 event.type == SDL_EVENT_KEY_DOWN, event.key.repeat);
                    std::fflush(stderr);
                }
                callback(static_cast<uint16_t>(key_code), event.type == SDL_EVENT_KEY_DOWN);
            }
            break;
        }
        case SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED:
'''
    old_key_switch = '''        switch (event.type) {
        case SDL_EVENT_KEY_DOWN:
        case SDL_EVENT_KEY_UP: {
            const int key_code = mac_key_code(event.key.scancode);
            const auto callback = g_keyboard_callback.load(std::memory_order_acquire);
            if (key_code >= 0 && callback) {
                callback(static_cast<uint16_t>(key_code), event.type == SDL_EVENT_KEY_DOWN);
            }
            break;
        }
        case SDL_EVENT_WINDOW_PIXEL_SIZE_CHANGED:
'''
    if key_switch not in source:
        if source.count(old_key_switch) == 1:
            source = source.replace(old_key_switch, key_switch, 1)
        elif source.count(key_marker) == 1:
            source = source.replace(key_marker, key_switch, 1)
        else:
            raise SystemExit(f"could not find SDL event switch in {path}")
    path.write_text(source, encoding="utf-8")


def patch_regmem_wait_trace(path: Path) -> None:
    """Report WaitRegMem packets the GPU command thread has been stuck on for over two seconds."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-arm] WaitRegMem stuck" in source:
        return
    old = """                        drained = true;
                        continue;
                    }
                    YIELD_GFX();
                }
                const u64 waited = std::chrono::duration_cast<std::chrono::nanoseconds>("""
    new = """                        drained = true;
                        continue;
                    }
                    {
                        static std::chrono::steady_clock::time_point last_report{};
                        static u32 reports = 0;
                        const auto now = std::chrono::steady_clock::now();
                        if (now - wait_start > std::chrono::seconds(2) &&
                            now - last_report > std::chrono::seconds(2) && reports < 64) {
                            last_report = now;
                            ++reports;
                            u64 current{};
                            const bool readable =
                                wait_reg_mem->mem_space.Value() ==
                                    PM4CmdWaitRegMem::MemSpace::Memory &&
                                Core::Memory::Instance()->AtomicLoad(
                                    wait_reg_mem->AddressValue(), sizeof(u32), current);
                            std::fprintf(stderr,
                                         "[uncharted-arm] WaitRegMem stuck: %s %#llx value %#llx "
                                         "(readable=%d) ref %#x mask %#x func %u\\n",
                                         wait_reg_mem->mem_space.Value() ==
                                                 PM4CmdWaitRegMem::MemSpace::Register
                                             ? "reg"
                                             : "mem",
                                         static_cast<unsigned long long>(
                                             wait_reg_mem->AddressValue()),
                                         static_cast<unsigned long long>(current), readable,
                                         wait_reg_mem->ref, wait_reg_mem->mask,
                                         static_cast<u32>(wait_reg_mem->function.Value()));
                            std::fflush(stderr);
                        }
                    }
                    YIELD_GFX();
                }
                const u64 waited = std::chrono::duration_cast<std::chrono::nanoseconds>("""
    if source.count(old) != 1:
        raise SystemExit(f"could not find the graphics WaitRegMem wait loop in {path}")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_submit_result_trace(path: Path) -> None:
    """Report a failed queue submission: its timeline tick is never signalled, so waits hang."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-arm] queue submit failed" in source:
        return
    old = """    ASSERT_MSG(submit_result != vk::Result::eErrorDeviceLost, "Device lost during submit");
"""
    new = old + """    if (submit_result != vk::Result::eSuccess) {
        std::fprintf(stderr, "[uncharted-arm] queue submit failed: %s (tick %llu)\\n",
                     vk::to_string(submit_result).c_str(),
                     static_cast<unsigned long long>(signal_value));
        std::fflush(stderr);
    }
"""
    if source.count(old) != 1:
        raise SystemExit(f"could not find the queue submission in {path}")
    source = source.replace(old, new, 1)
    if "#include <cstdio>" not in source:
        source = "#include <cstdio>\n" + source
    path.write_text(source, encoding="utf-8")


def patch_gpu_submit_progress_trace(path: Path) -> None:
    """Trace submission stages around the known stuck Vulkan timeline tick."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-submit]" in source:
        return
    function_start = source.index("void Scheduler::SubmitExecution(SubmitInfo& info) {")
    function_end = source.index("\nvoid Scheduler::PriorityPendingOpsThread", function_start)
    submit_function = source[function_start:function_end]

    marker = """    const u64 signal_value = work_semaphore.NextTick();
"""
    replacement = """    const u64 signal_value = work_semaphore.NextTick();
    static const u64 uncharted_submit_trace_target = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_GPU_TICK");
        return value && *value ? static_cast<u64>(std::strtoull(value, nullptr, 0)) : 0;
    }();
    const bool uncharted_trace_this_submit =
        uncharted_submit_trace_target != 0 &&
        signal_value + 4 >= uncharted_submit_trace_target &&
        signal_value <= uncharted_submit_trace_target + 4;
    const auto uncharted_trace_stage = [&](const char* stage) {
        if (uncharted_trace_this_submit) {
            std::fprintf(stderr,
                         "[uncharted-submit] scheduler=%p timeline=%p command=%p tick=%llu stage=%s\\n",
                         static_cast<const void*>(this),
                         reinterpret_cast<void*>(static_cast<VkSemaphore>(work_semaphore.Handle())),
                         reinterpret_cast<void*>(static_cast<VkCommandBuffer>(current_cmdbuf)),
                         static_cast<unsigned long long>(signal_value), stage);
            std::fflush(stderr);
        }
    };
    if (uncharted_trace_this_submit) {
        std::fprintf(stderr, "[uncharted-submit] scheduler=%p timeline=%p command=%p tick=%llu waits=%u\\n",
                     static_cast<const void*>(this),
                     reinterpret_cast<void*>(static_cast<VkSemaphore>(work_semaphore.Handle())),
                     reinterpret_cast<void*>(static_cast<VkCommandBuffer>(current_cmdbuf)),
                     static_cast<unsigned long long>(signal_value), info.num_wait_semas);
        for (u32 wait_index = 0; wait_index < info.num_wait_semas; ++wait_index) {
            std::fprintf(stderr, "[uncharted-submit] tick=%llu wait[%u]=%llu\\n",
                         static_cast<unsigned long long>(signal_value), wait_index,
                         static_cast<unsigned long long>(info.wait_ticks[wait_index]));
        }
        std::fflush(stderr);
    }
"""
    if submit_function.count(marker) != 1:
        raise SystemExit(f"could not find timeline allocation in {path}")
    submit_function = submit_function.replace(marker, replacement, 1)
    stage_markers = {
        "    EndRendering();\n": "    uncharted_trace_stage(\"before-end-rendering\");\n    EndRendering();\n    uncharted_trace_stage(\"after-end-rendering\");\n",
        "    SyncRecording();\n": "    uncharted_trace_stage(\"before-sync-recording\");\n    SyncRecording();\n    uncharted_trace_stage(\"after-sync-recording\");\n",
        "    WaitHostCopies();\n": "    uncharted_trace_stage(\"before-wait-host-copies\");\n    WaitHostCopies();\n    uncharted_trace_stage(\"after-wait-host-copies\");\n",
        "    Check(current_cmdbuf.end());\n": "    uncharted_trace_stage(\"before-command-buffer-end\");\n    Check(current_cmdbuf.end());\n    uncharted_trace_stage(\"after-command-buffer-end\");\n",
        "    auto submit_result = instance.GetGraphicsQueue().submit(submit_info, info.fence);\n": "    uncharted_trace_stage(\"before-queue-submit\");\n    auto submit_result = instance.GetGraphicsQueue().submit(submit_info, info.fence);\n    uncharted_trace_stage(\"after-queue-submit\");\n",
        "    work_semaphore.Refresh();\n": "    uncharted_trace_stage(\"before-semaphore-refresh\");\n    work_semaphore.Refresh();\n    uncharted_trace_stage(\"after-semaphore-refresh\");\n",
        "    AllocateWorkerCommandBuffers();\n": "    uncharted_trace_stage(\"before-allocate-command-buffers\");\n    AllocateWorkerCommandBuffers();\n    uncharted_trace_stage(\"after-allocate-command-buffers\");\n",
    }
    for marker, replacement in stage_markers.items():
        if submit_function.count(marker) != 1:
            raise SystemExit(f"could not find unique submission stage {marker!r} in {path}")
        submit_function = submit_function.replace(marker, replacement, 1)
    source = source[:function_start] + submit_function + source[function_end:]
    for include in ("#include <cstdio>\n", "#include <cstdlib>\n"):
        if include not in source:
            source = include + source
    path.write_text(source, encoding="utf-8")


def patch_gpu_wait_site_trace(path: Path) -> None:
    """Record scheduler identity and the caller of waits near the stalled tick."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-wait-site]" in source:
        return
    marker = "    work_semaphore.Wait(tick);\n"
    replacement = """    static const u64 uncharted_wait_trace_target = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_GPU_TICK");
        return value && *value ? static_cast<u64>(std::strtoull(value, nullptr, 0)) : 0;
    }();
    if (uncharted_wait_trace_target != 0 &&
        tick + 4 >= uncharted_wait_trace_target && tick <= uncharted_wait_trace_target + 4) {
        std::fprintf(stderr,
                     "[uncharted-wait-site] scheduler=%p timeline=%p tick=%llu caller=%s:%u\\n",
                     static_cast<const void*>(this),
                     reinterpret_cast<void*>(static_cast<VkSemaphore>(work_semaphore.Handle())),
                     static_cast<unsigned long long>(tick), caller.file_name(), caller.line());
        std::fflush(stderr);
    }
    work_semaphore.Wait(tick);
"""
    if source.count(marker) != 1:
        raise SystemExit(f"could not find scheduler wait call in {path}")
    source = source.replace(marker, replacement, 1)
    if "#include <cstdio>\n" not in source:
        source = "#include <cstdio>\n" + source
    path.write_text(source, encoding="utf-8")


def patch_dense_arena_migration_trace(path: Path) -> None:
    """Trace bounded dense-buffer migrations and their GPU Finish barriers."""
    source = path.read_text(encoding="utf-8")
    # DenseArena and the incoming request both use half-open block ranges. Treat
    # touching endpoints as disjoint: merging adjacent arenas forces a full
    # backing-buffer copy and two queue drains for every streamed buffer.
    old_disjoint = "if (arena->end_block < start_block || arena->start_block > end_block) {"
    fixed_disjoint = "if (arena->end_block <= start_block || arena->start_block >= end_block) {"
    if old_disjoint in source:
        if source.count(old_disjoint) != 1:
            raise SystemExit(f"expected one dense-arena half-open range check in {path}")
        source = source.replace(old_disjoint, fixed_disjoint, 1)
    elif fixed_disjoint not in source:
        raise SystemExit(f"could not find dense-arena range check in {path}")

    if "[uncharted-dense-arena]" in source:
        old_index = '''    const u32 uncharted_dense_trace_index = uncharted_dense_trace_enabled && !selected.empty()
        ? uncharted_dense_trace_count.fetch_add(1, std::memory_order_relaxed)
        : std::numeric_limits<u32>::max();
    const bool uncharted_trace_this_migration =
        uncharted_dense_trace_enabled && uncharted_dense_trace_index < 256;'''
        new_index = '''    static const u64 uncharted_dense_trace_target = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_GPU_TICK");
        return value && *value ? static_cast<u64>(std::strtoull(value, nullptr, 0)) : 0;
    }();
    const u64 uncharted_dense_current_tick = scheduler.CurrentTick();
    const bool uncharted_dense_tick_window = uncharted_dense_trace_target == 0 ||
        (uncharted_dense_current_tick + 128 >= uncharted_dense_trace_target &&
         uncharted_dense_current_tick <= uncharted_dense_trace_target + 128);
    const u32 uncharted_dense_trace_index = uncharted_dense_trace_enabled &&
            uncharted_dense_tick_window && !selected.empty()
        ? uncharted_dense_trace_count.fetch_add(1, std::memory_order_relaxed)
        : std::numeric_limits<u32>::max();
    const bool uncharted_trace_this_migration =
        uncharted_dense_trace_enabled && uncharted_dense_trace_index < 256;'''
        if old_index in source:
            source = source.replace(old_index, new_index, 1)
        elif new_index not in source:
            raise SystemExit(f"could not update dense-arena trace window in {path}")
        path.write_text(source, encoding="utf-8")
        return

    function_start = source.index("const Buffer* BufferCache::GetDenseArena(u64 first_block, u64 last_block) {")
    function_end = source.index("\nvoid BufferCache::UpdateDenseBdaPageTable", function_start)
    function = source[function_start:function_end]

    migration_marker = """    new_arena->buffer = std::make_unique<Buffer>(
        instance, start_block << block_shift, range_bytes, MemoryType::DeviceLocal,
        fmt::format("Dense guest buffer {:#x}:{:#x}", start_block << block_shift, range_bytes));

    if (!selected.empty()) {
        // Preserve pending guest writes before migrating the device-local backing ranges.
"""
    migration_replacement = """    new_arena->buffer = std::make_unique<Buffer>(
        instance, start_block << block_shift, range_bytes, MemoryType::DeviceLocal,
        fmt::format("Dense guest buffer {:#x}:{:#x}", start_block << block_shift, range_bytes));

    static const bool uncharted_dense_trace_enabled = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_DENSE_ARENA");
        return value && *value && *value != '0';
    }();
    static std::atomic<u32> uncharted_dense_trace_count{};
    static const u64 uncharted_dense_trace_target = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_GPU_TICK");
        return value && *value ? static_cast<u64>(std::strtoull(value, nullptr, 0)) : 0;
    }();
    const u64 uncharted_dense_current_tick = scheduler.CurrentTick();
    const bool uncharted_dense_tick_window = uncharted_dense_trace_target == 0 ||
        (uncharted_dense_current_tick + 128 >= uncharted_dense_trace_target &&
         uncharted_dense_current_tick <= uncharted_dense_trace_target + 128);
    const u32 uncharted_dense_trace_index = uncharted_dense_trace_enabled &&
            uncharted_dense_tick_window && !selected.empty()
        ? uncharted_dense_trace_count.fetch_add(1, std::memory_order_relaxed)
        : std::numeric_limits<u32>::max();
    const bool uncharted_trace_this_migration =
        uncharted_dense_trace_enabled && uncharted_dense_trace_index < 256;
    if (!selected.empty()) {
        // Preserve pending guest writes before migrating the device-local backing ranges.
"""
    if function.count(migration_marker) != 1:
        raise SystemExit(f"could not find dense-arena migration setup in {path}")
    function = function.replace(migration_marker, migration_replacement, 1)

    marker = """        scheduler.Finish();

        // One ordinary VkBuffer now covers the whole connected guest range. Copying old
"""
    replacement = """        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u tick=%llu request=%#llx..%#llx "
                         "merged=%#llx..%#llx bytes=%llu selected=%zu first-finish=begin\\n",
                         uncharted_dense_trace_index + 1,
                         static_cast<unsigned long long>(scheduler.CurrentTick()),
                         static_cast<unsigned long long>(first_block << block_shift),
                         static_cast<unsigned long long>((last_block + 1) << block_shift),
                         static_cast<unsigned long long>(start_block << block_shift),
                         static_cast<unsigned long long>(end_block << block_shift),
                         static_cast<unsigned long long>(range_bytes), selected.size());
            for (const DenseArena* arena : selected) {
                std::fprintf(stderr,
                             "[uncharted-dense-arena] migration=%u old=%#llx..%#llx bytes=%llu\\n",
                             uncharted_dense_trace_index + 1,
                             static_cast<unsigned long long>(arena->start_block << block_shift),
                             static_cast<unsigned long long>(arena->end_block << block_shift),
                             static_cast<unsigned long long>(arena->buffer->SizeBytes()));
            }
            std::fflush(stderr);
        }
        scheduler.Finish();
        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u first-finish=end tick=%llu\\n",
                         uncharted_dense_trace_index + 1,
                         static_cast<unsigned long long>(scheduler.CurrentTick()));
            std::fflush(stderr);
        }

        // One ordinary VkBuffer now covers the whole connected guest range. Copying old
"""
    if function.count(marker) != 1:
        raise SystemExit(f"could not find the first dense-arena Finish barrier in {path}")
    function = function.replace(marker, replacement, 1)

    second_finish = """    if (!selected.empty()) {
        scheduler.Finish();
    }
"""
    second_replacement = """    if (!selected.empty()) {
        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u second-finish=begin tick=%llu\\n",
                         uncharted_dense_trace_index + 1,
                         static_cast<unsigned long long>(scheduler.CurrentTick()));
            std::fflush(stderr);
        }
        scheduler.Finish();
        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u second-finish=end tick=%llu\\n",
                         uncharted_dense_trace_index + 1,
                         static_cast<unsigned long long>(scheduler.CurrentTick()));
            std::fflush(stderr);
        }
    }
"""
    if function.count(second_finish) != 1:
        raise SystemExit(f"could not find the second dense-arena Finish barrier in {path}")
    function = function.replace(second_finish, second_replacement, 1)
    source = source[:function_start] + function + source[function_end:]
    if "#include <cstdio>\n" not in source:
        source = "#include <cstdio>\n" + source
    path.write_text(source, encoding="utf-8")


def patch_compute_bind_buffer_trace(path: Path) -> None:
    """Trace compute-stage descriptor addresses only near a selected GPU timeline tick."""
    source = path.read_text(encoding="utf-8")
    marker = "[uncharted-bind-buffer]"
    if marker in source:
        return
    obtain = '''                const auto [buffer, offset] = buffer_cache.ObtainBuffer(
                    vsharp.base_address, size, desc.is_written, desc.is_formatted);'''
    traced = '''                static const bool uncharted_bind_trace_enabled = [] {
                    const char* value = std::getenv("UNCHARTED_TRACE_BIND_BUFFERS");
                    return value && *value && *value != '0';
                }();
                static const u64 uncharted_bind_trace_target = [] {
                    const char* value = std::getenv("UNCHARTED_TRACE_GPU_TICK");
                    return value && *value ? static_cast<u64>(std::strtoull(value, nullptr, 0)) : 0;
                }();
                const u64 uncharted_bind_tick = scheduler.CurrentTick();
                const bool uncharted_bind_tick_window = uncharted_bind_trace_target != 0 &&
                    uncharted_bind_tick + 128 >= uncharted_bind_trace_target &&
                    uncharted_bind_tick <= uncharted_bind_trace_target + 128;
                static std::atomic<u32> uncharted_bind_trace_count{};
                if (uncharted_bind_trace_enabled && uncharted_bind_tick_window &&
                    stage.sw_stage == Shader::SwStage::Compute) {
                    const u32 uncharted_bind_index =
                        uncharted_bind_trace_count.fetch_add(1, std::memory_order_relaxed);
                    if (uncharted_bind_index < 256) {
                        std::fprintf(stderr,
                                     "[uncharted-bind-buffer] tick=%llu shader=%08x stage=%u "
                                     "binding=%u guest=%#llx raw_size=%u clamped_size=%llu "
                                     "written=%u formatted=%u\\n",
                                     static_cast<unsigned long long>(uncharted_bind_tick),
                                     static_cast<u32>(stage.pgm_hash),
                                     static_cast<u32>(stage.sw_stage), static_cast<u32>(binding.buffer),
                                     static_cast<unsigned long long>(vsharp.base_address),
                                     vsharp.GetSize(), static_cast<unsigned long long>(size),
                                     static_cast<unsigned>(desc.is_written),
                                     static_cast<unsigned>(desc.is_formatted));
                        std::fflush(stderr);
                    }
                }
''' + obtain
    if source.count(obtain) != 1:
        raise SystemExit(f"could not find the buffer binding call in {path}")
    source = source.replace(obtain, traced, 1)
    for include in ("#include <atomic>\n", "#include <cstdio>\n", "#include <cstdlib>\n"):
        if include not in source:
            source = include + source
    path.write_text(source, encoding="utf-8")


def patch_semaphore_wait_trace(path: Path) -> None:
    """Report timeline-semaphore waits that have not completed after two seconds."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-arm] semaphore wait stuck" in source:
        # Keep already-instrumented trees safe and idempotent as the diagnostic evolves.
        source = source.replace(
            '''        if (result == vk::Result::eErrorDeviceLost) {
            std::fprintf(stderr,
                         "[uncharted-arm] Device lost during semaphore wait (tick %llu)!\\n",
                         static_cast<unsigned long long>(tick));
            std::fflush(stderr);
            std::abort();
        }''',
            '''        if (result == vk::Result::eErrorDeviceLost) {
            std::fprintf(stderr,
                         "[uncharted-arm] Device lost during semaphore wait (tick %llu)!\\n",
                         static_cast<unsigned long long>(tick));
            std::fflush(stderr);
            std::abort();
        }''')
        source = source.replace(
            '''            const auto [counter_result, counter] =
                instance.GetDevice().getSemaphoreCounterValue(*semaphore);
            std::fprintf(stderr,
                         "[uncharted-arm] semaphore wait stuck: want tick %llu, counter %llu, "
                         "next %llu (%s)\\n",
                         static_cast<unsigned long long>(tick),
                         static_cast<unsigned long long>(counter),
                         static_cast<unsigned long long>(
                             current_tick.load(std::memory_order_relaxed)),
                         vk::to_string(result).c_str());''',
            '''            const auto [counter_result, counter] =
                instance.GetDevice().getSemaphoreCounterValue(*semaphore);
            if (counter_result == vk::Result::eSuccess) {
                std::fprintf(stderr,
                             "[uncharted-arm] semaphore wait stuck: want tick %llu, counter %llu, "
                             "next %llu (%s)\\n",
                             static_cast<unsigned long long>(tick),
                             static_cast<unsigned long long>(counter),
                             static_cast<unsigned long long>(
                                 current_tick.load(std::memory_order_relaxed)),
                             vk::to_string(result).c_str());
            } else {
                std::fprintf(stderr,
                             "[uncharted-arm] semaphore wait stuck: want tick %llu, counter unavailable "
                             "(%s), next %llu (%s)\\n",
                             static_cast<unsigned long long>(tick),
                             vk::to_string(counter_result).c_str(),
                             static_cast<unsigned long long>(
                                 current_tick.load(std::memory_order_relaxed)),
                             vk::to_string(result).c_str());
            }''')
        if "#include <cstdlib>" not in source:
            source = source.replace("#include <cstdio>\n", "#include <cstdio>\n#include <cstdlib>\n", 1)
        path.write_text(source, encoding="utf-8")
        return
    old = """    while (instance.GetDevice().waitSemaphores(&wait_info, WAIT_TIMEOUT) != vk::Result::eSuccess) {
    }
"""
    new = """    // Same unbounded wait, in two-second slices so a tick that is never signalled is reported.
    static std::atomic<u32> stuck_reports{0};
    for (;;) {
        const vk::Result result =
            instance.GetDevice().waitSemaphores(&wait_info, 2'000'000'000ull);
        if (result == vk::Result::eSuccess) {
            break;
        }
        if (result == vk::Result::eErrorDeviceLost) {
            std::fprintf(stderr,
                         "[uncharted-arm] Device lost during semaphore wait (tick %llu)!\\n",
                         static_cast<unsigned long long>(tick));
            std::fflush(stderr);
            std::abort();
        }
        if (result != vk::Result::eTimeout) {
            ASSERT_MSG(result == vk::Result::eTimeout,
                       "Failed to wait for master semaphore tick {}: {}",
                       static_cast<unsigned long long>(tick), vk::to_string(result));
        }
        if (stuck_reports.fetch_add(1, std::memory_order_relaxed) < 16) {
            const auto [counter_result, counter] =
                instance.GetDevice().getSemaphoreCounterValue(*semaphore);
            if (counter_result == vk::Result::eSuccess) {
                std::fprintf(stderr,
                             "[uncharted-arm] semaphore wait stuck: want tick %llu, counter %llu, "
                             "next %llu (%s)\\n",
                             static_cast<unsigned long long>(tick),
                             static_cast<unsigned long long>(counter),
                             static_cast<unsigned long long>(
                                 current_tick.load(std::memory_order_relaxed)),
                             vk::to_string(result).c_str());
            } else {
                std::fprintf(stderr,
                             "[uncharted-arm] semaphore wait stuck: want tick %llu, counter unavailable "
                             "(%s), next %llu (%s)\\n",
                             static_cast<unsigned long long>(tick),
                             vk::to_string(counter_result).c_str(),
                             static_cast<unsigned long long>(
                                 current_tick.load(std::memory_order_relaxed)),
                             vk::to_string(result).c_str());
            }
            std::fflush(stderr);
        }
    }
"""
    if source.count(old) != 1:
        raise SystemExit(f"could not find the timeline semaphore wait loop in {path}")
    source = source.replace(old, new, 1)
    include = "#include <limits>\n"
    if source.count(include) != 1:
        raise SystemExit(f"could not find the include block in {path}")
    source = source.replace(include, "#include <atomic>\n#include <cstdio>\n#include <cstdlib>\n" + include, 1)
    path.write_text(source, encoding="utf-8")


def patch_info_nested_srt(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    if "parent_flat_slot" in source:
        return
    old_struct = """    struct FlatUserDataRead {
        u32 sgpr_base;
        u32 dword_offset;
        u16 flat_offset;
    };"""
    new_struct = """    struct FlatUserDataRead {
        u32 sgpr_base;
        u32 dword_offset;
        u16 flat_offset;
        u16 parent_flat_slot{0xFFFF};
    };"""
    if source.count(old_struct) != 1:
        raise SystemExit(f"could not find FlatUserDataRead struct in {path}")
    source = source.replace(old_struct, new_struct, 1)

    old_refresh = """        for (const auto& read : flat_user_data_reads) {
            if (read.flat_offset < flattened_ud_buf.size()) {
                flattened_ud_buf[read.flat_offset] = ReadUdReg<u32>(read.sgpr_base,
                                                                     read.dword_offset);
            }
        }"""
    new_refresh = """        for (const auto& read : flat_user_data_reads) {
            if (read.flat_offset >= flattened_ud_buf.size()) {
                continue;
            }
            if (read.parent_flat_slot == 0xFFFF) {
                flattened_ud_buf[read.flat_offset] = ReadUdReg<u32>(read.sgpr_base,
                                                                     read.dword_offset);
            } else {
                if (read.parent_flat_slot + 1 < flattened_ud_buf.size()) {
                    const u64 lo = flattened_ud_buf[read.parent_flat_slot];
                    const u64 hi = flattened_ud_buf[read.parent_flat_slot + 1];
                    const VAddr base_address = (lo | (hi << 32)) & 0xFFFFFFFFFFFFULL;
                    const u64 byte_offset = u64(read.dword_offset) * sizeof(u32);
                    u32 data = 0;
                    if (base_address != 0 &&
                        base_address <= std::numeric_limits<VAddr>::max() - byte_offset) {
                        if (!Core::Memory::Instance()->CopySparseMemory(
                                base_address + byte_offset, reinterpret_cast<u8*>(&data),
                                sizeof(u32))) {
                            data = 0;
                        }
                    }
                    flattened_ud_buf[read.flat_offset] = data;
                }
            }
        }"""
    if source.count(old_refresh) != 1:
        raise SystemExit(f"could not find RefreshFlatBuf loop in {path}")
    source = source.replace(old_refresh, new_refresh, 1)
    path.write_text(source, encoding="utf-8")


def patch_submit_wait_log(path: Path) -> None:
    """UNCHARTED_TRACE_SUBMITS=1: log every timeline submit with its wait list (diagnostic)."""
    source = path.read_text(encoding="utf-8")
    if "[uncharted-submit-log]" in source:
        return
    marker = "    const u64 signal_value = work_semaphore.NextTick();\n"
    if source.count(marker) != 1:
        raise RuntimeError(f"submit tick marker not unique in {path}")
    insert = marker + """    static const bool uncharted_submit_log = std::getenv("UNCHARTED_TRACE_SUBMITS") != nullptr;
    if (uncharted_submit_log) {
        std::fprintf(stderr, "[uncharted-submit-log] tick=%llu waits=%u",
                     static_cast<unsigned long long>(signal_value), info.num_wait_semas);
        for (u32 wait_index = 0; wait_index < info.num_wait_semas; ++wait_index) {
            const VkSemaphore wait_handle = static_cast<VkSemaphore>(info.wait_semas[wait_index]);
            const bool self = wait_handle == static_cast<VkSemaphore>(work_semaphore.Handle());
            std::fprintf(stderr, " [%s sem=%p value=%llu]", self ? "self" : "other",
                         static_cast<void*>(wait_handle),
                         static_cast<unsigned long long>(info.wait_ticks[wait_index]));
        }
        std::fprintf(stderr, "\\n");
        std::fflush(stderr);
    }
"""
    source = source.replace(marker, insert, 1)
    path.write_text(source, encoding="utf-8")


def _replace_once(path: Path, old: str, new: str, what: str) -> None:
    source = path.read_text(encoding="utf-8")
    if source.count(old) != 1:
        raise SystemExit(f"could not find {what} in {path} (found {source.count(old)} matches)")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_fault_signal_unblock(path: Path) -> None:
    """Unblock SIGSEGV/SIGBUS before a guest-fault recovery siglongjmp (the handler runs blocked)."""
    source = path.read_text(encoding="utf-8")
    if "pthread_sigmask(SIG_UNBLOCK, &fault_signals, nullptr);" in source:
        return
    old = r'''extern "C" int gow3gpu_handle_fault(void* ucontext, void* address) {
    if (runtime_fault_recover) {
        sigjmp_buf* recover = runtime_fault_recover;
        runtime_fault_recover = nullptr;
        siglongjmp(*recover, 1);
    }'''
    new = r'''#ifndef _WIN32
#include <pthread.h>
#include <csignal>
#endif
extern "C" int gow3gpu_handle_fault(void* ucontext, void* address) {
    if (runtime_fault_recover) {
        sigjmp_buf* recover = runtime_fault_recover;
        runtime_fault_recover = nullptr;
#ifndef _WIN32
        // The fault signal is blocked while its handler runs (the runtime installs it without
        // SA_NODEFER), and siglongjmp skips the sigreturn that restores the mask. The recovery
        // points use sigsetjmp(..., 0), so nothing else restores it: unblock it here, or the
        // next fault on this thread is never delivered.
        sigset_t fault_signals;
        sigemptyset(&fault_signals);
        sigaddset(&fault_signals, SIGSEGV);
        sigaddset(&fault_signals, SIGBUS);
        pthread_sigmask(SIG_UNBLOCK, &fault_signals, nullptr);
#endif
        siglongjmp(*recover, 1);
    }'''
    _replace_once(path, old, new, "gow3gpu_handle_fault recovery block")


def patch_semaphore_device_loss(path: Path) -> None:
    """Do not store failed counter queries; report device loss once; one diagnostic per stuck wait."""
    source = path.read_text(encoding="utf-8")
    if "ReportSemaphoreFailure" in source:
        return
    if '#include "common/thread.h"' not in source:
        _replace_once(path, '#include "common/assert.h"\n',
                      '#include "common/assert.h"\n#include "common/thread.h"\n',
                      "common/assert.h include")
    source = path.read_text(encoding="utf-8")
    start = source.find("void Semaphore::Refresh() {")
    end = source.find("} // namespace Vulkan")
    if start < 0 or end < 0 or end < start:
        raise SystemExit(f"could not find Semaphore::Refresh/Wait block in {path}")
    body = r'''// Reports a failed semaphore query once per process (device loss is the usual cause).
static void ReportSemaphoreFailure(vk::Result result, const char* where) {
    static std::atomic<bool> reported{false};
    if (reported.exchange(true, std::memory_order_relaxed)) {
        return;
    }
    std::fprintf(stderr, "[uncharted-arm] timeline semaphore %s failed: %s%s\n", where,
                 vk::to_string(result).c_str(),
                 result == vk::Result::eErrorDeviceLost ? " (device lost)" : "");
    std::fflush(stderr);
}

void Semaphore::Refresh() {
    u64 this_tick{};
    u64 counter{};
    do {
        this_tick = gpu_tick.load(std::memory_order_acquire);
        auto [counter_result, cntr] = instance.GetDevice().getSemaphoreCounterValue(*semaphore);
        if (counter_result != vk::Result::eSuccess) {
            // A failed query carries no counter: keep the tick as it is.
            ReportSemaphoreFailure(counter_result, "counter query");
            return;
        }
        counter = cntr;
        if (counter < this_tick) {
            return;
        }
    } while (!gpu_tick.compare_exchange_weak(this_tick, counter, std::memory_order_release,
                                             std::memory_order_relaxed));
}

void Semaphore::Wait(u64 tick) {
    // No need to wait if the GPU is ahead of the tick
    if (IsFree(tick)) {
        return;
    }
    // Update the GPU tick and try again
    Refresh();
    if (IsFree(tick)) {
        return;
    }

    // If none of the above is hit, fallback to a regular wait
    const vk::SemaphoreWaitInfo wait_info = {
        .semaphoreCount = 1,
        .pSemaphores = &semaphore.get(),
        .pValues = &tick,
    };

    // Same unbounded wait, in two-second slices. After 15 slices (30 s) without counter progress
    // one diagnostic line is printed for this wait; the wait goes on until the tick completes or
    // the device is lost.
    constexpr u32 STUCK_SLICES = 15;
    static std::atomic<u32> stuck_reports{0};
    u64 last_counter = 0;
    u32 idle_slices = 0;
    for (;;) {
        const vk::Result result =
            instance.GetDevice().waitSemaphores(&wait_info, 2'000'000'000ull);
        if (result == vk::Result::eSuccess) {
            break;
        }
        if (result == vk::Result::eErrorDeviceLost) {
            ReportSemaphoreFailure(result, "wait");
            std::fprintf(stderr,
                         "[uncharted-arm] Device lost during semaphore wait (tick %llu)!\n",
                         static_cast<unsigned long long>(tick));
            std::fflush(stderr);
            std::abort();
        }
        ASSERT_MSG(result == vk::Result::eTimeout,
                   "Failed to wait for master semaphore tick {}: {}",
                   static_cast<unsigned long long>(tick), vk::to_string(result));
        const auto [counter_result, counter] =
            instance.GetDevice().getSemaphoreCounterValue(*semaphore);
        if (counter_result == vk::Result::eSuccess && counter != last_counter) {
            last_counter = counter;
            idle_slices = 0;
            continue;
        }
        if (++idle_slices == STUCK_SLICES &&
            stuck_reports.fetch_add(1, std::memory_order_relaxed) < 16) {
            const std::string counter_text =
                counter_result == vk::Result::eSuccess
                    ? std::to_string(static_cast<unsigned long long>(counter))
                    : std::string("unavailable");
            std::fprintf(stderr,
                         "[uncharted-arm] semaphore wait stuck: thread %s wants tick %llu, "
                         "counter %s, next %llu, no progress for %u s (still waiting)\n",
                         Common::GetCurrentThreadName().c_str(),
                         static_cast<unsigned long long>(tick), counter_text.c_str(),
                         static_cast<unsigned long long>(
                             current_tick.load(std::memory_order_relaxed)),
                         STUCK_SLICES * 2);
            std::fflush(stderr);
        }
    }
    Refresh();
}

'''
    path.write_text(source[:start] + body + source[end:], encoding="utf-8")


def patch_dense_arena_retire(path: Path) -> None:
    """Retire migrated dense arenas until the GPU reaches the tick current at migration."""
    source = path.read_text(encoding="utf-8")
    if "uncharted-arm: retired dense arenas" in source:
        return
    old = """    if (!selected.empty()) {
        dense_arenas.erase(
            std::remove_if(dense_arenas.begin(), dense_arenas.end(), [&](const auto& arena) {
                return std::ranges::find(selected, arena.get()) != selected.end();
            }),
            dense_arenas.end());
    }
"""
    new = """    if (!selected.empty()) {
        // uncharted-arm: retired dense arenas. The draw being recorded may still hold their
        // VkBuffer handles (BindResources), so they are destroyed only once the GPU has reached
        // the tick current now, through the scheduler's deferred-operation queue.
        std::vector<std::unique_ptr<DenseArena>> retired;
        for (auto& arena : dense_arenas) {
            if (std::ranges::find(selected, arena.get()) != selected.end()) {
                retired.push_back(std::move(arena));
            }
        }
        std::erase_if(dense_arenas, [](const auto& arena) { return !arena; });
        scheduler.DeferOperation([retired = std::move(retired)]() {});
    }
"""
    _replace_once(path, old, new, "dense arena erase block")


def patch_dma_sync_trace(path: Path) -> None:
    """UNCHARTED_TRACE_DMA=1: report SynchronizeDmaBuffers calls that take over 50 ms."""
    source = path.read_text(encoding="utf-8")
    if "struct DmaSyncTrace" in source:
        return
    old = """void BufferCache::SynchronizeDmaBuffers() {
    if (!instance.SupportsSparseBufferResidency()) {
        for (const auto& arena : dense_arenas) {
            VAddr address = arena->start_block << block_shift;
            u64 remaining = (arena->end_block - arena->start_block) << block_shift;
            constexpr u64 MaxChunk = (u64{std::numeric_limits<u32>::max()} / MIN_BLOCK_SIZE) *
                                     MIN_BLOCK_SIZE;
            while (remaining != 0) {
                const u32 chunk = static_cast<u32>(std::min(remaining, MaxChunk));
                SynchronizeMemory(arena->buffer.get(), address, chunk, false, false);
                address += chunk;
                remaining -= chunk;
            }
        }
        return;
    }
    for (const auto& range : resident_ranges) {
        const u64 page = range.start >> (arena_page_bits - block_shift);
        const VAddr device_addr = range.start << block_shift;
        const u64 size = (range.end - range.start) << block_shift;
        SynchronizeMemory(address_space[page], device_addr, size, false, false);
    }
}
"""
    new = r"""namespace {
// uncharted-arm: UNCHARTED_TRACE_DMA=1 prints each SynchronizeDmaBuffers call over 50 ms.
// Off by default: the guard costs one static bool read per call.
struct DmaSyncTrace {
    static bool Enabled() {
        static const bool enabled = [] {
            const char* value = std::getenv("UNCHARTED_TRACE_DMA");
            return value && *value && *value != '0';
        }();
        return enabled;
    }
    const bool on = Enabled();
    const std::chrono::steady_clock::time_point start =
        on ? std::chrono::steady_clock::now() : std::chrono::steady_clock::time_point{};
    size_t arenas = 0;
    u64 uploaded_bytes = 0;
    ~DmaSyncTrace() {
        if (!on) {
            return;
        }
        const auto elapsed = std::chrono::steady_clock::now() - start;
        if (elapsed > std::chrono::milliseconds(50)) {
            std::fprintf(stderr,
                         "[uncharted-dma] SynchronizeDmaBuffers took %.1f ms: arenas=%zu "
                         "cpu_modified_bytes=%llu\n",
                         std::chrono::duration<double, std::milli>(elapsed).count(), arenas,
                         static_cast<unsigned long long>(uploaded_bytes));
            std::fflush(stderr);
        }
    }
};
} // namespace

void BufferCache::SynchronizeDmaBuffers() {
    DmaSyncTrace trace;
    if (!instance.SupportsSparseBufferResidency()) {
        trace.arenas = dense_arenas.size();
        for (const auto& arena : dense_arenas) {
            VAddr address = arena->start_block << block_shift;
            u64 remaining = (arena->end_block - arena->start_block) << block_shift;
            constexpr u64 MaxChunk = (u64{std::numeric_limits<u32>::max()} / MIN_BLOCK_SIZE) *
                                     MIN_BLOCK_SIZE;
            while (remaining != 0) {
                const u32 chunk = static_cast<u32>(std::min(remaining, MaxChunk));
                if (SynchronizeMemory(arena->buffer.get(), address, chunk, false, false)) {
                    trace.uploaded_bytes += chunk;
                }
                address += chunk;
                remaining -= chunk;
            }
        }
        return;
    }
    for (const auto& range : resident_ranges) {
        const u64 page = range.start >> (arena_page_bits - block_shift);
        const VAddr device_addr = range.start << block_shift;
        const u64 size = (range.end - range.start) << block_shift;
        ++trace.arenas;
        if (SynchronizeMemory(address_space[page], device_addr, size, false, false)) {
            trace.uploaded_bytes += size;
        }
    }
}
"""
    _replace_once(path, old, new, "SynchronizeDmaBuffers body")


def patch_regmem_clock_sampling(path: Path) -> None:
    """Read the steady clock once per 1024 WaitRegMem polls instead of on every poll."""
    source = path.read_text(encoding="utf-8")
    if "static thread_local u32 polls = 0;" in source:
        return
    old = """                        static u32 reports = 0;
                        const auto now = std::chrono::steady_clock::now();
"""
    new = """                        static u32 reports = 0;
                        // The loop spins on the GPU thread: read the clock once per 1024 polls.
                        // Other polls see now == wait_start, which never passes the 2 s test.
                        static thread_local u32 polls = 0;
                        const auto now = (++polls & 1023u) == 0
                                             ? std::chrono::steady_clock::now()
                                             : wait_start;
"""
    _replace_once(path, old, new, "WaitRegMem per-poll clock read")


def patch_texture_readback_outside_lock(cache_path: Path, header_path: Path) -> None:
    """Write retired readback bytes to guest memory outside readback_mutex (FlushRetiredBacking)."""
    header = header_path.read_text(encoding="utf-8")
    if "FlushRetiredBacking" in header:
        return
    _replace_once(
        header_path,
        "    std::mutex readback_mutex;\n    std::atomic<bool> has_pending_readbacks{false};\n",
        """    std::mutex readback_mutex;
    std::atomic<bool> has_pending_readbacks{false};
    // uncharted-arm: retired readbacks whose bytes still have to reach guest memory. Filled
    // under readback_mutex; written by FlushRetiredBacking outside it.
    struct RetiredBacking {
        VAddr address;
        std::vector<u8> bytes;
        bool watched;
    };
    std::vector<RetiredBacking> retired_backing; // guarded by readback_mutex
    std::atomic<bool> has_retired_backing{false};
    void FlushRetiredBacking();
""",
        "readback mutex members",
    )
    source = cache_path.read_text(encoding="utf-8")
    _replace_once(
        cache_path,
        "void TextureCache::RetireReadbacks() {\n",
        r"""// uncharted-arm: a guest write can fault back into ResolveReadbacks, which takes
// readback_mutex. Retired bytes are therefore written here, with no lock held. The
// thread_local guard stops a nested flush from the same thread; the watch update runs after
// the write, as before.
void TextureCache::FlushRetiredBacking() {
    static thread_local bool flushing = false;
    if (flushing || !has_retired_backing.load(std::memory_order_acquire)) {
        return;
    }
    flushing = true;
    std::vector<RetiredBacking> writes;
    {
        std::scoped_lock lock{readback_mutex};
        writes.swap(retired_backing);
    }
    for (const auto& write : writes) {
        Core::Memory::Instance()->TryWriteBacking(write.address, write.bytes.data(),
                                                  write.bytes.size());
    }
    {
        std::scoped_lock lock{readback_mutex};
        for (const auto& write : writes) {
            if (write.watched) WatchReadback<false>(write.address, write.bytes.size());
        }
        has_retired_backing.store(!retired_backing.empty(), std::memory_order_release);
    }
    flushing = false;
}

void TextureCache::RetireReadbacks() {
""",
        "RetireReadbacks definition",
    )
    _replace_once(
        cache_path,
        """            if (entry.valid) {
                entry.payload.Invalidate();
                Core::Memory::Instance()->TryWriteBacking(entry.address,
                    entry.payload.mapped, entry.size);
                if (entry.watched) WatchReadback<false>(entry.address, entry.size);
                ++readbacks_completed;
            }
""",
        """            if (entry.valid) {
                entry.payload.Invalidate();
                // Copied while the staging buffer is still alive; written by FlushRetiredBacking.
                const auto* src = static_cast<const u8*>(entry.payload.mapped);
                retired_backing.push_back({entry.address, std::vector<u8>(src, src + entry.size),
                                           static_cast<bool>(entry.watched)});
                has_retired_backing.store(true, std::memory_order_release);
                ++readbacks_completed;
            }
""",
        "RetireReadbacks lambda body",
    )
    _replace_once(
        cache_path,
        "    if (!deferred_readbacks || !has_pending_readbacks.load(std::memory_order_acquire)) return false;\n",
        "    FlushRetiredBacking();\n"
        "    if (!deferred_readbacks || !has_pending_readbacks.load(std::memory_order_acquire)) return false;\n",
        "ResolveReadbacks early-out",
    )
    _replace_once(
        cache_path,
        "        scheduler.WaitHostCopies();\n        std::scoped_lock readback_lock{readback_mutex};\n",
        "        FlushRetiredBacking();\n"
        "        scheduler.WaitHostCopies();\n        std::scoped_lock readback_lock{readback_mutex};\n",
        "ProcessDownloadImages lock prologue",
    )
    _replace_once(
        cache_path,
        """                    scheduler.Finish();
                    copy->staging.Invalidate();
                    Core::Memory::Instance()->TryWriteBacking(
                        copy->guest_address, copy->staging.mapped, copy->size);
""",
        """                    scheduler.Finish();
                    copy->staging.Invalidate();
                    const auto* src = static_cast<const u8*>(copy->staging.mapped);
                    retired_backing.push_back({copy->guest_address,
                                               std::vector<u8>(src, src + copy->size), false});
                    has_retired_backing.store(true, std::memory_order_release);
""",
        "ProcessDownloadImages direct write",
    )
    _replace_once(
        cache_path,
        """        RetireReadbacks();
    }
}
""",
        """        RetireReadbacks();
    }
    FlushRetiredBacking();
}
""",
        "TextureCache destructor",
    )


EOP_SOURCE_HEADER_OLD = "void gow3gpu_notify_host_gnm_eop(void);\n"
EOP_SOURCE_HEADER_NEW = EOP_SOURCE_HEADER_OLD + """/* ABI-additive EOP source channel (optional export, resolved with dlsym by the host). With a
 * callback registered, each graphics end-of-pipe reports source 0x40 (GfxEop) and each compute
 * ReleaseMem reports its pipe id (0..6, the Compute<N> equeue id). The host then fires only the
 * matching guest event. Without a callback the legacy all-events notify is used and compute
 * completions are not forwarded. */
typedef void (*Gow3GpuEopSourceCallback)(void *user, uint32_t source_id);
int gow3gpu_set_eop_source_callback(Gow3GpuEopSourceCallback callback, void *user);
void gow3gpu_notify_host_gfx_eop(void);
void gow3gpu_notify_host_compute_release(uint32_t pipe_id);
"""

EOP_SOURCE_SHIM_OLD = """    api.notify_gnm_eop(api.user_context);
}
"""
EOP_SOURCE_SHIM_NEW = EOP_SOURCE_SHIM_OLD + """
/* EOP source channel: see the declarations in gow3gpu.h. */
static std::mutex g_eop_source_mutex;
static Gow3GpuEopSourceCallback g_eop_source_callback;
static void *g_eop_source_user;

static bool GetEopSourceCallback(Gow3GpuEopSourceCallback *callback, void **user) {
    std::scoped_lock lock{g_eop_source_mutex};
    *callback = g_eop_source_callback;
    *user = g_eop_source_user;
    return *callback != nullptr;
}

int gow3gpu_set_eop_source_callback(Gow3GpuEopSourceCallback callback, void *user) {
    std::scoped_lock lock{g_eop_source_mutex};
    g_eop_source_callback = callback;
    g_eop_source_user = user;
    return 0;
}

void gow3gpu_notify_host_gfx_eop(void) {
    Gow3GpuEopSourceCallback callback = nullptr;
    void *user = nullptr;
    if (!GetEopSourceCallback(&callback, &user)) {
        gow3gpu_notify_host_gnm_eop();
        return;
    }
    callback(user, 0x40u); /* GfxEop */
}

void gow3gpu_notify_host_compute_release(uint32_t pipe_id) {
    Gow3GpuEopSourceCallback callback = nullptr;
    void *user = nullptr;
    if (GetEopSourceCallback(&callback, &user)) callback(user, pipe_id);
}
"""

EOP_SOURCE_LIVERPOOL_GFX_OLD = "            gow3gpu_notify_host_gnm_eop();\n"
EOP_SOURCE_LIVERPOOL_GFX_NEW = "            gow3gpu_notify_host_gfx_eop();\n"
EOP_SOURCE_LIVERPOOL_COMPUTE_OLD = (
    "                    Platform::IrqC::Instance()->Signal(static_cast<Platform::InterruptId>(pipe_id));\n"
)
EOP_SOURCE_LIVERPOOL_COMPUTE_NEW = EOP_SOURCE_LIVERPOOL_COMPUTE_OLD + (
    "                    gow3gpu_notify_host_compute_release(static_cast<uint32_t>(pipe_id));\n"
)


def patch_eop_source_channel(root: Path) -> None:
    """Report graphics EOP (0x40) and compute ReleaseMem (pipe id) to the host with a source id.

    Reference (shadPS4 liverpool.cpp ReleaseMem, gnmdriver.cpp sceGnmAddEqEvent): compute
    completion raises Compute<pipe_id>RelMem and each equeue id fires only its own event.
    The host registers gow3gpu_set_eop_source_callback (optional); without it the legacy path
    stays in effect.
    """
    header = root / "gow3gpu.h"
    shim = root / "shim/gow3gpu_runtime.cpp"
    liverpool = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    header_text = header.read_text(encoding="utf-8")
    if "gow3gpu_set_eop_source_callback" not in header_text:
        _replace_once(header, EOP_SOURCE_HEADER_OLD, EOP_SOURCE_HEADER_NEW, "EOP notify declaration")
    shim_text = shim.read_text(encoding="utf-8")
    if "gow3gpu_set_eop_source_callback" not in shim_text:
        _replace_once(shim, EOP_SOURCE_SHIM_OLD, EOP_SOURCE_SHIM_NEW, "gnm EOP notify definition")
    liverpool_text = liverpool.read_text(encoding="utf-8")
    if "gow3gpu_notify_host_gfx_eop" not in liverpool_text:
        _replace_once(liverpool, EOP_SOURCE_LIVERPOOL_GFX_OLD, EOP_SOURCE_LIVERPOOL_GFX_NEW,
                      "graphics EOP host notify")
    liverpool_text = liverpool.read_text(encoding="utf-8")
    if "gow3gpu_notify_host_compute_release" not in liverpool_text:
        _replace_once(liverpool, EOP_SOURCE_LIVERPOOL_COMPUTE_OLD, EOP_SOURCE_LIVERPOOL_COMPUTE_NEW,
                      "compute ReleaseMem interrupt")


TICK_WORK_HEADER = r'''// uncharted-arm diagnostic, opt-in with UNCHARTED_TRACE_TICK_WORK=1. Remembers the GPU work of
// each timeline submission, keyed by its signal tick, with the wait list and the vkQueueSubmit
// result (recorded after the submit callback and the submit). With UNCHARTED_TRACE_SUBMIT_FENCE=1
// each submission also owns a fence. Inert when unset.
#pragma once

#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <deque>
#include <mutex>
#include <string>
#include <utility>
#include <vector>

namespace UnchartedTickWork {

struct Entry {
    const char* kind;
    uint64_t key;
    uint64_t key2;
    uint32_t x;
    uint32_t y;
    uint32_t z;
};

struct Wait {
    void* semaphore;
    uint64_t value;
};

struct Submission {
    uint64_t tick;
    std::vector<Entry> entries; // work recorded since the previous submission
    uint64_t dropped;
    void* signal_semaphore;
    void* command_buffer;
    void* fence;       // VkFence, or nullptr unless UNCHARTED_TRACE_SUBMIT_FENCE=1
    int submit_result; // VkResult of vkQueueSubmit
    std::vector<Wait> waits;
};

inline bool Enabled() {
    static const bool enabled = std::getenv("UNCHARTED_TRACE_TICK_WORK") != nullptr;
    return enabled;
}

inline bool FenceEnabled() {
    static const bool enabled = std::getenv("UNCHARTED_TRACE_SUBMIT_FENCE") != nullptr;
    return enabled && Enabled();
}

inline bool WatchEnabled() {
    static const bool enabled = std::getenv("UNCHARTED_WATCH_1578") != nullptr;
    return enabled;
}

struct State {
    std::mutex lock;
    std::vector<Entry> pending;
    uint64_t pending_dropped = 0;
    std::deque<Submission> ring;
};

inline State& GetState() {
    static State state;
    return state;
}

// Records one unit of work (draw, dispatch, copy) into the submission that is being built.
inline void Record(const char* kind, uint64_t key, uint64_t key2, uint32_t x, uint32_t y,
                   uint32_t z) {
    if (!Enabled()) {
        return;
    }
    auto& state = GetState();
    std::scoped_lock lk{state.lock};
    if (state.pending.size() >= 16384) {
        ++state.pending_dropped;
        return;
    }
    state.pending.push_back(Entry{kind, key, key2, x, y, z});
}

// Called after vkQueueSubmit for the submission that took `tick`. The records made since the
// previous submission, including those of the submit callback, belong to it.
inline void CommitSubmission(uint64_t tick, void* signal_semaphore, void* command_buffer,
                             void* fence, int submit_result, std::vector<Wait> waits) {
    if (!Enabled()) {
        return;
    }
    auto& state = GetState();
    std::scoped_lock lk{state.lock};
    size_t watched = 0;
    if (WatchEnabled()) {
        for (const auto& e : state.pending) {
            if (std::strncmp(e.kind, "watch", 5) == 0) {
                ++watched;
            }
        }
        if (watched) {
            std::fprintf(stderr, "[uncharted-watch-1578] committed tick=%llu watched_writes=%zu\n",
                         static_cast<unsigned long long>(tick), watched);
            std::fflush(stderr);
        }
    }
    state.ring.push_back(Submission{tick, std::move(state.pending), state.pending_dropped,
                                    signal_semaphore, command_buffer, fence, submit_result,
                                    std::move(waits)});
    state.pending.clear();
    state.pending_dropped = 0;
    while (state.ring.size() > 64) {
        state.ring.pop_front();
    }
}

// Prints (first 200) and records any guest write that covers the watched label 0x1578000.
inline void Watch(const char* kind, uint64_t address, uint64_t size, uint64_t value) {
    if (!WatchEnabled()) {
        return;
    }
    constexpr uint64_t watched = 0x1578000ull;
    if (address > watched || address + size <= watched) {
        return;
    }
    static std::atomic<uint32_t> hits{0};
    const uint32_t hit = hits.fetch_add(1);
    if (hit < 200) {
        std::fprintf(stderr,
                     "[uncharted-watch-1578] write kind=%s addr=0x%llx size=%llu value=0x%llx hit=%u\n",
                     kind, static_cast<unsigned long long>(address),
                     static_cast<unsigned long long>(size), static_cast<unsigned long long>(value),
                     hit);
        std::fflush(stderr);
    }
    Record(kind, address, value, static_cast<uint32_t>(size), 0, 0);
}

// Prints the work of one submission grouped by identity. The caller holds the state lock.
inline void PrintEntries(const Submission& sub) {
    struct Group {
        std::string kind;
        uint64_t key;
        uint64_t key2;
        uint32_t x;
        uint32_t y;
        uint32_t z;
        uint64_t count;
    };
    std::vector<Group> groups;
    for (const auto& e : sub.entries) {
        Group* found = nullptr;
        for (auto& g : groups) {
            if (g.key == e.key && g.key2 == e.key2 && g.x == e.x && g.y == e.y && g.z == e.z &&
                g.kind == e.kind) {
                found = &g;
                break;
            }
        }
        if (found) {
            ++found->count;
        } else {
            groups.push_back(Group{e.kind, e.key, e.key2, e.x, e.y, e.z, 1});
        }
    }
    std::fprintf(stderr, "  records=%zu groups=%zu dropped=%llu\n", sub.entries.size(),
                 groups.size(), static_cast<unsigned long long>(sub.dropped));
    size_t printed = 0;
    for (const auto& g : groups) {
        if (printed++ >= 160) {
            std::fprintf(stderr, "  ... more groups not shown\n");
            break;
        }
        std::fprintf(stderr, "  x%llu %s key=%016llx key2=%016llx dims=%u,%u,%u\n",
                     static_cast<unsigned long long>(g.count), g.kind.c_str(),
                     static_cast<unsigned long long>(g.key), static_cast<unsigned long long>(g.key2),
                     g.x, g.y, g.z);
    }
}

// Called by a waiter that has been stuck for a while on the timeline `waited_semaphore`. Reports
// the FIRST outstanding tick (counter + 1): its signal, its real waits and their values, its
// vkQueueSubmit result, its fence status (fence_status maps a VkFence to a VkResult), and its
// records. `wanted` is the tick the waiter needs.
template <typename FenceStatus>
inline void ReportFirstOutstanding(void* waited_semaphore, bool counter_known, uint64_t counter,
                                   uint64_t wanted, FenceStatus&& fence_status) {
    if (!Enabled()) {
        return;
    }
    auto& state = GetState();
    std::scoped_lock lk{state.lock};
    const uint64_t first = counter + 1;
    if (counter_known) {
        std::fprintf(stderr,
                     "[uncharted-tick-work] stuck wait: wanted=%llu counter=%llu first_outstanding=%llu "
                     "recorded_not_submitted=%zu\n",
                     static_cast<unsigned long long>(wanted),
                     static_cast<unsigned long long>(counter),
                     static_cast<unsigned long long>(first), state.pending.size());
    } else {
        std::fprintf(stderr,
                     "[uncharted-tick-work] stuck wait: wanted=%llu counter=unknown "
                     "recorded_not_submitted=%zu\n",
                     static_cast<unsigned long long>(wanted), state.pending.size());
    }
    std::fprintf(stderr, "[uncharted-tick-work] ring holds");
    for (const auto& sub : state.ring) {
        std::fprintf(stderr, " %llu%s", static_cast<unsigned long long>(sub.tick),
                     sub.signal_semaphore == waited_semaphore ? "" : "(other-sem)");
    }
    std::fprintf(stderr, "\n");
    const Submission* first_sub = nullptr;
    const Submission* wanted_sub = nullptr;
    for (const auto& sub : state.ring) {
        if (sub.tick == first) {
            first_sub = &sub;
        }
        if (sub.tick == wanted) {
            wanted_sub = &sub;
        }
    }
    if (!counter_known) {
        std::fprintf(stderr, "[uncharted-tick-work] counter query failed: first outstanding unknown\n");
    } else if (!first_sub) {
        std::fprintf(stderr,
                     "[uncharted-tick-work] first outstanding tick %llu is not in the ring "
                     "(it keeps the last 64 submissions)\n",
                     static_cast<unsigned long long>(first));
    } else {
        const bool on_waited = first_sub->signal_semaphore == waited_semaphore;
        std::fprintf(stderr,
                     "[uncharted-tick-work] FIRST OUTSTANDING tick=%llu signal_sem=%p "
                     "command_buffer=%p submit_result=%d waited_timeline_is_this=%d\n",
                     static_cast<unsigned long long>(first), first_sub->signal_semaphore,
                     first_sub->command_buffer, first_sub->submit_result, on_waited ? 1 : 0);
        for (size_t i = 0; i < first_sub->waits.size(); ++i) {
            const auto& w = first_sub->waits[i];
            std::fprintf(stderr, "  wait[%zu] sem=%p value=%llu%s\n", i, w.semaphore,
                         static_cast<unsigned long long>(w.value),
                         w.semaphore == first_sub->signal_semaphore ? " (self timeline)" : "");
        }
        if (first_sub->waits.empty()) {
            std::fprintf(stderr, "  waits: none\n");
        }
        if (first_sub->fence) {
            const int status = fence_status(first_sub->fence);
            std::fprintf(stderr, "  fence=%p status=%s\n", first_sub->fence,
                         status == 0 ? "signalled" : status == 1 ? "not-ready" : "error");
            if (status == 0 && counter < first) {
                std::fprintf(stderr,
                             "  SIGNAL PROPAGATION: fence signalled, timeline counter %llu has not "
                             "reached tick %llu\n",
                             static_cast<unsigned long long>(counter),
                             static_cast<unsigned long long>(first));
            } else if (status != 0) {
                std::fprintf(stderr, "  BOTH PENDING: fence not signalled at counter %llu\n",
                             static_cast<unsigned long long>(counter));
            }
        } else {
            std::fprintf(stderr, "  fence not traced (set UNCHARTED_TRACE_SUBMIT_FENCE=1)\n");
        }
        PrintEntries(*first_sub);
    }
    if (wanted_sub && wanted_sub != first_sub) {
        std::fprintf(stderr,
                     "[uncharted-tick-work] wanted tick=%llu: waits=%zu submit_result=%d records=%zu\n",
                     static_cast<unsigned long long>(wanted), wanted_sub->waits.size(),
                     wanted_sub->submit_result, wanted_sub->entries.size());
    }
    std::fflush(stderr);
}

} // namespace UnchartedTickWork
'''


def patch_tick_work_trace(root: Path) -> None:
    """Opt-in UNCHARTED_TRACE_TICK_WORK=1: per-tick ring of recorded GPU work (draws, dispatches,
    copies) that is dumped for the ticks around a stuck timeline wait. Inert when unset."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_tick_work.h"
    if not header.exists() or header.read_text(encoding="utf-8") != TICK_WORK_HEADER:
        header.write_text(TICK_WORK_HEADER, encoding="utf-8")
    include = '#include "video_core/renderer_vulkan/vk_tick_work.h"\n'
    edits = {
        renderer / "vk_rasterizer.cpp": [
            (
                "    scheduler.Record([=](vk::CommandBuffer cmdbuf) {\n"
                "        cmdbuf.bindPipeline(vk::PipelineBindPoint::eCompute, handle);\n"
                "        cmdbuf.dispatch(dim_x, dim_y, dim_z);",
                '    UnchartedTickWork::Record("dispatch", cs.pgm_hash, 0, dim_x, dim_y, dim_z);\n'
                "    scheduler.Record([=](vk::CommandBuffer cmdbuf) {\n"
                "        cmdbuf.bindPipeline(vk::PipelineBindPoint::eCompute, handle);\n"
                "        cmdbuf.dispatch(dim_x, dim_y, dim_z);",
                "direct dispatch record",
            ),
            (
                "    scheduler.Record([=](vk::CommandBuffer cmdbuf) {\n"
                "        cmdbuf.bindPipeline(vk::PipelineBindPoint::eCompute, handle);\n"
                "        cmdbuf.dispatchIndirect(args, args_offset);",
                '    UnchartedTickWork::Record("dispatch_indirect", pipeline->GetStage(Shader::SwStage::Compute).pgm_hash, 0, 0, 0, 0);\n'
                "    scheduler.Record([=](vk::CommandBuffer cmdbuf) {\n"
                "        cmdbuf.bindPipeline(vk::PipelineBindPoint::eCompute, handle);\n"
                "        cmdbuf.dispatchIndirect(args, args_offset);",
                "indirect dispatch record",
            ),
            (
                "    const u32 first_instance = instance_offset;\n    scheduler.Record(",
                "    const u32 first_instance = instance_offset;\n"
                "    UnchartedTickWork::Record(\"draw\",\n"
                "        pipeline->GetStages()[u32(Shader::SwStage::Fragment)]\n"
                "            ? pipeline->GetStages()[u32(Shader::SwStage::Fragment)]->pgm_hash\n"
                "            : 0,\n"
                "        vs_info.pgm_hash, num_indices, num_instances, u32(is_indexed));\n"
                "    scheduler.Record(",
                "draw record",
            ),
        ],
        renderer / "vk_runtime.cpp": [
            (
                "    scheduler.Record([src_handle = src->Handle(), dst_handle = dst->Handle(),\n",
                "    {\n"
                "        uint64_t uncharted_bytes = 0;\n"
                "        for (const auto& copy : copies) {\n"
                "            uncharted_bytes += copy.size;\n"
                "        }\n"
                "        UnchartedTickWork::Record(\"copy\", uncharted_bytes, 0,\n"
                "                                  u32(copies.size()), 0, 0);\n"
                "    }\n"
                "    scheduler.Record([src_handle = src->Handle(), dst_handle = dst->Handle(),\n",
                "buffer copy record",
            ),
        ],
    }
    for path, pairs in edits.items():
        source = path.read_text(encoding="utf-8")
        if include not in source:
            first = source.index("#include ")
            source = source[:first] + include + source[first:]
        for old, new, what in pairs:
            if new in source:
                continue
            if source.count(old) != 1:
                raise SystemExit(f"could not find {what} in {path} (found {source.count(old)})")
            source = source.replace(old, new, 1)
        path.write_text(source, encoding="utf-8")


def patch_label_write_trace(root: Path) -> None:
    """Opt-in UNCHARTED_TRACE_TICK_WORK=1: record guest label writes (EOP fence labels and
    WRITE_DATA) into the tick-work ring so that a stalled tick shows which label it writes."""
    path = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    include = '#include "video_core/renderer_vulkan/vk_tick_work.h"\n'
    source = path.read_text(encoding="utf-8")
    if include not in source:
        first = source.index("#include ")
        source = source[:first] + include + source[first:]
    pairs = [
        (
            "            Gow3WriteLog::Note(guest_address, &data, num_bytes, Gow3WriteLog::Fence);\n",
            '            UnchartedTickWork::Record("eop_label", guest_address, num_bytes, 0, 0, 0);\n'
            "            Gow3WriteLog::Note(guest_address, &data, num_bytes, Gow3WriteLog::Fence);\n",
            "EOP label write",
        ),
        (
            "    Gow3WriteLog::Note(guest_address, write_data->data, size, Gow3WriteLog::WriteData);\n",
            '    UnchartedTickWork::Record("write_data", guest_address, size, 0, 0, 0);\n'
            "    Gow3WriteLog::Note(guest_address, write_data->data, size, Gow3WriteLog::WriteData);\n",
            "WRITE_DATA label write",
        ),
    ]
    for old, new, what in pairs:
        if new in source:
            continue
        if source.count(old) != 1:
            raise SystemExit(f"could not find {what} in {path} (found {source.count(old)})")
        source = source.replace(old, new, 1)
    path.write_text(source, encoding="utf-8")


def patch_label_watch(root: Path) -> None:
    """Opt-in UNCHARTED_WATCH_1578=1: print guest writes that cover the label 0x1578000 (EOP
    fence labels and WRITE_DATA), with value and the tick they are committed to."""
    path = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    source = path.read_text(encoding="utf-8")
    pairs = [
        (
            '            UnchartedTickWork::Record("eop_label", guest_address, num_bytes, 0, 0, 0);\n',
            '            UnchartedTickWork::Record("eop_label", guest_address, num_bytes, 0, 0, 0);\n'
            '            {\n'
            '                uint64_t uncharted_watch_value = 0;\n'
            '                std::memcpy(&uncharted_watch_value, &data, num_bytes < 8 ? num_bytes : 8);\n'
            '                UnchartedTickWork::Watch("watch_eop", guest_address, num_bytes,\n'
            '                                         uncharted_watch_value);\n'
            '            }\n',
            "watch EOP label",
        ),
        (
            '    UnchartedTickWork::Record("write_data", guest_address, size, 0, 0, 0);\n',
            '    UnchartedTickWork::Record("write_data", guest_address, size, 0, 0, 0);\n'
            '    {\n'
            '        uint64_t uncharted_watch_value = 0;\n'
            '        std::memcpy(&uncharted_watch_value, write_data->data, size < 8 ? size : 8);\n'
            '        UnchartedTickWork::Watch("watch_write_data", guest_address, size,\n'
            '                                 uncharted_watch_value);\n'
            '    }\n',
            "watch WRITE_DATA label",
        ),
    ]
    for old, new, what in pairs:
        if new in source:
            continue
        if source.count(old) != 1:
            raise SystemExit(f"could not find {what} in {path} (found {source.count(old)})")
        source = source.replace(old, new, 1)
    path.write_text(source, encoding="utf-8")


def patch_gnm_completion_counters(root: Path) -> None:
    """Opt-in UNCHARTED_GNM_TRACE=1: cumulative counts of graphics EOP label writes, GfxEop IRQ
    deliveries and ReleaseMem executions, printed every 120 EOP labels. Diagnostic only."""
    path = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    source = path.read_text(encoding="utf-8")
    if "UnchartedCompletionCount" in source:
        return
    helper = r"""// uncharted-arm diagnostic (UNCHARTED_GNM_TRACE=1): cumulative completion counts.
static void UnchartedCompletionCount(int kind) {
    static const bool on = std::getenv("UNCHARTED_GNM_TRACE") != nullptr;
    if (!on) {
        return;
    }
    static std::atomic<uint64_t> labels{0}, irqs{0}, release_mems{0};
    if (kind == 0) {
        const uint64_t n = labels.fetch_add(1) + 1;
        if (n % 120 == 0) {
            std::fprintf(stderr,
                         "[gnm-counters] eop_labels=%llu gfx_eop_irqs=%llu release_mems=%llu\n",
                         static_cast<unsigned long long>(n),
                         static_cast<unsigned long long>(irqs.load()),
                         static_cast<unsigned long long>(release_mems.load()));
            std::fflush(stderr);
        }
    } else if (kind == 1) {
        irqs.fetch_add(1);
    } else {
        release_mems.fetch_add(1);
    }
}

"""
    anchor = "void SignalEop(const PM4CmdEventWriteEop& eop) {\n"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find SignalEop in {path}")
    source = source.replace(anchor, helper + anchor, 1)
    pairs = [
        ('            UnchartedTickWork::Record("eop_label", guest_address, num_bytes, 0, 0, 0);\n',
         '            UnchartedCompletionCount(0);\n            UnchartedTickWork::Record("eop_label", guest_address, num_bytes, 0, 0, 0);\n',
         "EOP label counter"),
        ("        [] {\n            Platform::IrqC::Instance()->Signal(Platform::InterruptId::GfxEop);\n",
         "        [] {\n            UnchartedCompletionCount(1);\n            Platform::IrqC::Instance()->Signal(Platform::InterruptId::GfxEop);\n",
         "GfxEop IRQ counter"),
        ("            const auto* release_mem = reinterpret_cast<const PM4CmdReleaseMem*>(header);\n",
         "            UnchartedCompletionCount(2);\n            const auto* release_mem = reinterpret_cast<const PM4CmdReleaseMem*>(header);\n",
         "ReleaseMem counter"),
    ]
    for old, new, what in pairs:
        # The eop_label record also appears in the in-order path; count only the SignalEop one,
        # which is the first occurrence.
        if source.count(old) < 1 or (what != "EOP label counter" and source.count(old) != 1):
            raise SystemExit(f"could not find {what} site in {path} (found {source.count(old)})")
        source = source.replace(old, new, 1)
    path.write_text(source, encoding="utf-8")


def patch_page_manager_host_granularity(path: Path) -> None:
    """Tie the namespace-level PM_PAGE_* constants to the tracker granularity.

    PageManager::Impl resolves PM_PAGE_* to the PageManager class members, which already follow
    TRACKER_PAGE_BITS (16 KiB on Apple arm64, see region_definitions.h). The file-scope 4 KiB
    copies stay visible to the namespace-scope derived classes (UffdImpl, SignalImpl), so they
    are set to the tracker values too: no 4 KiB assumption survives in this file.
    """
    source = path.read_text(encoding="utf-8")
    new = "constexpr size_t PM_PAGE_SIZE = TRACKER_BYTES_PER_PAGE;\nconstexpr size_t PM_PAGE_BITS = TRACKER_PAGE_BITS;"
    if new in source:
        return
    old = "constexpr size_t PM_PAGE_SIZE = 4_KB;\nconstexpr size_t PM_PAGE_BITS = 12;"
    _replace_once(path, old, new, "file-scope PM_PAGE_SIZE/PM_PAGE_BITS constants")


def patch_fault_repeat_guard(path: Path) -> None:
    """Log and unprotect a host page that keeps faulting (a handled fault re-executes the store).

    A store that faults on a protected host page whose tracked sub-range does not cover the
    faulting address is reported as handled and re-executed; if nothing unprotects the page the
    thread spins forever. After 1000 consecutive faults of one thread on one host page, log once
    and unprotect the page (again every 1000 faults), so the bug shows up as a log line.
    """
    source = path.read_text(encoding="utf-8")
    if "FaultRepeatLimit" in source:
        return
    old = r'''        if (Common::IsWriteError(context)) {
            Gow3Stats::Timer timer{Gow3Stats::t_write_faults};
            return rasterizer->OnWriteFault(addr, is_gpu_thread);
        } else {
            Gow3Stats::read_faults.fetch_add(1, std::memory_order_relaxed);
            Gow3Stats::Timer timer{Gow3Stats::t_read_faults};
            return rasterizer->ReadMemory(addr, 8, is_gpu_thread);
        }
        return false;
    }'''
    new = r'''        // gow3: repeat-fault guard. A handled fault re-executes the store, so a store that keeps
        // faulting on one host page without the protection changing spins forever. After
        // FaultRepeatLimit consecutive faults of this thread on one host page: log once, then
        // unprotect the page (again every FaultRepeatLimit faults) so the store completes.
        constexpr u32 FaultRepeatLimit = 1000;
        thread_local u64 repeat_page = ~u64{0};
        thread_local u32 repeat_count = 0;
        const u64 fault_page = addr >> PM_PAGE_BITS;
        repeat_count = fault_page == repeat_page ? repeat_count + 1 : 1;
        repeat_page = fault_page;
        bool handled;
        if (Common::IsWriteError(context)) {
            Gow3Stats::Timer timer{Gow3Stats::t_write_faults};
            handled = rasterizer->OnWriteFault(addr, is_gpu_thread);
        } else {
            Gow3Stats::read_faults.fetch_add(1, std::memory_order_relaxed);
            Gow3Stats::Timer timer{Gow3Stats::t_read_faults};
            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);
        }
        if (handled && repeat_count >= FaultRepeatLimit &&
            (repeat_count - FaultRepeatLimit) % FaultRepeatLimit == 0) {
            if (repeat_count == FaultRepeatLimit) {
                LOG_ERROR(Render,
                          "gow3 fault loop: {} consecutive faults on host page {:#x} (fault "
                          "address {:#x}, host page size {:#x}, write={}, handled={}); "
                          "unprotecting the page",
                          repeat_count, fault_page << PM_PAGE_BITS, addr, PM_PAGE_SIZE,
                          Common::IsWriteError(context), handled);
            }
            Core::Memory::Instance()->GetAddressSpace().Protect(
                fault_page << PM_PAGE_BITS, PM_PAGE_SIZE, Core::MemoryPermission::ReadWrite);
        }
        return handled;
    }'''
    _replace_once(path, old, new, "GuestFaultSignalHandler dispatch")


SKIP_CS_HEADER = r'''// uncharted-arm diagnostic, opt-in with UNCHARTED_SKIP_CS=<hex key>[,<hex key>]. A direct compute
// dispatch whose shader pgm_hash matches a key is not issued; the first five skips are logged.
// Inert when unset. Evidence only: never enable by default.
#pragma once
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>

namespace UnchartedSkipCs {

inline bool Skip(uint64_t key) {
    struct Keys {
        uint64_t value[16];
        int count;
    };
    static const Keys keys = [] {
        Keys parsed{};
        const char* p = std::getenv("UNCHARTED_SKIP_CS");
        while (p && *p) {
            char* end = nullptr;
            const unsigned long long v = std::strtoull(p, &end, 16);
            if (end != p && parsed.count < 16) {
                parsed.value[parsed.count++] = v;
            }
            p = end != p ? end : p + 1;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return parsed;
    }();
    for (int i = 0; i < keys.count; ++i) {
        if (keys.value[i] == key) {
            static std::atomic<int> logged{0};
            const int n = logged.fetch_add(1);
            if (n < 5) {
                std::fprintf(stderr, "[uncharted-skip-cs] skipped compute dispatch key=%016llx (#%d)\n",
                             static_cast<unsigned long long>(key), n + 1);
                std::fflush(stderr);
            }
            return true;
        }
    }
    return false;
}

} // namespace UnchartedSkipCs
'''


def patch_skip_cs(root: Path) -> None:
    """Opt-in UNCHARTED_SKIP_CS=<hex key>[,...]: do not issue direct compute dispatches whose
    shader pgm_hash matches, to test whether a stalled tick depends on that dispatch. Evidence
    only. Inert when unset. Idempotent."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_skip_cs.h"
    if not header.exists() or header.read_text(encoding="utf-8") != SKIP_CS_HEADER:
        header.write_text(SKIP_CS_HEADER, encoding="utf-8")
    path = renderer / "vk_rasterizer.cpp"
    include = '#include "video_core/renderer_vulkan/vk_skip_cs.h"\n'
    anchor = "    const u32 dim_x = cs_program.dim_x, dim_y = cs_program.dim_y, dim_z = cs_program.dim_z;\n"
    gate = (
        "    if (UnchartedSkipCs::Skip(cs.pgm_hash)) {\n"
        "        ResetBindings(true);\n"
        "        scheduler.KickRecording();\n"
        "        return;\n"
        "    }\n"
    )
    source = path.read_text(encoding="utf-8")
    if include not in source:
        first = source.index("#include ")
        source = source[:first] + include + source[first:]
    if gate not in source:
        if source.count(anchor) != 1:
            raise SystemExit(f"could not find dispatch anchor in {path} (found {source.count(anchor)})")
        source = source.replace(anchor, anchor + gate, 1)
    path.write_text(source, encoding="utf-8")


def _patch_once_marked(path: Path, marker: str, old: str, new: str, what: str) -> None:
    """Replace one unique block unless `marker` (text only the patched code has) is present."""
    source = path.read_text(encoding="utf-8")
    if marker in source:
        return
    if source.count(old) != 1:
        raise SystemExit(f"could not find {what} in {path} (found {source.count(old)} matches)")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_workgroup_split_analysis(root: Path) -> None:
    """UNCHARTED_WORKGROUP_SPLIT (ported from the PC port's WorkgroupSplit): runtime-info
    struct with the indirect flag, WorkgroupSplit(), the split profile flag and the
    eligibility pass (cs_split_eligible). Idempotent."""
    runtime_info = root / "shadps4/shader_recompiler/runtime_info.h"
    _patch_once_marked(
        runtime_info, "#include <cstdlib>", "#include <algorithm>\n",
        "#include <algorithm>\n#include <cstdlib>\n", "algorithm include",
    )
    _patch_once_marked(
        runtime_info, "WorkgroupSplitEnabled()",
        r'''struct HwComputeRuntimeInfo {
    u32 shared_memory_size;
    std::array<u32, 3> workgroup_size;
    std::array<bool, 3> tgid_enable;

    bool operator==(const HwComputeRuntimeInfo& other) const noexcept {
        return workgroup_size == other.workgroup_size && tgid_enable == other.tgid_enable;
    }
};
''',
        r'''struct HwComputeRuntimeInfo {
    u32 shared_memory_size;
    std::array<u32, 3> workgroup_size;
    std::array<bool, 3> tgid_enable;
    /// Dispatched indirectly (the workgroup count is in GPU memory): never split.
    bool indirect{};

    bool operator==(const HwComputeRuntimeInfo& other) const noexcept {
        return workgroup_size == other.workgroup_size && tgid_enable == other.tgid_enable &&
               indirect == other.indirect;
    }
};

/// UNCHARTED_WORKGROUP_SPLIT: off by default (did not help on the ARM64 test build); =1 enables it.
inline bool WorkgroupSplitEnabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_WORKGROUP_SPLIT");
        return env && env[0] == '1';
    }();
    return enabled;
}

/// Ported from the PC port (WorkgroupSplit): how many workgroups of 256 threads one guest
/// workgroup runs as (1 = unchanged). Upstream reason: a 1024-thread workgroup at 64 registers
/// per thread needs a whole SM register file on NVIDIA, and the scheduler rejects it under load
/// (device lost); 256 threads always fit. Only one-dimensional workgroups of shaders that share
/// nothing between their threads (`eligible`), dispatched directly, are split.
inline u32 WorkgroupSplit(bool eligible, const HwComputeRuntimeInfo& cs) {
    constexpr u32 SplitSize = 256;
    const u32 x = cs.workgroup_size[0];
    if (!eligible || !WorkgroupSplitEnabled() || cs.indirect || cs.workgroup_size[1] != 1 ||
        cs.workgroup_size[2] != 1 || x <= SplitSize || x % SplitSize != 0) {
        return 1;
    }
    return x / SplitSize;
}
''',
        "HwComputeRuntimeInfo struct",
    )
    _patch_once_marked(
        root / "shadps4/shader_recompiler/info.h", "cs_split_eligible{};",
        "    bool uses_dma{};\n",
        "    bool uses_dma{};\n"
        "    /// UNCHARTED_WORKGROUP_SPLIT: a compute shader whose workgroups may run as smaller ones\n"
        "    /// (no shared memory, no barriers, no workgroup index); see WorkgroupSplit.\n"
        "    bool cs_split_eligible{};\n",
        "InfoPersistent uses_dma field",
    )
    _patch_once_marked(
        root / "shadps4/shader_recompiler/profile.h", "split_large_workgroups{};",
        "    bool needs_lds_barriers{};\n",
        "    /// UNCHARTED_WORKGROUP_SPLIT: compute workgroups above 256 threads may run as 256.\n"
        "    bool split_large_workgroups{};\n"
        "    bool needs_lds_barriers{};\n",
        "Profile needs_lds_barriers field",
    )
    _patch_once_marked(
        root / "shadps4/shader_recompiler/ir/passes/shader_info_collection_pass.cpp",
        "info.cs_split_eligible = !shares;",
        "    if (!EmulatorSettings.IsDirectMemoryAccessEnabled()) {\n        info.uses_dma = false;\n",
        r'''    // UNCHARTED_WORKGROUP_SPLIT: workgroups that share nothing between their threads may run as
    // smaller ones. Upstream checks shared memory, scratch, workgroup index and Barrier; the ARM
    // IR also has WorkgroupMemoryBarrier, which is checked here too.
    if (info.sw_stage == SwStage::Compute && profile.split_large_workgroups) {
        bool shares = info.shared_types != IR::Type::Void || info.shared_memory_scratch_size != 0 ||
                      info.loads.GetAny(IR::Attribute::WorkgroupIndex);
        for (const auto& buffer : info.buffers) {
            shares |= buffer.buffer_type == BufferType::SharedMemory;
        }
        for (IR::Block* const block : program.post_order_blocks) {
            for (IR::Inst& inst : block->Instructions()) {
                shares |= inst.GetOpcode() == IR::Opcode::Barrier ||
                          inst.GetOpcode() == IR::Opcode::WorkgroupMemoryBarrier;
            }
        }
        info.cs_split_eligible = !shares;
    }

    if (!EmulatorSettings.IsDirectMemoryAccessEnabled()) {
        info.uses_dma = false;
''',
        "collection pass DMA guard",
    )


def patch_workgroup_split_spirv(root: Path) -> None:
    """UNCHARTED_WORKGROUP_SPLIT: SPIR-V side of WorkgroupSplit: LocalSize divided by the split,
    WorkgroupId / LocalInvocationId / LocalInvocationIndex remapped, one log line per compiled
    split module. Idempotent."""
    ctx_header = root / "shadps4/shader_recompiler/backend/spirv/spirv_emit_context.h"
    _patch_once_marked(
        ctx_header, "u32 workgroup_split{1};", "    Id local_invocation_index{};\n",
        "    Id local_invocation_index{};\n"
        "    /// UNCHARTED_WORKGROUP_SPLIT: guest workgroups per host workgroup in X (1 = not split).\n"
        "    u32 workgroup_split{1};\n",
        "EmitContext local_invocation_index member",
    )
    ctx_source = root / "shadps4/shader_recompiler/backend/spirv/spirv_emit_context.cpp"
    _patch_once_marked(
        ctx_source, "#include <cstdio>", "#include <boost/container/static_vector.hpp>\n",
        "#include <cstdio>\n#include <boost/container/static_vector.hpp>\n", "static_vector include",
    )
    _patch_once_marked(
        ctx_source, "workgroup split: cs %016llx",
        "    case SwStage::Compute:\n"
        "        if (info.loads.GetAny(IR::Attribute::WorkgroupIndex) ||\n"
        "            info.loads.GetAny(IR::Attribute::WorkgroupId)) {\n",
        r'''    case SwStage::Compute:
        workgroup_split = Shader::WorkgroupSplit(info.cs_split_eligible, runtime_info.hw.cs);
        if (workgroup_split > 1) {
            const auto& local = runtime_info.hw.cs.workgroup_size;
            std::fprintf(stderr,
                         "[uncharted-arm] workgroup split: cs %016llx local %ux%ux%u split %u\n",
                         static_cast<unsigned long long>(info.pgm_hash), local[0], local[1],
                         local[2], workgroup_split);
            std::fflush(stderr);
        }
        if (info.loads.GetAny(IR::Attribute::WorkgroupIndex) ||
            info.loads.GetAny(IR::Attribute::WorkgroupId) ||
            (workgroup_split > 1 && (info.loads.GetAny(IR::Attribute::LocalInvocationId) ||
                                     info.loads.Get(IR::Attribute::LocalInvocationIndex)))) {
''',
        "compute case workgroup_id definition",
    )
    _patch_once_marked(
        root / "shadps4/shader_recompiler/backend/spirv/emit_spirv.cpp",
        "workgroup_size[0] / ctx.workgroup_split",
        "        ctx.AddExecutionMode(main, spv::ExecutionMode::LocalSize, workgroup_size[0],\n"
        "                             workgroup_size[1], workgroup_size[2]);\n",
        "        ctx.AddExecutionMode(main, spv::ExecutionMode::LocalSize,\n"
        "                             workgroup_size[0] / ctx.workgroup_split, workgroup_size[1],\n"
        "                             workgroup_size[2]);\n",
        "compute LocalSize",
    )
    getset = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    _patch_once_marked(
        getset, "static Id SplitLocalInvocation(",
        "Id EmitGetAttributeU32(EmitContext& ctx, IR::Attribute attr, u32 comp) {\n",
        r'''// UNCHARTED_WORKGROUP_SPLIT (WorkgroupSplit): the guest invocation is the host one plus the
// host workgroup's position within its guest workgroup.
static Id SplitLocalInvocation(EmitContext& ctx, Id host_x) {
    const u32 host_size = ctx.runtime_info.hw.cs.workgroup_size[0] / ctx.workgroup_split;
    const Id group =
        ctx.OpCompositeExtract(ctx.U32[1], ctx.OpLoad(ctx.U32[3], ctx.workgroup_id), 0);
    const Id part = ctx.OpUMod(ctx.U32[1], group, ctx.ConstU32(ctx.workgroup_split));
    return ctx.OpIAdd(ctx.U32[1], ctx.OpIMul(ctx.U32[1], part, ctx.ConstU32(host_size)), host_x);
}

Id EmitGetAttributeU32(EmitContext& ctx, IR::Attribute attr, u32 comp) {
''',
        "EmitGetAttributeU32 definition",
    )
    _patch_once_marked(
        getset, "SplitLocalInvocation(ctx, index)",
        "    case IR::Attribute::WorkgroupId:\n"
        "        return ctx.OpCompositeExtract(ctx.U32[1], ctx.OpLoad(ctx.U32[3], ctx.workgroup_id), comp);\n"
        "    case IR::Attribute::LocalInvocationId:\n"
        "        return ctx.OpCompositeExtract(ctx.U32[1], ctx.OpLoad(ctx.U32[3], ctx.local_invocation_id),\n"
        "                                      comp);\n"
        "    case IR::Attribute::LocalInvocationIndex:\n"
        "        return ctx.OpLoad(ctx.U32[1], ctx.local_invocation_index);\n",
        r'''    case IR::Attribute::WorkgroupId: {
        const Id id =
            ctx.OpCompositeExtract(ctx.U32[1], ctx.OpLoad(ctx.U32[3], ctx.workgroup_id), comp);
        // UNCHARTED_WORKGROUP_SPLIT: guest workgroup = host workgroup / split.
        if (ctx.workgroup_split > 1 && comp == 0) {
            return ctx.OpUDiv(ctx.U32[1], id, ctx.ConstU32(ctx.workgroup_split));
        }
        return id;
    }
    case IR::Attribute::LocalInvocationId: {
        const Id id = ctx.OpCompositeExtract(
            ctx.U32[1], ctx.OpLoad(ctx.U32[3], ctx.local_invocation_id), comp);
        if (ctx.workgroup_split > 1 && comp == 0) {
            return SplitLocalInvocation(ctx, id);
        }
        return id;
    }
    case IR::Attribute::LocalInvocationIndex: {
        const Id index = ctx.OpLoad(ctx.U32[1], ctx.local_invocation_index);
        // One-dimensional when split: the index is the X invocation.
        return ctx.workgroup_split > 1 ? SplitLocalInvocation(ctx, index) : index;
    }
''',
        "WorkgroupId / LocalInvocation cases",
    )


def patch_workgroup_split_pipeline(root: Path) -> None:
    """UNCHARTED_WORKGROUP_SPLIT: indirect flag in the compute runtime info and selection,
    GetComputePipeline(indirect), the split profile flag, and the cache versions (the shader
    binary version carries the split, the meta and pipeline key versions carry the Info layout).
    Idempotent."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    cache_header = renderer / "vk_pipeline_cache.h"
    _patch_once_marked(
        cache_header, "GetComputePipeline(bool indirect = false)",
        "    const ComputePipeline* GetComputePipeline();\n",
        "    /// indirect: the workgroup count is in GPU memory (compiled without WorkgroupSplit).\n"
        "    const ComputePipeline* GetComputePipeline(bool indirect = false);\n",
        "GetComputePipeline declaration",
    )
    _patch_once_marked(
        cache_header, "bool indirect_dispatch{};",
        "    bool compilation_pending = false;\n",
        "    bool compilation_pending = false;\n"
        "    bool indirect_dispatch{}; ///< UNCHARTED_WORKGROUP_SPLIT: compute workgroup count in GPU memory\n",
        "PipelineSelection compilation_pending field",
    )
    cache = renderer / "vk_pipeline_cache.cpp"
    _patch_once_marked(
        cache, "split_large_workgroups = Shader::WorkgroupSplitEnabled()",
        "        .needs_lds_barriers = instance.GetDriverID() == vk::DriverId::eNvidiaProprietary ||\n",
        "        // UNCHARTED_WORKGROUP_SPLIT (WorkgroupSplit): default on; =0 disables it.\n"
        "        .split_large_workgroups = Shader::WorkgroupSplitEnabled(),\n"
        "        .needs_lds_barriers = instance.GetDriverID() == vk::DriverId::eNvidiaProprietary ||\n",
        "Profile needs_lds_barriers initializer",
    )
    _patch_once_marked(
        cache, "info.hw.cs.indirect = sel.indirect_dispatch;",
        "        info.hw.cs.shared_memory_size = cs_pgm.SharedMemSize();\n",
        "        info.hw.cs.shared_memory_size = cs_pgm.SharedMemSize();\n"
        "        info.hw.cs.indirect = sel.indirect_dispatch;\n",
        "compute runtime info shared_memory_size",
    )
    _patch_once_marked(
        cache, "PipelineCache::GetComputePipeline(bool indirect)",
        "const ComputePipeline* PipelineCache::GetComputePipeline() {\n",
        "const ComputePipeline* PipelineCache::GetComputePipeline(bool indirect) {\n"
        "    // UNCHARTED_WORKGROUP_SPLIT: indirect dispatches are compiled unsplit.\n"
        "    sel.indirect_dispatch = indirect;\n",
        "GetComputePipeline definition",
    )
    serialization = renderer / "vk_pipeline_serialization.cpp"
    _patch_once_marked(
        serialization, "WorkgroupSplitEnabled() ? 100u : 0u",
        "    return use_precise_math ? (use_exact_degamma ? 14u : 13u)\n"
        "                            : (use_exact_degamma ? 12u : 11u);\n",
        "    const u32 base = use_precise_math ? (use_exact_degamma ? 14u : 13u)\n"
        "                                      : (use_exact_degamma ? 12u : 11u);\n"
        "    // UNCHARTED_WORKGROUP_SPLIT: split and unsplit modules are never reused for each other.\n"
        "    return base + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);\n",
        "ShaderBinaryVersion return",
    )
    _patch_once_marked(
        serialization, "ShaderMetaVersion = 9u;",
        "static constexpr u32 ShaderMetaVersion = 8u; // gow3: ARM64 flattened user-data read metadata\n",
        "static constexpr u32 ShaderMetaVersion = 9u; // gow3: ARM64 flattened user-data read metadata;\n"
        "                                              // 9: InfoPersistent::cs_split_eligible\n",
        "ShaderMetaVersion",
    )
    _patch_once_marked(
        serialization, "PipelineKeyVersion = 7u;",
        "static constexpr u32 PipelineKeyVersion = 6u; // gow3: ARM64 flattened user-data read metadata\n",
        "static constexpr u32 PipelineKeyVersion = 7u; // gow3: ARM64 flattened user-data read metadata;\n"
        "                                               // 7: Info layout (cs_split_eligible)\n",
        "PipelineKeyVersion",
    )


def patch_workgroup_split_dispatch(path: Path) -> None:
    """UNCHARTED_WORKGROUP_SPLIT: direct dispatch multiplies the X group count by the split;
    indirect dispatch selects the unsplit pipeline. Idempotent. Runs after patch_skip_cs, whose
    gate follows the dispatch line this replaces."""
    _patch_once_marked(
        path, "const u32 workgroup_split = Shader::WorkgroupSplit(cs.cs_split_eligible, hw_cs);",
        "    const u32 dim_x = cs_program.dim_x, dim_y = cs_program.dim_y, dim_z = cs_program.dim_z;\n",
        "    // UNCHARTED_WORKGROUP_SPLIT (WorkgroupSplit): that many times the workgroups in X.\n"
        "    Shader::HwComputeRuntimeInfo hw_cs{};\n"
        "    hw_cs.workgroup_size = {cs_program.num_thread_x.full, cs_program.num_thread_y.full,\n"
        "                            cs_program.num_thread_z.full};\n"
        "    const u32 workgroup_split = Shader::WorkgroupSplit(cs.cs_split_eligible, hw_cs);\n"
        "    const u32 dim_x = cs_program.dim_x * workgroup_split, dim_y = cs_program.dim_y,\n"
        "              dim_z = cs_program.dim_z;\n",
        "direct dispatch group counts",
    )
    _patch_once_marked(
        path, "pipeline_cache.GetComputePipeline(true);",
        "    const ComputePipeline* pipeline = pipeline_cache.GetComputePipeline();\n"
        "    if (!pipeline) {\n"
        "        return;\n"
        "    }\n"
        "    if (pipelined) {\n"
        "        const IndirectDraw indirect = {address + offset, 0, size, 1};\n",
        "    // UNCHARTED_WORKGROUP_SPLIT: the workgroup count is in GPU memory: never split.\n"
        "    const ComputePipeline* pipeline = pipeline_cache.GetComputePipeline(true);\n"
        "    if (!pipeline) {\n"
        "        return;\n"
        "    }\n"
        "    if (pipelined) {\n"
        "        const IndirectDraw indirect = {address + offset, 0, size, 1};\n",
        "indirect dispatch pipeline selection",
    )


CS_TRACE_HEADER = r"""// UNCHARTED_TRACE_CS_INPUTS=<hex pgm hash>[,...] (opt-in, evidence only; inert when unset).
// At each matching direct dispatch: binding 0 (guest address, size, path, copy failures), the
// first 8 dwords as seen in guest memory and as uploaded into the constant ring, and the flat SRT
// dwords 52 and 65. Logs the first 20 dispatches of a key, then each dispatch whose 16 words change.
#pragma once

#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <map>
#include <mutex>
#include <string>
#include <utility>
#include <vector>
#include "common/types.h"

namespace UnchartedCsTrace {

inline bool Enabled() {
    static const bool enabled = std::getenv("UNCHARTED_TRACE_CS_INPUTS") != nullptr;
    return enabled;
}

inline bool Match(u64 pgm_hash) {
    static const std::vector<u64> keys = [] {
        std::vector<u64> out;
        const char* env = std::getenv("UNCHARTED_TRACE_CS_INPUTS");
        const std::string text = env ? env : "";
        size_t pos = 0;
        while (pos < text.size()) {
            const size_t comma = text.find(',', pos);
            const size_t end = comma == std::string::npos ? text.size() : comma;
            const std::string item = text.substr(pos, end - pos);
            if (!item.empty()) {
                out.push_back(std::strtoull(item.c_str(), nullptr, 16));
            }
            pos = end + 1;
        }
        return out;
    }();
    for (const u64 key : keys) {
        const bool match = key <= 0xffffffffull ? (pgm_hash & 0xffffffffull) == key
                                                : pgm_hash == key;
        if (match) {
            return true;
        }
    }
    return false;
}

// Ring copies whose guest read failed (CopySparseMemory returned false), by address and size.
inline std::atomic<u64> failed_count{0};
inline std::mutex failed_mutex;
inline std::vector<std::pair<u64, u64>> failed_copies;

inline void NoteRingCopyFailure(u64 address, u64 size) {
    failed_count.fetch_add(1, std::memory_order_relaxed);
    std::scoped_lock lock{failed_mutex};
    if (failed_copies.size() < 4096) {
        failed_copies.emplace_back(address, size);
    }
}

inline bool RingCopyFailed(u64 address, u64 size) {
    std::scoped_lock lock{failed_mutex};
    for (const auto& [a, s] : failed_copies) {
        if (a == address && s == size) {
            return true;
        }
    }
    return false;
}

// Returns true when this dispatch should be logged; `ordinal` counts the key's dispatches.
inline bool ShouldLog(u64 pgm_hash, const u32* words16, u64& ordinal) {
    struct State {
        u64 count = 0;
        u64 changes = 0;
        u32 last[16] = {};
    };
    static std::mutex mutex;
    static std::map<u64, State> states;
    std::scoped_lock lock{mutex};
    State& s = states[pgm_hash];
    ordinal = s.count++;
    bool changed = false;
    for (u32 i = 0; i < 16; ++i) {
        changed |= words16[i] != s.last[i];
        s.last[i] = words16[i];
    }
    bool log = ordinal < 20;
    if (changed && s.changes < 4000) {
        ++s.changes;
        log = true;
    }
    return log;
}

inline void PrintWords(const char* label, const u32* w) {
    std::fprintf(stderr, "%s %08x %08x %08x %08x %08x %08x %08x %08x\n", label, w[0], w[1], w[2],
                 w[3], w[4], w[5], w[6], w[7]);
}

inline void Print(u64 pgm_hash, u64 ordinal, u32 dim_x, u32 dim_y, u32 dim_z, const char* path,
                  u64 address, u64 size, u64 offset, bool copy_failed, const u32* guest,
                  const u32* uploaded, const u32* srt, size_t srt_count) {
    std::fprintf(stderr,
                 "[uncharted-cs-trace] cs %016llx #%llu dims %ux%ux%u b0 path=%s addr=%llx "
                 "size=%llu off=%llu copy_failed=%d failed_total=%llu\n",
                 static_cast<unsigned long long>(pgm_hash),
                 static_cast<unsigned long long>(ordinal), dim_x, dim_y, dim_z, path,
                 static_cast<unsigned long long>(address), static_cast<unsigned long long>(size),
                 static_cast<unsigned long long>(offset), copy_failed ? 1 : 0,
                 static_cast<unsigned long long>(failed_count.load()));
    PrintWords("[uncharted-cs-trace]   guest   ", guest);
    if (uploaded) {
        PrintWords("[uncharted-cs-trace]   uploaded", uploaded);
    } else {
        std::fprintf(stderr, "[uncharted-cs-trace]   uploaded n/a\n");
    }
    std::fprintf(stderr, "[uncharted-cs-trace]   srt[52]=%s srt[65]=%s\n",
                 srt_count > 52 ? std::to_string(srt[52]).c_str() : "n/a",
                 srt_count > 65 ? std::to_string(srt[65]).c_str() : "n/a");
    std::fflush(stderr);
}

} // namespace UnchartedCsTrace
"""

CS_TRACE_HOOK = r'''    // UNCHARTED_TRACE_CS_INPUTS (opt-in, evidence only): binding 0 and the flat SRT dwords.
    if (UnchartedCsTrace::Enabled() && UnchartedCsTrace::Match(cs.pgm_hash) &&
        !cs.buffers.empty()) {
        const auto& desc0 = cs.buffers[0];
        const RingBinding* ring0 = num_ring_stages ? FindRingBinding(cs, 0) : nullptr;
        u64 address0 = 0;
        u64 size0 = 0;
        if (!desc0.IsSpecial()) {
            const auto sharp0 = desc0.GetSharp(cs);
            address0 = sharp0.base_address;
            size0 = memory->ClampRangeSize(address0, sharp0.GetSize());
        }
        u32 guest0[8] = {};
        u32 uploaded0[8] = {};
        bool have_uploaded = false;
        if (address0 && size0 >= sizeof(guest0)) {
            memory->CopySparseMemory(address0, reinterpret_cast<u8*>(guest0), sizeof(guest0));
        }
        if (ring0 && ring0->size >= sizeof(uploaded0)) {
            std::memcpy(uploaded0, constant_ring->Data(ring0->offset), sizeof(uploaded0));
            have_uploaded = true;
        }
        const bool copy_failed = address0 && UnchartedCsTrace::RingCopyFailed(address0, size0);
        u32 sig[16];
        std::memcpy(sig, guest0, sizeof(guest0));
        std::memcpy(sig + 8, uploaded0, sizeof(uploaded0));
        u64 ordinal = 0;
        if (UnchartedCsTrace::ShouldLog(cs.pgm_hash, sig, ordinal)) {
            const char* path = desc0.IsSpecial() ? "special" : ring0 ? "ring" : "buffer-cache";
            UnchartedCsTrace::Print(cs.pgm_hash, ordinal, dim_x, dim_y, dim_z, path, address0,
                                    size0, ring0 ? ring0->offset : 0, copy_failed, guest0,
                                    have_uploaded ? uploaded0 : nullptr,
                                    cs.flattened_ud_buf.data(), cs.flattened_ud_buf.size());
            // Loop bounds of every active record: the kernel gates on gid < srt[65] and reads the
            // bound from dword 2*gid (8-byte records, buffer offset 0).
            if (address0 && size0 >= 8 && cs.flattened_ud_buf.size() > 65) {
                const u64 records = cs.flattened_ud_buf[65] < size0 / 8 ? cs.flattened_ud_buf[65] : size0 / 8;
                std::vector<u32> span(records * 2);
                if (records && memory->CopySparseMemory(address0, reinterpret_cast<u8*>(span.data()), records * 8)) {
                    u32 max_bound = 0;
                    u64 max_gid = 0, count_gt64 = 0;
                    for (u64 g = 0; g < records; ++g) {
                        const u32 bound = span[g * 2];
                        if (bound > max_bound) {
                            max_bound = bound;
                            max_gid = g;
                        }
                        count_gt64 += bound > 64 ? 1 : 0;
                    }
                    std::fprintf(stderr,
                                 "[uncharted-cs-trace]   bounds: records=%llu max=%u at gid=%llu count_gt64=%llu\n",
                                 static_cast<unsigned long long>(records), max_bound,
                                 static_cast<unsigned long long>(max_gid),
                                 static_cast<unsigned long long>(count_gt64));
                    std::fflush(stderr);
                }
            }
        }
    }
'''


def patch_cs_input_trace(root: Path) -> None:
    """UNCHARTED_TRACE_CS_INPUTS (opt-in diagnostic, evidence only): header with the trace helpers,
    a behavior-neutral note of failed ring copies, and the per-dispatch trace before the skip gate.
    Idempotent. Runs after patch_workgroup_split_dispatch (dims must already be defined)."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_cs_input_trace.h"
    if not header.exists() or header.read_text(encoding="utf-8") != CS_TRACE_HEADER:
        header.write_text(CS_TRACE_HEADER, encoding="utf-8")
    path = renderer / "vk_rasterizer.cpp"
    include = '#include "video_core/renderer_vulkan/vk_cs_input_trace.h"\n'
    source = path.read_text(encoding="utf-8")
    if include not in source:
        first = source.index("#include ")
        source = source[:first] + include + source[first:]
    old_copy = (
        "        } else {\n"
        "            memory->CopySparseMemory(address, dst, size);\n"
        "        }\n"
    )
    new_copy = (
        "        } else if (!memory->CopySparseMemory(address, dst, size)) {\n"
        "            // UNCHARTED_TRACE_CS_INPUTS: noted; the copy is still published as before.\n"
        "            UnchartedCsTrace::NoteRingCopyFailure(address, size);\n"
        "        }\n"
    )
    if "NoteRingCopyFailure" not in source:
        if source.count(old_copy) != 1:
            raise SystemExit(f"could not find ring copy in {path} (found {source.count(old_copy)})")
        source = source.replace(old_copy, new_copy, 1)
    gate = "    if (UnchartedSkipCs::Skip(cs.pgm_hash)) {\n"
    if "UnchartedCsTrace::Match(cs.pgm_hash)" not in source:
        if source.count(gate) != 1:
            raise SystemExit(f"could not find skip gate in {path} (found {source.count(gate)})")
        source = source.replace(gate, CS_TRACE_HOOK + gate, 1)
    path.write_text(source, encoding="utf-8")


COPY_OVERLAP_HOOK = r'''    // UNCHARTED_CHECK_COPY_OVERLAP (opt-in, evidence only): Vulkan leaves a copy undefined when its
    // source and destination ranges overlap in one buffer, or when two destination regions overlap.
    static const bool check_copy_overlap = std::getenv("UNCHARTED_CHECK_COPY_OVERLAP") != nullptr;
    if (check_copy_overlap && copies.size() <= 4096) {
        const auto overlaps = [](u64 a, u64 a_size, u64 b, u64 b_size) {
            return a < b + b_size && b < a + a_size;
        };
        for (size_t i = 0; i < copies.size(); ++i) {
            const auto& c = copies[i];
            if (src == dst && overlaps(c.srcOffset, c.size, c.dstOffset, c.size)) {
                std::fprintf(stderr,
                             "[uncharted-copy-overlap] tick %llu same buffer %p region %zu/%zu "
                             "src=[%llx,%llx) dst=[%llx,%llx)\n",
                             static_cast<unsigned long long>(scheduler.CurrentTick()),
                             static_cast<const void*>(src), i, copies.size(),
                             static_cast<unsigned long long>(c.srcOffset),
                             static_cast<unsigned long long>(c.srcOffset + c.size),
                             static_cast<unsigned long long>(c.dstOffset),
                             static_cast<unsigned long long>(c.dstOffset + c.size));
                std::fflush(stderr);
            }
            for (size_t j = i + 1; j < copies.size(); ++j) {
                const auto& d = copies[j];
                if (overlaps(c.dstOffset, c.size, d.dstOffset, d.size)) {
                    std::fprintf(stderr,
                                 "[uncharted-copy-overlap] tick %llu dst regions %zu and %zu of "
                                 "%zu overlap: [%llx,%llx) [%llx,%llx) same buffer %d\n",
                                 static_cast<unsigned long long>(scheduler.CurrentTick()), i, j,
                                 copies.size(), static_cast<unsigned long long>(c.dstOffset),
                                 static_cast<unsigned long long>(c.dstOffset + c.size),
                                 static_cast<unsigned long long>(d.dstOffset),
                                 static_cast<unsigned long long>(d.dstOffset + d.size),
                                 src == dst ? 1 : 0);
                    std::fflush(stderr);
                }
            }
        }
    }
'''


def patch_copy_overlap_check(path: Path) -> None:
    """UNCHARTED_CHECK_COPY_OVERLAP (opt-in, evidence only): logs copies whose source and
    destination ranges overlap in one buffer, or whose destination regions overlap. Idempotent."""
    source = path.read_text(encoding="utf-8")
    if "UNCHARTED_CHECK_COPY_OVERLAP" in source:
        return
    for header in ("<cstdio>", "<cstdlib>"):
        if f"#include {header}" not in source:
            first = source.index("#include ")
            source = source[:first] + f"#include {header}\n" + source[first:]
    anchor = "    bool needs_flush{};\n    if (bounded) {\n"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find CopyBuffer flush anchor in {path} (found {source.count(anchor)})")
    source = source.replace(anchor, COPY_OVERLAP_HOOK + anchor, 1)
    path.write_text(source, encoding="utf-8")


def _edit_once(path: Path, old: str, new: str, what: str) -> None:
    """Replace one exact anchor. Idempotent: returns when `new` is already in the file."""
    source = path.read_text(encoding="utf-8")
    if new in source:
        return
    if source.count(old) != 1:
        raise SystemExit(f"could not find {what} in {path} (found {source.count(old)} matches)")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


TICK_SUBMIT_EARLY_OLD = (
    "    const u64 signal_value = work_semaphore.NextTick();\n"
    "    UnchartedTickWork::Commit(signal_value);\n"
)
TICK_SUBMIT_EARLY_NEW = "    const u64 signal_value = work_semaphore.NextTick();\n"
TICK_FENCE_ANCHOR = "    ImGui::Core::TextureManager::Submit();\n"
TICK_FENCE_BLOCK = r'''    // UNCHARTED_TRACE_SUBMIT_FENCE (opt-in, evidence only): one fence per submission, so a stuck
    // tick can be compared with its fence (signalled while the timeline has not advanced).
    if (UnchartedTickWork::FenceEnabled() && !info.fence) {
        auto [trace_fence_result, trace_fence] =
            instance.GetDevice().createFence(vk::FenceCreateInfo{});
        if (trace_fence_result == vk::Result::eSuccess) {
            info.fence = trace_fence;
        }
    }
'''
TICK_COMMIT_ANCHOR = '    uncharted_trace_stage("before-semaphore-refresh");\n'
TICK_COMMIT_BLOCK = r'''    // UNCHARTED_TRACE_TICK_WORK (opt-in): the submission is recorded after vkQueueSubmit, with
    // its real waits, its fence and its result. Its records include the submit callback's.
    if (UnchartedTickWork::Enabled()) {
        std::vector<UnchartedTickWork::Wait> trace_waits;
        for (u32 wait_index = 0; wait_index < info.num_wait_semas; ++wait_index) {
            trace_waits.push_back(UnchartedTickWork::Wait{
                reinterpret_cast<void*>(static_cast<VkSemaphore>(info.wait_semas[wait_index])),
                info.wait_ticks[wait_index]});
        }
        UnchartedTickWork::CommitSubmission(
            signal_value, reinterpret_cast<void*>(static_cast<VkSemaphore>(timeline)),
            reinterpret_cast<void*>(static_cast<VkCommandBuffer>(current_cmdbuf)),
            reinterpret_cast<void*>(static_cast<VkFence>(info.fence)),
            static_cast<int>(submit_result), std::move(trace_waits));
    }

'''
TICK_STUCK_OLD = (
    "            UnchartedTickWork::DumpRange(\n"
    "                counter_result == vk::Result::eSuccess && counter > 0 ? counter - 1 : 0,\n"
    "                tick);\n"
)
TICK_STUCK_NEW = (
    "            UnchartedTickWork::ReportFirstOutstanding(\n"
    "                reinterpret_cast<void*>(static_cast<VkSemaphore>(Handle())),\n"
    "                counter_result == vk::Result::eSuccess,\n"
    "                counter_result == vk::Result::eSuccess ? counter : 0, tick,\n"
    "                [this](void* fence) {\n"
    "                    return static_cast<int>(instance.GetDevice().getFenceStatus(\n"
    "                        vk::Fence(static_cast<VkFence>(fence))));\n"
    "                });\n"
)
TICK_STUCK_ANCHOR = "STUCK_SLICES * 2);\n            std::fflush(stderr);\n"


def patch_tick_work_submit_records(root: Path) -> None:
    """UNCHARTED_TRACE_TICK_WORK / UNCHARTED_TRACE_SUBMIT_FENCE (audit item 9): records are kept per
    submission and committed after vkQueueSubmit, with waits and result; a per-submission fence is
    attached under UNCHARTED_TRACE_SUBMIT_FENCE=1; a stuck wait reports the first outstanding tick.
    Idempotent: replaces the early commit left by earlier versions."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    scheduler = renderer / "vk_scheduler.cpp"
    semaphore = renderer / "vk_semaphore.cpp"
    source = scheduler.read_text(encoding="utf-8")
    if TICK_SUBMIT_EARLY_OLD in source:
        if source.count(TICK_SUBMIT_EARLY_OLD) != 1:
            raise SystemExit(f"early tick commit is not unique in {scheduler}")
        source = source.replace(TICK_SUBMIT_EARLY_OLD, TICK_SUBMIT_EARLY_NEW, 1)
    if "UnchartedTickWork::FenceEnabled()" not in source:
        if source.count(TICK_FENCE_ANCHOR) != 1:
            raise SystemExit(f"could not find the submit anchor in {scheduler}")
        source = source.replace(TICK_FENCE_ANCHOR, TICK_FENCE_BLOCK + TICK_FENCE_ANCHOR, 1)
    if "UnchartedTickWork::CommitSubmission" not in source:
        if source.count(TICK_COMMIT_ANCHOR) != 1:
            raise SystemExit(f"could not find the post-submit anchor in {scheduler}")
        source = source.replace(TICK_COMMIT_ANCHOR, TICK_COMMIT_BLOCK + TICK_COMMIT_ANCHOR, 1)
    scheduler.write_text(source, encoding="utf-8")

    source = semaphore.read_text(encoding="utf-8")
    if "ReportFirstOutstanding" not in source:
        if TICK_STUCK_OLD in source:
            source = source.replace(TICK_STUCK_OLD, TICK_STUCK_NEW, 1)
        else:
            if source.count(TICK_STUCK_ANCHOR) != 1:
                raise SystemExit(f"could not find the stuck-wait report in {semaphore}")
            source = source.replace(TICK_STUCK_ANCHOR, TICK_STUCK_ANCHOR + TICK_STUCK_NEW, 1)
    semaphore.write_text(source, encoding="utf-8")


DENSE_GEN_OLD_HDR = "    static constexpr u64 STREAM_THRESHOLD = 16_KB;\n"
DENSE_GEN_NEW_HDR = (
    DENSE_GEN_OLD_HDR
    + "    /// gow3: dense arena migrations so far. BindResources binds again when one happens during it.\n"
    + "    u64 DenseGeneration() const noexcept {\n"
    + "        return dense_generation;\n"
    + "    }\n"
)
DENSE_MEMBER_OLD = "    std::vector<std::unique_ptr<DenseArena>> dense_arenas;\n"
DENSE_MEMBER_NEW = DENSE_MEMBER_OLD + "    u64 dense_generation = 0; ///< gow3: see DenseGeneration()\n"
DENSE_SPARSE_OLD = '    LOG_WARNING(Render, "Migrating arena");\n'
DENSE_SPARSE_NEW = "    ++dense_generation;\n" + DENSE_SPARSE_OLD
DENSE_DENSE_OLD = "        // Preserve pending guest writes before migrating the device-local backing ranges.\n"
DENSE_DENSE_NEW = "        ++dense_generation;\n" + DENSE_DENSE_OLD
DENSE_BIND_START_OLD = (
    "    set_write_index = 0;\n"
    "    set_writes.clear();\n"
    "    buffer_infos.clear();\n"
)
DENSE_BIND_START_NEW = r'''    // gow3 (UNCHARTED_DENSE_PREBIND, default on; =0 disables): a dense arena migration while this
    // binding runs replaces VkBuffers that descriptors written earlier in it already name. The
    // binding is then done again (see the end of this function).
    static const bool dense_prebind = [] {
        const char* value = std::getenv("UNCHARTED_DENSE_PREBIND");
        return !value || value[0] != '0';
    }();
    const u64 dense_generation_start = buffer_cache.DenseGeneration();
''' + DENSE_BIND_START_OLD
DENSE_BIND_END_OLD = (
    "    if (uses_dma) {\n"
    "        buffer_cache.SynchronizeDmaBuffers();\n"
    "        fault_process_pending = true;\n"
    "    }\n"
    "\n"
    "    return true;\n"
    "}\n"
)
DENSE_BIND_END_NEW = r'''    // gow3 (UNCHARTED_DENSE_PREBIND): arenas only grow, so a second binding migrates nothing
    // unless a new range arrives; the depth bounds the repeats.
    if (dense_prebind && buffer_cache.DenseGeneration() != dense_generation_start) {
        static thread_local u32 dense_restart_depth = 0;
        static std::atomic<u32> dense_restart_logs{0};
        if (dense_restart_depth < 8) {
            if (dense_restart_logs.fetch_add(1, std::memory_order_relaxed) < 16) {
                std::fprintf(stderr,
                             "[uncharted-dense-prebind] binding restarted: arena generation %llu -> "
                             "%llu (depth %u)\n",
                             static_cast<unsigned long long>(dense_generation_start),
                             static_cast<unsigned long long>(buffer_cache.DenseGeneration()),
                             dense_restart_depth + 1);
                std::fflush(stderr);
            }
            ++dense_restart_depth;
            const bool rebound = BindResources(pipeline);
            --dense_restart_depth;
            return rebound;
        }
    }
''' + DENSE_BIND_END_OLD


def patch_dense_prebind(root: Path) -> None:
    """Audit item 2 (dense arena migration splits one draw's view). A migration bumps the arena
    generation; BindResources, which writes the descriptors of a draw, binds again when the
    generation moved during it, so no descriptor keeps a replaced VkBuffer. UNCHARTED_DENSE_PREBIND
    (default on; =0 disables). Vertex and index buffers, resolved after BindResources, are not
    covered by the restart."""
    header = root / "shadps4/video_core/buffer_cache/buffer_cache.h"
    source_cpp = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    rasterizer = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    _edit_once(header, DENSE_GEN_OLD_HDR, DENSE_GEN_NEW_HDR, "dense generation accessor")
    _edit_once(header, DENSE_MEMBER_OLD, DENSE_MEMBER_NEW, "dense generation member")
    _edit_once(source_cpp, DENSE_SPARSE_OLD, DENSE_SPARSE_NEW, "sparse migration point")
    _edit_once(source_cpp, DENSE_DENSE_OLD, DENSE_DENSE_NEW, "dense migration point")
    _edit_once(rasterizer, DENSE_BIND_START_OLD, DENSE_BIND_START_NEW, "BindResources start")
    _edit_once(rasterizer, DENSE_BIND_END_OLD, DENSE_BIND_END_NEW, "BindResources end")


ITEM15_OLD = (
    "    for (const auto& copy : copies) {\n"
    "        const VAddr dst_addr = arena_base + copy.srcOffset;\n"
    "        memory->TryWriteBacking(dst_addr, download.mapped + (copy.dstOffset - download.offset),\n"
    "                                copy.size);\n"
    "    }\n"
    "    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);\n"
)
ITEM15_NEW = r'''    bool written_back = true;
    for (const auto& copy : copies) {
        const VAddr dst_addr = arena_base + copy.srcOffset;
        if (!memory->TryWriteBacking(dst_addr, download.mapped + (copy.dstOffset - download.offset),
                                     copy.size)) {
            // UNCHARTED (item 15): the guest did not take the GPU data. The range is queued again
            // for the next download and the tracker keeps the region GPU-modified.
            written_back = false;
            gpu_modified_ranges.Add(dst_addr, copy.size);
            static std::atomic<u32> writeback_failures{0};
            if (writeback_failures.fetch_add(1, std::memory_order_relaxed) < 32) {
                std::fprintf(stderr,
                             "[uncharted-item15] GPU write-back to guest %#llx size=%llu failed; "
                             "range stays GPU-modified\n",
                             static_cast<unsigned long long>(dst_addr),
                             static_cast<unsigned long long>(copy.size));
                std::fflush(stderr);
            }
        }
    }
    if (!written_back) {
        return;
    }
    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);
'''


def patch_download_failure_keeps_dirty(root: Path) -> None:
    """Audit item 15: BufferCache::DownloadMemory cleared the GPU-dirty state of a region even when
    TryWriteBacking failed. A failed write-back now keeps the range GPU-modified and logs it."""
    path = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    _edit_once(path, ITEM15_OLD, ITEM15_NEW, "DownloadMemory write-back loop")


ITEM4_SUBMIT_OLD = (
    "    if (submit_result != vk::Result::eSuccess) {\n"
    '        std::fprintf(stderr, "[uncharted-arm] queue submit failed: %s (tick %llu)\\n",\n'
    "                     vk::to_string(submit_result).c_str(),\n"
    "                     static_cast<unsigned long long>(signal_value));\n"
    "        std::fflush(stderr);\n"
    "    }\n"
)
ITEM4_SUBMIT_NEW = r'''    if (submit_result != vk::Result::eSuccess) {
        // UNCHARTED (audit item 4): the tick was taken before the submit, and the failed batch
        // never signals it, so a waiter would hang. An empty batch signals it now, after the work
        // queued before it. Logged for the first 32 failures.
        static u32 submit_failure_logs = 0; // SubmitExecution runs under submit_mutex
        if (submit_failure_logs++ < 32) {
            std::fprintf(stderr,
                         "[uncharted-arm] queue submit failed: %s (tick %llu), tick released by an "
                         "empty batch\n",
                         vk::to_string(submit_result).c_str(),
                         static_cast<unsigned long long>(signal_value));
            std::fflush(stderr);
        }
        const vk::TimelineSemaphoreSubmitInfo release_si = {
            .signalSemaphoreValueCount = 1u,
            .pSignalSemaphoreValues = &signal_value,
        };
        const vk::SubmitInfo release_info = {
            .pNext = &release_si,
            .signalSemaphoreCount = 1u,
            .pSignalSemaphores = &timeline,
        };
        const auto release_result = instance.GetGraphicsQueue().submit(release_info, vk::Fence{});
        if (release_result != vk::Result::eSuccess && submit_failure_logs++ < 32) {
            std::fprintf(stderr, "[uncharted-arm] release of tick %llu after failed submit: %s\n",
                         static_cast<unsigned long long>(signal_value),
                         vk::to_string(release_result).c_str());
            std::fflush(stderr);
        }
    }
'''
ITEM4_BIND_OLD = (
    "    info.AddWait(signal_sema, signal_tick);\n"
    "    auto submit_result = instance.GetGraphicsQueue().bindSparse(sparse_info);\n"
    '    ASSERT_MSG(submit_result != vk::Result::eErrorDeviceLost, "Device lost during submit");\n'
    "\n"
    "    pending_binds.clear();\n"
)
ITEM4_BIND_NEW = r'''    info.AddWait(signal_sema, signal_tick);
    auto submit_result = instance.GetGraphicsQueue().bindSparse(sparse_info);
    ASSERT_MSG(submit_result != vk::Result::eErrorDeviceLost, "Device lost during submit");
    if (submit_result != vk::Result::eSuccess) {
        // UNCHARTED (audit item 4): the binds did not happen. The tick is still signalled, by an
        // empty bind, so the work waiting for it does not hang. The binds stay pending for the
        // next submission. Logged for the first 32 failures.
        static u32 bind_failure_logs = 0; // called from the submit callback, under submit_mutex
        if (bind_failure_logs++ < 32) {
            std::fprintf(stderr,
                         "[uncharted-arm] sparse bind failed: %s (tick %llu), binds kept pending\n",
                         vk::to_string(submit_result).c_str(),
                         static_cast<unsigned long long>(signal_tick));
            std::fflush(stderr);
        }
        vk::BindSparseInfo release_info = sparse_info;
        release_info.bufferBindCount = 0;
        release_info.pBufferBinds = nullptr;
        instance.GetGraphicsQueue().bindSparse(release_info);
        return;
    }

    pending_binds.clear();
'''


def patch_failed_submit_release(root: Path) -> None:
    """Audit item 4: a failed vkQueueSubmit still advanced the timeline tick, so waiters hung; a
    failed sparse bind cleared its pending binds and waited on a tick nothing signals. Both now
    release their tick with an empty batch; sparse binds stay pending after a failure."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    _edit_once(renderer / "vk_scheduler.cpp", ITEM4_SUBMIT_OLD, ITEM4_SUBMIT_NEW,
               "queue submit failure block")
    _edit_once(root / "shadps4/video_core/buffer_cache/buffer_cache.cpp", ITEM4_BIND_OLD,
               ITEM4_BIND_NEW, "sparse bind submission")


ITEM7_GUEST_OLD = (
    "    cache->memory->CopySparseMemory(item.source, dst, item.size);\n"
)
ITEM7_GUEST_NEW = r'''    // UNCHARTED (audit item 7): a failed read publishes zeros, never the region's old contents.
    if (!cache->memory->CopySparseMemory(item.source, dst, item.size)) {
        std::memset(dst, 0, item.size);
        static std::atomic<u32> guest_copy_failures{0};
        if (guest_copy_failures.fetch_add(1, std::memory_order_relaxed) < 32) {
            std::fprintf(stderr, "[uncharted-item7] guest copy from %#llx size=%llu failed; zeroed\n",
                         static_cast<unsigned long long>(item.source),
                         static_cast<unsigned long long>(item.size));
            std::fflush(stderr);
        }
    }
'''
ITEM7_STREAM_OLD = (
    "        const auto [data, offset] = stream_buffer.Map(size, instance.UniformMinAlignment());\n"
    "        memory->CopySparseMemory(device_addr, data, size);\n"
)
ITEM7_STREAM_NEW = r'''        const auto [data, offset] = stream_buffer.Map(size, instance.UniformMinAlignment());
        if (!memory->CopySparseMemory(device_addr, data, size)) {
            // UNCHARTED (audit item 7): zeros, not the stream buffer's previous contents.
            std::memset(data, 0, size);
            static std::atomic<u32> stream_copy_failures{0};
            if (stream_copy_failures.fetch_add(1, std::memory_order_relaxed) < 32) {
                std::fprintf(stderr, "[uncharted-item7] stream copy from %#llx size=%llu failed; zeroed\n",
                             static_cast<unsigned long long>(device_addr),
                             static_cast<unsigned long long>(size));
                std::fflush(stderr);
            }
        }
'''
ITEM7_RING_OLD = (
    "        u8* dst = constant_ring->Data(*offset);\n"
    "        if (source) {\n"
    "            std::memcpy(dst, source, size);\n"
    "        } else if (!memory->CopySparseMemory(address, dst, size)) {\n"
    "            // UNCHARTED_TRACE_CS_INPUTS: noted; the copy is still published as before.\n"
    "            UnchartedCsTrace::NoteRingCopyFailure(address, size);\n"
    "        }\n"
    "        constant_ring->Flush(*offset, size);\n"
    "        if (entry) {\n"
    "            *entry = {address, size, epoch, *offset};\n"
    "        }\n"
)
ITEM7_RING_NEW = r'''        u8* dst = constant_ring->Data(*offset);
        bool copy_failed = false;
        if (source) {
            std::memcpy(dst, source, size);
        } else if (!memory->CopySparseMemory(address, dst, size)) {
            // UNCHARTED_TRACE_CS_INPUTS: noted. UNCHARTED (audit item 7): the region is zeroed and
            // not kept for reuse, so no later draw takes its contents from this copy.
            UnchartedCsTrace::NoteRingCopyFailure(address, size);
            std::memset(dst, 0, size);
            copy_failed = true;
            static std::atomic<u32> ring_copy_failures{0};
            if (ring_copy_failures.fetch_add(1, std::memory_order_relaxed) < 32) {
                std::fprintf(stderr, "[uncharted-item7] constant ring copy from %#llx size=%llu failed; zeroed\n",
                             static_cast<unsigned long long>(address),
                             static_cast<unsigned long long>(size));
                std::fflush(stderr);
            }
        }
        constant_ring->Flush(*offset, size);
        if (entry && !copy_failed) {
            *entry = {address, size, epoch, *offset, generation};
        }
'''
ITEM7_EPOCH_OLD = "        const u64 epoch = Gow3Stats::submission_epoch.load(std::memory_order_relaxed);\n        Seen* entry = nullptr;\n"
ITEM7_EPOCH_NEW = (
    "        const u64 epoch = Gow3Stats::submission_epoch.load(std::memory_order_relaxed);\n"
    "        // UNCHARTED (audit item 7): reuse also needs the guest-write generation to be unchanged.\n"
    "        const u64 generation = Gow3Stats::guest_write_generation.load(std::memory_order_acquire);\n"
    "        Seen* entry = nullptr;\n"
)
ITEM7_DEDUP_OLD = (
    "            if (candidate.address == address && candidate.size == size &&\n"
    "                candidate.epoch == epoch) {\n"
)
ITEM7_DEDUP_NEW = (
    "            if (candidate.address == address && candidate.size == size &&\n"
    "                candidate.epoch == epoch && candidate.generation == generation) {\n"
)
ITEM7_SEEN_OLD = "        u64 epoch = 0;\n        u64 offset = 0;\n    };\n"
ITEM7_SEEN_NEW = "        u64 epoch = 0;\n        u64 offset = 0;\n        u64 generation = 0;\n    };\n"
ITEM7_SHIM_OLD = "inline std::atomic<std::uint64_t> submission_epoch{0};\n"
ITEM7_SHIM_NEW = (
    ITEM7_SHIM_OLD
    + "/// Guest-memory invalidations (CPU writes the GPU must notice); keys the constant ring's reuse.\n"
    + "inline std::atomic<std::uint64_t> guest_write_generation{0};\n"
)
ITEM7_INVALIDATE_OLD = (
    "    buffer_cache.InvalidateMemory(addr, size, assume_locks);\n"
    "    texture_cache.InvalidateMemory(addr, size);\n"
    "    return true;\n"
)
ITEM7_INVALIDATE_NEW = (
    "    Gow3Stats::guest_write_generation.fetch_add(1, std::memory_order_release);\n"
    + ITEM7_INVALIDATE_OLD
)


def patch_copy_failure_publishes_zeros(root: Path) -> None:
    """Audit item 7: failed guest reads were published with stale contents (constant ring, stream
    buffer, deferred guest copies). A failed read now writes zeros, the constant ring does not keep
    a failed copy for reuse, and reuse is keyed on a guest-write generation bumped by invalidations."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    buffer_dir = root / "shadps4/video_core/buffer_cache"
    _edit_once(buffer_dir / "buffer_cache.cpp", ITEM7_GUEST_OLD, ITEM7_GUEST_NEW,
               "guest copy in RunGuestCopy")
    _edit_once(buffer_dir / "buffer_cache.cpp", ITEM7_STREAM_OLD, ITEM7_STREAM_NEW,
               "stream copy in ObtainBuffer")
    rasterizer = renderer / "vk_rasterizer.cpp"
    _edit_once(rasterizer, ITEM7_RING_OLD, ITEM7_RING_NEW, "constant ring copy")
    _edit_once(rasterizer, ITEM7_EPOCH_OLD, ITEM7_EPOCH_NEW, "constant ring generation key")
    _edit_once(rasterizer, ITEM7_DEDUP_OLD, ITEM7_DEDUP_NEW, "constant ring dedup check")
    _edit_once(rasterizer, ITEM7_SEEN_OLD, ITEM7_SEEN_NEW, "constant ring seen entry")
    _edit_once(rasterizer, ITEM7_INVALIDATE_OLD, ITEM7_INVALIDATE_NEW, "guest write generation bump")
    _edit_once(root / "shim/gow3_toggles.h", ITEM7_SHIM_OLD, ITEM7_SHIM_NEW, "guest write generation")


def patch_submit_wait_stages(root: Path) -> None:
    scheduler = root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp"
    _edit_once(
        scheduler,
        """    static constexpr std::array<vk::PipelineStageFlags, 2> wait_stage_masks = {
        vk::PipelineStageFlagBits::eAllCommands,
        vk::PipelineStageFlagBits::eColorAttachmentOutput,
    };
""",
        """    // Presentation may read the ready frame in a transfer before color output.
    // Keep submissions ordered at every possible consumer stage.
    std::array<vk::PipelineStageFlags, std::tuple_size_v<decltype(info.wait_semas)>>
        wait_stage_masks{};
    wait_stage_masks.fill(vk::PipelineStageFlagBits::eAllCommands);
""",
        "submission wait stages",
    )


def patch_direct_memory_shader_cache_version(root: Path) -> None:
    path = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    # patch_bda_switches rewrites this return line to add bda_version; keep re-runs idempotent.
    if "bda_version" in path.read_text(encoding="utf-8"):
        return
    version = """    // Direct memory changes emitted bindings. Invalidate the older shared versions
    // and any cached direct-memory binaries with the old address/fault handling.
    const u32 memory_version = EmulatorSettings.IsDirectMemoryAccessEnabled() ? 410u : 200u;
    return base + memory_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
"""
    previous = """    // Direct memory changes emitted bindings. Invalidate the older shared versions.
    const u32 memory_version = EmulatorSettings.IsDirectMemoryAccessEnabled() ? 400u : 200u;
    return base + memory_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
"""
    _edit_once(
        path,
        previous if previous in path.read_text(encoding="utf-8") else
        "    return base + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);\n",
        version,
        "direct-memory shader cache version",
    )


def patch_dynamic_bda_reads(root: Path) -> None:
    sirit = root / "third_party/sirit"
    _edit_once(
        sirit / "include/sirit/sirit.h",
        "    /// Extract a single, dynamically selected, component of a vector.\n",
        """    /// Return the length of a runtime array member of a structure.
    Id OpArrayLength(Id result_type, Id structure, Literal member);

    /// Extract a single, dynamically selected, component of a vector.
""",
        "Sirit runtime array length declaration",
    )
    _edit_once(
        sirit / "src/instructions/memory.cpp",
        "Id Module::OpVectorExtractDynamic(Id result_type, Id vector, Id index) {\n",
        """Id Module::OpArrayLength(Id result_type, Id structure, Literal member) {
    code->Reserve(5);
    return *code << OpId{spv::Op::OpArrayLength, result_type} << structure << member
                 << EndOp{};
}

Id Module::OpVectorExtractDynamic(Id result_type, Id vector, Id index) {
""",
        "Sirit runtime array length instruction",
    )
    path = root / "shadps4/shader_recompiler/backend/spirv/spirv_emit_context.cpp"
    # patch_bda_switches rewrites these blocks (UNCHARTED_DYNAMIC_BDA_FIX); skip once it ran.
    if "UnchartedDynamicBdaFix" in path.read_text(encoding="utf-8"):
        return
    _edit_once(
        path,
        """    const auto [bda_buffer_id, bda_pointer_type] = bda_buffer.Alias(PointerType::U64);
    const auto bda_ptr{OpAccessChain(bda_pointer_type, bda_buffer_id, u32_zero_value, page32)};
""",
        """    const auto [bda_buffer_id, bda_pointer_type] = bda_buffer.Alias(PointerType::U64);
    const auto page_count{OpUConvert(U64, OpArrayLength(U32[1], bda_buffer_id, 0))};
    const auto in_range{OpULessThan(U1[1], page, page_count)};
    const auto invalid_label{OpLabel()};
    const auto valid_label{OpLabel()};
    OpSelectionMerge(valid_label, spv::SelectionControlMask::MaskNone);
    OpBranchConditional(in_range, valid_label, invalid_label);
    AddLabel(invalid_label);
    OpReturnValue(u64_zero_value);
    AddLabel(valid_label);
    const auto bda_ptr{OpAccessChain(bda_pointer_type, bda_buffer_id, u32_zero_value, page32)};
""",
        "BDA page table bounds check",
    )
    _edit_once(
        path,
        """    const auto fault_value{OpLoad(U32[1], fault_ptr)};
    const auto fault_value_masked{OpBitwiseOr(U32[1], fault_value, page_mask)};
    OpStore(fault_ptr, fault_value_masked);
""",
        """    // Different invocations may report different pages in the same bitmap word.
    const auto scope{ConstU32(static_cast<u32>(spv::Scope::Device))};
    OpAtomicOr(U32[1], fault_ptr, scope, u32_zero_value, page_mask);
""",
        "atomic BDA fault bitmap update",
    )
    _edit_once(
        path,
        """    const auto base_hi{OpUConvert(U64, OpCompositeExtract(U32[1], base, 1))};
    const auto base_shift{OpShiftLeftLogical(U64, base_hi, ConstU32(32U))};
    const auto base_addr{OpBitwiseOr(U64, base_lo, base_shift)};
    const auto offset_bytes{OpShiftLeftLogical(U32[1], offset, ConstU32(2U))};
    const auto addr{OpIAdd(U64, base_addr, OpUConvert(U64, offset_bytes))};
""",
        """    const auto base_hi{OpBitwiseAnd(U32[1], OpCompositeExtract(U32[1], base, 1),
                                    ConstU32(0xFFFFU))};
    const auto base_shift{OpShiftLeftLogical(U64, OpUConvert(U64, base_hi), ConstU32(32U))};
    const auto base_addr{OpBitwiseOr(U64, base_lo, base_shift)};
    const auto offset_bytes{OpShiftLeftLogical(U64, OpUConvert(U64, offset), ConstU32(2U))};
    const auto addr{OpIAdd(U64, base_addr, offset_bytes)};
""",
        "guest BDA read address calculation",
    )


def patch_bda_switches(root: Path) -> None:
    """UNCHARTED_DYNAMIC_BDA_FIX (default 1). =0 emits the legacy dynamic BDA code again.

    Read at shader-emission time in the GPU process; the shader cache version carries the
    switch (vk_pipeline_serialization.cpp), so binaries from the two modes are never shared.
    """
    spirv = root / "shadps4/shader_recompiler/backend/spirv/spirv_emit_context.cpp"
    _edit_once(
        spirv,
        "Id EmitContext::DefineGetBdaPointer() {\n",
        """static bool UnchartedDynamicBdaFix() {
    static const bool enabled = [] {
        const char* value = std::getenv("UNCHARTED_DYNAMIC_BDA_FIX");
        return !(value && value[0] == '0');
    }();
    return enabled;
}

Id EmitContext::DefineGetBdaPointer() {
""",
        "dynamic BDA switch helper",
    )
    _edit_once(
        spirv,
        """    const auto in_range{OpULessThan(U1[1], page, page_count)};
""",
        """    // Legacy (UNCHARTED_DYNAMIC_BDA_FIX=0): no page-table bounds check.
    const auto in_range{UnchartedDynamicBdaFix() ? OpULessThan(U1[1], page, page_count)
                                                 : OpIEqual(U1[1], u32_zero_value, u32_zero_value)};
""",
        "BDA bounds switch",
    )
    _edit_once(
        spirv,
        """    // Different invocations may report different pages in the same bitmap word.
    const auto scope{ConstU32(static_cast<u32>(spv::Scope::Device))};
    OpAtomicOr(U32[1], fault_ptr, scope, u32_zero_value, page_mask);
""",
        """    if (UnchartedDynamicBdaFix()) {
        // Different invocations may report different pages in the same bitmap word.
        const auto scope{ConstU32(static_cast<u32>(spv::Scope::Device))};
        OpAtomicOr(U32[1], fault_ptr, scope, u32_zero_value, page_mask);
    } else {
        const auto legacy_fault_value{OpLoad(U32[1], fault_ptr)};
        OpStore(fault_ptr, OpBitwiseOr(U32[1], legacy_fault_value, page_mask));
    }
""",
        "BDA fault switch",
    )
    _edit_once(
        spirv,
        """    const auto base_hi{OpBitwiseAnd(U32[1], OpCompositeExtract(U32[1], base, 1),
                                    ConstU32(0xFFFFU))};
    const auto base_shift{OpShiftLeftLogical(U64, OpUConvert(U64, base_hi), ConstU32(32U))};
    const auto base_addr{OpBitwiseOr(U64, base_lo, base_shift)};
    const auto offset_bytes{OpShiftLeftLogical(U64, OpUConvert(U64, offset), ConstU32(2U))};
    const auto addr{OpIAdd(U64, base_addr, offset_bytes)};
""",
        """    const bool bda_fix = UnchartedDynamicBdaFix();
    const auto base_hi{bda_fix ? OpBitwiseAnd(U32[1], OpCompositeExtract(U32[1], base, 1),
                                              ConstU32(0xFFFFU))
                               : OpCompositeExtract(U32[1], base, 1)};
    const auto base_shift{OpShiftLeftLogical(U64, OpUConvert(U64, base_hi), ConstU32(32U))};
    const auto base_addr{OpBitwiseOr(U64, base_lo, base_shift)};
    // Widen before shifting: a 32-bit dword offset << 2 wraps for offsets >= 2^30.
    const auto offset_bytes{bda_fix
                                ? OpShiftLeftLogical(U64, OpUConvert(U64, offset), ConstU32(2U))
                                : OpUConvert(U64, OpShiftLeftLogical(U32[1], offset, ConstU32(2U)))};
    const auto addr{OpIAdd(U64, base_addr, offset_bytes)};
""",
        "BDA read switch",
    )
    serialization = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    # Later functions (patch_arm64_srt_dependency_order) extend this return line; skip once done.
    if "bda_version" in serialization.read_text(encoding="utf-8"):
        return
    _edit_once(
        serialization,
        "    return base + memory_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);\n",
        """    // UNCHARTED_DYNAMIC_BDA_FIX=0 emits the legacy BDA reads: keep the binaries apart.
    const bool bda_fix = [] {
        const char* value = std::getenv("UNCHARTED_DYNAMIC_BDA_FIX");
        return !(value && value[0] == '0');
    }();
    const u32 bda_version = bda_fix ? 0u : 3000u;
    return base + memory_version + bda_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""",
        "shader cache version BDA switch",
    )


def patch_present_wait_switch(root: Path) -> None:
    """UNCHARTED_PRESENT_WAIT_STAGES (default 1). =0 restores the original second wait stage."""
    _edit_once(
        root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp",
        "    wait_stage_masks.fill(vk::PipelineStageFlagBits::eAllCommands);\n",
        """    wait_stage_masks.fill(vk::PipelineStageFlagBits::eAllCommands);
    // UNCHARTED_PRESENT_WAIT_STAGES=0 restores the original second-entry stage.
    static const bool present_wait_stages = [] {
        const char* value = std::getenv("UNCHARTED_PRESENT_WAIT_STAGES");
        return !(value && value[0] == '0');
    }();
    if (!present_wait_stages && wait_stage_masks.size() > 1) {
        wait_stage_masks[1] = vk::PipelineStageFlagBits::eColorAttachmentOutput;
    }
""",
        "present wait stage switch",
    )


def _replace_exact(path: Path, old: str, new: str) -> None:
    """Replace one exact anchor. Idempotent: returns when `new` is already in the file."""
    source = path.read_text(encoding="utf-8")
    if new in source:
        return
    if source.count(old) != 1:
        raise SystemExit(f"{path}: expected one patch anchor")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def _edit_u2_srt(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    if new in text:
        return
    if text.count(old) != 1:
        raise SystemExit(f"{path}: expected one U2 dynamic SRT anchor")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def patch_u2_dynamic_srt_probe(root: Path) -> None:
    """UNCHARTED_U2_SRT_PROBE_INDEX=<n> (opt-in debug, shader 0x43b8ee5e only). When the
    dynamic sampled T# cannot be flattened, read the T# at user-data root + 0x70d0 + 32*n and
    use it instead of the Null image. Unset (default) keeps the Null image. Cache version
    carries the index (vk_pipeline_serialization.cpp)."""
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
    if "u2_tsharp_version" not in cache.read_text(encoding="utf-8"):
        _edit_u2_srt(cache, """    return base + memory_version + bda_version + srt_version +
               (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
    """, """    const long u2_tsharp_index = Shader::U2DynamicTsharpProbeIndex();
        const u32 u2_tsharp_version = u2_tsharp_index < 0
                                          ? 0u
                                          : 100000u + 10000u * static_cast<u32>(u2_tsharp_index);
        return base + memory_version + bda_version + srt_version + u2_tsharp_version +
               (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
    """)


def patch_u2_dynamic_srt_trace(root: Path) -> None:
    """UNCHARTED_TRACE_U2_DYNAMIC_SRT=1 (opt-in, shader 0x43b8ee5e, first frame capture only):
    logs the user-data root and candidate bytes at the dispatch. Off: no reads."""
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


def patch_draw_trace(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS=1 (opt-in, zero cost off). Per-draw trace of at most 200 draws of one
    frame: UNCHARTED_TRACE_DRAWS_FLIP=<flip> or, unset, the first flip with >= 100 draws. Prints
    index/instance counts, index and first vertex buffer addresses (stride, size), 16 bytes of the
    first vertex buffer from the guest copy (vb16), shader hashes, colour and depth addresses,
    depth state, viewport and scissor. The vertex buffer is recorded in ResolveVertexBuffers,
    which may run before the recording thread reaches DrawRecord (approximate under pipelining)."""
    frame_capture = root / "shadps4/video_core/renderer_vulkan/vk_frame_capture.h"
    _edit_u2_srt(
        frame_capture,
        "    static u32 RecordingSerial() {\n",
        "    /// GPU and VideoOut threads: guest flips so far (draw trace frame selection).\n"
        "    static u64 FlipCount() {\n"
        "        return flips.load(std::memory_order_acquire);\n"
        "    }\n"
        "    static u32 RecordingSerial() {\n",
    )
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    source = path.read_text(encoding="utf-8")
    if "UnchartedDrawTrace" in source:
        return
    _edit_u2_srt(
        path,
        "void Rasterizer::Draw(bool is_indexed, u32 index_offset, const PreparedDraw* prepared) {\n",
        """namespace UnchartedDrawTrace {
// UNCHARTED_TRACE_DRAWS: first vertex buffer of the most recent bound draw (guest address).
std::atomic<u64> vb_addr{0};
std::atomic<u32> vb_stride{0};
std::atomic<u32> vb_size{0};
} // namespace UnchartedDrawTrace

void Rasterizer::Draw(bool is_indexed, u32 index_offset, const PreparedDraw* prepared) {
""",
    )
    _edit_u2_srt(
        path,
        "    v.num_buffers = static_cast<u32>(guest_buffers.size());\n",
        """    v.num_buffers = static_cast<u32>(guest_buffers.size());
    if (!guest_buffers.empty()) {
        UnchartedDrawTrace::vb_addr.store(u64{guest_buffers[0].base_address},
                                          std::memory_order_relaxed);
        UnchartedDrawTrace::vb_stride.store(guest_buffers[0].GetStride(),
                                            std::memory_order_relaxed);
        UnchartedDrawTrace::vb_size.store(guest_buffers[0].GetSize(), std::memory_order_relaxed);
    }
""",
    )
    _edit_u2_srt(
        path,
        '    const u32 first_instance = instance_offset;\n',
        r'''    // UNCHARTED_TRACE_DRAWS=1 (opt-in): per-draw trace, at most 200 draws of one frame.
    {
        static const bool uncharted_trace_draws = [] {
            const char* value = std::getenv("UNCHARTED_TRACE_DRAWS");
            return value && value[0] && value[0] != '0';
        }();
        if (uncharted_trace_draws) {
            static const long uncharted_flip_env = [] {
                const char* value = std::getenv("UNCHARTED_TRACE_DRAWS_FLIP");
                return value && *value ? std::strtol(value, nullptr, 10) : -1L;
            }();
            static std::atomic<u64> uncharted_cur_flip{~u64{0}};
            static std::atomic<u32> uncharted_cur_draws{0};
            static std::atomic<u64> uncharted_cur_indices{0};
            static std::atomic<u64> uncharted_chosen{~u64{0}};
            static std::atomic<u32> uncharted_printed{0};
            const u64 flip_now = FrameCapture::FlipCount();
            const u64 prev_flip = uncharted_cur_flip.exchange(flip_now);
            if (prev_flip != flip_now) {
                static std::atomic<u32> uncharted_frame_lines{0};
                if (prev_flip != ~u64{0} && uncharted_frame_lines.fetch_add(1) < 100000) {
                    std::fprintf(stderr, "[uncharted-frame] flip=%llu draws=%u indices=%llu\n",
                                 static_cast<unsigned long long>(prev_flip),
                                 uncharted_cur_draws.load(std::memory_order_relaxed),
                                 static_cast<unsigned long long>(
                                     uncharted_cur_indices.load(std::memory_order_relaxed)));
                }
                uncharted_cur_draws.store(0, std::memory_order_relaxed);
                uncharted_cur_indices.store(0, std::memory_order_relaxed);
            }
            const u32 in_frame = uncharted_cur_draws.fetch_add(1, std::memory_order_relaxed) + 1;
            uncharted_cur_indices.fetch_add(num_indices, std::memory_order_relaxed);
            if (uncharted_flip_env < 0 && in_frame >= 100 &&
                uncharted_cur_indices.load(std::memory_order_relaxed) >= 2000000) {
                u64 none = ~u64{0};
                uncharted_chosen.compare_exchange_strong(none, flip_now);
            }
            const u64 target = uncharted_flip_env >= 0 ? static_cast<u64>(uncharted_flip_env)
                                                      : uncharted_chosen.load();
            if (flip_now == target && uncharted_printed.fetch_add(1) < 200) {
                const auto* fs = pipeline->GetStages()[u32(Shader::SwStage::Fragment)];
                const u64 ps_hash = fs ? fs->pgm_hash : 0;
                const u64 vb = UnchartedDrawTrace::vb_addr.load(std::memory_order_relaxed);
                u32 vb16[4]{};
                u32 ib16[4]{};
                const u64 ib_addr = regs.index_base_address.Address<VAddr>();
                const bool ib_ok = ib_addr && memory->CopySparseMemory(ib_addr, reinterpret_cast<u8*>(ib16), sizeof(ib16));
                const bool vb_ok =
                    vb && memory->CopySparseMemory(vb, reinterpret_cast<u8*>(vb16), sizeof(vb16));
                const auto& sc = regs.viewport_scissors[0];
                std::fprintf(
                    stderr,
                    "[uncharted-draw] flip=%llu draw=%u indexed=%d idx=%u inst=%u "
                    "ib=%#llx vb=%#llx stride=%u vsize=%u vb_ok=%d vb16=%08x %08x %08x %08x "
                    "vs=%016llx ps=%016llx rt=%#llx depth=%#llx depth_en=%u depth_wr=%u "
                    "stencil_en=%u vp=%.2fx%.2f+%.1f,%.1f sc=%u,%u..%d,%d ib_ok=%d ib16=%08x %08x %08x %08x\n",
                    static_cast<unsigned long long>(flip_now), in_frame, int(is_indexed),
                    num_indices, num_instances,
                    static_cast<unsigned long long>(regs.index_base_address.Address<VAddr>()),
                    static_cast<unsigned long long>(vb),
                    UnchartedDrawTrace::vb_stride.load(std::memory_order_relaxed),
                    UnchartedDrawTrace::vb_size.load(std::memory_order_relaxed), vb_ok ? 1 : 0,
                    vb16[0], vb16[1], vb16[2], vb16[3],
                    static_cast<unsigned long long>(vs_info.pgm_hash),
                    static_cast<unsigned long long>(ps_hash),
                    static_cast<unsigned long long>(regs.color_buffers[0].Address()),
                    static_cast<unsigned long long>(regs.depth_buffer.DepthAddress()),
                    u32(regs.depth_control.depth_enable),
                    u32(regs.depth_control.depth_write_enable),
                    u32(regs.depth_control.stencil_enable), regs.viewports[0].xscale,
                    regs.viewports[0].yscale, regs.viewports[0].xoffset,
                    regs.viewports[0].yoffset, u32(sc.top_left_x), u32(sc.top_left_y),
                    int(sc.bottom_right_x), int(sc.bottom_right_y), ib_ok ? 1 : 0, ib16[0], ib16[1], ib16[2], ib16[3]);
                std::fflush(stderr);
            }
        }
    }
    const u32 first_instance = instance_offset;
''',
    )


def patch_debug_no_depth(root: Path) -> None:
    """UNCHARTED_DEBUG_NO_DEPTH=1 (debug only, zero cost off). Disables the depth test for every
    draw by clearing the dynamic depth-test state in UpdateDepthStencilState."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "static bool UnchartedDebugNoDepth()" in path.read_text(encoding="utf-8"):
        return  # already applied (later patches insert between this helper and the function head)
    _edit_u2_srt(
        path,
        "void Rasterizer::UpdateDepthStencilState() const {\n",
        "// UNCHARTED_DEBUG_NO_DEPTH=1 (debug only): disables the depth test for every draw.\n"
        "static bool UnchartedDebugNoDepth() {\n"
        "    static const bool enabled = [] {\n"
        "        const char* value = std::getenv(\"UNCHARTED_DEBUG_NO_DEPTH\");\n"
        "        return value && value[0] == '1';\n"
        "    }();\n"
        "    return enabled;\n"
        "}\n\n"
        "void Rasterizer::UpdateDepthStencilState() const {\n",
    )
    _edit_u2_srt(
        path,
        "    dynamic_state.SetDepthTestEnabled(depth_test_enabled);\n",
        "    dynamic_state.SetDepthTestEnabled(depth_test_enabled && !UnchartedDebugNoDepth());\n",
    )


def patch_debug_draw_flat_ir(root: Path) -> None:
    """UNCHARTED_DEBUG_DRAW_FLAT=<hex PS hash> (debug only, zero cost off): the render-target 0
    output of that fragment shader is forced to constant (1, 0, 1, 1) at the SPIR-V emitter
    (EmitSetAttribute), so the draw paints magenta wherever it rasterizes."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    if "UnchartedDebugFlatIndex" in emit.read_text(encoding="utf-8"):
        return  # superseded by patch_debug_draw_flat_list
    _edit_u2_srt(
        emit,
        "void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {\n",
        "// UNCHARTED_DEBUG_DRAW_FLAT: true for the one fragment shader to paint magenta.\n"
        "static bool UnchartedDebugFlatMatch(u64 hash) {\n"
        "    static const u64 target = [] {\n"
        "        const char* value = std::getenv(\"UNCHARTED_DEBUG_DRAW_FLAT\");\n"
        "        return value && *value ? std::strtoull(value, nullptr, 16) : u64{0};\n"
        "    }();\n"
        "    return target != 0 && hash == target;\n"
        "}\n\n"
        "void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {\n"
        "    if (attr == IR::Attribute::RenderTarget0 && UnchartedDebugFlatMatch(ctx.info.pgm_hash)) {\n"
        "        value = ctx.ConstF32(element == 1 ? 0.0f : 1.0f);\n"
        "    }\n",
    )


def patch_debug_draw_flat_list(root: Path) -> None:
    """UNCHARTED_DEBUG_DRAW_FLAT=<hex PS hash>[,<hex PS hash>...] (debug only, zero cost off):
    replaces the single-hash override of patch_debug_draw_flat_ir. The list position i of a PS
    hash paints its RT0 solid red, green, blue, yellow, cyan, white, magenta (i mod 7), so one run
    shows which draws cover which pixels. Applies to every draw that uses that PS in the run."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    text = emit.read_text(encoding="utf-8")
    if "UnchartedDebugFlatIndex" in text:
        return
    start = text.find("// UNCHARTED_DEBUG_DRAW_FLAT: true for the one fragment shader")
    if start < 0:
        raise SystemExit(f"could not find the FLAT override in {emit}")
    old_tail = "        value = ctx.ConstF32(element == 1 ? 0.0f : 1.0f);\n    }\n"
    end = text.find(old_tail, start)
    if end < 0:
        raise SystemExit(f"could not find the FLAT RT0 override tail in {emit}")
    end += len(old_tail)
    new = r'''// UNCHARTED_DEBUG_DRAW_FLAT=<hex PS hash>[,<hex PS hash>...] (debug only): list position i
// paints RT0 solid red, green, blue, yellow, cyan, white, magenta (i mod 7).
static int UnchartedDebugFlatIndex(u64 hash) {
    static const std::vector<u64> targets = [] {
        std::vector<u64> out;
        const char* p = std::getenv("UNCHARTED_DEBUG_DRAW_FLAT");
        while (p && *p) {
            char* end = nullptr;
            const u64 h = std::strtoull(p, &end, 16);
            if (end == p) {
                ++p;
                continue;
            }
            out.push_back(h);
            p = end;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return out;
    }();
    for (size_t i = 0; i < targets.size(); ++i) {
        if (targets[i] == hash) {
            return int(i);
        }
    }
    return -1;
}

void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {
    if (attr == IR::Attribute::RenderTarget0) {
        const int flat = UnchartedDebugFlatIndex(ctx.info.pgm_hash);
        if (flat >= 0) {
            static const float palette[7][4] = {
                {1, 0, 0, 1}, {0, 1, 0, 1}, {0, 0, 1, 1}, {1, 1, 0, 1},
                {0, 1, 1, 1}, {1, 1, 1, 1}, {1, 0, 1, 1}};
            value = ctx.ConstF32(palette[flat % 7][element & 3]);
        }
    }
'''
    text = text[:start] + new + text[end:]
    if "#include <vector>" not in text:
        text = text.replace("#include <magic_enum/magic_enum.hpp>\n",
                            "#include <magic_enum/magic_enum.hpp>\n#include <vector>\n", 1)
    emit.write_text(text, encoding="utf-8")


def patch_debug_draw_flat_all(root: Path) -> None:
    """UNCHARTED_DEBUG_DRAW_FLAT=all or UNCHARTED_DEBUG_FLAT_ALL=1 (debug only, zero cost off):
    every fragment shader writing RT0 outputs an opaque colour derived from its PS hash:
    channel c (c = 0 red, 1 green, 2 blue) = 0.25 + 0.75 * byte_c(hash) / 255, where byte_c is
    bits 8c..8c+7 of the 64-bit pgm_hash; alpha = 1. Each shader logs
    "[uncharted-flat-all] ps=<hash> rgb=..." when its RT0 output is emitted, so a colour maps back
    to a hash with the same formula. Folded into the cache version by patch_debug_magenta_and_vs
    (any UNCHARTED_DEBUG_DRAW_FLAT value)."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    text = emit.read_text(encoding="utf-8")
    if "UnchartedDebugFlatAll" in text:
        return
    helpers = r'''// UNCHARTED_DEBUG_DRAW_FLAT=all or UNCHARTED_DEBUG_FLAT_ALL=1: colour every PS from its hash.
static bool UnchartedDebugFlatAll() {
    static const bool on = [] {
        const char* v = std::getenv("UNCHARTED_DEBUG_DRAW_FLAT");
        const char* a = std::getenv("UNCHARTED_DEBUG_FLAT_ALL");
        return (v && std::strcmp(v, "all") == 0) || (a && a[0] == '1');
    }();
    return on;
}

// Channel formula (see patch_debug_draw_flat_all): 0.25 + 0.75 * byte / 255, alpha 1.
static float UnchartedFlatAllChannel(u64 hash, u32 element) {
    const u32 comp = element & 3;
    if (comp == 3) {
        return 1.0f;
    }
    const float byte = float((hash >> (8 * comp)) & 255u);
    return 0.25f + 0.75f * byte / 255.0f;
}

void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {
'''
    old_head = "void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {\n"
    if text.count(old_head) != 1:
        raise SystemExit(f"could not find EmitSetAttribute head in {emit}")
    text = text.replace(old_head, helpers, 1)
    tail = "            value = ctx.ConstF32(palette[flat % 7][element & 3]);\n        }\n    }\n"
    if text.count(tail) != 1:
        raise SystemExit(f"could not find the FLAT list override tail in {emit}")
    all_block = (
        tail
        + "    if (attr == IR::Attribute::RenderTarget0 && UnchartedDebugFlatAll()) {\n"
        + "        if (element == 0) {\n"
        + "            std::fprintf(stderr, \"[uncharted-flat-all] ps=%016llx rgb=%.3f,%.3f,%.3f\\n\",\n"
        + "                         static_cast<unsigned long long>(ctx.info.pgm_hash),\n"
        + "                         UnchartedFlatAllChannel(ctx.info.pgm_hash, 0),\n"
        + "                         UnchartedFlatAllChannel(ctx.info.pgm_hash, 1),\n"
        + "                         UnchartedFlatAllChannel(ctx.info.pgm_hash, 2));\n"
        + "        }\n"
        + "        value = ctx.ConstF32(UnchartedFlatAllChannel(ctx.info.pgm_hash, element));\n"
        + "    }\n"
    )
    text = text.replace(tail, all_block, 1)
    for header in ("#include <cstdio>\n", "#include <cstring>\n"):
        if header not in text:
            text = text.replace("#include <magic_enum/magic_enum.hpp>\n",
                                "#include <magic_enum/magic_enum.hpp>\n" + header, 1)
    emit.write_text(text, encoding="utf-8")


def patch_debug_flat_all_skip(root: Path) -> None:
    """UNCHARTED_DEBUG_FLAT_SKIP=<hex PS hash>[,...] (debug only, used with the flat-all mode):
    these fragment shaders keep their normal RT0 output. Used to leave the final composite
    (the PS writing the presented target) unpainted, so the scene under it stays visible."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    text = emit.read_text(encoding="utf-8")
    if "UnchartedDebugFlatSkipped" in text:
        return
    helper = r'''// UNCHARTED_DEBUG_FLAT_SKIP=<hex PS hash>[,...]: PS hashes exempt from the flat-all colour.
static bool UnchartedDebugFlatSkipped(u64 hash) {
    static const std::vector<u64> skip = [] {
        std::vector<u64> out;
        const char* p = std::getenv("UNCHARTED_DEBUG_FLAT_SKIP");
        while (p && *p) {
            char* end = nullptr;
            const u64 h = std::strtoull(p, &end, 16);
            if (end == p) {
                ++p;
                continue;
            }
            out.push_back(h);
            p = end;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return out;
    }();
    for (const u64 h : skip) {
        if (h == hash) {
            return true;
        }
    }
    return false;
}

void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {
'''
    head = "void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {\n"
    if text.count(head) != 1:
        raise SystemExit(f"could not find EmitSetAttribute head in {emit}")
    text = text.replace(head, helper, 1)
    cond_old = "    if (attr == IR::Attribute::RenderTarget0 && UnchartedDebugFlatAll()) {\n"
    if text.count(cond_old) != 1:
        raise SystemExit(f"could not find the flat-all condition in {emit}")
    text = text.replace(
        cond_old,
        "    if (attr == IR::Attribute::RenderTarget0 && UnchartedDebugFlatAll() &&\n"
        "        !UnchartedDebugFlatSkipped(ctx.info.pgm_hash)) {\n",
        1,
    )
    if "#include <vector>" not in text:
        text = text.replace("#include <magic_enum/magic_enum.hpp>\n",
                            "#include <magic_enum/magic_enum.hpp>\n#include <vector>\n", 1)
    emit.write_text(text, encoding="utf-8")


def patch_draw_trace_clear_images(root: Path) -> None:
    """[uncharted-clear] line per traced draw (opt-in, with UNCHARTED_TRACE_DRAWS): RT0 address,
    fast-clear flag, CMASK address, clear words 0/1 (raw), and the base addresses of the PS
    image (T#) resources, so a draw that samples an RT address can be identified."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-clear]" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    {\n"
        "                        const auto& cb0 = regs.color_buffers[0];\n"
        "                        std::fprintf(stderr,\n"
        "                                     \"[uncharted-clear] flip=%llu draw=%u rt0=%#llx \"\n"
        "                                     \"fast_clear=%u cmask=%#llx clear0=%08x clear1=%08x\\n\",\n"
        "                                     static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                     static_cast<unsigned long long>(cb0.Address()),\n"
        "                                     u32(cb0.info.fast_clear),\n"
        "                                     static_cast<unsigned long long>(cb0.CmaskAddress()),\n"
        "                                     cb0.clear_word0, cb0.clear_word1);\n"
        "                        if (const auto* ps_info = pipeline->GetStages()[u32(Shader::SwStage::Fragment)]) {\n"
        "                            for (size_t ii = 0; ii < ps_info->images.size() && ii < 12; ++ii) {\n"
        "                                const auto sharp = ps_info->images[ii].GetSharp(*ps_info);\n"
        "                                std::fprintf(stderr,\n"
        "                                             \"[uncharted-img] flip=%llu draw=%u i=%zu base=%#llx\\n\",\n"
        "                                             static_cast<unsigned long long>(flip_now), in_frame, ii,\n"
        "                                             static_cast<unsigned long long>(u64(sharp.base_address)));\n"
        "                            }\n"
        "                        }\n"
        "                    }\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_debug_fill_target(root: Path) -> None:
    """UNCHARTED_DEBUG_FILL_TARGET=<hex address>:<r>,<g>,<b>,<a> (debug only, zero cost off): after
    each dispatch of compute 0x43b8ee5e is recorded, every storage image of that shader whose T#
    address equals <hex address> is cleared to the given colour through Runtime::ClearImage (the
    existing transition helper, so the readers' layout tracking stays consistent). The clear is
    recorded after the dispatch in command-buffer order."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "UNCHARTED_DEBUG_FILL_TARGET" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "    }\n    DebugState.IncDispatch();\n\n    ResetBindings(true);\n    scheduler.KickRecording();\n}\n",
        "    }\n    DebugState.IncDispatch();\n"
        "    // UNCHARTED_DEBUG_FILL_TARGET (debug): clear the storage image of 0x43b8ee5e at the address.\n"
        "    if (cs.pgm_hash == 0x43b8ee5e) {\n"
        "        static const struct UnchartedFill {\n"
        "            bool on = false;\n"
        "            VAddr addr = 0;\n"
        "            float rgba[4] = {1.0f, 1.0f, 1.0f, 1.0f};\n"
        "        } uncharted_fill = [] {\n"
        "            UnchartedFill fill{};\n"
        "            const char* value = std::getenv(\"UNCHARTED_DEBUG_FILL_TARGET\");\n"
        "            if (!value || !*value) {\n"
        "                return fill;\n"
        "            }\n"
        "            char* end = nullptr;\n"
        "            fill.addr = std::strtoull(value, &end, 16);\n"
        "            if (end && *end == ':') {\n"
        "                const char* p = end + 1;\n"
        "                for (int k = 0; k < 4 && *p; ++k) {\n"
        "                    fill.rgba[k] = std::strtof(p, &end);\n"
        "                    p = end;\n"
        "                    while (*p == ',' || *p == ' ') {\n"
        "                        ++p;\n"
        "                    }\n"
        "                }\n"
        "            }\n"
        "            fill.on = fill.addr != 0;\n"
        "            return fill;\n"
        "        }();\n"
        "        if (uncharted_fill.on) {\n"
        "            for (const auto& img_desc : cs.images) {\n"
        "                const auto sharp = img_desc.GetSharp(cs);\n"
        "                if (sharp.Address() != uncharted_fill.addr) {\n"
        "                    continue;\n"
        "                }\n"
        "                VideoCore::TextureCache::ImageDesc image_desc(sharp, img_desc);\n"
        "                const auto image_id = texture_cache.FindImage(image_desc);\n"
        "                auto& fill_image = texture_cache.GetImage(image_id);\n"
        "                vk::ClearValue fill_value{};\n"
        "                for (u32 k = 0; k < 4; ++k) {\n"
        "                    fill_value.color.float32[k] = uncharted_fill.rgba[k];\n"
        "                }\n"
        "                std::fprintf(stderr, \"[uncharted-fill] addr=%#llx rgba=%.3f,%.3f,%.3f,%.3f\\n\",\n"
        "                             static_cast<unsigned long long>(uncharted_fill.addr),\n"
        "                             uncharted_fill.rgba[0], uncharted_fill.rgba[1],\n"
        "                             uncharted_fill.rgba[2], uncharted_fill.rgba[3]);\n"
        "                runtime.ClearImage(&fill_image, image_desc.view_info.range, fill_value);\n"
        "            }\n"
        "        }\n"
        "    }\n\n"
        "\n    ResetBindings(true);\n    scheduler.KickRecording();\n}\n",
    )


ANCH_TICK = (
    '    UnchartedTickWork::Record("dispatch", cs.pgm_hash, 0, dim_x, dim_y, dim_z);\n'
)
BARRIER_BLOCK = r'''    // UNCHARTED_COMPUTE_FULL_BARRIER (debug): full memory barrier before each direct dispatch.
    static const bool uncharted_full_barrier = [] {
        const char* value = std::getenv("UNCHARTED_COMPUTE_FULL_BARRIER");
        return value && value[0] == '1';
    }();
    if (uncharted_full_barrier) {
        scheduler.Record([](vk::CommandBuffer cmdbuf) {
            const vk::MemoryBarrier2 mb{
                .srcStageMask = vk::PipelineStageFlagBits2::eAllCommands,
                .srcAccessMask = vk::AccessFlagBits2::eMemoryWrite,
                .dstStageMask = vk::PipelineStageFlagBits2::eAllCommands,
                .dstAccessMask = vk::AccessFlagBits2::eMemoryRead | vk::AccessFlagBits2::eMemoryWrite,
            };
            cmdbuf.pipelineBarrier2(vk::DependencyInfo{
                .memoryBarrierCount = 1,
                .pMemoryBarriers = &mb,
            });
        });
    }
'''


def patch_compute_full_barrier(root: Path) -> None:
    """UNCHARTED_COMPUTE_FULL_BARRIER=1 (debug test, zero cost off): a full memory barrier
    (ALL_COMMANDS / MEMORY_WRITE -> ALL_COMMANDS / MEMORY_READ|MEMORY_WRITE) is recorded before
    each direct compute dispatch, so buffer-device-address and SRT stores of an earlier dispatch
    are ordered before later reads. UNCHARTED_COMPUTE_TRACE_UD=<hex pgm hash>: print the first 16
    user-data dwords of each dispatch of that shader (the flattened user data, with its pointers)."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "UNCHARTED_COMPUTE_FULL_BARRIER" not in text:
        _edit_u2_srt(
            path,
            ANCH_TICK,
            BARRIER_BLOCK + ANCH_TICK,
        )
    if "uncharted_ud_hash" not in text:
        _edit_u2_srt(
            path,
            "void Rasterizer::DispatchRecord(const ComputePipeline* pipeline) {\n",
            "void Rasterizer::DispatchRecord(const ComputePipeline* pipeline) {\n"
            "    // UNCHARTED_COMPUTE_TRACE_UD=<hex pgm hash>: first 16 user-data dwords of each dispatch.\n"
            "    {\n"
            "        const auto& ud_cs = pipeline->GetStage(Shader::SwStage::Compute);\n"
            "        static const u64 uncharted_ud_hash = [] {\n"
            "            const char* value = std::getenv(\"UNCHARTED_COMPUTE_TRACE_UD\");\n"
            "            return value && *value ? std::strtoull(value, nullptr, 16) : u64{0};\n"
            "        }();\n"
            "        static std::atomic<u32> uncharted_ud_lines{0};\n"
            "        if (uncharted_ud_hash && ud_cs.pgm_hash == uncharted_ud_hash &&\n"
            "            ud_cs.flattened_ud_buf.size() >= 16 && uncharted_ud_lines.fetch_add(1) < 64) {\n"
            "            const u32* ud = ud_cs.flattened_ud_buf.data();\n"
            "            std::fprintf(stderr, \"[uncharted-cs-ud] pgm=%016llx ud=\",\n"
            "                         static_cast<unsigned long long>(ud_cs.pgm_hash));\n"
            "            for (u32 k = 0; k < 16; ++k) {\n"
            "                std::fprintf(stderr, \" %08x\", ud[k]);\n"
            "            }\n"
            "            std::fprintf(stderr, \"\\n\");\n"
            "        }\n"
            "    }\n",
        )


def patch_buffer_range_trace(root: Path) -> None:
    """UNCHARTED_TRACE_BUFRANGE=<hex start>-<hex end>[,...] (opt-in, trace only, zero cost off):
    logs every buffer-cache event touching a watched guest range, in stderr order (so it
    interleaves with the [uncharted-draw] lines): bind (stream or arena path, with the guest bytes
    copied for the stream path and the arena identity), GPU-dirty marks, guest->GPU uploads
    (SynchronizeMemory, with the guest bytes), GPU->guest downloads, and CPU invalidations. Capped
    at 200000 lines."""
    path = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if "UnchartedBufRange" in text:
        return
    helper = r"""// UNCHARTED_TRACE_BUFRANGE (opt-in trace): buffer-cache events touching watched guest ranges.
namespace UnchartedBufRange {
struct Span {
    u64 lo;
    u64 hi;
};
inline const std::vector<Span>& Spans() {
    static const std::vector<Span> spans = [] {
        std::vector<Span> out;
        const char* p = std::getenv("UNCHARTED_TRACE_BUFRANGE");
        while (p && *p) {
            char* end = nullptr;
            const u64 lo = std::strtoull(p, &end, 16);
            if (end == p || *end != '-') {
                break;
            }
            p = end + 1;
            const u64 hi = std::strtoull(p, &end, 16);
            out.push_back({lo, hi});
            p = end;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return out;
    }();
    return spans;
}
inline bool Hit(u64 addr, u64 size) {
    for (const auto& s : Spans()) {
        if (addr < s.hi && addr + size > s.lo) {
            return true;
        }
    }
    return false;
}
inline void Log(const char* site, u64 addr, u64 size, const char* detail) {
    static std::atomic<u64> seq{0};
    static std::atomic<u64> lines{0};
    // UNCHARTED_TRACE_BUFRANGE_FLIP=<n>: only events while the guest flip count is n.
    static const u64 flip_env = [] {
        const char* v = std::getenv("UNCHARTED_TRACE_BUFRANGE_FLIP");
        return v && *v ? std::strtoull(v, nullptr, 10) : ~u64{0};
    }();
    if (flip_env != ~u64{0} && Vulkan::FrameCapture::FlipCount() != flip_env) {
        return;
    }
    if (lines.fetch_add(1, std::memory_order_relaxed) >= 200000) {
        return;
    }
    u8 guest[16]{};
    const bool guest_ok = Core::Memory::Instance()->CopySparseMemory(addr, guest, sizeof(guest));
    std::fprintf(stderr,
                 "[bufrange] seq=%llu site=%s addr=%#llx size=%llu %s guest16_ok=%d guest16=",
                 static_cast<unsigned long long>(seq.fetch_add(1) + 1), site,
                 static_cast<unsigned long long>(addr), static_cast<unsigned long long>(size),
                 detail, guest_ok ? 1 : 0);
    for (const u8 b : guest) {
        std::fprintf(stderr, "%02x", b);
    }
    std::fprintf(stderr, "\n");
    std::fflush(stderr);
}
inline bool FlipGate() {
    static const u64 flip_env = [] {
        const char* v = std::getenv("UNCHARTED_TRACE_BUFRANGE_FLIP");
        return v && *v ? std::strtoull(v, nullptr, 10) : ~u64{0};
    }();
    return flip_env == ~u64{0} || Vulkan::FrameCapture::FlipCount() == flip_env;
}
inline bool ReadbackEnabled() {
    static const bool on = [] {
        const char* v = std::getenv("UNCHARTED_BUFRANGE_READBACK");
        return v && v[0] == '1';
    }();
    return on;
}
inline void LogBytes(const char* site, u64 addr, u64 size) {
    if (!FlipGate()) {
        return;
    }
    std::vector<u8> bytes(static_cast<size_t>(size));
    const bool ok = Core::Memory::Instance()->CopySparseMemory(addr, bytes.data(), size);
    u64 nonzero_dwords = 0;
    for (u64 i = 0; i + 4 <= size; i += 4) {
        u32 w = 0;
        std::memcpy(&w, bytes.data() + i, 4);
        nonzero_dwords += w != 0 ? 1 : 0;
    }
    std::fprintf(stderr, "[bufrange-bytes] site=%s addr=%#llx size=%llu copy_ok=%d nonzero_dwords=%llu first1024=",
                 site, static_cast<unsigned long long>(addr), static_cast<unsigned long long>(size),
                 ok ? 1 : 0, static_cast<unsigned long long>(nonzero_dwords));
    for (u64 i = 0; i < 1024 && i < size; ++i) {
        std::fprintf(stderr, "%02x", bytes[i]);
    }
    std::fprintf(stderr, "\\n");
    std::fflush(stderr);
}
} // namespace UnchartedBufRange

"""
    anchor='#include "video_core/renderer_vulkan/vk_graphics_pipeline.h"\n'
    assert text.count(anchor)==1, text.count(anchor)
    text=text.replace(anchor, anchor+"#include <vector>\n#include \"video_core/renderer_vulkan/vk_frame_capture.h\"\n"+"\n"+helper,1)
    def ins_after(old,new,label):
        nonlocal text
        assert text.count(old)==1, (label, text.count(old))
        text=text.replace(old,old+new,1)
    ins_after("void BufferCache::InvalidateMemory(VAddr device_addr, u64 size, bool assume_locks) {\n",
        "    if (UnchartedBufRange::Hit(device_addr, size)) {\n"
        "        UnchartedBufRange::Log(\"cpu-invalidate\", device_addr, size, \"\");\n"
        "    }\n", "invalidate")
    ins_after("void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {\n",
        "    if (UnchartedBufRange::Hit(device_addr, size)) {\n"
        "        UnchartedBufRange::Log(\"gpu-to-guest-download\", device_addr, size, \"\");\n"
        "    }\n", "download")
    ins_after("bool BufferCache::SynchronizeMemory(const Buffer* arena, VAddr device_addr, u32 size,\n"
        "                                    bool is_written, bool is_texel_buffer) {\n",
        "    if (UnchartedBufRange::Hit(device_addr, size)) {\n"
        "        UnchartedBufRange::Log(\"upload-guest-to-gpu\", device_addr, size,\n"
        "                               is_written ? \"written\" : \"read\");\n"
        "    }\n", "upload")
    ins_after("    texture_cache.ResolveReadbacks(device_addr, size, true, ReadbackSource::BufferObtain);\n",
        "    const bool uncharted_watch = UnchartedBufRange::Hit(device_addr, size);\n"
        "    // UNCHARTED_BUFRANGE_READBACK=1 (opt-in, watched read binds only): download the GPU-dirty\n"
        "    // bytes of the range into the guest copy first (synchronous), then log the 128 bytes.\n"
        "    if (uncharted_watch && !is_written && UnchartedBufRange::ReadbackEnabled() &&\n"
        "        UnchartedBufRange::FlipGate()) {\n"
        "        const u64 first = device_addr >> block_shift;\n"
        "        const u64 last = (device_addr + size - 1) >> block_shift;\n"
        "        DownloadMemory(GetArena(first, last), device_addr, size);\n"
        "        UnchartedBufRange::LogBytes(\"readback\", device_addr, size);\n"
        "    }\n"
        "    if (uncharted_watch) {\n"
        "        UnchartedBufRange::Log(\"bind-enter\", device_addr, size,\n"
        "                               is_written ? \"written\" : \"read\");\n"
        "    }\n", "bind-enter")
    ins_after("        stream_buffer.Commit();\n        return {&stream_buffer, offset};\n",
        "", "stream-commit-marker")  # marker only (no-op), keeps the anchor known
    ins_after("    SynchronizeMemory(arena, device_addr, size, is_written, is_texel_buffer);\n",
        "    if (uncharted_watch) {\n"
        "        UnchartedBufRange::Log(\"bind-arena\", device_addr, size,\n"
        "                               is_written ? \"written\" : \"read\");\n"
        "    }\n", "bind-arena")
    ins_after("    if (is_written) {\n        gpu_modified_ranges.Add(device_addr, size);\n    }\n",
        "    if (uncharted_watch && is_written) {\n"
        "        UnchartedBufRange::Log(\"gpu-dirty-mark\", device_addr, size, \"\");\n"
        "    }\n", "gpu-dirty")
    path.write_text(text, encoding="utf-8")
    print("buffer range trace patched")


def patch_draw_trace_max(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS_MAX=<n> (opt-in, trace only, default 200): the per-frame print cap
    of the draw trace. Unset keeps 200."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "uncharted_max_draws" in text:
        return
    _edit_u2_srt(
        path,
        "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
        "                (!uncharted_vs_env || vs_info.pgm_hash == uncharted_vs_env) &&\n"
        "                uncharted_printed.fetch_add(1) < 200) {\n",
        "            static const u32 uncharted_max_draws = [] {\n"
        "                const char* value = std::getenv(\"UNCHARTED_TRACE_DRAWS_MAX\");\n"
        "                return value && *value ? u32(std::strtoul(value, nullptr, 10)) : 200u;\n"
        "            }();\n"
        "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
        "                (!uncharted_vs_env || vs_info.pgm_hash == uncharted_vs_env) &&\n"
        "                uncharted_printed.fetch_add(1) < uncharted_max_draws) {\n",
    )


def patch_debug_equal_as_lequal(root: Path) -> None:
    """UNCHARTED_DEBUG_EQUAL_AS_LEQUAL=1 (debug only, zero cost off): depth compare EQUAL becomes
    LESS_OR_EQUAL for every draw. Tests whether the lit passes (EQUAL against the G-buffer depth,
    no depth write) are discarded by an exact-depth mismatch. Dynamic state only."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "UnchartedDebugEqualAsLequal" in text:
        return
    _edit_u2_srt(
        path,
        "void Rasterizer::UpdateDepthStencilState() const {\n",
        "// UNCHARTED_DEBUG_EQUAL_AS_LEQUAL=1 (debug only): EQUAL depth tests become LESS_OR_EQUAL.\n"
        "static bool UnchartedDebugEqualAsLequal() {\n"
        "    static const bool enabled = [] {\n"
        "        const char* value = std::getenv(\"UNCHARTED_DEBUG_EQUAL_AS_LEQUAL\");\n"
        "        return value && value[0] == '1';\n"
        "    }();\n"
        "    return enabled;\n"
        "}\n\n"
        "void Rasterizer::UpdateDepthStencilState() const {\n",
    )
    _edit_u2_srt(
        path,
        "        dynamic_state.SetDepthCompareOp(LiverpoolToVK::CompareOp(regs.depth_control.depth_func));\n",
        "        const bool uncharted_equal = UnchartedDebugEqualAsLequal() &&\n"
        "                                     regs.depth_control.depth_func == AmdGpu::CompareFunc::Equal;\n"
        "        dynamic_state.SetDepthCompareOp(\n"
        "            uncharted_equal ? vk::CompareOp::eLessOrEqual\n"
        "                            : LiverpoolToVK::CompareOp(regs.depth_control.depth_func));\n",
    )


def patch_debug_vs_fullscreen(root: Path) -> None:
    """UNCHARTED_DEBUG_VS_FULLSCREEN=<hex VS hash>[,...] (debug only, zero cost off): for the vertex
    shaders in the list, Position0 is replaced by a screen-covering probe chosen from VertexId % 3:
    x = 3 for id % 3 == 1 else -1, y = 3 for id % 3 == 2 else -1, z = 0.5, w = 1. Draws of those
    shaders then cover the screen (if rasterized), so their colour (UNCHARTED_DEBUG_DRAW_FLAT for
    the matching PS) shows whether the draw reaches the framebuffer. Folded into the cache version
    (patch_debug_vs_fullscreen_cache)."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    text = emit.read_text(encoding="utf-8")
    if "UnchartedDebugVsFullscreen" in text:
        return
    helper = r"""// UNCHARTED_DEBUG_VS_FULLSCREEN=<hex VS hash>[,...] (debug only): screen-covering probe positions.
static bool UnchartedDebugVsFullscreen(u64 hash) {
    static const std::vector<u64> targets = [] {
        std::vector<u64> out;
        const char* p = std::getenv("UNCHARTED_DEBUG_VS_FULLSCREEN");
        while (p && *p) {
            char* end = nullptr;
            const u64 h = std::strtoull(p, &end, 16);
            if (end == p) {
                ++p;
                continue;
            }
            out.push_back(h);
            p = end;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return out;
    }();
    for (const u64 h : targets) {
        if (h == hash) {
            return true;
        }
    }
    return false;
}

void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {
    if (attr == IR::Attribute::Position0 && ctx.info.sw_stage == SwStage::Vertex &&
        UnchartedDebugVsFullscreen(ctx.info.pgm_hash)) {
        const Id vid = ctx.OpLoad(ctx.U32[1], ctx.vertex_index);
        const Id mod = ctx.OpUMod(ctx.U32[1], vid, ctx.ConstU32(3u));
        const Id is1 = ctx.OpIEqual(ctx.U1[1], mod, ctx.ConstU32(1u));
        const Id is2 = ctx.OpIEqual(ctx.U1[1], mod, ctx.ConstU32(2u));
        switch (element) {
        case 0:
            value = ctx.OpSelect(ctx.F32[1], is1, ctx.ConstF32(3.0f), ctx.ConstF32(-1.0f));
            break;
        case 1:
            value = ctx.OpSelect(ctx.F32[1], is2, ctx.ConstF32(3.0f), ctx.ConstF32(-1.0f));
            break;
        case 2:
            value = ctx.ConstF32(0.5f);
            break;
        default:
            value = ctx.ConstF32(1.0f);
            break;
        }
    }
"""
    head = "void EmitSetAttribute(EmitContext& ctx, IR::Attribute attr, Id value, u32 element) {\n"
    if text.count(head) != 1:
        raise SystemExit(f"could not find EmitSetAttribute head in {emit}")
    text = text.replace(head, helper, 1)
    if "#include <vector>" not in text:
        text = text.replace("#include <magic_enum/magic_enum.hpp>\n",
                            "#include <magic_enum/magic_enum.hpp>\n#include <vector>\n", 1)
    emit.write_text(text, encoding="utf-8")


def patch_debug_vs_fullscreen_cache(root: Path) -> None:
    """Fold UNCHARTED_DEBUG_VS_FULLSCREEN into the pipeline cache version (fragment and vertex
    modules change). Same version constant as UNCHARTED_DEBUG_DRAW_FLAT."""
    serial = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    text = serial.read_text(encoding="utf-8")
    old = '    const u32 flat_version = std::getenv("UNCHARTED_DEBUG_DRAW_FLAT") ? 20000u : 0u;\n'
    new = ('    const u32 flat_version = (std::getenv("UNCHARTED_DEBUG_DRAW_FLAT") ||\n'
           '                              std::getenv("UNCHARTED_DEBUG_VS_FULLSCREEN"))\n'
           '                                 ? 20000u : 0u;\n')
    if new in text:
        return
    if text.count(old) != 1:
        raise SystemExit(f"could not find flat_version in {serial}")
    serial.write_text(text.replace(old, new, 1), encoding="utf-8")


def patch_debug_vs_rawpos(root: Path) -> None:
    """UNCHARTED_DEBUG_VS_RAWPOS=<hex VS hash>[,...] (debug only, zero cost off): every F32x3 buffer
    load of the listed vertex shaders is replaced by load * UNCHARTED_DEBUG_VS_RAWPOS_SCALE
    (default 0.01) + (UNCHARTED_DEBUG_VS_RAWPOS_OFFSET=x,y; default 0,0; z unchanged). The VS's own
    matrix still applies. Zero vertex data then collapses to the matrix translation; sane data
    gives a spread-out cloud. Not folded into the cache version: use a fresh cache dir."""
    emit = root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    text = emit.read_text(encoding="utf-8")
    if "UnchartedRawPos" in text:
        return
    helper = r"""// UNCHARTED_DEBUG_VS_RAWPOS (debug only): scale the raw vertex F32x3 loads of listed VS hashes.
static bool UnchartedDebugRawPosHash(u64 hash) {
    static const std::vector<u64> targets = [] {
        std::vector<u64> out;
        const char* p = std::getenv("UNCHARTED_DEBUG_VS_RAWPOS");
        while (p && *p) {
            char* end = nullptr;
            const u64 h = std::strtoull(p, &end, 16);
            if (end == p) {
                ++p;
                continue;
            }
            out.push_back(h);
            p = end;
            while (*p == ',' || *p == ' ') {
                ++p;
            }
        }
        return out;
    }();
    for (const u64 h : targets) {
        if (h == hash) {
            return true;
        }
    }
    return false;
}

static Id UnchartedRawPos(EmitContext& ctx, Id raw) {
    if (ctx.info.sw_stage != SwStage::Vertex || !UnchartedDebugRawPosHash(ctx.info.pgm_hash)) {
        return raw;
    }
    static const float scale = [] {
        const char* v = std::getenv("UNCHARTED_DEBUG_VS_RAWPOS_SCALE");
        return v && *v ? std::strtof(v, nullptr) : 0.01f;
    }();
    static const float off_x = [] {
        const char* v = std::getenv("UNCHARTED_DEBUG_VS_RAWPOS_OFFSET");
        return v && *v ? std::strtof(v, nullptr) : 0.0f;
    }();
    static const float off_y = [] {
        const char* v = std::getenv("UNCHARTED_DEBUG_VS_RAWPOS_OFFSET");
        if (!v || !*v) {
            return 0.0f;
        }
        const char* comma = std::strchr(v, ',');
        return comma ? std::strtof(comma + 1, nullptr) : 0.0f;
    }();
    const Id scaled = ctx.OpFMul(ctx.F32[3], raw, ctx.ConstF32(scale, scale, scale));
    return ctx.OpFAdd(ctx.F32[3], scaled, ctx.ConstF32(off_x, off_y, 0.0f));
}

Id EmitLoadBufferF32x3(EmitContext& ctx, IR::Inst* inst, u32 handle, Id address) {
"""
    head="Id EmitLoadBufferF32x3(EmitContext& ctx, IR::Inst* inst, u32 handle, Id address) {\n"
    assert text.count(head)==1, text.count(head)
    text=text.replace(head,helper,1)
    ret="    return EmitLoadBufferB32xN<3, PointerType::F32>(ctx, inst, handle, address);\n"
    assert text.count(ret)==1, text.count(ret)
    text=text.replace(ret,"    const Id raw = EmitLoadBufferB32xN<3, PointerType::F32>(ctx, inst, handle, address);\n    return UnchartedRawPos(ctx, raw);\n",1)
    if "#include <cstring>" not in text:
        text=text.replace("#include <magic_enum/magic_enum.hpp>\n","#include <magic_enum/magic_enum.hpp>\n#include <cstring>\n",1)
    emit.write_text(text, encoding="utf-8")


def patch_draw_trace_udfull(root: Path) -> None:
    """[uncharted-udfull] line per traced draw whose VS hash is in UNCHARTED_TRACE_UDFULL_VS
    (hex list, opt-in with UNCHARTED_TRACE_DRAWS): the complete flattened user data of that VS
    (flat_dwords words, hex), so the matrix reads can be decoded offline."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-udfull]" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    {\n"
        "                        static const std::vector<u64> uncharted_udfull_vs = [] {\n"
        "                            std::vector<u64> out;\n"
        "                            const char* p = std::getenv(\"UNCHARTED_TRACE_UDFULL_VS\");\n"
        "                            while (p && *p) {\n"
        "                                char* end = nullptr;\n"
        "                                const u64 h = std::strtoull(p, &end, 16);\n"
        "                                if (end == p) {\n"
        "                                    ++p;\n"
        "                                    continue;\n"
        "                                }\n"
        "                                out.push_back(h);\n"
        "                                p = end;\n"
        "                                while (*p == ',' || *p == ' ') {\n"
        "                                    ++p;\n"
        "                                }\n"
        "                            }\n"
        "                            return out;\n"
        "                        }();\n"
        "                        bool uncharted_want = false;\n"
        "                        for (const u64 h : uncharted_udfull_vs) {\n"
        "                            uncharted_want |= h == vs_info.pgm_hash;\n"
        "                        }\n"
        "                        if (uncharted_want) {\n"
        "                            const auto full = vs_info.FlatUserData();\n"
        "                            std::fprintf(stderr,\n"
        "                                         \"[uncharted-udfull] flip=%llu draw=%u vs=%016llx n=%zu ud=\",\n"
        "                                         static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                         static_cast<unsigned long long>(vs_info.pgm_hash),\n"
        "                                         full.size());\n"
        "                            for (const u32 w : full) {\n"
        "                                std::fprintf(stderr, \" %08x\", w);\n"
        "                            }\n"
        "                            std::fprintf(stderr, \"\\n\");\n"
        "                        }\n"
        "                    }\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_draw_trace_matrix_mem(root: Path) -> None:
    """[uncharted-matrix] line per traced draw whose VS hash is in UNCHARTED_TRACE_UDFULL_VS:
    the guest pointer built from flat user-data dwords 20-21 (the table that ReadConst(#0..#12)
    reads the position coefficients from; 40-bit base) and the first 16 dwords of that table, read
    with CopySparseMemory (CPU-side copy), as hex and float. Also the dwords 16-17 pointer."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-matrix]" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    {\n"
        "                        static const std::vector<u64> uncharted_mat_vs = [] {\n"
        "                            std::vector<u64> out;\n"
        "                            const char* p = std::getenv(\"UNCHARTED_TRACE_UDFULL_VS\");\n"
        "                            while (p && *p) {\n"
        "                                char* end = nullptr;\n"
        "                                const u64 h = std::strtoull(p, &end, 16);\n"
        "                                if (end == p) {\n"
        "                                    ++p;\n"
        "                                    continue;\n"
        "                                }\n"
        "                                out.push_back(h);\n"
        "                                p = end;\n"
        "                                while (*p == ',' || *p == ' ') {\n"
        "                                    ++p;\n"
        "                                }\n"
        "                            }\n"
        "                            return out;\n"
        "                        }();\n"
        "                        bool uncharted_mat = false;\n"
        "                        for (const u64 h : uncharted_mat_vs) {\n"
        "                            uncharted_mat |= h == vs_info.pgm_hash;\n"
        "                        }\n"
        "                        const auto mfull = vs_info.FlatUserData();\n"
        "                        if (uncharted_mat && mfull.size() >= 22) {\n"
        "                            const u64 mp20 = (u64(mfull[21]) << 32 | mfull[20]) & 0xffffffffffull;\n"
        "                            const u64 mp16 = (u64(mfull[17]) << 32 | mfull[16]) & 0xffffffffffull;\n"
        "                            u32 t20[16]{}, t16[16]{};\n"
        "                            const bool ok20 = mp20 && memory->CopySparseMemory(mp20, reinterpret_cast<u8*>(t20), sizeof(t20));\n"
        "                            const bool ok16 = mp16 && memory->CopySparseMemory(mp16, reinterpret_cast<u8*>(t16), sizeof(t16));\n"
        "                            std::fprintf(stderr,\n"
        "                                         \"[uncharted-matrix] flip=%llu draw=%u vs=%016llx p20=%#llx ok20=%d p16=%#llx ok16=%d t20=\",\n"
        "                                         static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                         static_cast<unsigned long long>(vs_info.pgm_hash),\n"
        "                                         static_cast<unsigned long long>(mp20), ok20 ? 1 : 0,\n"
        "                                         static_cast<unsigned long long>(mp16), ok16 ? 1 : 0);\n"
        "                            for (const u32 w : t20) {\n"
        "                                std::fprintf(stderr, \" %08x\", w);\n"
        "                            }\n"
        "                            std::fprintf(stderr, \" t16=\");\n"
        "                            for (const u32 w : t16) {\n"
        "                                std::fprintf(stderr, \" %08x\", w);\n"
        "                            }\n"
        "                            std::fprintf(stderr, \"\\n\");\n"
        "                        }\n"
        "                    }\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_debug_skip_ps_and_stencil(root: Path) -> None:
    """UNCHARTED_DEBUG_SKIP_PS=<hex PS hash>[,...] (debug only, zero cost off): draws whose fragment
    shader is in the list are not recorded (DrawRecord returns before any recording). [uncharted-stencil]
    line per traced draw (opt-in with UNCHARTED_TRACE_DRAWS): stencil enable, front/back funcs,
    fail/zpass/zfail ops, test value, read mask, write mask."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "UnchartedSkipPs" not in text:
        _edit_u2_srt(
            path,
            "void Rasterizer::DrawRecord(const GraphicsPipeline* pipeline, const PreparedDraw* used_prepared,\n",
            "// UNCHARTED_DEBUG_SKIP_PS=<hex PS hash>[,...] (debug only): listed fragment shaders are not drawn.\n"
            "static bool UnchartedSkipPs(u64 hash) {\n"
            "    static const std::vector<u64> skip = [] {\n"
            "        std::vector<u64> out;\n"
            "        const char* p = std::getenv(\"UNCHARTED_DEBUG_SKIP_PS\");\n"
            "        while (p && *p) {\n"
            "            char* end = nullptr;\n"
            "            const u64 h = std::strtoull(p, &end, 16);\n"
            "            if (end == p) {\n"
            "                ++p;\n"
            "                continue;\n"
            "            }\n"
            "            out.push_back(h);\n"
            "            p = end;\n"
            "            while (*p == ',' || *p == ' ') {\n"
            "                ++p;\n"
            "            }\n"
            "        }\n"
            "        return out;\n"
            "    }();\n"
            "    for (const u64 h : skip) {\n"
            "        if (h == hash) {\n"
            "            return true;\n"
            "        }\n"
            "    }\n"
            "    return false;\n"
            "}\n\n"
            "void Rasterizer::DrawRecord(const GraphicsPipeline* pipeline, const PreparedDraw* used_prepared,\n",
        )
        _edit_u2_srt(
            path,
            "    const auto& regs = Regs();\n    // gow3: the pass copying",
            "    const auto& regs = Regs();\n"
            "    if (const auto* uncharted_ps = pipeline->GetStages()[u32(Shader::SwStage::Fragment)];\n"
            "        uncharted_ps && UnchartedSkipPs(uncharted_ps->pgm_hash)) {\n"
            "        return;\n"
            "    }\n"
            "    // gow3: the pass copying",
        )
    if "[uncharted-stencil]" not in path.read_text(encoding="utf-8"):
        _edit_u2_srt(
            path,
            "                    const auto ud = vs_info.FlatUserData();\n",
            "                    std::fprintf(stderr,\n"
            "                                 \"[uncharted-stencil] flip=%llu draw=%u en=%u ref_func=%u \"\n"
            "                                 \"bf_func=%u fail=%u zpass=%u zfail=%u test=%u mask=%u wmask=%u\\n\",\n"
            "                                 static_cast<unsigned long long>(flip_now), in_frame,\n"
            "                                 u32(regs.depth_control.stencil_enable),\n"
            "                                 u32(regs.depth_control.stencil_ref_func),\n"
            "                                 u32(regs.depth_control.stencil_bf_func),\n"
            "                                 u32(regs.stencil_control.stencil_fail_front),\n"
            "                                 u32(regs.stencil_control.stencil_zpass_front),\n"
            "                                 u32(regs.stencil_control.stencil_zfail_front),\n"
            "                                 u32(regs.stencil_ref_front.stencil_test_val),\n"
            "                                 u32(regs.stencil_ref_front.stencil_mask),\n"
            "                                 u32(regs.stencil_ref_front.stencil_write_mask));\n"
            "                    const auto ud = vs_info.FlatUserData();\n",
        )


def patch_frame_capture_at_flip(root: Path) -> None:
    """GOW3_CAPTURE_AT_FLIP=<n>[,<m>...] (opt-in, zero cost off): arm a frame capture at each listed
    guest flip count (the next full frame is recorded, as with GOW3_CAPTURE_TRIGGER). Lets a run
    capture before and after a chosen flip (for example 6000 and 8000) in one session."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_frame_capture.cpp"
    text = path.read_text(encoding="utf-8")
    if "GOW3_CAPTURE_AT_FLIP" in text:
        return
    anchor = "    if (!arm && every && captures_armed < max_captures && flip % every == 0) {\n"
    if text.count(anchor) != 1:
        raise SystemExit(f"could not find the capture arming anchor in {path}")
    block = (
        "    // GOW3_CAPTURE_AT_FLIP=<n>[,<m>...]: arm a capture at each listed guest flip count.\n"
        "    static const std::vector<u64> at_flips = [] {\n"
        "        std::vector<u64> out;\n"
        "        const char* p = std::getenv(\"GOW3_CAPTURE_AT_FLIP\");\n"
        "        while (p && *p) {\n"
        "            char* end = nullptr;\n"
        "            const u64 f = std::strtoull(p, &end, 10);\n"
        "            if (end == p) {\n"
        "                ++p;\n"
        "                continue;\n"
        "            }\n"
        "            out.push_back(f);\n"
        "            p = end;\n"
        "            while (*p == ',' || *p == ' ') {\n"
        "                ++p;\n"
        "            }\n"
        "        }\n"
        "        return out;\n"
        "    }();\n"
        "    if (!arm) {\n"
        "        for (const u64 f : at_flips) {\n"
        "            arm = arm || f == flip;\n"
        "        }\n"
        "    }\n"
    )
    text = text.replace(anchor, block + anchor, 1)
    if "#include <vector>" not in text:
        text = text.replace("#include <mutex>\n", "#include <mutex>\n#include <vector>\n", 1)
    path.write_text(text, encoding="utf-8")


def patch_draw_trace_depth_func(root: Path) -> None:
    """[uncharted-depth] line per traced draw (opt-in, with UNCHARTED_TRACE_DRAWS): the depth
    compare function (CompareFunc: 0 never 1 less 2 equal 3 lequal 4 greater 5 notequal 6 gequal
    7 always), depth bounds, and whether the draw writes depth."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-depth]" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    std::fprintf(stderr,\n"
        "                                 \"[uncharted-depth] flip=%llu draw=%u depth_func=%u \"\n"
        "                                 \"bounds=%u write=%u enable=%u\\n\",\n"
        "                                 static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                 u32(regs.depth_control.depth_func),\n"
        "                                 u32(regs.depth_control.depth_bounds_enable),\n"
        "                                 u32(regs.depth_control.depth_write_enable),\n"
        "                                 u32(regs.depth_control.depth_enable));\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_draw_trace_zrange(root: Path) -> None:
    """[uncharted-zrange] line per traced draw (opt-in, with UNCHARTED_TRACE_DRAWS): viewport 0
    depth range (zmin, zmax), the depth clear value and the depth-clear enable."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-zrange]" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    std::fprintf(stderr,\n"
        "                                 \"[uncharted-zrange] flip=%llu draw=%u zmin=%g zmax=%g \"\n"
        "                                 \"depth_clear=%g clear_en=%u depth=%#llx\\n\",\n"
        "                                 static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                 regs.viewport_depths[0].zmin, regs.viewport_depths[0].zmax,\n"
        "                                 regs.depth_clear, u32(regs.depth_render_control.depth_clear_enable),\n"
        "                                 static_cast<unsigned long long>(regs.depth_buffer.DepthAddress()));\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_draw_trace_ps_counts(root: Path) -> None:
    """[uncharted-ps] line per traced draw (opt-in, with UNCHARTED_TRACE_DRAWS): the fragment
    shader's image (texture) and buffer resource counts, and the VS's image count."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "[uncharted-ps] flip=" in path.read_text(encoding="utf-8"):
        return  # already applied (later patches insert before the same anchor)
    _edit_u2_srt(
        path,
        "                    const auto ud = vs_info.FlatUserData();\n",
        "                    if (const auto* ps_info = pipeline->GetStages()[u32(Shader::SwStage::Fragment)]) {\n"
        "                        std::fprintf(stderr,\n"
        "                                     \"[uncharted-ps] flip=%llu draw=%u ps=%016llx \"\n"
        "                                     \"ps_images=%zu ps_buffers=%zu vs_images=%zu vs_buffers=%zu\\n\",\n"
        "                                     static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                     static_cast<unsigned long long>(ps_info->pgm_hash),\n"
        "                                     ps_info->images.size(), ps_info->buffers.size(),\n"
        "                                     vs_info.images.size(), vs_info.buffers.size());\n"
        "                    }\n"
        "                    const auto ud = vs_info.FlatUserData();\n",
    )


def patch_debug_magenta_and_vs(root: Path) -> None:
    """Debug switches (opt-in, zero cost off):
    - UNCHARTED_DEBUG_DRAW_FLAT=<hex PS hash>: the pipeline for that fragment shader uses a
      hand-assembled module that writes constant magenta (1,0,1,1) to output 0. Folded into the
      shader cache version so cached modules are not reused.
    - [uncharted-vs] line per traced draw: VS buffer, image, DMA and flat-read counts (whether the
      VS vertex-pulls through SRT/buffers).
    - UNCHARTED_TRACE_DRAWS_VS=<hex VS hash>: trace the first frame in which a draw uses that VS,
      instead of the flip-number/index heuristic."""
    # The hand-assembled magenta module was replaced by the IR-level override
    # (patch_debug_draw_flat_ir). Restore the original fragment module line if an earlier run
    # wrote it, so the game never asserts when UNCHARTED_DEBUG_DRAW_FLAT is unset.
    pipe = root / "shadps4/video_core/renderer_vulkan/vk_graphics_pipeline.cpp"
    pipe_text = pipe.read_text(encoding="utf-8")
    if "UnchartedMagentaFragmentWords" in pipe_text:
        m0 = pipe_text.index("        static const u64 uncharted_flat_hash = [] {\n")
        m1 = pipe_text.index("                                     : modules[stage],\n", m0)
        m1 += len("                                     : modules[stage],\n")
        pipe_text = (pipe_text[:m0]
            + "        shader_stages.emplace_back(vk::PipelineShaderStageCreateInfo{\n"
            + "            .stage = vk::ShaderStageFlagBits::eFragment,\n"
            + "            .module = modules[stage],\n" + pipe_text[m1:])
        h0 = pipe_text.index("// UNCHARTED_DEBUG_DRAW_FLAT (debug only): hand-assembled")
        h1 = pipe_text.index("static constexpr std::array LogicalStageToStageBit = {\n", h0)
        pipe_text = pipe_text[:h0] + pipe_text[h1:]
        pipe.write_text(pipe_text, encoding="utf-8")
    serial = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    if "const u32 flat_version" not in serial.read_text(encoding="utf-8"):
      _edit_u2_srt(
        serial,
        "    return base + memory_version + bda_version + srt_version + u2_tsharp_version +\n",
        "    // UNCHARTED_DEBUG_DRAW_FLAT changes the fragment modules: never reuse the others.\n"
        "    const u32 flat_version = std::getenv(\"UNCHARTED_DEBUG_DRAW_FLAT\") ? 20000u : 0u;\n"
        "    return base + memory_version + bda_version + srt_version + u2_tsharp_version +\n"
        "           flat_version +\n",
    )
    raster = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    _edit_u2_srt(
        raster,
        "            uncharted_cur_indices.fetch_add(num_indices, std::memory_order_relaxed);\n",
        "            uncharted_cur_indices.fetch_add(num_indices, std::memory_order_relaxed);\n"
        "            static const u64 uncharted_vs_env = [] {\n"
        "                const char* value = std::getenv(\"UNCHARTED_TRACE_DRAWS_VS\");\n"
        "                return value && *value ? std::strtoull(value, nullptr, 16) : u64{0};\n"
        "            }();\n"
        "            if (uncharted_vs_env && vs_info.pgm_hash == uncharted_vs_env) {\n"
        "                u64 none = ~u64{0};\n"
        "                uncharted_chosen.compare_exchange_strong(none, flip_now);\n"
        "            }\n",
    )
    _edit_u2_srt(
        raster,
        "            if (uncharted_flip_env < 0 && in_frame >= 100 &&\n"
        "                uncharted_cur_indices.load(std::memory_order_relaxed) >= 2000000) {\n",
        "            if (uncharted_flip_env < 0 && !uncharted_vs_env && in_frame >= 100 &&\n"
        "                uncharted_cur_indices.load(std::memory_order_relaxed) >= 2000000) {\n",
    )
    _edit_u2_srt(
        raster,
        "int(sc.bottom_right_x), int(sc.bottom_right_y), ib_ok ? 1 : 0, ib16[0], ib16[1], ib16[2], ib16[3]);\n",
        "int(sc.bottom_right_x), int(sc.bottom_right_y), ib_ok ? 1 : 0, ib16[0], ib16[1], ib16[2], ib16[3]);\n"
        "                std::fprintf(stderr,\n"
        "                             \"[uncharted-vs] flip=%llu vs=%016llx buffers=%zu images=%zu \"\n"
        "                             \"dma=%d flat_reads=%zu\\n\",\n"
        "                             static_cast<unsigned long long>(flip_now),\n"
        "                             static_cast<unsigned long long>(vs_info.pgm_hash),\n"
        "                             vs_info.buffers.size(), vs_info.images.size(),\n"
        "                             int(vs_info.uses_dma), vs_info.flat_user_data_reads.size());\n",
    )


def patch_draw_trace_blend_vs_ud(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS=1 extension (opt-in, zero cost off; only inside the traced-draw block
    of DrawRecord, after the [uncharted-vs] line). Per traced draw prints:
    - [uncharted-blend]: RT0 blend enable, colour/alpha factors and functions, separate-alpha,
      blend_bypass, the target write mask (regs) and the pipeline key's blend/write mask, alpha-
      to-coverage (DB_SHADER_CONTROL alpha_to_mask_disable inverted), colour-control mode and rop3.
      GCN has no fixed-function alpha test (alpha kill is in the PS).
    - [uncharted-vbuf]: for each VS Info.buffers entry (max 8): the V# base, stride, num_records
      (via BufferResource::GetSharp), whether the V# is valid, whether a GPU-side write to the
      range is still pending (PendingWriteOverlaps: the guest copy may be stale), and the first
      64 bytes read with CopySparseMemory.
    - [uncharted-ud]: the first 64 dwords of the VS flat user data, as hex and as floats.
    """
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "UNCHARTED_TRACE_DRAWS extension: RT0 blend state" in path.read_text(encoding="utf-8"):
        return  # already applied (later patches insert inside this block)
    _edit_u2_srt(
        path,
        "                             int(vs_info.uses_dma), vs_info.flat_user_data_reads.size());\n"
        "                std::fflush(stderr);\n",
        "                             int(vs_info.uses_dma), vs_info.flat_user_data_reads.size());\n"
        r'''                // UNCHARTED_TRACE_DRAWS extension: RT0 blend state, VS buffers, VS user data.
                {
                    const auto& bc0 = regs.blend_control[0];
                    const auto& gkey = pipeline->GetGraphicsKey();
                    std::fprintf(
                        stderr,
                        "[uncharted-blend] flip=%llu draw=%u rt0=%#llx blend_en=%u "
                        "color_src=%u color_func=%u color_dst=%u alpha_src=%u alpha_func=%u "
                        "alpha_dst=%u separate=%u bypass=%u target_mask=%x key_blend_en=%u "
                        "key_write_mask=%x a2c_on=%u cb_mode=%u rop3=%#x\n",
                        static_cast<unsigned long long>(flip_now), in_frame,
                        static_cast<unsigned long long>(regs.color_buffers[0].Address()),
                        u32(bc0.enable), u32(bc0.color_src_factor), u32(bc0.color_func),
                        u32(bc0.color_dst_factor), u32(bc0.alpha_src_factor),
                        u32(bc0.alpha_func), u32(bc0.alpha_dst_factor),
                        u32(bc0.separate_alpha_blend),
                        u32(regs.color_buffers[0].info.blend_bypass),
                        regs.color_target_mask.GetMask(0), u32(gkey.blend_controls[0].enable),
                        static_cast<u32>(static_cast<VkColorComponentFlags>(gkey.write_masks[0])),
                        u32(!regs.depth_shader_control.alpha_to_mask_disable),
                        u32(regs.color_control.mode), u32(regs.color_control.rop3));
                    for (size_t bi = 0; bi < vs_info.buffers.size() && bi < 8; ++bi) {
                        const auto& br = vs_info.buffers[bi];
                        const AmdGpu::Buffer sharp = br.GetSharp(vs_info);
                        const u64 base = u64(sharp.base_address);
                        u32 data[16]{};
                        const bool copy_ok =
                            base && memory->CopySparseMemory(base, reinterpret_cast<u8*>(data),
                                                             sizeof(data));
                        const bool pending = base && PendingWriteOverlaps(base, sizeof(data));
                        std::fprintf(
                            stderr,
                            "[uncharted-vbuf] flip=%llu draw=%u vs=%016llx i=%zu type=%u "
                            "valid=%d base=%#llx stride=%u nrec=%u copy_ok=%d "
                            "pending_gpu_write=%d first64=",
                            static_cast<unsigned long long>(flip_now), in_frame,
                            static_cast<unsigned long long>(vs_info.pgm_hash), bi,
                            u32(br.buffer_type), sharp.Valid() ? 1 : 0,
                            static_cast<unsigned long long>(base), u32(sharp.stride),
                            u32(sharp.num_records), copy_ok ? 1 : 0, pending ? 1 : 0);
                        for (const u32 w : data) {
                            std::fprintf(stderr, " %08x", w);
                        }
                        std::fprintf(stderr, "\n");
                    }
                    const auto ud = vs_info.FlatUserData();
                    const size_t ud_n = ud.size() < 64 ? ud.size() : 64;
                    auto as_float = [](u32 w) {
                        union {
                            u32 u;
                            float f;
                        } cvt;
                        cvt.u = w;
                        return cvt.f;
                    };
                    std::fprintf(stderr,
                                 "[uncharted-ud] flip=%llu draw=%u vs=%016llx flat_dwords=%zu "
                                 "shown=%zu\n",
                                 static_cast<unsigned long long>(flip_now), in_frame,
                                 static_cast<unsigned long long>(vs_info.pgm_hash), ud.size(),
                                 ud_n);
                    for (size_t k = 0; k < ud_n; k += 4) {
                        u32 w[4]{};
                        for (size_t j = 0; j < 4 && k + j < ud_n; ++j) {
                            w[j] = ud[k + j];
                        }
                        std::fprintf(stderr,
                                     "[uncharted-ud] dw=%02zu hex %08x %08x %08x %08x "
                                     "float %g %g %g %g\n",
                                     k, w[0], w[1], w[2], w[3], as_float(w[0]), as_float(w[1]),
                                     as_float(w[2]), as_float(w[3]));
                    }
                }
'''
        "                std::fflush(stderr);\n",
    )


def patch_draw_trace_min_index(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS_MIN_IDX=<n> (opt-in, used only with UNCHARTED_TRACE_DRAWS): the
    200-draw print cap of the traced frame counts only draws with at least n indices, so a
    frame with many small draws still prints its large (terrain-sized) draws. Unset or 0 keeps
    the old behaviour (the static threshold is 0, so the test is always true)."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "uncharted_min_idx" in path.read_text(encoding="utf-8"):
        return
    _edit_u2_srt(
        path,
        "            if (flip_now == target && uncharted_printed.fetch_add(1) < 200) {\n",
        "            static const u32 uncharted_min_idx = [] {\n"
        "                const char* value = std::getenv(\"UNCHARTED_TRACE_DRAWS_MIN_IDX\");\n"
        "                return value && *value ? u32(std::strtoul(value, nullptr, 10)) : 0u;\n"
        "            }();\n"
        "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
        "                uncharted_printed.fetch_add(1) < 200) {\n",
    )


def patch_draw_trace_vs_filter(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS_VS=<hash> with UNCHARTED_TRACE_DRAWS_FLIP (opt-in, trace only): when
    a VS hash is given, the traced frame's 200-draw print cap counts only draws that use that VS,
    so every draw of that VS in the frame is printed. Without the VS variable the condition is
    unchanged."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    if "(!uncharted_vs_env || vs_info.pgm_hash == uncharted_vs_env)" in path.read_text(encoding="utf-8"):
        return  # already applied (patch_draw_trace_max rewrites the cap on the same line)
    _edit_u2_srt(
        path,
        "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
        "                uncharted_printed.fetch_add(1) < 200) {\n",
        "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
        "                (!uncharted_vs_env || vs_info.pgm_hash == uncharted_vs_env) &&\n"
        "                uncharted_printed.fetch_add(1) < 200) {\n",
    )


def patch_cs_table_trace(root: Path) -> None:
    """UNCHARTED_TRACE_CS_TABLE=1 (opt-in, evidence only, shader 0x43b8ee5e). At dispatch,
    prints the user-data table pointer (user data words 0..1), whether base>>40 is nonzero,
    the count word at base+8 (parent ReadConst dword #2), the first 16 dwords at base, and the
    224-byte struct at base+count*224 (the index-0 struct). Rate-limited to 16 dispatches."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    marker = "UNCHARTED_TRACE_CS_TABLE"
    if marker in path.read_text(encoding="utf-8"):
        return
    _edit_once(
        path,
        "                                    cs.flattened_ud_buf.data(), cs.flattened_ud_buf.size());\n",
        """                                    cs.flattened_ud_buf.data(), cs.flattened_ud_buf.size());
            // UNCHARTED_TRACE_CS_TABLE=1: table pointer and count of shader 0x43b8ee5e.
            static const bool uncharted_trace_table = [] {
                const char* value = std::getenv("UNCHARTED_TRACE_CS_TABLE");
                return value && value[0] && value[0] != '0';
            }();
            static std::atomic<u32> uncharted_table_lines{0};
            if (uncharted_trace_table && cs.pgm_hash == 0x43b8ee5e &&
                cs.flattened_ud_buf.size() > 16 && uncharted_table_lines.fetch_add(1) < 16) {
                const u32* ud = cs.flattened_ud_buf.data();
                const u64 table = u64{ud[0]} | (u64{ud[1]} << 32);
                u32 head[16]{};
                u32 count_word[2]{};
                const bool head_ok = memory->CopySparseMemory(table, reinterpret_cast<u8*>(head),
                                                              sizeof(head));
                const bool count_ok = memory->CopySparseMemory(
                    table + 8, reinterpret_cast<u8*>(count_word), sizeof(count_word));
                const u32 count = count_word[0];
                const u64 struct_base = table + u64{count} * 224;
                u32 record[56]{};
                const bool struct_ok =
                    count > 0 && memory->CopySparseMemory(struct_base,
                                                          reinterpret_cast<u8*>(record),
                                                          sizeof(record));
                std::fprintf(stderr,
                             "[uncharted-cs-table] base=%llx ud0=%08x ud1=%08x base>>40=%llu "
                             "head_ok=%d count=%u count_ok=%d struct_base=%llx struct_ok=%d\\n",
                             static_cast<unsigned long long>(table), ud[0], ud[1],
                             static_cast<unsigned long long>(table >> 40), head_ok ? 1 : 0,
                             count, count_ok ? 1 : 0,
                             static_cast<unsigned long long>(struct_base), struct_ok ? 1 : 0);
                std::fprintf(stderr, "[uncharted-cs-table]   head");
                for (u32 w : head) {
                    std::fprintf(stderr, " %08x", w);
                }
                std::fprintf(stderr, "\\n[uncharted-cs-table]   struct0");
                for (u32 w : record) {
                    std::fprintf(stderr, " %08x", w);
                }
                std::fprintf(stderr, "\\n");
                std::fflush(stderr);
            }
""",
        "CS table trace after CS input trace",
    )


def patch_arm64_srt_dependency_order(root: Path) -> None:
    """UNCHARTED_SRT_DEPENDENCY_ORDER (default 1; =0 disables). Retry ReadConst reads whose parent pointer
    slot was not yet assigned when the post-order scan visited them (flatten pass), so they
    resolve to bind-time slots instead of the dynamic BDA path. The shader cache version
    carries the switch (vk_pipeline_serialization.cpp adds 6000 when enabled)."""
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
        return !(value && value[0] == '0');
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
        if (original_count != 0) {
            LOG_WARNING(Render_Recompiler, "ARM64 SRT dependency retry {:#x}: resolved {}, remaining {}",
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
    if "const u32 srt_version" in serializer.read_text(encoding="utf-8"):
        return
    _replace_exact(
        serializer,
        """    return base + memory_version + bda_version + (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""",
        """    const u32 srt_version = Shader::UnchartedSrtDependencyOrderEnabled() ? 6000u : 0u;
    return base + memory_version + bda_version + srt_version +
           (Shader::WorkgroupSplitEnabled() ? 100u : 0u);
""",
    )


def patch_bda_fault_trace(root: Path) -> None:
    """UNCHARTED_TRACE_BDA=1: opt-in host log of each fault batch the GPU reported.

    Printed for batches with faults (first 300 lines) and a heartbeat every 600 batches.
    """
    path = root / "shadps4/video_core/buffer_cache/fault_manager.cpp"
    source = path.read_text(encoding="utf-8")
    if "#include <cstdio>\n" not in source:
        _edit_once(
            path,
            '#include "video_core/host_shaders/fault_buffer_process_comp.h"\n',
            '#include <atomic>\n#include <cstdio>\n#include <cstdlib>\n'
            '#include "video_core/host_shaders/fault_buffer_process_comp.h"\n',
            "fault manager includes",
        )
    _edit_once(
        path,
        "        const u32 fault_count = fault_buf[0];\n",
        """        const u32 fault_count = fault_buf[0];
        static const bool uncharted_trace_bda = [] {
            const char* value = std::getenv("UNCHARTED_TRACE_BDA");
            return value && value[0] && value[0] != '0';
        }();
        if (uncharted_trace_bda) {
            static std::atomic<u64> batches{0};
            static std::atomic<u32> lines{0};
            const u64 batch = batches.fetch_add(1, std::memory_order_relaxed);
            if ((fault_count > 0 || batch % 600 == 0) && lines.fetch_add(1) < 300) {
                std::fprintf(stderr,
                             "[uncharted-bda] batch=%llu area=%u faults=%u first=%#llx second=%#llx\\n",
                             static_cast<unsigned long long>(batch), area, fault_count,
                             static_cast<unsigned long long>(fault_count > 0 ? fault_buf[1] : 0),
                             static_cast<unsigned long long>(fault_count > 1 ? fault_buf[2] : 0));
                std::fflush(stderr);
            }
        }
""",
        "BDA fault batch trace",
    )


# gow3: UNCHARTED_TRACE_FLIP_SLOTS=1 (opt-in) prints "[flip-slot]" lines at flip submit, prepare,
# present and flip completion: guest slot address, slot label, previous index, prev-label reset
# and the prepared frame's copy tick. Without the variable each site costs one static bool test.
# Pixel evidence comes from the existing GOW3_DUMP_DIR + GOW3_FRAME_DUMP_EVERY path (guest_NNN and
# output_NNN raw files); the prepare line prints the dump index of its frame.
FLIP_SLOT_HELPER_OLD = "void VideoOutDriver::Flip(const Request& req) {\n"
FLIP_SLOT_HELPER_NEW = r'''// gow3: UNCHARTED_TRACE_FLIP_SLOTS=1 (opt-in) logs the flip slot path ("[flip-slot]" lines).
static bool FlipSlotTrace() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_TRACE_FLIP_SLOTS");
        return env && env[0] && env[0] != '0';
    }();
    return enabled;
}

void VideoOutDriver::Flip(const Request& req) {
'''
FLIP_SLOT_FLIP_OLD = (
    "    // save to prev buf index\n"
    "    port->prev_index = req.index;\n"
)
FLIP_SLOT_FLIP_NEW = r'''    if (FlipSlotTrace()) {
        const bool prev_reset = port->prev_index != -1 && !EarlyBufferRelease();
        const unsigned long long label = (port->buffer_labels && req.index >= 0)
                                             ? static_cast<unsigned long long>(port->buffer_labels[req.index])
                                             : 0ull;
        std::printf("[flip-slot] flip idx=%d prev_idx=%d prev_reset=%d label_idx=%llu early_release=%d flip_arg=%lld\n",
                    req.index, port->prev_index, prev_reset ? 1 : 0, label, EarlyBufferRelease() ? 1 : 0,
                    static_cast<long long>(req.flip_arg));
    }
    // save to prev buf index
    port->prev_index = req.index;
'''
FLIP_SLOT_SUBMIT_OLD = (
    "    {\n"
    "        std::scoped_lock lock{mutex};\n"
    "        requests.push({\n"
)
FLIP_SLOT_SUBMIT_NEW = r'''    if (FlipSlotTrace()) {
        const unsigned long long addr = index >= 0 ? static_cast<unsigned long long>(port->buffer_slots[index].address_left) : 0ull;
        const unsigned long long label = (port->buffer_labels && index >= 0)
                                             ? static_cast<unsigned long long>(port->buffer_labels[index])
                                             : 0ull;
        std::printf("[flip-slot] submit idx=%d flip_arg=%lld eop=%d addr=0x%llx prev_idx=%d label=%llu frame=%p\n",
                    index, static_cast<long long>(flip_arg), is_eop ? 1 : 0, addr, port->prev_index, label,
                    static_cast<void*>(frame));
    }
    {
        std::scoped_lock lock{mutex};
        requests.push({
'''
FLIP_SLOT_PREPARE_OLD = (
    "    frame->ready_tick = draw_scheduler.CurrentTick();\n"
    "    SubmitInfo info{};\n"
)
FLIP_SLOT_PREPARE_NEW = FLIP_SLOT_PREPARE_OLD + r'''    {
        static const bool flip_slot_trace = [] {
            const char* env = std::getenv("UNCHARTED_TRACE_FLIP_SLOTS");
            return env && env[0] && env[0] != '0';
        }();
        if (flip_slot_trace) {
            std::printf("[flip-slot] prepare seq=%u frame=%p ready_tick=%llu dump_index=%d\n", prepare_index,
                        static_cast<void*>(frame), static_cast<unsigned long long>(frame->ready_tick),
                        frame_dump ? frame_dump_index - 1 : -1);
        }
    }
'''
FLIP_SLOT_PRESENT_OLD = (
    "    // Present to swapchain.\n"
    "    {\n"
    "        std::scoped_lock submit_lock{Scheduler::submit_mutex};\n"
)
FLIP_SLOT_PRESENT_NEW = r'''    {
        static const bool flip_slot_trace = [] {
            const char* env = std::getenv("UNCHARTED_TRACE_FLIP_SLOTS");
            return env && env[0] && env[0] != '0';
        }();
        if (flip_slot_trace) {
            std::printf("[flip-slot] present frame=%p ready_tick=%llu reusing=%d game=%d\n",
                        static_cast<void*>(frame), static_cast<unsigned long long>(frame->ready_tick),
                        is_reusing_frame ? 1 : 0, is_game_frame ? 1 : 0);
        }
    }
    // Present to swapchain.
    {
        std::scoped_lock submit_lock{Scheduler::submit_mutex};
'''


def patch_flip_slot_trace(root: Path) -> None:
    """Opt-in UNCHARTED_TRACE_FLIP_SLOTS=1 flip slot trace (idempotent; zero cost when off)."""
    driver = root / "shadps4/core/libraries/videoout/driver.cpp"
    presenter = root / "shadps4/video_core/renderer_vulkan/vk_presenter.cpp"
    _edit_once(driver, FLIP_SLOT_HELPER_OLD, FLIP_SLOT_HELPER_NEW, "VideoOutDriver::Flip definition")
    _edit_once(driver, FLIP_SLOT_FLIP_OLD, FLIP_SLOT_FLIP_NEW, "flip prev-buffer bookkeeping")
    _edit_once(driver, FLIP_SLOT_SUBMIT_OLD, FLIP_SLOT_SUBMIT_NEW, "SubmitFlipInternal request push")
    _edit_once(presenter, FLIP_SLOT_PREPARE_OLD, FLIP_SLOT_PREPARE_NEW, "PrepareFrame ready tick")
    _edit_once(presenter, FLIP_SLOT_PRESENT_OLD, FLIP_SLOT_PRESENT_NEW, "Present swapchain submit")


UNCHARTED_FAULT_TRACE_HEADER = r'''// SPDX-License-Identifier: GPL-2.0-or-later
// uncharted-arm diagnostic, opt-in with UNCHARTED_TRACE_FAULTS=1. Inert when unset.
#pragma once
#include <atomic>
#include <cstdio>
#include <cstdlib>

namespace UnchartedFaultTrace {

inline bool Enabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_TRACE_FAULTS");
        return env && env[0] == '1';
    }();
    return enabled;
}

// Bounded output: at most 200 lines per slot (0 = write fault log, 1 = readback overlap log).
inline bool Budget(int slot) {
    static std::atomic<int> used[2]{};
    return used[slot].fetch_add(1, std::memory_order_relaxed) < 200;
}

} // namespace UnchartedFaultTrace
'''


def patch_fault_trace_header(root: Path) -> None:
    """Write video_core/uncharted_fault_trace.h (the UNCHARTED_TRACE_FAULTS switch and budget)."""
    path = root / "shadps4/video_core/uncharted_fault_trace.h"
    if path.exists() and path.read_text(encoding="utf-8") == UNCHARTED_FAULT_TRACE_HEADER:
        return
    path.write_text(UNCHARTED_FAULT_TRACE_HEADER, encoding="utf-8")


def _add_include_once(path: Path, include: str, anchor: str) -> None:
    """Insert `include` right after `anchor` (an exact line) unless the file already has it."""
    if include in path.read_text(encoding="utf-8"):
        return
    _replace_once(path, anchor, anchor + include, f"include anchor for {include.strip()}")


def patch_fault_trace_page_manager(path: Path) -> None:
    """UNCHARTED_TRACE_FAULTS: log the first 8 faults of each run of one page, plus its watchers.

    Prints fault addr, 16 KiB page, thread, handled flag, the page's write/read watcher counts
    and permissions after OnWriteFault, and the guard point (repeat 1000). Nothing when unset.
    """
    source = path.read_text(encoding="utf-8")
    if "uncharted_fault_trace.h" in source:
        return
    _add_include_once(path, '#include "video_core/uncharted_fault_trace.h"\n',
                      '#include "video_core/page_state.h"\n')
    _replace_once(path, "    inline static Vulkan::Rasterizer* rasterizer;\n",
                  "    inline static Vulkan::Rasterizer* rasterizer;\n"
                  "    inline static Impl* trace_impl = nullptr; // UNCHARTED_TRACE_FAULTS only\n",
                  "Impl rasterizer static member (trace)")
    _replace_once(path,
                  "    SignalImpl(Vulkan::Rasterizer* rasterizer_) : Impl() {\n"
                  "        rasterizer = rasterizer_;\n",
                  "    SignalImpl(Vulkan::Rasterizer* rasterizer_) : Impl() {\n"
                  "        rasterizer = rasterizer_;\n"
                  "        trace_impl = this;\n"
                  "        (void)UnchartedFaultTrace::Enabled();\n",
                  "SignalImpl constructor (trace)")
    old = "        if (handled && repeat_count >= FaultRepeatLimit &&\n"
    new = r'''        // Only faults on a page that still has watchers after OnWriteFault (the first 8 of a run),
        // plus power-of-two repeat counts from 16 on and the guard point: ordinary faults are silent.
        const bool trace_fault = UnchartedFaultTrace::Enabled() && trace_impl &&
            (repeat_count == FaultRepeatLimit ||
             (repeat_count >= 16 && (repeat_count & (repeat_count - 1)) == 0) ||
             (repeat_count <= 8 &&
              (trace_impl->cached_pages[fault_page].num_write_watchers != 0 ||
               trace_impl->cached_pages[fault_page].num_read_watchers != 0)));
        if (trace_fault && UnchartedFaultTrace::Budget(0)) {
            const PageState& state = trace_impl->cached_pages[fault_page];
            std::fprintf(stderr,
                         "[uncharted-trace-faults] fault addr=%#llx page=%#llx gpu=%d write=%d "
                         "handled=%d repeat=%u write_watchers=%u read_watchers=%u perms=%#x\n",
                         static_cast<unsigned long long>(addr),
                         static_cast<unsigned long long>(fault_page << PM_PAGE_BITS),
                         is_gpu_thread ? 1 : 0, Common::IsWriteError(context) ? 1 : 0,
                         handled ? 1 : 0, static_cast<unsigned>(repeat_count),
                         static_cast<unsigned>(state.num_write_watchers),
                         static_cast<unsigned>(state.num_read_watchers),
                         static_cast<unsigned>(state.Perms()));
            std::fflush(stderr);
        }
        if (handled && repeat_count >= FaultRepeatLimit &&
'''
    _replace_once(path, old, new, "GuestFaultSignalHandler guard condition (trace)")


def patch_fault_trace_readback(root: Path) -> None:
    """UNCHARTED_TRACE_FAULTS: when a CPU access finds no pending copy, list the copies that share
    its 16 KiB tracker page (their watched flag and tick). That is the H1 signal: a watched copy on
    the faulting page that the 4 KiB overlap test misses.
    """
    queue = root / "shadps4/video_core/texture_cache/readback_queue.h"
    cache = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    if "TraceTrackerPage" not in queue.read_text(encoding="utf-8"):
        _add_include_once(queue, '#include "video_core/uncharted_fault_trace.h"\n', "#include <utility>\n")
        _add_include_once(queue, '#include "video_core/buffer_cache/region_definitions.h"\n',
                          "#include <utility>\n")
        _replace_once(queue,
                      "    std::uint64_t RequiredTick(std::uint64_t address, std::uint64_t size) const {\n",
                      r'''    // gow3 UNCHARTED_TRACE_FAULTS: pending copies that share a tracker page with [address, size).
    void TraceTrackerPage(std::uint64_t address, std::uint64_t size, const char* what) const {
        const std::uint64_t page_mask = ~(TRACKER_BYTES_PER_PAGE - 1);
        const std::uint64_t begin = address & page_mask;
        const std::uint64_t end = (address + size + TRACKER_BYTES_PER_PAGE - 1) & page_mask;
        int matches = 0;
        for (const auto& entry : entries) {
            const std::uint64_t entry_begin = entry.address & page_mask;
            const std::uint64_t entry_end =
                (entry.address + entry.size + TRACKER_BYTES_PER_PAGE - 1) & page_mask;
            if (!entry.valid || !(begin < entry_end && entry_begin < end)) {
                continue;
            }
            // Silent unless a copy shares the tracker page (the H1 case); budgeted per call.
            if (++matches == 1 && !UnchartedFaultTrace::Budget(1)) {
                return;
            }
            std::fprintf(stderr,
                         "[uncharted-trace-faults] readback-%s addr=%#llx size=%#llx "
                         "entry=%#llx+%#llx watched=%d tick=%llu\n",
                         what, static_cast<unsigned long long>(address),
                         static_cast<unsigned long long>(size),
                         static_cast<unsigned long long>(entry.address),
                         static_cast<unsigned long long>(entry.size), entry.watched ? 1 : 0,
                         static_cast<unsigned long long>(entry.tick));
        }
        if (matches != 0) {
            std::fflush(stderr);
        }
    }

    std::uint64_t RequiredTick(std::uint64_t address, std::uint64_t size) const {
''',
                      "ReadbackQueue::RequiredTick (trace)")
    if "TraceTrackerPage" not in cache.read_text(encoding="utf-8"):
        _replace_once(cache,
                      "        if (!pending_readbacks.RequiredTick(address, size)) return false;\n",
                      "        if (!pending_readbacks.RequiredTick(address, size)) {\n"
                      "            if (UnchartedFaultTrace::Enabled()) {\n"
                      "                pending_readbacks.TraceTrackerPage(\n"
                      "                    address, size, source == ReadbackSource::CpuWrite ? \"write\" : \"read\");\n"
                      "            }\n"
                      "            return false;\n"
                      "        }\n",
                      "ResolveReadbacks RequiredTick early return (trace)")


def patch_readback_overlap_tracker_page(root: Path) -> None:
    """Readback overlap checks use the tracker page (16 KiB on Apple arm64), not 4 KiB.

    Readback watchers are counted per tracker page, so a watched copy blocks reads and writes on
    its whole page. OverlapsPage tested 4 KiB pages, so an access to a neighbouring 4 KiB sub-page
    found no pending readback, kept the watcher, and re-faulted forever (handled=true).
    UNCHARTED_READBACK_TRACKER_PAGES=1 selects the tracker page; unset keeps the 4 KiB test.
    """
    path = root / "shadps4/video_core/texture_cache/readback_queue.h"
    if "OverlapPageMask" in path.read_text(encoding="utf-8"):
        return
    _add_include_once(path, "#include <cstdlib>\n", "#include <cstdint>\n")
    _add_include_once(path, '#include "video_core/buffer_cache/region_definitions.h"\n',
                      "#include <utility>\n")
    old = """    static bool OverlapsPage(const Entry& entry, std::uint64_t address, std::uint64_t size) {
        if (!size) return false;
        const auto begin = entry.address & ~std::uint64_t{4095};
        const auto end = (entry.address + entry.size + 4095) & ~std::uint64_t{4095};
        return address < end && begin < address + size;
    }"""
    new = """    // gow3: overlap granularity (see patch_readback_overlap_tracker_page). Opt-in.
    static std::uint64_t OverlapPageMask() {
        static const std::uint64_t mask = [] {
            const char* env = std::getenv("UNCHARTED_READBACK_TRACKER_PAGES");
            return (env && env[0] == '1') ? std::uint64_t{TRACKER_BYTES_PER_PAGE - 1}
                                          : std::uint64_t{4095};
        }();
        return mask;
    }
    static bool OverlapsPage(const Entry& entry, std::uint64_t address, std::uint64_t size) {
        if (!size) return false;
        const std::uint64_t mask = OverlapPageMask();
        const auto begin = entry.address & ~mask;
        const auto end = (entry.address + entry.size + mask) & ~mask;
        return address < end && begin < address + size;
    }"""
    _replace_once(path, old, new, "readback OverlapsPage 4 KiB granularity")


DMA_TRACE_SHIM = r'''extern "C" int gow3gpu_trace_read_guest(uint64_t address, void* destination, uint64_t size) {
    // uncharted-arm diagnostic (UNCHARTED_TRACE_DMA): reads guest bytes for the DMA trace in liverpool.cpp.
    Gow3GpuGuestMemoryApi api{};
    if (!GetGuestMemoryApi(api) || !api.read) return 0;
    return api.read(api.user_context, address, destination, size) ? 1 : 0;
}

'''

DMA_TRACE_INCLUDE_DECL = '''#include "video_core/amdgpu/liverpool.h"

// uncharted-arm diagnostic (UNCHARTED_TRACE_DMA): see gow3gpu_trace_read_guest in shim/gow3gpu.cpp.
extern "C" int gow3gpu_trace_read_guest(uint64_t address, void* destination, uint64_t size);
#include <cstdio>
#include <cstring>
#include <ctime>
#include <string>
#include <vector>
'''

DMA_TRACE_HELPERS = r'''// uncharted-arm diagnostic (UNCHARTED_TRACE_DMA=<hexstart>-<hexend>[,...], zero cost off): log every DMA_DATA /
// WRITE_DATA packet whose destination or source overlaps a watched range, with the first 0x40 source bytes read
// through the guest memory API. Line format: [uncharted-dma] mono_ms=<CLOCK_MONOTONIC ms> <what> src_sel dst_sel
// dst src size fill.
struct UnchartedDmaRange {
    u64 begin;
    u64 end;
};

static const std::vector<UnchartedDmaRange>& UnchartedDmaRanges() {
    static const std::vector<UnchartedDmaRange> ranges = [] {
        std::vector<UnchartedDmaRange> out;
        const char* spec = std::getenv("UNCHARTED_TRACE_DMA");
        if (!spec || !*spec) return out;
        const std::string s(spec);
        size_t pos = 0;
        while (pos < s.size()) {
            size_t comma = s.find(',', pos);
            if (comma == std::string::npos) comma = s.size();
            const std::string part = s.substr(pos, comma - pos);
            const size_t dash = part.find('-');
            if (dash != std::string::npos) {
                const u64 begin = std::strtoull(part.c_str(), nullptr, 16);
                const u64 end = std::strtoull(part.c_str() + dash + 1, nullptr, 16);
                if (end > begin) out.push_back({begin, end});
            }
            pos = comma + 1;
        }
        return out;
    }();
    return ranges;
}

static bool UnchartedDmaOverlaps(u64 address, u64 size) {
    for (const auto& range : UnchartedDmaRanges()) {
        if (address < range.end && address + size > range.begin) return true;
    }
    return false;
}

static void UnchartedDmaLog(const char* what, u64 dst, u64 src, u64 size, int src_sel, int dst_sel, u32 fill) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    const long long ms = (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
    std::fprintf(stderr,
                 "[uncharted-dma] mono_ms=%lld %s src_sel=%d dst_sel=%d dst=0x%llx src=0x%llx size=0x%llx fill=0x%08x\n",
                 ms, what, src_sel, dst_sel, (unsigned long long)dst, (unsigned long long)src,
                 (unsigned long long)size, fill);
    if (src_sel < 0 || src == 0) return;
    u32 words[16] = {};
    const u64 n = size < sizeof(words) ? size : sizeof(words);
    if (n == 0 || !gow3gpu_trace_read_guest(src, words, n)) {
        std::fprintf(stderr, "[uncharted-dma]   source read failed or empty\n");
        return;
    }
    for (int row = 0; row < 4; row++) {
        std::fprintf(stderr, "[uncharted-dma]   src+0x%02x:", row * 16);
        for (int k = 0; k < 4; k++) std::fprintf(stderr, " %08x", words[row * 4 + k]);
        std::fprintf(stderr, " |");
        for (int k = 0; k < 4; k++) {
            float f;
            std::memcpy(&f, &words[row * 4 + k], sizeof(f));
            std::fprintf(stderr, " %g", f);
        }
        std::fprintf(stderr, "\n");
    }
}

'''

DMA_TRACE_CALL = '''    if (!UnchartedDmaRanges().empty()) {
        const bool src_mem = dma_data->src_sel == DmaDataSrc::Memory ||
                             dma_data->src_sel == DmaDataSrc::MemoryUsingL2;
        const bool dst_mem = dma_data->dst_sel == DmaDataDst::Memory ||
                             dma_data->dst_sel == DmaDataDst::MemoryUsingL2;
        const u64 size = dma_data->NumBytes();
        const u64 dst = dst_mem ? dma_data->DstAddress<VAddr>() : 0;
        const u64 src = src_mem ? dma_data->SrcAddress<VAddr>() : 0;
        if ((dst_mem && UnchartedDmaOverlaps(dst, size)) || (src_mem && UnchartedDmaOverlaps(src, size))) {
            UnchartedDmaLog("dma_data", dst, src_mem ? src : 0, size, src_mem ? (int)dma_data->src_sel : -1,
                            (int)dma_data->dst_sel, dma_data->data);
        }
    }
'''

DMA_TRACE_WRITE_CALL = '''    if (!UnchartedDmaRanges().empty() && UnchartedDmaOverlaps(guest_address, size)) {
        u32 first = 0;
        std::memcpy(&first, write_data->data, size < 4 ? size : 4);
        UnchartedDmaLog("write_data", guest_address, 0, size, -1, -1, first);
    }
'''


def patch_uncharted_dma_trace(root: Path) -> None:
    """UNCHARTED_TRACE_DMA=<hexstart>-<hexend>[,...] (opt-in): log DMA_DATA/WRITE_DATA packets touching a range.

    root is the GPU source copy (gow3gpu-source/gpu). Edits: the guest-read accessor in shim/gow3gpu.cpp, and
    in shadps4/video_core/amdgpu/liverpool.cpp the includes, the helpers, and the calls in RunDmaData and
    RunWriteData. Zero cost when the variable is unset (the range list is empty).
    """
    shim = root / "shim/gow3gpu.cpp"
    shim_text = shim.read_text(encoding="utf-8")
    if "gow3gpu_trace_read_guest" not in shim_text:
        anchor = 'extern "C" int gow3gpu_set_guest_memory_api(const Gow3GpuGuestMemoryApi* api) {\n'
        if shim_text.count(anchor) != 1:
            raise SystemExit(f"guest API setter anchor is not unique in {shim}")
        shim.write_text(shim_text.replace(anchor, DMA_TRACE_SHIM + anchor), encoding="utf-8")
    liverpool = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = liverpool.read_text(encoding="utf-8")
    if "UnchartedDmaRanges" in text:
        return
    include = '#include "video_core/amdgpu/liverpool.h"\n'
    dma_head = ("void RunDmaData(Vulkan::Rasterizer& rasterizer, const u8* data) {\n"
                "    const auto* dma_data = reinterpret_cast<const PM4DmaData*>(data);\n"
                "    ASSERT(dma_data->command.das == 0);\n")
    write_head = ("    const VAddr guest_address = write_data->Address<VAddr>();\n"
                  "    const u32 size = (header->type3.count.Value() - 2) * sizeof(u32);\n")
    for name, anchor in (("include", include), ("dma", dma_head), ("write", write_head)):
        if text.count(anchor) != 1:
            raise SystemExit(f"liverpool.cpp {name} anchor is not unique in {liverpool}")
    text = text.replace(include, DMA_TRACE_INCLUDE_DECL)
    text = text.replace(dma_head, DMA_TRACE_HELPERS + dma_head + DMA_TRACE_CALL)
    text = text.replace(write_head, write_head + DMA_TRACE_WRITE_CALL)
    liverpool.write_text(text, encoding="utf-8")
    print(f"uncharted DMA trace inserted ({liverpool.name})")


def patch_u2_ray_gather_barriers(root: Path) -> None:
    passes = root / "shadps4/shader_recompiler/ir/passes/shared_memory_barrier_pass.cpp"
    cache_default = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    # Upgrade from the default-off text in place (no-op on a fresh tree or once the new text is present).
    for path, old, new in (
        (passes,
         "            return value && value[0] == '1' && value[1] == '\\0';\n",
         "            return !(value && value[0] == '0' && value[1] == '\\0');\n"),
        (cache_default,
         "        ray_gather && ray_gather[0] == '1' && ray_gather[1] == '\\0' ? 0x80000000u : 0u;\n",
         "        !(ray_gather && ray_gather[0] == '0' && ray_gather[1] == '\\0') ? 0x80000000u : 0u;\n"),
    ):
        text = path.read_text(encoding="utf-8")
        if old in text:
            if text.count(old) != 1:
                raise SystemExit(f"default-off ray gather text is not unique in {path}")
            path.write_text(text.replace(old, new), encoding="utf-8")
            print(f"ray gather default-on upgrade ({path.name})")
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
            return !(value && value[0] == '0' && value[1] == '\\0');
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
        !(ray_gather && ray_gather[0] == '0' && ray_gather[1] == '\\0') ? 0x80000000u : 0u;
    return ray_gather_version + base + memory_version + bda_version + srt_version + u2_tsharp_version +
""",
        "U2 ray gather shader cache version",
    )


def patch_draw_trace_flip_list_vbufnz(root: Path) -> None:
    """UNCHARTED_TRACE_DRAWS_FLIP may be a comma list (e.g. 4700,9000,14000); the per-frame print cap resets at
    each frame; UNCHARTED_TRACE_VBUF_NZ=1 adds, per buffer of a traced draw, a full-range non-zero dword count
    ("[uncharted-vbufnz]") read through the same guest-memory path as the existing vbuf line. Off costs nothing."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "uncharted_flip_hit" in text:
        return
    old_hit = "            if (flip_now == target && num_indices >= uncharted_min_idx &&\n"
    new_hit = (
        "            static const std::vector<u64> uncharted_flip_list = [] {\n"
        "                std::vector<u64> out;\n"
        "                const char* value = std::getenv(\"UNCHARTED_TRACE_DRAWS_FLIP\");\n"
        "                for (const char* p = value ? value : \"\"; *p;) {\n"
        "                    char* end = nullptr;\n"
        "                    const unsigned long long v = std::strtoull(p, &end, 10);\n"
        "                    if (end == p) { ++p; continue; }\n"
        "                    out.push_back(v);\n"
        "                    p = end;\n"
        "                    if (*p == ',') ++p;\n"
        "                }\n"
        "                return out;\n"
        "            }();\n"
        "            bool uncharted_flip_hit = flip_now == target;\n"
        "            if (uncharted_flip_list.size() > 1) {\n"
        "                uncharted_flip_hit = false;\n"
        "                for (const u64 f : uncharted_flip_list) uncharted_flip_hit |= (f == flip_now);\n"
        "            }\n"
        "            if (uncharted_flip_hit && num_indices >= uncharted_min_idx &&\n"
    )
    assert text.count(old_hit) == 1, "hit anchor"
    text = text.replace(old_hit, new_hit)
    old_reset = ("                uncharted_cur_indices.store(0, std::memory_order_relaxed);\n"
                 "            }\n"
                 "            const u32 in_frame = uncharted_cur_draws.fetch_add(1, std::memory_order_relaxed) + 1;\n")
    new_reset = ("                uncharted_cur_indices.store(0, std::memory_order_relaxed);\n"
                 "                uncharted_printed.store(0, std::memory_order_relaxed);\n"
                 "            }\n"
                 "            const u32 in_frame = uncharted_cur_draws.fetch_add(1, std::memory_order_relaxed) + 1;\n")
    assert text.count(old_reset) == 1, "reset anchor"
    text = text.replace(old_reset, new_reset)
    old_dump = ("                        for (const u32 w : data) {\n"
                "                            std::fprintf(stderr, \" %08x\", w);\n"
                "                        }\n"
                "                        std::fprintf(stderr, \"\\n\");\n")
    new_dump = old_dump + (
        "                        static const bool uncharted_vbuf_nz = [] {\n"
        "                            const char* value = std::getenv(\"UNCHARTED_TRACE_VBUF_NZ\");\n"
        "                            return value && value[0] == '1';\n"
        "                        }();\n"
        "                        if (uncharted_vbuf_nz && base && sharp.stride && sharp.num_records) {\n"
        "                            const u64 total = u64(sharp.stride) * u64(sharp.num_records);\n"
        "                            const u64 cap = total < (u64{64} << 20) ? total : (u64{64} << 20);\n"
        "                            u64 nz = 0, dwords = 0;\n"
        "                            u8 chunk[4096];\n"
        "                            for (u64 off = 0; off < cap; off += sizeof(chunk)) {\n"
        "                                const u64 n = (cap - off) < sizeof(chunk) ? cap - off : sizeof(chunk);\n"
        "                                if (!memory->CopySparseMemory(base + off, chunk, n)) break;\n"
        "                                for (u64 k = 0; k + 4 <= n; k += 4) {\n"
        "                                    u32 word;\n"
        "                                    std::memcpy(&word, chunk + k, 4);\n"
        "                                    ++dwords;\n"
        "                                    nz += (word != 0);\n"
        "                                }\n"
        "                            }\n"
        "                            std::fprintf(stderr,\n"
        "                                         \"[uncharted-vbufnz] flip=%llu draw=%u vs=%016llx i=%zu base=%#llx \"\n"
        "                                         \"bytes=%llu nonzero_dwords=%llu dwords=%llu\\n\",\n"
        "                                         static_cast<unsigned long long>(flip_now), in_frame,\n"
        "                                         static_cast<unsigned long long>(vs_info.pgm_hash), bi,\n"
        "                                         static_cast<unsigned long long>(base),\n"
        "                                         static_cast<unsigned long long>(cap),\n"
        "                                         static_cast<unsigned long long>(nz),\n"
        "                                         static_cast<unsigned long long>(dwords));\n"
        "                        }\n"
    )
    assert text.count(old_dump) == 1, "dump anchor"
    text = text.replace(old_dump, new_dump)
    path.write_text(text, encoding="utf-8")
    print(f"flip list and vbufnz inserted ({path.name})")


SCALAR_COPY_HLE_FN = r'''// uncharted-arm port (UNCHARTED_SCALAR_COPY_HLE, default on, =0 off): Uncharted's compute copies
// 0x2d215c3b (one dword per workgroup) and 0x6a6422a9 (64 dwords per workgroup) fill small constant blocks
// (the model transforms behind the wide terrain and sky draws) and the mesh raycaster record arrays in GUEST
// memory. Run on the GPU only, the guest reads (the SRT walker, MeshRaycaster::HandleResults) see zeros.
// Minimal version: the source is read back from the GPU first when the GPU may have written it, the copy is
// made in guest memory, the destination is invalidated for the GPU and its textures, and the GPU dispatch is
// skipped. Copies of 1 MiB or more stay on the GPU as before.
static constexpr u64 SCALAR_COPY_SHADER_HASH = 0x2d215c3b;
static constexpr u64 SCALAR_COPY64_SHADER_HASH = 0x6a6422a9;

static bool ExecuteScalarCopyHLE(const Shader::Info& info, const AmdGpu::ComputeProgram& cs_program,
                                 Rasterizer& rasterizer, u64 group_size) {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_SCALAR_COPY_HLE");
        return !(env && env[0] == '0');
    }();
    if (!enabled || info.buffers.size() != 2) {
        return false;
    }
    const auto ud = info.UserData();
    if (ud.size() <= 6) {
        return false;
    }
    const auto src = info.buffers[0].GetSharp(info);
    const auto dst = info.buffers[1].GetSharp(info);
    if (src.GetStride() != 4 || dst.GetStride() != 4 || !src.base_address || !dst.base_address) {
        return false;
    }
    const u64 count = std::min<u64>({u64(cs_program.dim_x) * group_size, u64(ud[6]),
                                     u64(src.num_records), u64(dst.num_records)});
    if (count == 0) {
        return true;
    }
    const u64 size = count * 4;
    if (size >= (1ull << 20)) {
        return false;
    }
    auto& buffer_cache = rasterizer.GetBufferCache();
    auto* memory = Core::Memory::Instance();
    const bool src_gpu = buffer_cache.IsRegionGpuModified(src.base_address, size);
    if (src_gpu) {
        // The GPU may hold the newest bytes of the source: they go into guest memory first.
        buffer_cache.ReadMemory(src.base_address, size, false, true);
    }
    static thread_local std::vector<u8> staging;
    staging.resize(size);
    if (!memory->CopySparseMemory(src.base_address, staging.data(), size)) {
        return false;
    }
    if (!memory->TryWriteBacking(dst.base_address, staging.data(), size)) {
        return false;
    }
    buffer_cache.InvalidateMemory(dst.base_address, size, true);
    rasterizer.GetTextureCache().InvalidateMemoryFromGPU(dst.base_address, size);
    static std::atomic<u32> total{0}, from_gpu{0};
    const u32 n = total.fetch_add(1, std::memory_order_relaxed) + 1;
    const u32 g = from_gpu.fetch_add(src_gpu ? 1u : 0u, std::memory_order_relaxed) + (src_gpu ? 1u : 0u);
    if (n <= 4 || (n & 4095) == 0) {
        std::fprintf(stderr,
                     "[uncharted-scalar-copy] shader=%llx src=0x%llx dst=0x%llx size=%llu src_gpu=%d "
                     "(total %u, src_gpu %u)\n",
                     static_cast<unsigned long long>(info.pgm_hash),
                     static_cast<unsigned long long>(src.base_address),
                     static_cast<unsigned long long>(dst.base_address),
                     static_cast<unsigned long long>(size), src_gpu ? 1 : 0, n, g);
    }
    return true;
}

'''

SCALAR_COPY_HLE_SWITCH = r'''    case SCALAR_COPY_SHADER_HASH:
        return ExecuteScalarCopyHLE(info, cs_program, rasterizer, 1);
    case SCALAR_COPY64_SHADER_HASH:
        return ExecuteScalarCopyHLE(info, cs_program, rasterizer, 64);
'''


def patch_u2_scalar_copy_hle(root: Path) -> None:
    """Port of the scalar copy HLE (see the C++ text in the function): guest-memory copies for
    0x2d215c3b and 0x6a6422a9, idempotent, in shadps4/video_core/renderer_vulkan/vk_shader_hle.cpp."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_shader_hle.cpp"
    text = path.read_text(encoding="utf-8")
    if "ExecuteScalarCopyHLE" in text:
        return
    helper_anchor = "bool ExecuteShaderHLE(const Shader::Info& info, const AmdGpu::Regs& regs,\n"
    switch_anchor = "    case COPY_SHADER_HASH:\n        return ExecuteCopyShaderHLE(info, cs_program, rasterizer);\n"
    if text.count(helper_anchor) != 1 or text.count(switch_anchor) != 1:
        raise SystemExit(f"scalar copy anchors are not unique in {path}")
    text = text.replace(helper_anchor, SCALAR_COPY_HLE_FN + helper_anchor)
    text = text.replace(switch_anchor, switch_anchor + SCALAR_COPY_HLE_SWITCH)
    if "#include <atomic>" not in text:
        text = text.replace("#include <vector>\n", "#include <atomic>\n#include <cstdio>\n#include <vector>\n", 1)
    path.write_text(text, encoding="utf-8")
    print(f"scalar copy HLE inserted ({path.name})")


# ---- PC-port fixes (ported from the committed PC port). Each has an env switch that
# defaults on; UNCHARTED_<NAME>=0 turns it off. Patch functions are idempotent.

def _uc_once(text: str, old: str, new: str, label: str) -> str:
    if text.count(old) != 1:
        raise SystemExit(f"could not find unique anchor for {label} (found {text.count(old)})")
    return text.replace(old, new, 1)


UC_EFFECT_LOOP_CLAMP_SOURCE = r'''// SPDX-License-Identifier: GPL-2.0-or-later

#include <cstdio>
#include <cstdlib>
#include <vector>

#include "shader_recompiler/info.h"
#include "shader_recompiler/ir/basic_block.h"
#include "shader_recompiler/ir/ir_emitter.h"
#include "shader_recompiler/ir/passes/ir_passes.h"
#include "shader_recompiler/ir/program.h"

namespace Shader::Optimization {

// Ported from the PC port. Naughty Dog's effect and crowd skinning compute shaders (cs 8f067540,
// 7d7e7206, 0c936dd6) run, per vertex, a loop whose trip count is read from buffer 0 (u32 count,
// u32 offset per vertex):
//     entry = buffer0[vertex]; for (i = 0; i < entry.count; ++i) { ...buffer4[entry.offset + i]... }
// A count that is not a small influence count (stale or garbage data) runs the loop billions of
// times: the GPU hangs and the driver resets it ("Device lost"). The loop bound is clamped to
// MaxEffectLoopCount, far above any real count. UNCHARTED_EFFECT_LOOP_CLAMP=0: off (the shaders as
// before; their cache names change with it, see vk_pipeline_serialization.cpp).
//
// Pixel shader 689d1af9 (a soft-shadow filter that samples a depth map along a line of taps) has
// the same shape with a single u32 count: `for (i = 0; i < buffer0[10]; ++i)`. Its count is a tap
// count, so the clamp is lower: MaxShadowTapCount per pixel.
constexpr u32 MaxEffectLoopCount = 4096;
constexpr u32 MaxShadowTapCount = 256;
constexpr u64 ShadowTapShader = 0x689d1af9;

bool EffectLoopClamp(u64 pgm_hash) {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_EFFECT_LOOP_CLAMP");
        return !(env && env[0] == '0');
    }();
    return enabled &&
           (pgm_hash == 0x8f067540 || pgm_hash == 0x7d7e7206 || pgm_hash == 0x0c936dd6 ||
            pgm_hash == ShadowTapShader);
}

static bool IsIntCompare(IR::Opcode op) {
    switch (op) {
    case IR::Opcode::ULessThan32:
    case IR::Opcode::ULessThanEqual32:
    case IR::Opcode::UGreaterThan32:
    case IR::Opcode::UGreaterThanEqual32:
    case IR::Opcode::SLessThan32:
    case IR::Opcode::SLessThanEqual32:
    case IR::Opcode::SGreaterThan32:
    case IR::Opcode::SGreaterThanEqual32:
    case IR::Opcode::IEqual32:
    case IR::Opcode::INotEqual32:
        return true;
    default:
        return false;
    }
}

/// Clamps the loop bounds that use `count` directly. `any_order`: every integer compare of count
/// against a loop counter (a phi), in either operand order; otherwise only `i < count`.
static u32 ClampBounds(IR::Inst* count, u32 max_count, bool any_order = false) {
    std::vector<IR::Use> bounds;
    for (const IR::Use& use : count->Uses()) {
        const IR::Opcode op = use.user->GetOpcode();
        if (op == IR::Opcode::ULessThan32 && use.operand == 1) {
            bounds.push_back(use);
        } else if (any_order && IsIntCompare(op)) {
            const IR::Value other = use.user->Arg(use.operand == 0 ? 1 : 0);
            if (other.IsPhi()) {
                bounds.push_back(use);
            }
        }
    }
    if (bounds.empty()) {
        return 0;
    }
    IR::Block* const parent = count->GetParent();
    IR::IREmitter ir{*parent, std::next(IR::Block::InstructionList::s_iterator_to(*count))};
    const IR::U32 bound = ir.IMin(IR::U32{count}, ir.Imm32(max_count), false);
    for (const IR::Use& use : bounds) {
        use.user->SetArg(use.operand, bound);
    }
    return 1;
}

void EffectLoopClampPass(IR::Program& program) {
    const u64 hash = program.info.pgm_hash;
    if (!EffectLoopClamp(hash)) {
        return;
    }
    u32 patched = 0;
    if (hash == ShadowTapShader) {
        for (IR::Block* const block : program.blocks) {
            for (IR::Inst& inst : block->Instructions()) {
                // The tap count is a scalar constant-buffer read (s_buffer_load_dword).
                const IR::Opcode op = inst.GetOpcode();
                if (op == IR::Opcode::ReadConstBuffer || op == IR::Opcode::LoadBufferU32) {
                    patched += ClampBounds(&inst, MaxShadowTapCount, true);
                }
            }
        }
    }
    for (IR::Block* const block : program.blocks) {
        for (IR::Inst& inst : block->Instructions()) {
            if (inst.GetOpcode() != IR::Opcode::LoadBufferU32x2) {
                continue;
            }
            const IR::Value handle = inst.Arg(0);
            if (!handle.IsImmediate() || handle.U32() != 0) {
                continue;
            }
            const std::vector<IR::Use> loads(inst.Uses().begin(), inst.Uses().end());
            for (const IR::Use& load_use : loads) {
                IR::Inst* const count = load_use.user;
                if (count->GetOpcode() != IR::Opcode::CompositeExtractU32x2 ||
                    !count->Arg(1).IsImmediate() || count->Arg(1).U32() != 0) {
                    continue;
                }
                // Only the loop bound: `i < count`.
                patched += ClampBounds(count, MaxEffectLoopCount);
            }
        }
    }
    static u32 reports = 0;
    static u32 shadow_reports = 0; // its own count: the compute shaders fill the first
    u32& count = hash == ShadowTapShader ? shadow_reports : reports;
    if (count < 8) {
        ++count;
        std::printf("GPU: effect shader %#llx: loop bound clamped to %u in %u place(s) "
                    "(UNCHARTED_EFFECT_LOOP_CLAMP)\n",
                    static_cast<unsigned long long>(hash),
                    hash == ShadowTapShader ? MaxShadowTapCount : MaxEffectLoopCount, patched);
        std::fflush(stdout);
    }
}

} // namespace Shader::Optimization
'''

UC_EFFECT_LOOP_CLAMP_DECL = '''/// UNCHARTED_EFFECT_LOOP_CLAMP (default on; =0 off): clamps the loop bound of the effect and crowd
/// skinning compute shaders and the shadow tap shader (effect_loop_clamp_pass.cpp). EffectLoopClamp
/// tells whether a shader gets it (cache names).
void EffectLoopClampPass(IR::Program& program);
bool EffectLoopClamp(u64 pgm_hash);
'''

UC_SHADER_BINARY_NAME_HELPER = '''/// UNCHARTED_EFFECT_LOOP_CLAMP: a shader with a clamped loop bound gets its own cache name, so
/// binaries compiled without the clamp are not reused.
static std::string UnchartedShaderBinaryName(u64 pgm_hash, size_t perm_idx) {
    const char* clamp = !Shader::Optimization::EffectLoopClamp(pgm_hash) ? ""
                        : pgm_hash == 0x689d1af9                       ? "_lc2"
                                                                       : "_lc1";
    return fmt::format("{:#018x}_{}{}", pgm_hash, perm_idx, clamp);
}
'''


def patch_effect_loop_clamp(root: Path) -> None:
    """UNCHARTED_EFFECT_LOOP_CLAMP: new pass (ported from the PC port) in the shader recompiler,
    registered after LowerBufferFormatToRaw, and its shaders get their own cache names."""
    passes = root / "shadps4/shader_recompiler/ir/passes"
    new_file = passes / "effect_loop_clamp_pass.cpp"
    if not new_file.exists() or new_file.read_text(encoding="utf-8") != UC_EFFECT_LOOP_CLAMP_SOURCE:
        new_file.write_text(UC_EFFECT_LOOP_CLAMP_SOURCE, encoding="utf-8")
    header = passes / "ir_passes.h"
    text = header.read_text(encoding="utf-8")
    if "EffectLoopClampPass" not in text:
        anchor = "void LowerBufferFormatToRaw(IR::Program& program);\n"
        text = _uc_once(text, anchor, anchor + UC_EFFECT_LOOP_CLAMP_DECL, "ir_passes.h LowerBufferFormatToRaw")
        header.write_text(text, encoding="utf-8")
    recompiler = root / "shadps4/shader_recompiler/recompiler.cpp"
    text = recompiler.read_text(encoding="utf-8")
    call = "    Shader::Optimization::EffectLoopClampPass(program);\n"
    if call not in text:
        anchor = "    Shader::Optimization::LowerBufferFormatToRaw(program);\n"
        text = _uc_once(text, anchor, anchor + call, "recompiler.cpp LowerBufferFormatToRaw call")
        recompiler.write_text(text, encoding="utf-8")
    serialization = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    text = serialization.read_text(encoding="utf-8")
    ir_include = '#include "shader_recompiler/ir/passes/ir_passes.h"\n'
    if ir_include not in text:
        text = _uc_once(text, "#include <algorithm>\n", ir_include + "#include <algorithm>\n",
                        "serialization include block")
        serialization.write_text(text, encoding="utf-8")
    if "UnchartedShaderBinaryName" not in text:
        text = _uc_once(
            text,
            "} // namespace Serialization\n\nnamespace Vulkan {\n",
            UC_SHADER_BINARY_NAME_HELPER + "} // namespace Serialization\n\nnamespace Vulkan {\n",
            "serialization namespace end",
        )
        for old, new in (
            ('fmt::format("{:#018x}_{}", pgm_hash, perm_idx)',
             'Serialization::UnchartedShaderBinaryName(pgm_hash, perm_idx)'),
            ('fmt::format("{:#018x}_{}", program->info.pgm_hash, perm_idx)',
             'Serialization::UnchartedShaderBinaryName(program->info.pgm_hash, perm_idx)'),
            ('fmt::format("{:#018x}_{}", stage->program->info.pgm_hash,',
             'Serialization::UnchartedShaderBinaryName(stage->program->info.pgm_hash,'),
        ):
            text = _uc_once(text, old, new, f"shader binary name {old[:30]}")
        serialization.write_text(text, encoding="utf-8")
    print("effect loop clamp applied")


def patch_equeue_table_lock(root: Path) -> None:
    """Kernel equeue table behind a shared_mutex (ported from the PC port): the unordered_map
    rehashed while other guest threads looked queues up. Unconditional (a pure safety fix)."""
    path = root / "shadps4/core/libraries/kernel/equeue.cpp"
    text = path.read_text(encoding="utf-8")
    if "class EqueueTable" in text:
        return
    include_anchor = "#include <atomic>\n"
    text = _uc_once(
        text,
        include_anchor,
        include_anchor + "#include <mutex>\n#include <shared_mutex>\n#include <unordered_map>\n",
        "equeue includes",
    )
    table_anchor = "static std::unordered_map<s32, EqueueInternal*> kqueues;\n"
    table = '''// UNCHARTED (ported from the PC port): the queue table is used from every guest thread (create,
// wait, trigger, timers). A lookup racing an insert (the map rehashing) read freed memory: a start
// crash in Uncharted 2 while its GPU interrupt threads created and waited on queues. Lookups share
// a lock; values are node-based, so references stay valid after the lock is released.
class EqueueTable {
public:
    bool contains(s32 handle) const {
        std::shared_lock lock{mutex};
        return map.contains(handle);
    }
    EqueueInternal*& operator[](s32 handle) {
        {
            std::shared_lock lock{mutex};
            if (const auto it = map.find(handle); it != map.end()) {
                return it->second;
            }
        }
        std::unique_lock lock{mutex};
        return map[handle];
    }
    void erase(s32 handle) {
        std::unique_lock lock{mutex};
        map.erase(handle);
    }

private:
    std::unordered_map<s32, EqueueInternal*> map;
    mutable std::shared_mutex mutex;
};
static EqueueTable kqueues;
'''
    text = _uc_once(text, table_anchor, table, "equeue kqueues map")
    path.write_text(text, encoding="utf-8")
    print("equeue table lock applied")


def patch_surface_format_fallback(root: Path) -> None:
    """UNCHARTED_SURFACE_FORMAT_FALLBACK (default on): a garbage sharp's unknown format pair gets a
    valid fallback format and one warning instead of an assert (ported from the PC port)."""
    path = root / "shadps4/video_core/renderer_vulkan/liverpool_to_vk.cpp"
    text = path.read_text(encoding="utf-8")
    if "UNCHARTED_SURFACE_FORMAT_FALLBACK" in text:
        return
    include_anchor = "#include <magic_enum/magic_enum.hpp>\n"
    text = _uc_once(text, include_anchor, include_anchor + "#include <atomic>\n#include <cstdlib>\n",
                    "liverpool_to_vk includes")
    old = '''    bool found =
        result != vk::Format::eUndefined || data_format == AmdGpu::DataFormat::FormatInvalid;
    ASSERT_MSG(found, "Unknown data_format={} and num_format={}", static_cast<u32>(data_format),
               static_cast<u32>(num_format));
    return result;
'''
    new = '''    if (result != vk::Format::eUndefined || data_format == AmdGpu::DataFormat::FormatInvalid) {
        return result;
    }
    // UNCHARTED_SURFACE_FORMAT_FALLBACK=0: assert as before.
    static const bool fallback_enabled = [] {
        const char* env = std::getenv("UNCHARTED_SURFACE_FORMAT_FALLBACK");
        return !(env && env[0] == '0');
    }();
    if (!fallback_enabled) {
        ASSERT_MSG(false, "Unknown data_format={} and num_format={}", static_cast<u32>(data_format),
                   static_cast<u32>(num_format));
        return result;
    }
    // Ported from the PC port: a format pair no hardware has comes from a garbage sharp (an unused
    // descriptor slot). The GPU never reads it; the closest valid format of that layout keeps the
    // game running instead of stopping it.
    static std::atomic_flag warned{};
    if (!warned.test_and_set(std::memory_order_relaxed)) {
        LOG_WARNING(Render_Vulkan,
                    "Unknown data_format={} and num_format={}: using a fallback format "
                    "(UNCHARTED_SURFACE_FORMAT_FALLBACK, logged once)",
                    static_cast<u32>(data_format), static_cast<u32>(num_format));
    }
    for (const auto fallback : {AmdGpu::NumberFormat::Unorm, AmdGpu::NumberFormat::Uint,
                                AmdGpu::NumberFormat::Float}) {
        if (u32(data_format) < 64) {
            result = surface_format_table[GetSurfaceFormatTableIndex(data_format, fallback)];
            if (result != vk::Format::eUndefined) {
                return result;
            }
        }
    }
    return vk::Format::eR8G8B8A8Unorm;
'''
    text = _uc_once(text, old, new, "SurfaceFormat assert")
    path.write_text(text, encoding="utf-8")
    print("surface format fallback applied")


def patch_texture_whole_range_invalidation(root: Path) -> None:
    """InvalidateMemoryFromGPU(..., whole_range): images overlapping the range, not only the one at
    its base (ported from the PC port). Default false: existing callers are unchanged."""
    header = root / "shadps4/video_core/texture_cache/texture_cache.h"
    htext = header.read_text(encoding="utf-8")
    if "bool whole_range = false" not in htext:
        htext = _uc_once(
            htext,
            "    void InvalidateMemoryFromGPU(VAddr address, size_t max_size);\n",
            "    /// whole_range: every image overlapping the range, not only the one at its base.\n"
            "    void InvalidateMemoryFromGPU(VAddr address, size_t max_size, bool whole_range = false);\n",
            "texture_cache.h InvalidateMemoryFromGPU",
        )
        header.write_text(htext, encoding="utf-8")
    path = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if "whole_range ? !image.Overlaps" not in text:
        old = '''void TextureCache::InvalidateMemoryFromGPU(VAddr address, size_t max_size) {
    // Partial buffer writes still need the image's untouched bytes in guest memory.
    ResolveReadbacks(address, max_size, true, ReadbackSource::GpuPartialWrite);
    std::scoped_lock lock{mutex};
    ForEachImageInRegion(address, max_size, [&](ImageId image_id, Image& image) {
        // Only consider images that match base address.
        // TODO: Maybe also consider subresources
        if (image.info.guest_address != address) {
            return;
        }
'''
        new = '''void TextureCache::InvalidateMemoryFromGPU(VAddr address, size_t max_size, bool whole_range) {
    // Partial buffer writes still need the image's untouched bytes in guest memory.
    ResolveReadbacks(address, max_size, true, ReadbackSource::GpuPartialWrite);
    std::scoped_lock lock{mutex};
    ForEachImageInRegion(address, max_size, [&](ImageId image_id, Image& image) {
        // Only consider images that match base address, or with whole_range every image
        // overlapping the written range.
        // TODO: Maybe also consider subresources
        if (whole_range ? !image.Overlaps(address, max_size)
                        : image.info.guest_address != address) {
            return;
        }
'''
        text = _uc_once(text, old, new, "InvalidateMemoryFromGPU body")
        path.write_text(text, encoding="utf-8")
    print("texture whole-range invalidation applied")


def patch_pending_note_fix(root: Path) -> None:
    """UNCHARTED_PENDING_NOTE_FIX (default on): a write noted before its packet is committed lasts
    until that packet has run (ported from the PC port: notes_before_commit, Head() + 1)."""
    header = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.h"
    htext = header.read_text(encoding="utf-8")
    if "bool notes_before_commit" not in htext:
        htext = _uc_once(
            htext,
            "    u32 pending_checks = 0;\n",
            "    u32 pending_checks = 0;\n"
            "    /// UNCHARTED: set while PostDraw prepares a packet (its written resources are noted before\n"
            "    /// the packet is committed): such notes last until that packet has run.\n"
            "    bool notes_before_commit{false};\n",
            "vk_rasterizer.h pending_checks",
        )
        header.write_text(htext, encoding="utf-8")
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "notes_before_commit" not in text:
        text = _uc_once(
            text,
            "               num_blocks * AmdGpu::RegDirty::BlockWords * sizeof(u32);\n"
            "    for (const auto* stage : stages) {\n",
            "               num_blocks * AmdGpu::RegDirty::BlockWords * sizeof(u32);\n"
            "    notes_before_commit = true;\n"
            "    for (const auto* stage : stages) {\n",
            "PostDraw packet size",
        )
        text = _uc_once(
            text,
            "    dirty.Clear();\n"
            "    draw_pipe->Commit(static_cast<u32>(out - start));\n"
            "    PrintPipeStats();\n",
            "    dirty.Clear();\n"
            "    draw_pipe->Commit(static_cast<u32>(out - start));\n"
            "    notes_before_commit = false;\n"
            "    PrintPipeStats();\n",
            "PostDraw commit",
        )
        text = _uc_once(
            text,
            "    // Draws write the same buffers over and over: an entry for the range only moves on.\n"
            "    const u64 position = draw_pipe->Head();\n",
            "    // Draws write the same buffers over and over: an entry for the range only moves on.\n"
            "    // UNCHARTED_PENDING_NOTE_FIX=0: as before. Head() is where the packet being prepared\n"
            "    // starts; one past it is done once this packet has run (ported from the PC port).\n"
            "    static const bool note_fix = [] {\n"
            "        const char* env = std::getenv(\"UNCHARTED_PENDING_NOTE_FIX\");\n"
            "        return !(env && env[0] == '0');\n"
            "    }();\n"
            "    const u64 position = draw_pipe->Head() + (note_fix && notes_before_commit ? 1 : 0);\n",
            "NotePendingGpuWrite position",
        )
        path.write_text(text, encoding="utf-8")
    print("pending note fix applied")


def patch_sampler_null_border_table(root: Path) -> None:
    """UNCHARTED_SAMPLER_NULL_BORDER (default on): a custom border colour with the border table at
    address 0 is transparent black, not a read of address 0 (ported from the PC port)."""
    path = root / "shadps4/video_core/texture_cache/sampler.cpp"
    text = path.read_text(encoding="utf-8")
    if "UNCHARTED_SAMPLER_NULL_BORDER" in text:
        return
    include_anchor = "#include <atomic>\n"
    text = _uc_once(text, include_anchor, include_anchor + "#include <cstdlib>\n", "sampler includes")
    old = "    std::array<float, 4> custom_border_color_array{};\n    if (border_color == vk::BorderColor::eFloatCustomEXT) {\n"
    new = '''    std::array<float, 4> custom_border_color_array{};
    // UNCHARTED_SAMPLER_NULL_BORDER=0: as before. Ported from the PC port: a sampler can ask for a
    // custom border colour while the border table address is 0: no table, transparent black.
    static const bool null_border_guard = [] {
        const char* env = std::getenv("UNCHARTED_SAMPLER_NULL_BORDER");
        return !(env && env[0] == '0');
    }();
    if (null_border_guard && border_color == vk::BorderColor::eFloatCustomEXT &&
        border_color_base.Address<VAddr>() == 0) {
        border_color = vk::BorderColor::eFloatTransparentBlack;
    }
    if (border_color == vk::BorderColor::eFloatCustomEXT) {
'''
    text = _uc_once(text, old, new, "sampler custom border block")
    path.write_text(text, encoding="utf-8")
    print("sampler null border table guard applied")



# ---- U2 batch (ported from the PC port): D1 whole-range scalar copy invalidation, F small
# written buffer read-back, G tiny (aim autofocus) read-back, H resolution independent focus centre.
# Each has an env switch that defaults on; =0 turns it off. Patch functions are idempotent.

UC_D1_OLD = "    rasterizer.GetTextureCache().InvalidateMemoryFromGPU(dst.base_address, size);\n    static std::atomic<u32> total{0}, from_gpu{0};\n"
UC_D1_NEW = r'''    // UNCHARTED_SCALAR_COPY_WHOLE_RANGE (default on; =0 off): every image overlapping the copied
    // range is invalidated, not only the one starting at the destination (PC: #38).
    {
        static const bool whole_range = [] {
            const char* env = std::getenv("UNCHARTED_SCALAR_COPY_WHOLE_RANGE");
            return !(env && env[0] == '0');
        }();
        rasterizer.GetTextureCache().InvalidateMemoryFromGPU(dst.base_address, size, whole_range);
    }
    static std::atomic<u32> total{0}, from_gpu{0};
'''


def patch_scalar_copy_whole_range(root: Path) -> None:
    """UNCHARTED_SCALAR_COPY_WHOLE_RANGE (default on): the scalar copy HLE invalidates the images
    overlapping its destination range (PC vk_shader_hle.cpp passes whole_range = true)."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_shader_hle.cpp"
    text = path.read_text(encoding="utf-8")
    if "UNCHARTED_SCALAR_COPY_WHOLE_RANGE" in text:
        return
    text = _uc_once(text, UC_D1_OLD, UC_D1_NEW, "scalar copy InvalidateMemoryFromGPU call")
    path.write_text(text, encoding="utf-8")
    print("scalar copy whole-range invalidation applied")


UC_F_HEADER_DECL_OLD = "    void ProcessDownloadImages();\n"
UC_F_HEADER_DECL_NEW = UC_F_HEADER_DECL_OLD + r'''    /// UNCHARTED_READBACK_SMALL_BUFFERS (default on; =0 off): notes the small (<= 64 bytes) buffers
    /// a shader writes; the next end-of-pipe event copies them to guest memory (synchronous).
    void NoteSmallWrittenBuffers(const Shader::Info& stage);
    void ReadBackSmallWrittenBuffers();
'''
UC_F_HEADER_MEMBER_OLD = "    VideoCore::BufferCache buffer_cache;\n"
UC_F_HEADER_MEMBER_NEW = UC_F_HEADER_MEMBER_OLD + r'''    // UNCHARTED_READBACK_SMALL_BUFFERS: (address, size) of small GPU-written buffers since the last EOP.
    std::mutex uncharted_small_written_mutex;
    std::vector<std::pair<VAddr, u32>> uncharted_small_written;
'''
UC_F_CPP_FNS = r'''// UNCHARTED_READBACK_SMALL_BUFFERS (default on; =0 off, PC: BB_READBACK_SMALL_BUFFERS): small
// buffers that compute shaders write are copied back to guest memory at the next end-of-pipe
// event, so the game reads its results on the CPU (brightness flicker, untextured weapons).
void Rasterizer::NoteSmallWrittenBuffers(const Shader::Info& stage) {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_READBACK_SMALL_BUFFERS");
        return !(env && env[0] == '0');
    }();
    if (!enabled) {
        return;
    }
    for (const auto& desc : stage.buffers) {
        if (desc.IsSpecial() || !desc.is_written) {
            continue;
        }
        const auto sharp = desc.GetSharp(stage);
        const u32 size = sharp.GetSize();
        if (!sharp.base_address || size == 0 || size > 64) {
            continue;
        }
        std::scoped_lock lk{uncharted_small_written_mutex};
        const std::pair<VAddr, u32> range{sharp.base_address, size};
        if (uncharted_small_written.size() < 16 &&
            std::ranges::find(uncharted_small_written, range) == uncharted_small_written.end()) {
            uncharted_small_written.push_back(range);
        }
    }
}

void Rasterizer::ReadBackSmallWrittenBuffers() {
    std::vector<std::pair<VAddr, u32>> ranges;
    {
        std::scoped_lock lk{uncharted_small_written_mutex};
        if (uncharted_small_written.empty()) {
            return;
        }
        ranges.swap(uncharted_small_written);
    }
    for (const auto& [address, size] : ranges) {
        if (buffer_cache.IsRegionGpuModified(address, size)) {
            buffer_cache.ReadMemory(address, size, false, true);
        }
    }
}

'''
UC_F_CPP_ANCHOR = "void Rasterizer::ProcessDownloadImages() {\n"
UC_F_DISPATCH_OLD = "    if (!BindResources(pipeline)) {\n        return;\n    }\n\n    if (needs_barrier) {\n        runtime.FlushBarriers();\n"
UC_F_DISPATCH_NEW = "    if (!BindResources(pipeline)) {\n        return;\n    }\n    NoteSmallWrittenBuffers(cs);\n\n    if (needs_barrier) {\n        runtime.FlushBarriers();\n"
UC_F_EOP_OLD = "void RunEventWriteEop(Vulkan::Rasterizer& rasterizer, const u8* data) {\n    const auto eop = *reinterpret_cast<const PM4CmdEventWriteEop*>(data);\n    rasterizer.ProcessDownloadImages();\n"
UC_F_EOP_NEW = UC_F_EOP_OLD + "    // UNCHARTED_READBACK_SMALL_BUFFERS: small GPU results since the last event go to guest memory.\n    rasterizer.ReadBackSmallWrittenBuffers();\n"


def patch_small_written_readback(root: Path) -> None:
    """UNCHARTED_READBACK_SMALL_BUFFERS (default on): small GPU-written storage buffers of dispatches
    are noted and copied to guest memory at the end-of-pipe event (synchronous variant)."""
    rast_dir = root / "shadps4/video_core/renderer_vulkan"
    header = rast_dir / "vk_rasterizer.h"
    text = header.read_text(encoding="utf-8")
    if "NoteSmallWrittenBuffers" not in text:
        text = _uc_once(text, UC_F_HEADER_DECL_OLD, UC_F_HEADER_DECL_NEW, "vk_rasterizer.h ProcessDownloadImages")
        text = _uc_once(text, UC_F_HEADER_MEMBER_OLD, UC_F_HEADER_MEMBER_NEW, "vk_rasterizer.h buffer_cache member")
        header.write_text(text, encoding="utf-8")
    path = rast_dir / "vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if "NoteSmallWrittenBuffers(cs);" not in text:
        text = _uc_once(text, UC_F_CPP_ANCHOR, UC_F_CPP_FNS + UC_F_CPP_ANCHOR, "vk_rasterizer.cpp ProcessDownloadImages")
        text = _uc_once(text, UC_F_DISPATCH_OLD, UC_F_DISPATCH_NEW, "vk_rasterizer.cpp DispatchRecord BindResources")
        path.write_text(text, encoding="utf-8")
    liverpool = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = liverpool.read_text(encoding="utf-8")
    if "ReadBackSmallWrittenBuffers();" not in text:
        text = _uc_once(text, UC_F_EOP_OLD, UC_F_EOP_NEW, "liverpool.cpp RunEventWriteEop")
        liverpool.write_text(text, encoding="utf-8")
    print("small written buffer read-back applied")


UC_G_HELPER = r'''// UNCHARTED_TINY_READBACK (default on; =0 off, PC: BB_TINY_READBACK): U2's aiming autofocus renders
// the depth under the crosshair into a 1x1 R32F image that the CPU reads. Images of at most 4x4
// pixels that the GPU writes are copied back after each use, without waiting for the GPU.
static bool UnchartedTinyReadback(const Image& image) {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_TINY_READBACK");
        return !(env && env[0] == '0');
    }();
    const auto& size = image.info.size;
    return enabled && image.info.guest_address != 0 && size.depth == 1 &&
           size.width * size.height <= 16 &&
           (!image.info.props.is_tiled || (size.width == 1 && size.height == 1));
}

'''
UC_G_FIND_TEXTURE_ANCHOR = "ImageView& TextureCache::FindTexture(ImageId image_id, const ImageDesc& desc, ViewMemo* memo,\n"
UC_G_FT_OLD = ("            image.info.guest_address != 0) {\n"
               "            std::unique_lock lk{download_images_mutex};\n"
               "            download_images.emplace(image_id);\n"
               "        }\n"
               "    }\n"
               "    if (refresh) {\n")
UC_G_FT_NEW = ("            image.info.guest_address != 0) {\n"
               "            std::unique_lock lk{download_images_mutex};\n"
               "            download_images.emplace(image_id);\n"
               "        } else if (UnchartedTinyReadback(image)) {\n"
               "            std::unique_lock lk{download_images_mutex};\n"
               "            download_images.emplace(image_id);\n"
               "        }\n"
               "    }\n"
               "    if (refresh) {\n")
UC_G_RT_OLD = ("    if (readback_linear_images && (!image.info.props.is_tiled || image.info.size.width <= 8)) {\n"
               "        std::unique_lock lk{download_images_mutex};\n"
               "        download_images.emplace(image_id);\n"
               "    }\n"
               "    image.usage.render_target = 1u;\n")
UC_G_RT_NEW = ("    if (readback_linear_images && (!image.info.props.is_tiled || image.info.size.width <= 8)) {\n"
               "        std::unique_lock lk{download_images_mutex};\n"
               "        download_images.emplace(image_id);\n"
               "    } else if (UnchartedTinyReadback(image)) {\n"
               "        std::unique_lock lk{download_images_mutex};\n"
               "        download_images.emplace(image_id);\n"
               "    }\n"
               "    image.usage.render_target = 1u;\n")


def patch_tiny_readback(root: Path) -> None:
    """UNCHARTED_TINY_READBACK (default on): tiny storage images and render targets join the
    download queue that ProcessDownloadImages copies at the end-of-pipe event."""
    path = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if "UnchartedTinyReadback" in text:
        return
    text = _uc_once(text, UC_G_FIND_TEXTURE_ANCHOR, UC_G_HELPER + UC_G_FIND_TEXTURE_ANCHOR, "FindTexture anchor")
    text = _uc_once(text, UC_G_FT_OLD, UC_G_FT_NEW, "FindTexture storage readback")
    text = _uc_once(text, UC_G_RT_OLD, UC_G_RT_NEW, "FindRenderTarget readback")
    path.write_text(text, encoding="utf-8")
    print("tiny readback applied")


UC_TS_HELPER = r'''// UNCHARTED_TINY_STALE (opt-in, default off): tiny readbacks (UnchartedTinyReadback) are submitted
// without a Finish. Each copy is landed in guest memory at a later end-of-pipe event, once its
// submit has completed, so the CPU sees a value one flip old instead of waiting for the GPU.
static bool UnchartedTinyReadback(const Image& image);
static bool UnchartedTinyStale() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_TINY_STALE");
        return env && env[0] == '1';
    }();
    return enabled;
}

'''
UC_TS_ANCHOR_HELPER = "// gow3: every copy is recorded first and the GPU is waited for once. A wait per image (as\n"
UC_TS_LOOP_OLD = ("    for (const ImageId image_id : download_images) {\n"
                  "        if (auto download = RecordImageDownload(image_id)) {\n"
                  "            pending.push_back(*download);\n")
UC_TS_LOOP_NEW = ("    for (const ImageId image_id : download_images) {\n"
                  "        if (auto download = RecordImageDownload(image_id)) {\n"
                  "            if (UnchartedTinyStale() && UnchartedTinyReadback(slot_images[image_id])) {\n"
                  "                tiny_now.push_back(*download);\n"
                  "                continue;\n"
                  "            }\n"
                  "            pending.push_back(*download);\n")
UC_TS_CLEAR_OLD = ("    download_images.clear();\n"
                   "    if (pending.empty()) {\n"
                   "        return;\n"
                   "    }\n")
UC_TS_CLEAR_NEW = ("    download_images.clear();\n"
                   "    if (UnchartedTinyStale()) {\n"
                   "        const auto land = [this](const PendingDownload& download) {\n"
                   "            download.staging.Invalidate();\n"
                   "            Core::Memory::Instance()->TryWriteBacking(download.guest_address,\n"
                   "                                                      download.staging.mapped,\n"
                   "                                                      download.size);\n"
                   "            runtime.GetStagingPool().FreeDeferred(download.staging);\n"
                   "        };\n"
                   "        // Land the copies whose submit has completed; never wait for them.\n"
                   "        for (auto it = tiny_stale.begin(); it != tiny_stale.end();) {\n"
                   "            if (scheduler.IsFree(it->first)) {\n"
                   "                land(it->second);\n"
                   "                it = tiny_stale.erase(it);\n"
                   "            } else {\n"
                   "                ++it;\n"
                   "            }\n"
                   "        }\n"
                   "        if (!tiny_now.empty()) {\n"
                   "            const u64 tick = scheduler.SubmitForLanding();\n"
                   "            for (const PendingDownload& download : tiny_now) {\n"
                   "                tiny_stale.emplace_back(tick, download);\n"
                   "            }\n"
                   "            tiny_now.clear();\n"
                   "        }\n"
                   "        // Bounded: only when the GPU is more than four submits behind does it wait.\n"
                   "        while (tiny_stale.size() > 4) {\n"
                   "            scheduler.Wait(tiny_stale.front().first);\n"
                   "            land(tiny_stale.front().second);\n"
                   "            tiny_stale.erase(tiny_stale.begin());\n"
                   "        }\n"
                   "    }\n"
                   "    if (pending.empty()) {\n"
                   "        return;\n"
                   "    }\n")
UC_TS_HDR_OLD = "    std::unordered_set<ImageId> download_images;\n"
UC_TS_HDR_NEW = (UC_TS_HDR_OLD +
                 "    /// UNCHARTED_TINY_STALE (opt-in): tiny readback copies of this flip, and copies submitted\n"
                 "    /// without a wait as (submit tick, copy) until their tick is free.\n"
                 "    std::vector<PendingDownload> tiny_now;\n"
                 "    std::vector<std::pair<u64, PendingDownload>> tiny_stale;\n")


def patch_tiny_stale(root: Path) -> None:
    """UNCHARTED_TINY_STALE (opt-in, default off): tiny readback copies are submitted without
    waiting; they land in guest memory at a later end-of-pipe event once their tick is free."""
    cpp = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    hdr = root / "shadps4/video_core/texture_cache/texture_cache.h"
    text = cpp.read_text(encoding="utf-8")
    if "UnchartedTinyStale" in text:
        return
    text = _uc_once(text, UC_TS_ANCHOR_HELPER, UC_TS_HELPER + UC_TS_ANCHOR_HELPER, "tiny stale helper")
    text = _uc_once(text, UC_TS_LOOP_OLD, UC_TS_LOOP_NEW, "tiny stale download loop")
    text = _uc_once(text, UC_TS_CLEAR_OLD, UC_TS_CLEAR_NEW, "tiny stale land and submit")
    cpp.write_text(text, encoding="utf-8")
    header = hdr.read_text(encoding="utf-8")
    header = _uc_once(header, UC_TS_HDR_OLD, UC_TS_HDR_NEW, "tiny stale members")
    hdr.write_text(header, encoding="utf-8")
    print("tiny stale applied")


UC_H_HEADER = r'''// SPDX-License-Identifier: GPL-2.0-or-later
// uncharted-arm (ported from the PC port's bbport_focus_fix.h): resolution independent aiming
// autofocus centre, shared by the shader recompiler and the shader cache.
#pragma once

#include <cstdlib>

namespace UnchartedFocusFix {

/// Uncharted 2 and 3's aiming autofocus (pixel shader 9f801363) samples the scene depth around
/// constants[0..1], the screen centre in 0..1, with constants[6..7] = 1 / render size. The game
/// computes the centre as 960 and 540 times those, so at 2560x1440 it measured wrong and blurred
/// everything behind Drake while aiming. The translated shader takes the centre as
/// constants[0] / (constants[6] * 1920) and constants[1] / (constants[7] * 1080): unchanged at
/// 1920x1080, 0.5 at any other size. BB_FOCUS_FIX=0: off.
inline bool FocusCentreShader(unsigned long long hash) {
    static const bool on = [] {
        const char* env = std::getenv("BB_FOCUS_FIX");
        return !(env && env[0] == '0');
    }();
    return on && static_cast<unsigned>(hash) == 0x9f801363u;
}

} // namespace UnchartedFocusFix
'''
UC_H_HEADER_PATH = "shim/uncharted_focus_fix.h"
UC_H_TRANSLATE_INC_OLD = '#include "shader_recompiler/frontend/translate/translate.h"\n'
UC_H_TRANSLATE_INC_NEW = UC_H_TRANSLATE_INC_OLD + '#include "uncharted_focus_fix.h"\n'
UC_H_SMRD_OLD = "        ir.SetScalarReg(dst_reg + i, ir.ReadConstBuffer(vsharp, index, buffer_info));\n"
UC_H_SMRD_NEW = r'''        IR::U32 value = ir.ReadConstBuffer(vsharp, index, buffer_info);
        // UNCHARTED focus centre (BB_FOCUS_FIX, default on): the autofocus's screen centre for the
        // render size (uncharted_focus_fix.h).
        if (smrd.imm && smrd.offset + i < 2 && UnchartedFocusFix::FocusCentreShader(info.pgm_hash)) {
            const u32 axis = smrd.offset + i;
            const IR::F32 inverse_size = ir.BitCast<IR::F32>(
                ir.ReadConstBuffer(vsharp, ir.Imm32(6 + axis), buffer_info));
            const IR::F32 centre = ir.FPDiv(
                ir.BitCast<IR::F32>(value),
                ir.FPMul(inverse_size, ir.Imm32(axis == 0 ? 1920.0f : 1080.0f)));
            value = ir.BitCast<IR::U32>(centre);
        }
        ir.SetScalarReg(dst_reg + i, value);
'''
UC_H_SER_INC_OLD = '#include "shader_recompiler/ir/passes/ir_passes.h"\n'
UC_H_SER_INC_NEW = UC_H_SER_INC_OLD + '#include "uncharted_focus_fix.h"\n'
UC_H_NAME_OLD = '    return fmt::format("{:#018x}_{}{}", pgm_hash, perm_idx, clamp);\n'
UC_H_NAME_NEW = r'''    // BB_FOCUS_FIX (default on): the focus shader is translated differently, so it gets its own name.
    const char* focus = UnchartedFocusFix::FocusCentreShader(pgm_hash) ? "_fc1" : "";
    return fmt::format("{:#018x}_{}{}{}", pgm_hash, perm_idx, clamp, focus);
'''


def patch_focus_centre(root: Path) -> None:
    """BB_FOCUS_FIX (default on): resolution independent autofocus centre in shader 9f801363.
    The translation is in the SMRD path; the shader binary gets the _fc1 cache name."""
    header = root / "shim" / "uncharted_focus_fix.h"
    if not header.exists() or header.read_text(encoding="utf-8") != UC_H_HEADER:
        header.write_text(UC_H_HEADER, encoding="utf-8")
    scalar = root / "shadps4/shader_recompiler/frontend/translate/scalar_memory.cpp"
    text = scalar.read_text(encoding="utf-8")
    if "UnchartedFocusFix" not in text:
        text = _uc_once(text, UC_H_TRANSLATE_INC_OLD, UC_H_TRANSLATE_INC_NEW, "scalar_memory.cpp include")
        text = _uc_once(text, UC_H_SMRD_OLD, UC_H_SMRD_NEW, "scalar_memory.cpp S_LOAD_DWORD")
        scalar.write_text(text, encoding="utf-8")
    serialization = root / "shadps4/video_core/renderer_vulkan/vk_pipeline_serialization.cpp"
    text = serialization.read_text(encoding="utf-8")
    if "UnchartedShaderBinaryName" not in text:
        raise SystemExit("patch_focus_centre needs patch_effect_loop_clamp (UnchartedShaderBinaryName) first")
    if "UnchartedFocusFix::FocusCentreShader(pgm_hash)" not in text:
        text = _uc_once(text, UC_H_SER_INC_OLD, UC_H_SER_INC_NEW, "serialization include")
        text = _uc_once(text, UC_H_NAME_OLD, UC_H_NAME_NEW, "UnchartedShaderBinaryName return")
        serialization.write_text(text, encoding="utf-8")
    print("focus centre applied")


def patch_shader_hle_default_return(root: Path) -> None:
    """ExecuteShaderHLE's switch lost its `default:` label when the scalar copy cases were added
    (a dead `return false;` followed the last case and the function fell off its end for any
    other shader: undefined behaviour in a non-void function). Restore `default: return false;`."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_shader_hle.cpp"
    text = path.read_text(encoding="utf-8")
    good = "    default:\n        return false;\n    }\n}\n"
    bad = (
        "        return ExecuteScalarCopyHLE(info, cs_program, rasterizer, 64);\n"
        "        return false;\n    }\n}\n"
    )
    if "return ExecuteScalarCopyHLE(info, cs_program, rasterizer, 64);\n" + good in text:
        return
    if text.count(bad) != 1:
        raise SystemExit(f"{path}: ExecuteShaderHLE tail anchor missing or not unique")
    path.write_text(
        text.replace(
            bad,
            "        return ExecuteScalarCopyHLE(info, cs_program, rasterizer, 64);\n" + good,
            1,
        ),
        encoding="utf-8",
    )


# ---- UNCHARTED_TRACE_SYNC=1 (opt-in, inert when unset): time that threads spend blocked on the
# GPU ("leaf" sites) and inside synchronous readbacks ("path" sites, inclusive, overlapping the
# leaves), printed every 5 s as [uncharted-sync] lines. Written by patch_uncharted_sync_trace.

UC_SYNC_HEADER = r'''// SPDX-License-Identifier: GPL-2.0-or-later
// uncharted-arm diagnostic, opt-in with UNCHARTED_TRACE_SYNC=1. Inert when unset.
// Leaf sites: the calling thread blocks on the GPU timeline, a fence, a host copy or a sync
// round trip. Path sites: inclusive time of a synchronous readback (they overlap the leaves).
// Every 5 s the top 12 sites of each kind are printed to stderr as [uncharted-sync] lines.
#pragma once
#include <pthread.h>
#include <algorithm>
#include <chrono>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <initializer_list>
#include <map>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace UnchartedSync {

struct Agg {
    std::uint64_t calls = 0;
    std::uint64_t ns = 0;
};

inline std::mutex& Mutex() {
    static std::mutex mutex;
    return mutex;
}

// Key: "kind|site|thread".
inline std::map<std::string, Agg>& Sites() {
    static std::map<std::string, Agg> sites;
    return sites;
}

inline void Dump() {
    std::map<std::string, Agg> window;
    {
        std::scoped_lock lk{Mutex()};
        window.swap(Sites());
    }
    struct Row {
        std::string kind;
        std::string site;
        std::string thread;
        Agg agg;
    };
    std::vector<Row> leaf;
    std::vector<Row> path;
    double leaf_ms = 0.0;
    double path_ms = 0.0;
    for (const auto& [key, agg] : window) {
        const auto first = key.find('|');
        const auto second = key.find('|', first + 1);
        Row row{key.substr(0, first), key.substr(first + 1, second - first - 1),
                key.substr(second + 1), agg};
        if (row.kind == "leaf") {
            leaf_ms += static_cast<double>(agg.ns) / 1e6;
            leaf.push_back(row);
        } else {
            path_ms += static_cast<double>(agg.ns) / 1e6;
            path.push_back(row);
        }
    }
    const auto by_time = [](const Row& a, const Row& b) { return a.agg.ns > b.agg.ns; };
    std::sort(leaf.begin(), leaf.end(), by_time);
    std::sort(path.begin(), path.end(), by_time);
    std::fprintf(stderr,
                 "[uncharted-sync] window=5s summary leaf_blocked_ms=%.1f path_inclusive_ms=%.1f\n",
                 leaf_ms, path_ms);
    for (const auto* rows : {&leaf, &path}) {
        std::size_t shown = 0;
        for (const auto& row : *rows) {
            if (shown++ == 12) {
                break;
            }
            const double total_ms = static_cast<double>(row.agg.ns) / 1e6;
            const double avg_us = row.agg.calls ? static_cast<double>(row.agg.ns) / 1e3 /
                                                      static_cast<double>(row.agg.calls)
                                                : 0.0;
            std::fprintf(stderr,
                         "[uncharted-sync] window=5s kind=%s site=%s thread=%s calls=%llu "
                         "total_ms=%.2f avg_us=%.1f\n",
                         row.kind.c_str(), row.site.c_str(), row.thread.c_str(),
                         static_cast<unsigned long long>(row.agg.calls), total_ms, avg_us);
        }
    }
    std::fflush(stderr);
}

inline bool Enabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_TRACE_SYNC");
        if (!(env && env[0] == '1')) {
            return false;
        }
        std::thread([] {
            for (;;) {
                std::this_thread::sleep_for(std::chrono::seconds(5));
                Dump();
            }
        }).detach();
        return true;
    }();
    return enabled;
}

inline std::string ThreadClass() {
    char name[64]{};
    pthread_getname_np(pthread_self(), name, sizeof(name));
    if (name[0] != '\0') {
        std::string text{name};
        if (text.rfind("gow3:", 0) == 0) {
            text.erase(0, 5);
        }
        return text;
    }
    const auto id = std::hash<std::thread::id>{}(std::this_thread::get_id()) % 100000;
    return "tid" + std::to_string(id);
}

// RAII timer. Disabled: one branch on a cached flag, no allocation.
class Scope {
public:
    Scope(bool leaf, const char* site, const char* file = nullptr, unsigned line = 0) {
        if (!Enabled()) {
            return;
        }
        on_ = true;
        leaf_ = leaf;
        name_ = site;
        if (file) {
            const char* base = std::strrchr(file, '/');
            name_ += '@';
            name_ += base ? base + 1 : file;
            name_ += ':';
            name_ += std::to_string(line);
        }
        start_ = std::chrono::steady_clock::now();
    }
    ~Scope() {
        if (!on_) {
            return;
        }
        const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
            std::chrono::steady_clock::now() - start_).count();
        const std::string key = std::string(leaf_ ? "leaf|" : "path|") + name_ + "|" + ThreadClass();
        std::scoped_lock lk{Mutex()};
        Agg& agg = Sites()[key];
        agg.calls++;
        agg.ns += static_cast<std::uint64_t>(ns);
    }
    Scope(const Scope&) = delete;
    Scope& operator=(const Scope&) = delete;

private:
    std::string name_;
    std::chrono::steady_clock::time_point start_{};
    bool on_ = false;
    bool leaf_ = false;
};

} // namespace UnchartedSync
'''
UC_SYNC_INCLUDE = '#include "video_core/uncharted_sync_trace.h"\n'


def _uc_sync_apply(path: Path, include_anchor: str, edits: list) -> None:
    text = path.read_text(encoding="utf-8")
    if "UnchartedSync::Scope" in text:
        return
    for old, new, label in edits:
        text = _uc_once(text, old, new, f"{path.name} {label}")
    text = _uc_once(text, include_anchor, include_anchor + UC_SYNC_INCLUDE, f"{path.name} include")
    path.write_text(text, encoding="utf-8")


def patch_uncharted_sync_trace(root: Path) -> None:
    """UNCHARTED_TRACE_SYNC=1 (opt-in): per-site blocked time (leaf) and readback time (path)."""
    header = root / "shadps4/video_core/uncharted_sync_trace.h"
    if not header.exists() or header.read_text(encoding="utf-8") != UC_SYNC_HEADER:
        header.write_text(UC_SYNC_HEADER, encoding="utf-8")
    vk = root / "shadps4/video_core/renderer_vulkan"
    buf = root / "shadps4/video_core/buffer_cache"
    tex = root / "shadps4/video_core/texture_cache"
    sync_scope = 'UnchartedSync::Scope sync_scope{'
    _uc_sync_apply(vk / "vk_scheduler.cpp", '#include "video_core/renderer_vulkan/vk_tick_work.h"\n', [
        ("void Scheduler::Wait(u64 tick, std::source_location caller, u64 submit_ns) {\n",
         "void Scheduler::Wait(u64 tick, std::source_location caller, u64 submit_ns) {\n"
         "    " + sync_scope + 'true, "scheduler.Wait", caller.file_name(), caller.line()};\n',
         "Scheduler::Wait"),
        ("        Gow3Stats::WaitTimer timer{Gow3Stats::host_copies_wait_ns};\n        Gow3Stats::host_copy_waits",
         "        " + sync_scope + 'true, "scheduler.WaitHostCopies"};\n'
         "        Gow3Stats::WaitTimer timer{Gow3Stats::host_copies_wait_ns};\n        Gow3Stats::host_copy_waits",
         "WaitHostCopies"),
        ("    Gow3Stats::WaitTimer timer{Gow3Stats::copy_threads_wait_ns};\n",
         "    " + sync_scope + 'true, "scheduler.CopyThreadsWait"};\n'
         "    Gow3Stats::WaitTimer timer{Gow3Stats::copy_threads_wait_ns};\n",
         "CopyThreadsWait"),
        ("    Gow3Stats::WaitTimer timer{Gow3Stats::host_copies_wait_ns};\n    KickRecording(true);\n    while (deferred_signals_done",
         "    " + sync_scope + 'true, "scheduler.WaitDeferredSignals"};\n'
         "    Gow3Stats::WaitTimer timer{Gow3Stats::host_copies_wait_ns};\n    KickRecording(true);\n    while (deferred_signals_done",
         "WaitDeferredSignals"),
        ("    Gow3Stats::WaitTimer timer{Gow3Stats::sync_recording_ns};\n",
         "    " + sync_scope + 'true, "scheduler.SyncRecording"};\n'
         "    Gow3Stats::WaitTimer timer{Gow3Stats::sync_recording_ns};\n",
         "SyncRecording"),
        ("        work_semaphore.Wait(op.gpu_tick);\n",
         "        " + sync_scope + 'true, "scheduler.priorityOp.Wait"};\n'
         "        work_semaphore.Wait(op.gpu_tick);\n",
         "priority op wait"),
    ])
    _uc_sync_apply(vk / "vk_presenter.cpp", '#include "common/debug.h"\n', [
        ("        vk::Result result = instance.GetDevice().waitForFences(frame->present_done, false,\n",
         "        " + sync_scope + 'true, "presenter.waitForFences"};\n'
         "        vk::Result result = instance.GetDevice().waitForFences(frame->present_done, false,\n",
         "present fence wait"),
        ("    const auto wait = [&]() {\n",
         "    const auto wait = [&]() {\n"
         "        " + sync_scope + 'true, "presenter.waitForFences.lambda"};\n',
         "present fence wait lambda"),
    ])
    _uc_sync_apply(vk / "vk_shader_hle.cpp", '#include "video_core/renderer_vulkan/vk_runtime.h"\n', [
        ("        buffer_cache.ReadMemory(src.base_address, size, false, true);\n",
         "        " + sync_scope + 'false, "scalar_copy_hle:ReadMemory"};\n'
         "        buffer_cache.ReadMemory(src.base_address, size, false, true);\n",
         "scalar copy readback"),
    ])
    _uc_sync_apply(vk / "vk_rasterizer.cpp", '#include "video_core/renderer_vulkan/vk_tick_work.h"\n', [
        ("bool Rasterizer::ReadMemory(VAddr addr, u64 size, bool assume_locks) {\n",
         "bool Rasterizer::ReadMemory(VAddr addr, u64 size, bool assume_locks) {\n"
         "    " + sync_scope + 'false, "rast:ReadMemory"};\n',
         "Rasterizer::ReadMemory"),
        ("void Rasterizer::ReadBackSmallWrittenBuffers() {\n",
         "void Rasterizer::ReadBackSmallWrittenBuffers() {\n"
         "    " + sync_scope + 'false, "small_written:ReadBackSmallWrittenBuffers"};\n',
         "ReadBackSmallWrittenBuffers"),
        ("            buffer_cache.ReadMemory(address, size, false, true);\n",
         "            " + sync_scope + 'false, "small_written:ReadMemory"};\n'
         "            buffer_cache.ReadMemory(address, size, false, true);\n",
         "small written readback"),
        ("void Rasterizer::ProcessDownloadImages() {\n",
         "void Rasterizer::ProcessDownloadImages() {\n"
         "    " + sync_scope + 'false, "eop:ProcessDownloadImages"};\n',
         "ProcessDownloadImages"),
    ])
    _uc_sync_apply(buf / "buffer_cache.cpp", '#include "gow3_toggles.h"\n', [
        ("void BufferCache::ReadMemory(VAddr device_addr, u64 size, bool is_write, bool assume_locks) {\n",
         "void BufferCache::ReadMemory(VAddr device_addr, u64 size, bool is_write, bool assume_locks) {\n"
         "    " + sync_scope + 'false, "buffer:ReadMemory"};\n',
         "BufferCache::ReadMemory"),
        ("void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {\n",
         "void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {\n"
         "    " + sync_scope + 'false, "buffer:DownloadMemory"};\n',
         "BufferCache::DownloadMemory"),
    ])
    _uc_sync_apply(tex / "texture_cache.cpp", '#include "gow3_toggles.h"\n', [
        ("bool TextureCache::ResolveReadbacks(VAddr address, u64 size, bool assume_locks,\n"
         "                                    ReadbackSource source) {\n",
         "bool TextureCache::ResolveReadbacks(VAddr address, u64 size, bool assume_locks,\n"
         "                                    ReadbackSource source) {\n"
         "    " + sync_scope + 'false, "texture:ResolveReadbacks"};\n',
         "ResolveReadbacks"),
    ])
    _uc_sync_apply(root / "shadps4/video_core/page_manager.cpp", '#include "common/assert.h"\n', [
        ("            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);\n",
         "            " + sync_scope + 'false, "fault:ReadMemory"};\n'
         "            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);\n",
         "fault read"),
    ])
    _uc_sync_apply(root / "shadps4/video_core/amdgpu/liverpool.h", "#pragma once\n", [
        ("            sem.acquire();\n        } else {\n",
         "            " + sync_scope + 'true, "liverpool:SendCommandWait"};\n'
         "            sem.acquire();\n        } else {\n",
         "SendCommand wait"),
    ])
    print("uncharted sync trace applied")


# ---- UNCHARTED_SYNC_COALESCE=1 (opt-in, default off): option B. The readbacks an end-of-pipe event
# issues (image downloads, small written buffers, buffer downloads they make) record their copies
# and defer the Finish and the guest write-back; the event then drains once and runs the deferred
# write-backs in order before its label is written. Other readbacks (scalar copy, page faults,
# CPU reads, arena migration) keep the immediate path. Written by patch_uncharted_coalesce.

UC_COALESCE_HEADER = r'''// SPDX-License-Identifier: GPL-2.0-or-later
// uncharted-arm diagnostic/perf switch, opt-in with UNCHARTED_SYNC_COALESCE=1 (default off).
// Within one end-of-pipe event (RunEventWriteEop) the readbacks defer their GPU drain and guest
// write-back; End() drains once and runs the deferred work in order, before the event's label.
#pragma once
#include <cstdlib>
#include <functional>
#include <vector>
#include "video_core/uncharted_sync_trace.h"

namespace UnchartedCoalesce {

inline bool Enabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_SYNC_COALESCE");
        return env && env[0] == '1';
    }();
    return enabled;
}

inline int& Depth() {
    static thread_local int depth = 0;
    return depth;
}

inline std::vector<std::function<void()>>& Queue() {
    static thread_local std::vector<std::function<void()>> queue;
    return queue;
}

// True inside an end-of-pipe event on this thread: readbacks may defer their drain.
inline bool Active() {
    return Depth() > 0;
}

inline void Begin(bool force = false) {
    if (force || Enabled()) {
        ++Depth();
    }
}

inline void Defer(std::function<void()> fn) {
    UnchartedSync::Scope count{false, "coalesce:deferred"};
    Queue().push_back(std::move(fn));
}

// Ends the event: one drain (only when something was deferred), then the deferred work in order.
template <typename Drain>
inline void End(Drain&& drain, bool force = false) {
    if (!force && !Enabled()) {
        return;
    }
    --Depth();
    auto& queue = Queue();
    if (queue.empty()) {
        return;
    }
    auto work = std::move(queue);
    queue.clear();
    {
        UnchartedSync::Scope drain_scope{false, "coalesce:drain"};
        drain();
    }
    for (auto& fn : work) {
        fn();
    }
}

} // namespace UnchartedCoalesce
'''


def patch_uncharted_coalesce(root: Path) -> None:
    """UNCHARTED_SYNC_COALESCE=1 (opt-in): one GPU drain per end-of-pipe event (option B)."""
    header = root / "shadps4/video_core/uncharted_coalesce.h"
    if not header.exists() or header.read_text(encoding="utf-8") != UC_COALESCE_HEADER:
        header.write_text(UC_COALESCE_HEADER, encoding="utf-8")
    inc = '#include "video_core/uncharted_coalesce.h"\n'
    # liverpool.cpp: the EOP event opens the scope around its readbacks and closes it before the label.
    liverpool = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = liverpool.read_text(encoding="utf-8")
    if "UnchartedCoalesce::Begin();" not in text:
        text = _uc_once(text, '#include "video_core/renderer_vulkan/vk_tick_work.h"\n',
                        '#include "video_core/renderer_vulkan/vk_tick_work.h"\n' + inc, "liverpool include")
        text = _uc_once(
            text,
            "    rasterizer.ProcessDownloadImages();\n"
            "    // UNCHARTED_READBACK_SMALL_BUFFERS: small GPU results since the last event go to guest memory.\n"
            "    rasterizer.ReadBackSmallWrittenBuffers();\n",
            "    UnchartedCoalesce::Begin();\n"
            "    rasterizer.ProcessDownloadImages();\n"
            "    // UNCHARTED_READBACK_SMALL_BUFFERS: small GPU results since the last event go to guest memory.\n"
            "    rasterizer.ReadBackSmallWrittenBuffers();\n"
            "    UnchartedCoalesce::End([&rasterizer] { rasterizer.Finish(); });\n",
            "liverpool EOP scope")
        liverpool.write_text(text, encoding="utf-8")
    # texture_cache.cpp: the end-of-pipe image download defers its drain and write-back.
    tex = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    text = tex.read_text(encoding="utf-8")
    if "UnchartedCoalesce::Active()" not in text:
        text = _uc_once(text, '#include "video_core/uncharted_sync_trace.h"\n',
                        '#include "video_core/uncharted_sync_trace.h"\n' + inc, "texture include")
        text = _uc_once(
            text,
            "    const auto start = std::chrono::steady_clock::now();\n"
            "    scheduler.Finish();\n"
            "    u64 bytes = 0;\n",
            "    if (UnchartedCoalesce::Active()) {\n"
            "        // Deferred to the end of the event: one drain for all of its readbacks.\n"
            "        auto keep = std::make_shared<boost::container::small_vector<PendingDownload, 16>>(\n"
            "            std::move(pending));\n"
            "        UnchartedCoalesce::Defer([this, keep] {\n"
            "            for (const PendingDownload& download : *keep) {\n"
            "                download.staging.Invalidate();\n"
            "                Core::Memory::Instance()->TryWriteBacking(download.guest_address,\n"
            "                                                          download.staging.mapped, download.size);\n"
            "                runtime.GetStagingPool().FreeDeferred(download.staging);\n"
            "            }\n"
            "        });\n"
            "        return;\n"
            "    }\n"
            "    const auto start = std::chrono::steady_clock::now();\n"
            "    scheduler.Finish();\n"
            "    u64 bytes = 0;\n",
            "texture deferred download")
        tex.write_text(text, encoding="utf-8")
    # buffer_cache.cpp: DownloadMemory's write-back becomes a closure; deferred inside an event.
    buf = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    original = text = buf.read_text(encoding="utf-8")
    if "UnchartedCoalesce::Active()" not in text:
        text = _uc_once(text, '#include "video_core/uncharted_sync_trace.h"\n',
                        '#include "video_core/uncharted_sync_trace.h"\n' + inc, "buffer include")
        text = _uc_once(
            text,
            "    runtime.CopyBuffer(arena, download.buffer, copies);\n"
            "    scheduler.Finish();\n"
            "\n"
            "    download.buffer->Invalidate(download.offset, download.size);\n"
            "    bool written_back = true;\n",
            "    runtime.CopyBuffer(arena, download.buffer, copies);\n"
            "    const auto write_back = [this, arena_base, device_addr, size, download, copies] {\n"
            "    download.buffer->Invalidate(download.offset, download.size);\n"
            "    bool written_back = true;\n",
            "buffer download head")
        text = _uc_once(
            text,
            "    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);\n"
            "}\n"
            "\n"
            "namespace {\n",
            "    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);\n"
            "    };\n"
            "    if (UnchartedCoalesce::Active()) {\n"
            "        UnchartedCoalesce::Defer(write_back);\n"
            "        return;\n"
            "    }\n"
            "    scheduler.Finish();\n"
            "    write_back();\n"
            "}\n"
            "\n"
            "namespace {\n",
            "buffer download tail")
    retry_guard = "    const bool pending_retry = coalesced &&\n"
    if retry_guard not in text:
        text = _uc_once(
            text,
            "    const auto write_back = [this, arena_base, device_addr, size, download, copies] {\n",
            "    const bool coalesced = UnchartedCoalesce::Active();\n"
            "    const auto write_back = [this, arena_base, device_addr, size, download, copies, coalesced] {\n",
            "buffer writeback batching state")
        text = _uc_once(
            text,
            "            gpu_modified_ranges.Add(dst_addr, copy.size);\n",
            "            gpu_modified_ranges.Add(dst_addr, copy.size);\n"
            "            if (coalesced) {\n"
            "                memory_tracker->MarkRegionAsGpuModified(dst_addr, copy.size);\n"
            "            }\n",
            "buffer writeback retry page")
        text = _uc_once(
            text,
            "    if (!written_back) {\n"
            "        return;\n"
            "    }\n"
            "    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);\n",
            "    // An earlier writeback may have requeued bytes on the same tracker page.\n"
            "    const VAddr page_start = Common::AlignDown(device_addr, TRACKER_BYTES_PER_PAGE);\n"
            "    const VAddr page_end = Common::AlignUp(device_addr + size, TRACKER_BYTES_PER_PAGE);\n"
            + retry_guard +
            "                               gpu_modified_ranges.Intersects(page_start, page_end - page_start);\n"
            "    if (!written_back || pending_retry) {\n"
            "        return;\n"
            "    }\n"
            "    memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);\n",
            "buffer writeback retry guard")
    tracker = root / "shadps4/video_core/buffer_cache/memory_tracker.h"
    tracker_text = tracker.read_text(encoding="utf-8")
    if "void MarkRegionAsGpuModified(" not in tracker_text:
        anchor = "    /// Unmark region as modified from the host GPU\n"
        tracker_text = _uc_once(
            tracker_text, anchor,
            """    /// Restore the page flags when a deferred writeback needs to be retried.
    void MarkRegionAsGpuModified(VAddr gpu_addr, u64 size) {
        IteratePages<false>(gpu_addr, size, [](RegionManager* manager, u64 offset, size_t bytes) {
            std::scoped_lock lk{manager->lock};
            manager->template ChangeRegionState<Type::GPU, true>(manager->GetCpuAddr() + offset,
                                                                 bytes);
        });
    }

""" + anchor, "buffer writeback retry tracker")
        tracker.write_text(tracker_text, encoding="utf-8")
    if text != original:
        buf.write_text(text, encoding="utf-8")
    print("uncharted sync coalesce applied")


def patch_u2_pc_copy_order(root: Path) -> None:
    """Opt-in PC scalar-copy ordering and exact GPU-written range checks."""
    base = root / "shadps4/video_core"
    renderer = base / "renderer_vulkan"
    anchors = {
        renderer / "vk_shader_hle.h": [
            ("bool IsOrderedScalarCopy(",
             "/// Attempts to execute a shader using HLE if possible.\n",
             "bool IsOrderedScalarCopy(const Shader::Info& info);\n\n")],
        renderer / "vk_shader_hle.cpp": [
            ("static bool ScalarCopyHleEnabled(",
             """static bool ExecuteScalarCopyHLE(const Shader::Info& info, const AmdGpu::ComputeProgram& cs_program,
                                 Rasterizer& rasterizer, u64 group_size) {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_SCALAR_COPY_HLE");
        return !(env && env[0] == '0');
    }();
    if (!enabled || info.buffers.size() != 2) {
""",
             """static bool ScalarCopyHleEnabled() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_SCALAR_COPY_HLE");
        return !(env && env[0] == '0');
    }();
    return enabled;
}

bool IsOrderedScalarCopy(const Shader::Info& info) {
    static const bool ordered = [] {
        const char* env = std::getenv("UNCHARTED_SCALAR_COPY_ORDERED");
        return env && env[0] == '1';
    }();
    return ordered && ScalarCopyHleEnabled() &&
           (info.pgm_hash == SCALAR_COPY_SHADER_HASH || info.pgm_hash == SCALAR_COPY64_SHADER_HASH);
}

static bool ExecuteScalarCopyHLE(const Shader::Info& info, const AmdGpu::ComputeProgram& cs_program,
                                 Rasterizer& rasterizer, u64 group_size) {
    if (!ScalarCopyHleEnabled() || info.buffers.size() != 2) {
"""),
            ("buffer_cache.NeedsGuestReadback(src.base_address, size)",
             "    const bool src_gpu = buffer_cache.IsRegionGpuModified(src.base_address, size);\n",
             "    const bool src_gpu = buffer_cache.NeedsGuestReadback(src.base_address, size);\n")],
        renderer / "vk_rasterizer.cpp": [
            ("if (IsOrderedScalarCopy(pipeline->GetStage(Shader::SwStage::Compute)))",
             """    if (pipelined) {
        PostDraw(pipeline, nullptr, false, 0, &CsRegs());
        return;
    }
    DispatchRecord(pipeline);
""",
             """    if (pipelined) {
        // Let guest-memory copies finish before the command thread flattens the next SRT.
        if (IsOrderedScalarCopy(pipeline->GetStage(Shader::SwStage::Compute))) {
            DrainDrawPipe();
        } else {
            PostDraw(pipeline, nullptr, false, 0, &CsRegs());
            return;
        }
    }
    DispatchRecord(pipeline);
"""),
            ("buffer_cache.NeedsGuestReadback(address, size)",
             """        if (buffer_cache.IsRegionGpuModified(address, size)) {
            UnchartedSync::Scope sync_scope{false, "small_written:ReadMemory"};""",
             """        if (buffer_cache.NeedsGuestReadback(address, size)) {
            UnchartedSync::Scope sync_scope{false, "small_written:ReadMemory"};""")],
        base / "buffer_cache/buffer_cache.h": [
            ("bool NeedsGuestReadback(",
             "    [[nodiscard]] bool IsRegionGpuModified(VAddr addr, size_t size);\n",
             "    [[nodiscard]] bool NeedsGuestReadback(VAddr addr, size_t size);\n")],
        base / "buffer_cache/buffer_cache.cpp": [
            ("bool BufferCache::NeedsGuestReadback(",
             "void BufferCache::ProcessFaultBuffer() {\n",
             """bool BufferCache::NeedsGuestReadback(VAddr addr, size_t size) {
    static const bool exact = [] {
        const char* env = std::getenv("UNCHARTED_READBACK_EXACT_RANGES");
        return env && env[0] == '1';
    }();
    // The caller owns the recording caches. A neighboring GPU write can dirty this page.
    return IsRegionGpuModified(addr, size) &&
           (!exact || gpu_modified_ranges.Intersects(addr, size));
}

""")],
    }
    insert_before = {"bool IsOrderedScalarCopy(", "bool BufferCache::NeedsGuestReadback("}
    updates = {}
    for path, edits in anchors.items():
        original = text = path.read_text(encoding="utf-8")
        for marker, anchor, replacement in edits:
            if marker in text:
                continue
            if text.count(anchor) != 1:
                raise SystemExit(f"Expected one PC copy anchor for {marker} in {path}")
            if marker in insert_before:
                replacement += anchor
            elif marker == "bool NeedsGuestReadback(":
                replacement = anchor + replacement
            text = text.replace(anchor, replacement, 1)
        if text != original:
            updates[path] = text
    for path, text in updates.items():
        path.write_text(text, encoding="utf-8")


def patch_u2_deferred_readback_empty_queue(root: Path) -> None:
    """Keep empty image-download batches from draining outstanding host copies."""
    path = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if '"UNCHARTED_DEFERRED_READBACK_EMPTY_QUEUE"' in text:
        return
    old = """    if (deferred_readbacks) {
        // Upload workers must finish reading RAM before these pages become inaccessible.
        FlushRetiredBacking();
        scheduler.WaitHostCopies();
        std::scoped_lock readback_lock{readback_mutex};
"""
    new = """    if (deferred_readbacks) {
        FlushRetiredBacking();
        static const bool empty_queue_fast_path = [] {
            const char* value = std::getenv("UNCHARTED_DEFERRED_READBACK_EMPTY_QUEUE");
            return value && value[0] == '1';
        }();
        if (empty_queue_fast_path) {
            bool empty;
            {
                std::scoped_lock queue_lock{download_images_mutex};
                empty = download_images.empty();
            }
            if (empty) {
                // Existing readbacks still retire. No new pages need to be protected.
                if (has_pending_readbacks.load(std::memory_order_acquire)) {
                    std::scoped_lock readback_lock{readback_mutex};
                    RetireReadbacks();
                }
                return;
            }
        }
        // Upload workers must finish reading RAM before these pages become inaccessible.
        scheduler.WaitHostCopies();
        std::scoped_lock readback_lock{readback_mutex};
"""
    if text.count(old) != 1:
        raise SystemExit(f"Expected one deferred image readback anchor in {path}")
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def patch_u2_batch_small_readback(root: Path) -> None:
    """Submit the small buffer downloads for one EOP together, before the guest label."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if '"UNCHARTED_BATCH_SMALL_READBACK"' in text:
        return
    include = '#include "video_core/uncharted_sync_trace.h"\n'
    text = _uc_once(text, include, include + '#include "video_core/uncharted_coalesce.h"\n',
                    "small readback batch include")
    old = """    for (const auto& [address, size] : ranges) {
        if (buffer_cache.NeedsGuestReadback(address, size)) {
            UnchartedSync::Scope sync_scope{false, "small_written:ReadMemory"};
            buffer_cache.ReadMemory(address, size, false, true);
        }
    }
}

void Rasterizer::ProcessDownloadImages() {
"""
    new = """    static const bool batch_enabled = [] {
        const char* value = std::getenv("UNCHARTED_BATCH_SMALL_READBACK");
        return value && value[0] == '1';
    }();
    // Reuse an outer EOP batch if one is active. Otherwise combine this event's buffer
    // transfers and land the bytes before returning to the code that publishes its label.
    const bool batch = batch_enabled && ranges.size() > 1 && !UnchartedCoalesce::Active();
    if (batch) {
        UnchartedCoalesce::Begin(true);
    }
    for (const auto& [address, size] : ranges) {
        if (buffer_cache.NeedsGuestReadback(address, size)) {
            UnchartedSync::Scope sync_scope{false, "small_written:ReadMemory"};
            buffer_cache.ReadMemory(address, size, false, true);
        }
    }
    if (batch) {
        UnchartedCoalesce::End([this] { scheduler.Finish(); }, true);
    }
}

void Rasterizer::ProcessDownloadImages() {
"""
    text = _uc_once(text, old, new, "small readback batch")
    path.write_text(text, encoding="utf-8")


def patch_u2_batch_scalar_copy_readbacks(root: Path) -> None:
    """Resolve GPU-dirty scalar copy inputs and destinations in the same submission."""
    base = root / "shadps4/video_core"
    shader = base / "renderer_vulkan/vk_shader_hle.cpp"
    header = base / "buffer_cache/buffer_cache.h"
    shader_text = shader.read_text(encoding="utf-8")
    header_text = header.read_text(encoding="utf-8")
    if '"UNCHARTED_BATCH_SCALAR_COPY_READBACKS"' not in shader_text:
        include = '#include "video_core/uncharted_sync_trace.h"\n'
        shader_text = _uc_once(shader_text, include,
                               include + '#include "video_core/uncharted_coalesce.h"\n',
                               "scalar copy readback batch include")
        old = """    if (src_gpu) {
        // The GPU may hold the newest bytes of the source: they go into guest memory first.
"""
        new = """    static const bool batch_readbacks = [] {
        const char* value = std::getenv("UNCHARTED_BATCH_SCALAR_COPY_READBACKS");
        return value && value[0] == '1';
    }();
    // Preserve the destination's GPU-written bytes before the guest copy. This also avoids
    // downloading its previous contents over the new bytes during InvalidateMemory.
    if (batch_readbacks && !UnchartedCoalesce::Active() &&
        buffer_cache.IsRegionGpuModified(dst.base_address, size)) {
        UnchartedSync::Scope sync_scope{false, "scalar_copy_hle:BatchReadbacks"};
        UnchartedCoalesce::Begin(true);
        if (src_gpu) {
            buffer_cache.ReadMemory(src.base_address, size, false, true);
        }
        buffer_cache.ReadMemory(dst.base_address, size, false, true);
        UnchartedCoalesce::End([&rasterizer] { rasterizer.Finish(); }, true);
        // Failed writebacks can leave either range GPU-owned. Let the regular dispatch
        // handle the copy in that case so the CPU never uses stale source bytes.
        if (buffer_cache.IsRangeGpuWritten(src.base_address, size) ||
            buffer_cache.IsRangeGpuWritten(dst.base_address, size)) {
            return false;
        }
    } else if (src_gpu) {
        // The GPU may hold the newest bytes of the source: they go into guest memory first.
"""
        shader_text = _uc_once(shader_text, old, new, "scalar copy readback batch")
    if "bool IsRangeGpuWritten(" not in header_text:
        anchor = "    [[nodiscard]] bool NeedsGuestReadback(VAddr addr, size_t size);\n"
        header_text = _uc_once(
            header_text, anchor, anchor + """    [[nodiscard]] bool IsRangeGpuWritten(VAddr addr, size_t size) const {
        return gpu_modified_ranges.Intersects(addr, size);
    }
""", "exact scalar copy writeback check")
    for path, updated in ((shader, shader_text), (header, header_text)):
        if path.read_text(encoding="utf-8") != updated:
            path.write_text(updated, encoding="utf-8")


def patch_host_copy_checkpoint(root: Path) -> None:
    """Wait for the host copies already issued, without draining a changing global queue."""
    copy = root / "shim/gow3_copy.cpp"
    header = root / "shim/gow3_copy.h"
    scheduler = root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp"
    scheduler_header = scheduler.with_suffix(".h")
    edits = {
        copy: [
            ("void WaitIssued(", "    void Run(std::size_t count,", """    template <typename FinishLocal>
    void WaitIssued(FinishLocal&& finish_local) {
        std::unique_lock lk{mutex};
        if (pending == 0 && epochs.size() == 1 && !draining) {
            lk.unlock();
            finish_local();
            return;
        }
        const auto complete = std::make_shared<bool>(false);
        epochs.back().callbacks.emplace_back([this, complete] {
            std::scoped_lock lk{mutex};
            *complete = true;
            checkpoint_cv.notify_all();
        });
        epochs.emplace_back();
        // Run the caller's small batch inline, as WaitAsync does, without waking a worker for it.
        lk.unlock();
        finish_local();
        lk.lock();
        // Park here so the waiting thread cannot enter a later callback while helping.
        checkpoint_cv.wait(lk, [&] { return *complete; });
    }

    void Run(std::size_t count,"""),
            ("std::condition_variable checkpoint_cv;", "    std::condition_variable cv;\n",
             "    std::condition_variable cv;\n    std::condition_variable checkpoint_cv;\n"),
            ("void WaitAsyncThroughIssued() {", """void WaitAsync() {
    // The caller's own batch runs here: handing it over only to wait for it costs a wakeup.
    if (!batch.items.empty()) {
        for (const auto& item : batch.items) {
            item.run(item);
        }
        batch.items.clear();
        batch.bytes = 0;
    }
    GetPool().WaitAll();
}
""", """static void FinishLocalBatch() {
    for (const auto& item : batch.items) {
        item.run(item);
    }
    batch.items.clear();
    batch.bytes = 0;
}

void WaitAsyncThroughIssued() {
    GetPool().WaitIssued(FinishLocalBatch);
}

void WaitAsync() {
    FinishLocalBatch();
    GetPool().WaitAll();
}
"""),
        ],
        header: [("void WaitAsyncThroughIssued();", "void WaitAsync();\n",
                  "void WaitAsync();\n\n"
                  "/// Finishes the local batch and waits for previously issued host copies.\n"
                  "void WaitAsyncThroughIssued();\n")],
        scheduler_header: [("void WaitHostCopies(bool submitting);",
                            "    void SubmitExecution(SubmitInfo& info);\n",
                            "    void SubmitExecution(SubmitInfo& info);\n"
                            "    void WaitHostCopies(bool submitting);\n")],
        scheduler: [
            ("void Scheduler::WaitHostCopies(bool submitting)", "void Scheduler::WaitHostCopies() {\n",
             """void Scheduler::WaitHostCopies() {
    WaitHostCopies(false);
}

void Scheduler::WaitHostCopies(bool submitting) {
"""),
            ("WaitHostCopies(true);", """    uncharted_trace_stage("before-wait-host-copies");
    WaitHostCopies();
""", """    uncharted_trace_stage("before-wait-host-copies");
    WaitHostCopies(true);
"""),
            ('"UNCHARTED_HOST_COPY_CHECKPOINT"',
                     """    Gow3Stats::WaitTimer timer{Gow3Stats::copy_threads_wait_ns};
    Gow3Copy::WaitAsync();
""",
                     """    Gow3Stats::WaitTimer timer{Gow3Stats::copy_threads_wait_ns};
    static const bool checkpoint = [] {
        const char* value = std::getenv("UNCHARTED_HOST_COPY_CHECKPOINT");
        return value && value[0] == '1';
    }();
    // A submit has already synchronized command recording, so its uploads are all queued.
    // Callers that need to quiesce the pool, such as page protection, keep the full drain.
    if (submitting && checkpoint) {
        Gow3Copy::WaitAsyncThroughIssued();
    } else {
        Gow3Copy::WaitAsync();
    }
"""),
            ('"UNCHARTED_HOST_COPY_KICK_COUNT"',
             """    if (!force && full_chunks.empty() && record_chunk->Size() < 32 * 1024) {
        return;
    }
""",
             """    if (!force && full_chunks.empty() && record_chunk->Size() < 32 * 1024) {
        // Copy commands are small, even when they reference substantial guest uploads.
        // Let an idle recorder start these batches before a fence forces the chunk out.
        static const u64 copy_kick_count = [] {
            const char* value = std::getenv("UNCHARTED_HOST_COPY_KICK_COUNT");
            if (!value || value[0] < '1' || value[0] > '9') {
                return u64{0};
            }
            char* end = nullptr;
            const auto count = std::strtoull(value, &end, 10);
            return end && *end == '\\0' && count <= 1024 ? static_cast<u64>(count) : u64{0};
        }();
        if (!copy_kick_count || queued_chunks.load(std::memory_order_acquire) != 0) {
            return;
        }
        const u64 done = host_copies_done.load(std::memory_order_acquire);
        if (host_copies_issued < done || host_copies_issued - done < copy_kick_count) {
            return;
        }
    }
""")],
    }
    updates = {}
    for path, replacements in edits.items():
        original = updated = path.read_text(encoding="utf-8")
        for marker, anchor, replacement in replacements:
            if marker not in updated:
                updated = _uc_once(updated, anchor, replacement, f"host-copy checkpoint in {path.name}")
        if updated != original:
            updates[path] = updated
    for path, updated in updates.items():
        path.write_text(updated, encoding="utf-8")


def patch_host_copy_completion_wait(root: Path) -> None:
    """Let the submitting thread park briefly without competing with the upload recorder."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_scheduler.h"
    scheduler = renderer / "vk_scheduler.cpp"
    header_text = header.read_text(encoding="utf-8")
    scheduler_text = scheduler.read_text(encoding="utf-8")
    marker = "static bool ParkOnHostCopyCompletion()"
    if marker not in header_text:
        anchor = """    /// Runs `copy` on the recording thread in order with the commands (the thread spins for
    /// work anyway, so small copies cost no wakeup); WaitHostCopies() covers it.
    template <typename Func>
    void RecordHostCopy(Func&& copy) {
"""
        header_text = _uc_once(header_text, anchor, """    static bool ParkOnHostCopyCompletion() {
        static const bool enabled = [] {
            const char* value = std::getenv("UNCHARTED_HOST_COPY_PARK");
            return value && value[0] == '1';
        }();
        return enabled;
    }

""" + anchor, "host copy completion switch")
        old = "            host_copies_done.store(seq, std::memory_order_release);\n"
        header_text = _uc_once(header_text, old, old + """            if (ParkOnHostCopyCompletion()) {
                host_copies_done.notify_all();
            }
""", "host copy completion notification")
    if "host_copies_done.wait(done," not in scheduler_text:
        old = """        while (host_copies_done.load(std::memory_order_acquire) < host_copies_issued) {
            std::this_thread::yield();
        }
"""
        new = """        if (ParkOnHostCopyCompletion()) {
            const u64 target = host_copies_issued;
            u64 done = host_copies_done.load(std::memory_order_acquire);
            while (done < target) {
                host_copies_done.wait(done, std::memory_order_acquire);
                done = host_copies_done.load(std::memory_order_acquire);
            }
        } else {
            while (host_copies_done.load(std::memory_order_acquire) < host_copies_issued) {
                std::this_thread::yield();
            }
        }
"""
        scheduler_text = _uc_once(scheduler_text, old, new, "host copy completion wait")
    for path, updated in ((header, header_text), (scheduler, scheduler_text)):
        if path.read_text(encoding="utf-8") != updated:
            path.write_text(updated, encoding="utf-8")


def patch_uncharted_compute_math(root: Path) -> None:
    """Allow a cache-isolated compute contraction test and report the active math policy."""
    base = root / "shadps4"
    backend = base / "shader_recompiler/backend/spirv/emit_spirv_floating_point.cpp"
    renderer = base / "video_core/renderer_vulkan"
    policy = 'const char* relax_compute = std::getenv("UNCHARTED_FAST_COMPUTE_MATH");\n'
    edits = {
        backend: [
            ('"UNCHARTED_FAST_COMPUTE_MATH"', """    if (!PreciseShaderMath() && ctx.sw_stage == SwStage::Fragment) {
""", """    static const bool fast_compute_math = [] {
        """ + policy + """        return relax_compute && relax_compute[0] == '1';
    }();
    if (!PreciseShaderMath() &&
        (ctx.sw_stage == SwStage::Fragment ||
         (fast_compute_math && ctx.sw_stage == SwStage::Compute))) {
""")],
        renderer / "vk_pipeline_serialization.cpp": [
            ('"UNCHARTED_FAST_COMPUTE_MATH"', """    const u32 base = use_precise_math ? (use_exact_degamma ? 14u : 13u)
                                      : (use_exact_degamma ? 12u : 11u);
""", """    """ + policy + """    const bool use_fast_compute_math = relax_compute && relax_compute[0] == '1';
    const u32 base = use_precise_math ? (use_exact_degamma ? 14u : 13u)
                   : use_fast_compute_math ? (use_exact_degamma ? 16u : 15u)
                                           : (use_exact_degamma ? 12u : 11u);
""")],
        renderer / "vk_pipeline_cache.cpp": [
            ('"GPU shader math:', "    profile = Shader::Profile{\n", """    if (instance.GetDriverID() == vk::DriverId::eMesaKosmickrisp) {
        """ + policy + """        std::printf("GPU shader math: KosmicKrisp preserve modes %s, compute contraction %s\\n",
                    fast_shader_math ? "off" : "on",
                    fast_shader_math && relax_compute && relax_compute[0] == '1' ? "allowed"
                                                                                : "protected");
    }
    profile = Shader::Profile{
""")],
    }
    updates = {}
    for path, replacements in edits.items():
        original = updated = path.read_text(encoding="utf-8")
        for marker, anchor, replacement in replacements:
            if marker not in updated:
                updated = _uc_once(updated, anchor, replacement, f"shader math in {path.name}")
        if original != updated:
            updates[path] = updated
    for path, updated in updates.items():
        path.write_text(updated, encoding="utf-8")


def patch_videoout_flip_mode_logging(root: Path) -> None:
    """Report the game's recurring mode 2 once per process."""
    path = root / "shadps4/core/libraries/videoout/video_out.cpp"
    text = path.read_text(encoding="utf-8")
    if "mode_two_reported" in text:
        return
    if "#include <atomic>" not in text:
        old = '#include "common/assert.h"\n'
        text = _uc_once(text, old, "#include <atomic>\n\n" + old, "videoout atomic include")
    old = """    if (flipMode != 1) {
        LOG_WARNING(Lib_VideoOut, "flipmode = {}", flipMode);
    }
"""
    new = """    static std::atomic_flag mode_two_reported{};
    if (flipMode == 2) {
        // The driver submits this mode through its ordinary path every frame.
        if (!mode_two_reported.test(std::memory_order_relaxed) &&
            !mode_two_reported.test_and_set(std::memory_order_relaxed)) {
            LOG_WARNING(Lib_VideoOut, "flipmode = 2 (reported once)");
        }
    } else if (flipMode != 1) {
        LOG_WARNING(Lib_VideoOut, "flipmode = {}", flipMode);
    }
"""
    path.write_text(_uc_once(text, old, new, "videoout flip mode warning"), encoding="utf-8")


def patch_uncharted_render_visibility(root: Path) -> None:
    """Publish scalar-copy writes and synchronize both kinds of presentation shader reads."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    presenter = renderer / "vk_presenter.cpp"
    shader = renderer / "vk_shader_hle.cpp"
    present_text = presenter.read_text(encoding="utf-8")
    shader_text = shader.read_text(encoding="utf-8")
    prior_present, prior_shader = present_text, shader_text
    old = """        runtime.Transit(&image, vk::ImageLayout::eShaderReadOnlyOptimal,
                        vk::PipelineStageFlagBits2::eFragmentShader,
                        vk::AccessFlagBits2::eShaderRead);
        runtime.FlushBarriers();
    }
    expected_ratio ="""
    new = """        // FSR and RCAS can sample this image in compute before the fragment pass.
        runtime.Transit(&image, vk::ImageLayout::eShaderReadOnlyOptimal,
                        vk::PipelineStageFlagBits2::eFragmentShader |
                            vk::PipelineStageFlagBits2::eComputeShader,
                        vk::AccessFlagBits2::eShaderRead);
        runtime.FlushBarriers();
    }
    expected_ratio ="""
    if new not in present_text:
        present_text = _uc_once(present_text, old, new, "present image read dependency")
    old = """    if (!memory->TryWriteBacking(dst.base_address, staging.data(), size)) {
        return false;
    }
    buffer_cache.InvalidateMemory(dst.base_address, size, true);
"""
    new = """    if (!memory->TryWriteBacking(dst.base_address, staging.data(), size)) {
        return false;
    }
    // The draw pipe may otherwise reuse a constant-ring snapshot from before this HLE write.
    Gow3Stats::guest_write_generation.fetch_add(1, std::memory_order_release);
    buffer_cache.InvalidateMemory(dst.base_address, size, true);
"""
    if new not in shader_text:
        if '#include "gow3_toggles.h"' not in shader_text:
            include = '#include "video_core/uncharted_sync_trace.h"\n'
            shader_text = _uc_once(shader_text, include, include + '#include "gow3_toggles.h"\n',
                                   "scalar copy stats include")
        shader_text = _uc_once(shader_text, old, new, "publish scalar copy write")
    if present_text != prior_present:
        presenter.write_text(present_text, encoding="utf-8")
    if shader_text != prior_shader:
        shader.write_text(shader_text, encoding="utf-8")


def patch_capture_targets_only(root: Path) -> None:
    """Reserve image dump slots for pass targets during pixel attribution."""
    path = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    text = path.read_text(encoding="utf-8")
    if '"GOW3_CAPTURE_TARGETS_ONLY"' in text:
        return
    old = '''    static const bool enabled = std::getenv("GOW3_CAPTURE_DUMP_IMAGES") != nullptr;
    if (!enabled || !FrameCapture::IsRecording()) {
'''
    new = '''    static const bool enabled = std::getenv("GOW3_CAPTURE_DUMP_IMAGES") != nullptr;
    static const bool targets_only = [] {
        const char* value = std::getenv("GOW3_CAPTURE_TARGETS_ONLY");
        return value && value[0] == '1';
    }();
    if (!enabled || (targets_only && pass < 0) || !FrameCapture::IsRecording()) {
'''
    path.write_text(_uc_once(text, old, new, "capture pass targets only"), encoding="utf-8")


def patch_u2_compute_packet_drain(root: Path) -> None:
    """Let compute-ring padding and queue-local state updates run ahead of recording."""
    path = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = path.read_text(encoding="utf-8")
    if '"UNCHARTED_COMPUTE_PACKET_DRAIN"' in text:
        return
    start = "Liverpool::Task Liverpool::ProcessCompute(std::span<const u32> acb, u32 vqid) {"
    if text.count(start) != 1:
        raise SystemExit(f"Expected one compute ring entry point in {path}")
    prefix, body = text.split(start, 1)
    loop = """    while (!acb.empty()) {
        ProcessCommands();
        if (rasterizer) {
            rasterizer->DrainDrawPipe(Vulkan::DrawPipe::ReasonCompute); // gow3: compute work uses the caches
        }
"""
    body = _uc_once(body, loop, """    static const bool skip_local_drain = [] {
        const char* value = std::getenv("UNCHARTED_COMPUTE_PACKET_DRAIN");
        return value && value[0] == '1';
    }();
    while (!acb.empty()) {
        ProcessCommands();
        if (rasterizer && !skip_local_drain) {
            rasterizer->DrainDrawPipe(Vulkan::DrawPipe::ReasonCompute);
        }
""", "compute ring drain position")
    opcode = "        const PM4ItOpcode opcode = header->type3.opcode;\n"
    body = _uc_once(body, opcode, opcode + """
        if (rasterizer && skip_local_drain) {
            // Submitted dispatches own snapshots of their ComputeProgram. Only this queue's
            // private registers and side-effect-free packets can advance while they record.
            bool local = opcode == PM4ItOpcode::Nop || opcode == PM4ItOpcode::AcquireMem ||
                         opcode == PM4ItOpcode::EventWrite;
            if (opcode == PM4ItOpcode::SetShReg && header->type3.NumWords() >= 2) {
                const auto* set_data = reinterpret_cast<const PM4CmdSetData*>(header);
                const u32 offset = set_data->reg_offset;
                const u32 words = header->type3.NumWords() - 1;
                constexpr u32 first = 0x200;
                constexpr u32 end = first + sizeof(ComputeProgram) / sizeof(u32);
                local = offset >= first && offset < end && words <= end - offset;
            }
            if (!local) {
                rasterizer->DrainDrawPipe(Vulkan::DrawPipe::ReasonCompute);
            }
        }
""", "compute ring local packet check")
    path.write_text(prefix + start + body, encoding="utf-8")


def patch_u2_dense_migration_queue(root: Path) -> None:
    """Experiment with a queue dependency before copying dense GPU arenas."""
    path = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if '"UNCHARTED_DENSE_MIGRATION_QUEUE"' in text:
        return
    old = """        scheduler.Finish();
        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u first-finish=end tick=%llu\\n",
"""
    new = """        static const bool queue_migration = [] {
            const char* value = std::getenv("UNCHARTED_DENSE_MIGRATION_QUEUE");
            return value && value[0] == '1';
        }();
        if (queue_migration) {
            // BDA shader accesses need a global dependency because they may bypass buffer
            // tracking. The copy and page-table update run on the same graphics queue.
            scheduler.EndRendering();
            runtime.FlushBarriers();
            scheduler.Record([](vk::CommandBuffer cmdbuf) {
                const vk::MemoryBarrier2 barrier{
                    .srcStageMask = vk::PipelineStageFlagBits2::eAllCommands,
                    .srcAccessMask = vk::AccessFlagBits2::eMemoryWrite,
                    .dstStageMask = vk::PipelineStageFlagBits2::eAllTransfer,
                    .dstAccessMask = vk::AccessFlagBits2::eTransferRead |
                                     vk::AccessFlagBits2::eTransferWrite,
                };
                const vk::DependencyInfo dependency{
                    .memoryBarrierCount = 1,
                    .pMemoryBarriers = &barrier,
                };
                cmdbuf.pipelineBarrier2(dependency);
            });
        } else {
            scheduler.Finish();
        }
        if (uncharted_trace_this_migration) {
            std::fprintf(stderr,
                         "[uncharted-dense-arena] migration=%u first-stage=%s tick=%llu\\n",
                         uncharted_dense_trace_index + 1,
                         queue_migration ? "barrier-recorded" : "waited",
                         static_cast<unsigned long long>(scheduler.CurrentTick()));
            std::fflush(stderr);
        }
"""
    old += """                         uncharted_dense_trace_index + 1,
                         static_cast<unsigned long long>(scheduler.CurrentTick()));
            std::fflush(stderr);
        }
"""
    path.write_text(_uc_once(text, old, new, "dense migration queue dependency"), encoding="utf-8")


def patch_u2_small_readback_event_profile(root: Path) -> None:
    """Separate guest-visible completion events from marker-only readbacks in sync profiles."""
    path = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = path.read_text(encoding="utf-8")
    if '"small_eop:GuestVisible"' in text:
        return
    old = """    rasterizer.ReadBackSmallWrittenBuffers();
    UnchartedCoalesce::End([&rasterizer] { rasterizer.Finish(); });
"""
    new = """    {
        const bool visible = eop.data_sel.Value() != DataSelect::None ||
                             eop.int_sel.Value() != InterruptSelect::None;
        UnchartedSync::Scope sync_scope{false, visible ? "small_eop:GuestVisible" :
                                                         "small_eop:MarkerOnly"};
        rasterizer.ReadBackSmallWrittenBuffers();
    }
    UnchartedCoalesce::End([&rasterizer] { rasterizer.Finish(); });
"""
    path.write_text(_uc_once(text, old, new, "small readback event profile"), encoding="utf-8")


def patch_u2_mapped_buffer_readback(root: Path) -> None:
    """Read mapped UMA arenas directly after the existing blocking completion."""
    path = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    text = path.read_text(encoding="utf-8")
    if '"UNCHARTED_MAPPED_BUFFER_READBACK"' in text:
        return
    old = """    const auto download = staging_pool.Request(total_size_bytes, VideoCore::MemoryType::HostCached);
    for (auto& copy : copies) {
        copy.dstOffset += download.offset;
    }
    runtime.CopyBuffer(arena, download.buffer, copies);
    const bool coalesced = UnchartedCoalesce::Active();
    const auto write_back = [this, arena_base, device_addr, size, download, copies, coalesced] {
    download.buffer->Invalidate(download.offset, download.size);
    bool written_back = true;
    for (const auto& copy : copies) {
        const VAddr dst_addr = arena_base + copy.srcOffset;
        if (!memory->TryWriteBacking(dst_addr, download.mapped + (copy.dstOffset - download.offset),
                                     copy.size)) {
"""
    new = """    const bool coalesced = UnchartedCoalesce::Active();
    static const bool mapped_readback = [] {
        const char* value = std::getenv("UNCHARTED_MAPPED_BUFFER_READBACK");
        return value && value[0] == '1';
    }();
    // A direct read keeps the same synchronous writeback and tracker semantics. Deferred
    // batches still need staging to preserve the bytes across subsequent commands.
    const bool direct = mapped_readback && !coalesced && !arena->mapped_data.empty() &&
                        std::ranges::all_of(copies, [arena](const vk::BufferCopy& copy) {
                            return copy.srcOffset <= arena->mapped_data.size() &&
                                   copy.size <= arena->mapped_data.size() - copy.srcOffset;
                        });
    Vulkan::StagingBufferRef download{};
    if (direct) {
        scheduler.EndRendering();
        runtime.FlushBarriers();
        scheduler.Record([](vk::CommandBuffer cmdbuf) {
            const vk::MemoryBarrier2 barrier{
                .srcStageMask = vk::PipelineStageFlagBits2::eAllCommands,
                .srcAccessMask = vk::AccessFlagBits2::eMemoryWrite,
                .dstStageMask = vk::PipelineStageFlagBits2::eHost,
                .dstAccessMask = vk::AccessFlagBits2::eHostRead,
            };
            const vk::DependencyInfo info{.memoryBarrierCount = 1, .pMemoryBarriers = &barrier};
            cmdbuf.pipelineBarrier2(info);
        });
    } else {
        download = staging_pool.Request(total_size_bytes, VideoCore::MemoryType::HostCached);
        for (auto& copy : copies) {
            copy.dstOffset += download.offset;
        }
        runtime.CopyBuffer(arena, download.buffer, copies);
    }
    const auto write_back = [this, arena, arena_base, device_addr, size, download, copies,
                             coalesced, direct] {
    if (!direct) {
        download.buffer->Invalidate(download.offset, download.size);
    }
    bool written_back = true;
    for (const auto& copy : copies) {
        const VAddr dst_addr = arena_base + copy.srcOffset;
        const u8* source;
        if (direct) {
            // Invalidate only synchronizes mapped memory. It does not mutate Buffer state.
            const_cast<Buffer*>(arena)->Invalidate(copy.srcOffset, copy.size);
            source = arena->mapped_data.data() + copy.srcOffset;
        } else {
            source = download.mapped + (copy.dstOffset - download.offset);
        }
        if (!memory->TryWriteBacking(dst_addr, source, copy.size)) {
"""
    text = _uc_once(text, old, new, "mapped GPU buffer readback")
    old = """    scheduler.Finish();
    write_back();
}

namespace {
// gow3: GOW3_BUFFER_STATS=1"""
    new = """    if (direct) {
        UnchartedSync::Scope scope{false, "buffer:MappedDownload"};
        scheduler.Finish();
        write_back();
        return;
    }
    scheduler.Finish();
    write_back();
}

namespace {
// gow3: GOW3_BUFFER_STATS=1"""
    path.write_text(_uc_once(text, old, new, "mapped GPU buffer timing"), encoding="utf-8")


# UNCHARTED_ASYNC_SMALL_READBACK (opt-in, default off): asynchronous, gated landing of the small
# GPU-written readbacks. See patch_async_small_readback.
UA_H_READ_OLD = "    void ReadMemory(VAddr device_addr, u64 size, bool is_write = false, bool assume_locks = false);\n"
UA_H_READ_NEW = UA_H_READ_OLD + r'''
    /// UNCHARTED_ASYNC_SMALL_READBACK (default off): copies the GPU-dirty bytes of a small range into
    /// a retained staging slice without waiting for the GPU. The landing worker writes them to guest
    /// memory once the copy's tick completes. False: the caller takes the synchronous ReadMemory path.
    bool DeferGuestCopy(VAddr device_addr, u64 size);
    /// True while landings or gated end-of-pipe labels are queued on the landing worker.
    [[nodiscard]] bool LandingsBusy() const;
    /// Waits for every queued landing and gated label, then reaps the landings on this thread.
    void DrainLandings();
    /// Gated end-of-pipe labels: reserve before the host copies that precede them finish, then push.
    void ReserveGatedLabel();
    void PushGatedLabel(std::function<void()> label);
'''
UA_H_PRIV_OLD = "    void DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size);\n"
UA_H_PRIV_NEW = UA_H_PRIV_OLD + r'''    struct UnchartedLanding;
    void ReapLandings();
    std::shared_ptr<UnchartedLanding> uncharted_landing;
'''
UA_H_INC_OLD = "#include <deque>\n"
UA_H_INC_NEW = UA_H_INC_OLD + "#include <functional>\n#include <memory>\n"

UA_CPP_DTOR_OLD = "BufferCache::~BufferCache() = default;\n"
UA_CPP_DTOR_NEW = "BufferCache::~BufferCache() {\n    DrainLandings(); // UNCHARTED_ASYNC_SMALL_READBACK: the worker stops before the members go\n}\n"

UA_CPP_DOWNLOAD_OLD = ("void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {\n"
                       "    UnchartedSync::Scope sync_scope{false, \"buffer:DownloadMemory\"};\n")
UA_CPP_DOWNLOAD_NEW = r'''// UNCHARTED_ASYNC_SMALL_READBACK (opt-in, default off): small GPU-written ranges are copied into a
// retained host-visible staging slice without waiting for the GPU (DeferGuestCopy). A landing worker
// waits for each copy's timeline tick and writes the bytes to guest memory in FIFO order. The
// end-of-pipe labels queued behind the landings (Rasterizer::QueueGatedLabel) are published by the
// same worker, so the guest never sees a label before its bytes. Every other path stays synchronous:
// DownloadMemory drains the queue first, so a stale landing cannot overwrite a newer write-back.
#include <condition_variable>
#include <mutex>
#include <thread>

struct BufferCache::UnchartedLanding {
    struct Landing {
        u64 tick{};
        VAddr device_addr{};
        u64 size{};
        VAddr arena_base{};
        Vulkan::StagingBufferRef ref{};
        boost::container::small_vector<vk::BufferCopy, 1> copies;
        std::atomic<u32> state{0}; // 0 in flight, 1 landed, 2 landed with a failed write-back
    };
    struct Work {
        std::shared_ptr<Landing> landing;
        std::function<void()> label;
    };

    UnchartedLanding(Vulkan::Scheduler& scheduler_, Core::MemoryManager* memory_)
        : scheduler{scheduler_}, memory{memory_}, worker{[this] { Run(); }} {}

    ~UnchartedLanding() {
        {
            std::scoped_lock lk{mutex};
            stop = true;
        }
        cv.notify_all();
        worker.join();
    }

    [[nodiscard]] bool Busy() const {
        std::scoped_lock lk{mutex};
        return pending != 0;
    }

    void Reserve() {
        std::scoped_lock lk{mutex};
        ++pending;
    }

    void Push(Work item, bool reserved) {
        {
            std::scoped_lock lk{mutex};
            if (!reserved) {
                ++pending;
            }
            work.push_back(std::move(item));
        }
        cv.notify_one();
    }

    void WaitIdle() {
        std::unique_lock lk{mutex};
        done_cv.wait(lk, [this] { return pending == 0; });
    }

    void Land(Landing& landing) {
        {
            UnchartedSync::Scope sync_scope{true, "landing:wait"};
            scheduler.WaitLanding(landing.tick);
        }
        landing.ref.Invalidate();
        bool written = true;
        for (const auto& copy : landing.copies) {
            if (!memory->TryWriteBacking(landing.arena_base + copy.srcOffset,
                                         landing.ref.mapped + (copy.dstOffset - landing.ref.offset),
                                         copy.size)) {
                written = false;
            }
        }
        landing.state.store(written ? 1u : 2u, std::memory_order_release);
    }

    void Run() {
        for (;;) {
            Work item;
            {
                std::unique_lock lk{mutex};
                cv.wait(lk, [this] { return stop || !work.empty(); });
                if (work.empty()) {
                    return;
                }
                item = std::move(work.front());
                work.pop_front();
            }
            if (item.landing) {
                Land(*item.landing);
            } else if (item.label) {
                // The landed bytes precede the label in memory order (the guest acquires the label).
                std::atomic_thread_fence(std::memory_order_release);
                item.label();
            }
            {
                std::scoped_lock lk{mutex};
                --pending;
            }
            done_cv.notify_all();
        }
    }

    Vulkan::Scheduler& scheduler;
    Core::MemoryManager* memory;
    mutable std::mutex mutex;
    std::condition_variable cv;
    std::condition_variable done_cv;
    std::deque<Work> work;     // guarded by mutex
    u64 pending{0};            // queued landings, labels and reserved labels; guarded by mutex
    bool stop{false};          // guarded by mutex
    /// Draw-thread state only: landings awaiting reap, in submission order.
    std::deque<std::shared_ptr<Landing>> inflight;
    std::thread worker;
};

namespace {
bool UnchartedAsyncSmallReadback() {
    static const bool enabled = [] {
        const char* env = std::getenv("UNCHARTED_ASYNC_SMALL_READBACK");
        return env && env[0] == '1';
    }();
    return enabled;
}
} // namespace

bool BufferCache::DeferGuestCopy(VAddr device_addr, u64 size) {
    if (!UnchartedAsyncSmallReadback() || size == 0 || size > 64) {
        return false;
    }
    UnchartedSync::Scope sync_scope{false, "landing:defer"};
    if (!uncharted_landing) {
        uncharted_landing = std::make_shared<UnchartedLanding>(scheduler, memory);
    }
    ReapLandings();
    if (uncharted_landing->inflight.size() >= 32 || IsRegionCpuModified(device_addr, size)) {
        return false;
    }
    const u64 first_block = device_addr >> block_shift;
    const u64 last_block = (device_addr + size - 1) >> block_shift;
    const Buffer* arena = GetArena(first_block, last_block);
    const VAddr arena_base = arena->cpu_addr;
    if (device_addr < arena_base || device_addr + size > arena_base + arena->size_bytes) {
        return false;
    }
    boost::container::small_vector<vk::BufferCopy, 1> copies;
    u64 total_size_bytes = 0;
    memory_tracker->ForEachDownloadRange<false>(device_addr, size, [&](u64 address, u64 range_size) {
        const auto add_download = [&](VAddr start, VAddr end) {
            const u64 new_offset = start - arena_base;
            const u64 new_size = end - start;
            copies.push_back(vk::BufferCopy{
                .srcOffset = new_offset,
                .dstOffset = total_size_bytes,
                .size = new_size,
            });
            constexpr u64 align = 64ULL;
            constexpr u64 mask = ~(align - 1ULL);
            total_size_bytes += (new_size + align - 1) & mask;
        };
        gpu_modified_ranges.ForEachInRange(address, range_size, add_download);
        gpu_modified_ranges.Subtract(address, range_size);
    });
    if (total_size_bytes == 0) {
        return true;
    }
    auto landing = std::make_shared<UnchartedLanding::Landing>();
    // Deferred: the slice is not reused until FreeDeferred, which ReapLandings calls after the landing.
    landing->ref = staging_pool.Request(total_size_bytes, VideoCore::MemoryType::HostCached, 0, true);
    for (auto& copy : copies) {
        copy.dstOffset += landing->ref.offset;
    }
    runtime.CopyBuffer(arena, landing->ref.buffer, copies);
    landing->tick = scheduler.SubmitForLanding();
    landing->device_addr = device_addr;
    landing->size = size;
    landing->arena_base = arena_base;
    landing->copies.assign(copies.begin(), copies.end());
    uncharted_landing->inflight.push_back(landing);
    uncharted_landing->Push(UnchartedLanding::Work{landing, {}}, false);
    return true;
}

void BufferCache::ReapLandings() {
    if (!uncharted_landing) {
        return;
    }
    auto& flight = uncharted_landing->inflight;
    while (!flight.empty()) {
        const auto& landing = *flight.front();
        const u32 state = landing.state.load(std::memory_order_acquire);
        if (state == 0) {
            break;
        }
        if (state == 1) {
            memory_tracker->UnmarkRegionAsGpuModified(landing.device_addr, landing.size);
        } else {
            // A write-back failed: the range stays GPU-modified for the next download (item 15).
            for (const auto& copy : landing.copies) {
                gpu_modified_ranges.Add(landing.arena_base + copy.srcOffset, copy.size);
            }
        }
        staging_pool.FreeDeferred(landing.ref);
        flight.pop_front();
    }
}

bool BufferCache::LandingsBusy() const {
    return uncharted_landing && uncharted_landing->Busy();
}

void BufferCache::DrainLandings() {
    if (!uncharted_landing) {
        return;
    }
    {
        UnchartedSync::Scope sync_scope{true, "landing:drain"};
        uncharted_landing->WaitIdle();
    }
    ReapLandings();
}

void BufferCache::ReserveGatedLabel() {
    if (!uncharted_landing) {
        uncharted_landing = std::make_shared<UnchartedLanding>(scheduler, memory);
    }
    uncharted_landing->Reserve();
}

void BufferCache::PushGatedLabel(std::function<void()> label) {
    uncharted_landing->Push(UnchartedLanding::Work{nullptr, std::move(label)}, true);
}

void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {
    UnchartedSync::Scope sync_scope{false, "buffer:DownloadMemory"};
    if (LandingsBusy()) {
        DrainLandings();
    }
'''
UA_SCHED_OLD = "    void Finish(std::source_location caller = std::source_location::current());\n"
UA_SCHED_NEW = UA_SCHED_OLD + r'''    /// UNCHARTED_ASYNC_SMALL_READBACK: submits the recorded work without waiting; returns its tick.
    [[nodiscard]] u64 SubmitForLanding() {
        const u64 tick = CurrentTick();
        SubmitInfo info{};
        SubmitExecution(info);
        return tick;
    }
    /// UNCHARTED_ASYNC_SMALL_READBACK: waits for a submitted tick; callable from any thread.
    void WaitLanding(u64 tick) {
        work_semaphore.Wait(tick);
    }
'''
UA_RAST_H_OLD = "    void ReadBackSmallWrittenBuffers();\n"
UA_RAST_H_NEW = UA_RAST_H_OLD + r'''    /// UNCHARTED_ASYNC_SMALL_READBACK (default off): end-of-pipe labels queue behind pending landings.
    [[nodiscard]] bool LandingsBusy() const {
        return buffer_cache.LandingsBusy();
    }
    void QueueGatedLabel(std::function<void()> label) {
        buffer_cache.ReserveGatedLabel();
        SignalAfterHostCopies([this, label = std::move(label)]() mutable {
            buffer_cache.PushGatedLabel(std::move(label));
        });
    }
'''
UA_RAST_CPP_OLD = ("        if (buffer_cache.IsRegionGpuModified(address, size)) {\n"
                   "            UnchartedSync::Scope sync_scope{false, \"small_written:ReadMemory\"};\n")
UA_RAST_CPP_NEW = ("        if (buffer_cache.IsRegionGpuModified(address, size)) {\n"
                   "            if (buffer_cache.DeferGuestCopy(address, size)) {\n"
                   "                continue;\n"
                   "            }\n"
                   "            UnchartedSync::Scope sync_scope{false, \"small_written:ReadMemory\"};\n")
UA_LIVERPOOL_OLD = "    UnchartedCoalesce::End([&rasterizer] { rasterizer.Finish(); });\n"
UA_LIVERPOOL_NEW = UA_LIVERPOOL_OLD + r'''    // UNCHARTED_ASYNC_SMALL_READBACK: while landings are queued the label waits for them, in order.
    if (rasterizer.LandingsBusy()) {
        rasterizer.QueueGatedLabel([eop] { SignalEop(eop); });
        return;
    }
'''


def patch_async_small_readback(root: Path) -> None:
    """UNCHARTED_ASYNC_SMALL_READBACK (default off): small GPU-written readbacks land asynchronously,
    and the end-of-pipe label waits for the landings (see DeferGuestCopy in buffer_cache.cpp)."""
    buffer_h = root / "shadps4/video_core/buffer_cache/buffer_cache.h"
    buffer_cpp = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    sched_h = root / "shadps4/video_core/renderer_vulkan/vk_scheduler.h"
    rast_h = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.h"
    rast_cpp = root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    liverpool = root / "shadps4/video_core/amdgpu/liverpool.cpp"
    text = buffer_h.read_text(encoding="utf-8")
    if "DeferGuestCopy" not in text:
        text = _uc_once(text, UA_H_INC_OLD, UA_H_INC_NEW, "buffer_cache.h includes")
        text = _uc_once(text, UA_H_READ_OLD, UA_H_READ_NEW, "buffer_cache.h public API")
        text = _uc_once(text, UA_H_PRIV_OLD, UA_H_PRIV_NEW, "buffer_cache.h landing state")
        buffer_h.write_text(text, encoding="utf-8")
    text = buffer_cpp.read_text(encoding="utf-8")
    if "DrainLandings();" not in text:
        text = _uc_once(text, UA_CPP_DTOR_OLD, UA_CPP_DTOR_NEW, "buffer_cache.cpp destructor")
        text = _uc_once(text, UA_CPP_DOWNLOAD_OLD, UA_CPP_DOWNLOAD_NEW, "buffer_cache.cpp landing block")
        buffer_cpp.write_text(text, encoding="utf-8")
    text = sched_h.read_text(encoding="utf-8")
    if "SubmitForLanding" not in text:
        text = _uc_once(text, UA_SCHED_OLD, UA_SCHED_NEW, "vk_scheduler.h landing submit")
        sched_h.write_text(text, encoding="utf-8")
    text = rast_h.read_text(encoding="utf-8")
    if "QueueGatedLabel" not in text:
        text = _uc_once(text, UA_RAST_H_OLD, UA_RAST_H_NEW, "vk_rasterizer.h gated labels")
        rast_h.write_text(text, encoding="utf-8")
    text = rast_cpp.read_text(encoding="utf-8")
    if "DeferGuestCopy" not in text:
        text = _uc_once(text, UA_RAST_CPP_OLD, UA_RAST_CPP_NEW, "vk_rasterizer.cpp small readback")
        rast_cpp.write_text(text, encoding="utf-8")
    text = liverpool.read_text(encoding="utf-8")
    if "rasterizer.QueueGatedLabel" not in text:
        text = _uc_once(text, UA_LIVERPOOL_OLD, UA_LIVERPOOL_NEW, "liverpool.cpp EOP gate")
        liverpool.write_text(text, encoding="utf-8")
    print("async small readback applied")



def patch_uma_alias(root: Path) -> None:
    """GOW3_UMA_ALIAS=1 (default off): dense buffer arenas import their guest range as memory.

    Each arena's VkDeviceMemory is VK_EXT_external_memory_host over base + guest, where base is
    published by the runtime through the optional export gow3gpu_set_guest_host_base. Aliased
    arenas skip upload copies and the migration copy between two aliased handles; downloads,
    tracking and the BDA table are unchanged. Idempotent: each file is skipped once its marker
    is present; exact anchors are required.
    """
    edits = {
        "shadps4/video_core/buffer_cache/buffer.h": ("bool CreateImported(", [
            (
                """    void Create(vk::BufferCreateInfo& buffer_ci, MemoryType mem_type,
                VmaAllocationInfo* out_alloc_info);

    void Destroy();

    vk::Device device;
    vk::Buffer buffer{};
    vk::DeviceAddress bda_addr{};
    VmaAllocator allocator;
    VmaAllocation allocation{};
};
""",
                """    void Create(vk::BufferCreateInfo& buffer_ci, MemoryType mem_type,
                VmaAllocationInfo* out_alloc_info, void* import_host_pointer = nullptr);

    /// gow3 UMA alias: binds a VkBuffer to memory imported from host_pointer. Returns false
    /// (with nothing left behind) when the import cannot be used.
    bool CreateImported(vk::BufferCreateInfo& buffer_ci, void* host_pointer, bool with_bda);

    void Destroy();

    vk::Device device;
    vk::Buffer buffer{};
    vk::DeviceAddress bda_addr{};
    VmaAllocator allocator;
    VmaAllocation allocation{};
    VkDeviceMemory imported_memory{};
};
""",
            ),
            (
                """          allocation{std::exchange(other.allocation, VK_NULL_HANDLE)} {}""",
                """          allocation{std::exchange(other.allocation, VK_NULL_HANDLE)},
          imported_memory{std::exchange(other.imported_memory, VK_NULL_HANDLE)} {}""",
            ),
            (
                """            allocation = std::exchange(other.allocation, VK_NULL_HANDLE);
""",
                """            allocation = std::exchange(other.allocation, VK_NULL_HANDLE);
            imported_memory = std::exchange(other.imported_memory, VK_NULL_HANDLE);
""",
            ),
            (
                """    explicit Buffer(const Vulkan::Instance& instance, VAddr cpu_addr_, u64 size_bytes_,
                    MemoryType mem_type, std::string_view debug_name = "");
""",
                """    explicit Buffer(const Vulkan::Instance& instance, VAddr cpu_addr_, u64 size_bytes_,
                    MemoryType mem_type, std::string_view debug_name = "",
                    void* import_host_pointer = nullptr);
""",
            ),
            (
                """    [[nodiscard]] bool IsInBounds(VAddr addr, u64 size) const noexcept {""",
                """    /// gow3 UMA alias: the buffer's memory is imported guest memory.
    [[nodiscard]] bool IsUmaAliased() const noexcept {
        return uma_aliased;
    }

    [[nodiscard]] bool IsInBounds(VAddr addr, u64 size) const noexcept {""",
            ),
            (
                """    bool is_coherent{};
    MemoryType mem_type{MemoryType::DeviceLocal};""",
                """    bool is_coherent{};
    bool uma_aliased{};
    MemoryType mem_type{MemoryType::DeviceLocal};""",
            ),
        ]),
        "shadps4/video_core/buffer_cache/buffer.cpp": ("UniqueBuffer::CreateImported", [
            (
                """void UniqueBuffer::Destroy() {
    if (allocation) {
        vmaDestroyBuffer(allocator, buffer, allocation);
    } else if (buffer) {
        device.destroyBuffer(buffer);
    }
""",
                """void UniqueBuffer::Destroy() {
    if (allocation) {
        vmaDestroyBuffer(allocator, buffer, allocation);
    } else if (buffer) {
        device.destroyBuffer(buffer);
    }
    if (imported_memory != VK_NULL_HANDLE) {
        // The imported memory is guest RAM: only the Vulkan handle is released.
        device.freeMemory(vk::DeviceMemory{imported_memory});
        imported_memory = VK_NULL_HANDLE;
    }
""",
            ),
            (
                """void UniqueBuffer::Create(vk::BufferCreateInfo& buffer_ci, MemoryType mem_type,
                          VmaAllocationInfo* out_alloc_info) {
    const bool with_bda = bool(buffer_ci.usage & vk::BufferUsageFlagBits::eShaderDeviceAddress);
    if (mem_type != MemoryType::Sparse) {""",
                """bool UniqueBuffer::CreateImported(vk::BufferCreateInfo& buffer_ci, void* host_pointer,
                                  bool with_bda) {
    // gow3 UMA alias: the device memory imports host memory (guest RAM) for this range.
    constexpr u64 ImportAlignment = 16ULL * 1024;
    if (reinterpret_cast<uintptr_t>(host_pointer) % ImportAlignment != 0) {
        return false;
    }
    const VkDevice raw_device = static_cast<VkDevice>(device);
    const auto& dispatch = VULKAN_HPP_DEFAULT_DISPATCHER;
    const VkBufferCreateInfo create_info = static_cast<VkBufferCreateInfo>(buffer_ci);
    VkBuffer raw_buffer{};
    if (dispatch.vkCreateBuffer(raw_device, &create_info, nullptr, &raw_buffer) != VK_SUCCESS) {
        return false;
    }
    VkMemoryRequirements requirements{};
    dispatch.vkGetBufferMemoryRequirements(raw_device, raw_buffer, &requirements);
    VkMemoryHostPointerPropertiesEXT host_properties{
        .sType = VK_STRUCTURE_TYPE_MEMORY_HOST_POINTER_PROPERTIES_EXT,
    };
    const bool host_ok =
        dispatch.vkGetMemoryHostPointerPropertiesEXT(
            raw_device, VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT, host_pointer,
            &host_properties) == VK_SUCCESS;
    const VkPhysicalDeviceMemoryProperties* memory_properties = nullptr;
    vmaGetMemoryProperties(allocator, &memory_properties);
    // Prefer a DEVICE_LOCAL type the pointer may be imported into; the buffer must accept it.
    const u32 candidates = requirements.memoryTypeBits & host_properties.memoryTypeBits;
    u32 type_index = VK_MAX_MEMORY_TYPES;
    for (u32 i = 0; host_ok && i < memory_properties->memoryTypeCount; ++i) {
        if (!(candidates & (1u << i))) {
            continue;
        }
        if (memory_properties->memoryTypes[i].propertyFlags & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT) {
            type_index = i;
            break;
        }
        if (type_index == VK_MAX_MEMORY_TYPES) {
            type_index = i;
        }
    }
    const u64 aligned_size = (buffer_ci.size + ImportAlignment - 1) & ~(ImportAlignment - 1);
    if (!host_ok || type_index == VK_MAX_MEMORY_TYPES || requirements.size == 0 ||
        requirements.size > aligned_size) {
        dispatch.vkDestroyBuffer(raw_device, raw_buffer, nullptr);
        return false;
    }
    VkMemoryAllocateFlagsInfo flags_info{
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_FLAGS_INFO,
        .flags = VK_MEMORY_ALLOCATE_DEVICE_ADDRESS_BIT,
    };
    VkImportMemoryHostPointerInfoEXT import_info{
        .sType = VK_STRUCTURE_TYPE_IMPORT_MEMORY_HOST_POINTER_INFO_EXT,
        .pNext = with_bda ? &flags_info : nullptr,
        .handleType = VK_EXTERNAL_MEMORY_HANDLE_TYPE_HOST_ALLOCATION_BIT_EXT,
        .pHostPointer = host_pointer,
    };
    const VkMemoryAllocateInfo allocate_info{
        .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
        .pNext = &import_info,
        .allocationSize = requirements.size,
        .memoryTypeIndex = type_index,
    };
    VkDeviceMemory memory{};
    if (dispatch.vkAllocateMemory(raw_device, &allocate_info, nullptr, &memory) != VK_SUCCESS) {
        dispatch.vkDestroyBuffer(raw_device, raw_buffer, nullptr);
        return false;
    }
    if (dispatch.vkBindBufferMemory(raw_device, raw_buffer, memory, 0) != VK_SUCCESS) {
        dispatch.vkFreeMemory(raw_device, memory, nullptr);
        dispatch.vkDestroyBuffer(raw_device, raw_buffer, nullptr);
        return false;
    }
    buffer = vk::Buffer{raw_buffer};
    imported_memory = memory;
    return true;
}

void UniqueBuffer::Create(vk::BufferCreateInfo& buffer_ci, MemoryType mem_type,
                          VmaAllocationInfo* out_alloc_info, void* import_host_pointer) {
    const bool with_bda = bool(buffer_ci.usage & vk::BufferUsageFlagBits::eShaderDeviceAddress);
    const bool imported =
        import_host_pointer && CreateImported(buffer_ci, import_host_pointer, with_bda);
    if (imported) {
        // The imported VkBuffer is already bound; no VMA allocation exists for it.
    } else if (mem_type != MemoryType::Sparse) {""",
            ),
            (
                """Buffer::Buffer(const Vulkan::Instance& instance, VAddr cpu_addr_, u64 size_bytes_,
               MemoryType mem_type_, std::string_view debug_name)""",
                """Buffer::Buffer(const Vulkan::Instance& instance, VAddr cpu_addr_, u64 size_bytes_,
               MemoryType mem_type_, std::string_view debug_name, void* import_host_pointer)""",
            ),
            (
                """    buffer.Create(buffer_ci, mem_type, &alloc_info);
""",
                """    buffer.Create(buffer_ci, mem_type, &alloc_info, import_host_pointer);
    uma_aliased = buffer.imported_memory != VK_NULL_HANDLE;
""",
            ),
            (
                """    if (mem_type != MemoryType::Sparse) {
        VkMemoryPropertyFlags property_flags{};""",
                """    if (mem_type != MemoryType::Sparse && buffer.allocation) {
        VkMemoryPropertyFlags property_flags{};""",
            ),
        ]),
        "shadps4/video_core/renderer_vulkan/vk_instance.h": ("uma_alias_import", [
            (
                """    bool supports_memory_budget{};
""",
                """    bool supports_memory_budget{};
    bool uma_alias_import{};
""",
            ),
            (
                """    bool CanReportMemoryUsage() const {
        return supports_memory_budget;
    }
""",
                """    bool CanReportMemoryUsage() const {
        return supports_memory_budget;
    }

    /// gow3 UMA alias: GOW3_UMA_ALIAS=1 and VK_EXT_external_memory_host are both enabled.
    bool UmaAliasImport() const {
        return uma_alias_import;
    }
""",
            ),
        ]),
        "shadps4/video_core/renderer_vulkan/vk_instance.cpp": ("uma_alias_import = ", [
            (
                """    supports_memory_budget = add_extension(VK_EXT_MEMORY_BUDGET_EXTENSION_NAME);
""",
                """    supports_memory_budget = add_extension(VK_EXT_MEMORY_BUDGET_EXTENSION_NAME);
    // gow3 UMA alias (GOW3_UMA_ALIAS=1, default off): arena buffers import guest memory.
    if (const char* uma_alias = std::getenv("GOW3_UMA_ALIAS"); uma_alias && uma_alias[0] == '1') {
        uma_alias_import = add_extension(VK_EXT_EXTERNAL_MEMORY_HOST_EXTENSION_NAME);
    }
""",
            ),
        ]),
        "shadps4/video_core/buffer_cache/buffer_cache.cpp": ("gow3gpu_set_guest_host_base", [
            (
                """const Buffer* BufferCache::GetDenseArena(u64 first_block, u64 last_block) {
""",
                """namespace {
// gow3 UMA alias: the guest mapping base published by the runtime (guest A is at base + A).
std::atomic<uintptr_t> g_uma_guest_base{0};
std::atomic<u64> g_uma_guest_size{0};

bool UmaAliasRequested() {
    static const bool requested = [] {
        const char* value = std::getenv("GOW3_UMA_ALIAS");
        return value && value[0] == '1';
    }();
    return requested;
}

// Host pointer of [guest, guest + size) when the range can be imported exactly (16 KiB units).
void* UmaHostPointer(u64 guest, u64 size) {
    constexpr u64 ImportAlignment = 16ULL * 1024;
    const uintptr_t base = g_uma_guest_base.load(std::memory_order_acquire);
    const u64 limit = g_uma_guest_size.load(std::memory_order_acquire);
    if (!base || size == 0 || guest % ImportAlignment != 0 || size % ImportAlignment != 0 ||
        guest > limit || size > limit - guest) {
        return nullptr;
    }
    const uintptr_t host = base + guest;
    return host % ImportAlignment == 0 ? reinterpret_cast<void*>(host) : nullptr;
}
} // namespace

extern "C" __attribute__((visibility("default"))) int gow3gpu_set_guest_host_base(void* base,
                                                                              uint64_t size) {
    if (!base || size == 0) {
        return -1;
    }
    g_uma_guest_size.store(size, std::memory_order_relaxed);
    g_uma_guest_base.store(reinterpret_cast<uintptr_t>(base), std::memory_order_release);
    return 0;
}

const Buffer* BufferCache::GetDenseArena(u64 first_block, u64 last_block) {
""",
            ),
            (
                """    new_arena->buffer = std::make_unique<Buffer>(
        instance, start_block << block_shift, range_bytes, MemoryType::DeviceLocal,
        fmt::format("Dense guest buffer {:#x}:{:#x}", start_block << block_shift, range_bytes));
""",
                """    // gow3 UMA alias: this arena's memory is the guest range itself (no copies).
    void* uma_host = nullptr;
    if (UmaAliasRequested() && instance.UmaAliasImport()) {
        uma_host = UmaHostPointer(start_block << block_shift, range_bytes);
    }
    new_arena->buffer = std::make_unique<Buffer>(
        instance, start_block << block_shift, range_bytes, MemoryType::DeviceLocal,
        fmt::format("Dense guest buffer {:#x}:{:#x}", start_block << block_shift, range_bytes),
        uma_host);
    if (uma_host && new_arena->buffer->IsUmaAliased()) {
        std::fprintf(stderr, "[uc-uma] arena aliased guest=%#llx size=%#llx host=%p\\n",
                     static_cast<unsigned long long>(start_block << block_shift),
                     static_cast<unsigned long long>(range_bytes), uma_host);
        std::fflush(stderr);
    } else if (UmaAliasRequested()) {
        static std::atomic<u32> uma_fallback_count{};
        if (uma_fallback_count.fetch_add(1, std::memory_order_relaxed) < 16) {
            std::fprintf(stderr,
                         "[uc-uma] arena not aliased (staged path): guest=%#llx size=%#llx\\n",
                         static_cast<unsigned long long>(start_block << block_shift),
                         static_cast<unsigned long long>(range_bytes));
            std::fflush(stderr);
        }
    }
""",
            ),
            (
                """            const vk::BufferCopy copy{
                .srcOffset = 0,
                .dstOffset = (arena->start_block - start_block) << block_shift,""",
                """            // gow3 UMA alias: both handles are the same guest bytes; nothing to move.
            if (arena->buffer->IsUmaAliased() && new_arena->buffer->IsUmaAliased()) {
                continue;
            }
            const vk::BufferCopy copy{
                .srcOffset = 0,
                .dstOffset = (arena->start_block - start_block) << block_shift,""",
            ),
            (
                """            [&] { src_buffer = UploadCopies(arena, copies, total_size_bytes); });""",
                """            [&] {
                // gow3 UMA alias: the arena already is guest memory; the bookkeeping above ran.
                if (!arena->IsUmaAliased()) {
                    src_buffer = UploadCopies(arena, copies, total_size_bytes);
                }
            });""",
            ),
        ]),
    }
    for relative, (marker, pairs) in edits.items():
        path = root / relative
        source = path.read_text(encoding="utf-8")
        if marker in source:
            continue
        for old, new in pairs:
            if source.count(old) != 1:
                raise SystemExit(
                    f"patch_uma_alias: anchor not unique in {path} (found {source.count(old)})"
                )
            source = source.replace(old, new, 1)
        path.write_text(source, encoding="utf-8")


def patch_uma_tick_wait(root: Path) -> None:
    """GOW3_UMA_ALIAS=1 + GOW3_UMA_TICK_WAIT (default on; 0 disables): aliased downloads skip
    the staging copy, the write-back and scheduler.Finish(). They wait only for the scheduler tick
    that last wrote the range, recorded at ObtainBuffer when the range is marked GPU-modified.
    Ranges without a recorded tick fall back to the old path. Idempotent (marker check)."""
    header = root / "shadps4/video_core/buffer_cache/buffer_cache.h"
    cpp = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    h_src = header.read_text(encoding="utf-8")
    c_src = cpp.read_text(encoding="utf-8")
    if "uma_write_ticks" in h_src and "UmaCoveredTick" in c_src:
        return
    h_edits = [
        ("#include <boost/container/small_vector.hpp>\n",
         "#include <boost/container/small_vector.hpp>\n"
         "#include <boost/icl/interval_map.hpp>\n"
         "#include <boost/icl/interval_set.hpp>\n"),
        ("    RangeSet gpu_modified_ranges;\n",
         "    RangeSet gpu_modified_ranges;\n"
         "    /// gow3 UMA tick wait: scheduler tick of the last GPU write to each aliased range.\n"
         "    boost::icl::interval_map<VAddr, u64> uma_write_ticks;\n"),
    ]
    c_edits = [
        ("void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {\n",
         r"""namespace {
// gow3 UMA tick wait (GOW3_UMA_TICK_WAIT, default on; only reached for aliased arenas).
bool UmaTickWaitEnabled() {
    static const bool enabled = [] {
        const char* value = std::getenv("GOW3_UMA_TICK_WAIT");
        return !(value && value[0] == '0');
    }();
    return enabled;
}

struct UmaDownloadStats {
    std::atomic<u64> downloads{};
    std::atomic<u64> skipped_finish{};
    std::atomic<u64> fallback{};
    std::atomic<u64> blocked{};
    std::atomic<u64> blocked_ns{};
};
UmaDownloadStats g_uma_dl_stats;

void UmaNoteDownload() {
    const u64 n = g_uma_dl_stats.downloads.fetch_add(1, std::memory_order_relaxed) + 1;
    if (n % 1000 == 0) {
        std::fprintf(stderr,
                     "[uc-uma-dl] downloads=%llu skipped_finish=%llu fallback=%llu "
                     "tick_blocked=%llu blocked_ms=%.1f\n",
                     static_cast<unsigned long long>(n),
                     static_cast<unsigned long long>(g_uma_dl_stats.skipped_finish.load()),
                     static_cast<unsigned long long>(g_uma_dl_stats.fallback.load()),
                     static_cast<unsigned long long>(g_uma_dl_stats.blocked.load()),
                     static_cast<double>(g_uma_dl_stats.blocked_ns.load()) / 1e6);
        std::fflush(stderr);
    }
}

// True when [begin, end) is fully covered by recorded writes; tick is raised to the latest one.
bool UmaCoveredTick(boost::icl::interval_map<VAddr, u64>& writes, VAddr begin, VAddr end,
                    u64& tick) {
    using ICL = boost::icl::interval<VAddr>;
    const auto span = ICL::right_open(begin, end);
    boost::icl::interval_set<VAddr> covered;
    boost::icl::interval_set<VAddr> need;
    need += span;
    const auto range = writes.equal_range(span);
    for (auto it = range.first; it != range.second; ++it) {
        covered += (it->first & span);
        tick = std::max(tick, it->second);
    }
    return covered == need;
}
} // namespace

void BufferCache::DownloadMemory(const Buffer* arena, VAddr device_addr, u64 size) {
""",
         ),
        ("    if (total_size_bytes == 0) {\n        return;\n    }\n    const auto download = staging_pool.Request(total_size_bytes, VideoCore::MemoryType::HostCached);\n",
         r"""    if (total_size_bytes == 0) {
        return;
    }
    // gow3 UMA tick wait: the arena is guest memory, so the GPU writes are visible once the
    // tick that last wrote each range has completed. No staging copy and no full Finish().
    if (arena->IsUmaAliased() && UmaTickWaitEnabled() && !UnchartedCoalesce::Active()) {
        UmaNoteDownload();
        u64 wait_tick = 0;
        bool covered = true;
        for (const auto& copy : copies) {
            const VAddr begin = arena_base + copy.srcOffset;
            covered = UmaCoveredTick(uma_write_ticks, begin, begin + copy.size, wait_tick) && covered;
        }
        if (covered) {
            if (!scheduler.IsFree(wait_tick)) {
                UnchartedSync::Scope sync_scope{true, "buffer:uma-tickwait"};
                const auto start = std::chrono::steady_clock::now();
                scheduler.Wait(wait_tick);
                g_uma_dl_stats.blocked.fetch_add(1, std::memory_order_relaxed);
                g_uma_dl_stats.blocked_ns.fetch_add(
                    static_cast<u64>(std::chrono::duration_cast<std::chrono::nanoseconds>(
                                         std::chrono::steady_clock::now() - start)
                                         .count()),
                    std::memory_order_relaxed);
            }
            for (const auto& copy : copies) {
                const VAddr begin = arena_base + copy.srcOffset;
                uma_write_ticks.erase(boost::icl::interval<VAddr>::right_open(begin, begin + copy.size));
            }
            g_uma_dl_stats.skipped_finish.fetch_add(1, std::memory_order_relaxed);
            memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);
            return;
        }
        g_uma_dl_stats.fallback.fetch_add(1, std::memory_order_relaxed);
    }
    const auto download = staging_pool.Request(total_size_bytes, VideoCore::MemoryType::HostCached);
""",
         ),
        ("        gpu_modified_ranges.Add(device_addr, size);\n    }\n",
         "        gpu_modified_ranges.Add(device_addr, size);\n"
         "        if (arena->IsUmaAliased()) {\n"
         "            uma_write_ticks.set({boost::icl::interval<VAddr>::right_open(device_addr, device_addr + size),\n"
         "                                 scheduler.CurrentTick()});\n"
         "        }\n    }\n",
         ),
    ]
    for path, source, edits in ((header, h_src, h_edits), (cpp, c_src, c_edits)):
        for old, new in edits:
            if source.count(old) != 1:
                raise SystemExit(f"patch_uma_tick_wait: anchor not unique in {path} ({source.count(old)})")
            source = source.replace(old, new, 1)
        path.write_text(source, encoding="utf-8")


def patch_uma_trace_dl(root: Path) -> None:
    """UNCHARTED_TRACE_DL=1 (opt-in): one [uma-dl] line per aliased DownloadMemory with the
    caller entry point (InvalidateMemory, ReadMemory, ObtainBuffer or other), the 64 KiB guest
    bucket, size, tick lag, whether the wait blocked, and the wait time. Idempotent (marker)."""
    cpp = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    source = cpp.read_text(encoding="utf-8")
    if "UmaCallerTag" in source:
        return
    edits = [
        ("void BufferCache::InvalidateMemory(VAddr device_addr, u64 size, bool assume_locks) {\n",
         r"""// UNCHARTED_TRACE_DL=1 (opt-in): names the entry point of an aliased download for [uma-dl].
bool UmaTraceDl() {
    static const bool enabled = [] {
        const char* value = std::getenv("UNCHARTED_TRACE_DL");
        return value && value[0] == '1';
    }();
    return enabled;
}
thread_local const char* g_uma_dl_caller = nullptr;
// Outermost entry point wins; costs one static read when tracing is off.
struct UmaCallerTag {
    explicit UmaCallerTag(const char* name) : owner{UmaTraceDl() && g_uma_dl_caller == nullptr} {
        if (owner) {
            g_uma_dl_caller = name;
        }
    }
    ~UmaCallerTag() {
        if (owner) {
            g_uma_dl_caller = nullptr;
        }
    }
    bool owner;
};

void BufferCache::InvalidateMemory(VAddr device_addr, u64 size, bool assume_locks) {
    UmaCallerTag uma_tag{"InvalidateMemory"};
""",
         ),
        ("void BufferCache::ReadMemory(VAddr device_addr, u64 size, bool is_write, bool assume_locks) {\n",
         "void BufferCache::ReadMemory(VAddr device_addr, u64 size, bool is_write, bool assume_locks) {\n"
         "    UmaCallerTag uma_tag{\"ReadMemory\"};\n",
         ),
        ("                                                        bool is_written, bool is_texel_buffer) {\n",
         "                                                        bool is_written, bool is_texel_buffer) {\n"
         "    UmaCallerTag uma_tag{\"ObtainBuffer\"};\n",
         ),
        ("        if (covered) {\n            if (!scheduler.IsFree(wait_tick)) {\n",
         "        if (covered) {\n"
         "            const bool uma_blocked = !scheduler.IsFree(wait_tick);\n"
         "            const u64 uma_lag = scheduler.CurrentTick() > wait_tick ? scheduler.CurrentTick() - wait_tick : 0;\n"
         "            const auto uma_t0 = std::chrono::steady_clock::now();\n"
         "            if (uma_blocked) {\n",
         ),
        ("            for (const auto& copy : copies) {\n                const VAddr begin = arena_base + copy.srcOffset;\n                uma_write_ticks.erase(",
         "            if (UmaTraceDl()) {\n"
         "                const VAddr first = arena_base + copies.front().srcOffset;\n"
         "                std::fprintf(stderr,\n"
         "                             \"[uma-dl] caller=%s bucket=%#llx size=%llu lag=%llu blocked=%d wait_us=%.1f\\n\",\n"
         "                             g_uma_dl_caller ? g_uma_dl_caller : \"other\",\n"
         "                             static_cast<unsigned long long>(first & ~u64{0xFFFF}),\n"
         "                             static_cast<unsigned long long>(size),\n"
         "                             static_cast<unsigned long long>(uma_lag), uma_blocked ? 1 : 0,\n"
         "                             std::chrono::duration<double, std::micro>(\n"
         "                                 std::chrono::steady_clock::now() - uma_t0)\n"
         "                                 .count());\n"
         "            }\n"
         "            for (const auto& copy : copies) {\n                const VAddr begin = arena_base + copy.srcOffset;\n                uma_write_ticks.erase(",
         ),
    ]
    for old, new in edits:
        if source.count(old) != 1:
            raise SystemExit(f"patch_uma_trace_dl: anchor not unique in {cpp} ({source.count(old)})")
        source = source.replace(old, new, 1)
    cpp.write_text(source, encoding="utf-8")


def patch_texdl_trace(root: Path) -> None:
    """UNCHARTED_TRACE_TEXDL=1 (opt-in): one [texdl] line per image downloaded on the synchronous
    readback path (the scheduler.Finish() in ProcessDownloadImages), with its guest address,
    size, dimensions, bits, format, tiling, the path that queued it (publish, storage, rt or other)
    and the batch wait time. Idempotent (marker check)."""
    header = root / "shadps4/video_core/texture_cache/texture_cache.h"
    cpp = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    h_src = header.read_text(encoding="utf-8")
    c_src = cpp.read_text(encoding="utf-8")
    if "download_trigger" in h_src:
        return
    h_edits = [
        ("#include <unordered_set>\n", "#include <unordered_map>\n#include <unordered_set>\n"),
        ("    std::unordered_set<ImageId> download_images;\n",
         "    std::unordered_set<ImageId> download_images;\n"
         "    /// UNCHARTED_TRACE_TEXDL: which path queued each pending image download (diagnostic).\n"
         "    std::unordered_map<ImageId, const char*> download_trigger;\n"),
    ]
    c_edits = [
        ("        download_images.emplace(cache_image_id);\n        return true;\n",
         "        download_images.emplace(cache_image_id);\n        download_trigger[cache_image_id] = \"publish\";\n        return true;\n"),
        ("            download_images.emplace(image_id);\n        } else if (UnchartedTinyReadback(image)) {\n"
         "            std::unique_lock lk{download_images_mutex};\n            download_images.emplace(image_id);\n        }\n",
         "            download_images.emplace(image_id);\n            download_trigger[image_id] = \"storage\";\n"
         "        } else if (UnchartedTinyReadback(image)) {\n"
         "            std::unique_lock lk{download_images_mutex};\n            download_images.emplace(image_id);\n"
         "            download_trigger[image_id] = \"storage\";\n        }\n"),
        ("        download_images.emplace(image_id);\n    } else if (UnchartedTinyReadback(image)) {\n"
         "        std::unique_lock lk{download_images_mutex};\n        download_images.emplace(image_id);\n",
         "        download_images.emplace(image_id);\n        download_trigger[image_id] = \"rt\";\n"
         "    } else if (UnchartedTinyReadback(image)) {\n"
         "        std::unique_lock lk{download_images_mutex};\n        download_images.emplace(image_id);\n"
         "        download_trigger[image_id] = \"rt\";\n"),
        ("    boost::container::small_vector<PendingDownload, 16> pending;\n"
         "    for (const ImageId image_id : download_images) {\n"
         "        if (auto download = RecordImageDownload(image_id)) {\n"
         "            pending.push_back(*download);\n"
         "        }\n"
         "    }\n",
         "    boost::container::small_vector<PendingDownload, 16> pending;\n"
         "    static const bool texdl_on = [] {\n"
         "        const char* value = std::getenv(\"UNCHARTED_TRACE_TEXDL\");\n"
         "        return value && value[0] == '1';\n"
         "    }();\n"
         "    std::vector<std::string> texdl_lines;\n"
         "    for (const ImageId image_id : download_images) {\n"
         "        if (auto download = RecordImageDownload(image_id)) {\n"
         "            pending.push_back(*download);\n"
         "            if (texdl_on) {\n"
         "                const auto& info = slot_images[image_id].info;\n"
         "                const char* why = download_trigger.contains(image_id) ? download_trigger[image_id] : \"other\";\n"
         "                texdl_lines.push_back(fmt::format(\n"
         "                    \"addr={:#x} size={} dims={}x{} bits={} fmt={} tile_mode={} tiled={} trigger={}\",\n"
         "                    info.guest_address, download->size, info.size.width, info.size.height,\n"
         "                    info.num_bits, vk::to_string(info.pixel_format),\n"
         "                    static_cast<int>(info.tile_mode), info.props.is_tiled ? 1 : 0, why));\n"
         "            }\n"
         "        }\n"
         "    }\n"),
        ("    const auto start = std::chrono::steady_clock::now();\n    scheduler.Finish();\n    u64 bytes = 0;\n",
         "    const auto start = std::chrono::steady_clock::now();\n    scheduler.Finish();\n"
         "    if (!texdl_lines.empty()) {\n"
         "        const double wait_us = std::chrono::duration<double, std::micro>(\n"
         "            std::chrono::steady_clock::now() - start).count();\n"
         "        for (const auto& line : texdl_lines) {\n"
         "            std::fprintf(stderr, \"[texdl] %s batch_pending=%zu wait_us=%.1f\\n\", line.c_str(),\n"
         "                         pending.size(), wait_us);\n"
         "        }\n"
         "        std::fflush(stderr);\n"
         "    }\n"
         "    u64 bytes = 0;\n"),
    ]
    for path, source, edits in ((header, h_src, h_edits), (cpp, c_src, c_edits)):
        for old, new in edits:
            if source.count(old) != 1:
                raise SystemExit(f"patch_texdl_trace: anchor not unique in {path} ({source.count(old)})")
            source = source.replace(old, new, 1)
        path.write_text(source, encoding="utf-8")


def patch_uma_nowait(root: Path) -> None:
    """GOW3_UMA_NOWAIT=1 (diagnostic CEILING switch, default off; meaningful with GOW3_UMA_ALIAS=1
    and UNCHARTED_TINY_STALE=1). Never waits on the CPU side for GPU readbacks:
      - DownloadMemory on an aliased arena skips the tick wait and Finish() entirely (the CPU reads
        whatever the GPU has written so far), and does not drain async landings on entry;
      - the tiny readback queue (UNCHARTED_TINY_STALE) drops its oldest copy instead of waiting.
    Skipped waits are counted and logged every 1000 ([uc-uma-nowait]). Output may be wrong; this
    only measures the rate ceiling. Idempotent (marker check)."""
    buf = root / "shadps4/video_core/buffer_cache/buffer_cache.cpp"
    tex = root / "shadps4/video_core/texture_cache/texture_cache.cpp"
    b_src = buf.read_text(encoding="utf-8")
    t_src = tex.read_text(encoding="utf-8")
    if "UmaNoWaitEnabled" in b_src and "UmaNoWaitOn" in t_src:
        return
    b_edits = [
        ("    if (LandingsBusy()) {\n        DrainLandings();\n    }\n    if (UnchartedBufRange::Hit(device_addr, size)) {",
         "    if (LandingsBusy() && !UmaNoWaitEnabled()) {\n        DrainLandings();\n    }\n    if (UnchartedBufRange::Hit(device_addr, size)) {"),
        ("struct UmaDownloadStats {\n",
         r"""// GOW3_UMA_NOWAIT=1 (diagnostic ceiling, default off): aliased downloads never wait.
bool UmaNoWaitEnabled() {
    static const bool enabled = [] {
        const char* value = std::getenv("GOW3_UMA_NOWAIT");
        return value && value[0] == '1';
    }();
    return enabled;
}
std::atomic<u64> g_uma_nowait_skips{};

struct UmaDownloadStats {
"""),
        ("    // gow3 UMA tick wait: the arena is guest memory, so the GPU writes are visible once the\n",
         r"""    // GOW3_UMA_NOWAIT: no tick wait, no Finish. The CPU sees whatever the GPU has written so far.
    if (arena->IsUmaAliased() && UmaNoWaitEnabled() && !UnchartedCoalesce::Active()) {
        const u64 skips = g_uma_nowait_skips.fetch_add(1, std::memory_order_relaxed) + 1;
        if (skips % 1000 == 0) {
            std::fprintf(stderr, "[uc-uma-nowait] skipped_waits=%llu\n",
                         static_cast<unsigned long long>(skips));
            std::fflush(stderr);
        }
        for (const auto& copy : copies) {
            const VAddr begin = arena_base + copy.srcOffset;
            uma_write_ticks.erase(boost::icl::interval<VAddr>::right_open(begin, begin + copy.size));
        }
        memory_tracker->UnmarkRegionAsGpuModified(device_addr, size);
        return;
    }
    // gow3 UMA tick wait: the arena is guest memory, so the GPU writes are visible once the
"""),
    ]
    t_edits = [
        ("// gow3: every copy is recorded first and the GPU is waited for once.",
         r"""// GOW3_UMA_NOWAIT=1 (diagnostic ceiling, with UNCHARTED_TINY_STALE=1): the tiny queue never waits.
static bool UmaNoWaitOn() {
    static const bool enabled = [] {
        const char* env = std::getenv("GOW3_UMA_NOWAIT");
        return env && env[0] == '1';
    }();
    return enabled;
}
static std::atomic<u64> g_uma_nowait_tiny_drops{};

// gow3: every copy is recorded first and the GPU is waited for once."""),
        ("        // Bounded: only when the GPU is more than four submits behind does it wait.\n"
         "        while (tiny_stale.size() > 4) {\n"
         "            scheduler.Wait(tiny_stale.front().first);\n"
         "            land(tiny_stale.front().second);\n"
         "            tiny_stale.erase(tiny_stale.begin());\n"
         "        }\n",
         r"""        // Bounded: only when the GPU is more than four submits behind does it wait.
        // GOW3_UMA_NOWAIT: it never waits; the oldest copy is dropped (its guest bytes stay stale).
        while (tiny_stale.size() > 4) {
            if (UmaNoWaitOn()) {
                const u64 drops = g_uma_nowait_tiny_drops.fetch_add(1, std::memory_order_relaxed) + 1;
                if (drops % 1000 == 0) {
                    std::fprintf(stderr, "[uc-uma-nowait] tiny_drops=%llu\n",
                                 static_cast<unsigned long long>(drops));
                    std::fflush(stderr);
                }
                runtime.GetStagingPool().FreeDeferred(tiny_stale.front().second.staging);
            } else {
                scheduler.Wait(tiny_stale.front().first);
                land(tiny_stale.front().second);
            }
            tiny_stale.erase(tiny_stale.begin());
        }
"""),
    ]
    for path, source, edits in ((buf, b_src, b_edits), (tex, t_src, t_edits)):
        for old, new in edits:
            if source.count(old) != 1:
                raise SystemExit(f"patch_uma_nowait: anchor not unique in {path} ({source.count(old)})")
            source = source.replace(old, new, 1)
        path.write_text(source, encoding="utf-8")


def _scopy_replace(path: Path, edits: list, label: str) -> None:
    """Applies (marker, old, new) edits: skipped when marker already present, anchor must be unique."""
    text = path.read_text(encoding="utf-8")
    original = text
    for marker, old, new in edits:
        if marker in text:
            continue
        if text.count(old) != 1:
            raise SystemExit(f"{label}: anchor count {text.count(old)} in {path} for {marker!r}")
        text = text.replace(old, new, 1)
    if text != original:
        path.write_text(text, encoding="utf-8")


def patch_scopy_trace(root: Path) -> None:
    """UNCHARTED_TRACE_SCOPY=1 (opt-in, default off): one [scopy] line per ExecuteScalarCopyHLE call with
    source/dest ranges, whether the source was tracker-dirty and exactly dirty (gpu_modified_ranges), the tick
    of the last GPU buffer write to the source, dest dirty state, the number of full Finish() calls and the
    download bytes it caused, and the wait time. Behaviour is unchanged. Idempotent (markers)."""
    base = root / "shadps4/video_core"
    _scopy_replace(base / "buffer_cache/buffer_cache.h", [
        ("namespace UnchartedScopyTrace",
         "class BufferCache {\n",
         """// uncharted-arm UNCHARTED_TRACE_SCOPY=1 (opt-in): scalar-copy HLE counters, read by ExecuteScalarCopyHLE.
namespace UnchartedScopyTrace {
inline bool Enabled() {
    static const bool on = [] {
        const char* v = std::getenv("UNCHARTED_TRACE_SCOPY");
        return v && v[0] == '1';
    }();
    return on;
}
inline std::atomic<unsigned long long> finishes{};
inline std::atomic<unsigned long long> download_bytes{};
} // namespace UnchartedScopyTrace

class BufferCache {
"""),
        ("#include <mutex>",
         "#include <deque>\n",
         "#include <atomic>\n#include <cstdlib>\n#include <mutex>\n#include <deque>\n"),
        ("ExactGpuModified(",
         "    [[nodiscard]] bool IsRegionGpuModified(VAddr addr, size_t size);\n",
         """    [[nodiscard]] bool IsRegionGpuModified(VAddr addr, size_t size);
    /// uncharted-arm trace: exact GPU-dirty test (gpu_modified_ranges), tracker pages excluded.
    [[nodiscard]] bool ExactGpuModified(VAddr addr, size_t size);
    /// uncharted-arm trace: tick of the last traced GPU buffer write overlapping the range (0 = none).
    [[nodiscard]] u64 ScopyLastWriteTick(VAddr addr, u64 size);
    void ScopyNoteWrite(VAddr addr, u64 size, u64 tick);
"""),
        ("scopy_write_ticks;",
         "    boost::icl::interval_map<VAddr, u64> uma_write_ticks;\n",
         """    boost::icl::interval_map<VAddr, u64> uma_write_ticks;
    // uncharted-arm UNCHARTED_TRACE_SCOPY: tick of the last GPU buffer write per range (trace only).
    boost::icl::interval_map<VAddr, u64> scopy_write_ticks;
    std::mutex scopy_trace_mutex;
"""),
    ], "patch_scopy_trace/header")
    _scopy_replace(base / "buffer_cache/buffer_cache.cpp", [
        ("BufferCache::ExactGpuModified(",
         "bool BufferCache::IsRegionGpuModified(VAddr addr, size_t size) {\n",
         """bool BufferCache::ExactGpuModified(VAddr addr, size_t size) {
    return gpu_modified_ranges.Intersects(addr, size);
}

u64 BufferCache::ScopyLastWriteTick(VAddr addr, u64 size) {
    std::scoped_lock lock{scopy_trace_mutex};
    u64 tick = 0;
    const auto span = boost::icl::interval<VAddr>::right_open(addr, addr + size);
    const auto range = scopy_write_ticks.equal_range(span);
    for (auto it = range.first; it != range.second; ++it) {
        tick = std::max<u64>(tick, it->second);
    }
    return tick;
}

void BufferCache::ScopyNoteWrite(VAddr addr, u64 size, u64 tick) {
    std::scoped_lock lock{scopy_trace_mutex};
    scopy_write_ticks.set({boost::icl::interval<VAddr>::right_open(addr, addr + size), tick});
}

bool BufferCache::IsRegionGpuModified(VAddr addr, size_t size) {
"""),
        ("ScopyNoteWrite(device_addr",
         "    if (is_written) {\n        gpu_modified_ranges.Add(device_addr, size);\n",
         "    if (is_written) {\n        if (UnchartedScopyTrace::Enabled()) {\n"
         "            ScopyNoteWrite(device_addr, size, scheduler.CurrentTick());\n        }\n"
         "        gpu_modified_ranges.Add(device_addr, size);\n"),
        ("UnchartedScopyTrace::finishes",
         "    scheduler.Finish();\n    write_back();\n}\n",
         "    if (UnchartedScopyTrace::Enabled()) {\n"
         "        UnchartedScopyTrace::finishes.fetch_add(1, std::memory_order_relaxed);\n"
         "        UnchartedScopyTrace::download_bytes.fetch_add(total_size_bytes, std::memory_order_relaxed);\n"
         "    }\n"
         "    scheduler.Finish();\n    write_back();\n}\n"),
    ], "patch_scopy_trace/cpp")
    _scopy_replace(base / "renderer_vulkan/vk_shader_hle.cpp", [
        ("scopy_trace = ",
         "    const bool src_gpu = buffer_cache.IsRegionGpuModified(src.base_address, size);\n",
         """    const bool src_gpu = buffer_cache.IsRegionGpuModified(src.base_address, size);
    // UNCHARTED_TRACE_SCOPY=1: per-call trace (see patch_scopy_trace); no effect on the copy itself.
    const bool scopy_trace = VideoCore::UnchartedScopyTrace::Enabled();
    const auto scopy_t0 = scopy_trace ? std::chrono::steady_clock::now()
                                      : std::chrono::steady_clock::time_point{};
    const unsigned long long scopy_fin0 =
        scopy_trace ? VideoCore::UnchartedScopyTrace::finishes.load(std::memory_order_relaxed) : 0;
    const unsigned long long scopy_dlb0 =
        scopy_trace ? VideoCore::UnchartedScopyTrace::download_bytes.load(std::memory_order_relaxed) : 0;
    const bool scopy_exact = scopy_trace && buffer_cache.ExactGpuModified(src.base_address, size);
    const bool scopy_dst_gpu = scopy_trace && buffer_cache.IsRegionGpuModified(dst.base_address, size);
    const u64 scopy_wtick = scopy_trace ? buffer_cache.ScopyLastWriteTick(src.base_address, size) : 0;
"""),
        ("[scopy] pgm=",
         "    return true;\n}\n\nbool ExecuteShaderHLE(",
         """    if (scopy_trace) {
        const double us = std::chrono::duration<double, std::micro>(
                              std::chrono::steady_clock::now() - scopy_t0).count();
        std::fprintf(stderr,
                     "[scopy] pgm=%llx cnt=%llu src=%#llx dst=%#llx size=%llu src_gpu=%d exact=%d "
                     "wtick=%llu dst_gpu=%d fin=%llu dlb=%llu wait_us=%.1f\\n",
                     static_cast<unsigned long long>(info.pgm_hash), static_cast<unsigned long long>(count),
                     static_cast<unsigned long long>(src.base_address),
                     static_cast<unsigned long long>(dst.base_address), static_cast<unsigned long long>(size),
                     src_gpu ? 1 : 0, scopy_exact ? 1 : 0, static_cast<unsigned long long>(scopy_wtick),
                     scopy_dst_gpu ? 1 : 0,
                     VideoCore::UnchartedScopyTrace::finishes.load(std::memory_order_relaxed) - scopy_fin0,
                     VideoCore::UnchartedScopyTrace::download_bytes.load(std::memory_order_relaxed) - scopy_dlb0,
                     us);
    }
    return true;
}

bool ExecuteShaderHLE("""),
        ("#include <chrono>",
         "#include <atomic>\n#include <cstdio>\n#include <vector>",
         "#include <atomic>\n#include <chrono>\n#include <cstdio>\n#include <vector>"),
    ], "patch_scopy_trace/hle")
    print("uncharted scopy trace applied")


def patch_scopy_fast(root: Path) -> None:
    """UNCHARTED_SCOPY_FAST=1 (opt-in, default off). Two changes in ExecuteScalarCopyHLE:
    (1) the GPU-dirty source is downloaded over its own bytes only (BufferCache::DownloadGuestRange) instead
    of ReadMemory's 512 KiB window, which can pull unrelated GPU-dirty islands into a Finish();
    (2) the destination is not written back from the GPU before the copy lands: its GPU-dirty bytes are
    superseded by the copy, so they are dropped exactly (BufferCache::InvalidateGuestRangeExact) instead of
    InvalidateMemory's flush, which would write the stale GPU bytes over the copy. Ranges outside the arena
    fall back to ReadMemory. Requires patch_scopy_trace (shared header). Idempotent (markers)."""
    base = root / "shadps4/video_core"
    _scopy_replace(base / "buffer_cache/buffer_cache.h", [
        ("DownloadGuestRange(",
         "    [[nodiscard]] bool IsRegionGpuModified(VAddr addr, size_t size);\n",
         "    [[nodiscard]] bool IsRegionGpuModified(VAddr addr, size_t size);\n"
         "    /// uncharted-arm UNCHARTED_SCOPY_FAST: downloads GPU-dirty bytes of [addr, addr+size) only.\n"
         "    void DownloadGuestRange(VAddr addr, u64 size);\n"
         "    /// uncharted-arm UNCHARTED_SCOPY_FAST: a guest range the caller overwrites; its GPU-dirty bytes are dropped.\n"
         "    void InvalidateGuestRangeExact(VAddr addr, u64 size);\n"),
    ], "patch_scopy_fast/header")
    _scopy_replace(base / "buffer_cache/buffer_cache.cpp", [
        ("BufferCache::DownloadGuestRange(",
         "bool BufferCache::IsRegionGpuModified(VAddr addr, size_t size) {\n",
         """void BufferCache::DownloadGuestRange(VAddr addr, u64 size) {
    const u32 first_block = addr >> block_shift;
    const u32 last_block = (addr + size - 1) >> block_shift;
    const auto* arena = GetArena(first_block, last_block);
    if (addr < arena->cpu_addr || addr + size > arena->cpu_addr + arena->size_bytes) {
        ReadMemory(addr, size, false, true);
        return;
    }
    DownloadMemory(arena, addr, size);
}

void BufferCache::InvalidateGuestRangeExact(VAddr addr, u64 size) {
    // The GPU bytes of this range are superseded by the caller's write: drop the exact dirty ranges
    // (no write-back). The tracker flag stays set, as on every early return of DownloadMemory.
    gpu_modified_ranges.Subtract(addr, size);
    memory_tracker->InvalidateRegion(addr, size, [this, addr, size] {
        memory_tracker->MarkRegionAsCpuModified(addr, size);
    });
}

bool BufferCache::IsRegionGpuModified(VAddr addr, size_t size) {
"""),
    ], "patch_scopy_fast/cpp")
    _scopy_replace(base / "renderer_vulkan/vk_shader_hle.cpp", [
        ("ScopyFastEnabled(",
         "static constexpr u64 SCALAR_COPY_SHADER_HASH = 0x2d215c3b;\n",
         """// UNCHARTED_SCOPY_FAST=1 (opt-in, default off): see patch_scopy_fast.
static bool ScopyFastEnabled() {
    static const bool on = [] {
        const char* v = std::getenv("UNCHARTED_SCOPY_FAST");
        return v && v[0] == '1';
    }();
    return on;
}

static constexpr u64 SCALAR_COPY_SHADER_HASH = 0x2d215c3b;
"""),
        ("if (ScopyFastEnabled()) {",
         "        buffer_cache.ReadMemory(src.base_address, size, false, true);\n",
         """        if (ScopyFastEnabled()) {
            buffer_cache.DownloadGuestRange(src.base_address, size);
        } else {
            buffer_cache.ReadMemory(src.base_address, size, false, true);
        }
"""),
        ("InvalidateGuestRangeExact(",
         "    buffer_cache.InvalidateMemory(dst.base_address, size, true);\n",
         """    if (ScopyFastEnabled()) {
        buffer_cache.InvalidateGuestRangeExact(dst.base_address, size);
    } else {
        buffer_cache.InvalidateMemory(dst.base_address, size, true);
    }
"""),
    ], "patch_scopy_fast/hle")
    print("uncharted scopy fast applied")


def _apply_exact_edits(path: Path, marker: str, edits: list, what: str) -> None:
    """Idempotent multi-edit: skips when `marker` is already present; each anchor must match once."""
    source = path.read_text(encoding="utf-8")
    if marker in source:
        return
    for old, new in edits:
        count = source.count(old)
        if count != 1:
            raise SystemExit(f"{what}: anchor matched {count} times in {path}: {old[:80]!r}")
        source = source.replace(old, new, 1)
    path.write_text(source, encoding="utf-8")


def patch_dense_arena_fast(cpp_path: Path, header_path: Path) -> None:
    """UNCHARTED_DENSE_ARENA_FAST=1 (default off): O(1) hit path for GetDenseArena.

    Dense arenas are pairwise disjoint (the migration fixpoint absorbs every overlap), so the only
    arena that can contain a request is the one with the largest start_block <= first_block. The
    ordered index finds it in O(log N); the last-hit hint short-circuits repeated binds while
    dense_generation is unchanged (it is bumped before every migration, which is the only point
    where arenas are removed). The hit path returns before the `selected` vector exists, so it
    does not allocate. Every other request falls through to the unchanged slow path, and the
    index and hint are kept in step with dense_arenas at the migration insert and retire points.
    """
    header_edits = [(
        "#include <functional>\n",
        "#include <functional>\n#include <map>\n",
    ), (
        "    u64 dense_generation = 0; ///< gow3: see DenseGeneration()\n",
        "    u64 dense_generation = 0; ///< gow3: see DenseGeneration()\n"
        "    // uncharted-arm: UNCHARTED_DENSE_ARENA_FAST index (start_block -> arena) and hint.\n"
        "    std::map<u64, DenseArena*> dense_index;\n"
        "    DenseArena* dense_last_hit = nullptr;\n"
        "    u64 dense_last_hit_generation = ~u64{0};\n",
    )]
    _apply_exact_edits(header_path, "dense_last_hit_generation", header_edits,
                       "patch_dense_arena_fast/header")
    cpp_edits = [(
        "    u64 start_block = first_block;\n"
        "    u64 end_block = last_block + 1;\n"
        "    std::vector<DenseArena*> selected;\n",
        """    // uncharted-arm: UNCHARTED_DENSE_ARENA_FAST (default off). A request inside one arena
    // returns that arena here; the slow path below handles every other case unchanged.
    static const bool dense_arena_fast = [] {
        const char* value = std::getenv("UNCHARTED_DENSE_ARENA_FAST");
        return value && *value && *value != '0';
    }();
    if (dense_arena_fast) {
        const u64 request_end = last_block + 1;
        if (dense_last_hit && dense_last_hit_generation == dense_generation &&
            dense_last_hit->start_block <= first_block &&
            dense_last_hit->end_block >= request_end) {
            return dense_last_hit->buffer.get();
        }
        const auto it = dense_index.upper_bound(first_block);
        if (it != dense_index.begin()) {
            DenseArena* arena = std::prev(it)->second;
            if (arena->end_block >= request_end) {
                dense_last_hit = arena;
                dense_last_hit_generation = dense_generation;
                return arena->buffer.get();
            }
        }
    }
    u64 start_block = first_block;
    u64 end_block = last_block + 1;
    std::vector<DenseArena*> selected;
""",
    ), (
        "        std::vector<std::unique_ptr<DenseArena>> retired;\n",
        "        // uncharted-arm: UNCHARTED_DENSE_ARENA_FAST index must drop the selected arenas.\n"
        "        for (const DenseArena* arena : selected) {\n"
        "            dense_index.erase(arena->start_block);\n"
        "        }\n"
        "        std::vector<std::unique_ptr<DenseArena>> retired;\n",
    ), (
        "    const Buffer* result = new_arena->buffer.get();\n"
        "    dense_arenas.push_back(std::move(new_arena));\n",
        "    const Buffer* result = new_arena->buffer.get();\n"
        "    dense_index.insert_or_assign(new_arena->start_block, new_arena.get());\n"
        "    dense_arenas.push_back(std::move(new_arena));\n",
    )]
    _apply_exact_edits(cpp_path, "UNCHARTED_DENSE_ARENA_FAST", cpp_edits,
                       "patch_dense_arena_fast/cpp")
    print("uncharted dense arena fast applied")


def patch_index_copy_miss_only(path: Path) -> None:
    """UNCHARTED_INDEX_COPY_LAZY=1 (default off): copy the motion index buffer only on a miss.

    IndexRangeCache::Get returns the cached entry without calling the scan lambda while
    `frame - verified < Revalidate`; the bytes are read only inside the lambda (the scan and the
    XXH3 key). On a hit the old code copied up to 64 MB and then discarded it, so the copy can be
    moved into the lambda without changing any value the draw uses. The copy and its failure
    check stay ahead of the scan, so a miss sees the same bytes at the same point in the frame.
    The one difference is a copy that fails on a miss: the empty result is then cached for up to
    Revalidate frames, where the old code retried. The copy fails only when guest memory is
    unavailable, which the IsValidGpuMapping and ClampRangeSize checks above already exclude.
    """
    edits = [(
        "                    std::vector<u8> index_data(bytes);\n"
        "                    if (memory->CopySparseMemory(index_address, index_data.data(), bytes)) {\n",
        "                    // uncharted-arm: UNCHARTED_INDEX_COPY_LAZY (default off). The copy moves\n"
        "                    // into the scan lambda, so a cache hit does not copy the buffer.\n"
        "                    static const bool index_copy_lazy = [] {\n"
        "                        const char* value = std::getenv(\"UNCHARTED_INDEX_COPY_LAZY\");\n"
        "                        return value && *value && *value != '0';\n"
        "                    }();\n"
        "                    std::vector<u8> index_data(index_copy_lazy ? 0 : bytes);\n"
        "                    if (index_copy_lazy ||\n"
        "                        memory->CopySparseMemory(index_address, index_data.data(), bytes)) {\n",
    ), (
        "                                const auto* data = index_data.data();\n",
        "                                if (index_copy_lazy) {\n"
        "                                    index_data.resize(bytes);\n"
        "                                    if (!memory->CopySparseMemory(index_address,\n"
        "                                                                  index_data.data(), bytes)) {\n"
        "                                        return Motion::IndexRangeCache::Result{};\n"
        "                                    }\n"
        "                                }\n"
        "                                const auto* data = index_data.data();\n",
    )]
    _apply_exact_edits(path, "UNCHARTED_INDEX_COPY_LAZY", edits, "patch_index_copy_miss_only")
    print("uncharted index copy miss-only applied")


def patch_uc_readpc_trace(path: Path) -> None:
    """UNCHARTED_TRACE_READPC=<guest addr> (opt-in, inert when unset; standalone, not in main()).

    Logs every CPU read fault on the 16 KiB page that holds the address, before and after
    rasterizer->ReadMemory: monotonic ns, the faulting host PC (Common::GetRip; map it to guest
    code with nm/atos on the game image), the fault address, stage (0 entry, 1 exit), the
    GPU-side flag and the handled result. Stage 1 minus stage 0 is the time the read blocked.
    """
    source = path.read_text(encoding="utf-8")
    if "UNCHARTED_TRACE_READPC" in source:
        return
    _add_include_once(path, "#include <chrono>\n", '#include "video_core/uncharted_fault_trace.h"\n')
    _replace_once(
        path,
        "    static bool GuestFaultSignalHandler(void* context, void* fault_address) {\n",
        r'''    // gow3 UNCHARTED_TRACE_READPC=<guest addr> (opt-in): see patch_uc_readpc_trace.
    static void UncTraceReadPc(void* context, VAddr addr, bool is_gpu_thread, int stage,
                               bool handled) {
        static const u64 watch_page = [] {
            const char* env = std::getenv("UNCHARTED_TRACE_READPC");
            if (!env || !*env) {
                return ~u64{0};
            }
            return static_cast<u64>(std::strtoull(env, nullptr, 0)) >> PM_PAGE_BITS;
        }();
        if (watch_page == ~u64{0} || (addr >> PM_PAGE_BITS) != watch_page) {
            return;
        }
        static std::atomic<u32> lines{0};
        if (lines.fetch_add(1, std::memory_order_relaxed) >= 4000) {
            return;
        }
        const auto ns = std::chrono::duration_cast<std::chrono::nanoseconds>(
                            std::chrono::steady_clock::now().time_since_epoch())
                            .count();
        std::fprintf(stderr,
                     "[uncharted-readpc] ns=%lld stage=%d pc=%p addr=%#llx gpu=%d handled=%d\n",
                     static_cast<long long>(ns), stage, Common::GetRip(context),
                     static_cast<unsigned long long>(addr), is_gpu_thread ? 1 : 0,
                     handled ? 1 : 0);
        std::fflush(stderr);
    }

    static bool GuestFaultSignalHandler(void* context, void* fault_address) {
''',
        "GuestFaultSignalHandler declaration (readpc)",
    )
    _replace_once(
        path,
        "            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);\n",
        "            UncTraceReadPc(context, addr, is_gpu_thread, 0, false);\n"
        "            handled = rasterizer->ReadMemory(addr, 8, is_gpu_thread);\n"
        "            UncTraceReadPc(context, addr, is_gpu_thread, 1, handled);\n",
        "ReadMemory call in fault handler (readpc)",
    )
    print("uncharted readpc trace applied")


def patch_growth_trace(gpu: Path) -> None:
    """Opt-in UNCHARTED_TRACE_GROWTH=1 (evidence only, zero cost off): every 10 s print the live
    sizes of the dense arenas, buffer arenas, texture images and image views, with the frame count.
    `gpu` is the gpu/ directory of the GoW3 GPU source copy. Idempotent."""
    marker = "UNCHARTED_TRACE_GROWTH"
    bc_h = gpu / "shadps4/video_core/buffer_cache/buffer_cache.h"
    tc_h = gpu / "shadps4/video_core/texture_cache/texture_cache.h"
    rs_cpp = gpu / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp"
    _patch_once_marked(
        bc_h, marker,
        "    static constexpr u64 MIN_BLOCK_SIZE = 16_KB;\n\npublic:\n",
        "    static constexpr u64 MIN_BLOCK_SIZE = 16_KB;\n\npublic:\n"
        "    /* UNCHARTED_TRACE_GROWTH (diagnostic, read-only) */\n"
        "    std::size_t GrowthDenseArenas() const { return dense_arenas.size(); }\n"
        "    std::size_t GrowthBufferArenas() const { return arenas.size(); }\n\n",
        "BufferCache public section",
    )
    _patch_once_marked(
        tc_h, marker,
        "\npublic:\n    enum class BindingType : u32 {",
        "\npublic:\n"
        "    /* UNCHARTED_TRACE_GROWTH (diagnostic, read-only) */\n"
        "    std::size_t GrowthImages() const { return slot_images.size(); }\n"
        "    std::size_t GrowthImageViews() const { return slot_image_views.size(); }\n\n"
        "    enum class BindingType : u32 {",
        "TextureCache public section",
    )
    _patch_once_marked(
        rs_cpp, marker,
        "    const u64 frame = Gow3Stats::gpu_frames.fetch_add(1, std::memory_order_relaxed) + 1;\n",
        "    const u64 frame = Gow3Stats::gpu_frames.fetch_add(1, std::memory_order_relaxed) + 1;\n"
        "    // UNCHARTED_TRACE_GROWTH=1 (opt-in, evidence only): every 10 s print the live sizes of\n"
        "    // the caches that can grow over a run, so a slowdown can be matched to growth.\n"
        "    {\n"
        "        static const bool growth_on = [] {\n"
        "            const char* value = std::getenv(\"UNCHARTED_TRACE_GROWTH\");\n"
        "            return value && value[0] == '1';\n"
        "        }();\n"
        "        static const auto growth_start = std::chrono::steady_clock::now();\n"
        "        static auto growth_next = growth_start;\n"
        "        const auto growth_now = std::chrono::steady_clock::now();\n"
        "        if (growth_on && growth_now >= growth_next) {\n"
        "            growth_next = growth_now + std::chrono::seconds(10);\n"
        "            std::printf(\"[growth] t=%.0fs frame=%llu dense_arenas=%zu buffer_arenas=%zu \"\n"
        "                        \"images=%zu image_views=%zu\\n\",\n"
        "                        std::chrono::duration<double>(growth_now - growth_start).count(),\n"
        "                        static_cast<unsigned long long>(frame),\n"
        "                        buffer_cache.GrowthDenseArenas(), buffer_cache.GrowthBufferArenas(),\n"
        "                        texture_cache.GrowthImages(), texture_cache.GrowthImageViews());\n"
        "            std::fflush(stdout);\n"
        "        }\n"
        "    }\n",
        "NoteFrameStart frame anchor",
    )
    text = rs_cpp.read_text(encoding="utf-8")
    if "#include <chrono>" not in text:
        _replace_once(rs_cpp, "#include <cstdlib>\n#include <cstdio>\n",
                      "#include <cstdlib>\n#include <cstdio>\n#include <chrono>\n",
                      "cstdio include in vk_rasterizer.cpp")
    print("uncharted growth trace applied")


def patch_passend_barrier_site(root: Path) -> None:
    """GOW3_PERF_DIAG pass-end census: key barrier-flush ends by the FlushBarriers caller.

    Standalone, not in main(). The census (Scheduler::EndRendering) already keys each end on its
    caller; FlushBarriers ended every pass from one site (vk_runtime.cpp:929). Passing the caller
    through makes the census name the barrier's origin. Diagnostic only: no behaviour change.
    """
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_runtime.h"
    source = renderer / "vk_runtime.cpp"
    if "void FlushBarriers(std::source_location caller" not in header.read_text(encoding="utf-8"):
        _add_include_once(header, "#include <source_location>\n", '#include "common/types.h"\n')
        _replace_once(header, "    void FlushBarriers();\n",
                      "    void FlushBarriers(std::source_location caller = std::source_location::current());\n",
                      "FlushBarriers declaration (passend)")
    if "void Runtime::FlushBarriers(std::source_location caller) {" not in source.read_text(encoding="utf-8"):
        _replace_once(source, "void Runtime::FlushBarriers() {\n",
                      "void Runtime::FlushBarriers(std::source_location caller) {\n",
                      "FlushBarriers definition (passend)")
        _replace_once(source, "    scheduler.EndRendering();\n    scheduler.Record([memory = memory_barrier,",
                      "    scheduler.EndRendering(caller);\n    scheduler.Record([memory = memory_barrier,",
                      "FlushBarriers pass end (passend)")
    print("passend barrier site applied")


PRESENT_TIMING_OLD = "        if (!swapchain.Present() && window.GetWidth() != 0 && window.GetHeight() != 0) {\n"
PRESENT_TIMING_NEW = r"""        // uncharted-arm (UNCHARTED_PRESENT_TIMING=1, default off): one stderr line per swapchain
        // present with CLOCK_MONOTONIC ms (same clock as the flip-rate lines) and how long Present blocked.
        static const bool present_timing = [] {
            const char* e = std::getenv("UNCHARTED_PRESENT_TIMING");
            return e && e[0] == '1';
        }();
        timespec pt0{}, pt1{};
        if (present_timing) clock_gettime(CLOCK_MONOTONIC, &pt0);
        const bool present_ok = swapchain.Present();
        if (present_timing) {
            clock_gettime(CLOCK_MONOTONIC, &pt1);
            static unsigned present_seq = 0;
            const long long dur_us = ((long long)(pt1.tv_sec - pt0.tv_sec) * 1000000000LL + (pt1.tv_nsec - pt0.tv_nsec)) / 1000;
            std::fprintf(stderr, "[present-timing] seq=%u game=%d reusing=%d mono_ms=%lld dur_us=%lld\n",
                         ++present_seq, is_game_frame ? 1 : 0, is_reusing_frame ? 1 : 0,
                         (long long)pt1.tv_sec * 1000 + pt1.tv_nsec / 1000000, dur_us);
        }
        if (!present_ok && window.GetWidth() != 0 && window.GetHeight() != 0) {
"""
INCLUDE_OLD = '#include "common/debug.h"\n'
INCLUDE_NEW = '#include <ctime>\n#include "common/debug.h"\n'
def patch_present_timing(root: Path) -> None:
    """Opt-in UNCHARTED_PRESENT_TIMING=1: stderr line per swapchain present (idempotent; off = no effect)."""
    presenter = root / "shadps4/video_core/renderer_vulkan/vk_presenter.cpp"
    _edit_once(presenter, INCLUDE_OLD, INCLUDE_NEW, "presenter include block")
    _edit_once(presenter, PRESENT_TIMING_OLD, PRESENT_TIMING_NEW, "Present swapchain call")


# Barrier diagnostics and narrowing (standalone, not in main()). Both are opt-in by env var.
BARRIER_TRACE_ANCHOR = (
    "    if (!dep_info.memoryBarrierCount && !dep_info.imageMemoryBarrierCount) {\n"
    "        return;\n"
    "    }\n"
)
BARRIER_TRACE_BLOCK = r"""
    // uncharted-arm (UNCHARTED_TRACE_BARRIER=1, default off): one stderr line per flush that
    // ends a pass: caller line, whether a buffer write is pending, and each pending image
    // transition as old>new layout (w/r = source access writes or only reads).
    static const bool trace_barriers = [] {
        const char* v = std::getenv("UNCHARTED_TRACE_BARRIER");
        return v && v[0] == '1';
    }();
    if (trace_barriers) {
        const auto layout_name = [](vk::ImageLayout l) -> const char* {
            switch (l) {
            case vk::ImageLayout::eUndefined: return "U";
            case vk::ImageLayout::eShaderReadOnlyOptimal: return "SRO";
            case vk::ImageLayout::eGeneral: return "GEN";
            case vk::ImageLayout::eColorAttachmentOptimal: return "CA";
            case vk::ImageLayout::eDepthAttachmentOptimal: return "DA";
            case vk::ImageLayout::eDepthReadOnlyOptimal: return "DRO";
            case vk::ImageLayout::eDepthStencilAttachmentOptimal: return "DSA";
            case vk::ImageLayout::eDepthStencilReadOnlyOptimal: return "DSRO";
            case vk::ImageLayout::eDepthReadOnlyStencilAttachmentOptimal: return "DROSA";
            case vk::ImageLayout::eAttachmentFeedbackLoopOptimalEXT: return "FB";
            case vk::ImageLayout::eTransferSrcOptimal: return "TS";
            case vk::ImageLayout::eTransferDstOptimal: return "TD";
            default: return "?";
            }
        };
        constexpr auto image_write_flags =
            vk::AccessFlagBits2::eTransferWrite | vk::AccessFlagBits2::eShaderWrite |
            vk::AccessFlagBits2::eColorAttachmentWrite |
            vk::AccessFlagBits2::eDepthStencilAttachmentWrite | vk::AccessFlagBits2::eMemoryWrite;
        std::string kinds;
        for (const auto& b : image_barriers) {
            kinds += layout_name(b.oldLayout);
            kinds += '>';
            kinds += layout_name(b.newLayout);
            kinds += static_cast<bool>(b.srcAccessMask & image_write_flags) ? "w," : "r,";
        }
        std::fprintf(stderr, "[barrier-trace] line=%u mem=%d imgs=%zu kinds=%s\n",
                     caller.line(), static_cast<bool>(memory_barrier.srcStageMask) ? 1 : 0,
                     image_barriers.size(), kinds.c_str());
    }
"""


def patch_barrier_trace(root: Path) -> None:
    """Opt-in UNCHARTED_TRACE_BARRIER=1: one stderr line per pass-ending barrier flush (diagnostic)."""
    source = root / "shadps4/video_core/renderer_vulkan/vk_runtime.cpp"
    _edit_once(source, BARRIER_TRACE_ANCHOR, BARRIER_TRACE_ANCHOR + BARRIER_TRACE_BLOCK,
               "FlushBarriers early return (barrier trace)")
    print("barrier trace applied")


BARRIER_NARROW_HELPERS = r"""namespace {
// uncharted-arm barrier narrowing (UNCHARTED_BARRIER_NARROW=1, default off).
//
// FlushBarriers ends the open render pass so its barriers are recorded outside dynamic
// rendering. Hazard argument for the narrowed path (only the draw-path flush passes
// may_stay_open):
//  - a memory-only barrier (pending buffer writes, AccessBuffer) is an execution and memory
//    dependency between commands. It is recorded at its command position: after every draw
//    already recorded in the pass, before the draw that needed it. srcStage/srcAccess are
//    unchanged, dstStage stays eAllCommands. No hazard is dropped; only the pass split goes.
//  - an image transition is recorded in the pass only when its old layout is Undefined,
//    ShaderReadOnly or a transfer layout. Those images are never attachments of the open pass
//    (attachments hold their attachment layouts, General and feedback layouts included, while
//    rendering), so a layout change does not touch an attachment in use. Any other old layout
//    (render target or depth written by the open pass, General, feedback) keeps the split, so
//    a sampled render target still ends the pass before it is read.
//  - the draw's own render-target transitions have attachment new layouts and are queued only
//    on a layout change; they reach this path only when the pass is not continuing, and then
//    the old pass is ended by BeginRendering just after the barrier.
bool BarrierNarrowEnabled() {
    static const bool enabled = [] {
        const char* v = std::getenv("UNCHARTED_BARRIER_NARROW");
        return v && v[0] == '1';
    }();
    return enabled;
}

bool ImageBarriersKeepPassOpen(const VideoCore::Image::Barriers& barriers) {
    for (const auto& b : barriers) {
        switch (b.oldLayout) {
        case vk::ImageLayout::eUndefined:
        case vk::ImageLayout::eShaderReadOnlyOptimal:
        case vk::ImageLayout::eTransferSrcOptimal:
        case vk::ImageLayout::eTransferDstOptimal:
            break;
        default:
            return false;
        }
    }
    return true;
}
} // namespace

"""
BARRIER_NARROW_END = r"""    // uncharted-arm (UNCHARTED_BARRIER_NARROW=1): the draw-path flush keeps the pass open when
    // every pending image barrier is safe in-pass (see BarrierNarrowEnabled above).
    if (!(may_stay_open && BarrierNarrowEnabled() && ImageBarriersKeepPassOpen(image_barriers))) {
        scheduler.EndRendering(caller);
    }
"""


def patch_barrier_narrow(root: Path) -> None:
    """Opt-in UNCHARTED_BARRIER_NARROW=1: draw-path barrier flush keeps the pass open when safe."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    header = renderer / "vk_runtime.h"
    source = renderer / "vk_runtime.cpp"
    raster = renderer / "vk_rasterizer.cpp"
    _edit_once(header,
               "    void FlushBarriers(std::source_location caller = std::source_location::current());\n",
               "    void FlushBarriers(std::source_location caller = std::source_location::current(),\n"
               "                       bool may_stay_open = false);\n",
               "FlushBarriers declaration (barrier narrow)")
    _edit_once(source, "void Runtime::FlushBarriers(std::source_location caller) {\n",
               BARRIER_NARROW_HELPERS + "void Runtime::FlushBarriers(std::source_location caller, bool may_stay_open) {\n",
               "FlushBarriers definition (barrier narrow)")
    _edit_once(source,
               "    scheduler.EndRendering(caller);\n    scheduler.Record([memory = memory_barrier,",
               BARRIER_NARROW_END + "    scheduler.Record([memory = memory_barrier,",
               "FlushBarriers pass end (barrier narrow)")
    # The same flush text also appears in the indirect-draw path (line ~2105): anchor on the
    # EmitVertexBuffers/EmitIndexBuffer lines that only DrawRecord has above it.
    _edit_once(raster,
               "    EmitVertexBuffers();\n    if (is_indexed) {\n        EmitIndexBuffer();\n    }\n\n"
               "    if (needs_barrier) {\n        runtime.FlushBarriers();\n    }\n\n    // gow3: screen-space",
               "    EmitVertexBuffers();\n    if (is_indexed) {\n        EmitIndexBuffer();\n    }\n\n"
               "    if (needs_barrier) {\n        runtime.FlushBarriers(std::source_location::current(), true);\n    }\n\n    // gow3: screen-space",
               "draw-path barrier flush (barrier narrow)")
    print("barrier narrow applied")


BARRIER_ATTACH_HEADER_ANCHOR = (
    "    [[nodiscard]] bool IsRenderingWith(const RenderState& state) const {\n"
    "        return is_rendering && RenderStateContinues(state);\n"
    "    }\n"
)
BARRIER_ATTACH_HEADER_NEW = BARRIER_ATTACH_HEADER_ANCHOR + r"""
    /// gow3 (UNCHARTED_BARRIER_NARROW=1): whether the open rendering scope has `view` as an attachment.
    [[nodiscard]] bool RenderingAttaches(vk::ImageView view) const {
        if (!is_rendering) {
            return false;
        }
        for (u32 i = 0; i < render_state.num_color_attachments; ++i) {
            if (render_state.color_attachments[i].image_view == view) {
                return true;
            }
        }
        return render_state.depth_stencil_attachment.image_view == view;
    }
"""
BARRIER_NATIVE_HEADER_ANCHOR = (
    "    void BeforeImageAccess() {\n"
    "        if (image_access_hook) {\n"
    "            image_access_hook(image_access_context);\n"
    "        }\n"
    "    }\n"
)
BARRIER_NATIVE_HEADER_NEW = BARRIER_NATIVE_HEADER_ANCHOR + r"""
    /// gow3 (UNCHARTED_BARRIER_NARROW=1): the scene bookkeeping of Transit, without a barrier.
    void NativeAccessOnly(VideoCore::Image& image, vk::AccessFlags2 dst_access);
"""
# SceneTargets is incomplete in the header, so the body lives in vk_runtime.cpp.
BARRIER_NATIVE_CPP_ANCHOR = "bool Runtime::Transit(VideoCore::Image* image, vk::ImageLayout dst_layout,\n"
BARRIER_NATIVE_CPP_NEW = r"""void Runtime::NativeAccessOnly(VideoCore::Image& image, vk::AccessFlags2 dst_access) {
    BeforeImageAccess();
    if (scene_targets) {
        scene_targets->NativeAccess(image, dst_access);
    }
}

""" + BARRIER_NATIVE_CPP_ANCHOR
BARRIER_BEGIN_TOP_OLD = (
    "RenderState Rasterizer::BeginRenderingFull(const GraphicsPipeline* pipeline) {\n"
    "    attachment_feedback_loop = false;\n"
)
BARRIER_BEGIN_TOP_NEW = BARRIER_BEGIN_TOP_OLD + r"""    // uncharted-arm (UNCHARTED_BARRIER_NARROW=1, default off): a color or depth attachment that
    // the open rendering scope already has, in the same layout, is not transitioned here. Its
    // Transit would only add a write-after-write barrier, which ends the pass. The transition is
    // queued at the end of this function if the scope does not continue with this draw's state.
    struct SamePassTransit {
        VideoCore::Image* image;
        vk::ImageLayout layout;
        vk::PipelineStageFlags2 stage;
        vk::AccessFlags2 access;
        std::optional<VideoCore::SubresourceRange> range;
    };
    std::vector<SamePassTransit> same_pass_transits;
    static const bool narrow_same_pass = [] {
        const char* v = std::getenv("UNCHARTED_BARRIER_NARROW");
        return v && v[0] == '1';
    }();
"""
BARRIER_COLOR_OLD = (
    "        } else {\n"
    "            needs_barrier |= runtime.Transit(image, vk::ImageLayout::eColorAttachmentOptimal,\n"
    "                                             vk::PipelineStageFlagBits2::eColorAttachmentOutput,\n"
    "                                             vk::AccessFlagBits2::eColorAttachmentWrite |\n"
    "                                                 vk::AccessFlagBits2::eColorAttachmentRead,\n"
    "                                             desc.view_info.range);\n"
    "        }\n"
)
BARRIER_COLOR_NEW = (
    "        } else if (narrow_same_pass && scheduler.RenderingAttaches(*image_view.image_view) &&\n"
    "                   image->backing->state.layout == vk::ImageLayout::eColorAttachmentOptimal) {\n"
    "            // Same layout, already an attachment of the open scope: see the end of this function.\n"
    "            runtime.NativeAccessOnly(*image, vk::AccessFlagBits2::eColorAttachmentWrite |\n"
    "                                                 vk::AccessFlagBits2::eColorAttachmentRead);\n"
    "            same_pass_transits.push_back({image, vk::ImageLayout::eColorAttachmentOptimal,\n"
    "                                          vk::PipelineStageFlagBits2::eColorAttachmentOutput,\n"
    "                                          vk::AccessFlagBits2::eColorAttachmentWrite |\n"
    "                                              vk::AccessFlagBits2::eColorAttachmentRead,\n"
    "                                          desc.view_info.range});\n"
    "        } else {\n"
    "            needs_barrier |= runtime.Transit(image, vk::ImageLayout::eColorAttachmentOptimal,\n"
    "                                             vk::PipelineStageFlagBits2::eColorAttachmentOutput,\n"
    "                                             vk::AccessFlagBits2::eColorAttachmentWrite |\n"
    "                                                 vk::AccessFlagBits2::eColorAttachmentRead,\n"
    "                                             desc.view_info.range);\n"
    "        }\n"
)
BARRIER_DEPTH_OLD = (
    "        if (!reduced) needs_barrier |= runtime.Transit(&image, new_layout,\n"
    "                                         vk::PipelineStageFlagBits2::eEarlyFragmentTests |\n"
    "                                             vk::PipelineStageFlagBits2::eLateFragmentTests,\n"
    "                                         vk::AccessFlagBits2::eDepthStencilAttachmentWrite |\n"
    "                                             vk::AccessFlagBits2::eDepthStencilAttachmentRead,\n"
    "                                         desc.view_info.range);\n"
)
BARRIER_DEPTH_NEW = (
    "        if (!reduced && narrow_same_pass && scheduler.RenderingAttaches(*image_view.image_view) &&\n"
    "            image.backing->state.layout == new_layout) {\n"
    "            runtime.NativeAccessOnly(image, vk::AccessFlagBits2::eDepthStencilAttachmentWrite |\n"
    "                                                vk::AccessFlagBits2::eDepthStencilAttachmentRead);\n"
    "            same_pass_transits.push_back({&image, new_layout,\n"
    "                                          vk::PipelineStageFlagBits2::eEarlyFragmentTests |\n"
    "                                              vk::PipelineStageFlagBits2::eLateFragmentTests,\n"
    "                                          vk::AccessFlagBits2::eDepthStencilAttachmentWrite |\n"
    "                                              vk::AccessFlagBits2::eDepthStencilAttachmentRead,\n"
    "                                          desc.view_info.range});\n"
    "        } else if (!reduced) needs_barrier |= runtime.Transit(&image, new_layout,\n"
    "                                         vk::PipelineStageFlagBits2::eEarlyFragmentTests |\n"
    "                                             vk::PipelineStageFlagBits2::eLateFragmentTests,\n"
    "                                         vk::AccessFlagBits2::eDepthStencilAttachmentWrite |\n"
    "                                             vk::AccessFlagBits2::eDepthStencilAttachmentRead,\n"
    "                                         desc.view_info.range);\n"
)
BARRIER_END_OLD = (
    "    if (key.motion_vectors) {\n"
    "        object_motion->Attach(state, state.width, state.height);\n"
    "    }\n"
    "    return state;\n"
    "}\n"
)
BARRIER_END_NEW = (
    "    if (key.motion_vectors) {\n"
    "        object_motion->Attach(state, state.width, state.height);\n"
    "    }\n"
    "    // uncharted-arm (UNCHARTED_BARRIER_NARROW=1): hazard argument for the skipped transitions.\n"
    "    // Continuing the open scope with this state keeps every attachment in its layout, so the\n"
    "    // only ordering left is the attachment write ordering inside one rendering scope, which\n"
    "    // Vulkan keeps in primitive (API) order per sample; the barrier only ended the scope.\n"
    "    // Not continuing: the scope ends in BeginRendering, so the transition is queued as before,\n"
    "    // between the two scopes. Shader reads of these images are not affected: a sampled\n"
    "    // attachment still transitions to a read layout, which ends the pass.\n"
    "    if (!same_pass_transits.empty() && !scheduler.IsRenderingWith(state)) {\n"
    "        for (const auto& t : same_pass_transits) {\n"
    "            needs_barrier |= runtime.Transit(t.image, t.layout, t.stage, t.access, t.range);\n"
    "        }\n"
    "    }\n"
    "    return state;\n"
    "}\n"
)


def patch_barrier_narrow_attach(root: Path) -> None:
    """Opt-in UNCHARTED_BARRIER_NARROW=1 (part 2): same-layout attachment transitions inside an
    open, continuing rendering scope are not queued. Standalone; idempotent."""
    renderer = root / "shadps4/video_core/renderer_vulkan"
    _edit_once(renderer / "vk_scheduler.h", BARRIER_ATTACH_HEADER_ANCHOR, BARRIER_ATTACH_HEADER_NEW,
               "Scheduler::IsRenderingWith (attach narrow)")
    _edit_once(renderer / "vk_runtime.h", BARRIER_NATIVE_HEADER_ANCHOR, BARRIER_NATIVE_HEADER_NEW,
               "Runtime::BeforeImageAccess (attach narrow)")
    _edit_once(renderer / "vk_runtime.cpp", BARRIER_NATIVE_CPP_ANCHOR, BARRIER_NATIVE_CPP_NEW,
               "Runtime::Transit definition (attach narrow)")
    raster = renderer / "vk_rasterizer.cpp"
    _edit_once(raster, BARRIER_BEGIN_TOP_OLD, BARRIER_BEGIN_TOP_NEW, "BeginRenderingFull top (attach narrow)")
    _edit_once(raster, BARRIER_COLOR_OLD, BARRIER_COLOR_NEW, "color attachment transit (attach narrow)")
    _edit_once(raster, BARRIER_DEPTH_OLD, BARRIER_DEPTH_NEW, "depth attachment transit (attach narrow)")
    _edit_once(raster, BARRIER_END_OLD, BARRIER_END_NEW, "BeginRenderingFull end (attach narrow)")
    print("barrier narrow attachment part applied")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="isolated GoW3 GPU source copy")
    args = parser.parse_args()
    patch_uncharted_dma_trace(args.root)
    patch_fault_trace_header(args.root)
    patch_fault_trace_page_manager(args.root / "shadps4/video_core/page_manager.cpp")
    patch_fault_trace_readback(args.root)
    patch_readback_overlap_tracker_page(args.root)
    patch_flip_slot_trace(args.root)
    patch_present_timing(args.root)
    patch_info_nested_srt(args.root / "shadps4/shader_recompiler/info.h")
    cache = args.root / "shadps4/video_core/renderer_vulkan/vk_pipeline_cache.cpp"
    emitter = args.root / "shadps4/shader_recompiler/backend/spirv/emit_spirv_context_get_set.cpp"
    recompiler = args.root / "shadps4/shader_recompiler/recompiler.cpp"
    compute_pipeline = args.root / "shadps4/video_core/renderer_vulkan/vk_compute_pipeline.cpp"
    resource_patching = args.root / "shadps4/shader_recompiler/ir/passes/resource_patching_pass.cpp"
    ir_program = args.root / "shadps4/shader_recompiler/ir/program.cpp"
    patch_keyboard_bridge(args.root / "shim/window.cpp")
    patch_regmem_wait_trace(args.root / "shadps4/video_core/amdgpu/liverpool.cpp")
    patch_submit_result_trace(args.root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp")
    patch_gpu_submit_progress_trace(args.root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp")
    patch_gpu_wait_site_trace(args.root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp")
    patch_dense_arena_migration_trace(args.root / "shadps4/video_core/buffer_cache/buffer_cache.cpp")
    patch_compute_bind_buffer_trace(args.root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp")
    patch_semaphore_wait_trace(args.root / "shadps4/video_core/renderer_vulkan/vk_semaphore.cpp")
    patch_submit_wait_log(args.root / "shadps4/video_core/renderer_vulkan/vk_scheduler.cpp")
    patch_submit_wait_stages(args.root)
    patch_present_wait_switch(args.root)
    patch_fault_signal_unblock(args.root / "shim/gow3gpu.cpp")
    patch_semaphore_device_loss(args.root / "shadps4/video_core/renderer_vulkan/vk_semaphore.cpp")
    patch_dense_arena_retire(args.root / "shadps4/video_core/buffer_cache/buffer_cache.cpp")
    patch_dma_sync_trace(args.root / "shadps4/video_core/buffer_cache/buffer_cache.cpp")
    patch_regmem_clock_sampling(args.root / "shadps4/video_core/amdgpu/liverpool.cpp")
    patch_texture_readback_outside_lock(
        args.root / "shadps4/video_core/texture_cache/texture_cache.cpp",
        args.root / "shadps4/video_core/texture_cache/texture_cache.h",
    )
    patch_eop_source_channel(args.root)
    patch_tick_work_trace(args.root)
    patch_tick_work_submit_records(args.root)
    patch_failed_submit_release(args.root)
    patch_skip_cs(args.root)
    # Keep after patch_skip_cs: its dispatch gate follows the line patch_workgroup_split_dispatch replaces.
    patch_workgroup_split_analysis(args.root)
    patch_workgroup_split_spirv(args.root)
    patch_workgroup_split_pipeline(args.root)
    patch_direct_memory_shader_cache_version(args.root)
    patch_dynamic_bda_reads(args.root)
    patch_bda_switches(args.root)
    patch_arm64_srt_dependency_order(args.root)
    patch_cs_table_trace(args.root)
    patch_u2_dynamic_srt_probe(args.root)
    patch_u2_dynamic_srt_trace(args.root)
    patch_draw_trace(args.root)
    patch_debug_no_depth(args.root)
    patch_debug_magenta_and_vs(args.root)
    patch_draw_trace_blend_vs_ud(args.root)
    patch_draw_trace_min_index(args.root)
    patch_draw_trace_vs_filter(args.root)
    patch_draw_trace_max(args.root)
    patch_debug_fill_target(args.root)
    patch_compute_full_barrier(args.root)
    patch_draw_trace_ps_counts(args.root)
    patch_draw_trace_depth_func(args.root)
    patch_debug_equal_as_lequal(args.root)
    patch_draw_trace_zrange(args.root)
    patch_debug_vs_fullscreen(args.root)
    patch_debug_vs_fullscreen_cache(args.root)
    patch_debug_vs_rawpos(args.root)
    patch_draw_trace_udfull(args.root)
    patch_draw_trace_matrix_mem(args.root)
    patch_buffer_range_trace(args.root)
    patch_debug_skip_ps_and_stencil(args.root)
    patch_frame_capture_at_flip(args.root)
    patch_debug_draw_flat_ir(args.root)
    patch_debug_draw_flat_list(args.root)
    patch_debug_draw_flat_all(args.root)
    patch_debug_flat_all_skip(args.root)
    patch_draw_trace_clear_images(args.root)
    patch_bda_fault_trace(args.root)
    patch_workgroup_split_dispatch(args.root / "shadps4/video_core/renderer_vulkan/vk_rasterizer.cpp")
    patch_cs_input_trace(args.root)
    patch_copy_failure_publishes_zeros(args.root)
    patch_dense_prebind(args.root)
    patch_download_failure_keeps_dirty(args.root)
    patch_copy_overlap_check(args.root / "shadps4/video_core/renderer_vulkan/vk_runtime.cpp")
    patch_label_write_trace(args.root)
    patch_label_watch(args.root)
    patch_gnm_completion_counters(args.root)
    patch_page_manager_host_granularity(args.root / "shadps4/video_core/page_manager.cpp")
    patch_fault_repeat_guard(args.root / "shadps4/video_core/page_manager.cpp")
    cache_text = cache.read_text(encoding="utf-8")
    emitter_text = emitter.read_text(encoding="utf-8")
    recompiler_text = recompiler.read_text(encoding="utf-8")
    compute_text = compute_pipeline.read_text(encoding="utf-8")
    resource_text = resource_patching.read_text(encoding="utf-8")
    if IMAGE_MERGE_NEW not in resource_text:
        if resource_text.count(IMAGE_MERGE_OLD) != 1:
            raise SystemExit(f"could not find image-resource deduplication predicate in {resource_patching}")
        resource_text = resource_text.replace(IMAGE_MERGE_OLD, IMAGE_MERGE_NEW, 1)
        resource_patching.write_text(resource_text, encoding="utf-8")
    flatten_pass = args.root / "shadps4/shader_recompiler/ir/passes/flatten_extended_userdata_pass.cpp"
    flatten_text = flatten_pass.read_text(encoding="utf-8")
    if ARM64_FLATTEN_HELPER not in flatten_text:
        if flatten_text.count(ARM64_FLATTEN_MARKER) != 1:
            raise SystemExit(f"could not find ARM64 flattening pass in {flatten_pass}")
        flatten_text = flatten_text.replace(ARM64_FLATTEN_MARKER, ARM64_FLATTEN_HELPER, 1)
    # patch_arm64_srt_dependency_order replaces the whole scan loop ("flatten_read" marks it).
    if ARM64_FLATTEN_CONDITION_NEW not in flatten_text and "flatten_read" not in flatten_text:
        if flatten_text.count(ARM64_FLATTEN_CONDITION_OLD) != 1:
            raise SystemExit(f"could not find simple ARM64 SRT-read matcher in {flatten_pass}")
        flatten_text = flatten_text.replace(
            ARM64_FLATTEN_CONDITION_OLD, ARM64_FLATTEN_CONDITION_NEW, 1
        )
    if ARM64_FLATTEN_PTR_DECL in flatten_text:
        flatten_text = flatten_text.replace(ARM64_FLATTEN_PTR_DECL, "", 1)
    if ARM64_FLAT_READ_NEW not in flatten_text:
        if flatten_text.count(ARM64_FLAT_READ_OLD) != 1:
            raise SystemExit(f"could not find ARM64 flat-buffer read record in {flatten_pass}")
        flatten_text = flatten_text.replace(ARM64_FLAT_READ_OLD, ARM64_FLAT_READ_NEW, 1)
    flatten_pass.write_text(flatten_text, encoding="utf-8")
    ir_program_text = ir_program.read_text(encoding="utf-8")
    if IR_DUMP_GUARD_NEW not in ir_program_text:
        if ir_program_text.count(IR_DUMP_GUARD_OLD) != 1:
            raise SystemExit(f"could not find IR dump guard in {ir_program}")
        ir_program_text = ir_program_text.replace(IR_DUMP_GUARD_OLD, IR_DUMP_GUARD_NEW, 1)
        if "#include <cstdlib>" not in ir_program_text:
            include_marker = "#include <map>\n"
            if ir_program_text.count(include_marker) != 1:
                raise SystemExit(f"could not find standard include block in {ir_program}")
            ir_program_text = ir_program_text.replace(include_marker, include_marker + "#include <cstdlib>\n", 1)
        ir_program.write_text(ir_program_text, encoding="utf-8")
    helper_marker = "using Shader::SwStage;\n"
    if TRACE_HELPER not in cache_text:
        if cache_text.count(helper_marker) != 1:
            raise SystemExit(f"could not find shader-stage aliases in {cache}")
        cache_text = cache_text.replace(helper_marker, helper_marker + "\n" + TRACE_HELPER, 1)
    compile_module_marker = '''    const auto ir_program = Shader::TranslateProgram(code, pools, info, runtime_info, profile);
'''
    compile_module_trace = COMPILE_MODULE_TRACE + compile_module_marker + '''    if (uncharted_trace_srt_shader(info)) {
        std::fprintf(stderr,
                     "[uncharted-arm] SRT compile: after TranslateProgram unresolved=%d dma=%d\\n",
                     info.flat_user_data_unresolved, info.uses_dma);
        std::fflush(stderr);
        std::fputs("[uncharted-arm] SRT compile: before EmitSPIRV\\n", stderr);
        std::fflush(stderr);
    }
'''
    if compile_module_trace not in cache_text:
        if cache_text.count(compile_module_marker) != 1:
            raise SystemExit(f"could not find synchronous CompileModule translation point in {cache}")
        cache_text = cache_text.replace(compile_module_marker, compile_module_trace, 1)
    emit_marker = '''    auto spv = Shader::Backend::SPIRV::EmitSPIRV(profile, runtime_info, ir_program, binding);
'''
    emit_trace = emit_marker + '''    if (uncharted_trace_srt_shader(info)) {
        std::fprintf(stderr, "[uncharted-arm] SRT compile: after EmitSPIRV words=%zu\\n",
                     spv.size());
        std::fflush(stderr);
        const char* dump_path = std::getenv("UNCHARTED_SRT_SPV_DUMP");
        if (dump_path && *dump_path) {
            std::ofstream dump(dump_path, std::ios::binary | std::ios::trunc);
            dump.write(reinterpret_cast<const char*>(spv.data()),
                       static_cast<std::streamsize>(spv.size() * sizeof(u32)));
            dump.flush();
            std::fprintf(stderr,
                         "[uncharted-arm] SRT compile: SPIR-V dump path=%s bytes=%zu ok=%d\\n",
                         dump_path, spv.size() * sizeof(u32), dump.good());
            std::fflush(stderr);
        }
        std::fputs("[uncharted-arm] SRT compile: before CompileSPV\\n", stderr);
        std::fflush(stderr);
    }
'''
    if emit_trace not in cache_text:
        if cache_text.count(emit_marker) != 1:
            raise SystemExit(f"could not find synchronous CompileModule SPIR-V point in {cache}")
        cache_text = cache_text.replace(emit_marker, emit_trace, 1)
    module_marker = '''        module = CompileSPV(spv, instance.GetDevice());
'''
    module_trace = module_marker + '''        if (uncharted_trace_srt_shader(info)) {
            std::fputs("[uncharted-arm] SRT compile: CompileSPV completed\\n", stderr);
            std::fflush(stderr);
        }
'''
    if module_trace not in cache_text:
        if cache_text.count(module_marker) != 1:
            raise SystemExit(f"could not find synchronous CompileSPV call in {cache}")
        cache_text = cache_text.replace(module_marker, module_trace, 1)
    if NEW in cache_text:
        pass
    elif cache_text.count(OLD) == 1:
        cache_text = cache_text.replace(OLD, NEW, 1)
    else:
        raise SystemExit(f"expected one ARM64 SRT rejection guard in {cache}")
    translated_marker = '''        build->ir.emplace(Shader::TranslateProgram(build->code, *build->pools, build->info,
                                                   build->runtime, profile));
'''
    translated_trace = translated_marker + '''        if (uncharted_trace_srt_shader(build->info)) {
            std::fprintf(stderr,
                         "[uncharted-arm] SRT trace: TranslateProgram unresolved=%d direct-memory=%d\\n",
                         build->info.flat_user_data_unresolved,
                         EmulatorSettings.IsDirectMemoryAccessEnabled());
            std::fflush(stderr);
        }
'''
    if translated_trace not in cache_text:
        if cache_text.count(translated_marker) != 1:
            raise SystemExit(f"could not find TranslateProgram capture point in {cache}")
        cache_text = cache_text.replace(translated_marker, translated_trace, 1)
    captured_marker = '''        build->fetch.Capture(build->info);
        return true;
'''
    captured_trace = '''        build->fetch.Capture(build->info);
        if (uncharted_trace_srt_shader(build->info)) {
            std::fputs("[uncharted-arm] SRT trace: guest-data capture completed\\n", stderr);
            std::fflush(stderr);
        }
        return true;
'''
    if captured_trace not in cache_text:
        if cache_text.count(captured_marker) != 1:
            raise SystemExit(f"could not find guest-data capture completion point in {cache}")
        cache_text = cache_text.replace(captured_marker, captured_trace, 1)
    poll_marker = "    if (!capture_job.Poll()) {\n"
    poll_trace = '''    const auto capture_result = capture_job.Poll();
    if (uncharted_trace_srt_shader(build->info)) {
        std::fprintf(stderr,
                     "[uncharted-arm] SRT trace: capture result=%d error=%s\\n",
                     capture_result.has_value(), capture_job.Error().c_str());
        std::fflush(stderr);
    }
    if (!capture_result) {
'''
    if poll_trace not in cache_text:
        if cache_text.count(poll_marker) != 1:
            raise SystemExit(f"could not find shader capture result point in {cache}")
        cache_text = cache_text.replace(poll_marker, poll_trace, 1)
    spirv_marker = '''        auto spv = Shader::Backend::SPIRV::EmitSPIRV(profile, build->runtime, *build->ir,
                                                    build->binding);
'''
    spirv_trace = '''        if (uncharted_trace_srt_shader(build->info)) {
            std::fputs("[uncharted-arm] SRT trace: SPIR-V emission started\\n", stderr);
            std::fflush(stderr);
        }
''' + spirv_marker + '''        if (uncharted_trace_srt_shader(build->info)) {
            std::fprintf(stderr, "[uncharted-arm] SRT trace: SPIR-V emission completed bytes=%zu\\n",
                         spv.size() * sizeof(u32));
            std::fflush(stderr);
        }
'''
    if spirv_trace not in cache_text:
        if cache_text.count(spirv_marker) != 1:
            raise SystemExit(f"could not find SPIR-V emission point in {cache}")
        cache_text = cache_text.replace(spirv_marker, spirv_trace, 1)
    compile_marker = '''        build->module = CompileSPV(patch && EmulatorSettings.IsPatchShaders() ? *patch : spv,
                                    instance.GetDevice());
'''
    compile_trace = '''        if (uncharted_trace_srt_shader(build->info)) {
            std::fputs("[uncharted-arm] SRT trace: Vulkan shader compilation started\\n", stderr);
            std::fflush(stderr);
        }
''' + compile_marker + '''        if (uncharted_trace_srt_shader(build->info)) {
            std::fputs("[uncharted-arm] SRT trace: Vulkan shader compilation completed\\n", stderr);
            std::fflush(stderr);
        }
'''
    if compile_trace not in cache_text:
        if cache_text.count(compile_marker) != 1:
            raise SystemExit(f"could not find Vulkan shader compilation point in {cache}")
        cache_text = cache_text.replace(compile_marker, compile_trace, 1)
    cache.write_text(cache_text, encoding="utf-8")
    if "#include <cstdio>" not in recompiler_text:
        include_marker = '#include "common/logging/classes.h"'
        if recompiler_text.count(include_marker) != 1:
            raise SystemExit(f"could not find standard include point in {recompiler}")
        recompiler_text = recompiler_text.replace(
            include_marker, "#include <cstdio>\n#include <cstdlib>\n\n" + include_marker, 1
        )
    function_marker = '''IR::Program TranslateProgram(const std::span<const u32>& code, Pools& pools, Info& info,
                             RuntimeInfo& runtime_info, const Profile& profile) {
'''
    if RECOMP_TRACE not in recompiler_text:
        if recompiler_text.count(function_marker) != 1:
            raise SystemExit(f"could not find TranslateProgram declaration in {recompiler}")
        recompiler_text = recompiler_text.replace(function_marker, function_marker + RECOMP_TRACE, 1)
    collect_marker = "    Shader::Optimization::CollectShaderInfoPass(program, profile);\n"
    collect_trace = collect_marker + '    trace_srt("after shader-info collection");\n'
    if collect_trace not in recompiler_text:
        if recompiler_text.count(collect_marker) != 1:
            raise SystemExit(f"could not find shader-info collection point in {recompiler}")
        recompiler_text = recompiler_text.replace(collect_marker, collect_trace, 1)
    dump_marker = "    Shader::IR::DumpProgram(program, info);\n"
    dump_trace = dump_marker + '    trace_srt("after final IR dump");\n'
    if dump_trace not in recompiler_text:
        if recompiler_text.count(dump_marker) != 1:
            raise SystemExit(f"could not find final IR dump point in {recompiler}")
        recompiler_text = recompiler_text.replace(dump_marker, dump_trace, 1)
    recompiler.write_text(recompiler_text, encoding="utf-8")
    if "#include <cstdio>" not in compute_text:
        include_marker = "#include <boost/container/small_vector.hpp>"
        if compute_text.count(include_marker) != 1:
            raise SystemExit(f"could not find standard include point in {compute_pipeline}")
        compute_text = compute_text.replace(
            include_marker,
            "#include <cstdio>\n#include <cstdlib>\n\n" + include_marker,
            1,
        )
    pipeline_assert = '''    ASSERT_MSG(pipeline_result == vk::Result::eSuccess, "Failed to create compute pipeline: {}",
               vk::to_string(pipeline_result));
'''
    pipeline_start = '''    const auto debug_str = GetDebugString();
'''
    pipeline_trace_start = pipeline_start + '''    const bool trace_srt = std::getenv("UNCHARTED_TRACE_SRT") &&
                           info->pgm_hash == 0x43b8ee5e;
    const auto trace_compute_pipeline = [trace_srt](const char* phase) {
        if (trace_srt) {
            std::fprintf(stderr, "[uncharted-arm] compute pipeline: %s\\n", phase);
            std::fflush(stderr);
        }
    };
    trace_compute_pipeline("constructor entered");
'''
    if pipeline_trace_start not in compute_text:
        if compute_text.count(pipeline_start) != 1:
            raise SystemExit(f"could not find compute-pipeline constructor trace point in {compute_pipeline}")
        compute_text = compute_text.replace(pipeline_start, pipeline_trace_start, 1)
    layout_marker = '''    auto [descriptor_set_result, descriptor_set] =
        device.createDescriptorSetLayoutUnique(desc_layout_ci);
'''
    layout_trace = '''    trace_compute_pipeline("before descriptor-set layout creation");
''' + layout_marker + '''    trace_compute_pipeline("after descriptor-set layout creation");
'''
    if layout_trace not in compute_text:
        if compute_text.count(layout_marker) != 1:
            raise SystemExit(f"could not find descriptor-set layout creation point in {compute_pipeline}")
        compute_text = compute_text.replace(layout_marker, layout_trace, 1)
    pipeline_layout_marker = '''    auto [layout_result, layout] = instance.GetDevice().createPipelineLayoutUnique(layout_info);
'''
    pipeline_layout_trace = '''    trace_compute_pipeline("before pipeline-layout creation");
''' + pipeline_layout_marker + '''    trace_compute_pipeline("after pipeline-layout creation");
'''
    if pipeline_layout_trace not in compute_text:
        if compute_text.count(pipeline_layout_marker) != 1:
            raise SystemExit(f"could not find pipeline-layout creation point in {compute_pipeline}")
        compute_text = compute_text.replace(pipeline_layout_marker, pipeline_layout_trace, 1)
    compute_create_marker = '''    auto [pipeline_result, pipe] =
        instance.GetDevice().createComputePipelineUnique(pipeline_cache, compute_pipeline_ci);
'''
    compute_create_trace = '''    trace_compute_pipeline("before vkCreateComputePipelines");
''' + compute_create_marker + '''    trace_compute_pipeline("after vkCreateComputePipelines");
'''
    if compute_create_trace not in compute_text:
        if compute_text.count(compute_create_marker) != 1:
            raise SystemExit(f"could not find vkCreateComputePipelines point in {compute_pipeline}")
        compute_text = compute_text.replace(compute_create_marker, compute_create_trace, 1)
    pipeline_diagnostic = '''    if (pipeline_result != vk::Result::eSuccess) {
        const char* trace = std::getenv("UNCHARTED_TRACE_SRT");
        if (trace && *trace) {
            std::fprintf(stderr,
                         "[uncharted-arm] compute pipeline failure: shader=0x%llx result=%d (%s) "
                         "unresolved-srt=%d dma=%d buffers=%zu images=%zu samplers=%zu\\n",
                         static_cast<unsigned long long>(info->pgm_hash),
                         static_cast<int>(pipeline_result), vk::to_string(pipeline_result).c_str(),
                         info->flat_user_data_unresolved,
                         info->uses_dma, info->buffers.size(), info->images.size(),
                         info->samplers.size());
            std::fflush(stderr);
        }
    }
''' + pipeline_assert
    if pipeline_diagnostic not in compute_text:
        if compute_text.count(pipeline_assert) != 1:
            raise SystemExit(f"could not find compute pipeline assertion in {compute_pipeline}")
        compute_text = compute_text.replace(pipeline_assert, pipeline_diagnostic, 1)
    compute_pipeline.write_text(compute_text, encoding="utf-8")
    if FALLBACK not in emitter_text:
        raise SystemExit(f"the direct guest-memory fallback is missing from {emitter}")

    frame_capture = args.root / "shadps4/video_core/renderer_vulkan/vk_frame_capture.cpp"
    frame_capture_text = frame_capture.read_text(encoding="utf-8")
    capture_state_marker = "std::string result; ///< for the menu (FrameCapture::LastResult)\n"
    active_capture_state = capture_state_marker + "std::atomic<bool> first_frame_capture_active{false};\n"
    done_capture_state = active_capture_state + "std::atomic<bool> first_frame_capture_done{false};\n"
    if active_capture_state not in frame_capture_text:
        if frame_capture_text.count(capture_state_marker) != 1:
            raise SystemExit(f"could not find frame-capture state in {frame_capture}")
        frame_capture_text = frame_capture_text.replace(
            capture_state_marker, active_capture_state, 1
        )
    if "std::atomic<bool> first_frame_capture_done{false};" not in frame_capture_text:
        if frame_capture_text.count(active_capture_state) != 1:
            raise SystemExit(f"could not find active frame-capture state in {frame_capture}")
        frame_capture_text = frame_capture_text.replace(
            active_capture_state, done_capture_state, 1
        )

    poll_old = "void FrameCapture::Poll() {}"
    poll_new = '''void FrameCapture::Poll() {
    static const bool capture_first_frame = [] {
        const char* value = std::getenv("GOW3_CAPTURE_FIRST_FRAME");
        return value && value[0] && value[0] != '0';
    }();
    if (!capture_first_frame ||
        first_frame_capture_done.load(std::memory_order_acquire) ||
        state.load(std::memory_order_relaxed) != Idle) {
        return;
    }
    bool expected = false;
    if (!first_frame_capture_active.compare_exchange_strong(
            expected, true, std::memory_order_acq_rel, std::memory_order_relaxed)) {
        return;
    }
    entries.clear();
    pending_sampled.clear();
    pending_buffers.clear();
    pass_open = false;
    serial.fetch_add(1, std::memory_order_relaxed);
    state.store(Recording, std::memory_order_release);
    std::printf("Frame capture: recording first GPU frame\\n");
}'''
    poll_v1 = '''void FrameCapture::Poll() {
    static const bool capture_first_frame = [] {
        const char* value = std::getenv("GOW3_CAPTURE_FIRST_FRAME");
        return value && value[0] && value[0] != '0';
    }();
    if (!capture_first_frame || state.load(std::memory_order_relaxed) != Idle ||
        first_frame_capture_active.load(std::memory_order_relaxed)) {
        return;
    }
    entries.clear();
    pending_sampled.clear();
    pending_buffers.clear();
    pass_open = false;
    serial.fetch_add(1, std::memory_order_relaxed);
    first_frame_capture_active.store(true, std::memory_order_release);
    state.store(Recording, std::memory_order_release);
    std::printf("Frame capture: recording first GPU frame\\n");
}'''
    if poll_new not in frame_capture_text:
        if frame_capture_text.count(poll_old) == 1:
            frame_capture_text = frame_capture_text.replace(poll_old, poll_new, 1)
        elif frame_capture_text.count(poll_v1) == 1:
            frame_capture_text = frame_capture_text.replace(poll_v1, poll_new, 1)
        else:
            raise SystemExit(f"could not find a recognized frame-capture Poll implementation in {frame_capture}")

    flip_marker = '''    last_presented.store(presented_address, std::memory_order_relaxed);
    const u64 flip = flips.fetch_add(1, std::memory_order_release) + 1;
'''
    flip_capture = flip_marker + '''    if (first_frame_capture_active.exchange(false, std::memory_order_acq_rel)) {
        Write(presented_address);
        entries.clear();
        pending_sampled.clear();
        pending_buffers.clear();
        first_frame_capture_done.store(true, std::memory_order_release);
        state.store(Idle, std::memory_order_release);
        return;
    }
'''
    flip_v1 = flip_marker + '''    if (first_frame_capture_active.exchange(false, std::memory_order_acq_rel)) {
        Write(presented_address);
        entries.clear();
        pending_sampled.clear();
        pending_buffers.clear();
        state.store(Idle, std::memory_order_release);
        return;
    }
'''
    if flip_capture not in frame_capture_text:
        if frame_capture_text.count(flip_v1) == 1:
            frame_capture_text = frame_capture_text.replace(flip_v1, flip_capture, 1)
        elif frame_capture_text.count(flip_marker) == 1:
            frame_capture_text = frame_capture_text.replace(flip_marker, flip_capture, 1)
        else:
            raise SystemExit(f"could not find frame-capture flip boundary in {frame_capture}")
    frame_capture.write_text(frame_capture_text, encoding="utf-8")
    patch_u2_ray_gather_barriers(args.root)
    patch_draw_trace_flip_list_vbufnz(args.root)
    patch_u2_scalar_copy_hle(args.root)
    patch_effect_loop_clamp(args.root)
    patch_equeue_table_lock(args.root)
    patch_surface_format_fallback(args.root)
    patch_texture_whole_range_invalidation(args.root)
    patch_pending_note_fix(args.root)
    patch_sampler_null_border_table(args.root)
    patch_scalar_copy_whole_range(args.root)
    patch_small_written_readback(args.root)
    patch_tiny_readback(args.root)
    patch_focus_centre(args.root)
    patch_shader_hle_default_return(args.root)
    patch_uncharted_sync_trace(args.root)
    patch_uncharted_coalesce(args.root)
    patch_u2_pc_copy_order(args.root)
    patch_u2_deferred_readback_empty_queue(args.root)
    patch_u2_batch_small_readback(args.root)
    patch_u2_batch_scalar_copy_readbacks(args.root)
    patch_host_copy_checkpoint(args.root)
    patch_host_copy_completion_wait(args.root)
    patch_uncharted_compute_math(args.root)
    patch_videoout_flip_mode_logging(args.root)
    patch_uncharted_render_visibility(args.root)
    patch_capture_targets_only(args.root)
    patch_u2_compute_packet_drain(args.root)
    patch_u2_dense_migration_queue(args.root)
    patch_u2_small_readback_event_profile(args.root)
    patch_u2_mapped_buffer_readback(args.root)
    patch_async_small_readback(args.root)
    patch_uma_alias(args.root)
    patch_uma_tick_wait(args.root)
    patch_uma_trace_dl(args.root)
    patch_texdl_trace(args.root)
    patch_uma_nowait(args.root)


if __name__ == "__main__":
    main()
