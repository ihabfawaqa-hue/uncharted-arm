#!/usr/bin/env python3
"""Patch PS4Recomp output for the GoW3 ARM64 host runtime."""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path


def patch_main(path: Path, game_dir: str) -> None:
    source = path.read_text(encoding="utf-8")
    if source.count("ps4_vfs_init(ps4_app_dir());") != 2:
        calls, count = re.subn(
            r'ps4_vfs_init\("[^"]*"\);',
            "ps4_vfs_init(ps4_app_dir());",
            source,
        )
        if count != 2:
            raise SystemExit(f"expected 2 generated VFS initialization sites in {path}, found {count}")
        source = calls
    if '#include "gow3gpu_runtime_loader.h"' not in source:
        include_marker = '#include "ps4_vfs.h"'
        if source.count(include_marker) != 1:
            raise SystemExit(f"could not find the generated VFS include in {path}")
        source = source.replace(
            include_marker,
            include_marker + '\n#include "gow3gpu_runtime_loader.h"',
            1,
        )
    if "#include <stdlib.h>" not in source:
        include_marker = '#include "gow3gpu_runtime_loader.h"'
        source = source.replace(include_marker, include_marker + "\n#include <stdlib.h>", 1)

    tls_call = re.compile(r"(?m)^    recomp_init_tls\(ctx,[^\n]*\);$")
    if "ps4_gow3gpu_start_requested_backend(ctx)" not in source:
        call_block = '''
    if (ps4_gow3gpu_start_requested_backend(ctx) != 0) {
        fprintf(stderr, "[uncharted-arm] Vulkan candidate GPU initialization failed\\n");
        exit(2);
    }'''
        source, backend_count = tls_call.subn(lambda match: match.group(0) + call_block, source, count=1)
        if backend_count != 1:
            raise SystemExit(f"could not insert GPU startup after TLS initialization in {path}")
    elif tls_call.search(source) is None:
        raise SystemExit(f"could not verify TLS initialization before GPU startup in {path}")
    app_dir_function = f'''\nstatic const char *ps4_app_dir(void) {{
    const char *override = getenv("PS4_APP_DIR");
    return (override && *override) ? override : {json.dumps(game_dir)};
}}
'''
    if "static const char *ps4_app_dir(void)" not in source:
        marker = "typedef struct {\n    int argc;"
        if source.count(marker) != 1:
            raise SystemExit(f"could not locate the generated main argument structure in {path}")
        source = source.replace(marker, app_dir_function + "\n" + marker, 1)
    path.write_text(source, encoding="utf-8")


def patch_gpu_loader(path: Path, width: int, height: int) -> None:
    source = path.read_text(encoding="utf-8")
    keyboard_typedef_marker = "typedef void (*RegisterKernelFn)(void);\n"
    keyboard_typedef = '''typedef void (*RegisterKernelFn)(void);
typedef void (*SetKeyboardCallbackFn)(void (*callback)(uint16_t, int));
extern void ps4_pad_handle_key(unsigned short key_code, int is_down);
static void ps4_gow3gpu_keyboard_event(uint16_t key_code, int is_down) {
  ps4_pad_handle_key((unsigned short)key_code, is_down);
}
'''
    if keyboard_typedef not in source:
        if source.count(keyboard_typedef_marker) != 1:
            raise SystemExit(f"could not find kernel registration typedef in {path}")
        source = source.replace(keyboard_typedef_marker, keyboard_typedef, 1)
    keyboard_hook_marker = '  g_notify = (NotifyFn)dlsym(g_candidate_library, "gow3gpu_notify");\n'
    keyboard_hook = keyboard_hook_marker + '''  SetKeyboardCallbackFn set_keyboard_callback =
      (SetKeyboardCallbackFn)dlsym(g_candidate_library, "gow3gpu_set_keyboard_callback");
  if (set_keyboard_callback) {
    set_keyboard_callback(ps4_gow3gpu_keyboard_event);
    if (getenv("UNCHARTED_INPUT_TRACE"))
      fprintf(stderr, "[uncharted-arm] SDL keyboard input connected to scePad\\n");
  } else if (getenv("UNCHARTED_INPUT_TRACE")) {
    fprintf(stderr, "[uncharted-arm] GPU adapter has no keyboard callback export\\n");
  }
'''
    if "gow3gpu_set_keyboard_callback" not in source:
        if source.count(keyboard_hook_marker) != 1:
            raise SystemExit(f"could not find GPU notification loader hook in {path}")
        source = source.replace(keyboard_hook_marker, keyboard_hook, 1)
    marker = "int ps4_gow3gpu_start_requested_backend(GuestContext *ctx) {"
    if source.count(marker) != 1:
        raise SystemExit(f"expected one GPU loader entry point in {path}")
    if "static uint32_t output_dimension(const char *name, uint32_t fallback)" not in source:
        source = source.replace(
            marker,
            f'''static uint32_t output_dimension(const char *name, uint32_t fallback) {{
  const char *value = getenv(name);
  if (!value || !*value) return fallback;
  char *end = NULL;
  unsigned long parsed = strtoul(value, &end, 10);
  if (!end || *end || parsed < 640 || parsed > 7680) return fallback;
  return (uint32_t)parsed;
}}

{marker}''',
            1,
        )
    width_expr = f'.width = output_dimension("PS4_OUTPUT_WIDTH", {width}),'
    if width_expr in source:
        width_count = 1
    else:
        source, width_count = re.subn(r"\.width\s*=\s*1920,", width_expr, source, count=1)
    height_expr = f'.height = output_dimension("PS4_OUTPUT_HEIGHT", {height}),'
    if height_expr in source:
        height_count = 1
    else:
        source, height_count = re.subn(r"\.height\s*=\s*1080,", height_expr, source, count=1)
    if width_count != 1 or height_count != 1:
        raise SystemExit(f"expected one 1920x1080 candidate config in {path}; found width={width_count}, height={height_count}")
    path.write_text(source, encoding="utf-8")


def patch_gnm_driver(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    if "[uncharted-arm] GNM submit result=" in source:
        return
    old = '''    pthread_mutex_lock(&g_gnm_mutex);
    ps4_gnm_process_command_buffers(ctx, count, dcb_gpu_addrs, dcb_sizes_in_bytes, ccb_gpu_addrs, ccb_sizes_in_bytes);
    g_submitted_frames++;
    pthread_mutex_unlock(&g_gnm_mutex);'''
    new = '''    pthread_mutex_lock(&g_gnm_mutex);
    const int32_t submit_result = ps4_gnm_process_command_buffers(
        ctx, count, dcb_gpu_addrs, dcb_sizes_in_bytes, ccb_gpu_addrs, ccb_sizes_in_bytes);
    static unsigned trace_submit_count;
    if (trace_submit_count < 4) {
        fprintf(stderr, "[uncharted-arm] GNM submit result=%d (0x%08x) count=%u\\n",
                submit_result, (uint32_t)submit_result, count);
        const uint32_t shown = count < 8 ? count : 8;
        for (uint32_t i = 0; i < shown; ++i) {
            fprintf(stderr, "[uncharted-arm]   DCB[%u]=0x%llx size=%u\\n", i,
                    (unsigned long long)dcb_gpu_addrs[i], dcb_sizes_in_bytes[i]);
            if (ccb_gpu_addrs && ccb_sizes_in_bytes) {
                fprintf(stderr, "[uncharted-arm]   CCB[%u]=0x%llx size=%u\\n", i,
                        (unsigned long long)ccb_gpu_addrs[i], ccb_sizes_in_bytes[i]);
            }
        }
        ++trace_submit_count;
    }
    if (submit_result != 0) {
        pthread_mutex_unlock(&g_gnm_mutex);
        return submit_result;
    }
    g_submitted_frames++;
    pthread_mutex_unlock(&g_gnm_mutex);'''
    if source.count(old) != 1:
        raise SystemExit(f"could not find the submit-and-flip processing block in {path}")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_gnm_submit_trace(path: Path) -> None:
    """Trace non-flip guest submissions, which may carry each rendered frame."""
    source = path.read_text(encoding="utf-8")
    marker = '''    pthread_mutex_lock(&g_gnm_mutex);
    ps4_gnm_process_command_buffers(ctx, count, dcb_gpu_addrs, dcb_sizes_in_bytes, ccb_gpu_addrs, ccb_sizes_in_bytes);
    pthread_mutex_unlock(&g_gnm_mutex);'''
    traced = '''    pthread_mutex_lock(&g_gnm_mutex);
    static unsigned trace_submit_count;
    if (getenv("UNCHARTED_GNM_TRACE") && trace_submit_count < 16) {
        const unsigned seq = ++trace_submit_count;
        fprintf(stderr,
                "[uncharted-arm] GNM plain submit #%u count=%u guest-rip=0x%llx\\n",
                seq, count, (unsigned long long)(ctx ? ctx->rip : 0));
        for (uint32_t i = 0; i < count && i < 8; ++i) {
            fprintf(stderr, "[uncharted-arm]   DCB[%u]=0x%llx size=%u\\n", i,
                    (unsigned long long)dcb_gpu_addrs[i], dcb_sizes_in_bytes[i]);
            if (ccb_gpu_addrs && ccb_sizes_in_bytes) {
                fprintf(stderr, "[uncharted-arm]   CCB[%u]=0x%llx size=%u\\n", i,
                        (unsigned long long)ccb_gpu_addrs[i], ccb_sizes_in_bytes[i]);
            }
        }
        fflush(stderr);
    }
    ps4_gnm_process_command_buffers(ctx, count, dcb_gpu_addrs, dcb_sizes_in_bytes, ccb_gpu_addrs, ccb_sizes_in_bytes);
    pthread_mutex_unlock(&g_gnm_mutex);'''
    if traced not in source:
        if source.count(marker) != 1:
            raise SystemExit(f"could not find the plain submit processing block in {path}")
        source = source.replace(marker, traced, 1)
        path.write_text(source, encoding="utf-8")


def patch_gnm_eop_event_data(path: Path) -> None:
    """Deliver GraphicsCore events with data = event id, as the PS4 kernel does.

    Uncharted's "GPU Interrupts Handler" threads (guest 0x40a260 -> 0x40a510) accept an
    event only when the low 16 bits of sceKernelGetEventData equal the queue's id (0x40
    for GfxEop). The GoW3 runtime sends data = 0, so every end-of-pipe interrupt is
    dropped and the frame-end timestamp the startup job polls for is never published.
    """
    source = path.read_text(encoding="utf-8")
    if "[uncharted-arm] GNM EOP notify" in source:
        return
    old = '''            ps4_equeue_trigger_event(s_gnm_eq_events[i].eq, s_gnm_eq_events[i].id, ORBIS_KERNEL_EVFILT_GRAPHICS_CORE, 0, s_gnm_eq_events[i].udata);'''
    new = '''            static unsigned trace_eop_count;
            if (getenv("UNCHARTED_GNM_TRACE") && trace_eop_count < 32) {
                ++trace_eop_count;
                fprintf(stderr, "[uncharted-arm] GNM EOP notify eq=%d id=0x%llx\\n",
                        (int)s_gnm_eq_events[i].eq, (unsigned long long)s_gnm_eq_events[i].id);
            }
            ps4_equeue_trigger_event(s_gnm_eq_events[i].eq, s_gnm_eq_events[i].id, ORBIS_KERNEL_EVFILT_GRAPHICS_CORE, (int64_t)s_gnm_eq_events[i].id, s_gnm_eq_events[i].udata);'''
    if source.count(old) != 1:
        raise SystemExit(f"could not find the EOP event trigger in {path}")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


WAIT_BT_HEADER = r"""// Generated by scripts/arm64/patch_generated_runtime.py.
// UNCHARTED_WAIT_BT=1: at most once per second per thread, print the guest return-address
// chain (RBP walk) of a thread entering a blocking shim. Diagnostic only; changes no state.
#pragma once
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

const char *recomp_get_current_thread_name(void);

// UNCHARTED_WATCH_1578=1: at most once per second per thread, print the guest label word at
// 0x1578000, the loop snapshot the main thread's poll compares against ([rbp-0x30] of the
// 0x2603f0 frame), and for GPU interrupt handlers the lock word at r15+0x2e0. Diagnostic only.
static inline void uncharted_watch_1578(GuestContext *ctx, const char *shim) {
  static int watch = -1;
  if (watch < 0) watch = getenv("UNCHARTED_WATCH_1578") != NULL;
  if (!watch || !ctx || !ctx->mem_base) return;
  static _Thread_local time_t last_watch;
  const time_t now = time(NULL);
  if (now == last_watch) return;
  const char *name = recomp_get_current_thread_name();
  if (!name) return;
  uint64_t rbp = ctx->rbp, caller_rbp = 0;
  int in_frame = 0;
  if (strcmp(name, "main") == 0) {
    for (int depth = 0; depth < 24; ++depth) {
      if (rbp < 0x1000 || rbp > ctx->mem_size || ctx->mem_size - (size_t)rbp < 16) break;
      uint64_t next = 0, pc = 0;
      memcpy(&next, ctx->mem_base + rbp, 8);
      memcpy(&pc, ctx->mem_base + rbp + 8, 8);
      if (pc >= 0x2603f0 && pc < 0x260800) {
        caller_rbp = next;
        in_frame = 1;
        break;
      }
      if (next <= rbp) break;
      rbp = next;
    }
    if (!in_frame || caller_rbp < 0x30 || caller_rbp > ctx->mem_size ||
        ctx->mem_size - (size_t)caller_rbp < 0x30) return;
    uint64_t snap = 0, label = 0;
    memcpy(&snap, ctx->mem_base + caller_rbp - 0x30, 8);
    if (ctx->mem_size >= 0x1578008ull) memcpy(&label, ctx->mem_base + 0x1578000ull, 8);
    last_watch = now;
    fprintf(stderr,
            "[uncharted-watch-1578] thread=main shim=%s frame_rbp=0x%llx snap[rbp-0x30]=0x%llx "
            "label[0x1578000]=0x%llx\n",
            shim, (unsigned long long)caller_rbp, (unsigned long long)snap,
            (unsigned long long)label);
    fflush(stderr);
    return;
  }
  if (strstr(name, "Interrupts") == NULL) return;
  const uint64_t lock_addr = ctx->r15 + 0x2e0ull;
  if (lock_addr < 0x1000 || lock_addr + 8 > ctx->mem_size) return;
  uint64_t lock = 0;
  memcpy(&lock, ctx->mem_base + lock_addr, 8);
  last_watch = now;
  fprintf(stderr,
          "[uncharted-watch-1578] thread=%s shim=%s r15=0x%llx lock[r15+0x2e0]=0x%llx\n",
          name, shim, (unsigned long long)ctx->r15, (unsigned long long)lock);
  fflush(stderr);
}

static inline void uncharted_wait_bt(GuestContext *ctx, const char *shim) {
  uncharted_watch_1578(ctx, shim);
  static int enabled = -1;
  if (enabled < 0) enabled = getenv("UNCHARTED_WAIT_BT") != NULL;
  if (!enabled || !ctx || !ctx->mem_base) return;
  static _Thread_local time_t last;
  static _Thread_local uint64_t last_ret;
  uint64_t ret = 0;
  if (ctx->rsp > ctx->mem_size || ctx->mem_size - (size_t)ctx->rsp < 8) return;
  memcpy(&ret, ctx->mem_base + ctx->rsp, 8);
  const time_t now = time(NULL);
  if (now == last && ret == last_ret) return;
  if (now == last && strcmp(shim, "usleep") != 0) return;
  last = now;
  last_ret = ret;
  char line[512];
  int n = snprintf(line, sizeof(line), "[uncharted-bt] thread=%s shim=%s rdi=0x%llx pcs=0x%llx",
                   recomp_get_current_thread_name(), shim, (unsigned long long)ctx->rdi,
                   (unsigned long long)ret);
  uint64_t rbp = ctx->rbp;
  for (int depth = 0; depth < 14 && n < (int)sizeof(line) - 24; ++depth) {
    if (rbp < 0x1000 || rbp > ctx->mem_size || ctx->mem_size - (size_t)rbp < 16) break;
    uint64_t next = 0, pc = 0;
    memcpy(&next, ctx->mem_base + rbp, 8);
    memcpy(&pc, ctx->mem_base + rbp + 8, 8);
    n += snprintf(line + n, sizeof(line) - (size_t)n, " 0x%llx", (unsigned long long)pc);
    if (next <= rbp) break;
    rbp = next;
  }
  fprintf(stderr, "%s\n", line);
}
"""


def patch_flip_rate_trace(root: Path) -> None:
    """Opt-in UNCHARTED_FLIP_RATE=1: print a monotonic timestamp for every accepted candidate
    Vulkan flip, so frame rate can be measured over time. Diagnostic only."""
    path = root / "runtime/modules/libSceVideoOut/ps4_videoout.c"
    source = path.read_text(encoding="utf-8")
    if "[flip-rate]" in source:
        return
    anchor = "        static uint32_t candidate_flips;\n        if ((candidate_flips++ % 120) == 0) {\n"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find candidate flip counter in {path}")
    block = r"""        static uint32_t candidate_flips;
        if (getenv("UNCHARTED_FLIP_RATE")) {
            struct timespec uncharted_flip_ts;
            clock_gettime(CLOCK_MONOTONIC, &uncharted_flip_ts);
            fprintf(stderr, "[flip-rate] flip=%u mono_ms=%lld\n", (unsigned)(candidate_flips + 1),
                    (long long)uncharted_flip_ts.tv_sec * 1000 + uncharted_flip_ts.tv_nsec / 1000000);
            fflush(stderr);
        }
        if ((candidate_flips++ % 120) == 0) {
"""
    source = source.replace(anchor, block, 1)
    path.write_text(source, encoding="utf-8")


def patch_wait_backtrace(root: Path) -> None:
    """Install the opt-in guest backtrace helper on the blocking shims used by the job system."""
    (root / "runtime/core/uncharted_wait_bt.h").write_text(WAIT_BT_HEADER, encoding="utf-8")
    sites = [
        ("runtime/kernel/syscalls/ps4_syscalls.c", "void shim_sceKernelUsleep(GuestContext *ctx) {", "usleep"),
        ("runtime/kernel/sync/ps4_sync.c", "void shim_scePthreadCondTimedwait(GuestContext *ctx) {", "cond_timedwait"),
        ("runtime/kernel/sync/ps4_sync.c", "void shim_scePthreadCondWait(GuestContext *ctx) {", "cond_wait"),
        ("runtime/kernel/sync/ps4_semaphore.c", "void shim_sceKernelWaitSema(GuestContext *ctx) {", "wait_sema"),
    ]
    for rel, signature, label in sites:
        path = root / rel
        source = path.read_text(encoding="utf-8")
        call = f'  uncharted_wait_bt(ctx, "{label}");'
        if call in source:
            continue
        if source.count(signature) != 1:
            raise SystemExit(f"could not find {signature!r} in {path}")
        source = source.replace(signature, signature + "\n" + call, 1)
        include = '#include "../../core/uncharted_wait_bt.h"\n'
        if include not in source:
            # After the last #include so GuestContext and the thread-name helper are declared.
            head, sep, tail = source.rpartition("\n#include ")
            line_end = tail.index("\n") + 1
            source = head + sep + tail[:line_end] + include + tail[line_end:]
        path.write_text(source, encoding="utf-8")


def patch_sync_object_trace(root: Path) -> None:
    """Opt-in UNCHARTED_SYNC_TRACE_OBJ=<hex guest cond address>: log every signal, broadcast and
    wait on that condition variable, uncapped, with the guest return address. Diagnostic only."""
    path = root / "runtime/kernel/sync/ps4_sync.c"
    source = path.read_text(encoding="utf-8")
    if "uncharted_sync_obj_log" in source:
        return
    helper = r"""static void uncharted_sync_obj_log(GuestContext *ctx, const char *kind) {
  static int init = 0;
  static uint64_t want = 0;
  if (!init) {
    const char *v = getenv("UNCHARTED_SYNC_TRACE_OBJ");
    want = v && v[0] ? strtoull(v, NULL, 0) : 0;
    init = 1;
  }
  if (!want || ctx->rdi != want) return;
  uint64_t ret = 0;
  if (ctx->mem_base && ctx->rsp + 8 <= ctx->mem_size) memcpy(&ret, ctx->mem_base + ctx->rsp, 8);
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  fprintf(stderr, "[uncharted-sync-obj] %s thread=%llu cond=0x%llx ret=0x%llx mono_ms=%lld\n",
          kind, (unsigned long long)ctx->thread_id, (unsigned long long)ctx->rdi,
          (unsigned long long)ret, (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000);
  fflush(stderr);
}

"""
    anchor = "void shim_scePthreadCondSignal(GuestContext *ctx) {\n"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find signal shim in {path}")
    source = source.replace(anchor, helper + anchor + '  uncharted_sync_obj_log(ctx, "signal");\n', 1)
    for name, kind in (("CondBroadcast", "broadcast"), ("CondWait", "wait"), ("CondTimedwait", "timedwait")):
        marker = f"void shim_scePthread{name}(GuestContext *ctx) {{\n"
        if source.count(marker) != 1:
            raise SystemExit(f"could not find shim scePthread{name} in {path}")
        source = source.replace(marker, marker + f'  uncharted_sync_obj_log(ctx, "{kind}");\n', 1)
    path.write_text(source, encoding="utf-8")


def patch_videodec2(root: Path) -> None:
    """Install the FFmpeg-backed libSceVideodec2 module and route its import stubs to it.

    PS4Recomp has no shims for libSceVideodec2, so the boot movies decode nothing and the
    movie player asserts on every frame. The module lives in scripts/arm64/runtime.
    """
    source_dir = Path(__file__).resolve().parent / "runtime/libSceVideodec2"
    target_dir = root / "runtime/modules/libSceVideodec2"
    target_dir.mkdir(parents=True, exist_ok=True)
    module = (source_dir / "ps4_videodec2.c").read_text(encoding="utf-8")
    target = target_dir / "ps4_videodec2.c"
    if not target.exists() or target.read_text(encoding="utf-8") != module:
        target.write_text(module, encoding="utf-8")

    route_unresolved_imports(root)


def route_unresolved_imports(root: Path) -> None:
    """Point import stubs PS4Recomp left unresolved at shims the host runtime does define.

    PS4Recomp only knows the imports God of War III uses, so it emits the unresolved stub for
    others even when the runtime has an implementation (sceSaveDataMount, libSceVideodec2).
    """
    registrations = re.findall(
        r'recomp_register_unresolved\(0x([0-9a-f]+)ULL, "[^"]+", "(\w+)", "[^"]+"\);',
        (root / "guest_modules.c").read_text(encoding="utf-8"))
    implemented = set()
    for path in (root / "runtime").rglob("*"):
        if path.suffix in {".c", ".m", ".mm", ".cpp"}:
            implemented.update(re.findall(r"^void shim_(\w+)\(GuestContext \*ctx\)\s*\{",
                                          path.read_text(encoding="utf-8", errors="replace"), re.M))
    stubs = {f"_fn_0x{addr}": name for addr, name in registrations if name in implemented}
    routed = set()
    # The unresolved stubs for imports with no guest code (for example the GNM and Razor calls)
    # are emitted in guest_modules_synth.s, not in the code_*.s files.
    stub_files = sorted(root.glob("code_*.s")) + [root / "guest_modules_synth.s"]
    for path in stub_files:
        if not path.exists():
            continue
        original = path.read_text(encoding="utf-8")
        text = original
        for label, name in stubs.items():
            # Locate the few-line stub by plain search; the files are tens of megabytes.
            start = text.find(f"\n{label}:\n")
            if start < 0:
                continue
            end = text.find("_recomp_call_shim", start)
            if end < 0:
                continue
            stub = text[start:end]
            if f"_shim_{name}@PAGE" not in stub:
                if stub.count("_shim_unresolved_stub") != 2:
                    continue
                text = text[:start] + stub.replace("_shim_unresolved_stub", f"_shim_{name}") + text[end:]
            routed.add(name)
        if text != original:
            path.write_text(text, encoding="utf-8")
    missing = {name for name in stubs.values()} - routed
    if missing:
        raise SystemExit(f"could not route import stubs: {sorted(missing)}")
    if routed:
        print(f"routed {len(routed)} imports to runtime shims: {', '.join(sorted(routed))}")


def patch_gpu_fault_safe_writeback(path: Path) -> None:
    """Send every GPU write-back through a temporary read-write alias of the guest pages.

    The buffer cache downloads GPU-modified ranges into guest memory. A direct write into a page
    the GPU page tracker protects takes a fault while the fault signal is blocked, and the
    handler can then re-take the guest-memory lock this thread already holds (a hang seen while
    loading Uncharted's first level). Writing through a mach_vm_remap alias of the same pages
    leaves the tracked protection alone, so write-backs do not fault. A one-time self-test on a
    scratch page decides whether the alias path is used. If the self-test or an alias write
    fails, the direct write is used and the fallback is logged (rate-limited).
    Also upgrades the earlier form that used the alias only inside the fault handler.
    """
    source = path.read_text(encoding="utf-8")
    if GPU_WRITEBACK_V2 in source:
        return
    end_marker = "\n\nstatic int guest_allocate_process_memory("
    if source.count(end_marker) != 1:
        raise SystemExit(f"could not find guest_allocate_process_memory boundary in {path}")
    old_block_marker = "\n// Nesting depth of the GPU fault handler on this thread"
    if source.count(old_block_marker) == 1:
        start = source.index(old_block_marker)
    elif source.count("\nstatic int guest_writeback(") == 1:
        start = source.index("\nstatic int guest_writeback(")
    else:
        raise SystemExit(f"could not find guest_writeback in {path}")
    end = source.index(end_marker)
    if start > end:
        raise SystemExit(f"unexpected guest_writeback layout in {path}")
    source = source[:start] + GPU_WRITEBACK_BLOCK + source[end:]
    if "++g_gow3gpu_fault_depth;" not in source:
        old_dispatch = """  const int handled = handler(ucontext, address);
  recomp_guest_memory_resume_thread_lock(held);"""
        new_dispatch = """  ++g_gow3gpu_fault_depth;
  const int handled = handler(ucontext, address);
  --g_gow3gpu_fault_depth;
  recomp_guest_memory_resume_thread_lock(held);"""
        if source.count(old_dispatch) != 1:
            raise SystemExit(f"could not find fault dispatch in {path}")
        source = source.replace(old_dispatch, new_dispatch, 1)
    path.write_text(source, encoding="utf-8")


GPU_WRITEBACK_V2 = "// v2: every guest write-back goes through the alias"
GPU_WRITEBACK_BLOCK = r"""
// Nesting depth of the GPU fault handler on this thread (kept for the fault dispatch).
static _Thread_local int g_gow3gpu_fault_depth;

// v2: every guest write-back goes through the alias (see gow3gpu_alias_self_test).
#include <stdio.h>
#include <time.h>
#if defined(__APPLE__)
#include <mach/mach.h>
#include <mach/mach_vm.h>
// Write through a temporary read-write alias of the destination pages. The tracked mapping keeps
// its protection, so the write cannot fault on a page the GPU page tracker protects.
static int gow3gpu_fault_safe_write(void *destination, const void *source, size_t size) {
  if (!size) return 1;
  const uintptr_t page = (uintptr_t)sysconf(_SC_PAGESIZE);
  const uintptr_t start = (uintptr_t)destination & ~(page - 1);
  const uintptr_t end = ((uintptr_t)destination + size + page - 1) & ~(page - 1);
  mach_vm_address_t alias = 0;
  vm_prot_t current = 0, maximum = 0;
  if (mach_vm_remap(mach_task_self(), &alias, end - start, 0, VM_FLAGS_ANYWHERE,
                    mach_task_self(), start, FALSE, &current, &maximum,
                    VM_INHERIT_NONE) != KERN_SUCCESS)
    return 0;
  int written = 0;
  if (mprotect((void *)alias, end - start, PROT_READ | PROT_WRITE) == 0) {
    memmove((void *)(alias + ((uintptr_t)destination - start)), source, size);
    written = 1;
  }
  mach_vm_deallocate(mach_task_self(), alias, end - start);
  return written;
}
#else
static int gow3gpu_fault_safe_write(void *destination, const void *source, size_t size) {
  (void)destination; (void)source; (void)size;
  return 0;
}
#endif

static pthread_once_t g_gow3gpu_alias_once = PTHREAD_ONCE_INIT;
static int g_gow3gpu_alias_enabled;

// Runs once. A scratch page is made PROT_NONE, written through the alias, restored to PROT_READ
// and verified. Only if that round trip works is the alias used for guest write-backs.
static void gow3gpu_alias_self_test(void) {
  const size_t page = (size_t)sysconf(_SC_PAGESIZE);
  unsigned char pattern[64];
  for (size_t i = 0; i < sizeof(pattern); ++i) pattern[i] = (unsigned char)(0xA5u ^ (unsigned)i);
  int ok = 0;
  unsigned char *scratch = (unsigned char *)mmap(NULL, page, PROT_READ | PROT_WRITE,
                                                 MAP_PRIVATE | MAP_ANON, -1, 0);
  if (scratch != MAP_FAILED) {
    memset(scratch, 0, page);
    if (mprotect(scratch, page, PROT_NONE) == 0 &&
        gow3gpu_fault_safe_write(scratch + 16, pattern, sizeof(pattern)) &&
        mprotect(scratch, page, PROT_READ) == 0 &&
        memcmp(scratch + 16, pattern, sizeof(pattern)) == 0)
      ok = 1;
    munmap(scratch, page);
  }
  g_gow3gpu_alias_enabled = ok;
  if (ok) {
    fprintf(stderr, "[gow3gpu] alias write-back self-test passed: guest write-backs use the alias\n");
  } else {
    fprintf(stderr, "[gow3gpu] alias write-back self-test FAILED: alias disabled, direct writes used\n");
  }
  fflush(stderr);
}

// Counts alias fallbacks and logs at most one line every 5 seconds.
static void gow3gpu_alias_fallback_note(void) {
  static _Atomic uint64_t fallbacks;
  static _Atomic uint64_t last_log_ms;
  const uint64_t count = atomic_fetch_add(&fallbacks, 1) + 1;
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  const uint64_t now_ms = (uint64_t)ts.tv_sec * 1000u + (uint64_t)ts.tv_nsec / 1000000u;
  uint64_t last = atomic_load(&last_log_ms);
  if ((last == 0 || now_ms - last >= 5000u) &&
      atomic_compare_exchange_strong(&last_log_ms, &last, now_ms)) {
    fprintf(stderr, "[gow3gpu] alias write-back failed; direct write used (%llu fallbacks so far)\n",
            (unsigned long long)count);
    fflush(stderr);
  }
}

static int guest_writeback(void *user_context, uint64_t address,
                           const void *source, uint64_t size) {
  GuestContext *ctx = process_context(user_context);
  if (!ctx || !source || address < 0x10000ULL || size > SIZE_MAX)
    return 0;
  pthread_once(&g_gow3gpu_alias_once, gow3gpu_alias_self_test);
  if (g_gow3gpu_alias_enabled) {
    RecompGuestMemoryLease lease;
    if (recomp_guest_gpu_memory_acquire(ctx, address, (size_t)size, PROT_WRITE, &lease)) {
      const int written = gow3gpu_fault_safe_write(lease.host_pointer, source, (size_t)size);
      recomp_guest_memory_release(&lease);
      if (written) return 1;
    }
    gow3gpu_alias_fallback_note();
  }
  return recomp_guest_gpu_memory_write(ctx, address, source, (size_t)size);
}"""


def patch_gnm_compute_queues(root: Path) -> None:
    """Forward compute-queue submissions (sceGnmMapComputeQueue / sceGnmDingDong) to the GPU.

    The host runtime only routed sceGnmSubmitCommandBuffers to the GPU library; the compute
    queue calls were no-op stubs. Uncharted's level renderer submits compute work through
    DingDong and makes its graphics command buffer wait (WAIT_REG_MEM) on a label that work
    writes, so the GPU thread waited forever once the first level started loading.
    The GPU library reads the ring through host pointers, so each queue gets a host shadow
    ring: DingDong copies the newly written part of the guest ring into it and the read
    offset the library maintains is mirrored back to the guest's read-pointer word.
    """
    adapter = root / "runtime/core/gow3gpu_gnm_adapter.c"
    header = root / "runtime/core/gow3gpu_gnm_adapter.h"
    loader = root / "runtime/core/gow3gpu_runtime_loader.c"
    driver = root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c"

    header_text = header.read_text(encoding="utf-8")
    if "ps4_gow3gpu_install_compute_backend" not in header_text:
        marker = "/* Bounded diagnostic used by the isolated smoke and runtime observability. */\n"
        if header_text.count(marker) != 1:
            raise SystemExit(f"could not find the adapter declaration anchor in {header}")
        declarations = '''/* Compute queues: the candidate's sceGnmMapComputeQueue / sceGnmUnmapComputeQueue /
 * sceGnmDingDong, fed from host shadow copies of the guest rings. */
typedef int32_t (*Ps4Gow3GpuMapComputeQueueFn)(uint32_t pipe_id, uint32_t queue_id,
                                               uint64_t ring_base, uint32_t ring_size_dw,
                                               uint32_t *read_ptr);
typedef int32_t (*Ps4Gow3GpuUnmapComputeQueueFn)(uint32_t vqid);
typedef void (*Ps4Gow3GpuDingDongFn)(uint32_t vqid, uint32_t next_offs_dw);
int ps4_gow3gpu_install_compute_backend(Ps4Gow3GpuMapComputeQueueFn map,
                                        Ps4Gow3GpuUnmapComputeQueueFn unmap,
                                        Ps4Gow3GpuDingDongFn ding_dong);
int ps4_gow3gpu_compute_backend_active(void);
int32_t ps4_gow3gpu_map_compute_queue(uint32_t pipe_id, uint32_t queue_id,
                                      uint64_t ring_base_guest, uint32_t ring_size_dw,
                                      const uint32_t *read_ptr_host);
int32_t ps4_gow3gpu_unmap_compute_queue(uint32_t vqid);
void ps4_gow3gpu_ding_dong(uint32_t vqid, uint32_t next_offs_dw);

'''
        header.write_text(header_text.replace(marker, declarations + marker, 1), encoding="utf-8")

    adapter_text = adapter.read_text(encoding="utf-8")
    if "ps4_gow3gpu_install_compute_backend" not in adapter_text:
        implementation = r'''
/* ---- Compute queues ------------------------------------------------------------------ */
#include <stdio.h>
#include <unistd.h>

#define GOW3GPU_MAX_COMPUTE_QUEUES 64u
#define GOW3GPU_MAX_COMPUTE_RING_DW (16u * 1024u * 1024u)

typedef struct ComputeQueue {
  int mapped;
  uint64_t ring_guest;      /* guest address of the ring the game writes */
  uint32_t ring_size_dw;
  uint64_t read_ptr_guest;  /* guest address of the read offset the GPU publishes */
  uint32_t *shadow;         /* host copy of the ring, read by the GPU library */
  uint32_t *read_value;     /* read offset maintained by the GPU library */
  uint32_t mirrored;        /* last value written to read_ptr_guest */
  uint32_t next_offs_dw;    /* end of the part already handed to the GPU */
} ComputeQueue;

static pthread_mutex_t g_compute_mutex = PTHREAD_MUTEX_INITIALIZER;
static ComputeQueue g_compute_queues[GOW3GPU_MAX_COMPUTE_QUEUES + 1];
static Ps4Gow3GpuMapComputeQueueFn g_compute_map;
static Ps4Gow3GpuUnmapComputeQueueFn g_compute_unmap;
static Ps4Gow3GpuDingDongFn g_compute_ding_dong;
static atomic_int g_compute_state;
static atomic_int g_compute_mirror_started;

static int compute_trace(void) {
  static int enabled = -1;
  if (enabled < 0) {
    const char *value = getenv("UNCHARTED_COMPUTE_TRACE");
    enabled = value && value[0] && value[0] != '0';
  }
  return enabled;
}

/* Publish read offsets the GPU thread advanced. Call with g_compute_mutex held. */
static void compute_mirror_read_pointers_locked(void) {
  for (uint32_t i = 1; i <= GOW3GPU_MAX_COMPUTE_QUEUES; ++i) {
    ComputeQueue *queue = &g_compute_queues[i];
    if (!queue->mapped || !queue->read_ptr_guest) continue;
    const uint32_t value = __atomic_load_n(queue->read_value, __ATOMIC_ACQUIRE);
    if (value == queue->mirrored) continue;
    if (g_backend_memory_api.writeback &&
        g_backend_memory_api.writeback(g_backend_memory_api.user_context,
                                       queue->read_ptr_guest, &value, sizeof(value)))
      queue->mirrored = value;
  }
}

static void *compute_mirror_thread(void *unused) {
  (void)unused;
#if defined(__APPLE__)
  pthread_setname_np("gow3:ComputeReadPtr");
#endif
  for (;;) {
    usleep(500);
    pthread_mutex_lock(&g_compute_mutex);
    compute_mirror_read_pointers_locked();
    pthread_mutex_unlock(&g_compute_mutex);
  }
  return NULL;
}

int ps4_gow3gpu_install_compute_backend(Ps4Gow3GpuMapComputeQueueFn map,
                                        Ps4Gow3GpuUnmapComputeQueueFn unmap,
                                        Ps4Gow3GpuDingDongFn ding_dong) {
  if (!map || !unmap || !ding_dong || !ps4_gow3gpu_submission_backend_active() ||
      !g_backend_memory_api.writeback)
    return -1;
  g_compute_map = map;
  g_compute_unmap = unmap;
  g_compute_ding_dong = ding_dong;
  atomic_store_explicit(&g_compute_state, 1, memory_order_release);
  return 0;
}

int ps4_gow3gpu_compute_backend_active(void) {
  return atomic_load_explicit(&g_compute_state, memory_order_acquire) == 1;
}

int32_t ps4_gow3gpu_map_compute_queue(uint32_t pipe_id, uint32_t queue_id,
                                      uint64_t ring_base_guest, uint32_t ring_size_dw,
                                      const uint32_t *read_ptr_host) {
  if (!ps4_gow3gpu_compute_backend_active()) return (int32_t)GOW3GPU_GNM_ERROR;
  uint64_t read_ptr_guest = 0;
  if (!ring_base_guest || !ring_size_dw || ring_size_dw > GOW3GPU_MAX_COMPUTE_RING_DW ||
      (ring_size_dw & (ring_size_dw - 1)) || !read_ptr_host ||
      !g_backend_memory_api.host_to_guest(g_backend_memory_api.user_context, read_ptr_host,
                                          &read_ptr_guest))
    return (int32_t)GOW3GPU_GNM_ERROR;
  void *shadow = NULL;
  if (posix_memalign(&shadow, 4096, (size_t)ring_size_dw * sizeof(uint32_t)) != 0)
    return (int32_t)GOW3GPU_GNM_ERROR;
  memset(shadow, 0, (size_t)ring_size_dw * sizeof(uint32_t));
  uint32_t *read_value = (uint32_t *)calloc(1, sizeof(uint32_t));
  if (!read_value) {
    free(shadow);
    return (int32_t)GOW3GPU_GNM_ERROR;
  }
  pthread_mutex_lock(&g_compute_mutex);
  const int32_t vqid = g_compute_map(pipe_id, queue_id, (uint64_t)(uintptr_t)shadow,
                                     ring_size_dw, read_value);
  if (vqid <= 0 || (uint32_t)vqid > GOW3GPU_MAX_COMPUTE_QUEUES ||
      g_compute_queues[vqid].mapped) {
    pthread_mutex_unlock(&g_compute_mutex);
    fprintf(stderr, "[gow3gpu-route] compute queue map failed: pipe %u queue %u -> 0x%x\n",
            pipe_id, queue_id, (unsigned)vqid);
    /* The GPU library may still reference the storage of a queue it accepted. */
    if (vqid <= 0) {
      free(shadow);
      free(read_value);
    }
    return vqid > 0 ? (int32_t)GOW3GPU_GNM_ERROR : vqid;
  }
  ComputeQueue *queue = &g_compute_queues[vqid];
  queue->ring_guest = ring_base_guest;
  queue->ring_size_dw = ring_size_dw;
  queue->read_ptr_guest = read_ptr_guest;
  queue->shadow = (uint32_t *)shadow;
  queue->read_value = read_value;
  queue->next_offs_dw = 0;
  queue->mirrored = 0;
  const uint32_t zero = 0;
  (void)g_backend_memory_api.writeback(g_backend_memory_api.user_context, read_ptr_guest,
                                       &zero, sizeof(zero));
  queue->mapped = 1;
  pthread_mutex_unlock(&g_compute_mutex);
  if (compute_trace()) {
    static unsigned traced_maps;
    if (traced_maps < 64) {
      ++traced_maps;
      fprintf(stderr,
              "[gow3gpu-route] sceGnmMapComputeQueue ok: pipe %u queue %u ring 0x%llx (%u dw) "
              "read ptr 0x%llx -> vqid %d\n",
              pipe_id, queue_id, (unsigned long long)ring_base_guest, ring_size_dw,
              (unsigned long long)read_ptr_guest, vqid);
    }
  }
  int expected = 0;
  if (atomic_compare_exchange_strong(&g_compute_mirror_started, &expected, 1)) {
    pthread_t thread;
    if (pthread_create(&thread, NULL, compute_mirror_thread, NULL) == 0)
      pthread_detach(thread);
  }
  return vqid;
}

int32_t ps4_gow3gpu_unmap_compute_queue(uint32_t vqid) {
  if (!ps4_gow3gpu_compute_backend_active() || !vqid || vqid > GOW3GPU_MAX_COMPUTE_QUEUES)
    return (int32_t)GOW3GPU_GNM_ERROR;
  pthread_mutex_lock(&g_compute_mutex);
  ComputeQueue *queue = &g_compute_queues[vqid];
  int32_t result = (int32_t)GOW3GPU_GNM_ERROR;
  if (queue->mapped) {
    /* Everything handed over is read before the storage goes away. */
    if (g_backend_wait_idle) (void)g_backend_wait_idle();
    compute_mirror_read_pointers_locked();
    result = g_compute_unmap(vqid);
    /* Free only on ORBIS_OK: the GPU library drops the queue then. On refusal it may still
     * reference the shadow ring and read pointer, so the queue stays as it is. */
    if (result == 0) {
      free(queue->shadow);
      free(queue->read_value);
      memset(queue, 0, sizeof(*queue));
    } else {
      fprintf(stderr, "[gow3gpu-route] compute queue %u unmap refused: 0x%x\n", vqid,
              (unsigned)result);
    }
  }
  pthread_mutex_unlock(&g_compute_mutex);
  return result;
}

void ps4_gow3gpu_ding_dong(uint32_t vqid, uint32_t next_offs_dw) {
  if (!ps4_gow3gpu_compute_backend_active() || !vqid || vqid > GOW3GPU_MAX_COMPUTE_QUEUES)
    return;
  pthread_mutex_lock(&g_compute_mutex);
  ComputeQueue *queue = &g_compute_queues[vqid];
  if (!queue->mapped || next_offs_dw >= queue->ring_size_dw ||
      next_offs_dw == queue->next_offs_dw) {
    pthread_mutex_unlock(&g_compute_mutex);
    return;
  }
  /* Copy [previous end, new end) of the guest ring, in two parts when it wraps. */
  const uint32_t begin = queue->next_offs_dw;
  const uint32_t first_end =
      (next_offs_dw > begin) ? next_offs_dw : queue->ring_size_dw;
  int ok = read_guest(&g_backend_memory_api,
                      queue->ring_guest + (uint64_t)begin * sizeof(uint32_t),
                      queue->shadow + begin,
                      (uint64_t)(first_end - begin) * sizeof(uint32_t));
  if (ok && next_offs_dw < begin && next_offs_dw != 0)
    ok = read_guest(&g_backend_memory_api, queue->ring_guest, queue->shadow,
                    (uint64_t)next_offs_dw * sizeof(uint32_t));
  if (!ok) {
    pthread_mutex_unlock(&g_compute_mutex);
    fprintf(stderr, "[gow3gpu-route] compute queue %u: ring read failed (%u -> %u)\n", vqid,
            begin, next_offs_dw);
    return;
  }
  queue->next_offs_dw = next_offs_dw;
  static unsigned traced;
  if (compute_trace() && traced < 64) {
    ++traced;
    fprintf(stderr, "[gow3gpu-route] DingDong vqueue %u: %u -> %u (first words %08x %08x)\n",
            vqid, begin, next_offs_dw, queue->shadow[begin],
            queue->shadow[(begin + 1) % queue->ring_size_dw]);
  }
  pthread_mutex_unlock(&g_compute_mutex);
  /* Outside the lock: the library may wait here for the GPU to finish the previous frame. */
  g_compute_ding_dong(vqid, next_offs_dw);
}
'''
        adapter.write_text(adapter_text.rstrip("\n") + "\n" + implementation, encoding="utf-8")

    loader_text = loader.read_text(encoding="utf-8")
    if "ps4_gow3gpu_install_compute_backend" not in loader_text:
        old = '''    fprintf(stderr, "[gow3gpu-route] candidate submission route installation failed\\n");
    return -1;
  }
'''
        new = old + '''
  {
    const uintptr_t map_queue = resolve("29oKvKXzEZo#libSceGnmDriver#libSceGnmDriver");
    const uintptr_t unmap_queue = resolve("ArSg-TGinhk#libSceGnmDriver#libSceGnmDriver");
    const uintptr_t ding_dong = resolve("bX5IbRvECXk#libSceGnmDriver#libSceGnmDriver");
    if (!map_queue || !unmap_queue || !ding_dong ||
        ps4_gow3gpu_install_compute_backend((Ps4Gow3GpuMapComputeQueueFn)map_queue,
                                            (Ps4Gow3GpuUnmapComputeQueueFn)unmap_queue,
                                            (Ps4Gow3GpuDingDongFn)ding_dong) != 0)
      fprintf(stderr, "[gow3gpu-route] compute queues are not routed to the candidate\\n");
  }
'''
        if loader_text.count(old) != 1:
            raise SystemExit(f"could not find the submission route installation in {loader}")
        loader.write_text(loader_text.replace(old, new, 1), encoding="utf-8")

    driver_text = driver.read_text(encoding="utf-8")
    if "ps4_gow3gpu_ding_dong" not in driver_text:
        replacements = (
            ('''void sceGnmDingDong(uint32_t gnm_vqid, uint32_t next_offs_dw) {
    (void)gnm_vqid;
    (void)next_offs_dw;
}''',
             '''void sceGnmDingDong(uint32_t gnm_vqid, uint32_t next_offs_dw) {
    if (ps4_gow3gpu_compute_backend_active())
        ps4_gow3gpu_ding_dong(gnm_vqid, next_offs_dw);
}'''),
            ('''    (void)gnm_vqid;
    (void)next_offs_dw;
    (void)workload_id;
}''',
             '''    (void)workload_id;
    sceGnmDingDong(gnm_vqid, next_offs_dw);
}'''),
            ('''    (void)pipe_id;
    (void)queue_id;
    (void)ring_base_addr;
    (void)ring_size_dw;
    (void)read_ptr_addr;
    return ORBIS_GNM_OK;
}''',
             '''    if (ps4_gow3gpu_compute_backend_active())
        return ps4_gow3gpu_map_compute_queue(pipe_id, queue_id, ring_base_addr, ring_size_dw,
                                             read_ptr_addr);
    return ORBIS_GNM_OK;
}'''),
            ('''    (void)pipe_id;
    (void)queue_id;
    return ORBIS_GNM_OK;
}

int32_t sceGnmComputeWaitSemaphore(void) {''',
             '''    (void)queue_id;
    /* The guest ABI is sceGnmUnmapComputeQueue(vqueueId): the first argument. */
    if (ps4_gow3gpu_compute_backend_active())
        return ps4_gow3gpu_unmap_compute_queue(pipe_id);
    return ORBIS_GNM_OK;
}

int32_t sceGnmComputeWaitSemaphore(void) {'''),
        )
        for old, new in replacements:
            if driver_text.count(old) != 1:
                raise SystemExit(f"could not find {old.splitlines()[0]!r} stub in {driver}")
            driver_text = driver_text.replace(old, new, 1)
        driver.write_text(driver_text, encoding="utf-8")


def patch_stall_diagnostics(path: Path) -> None:
    """Report exact translated host PCs when the runtime stalls without a frame."""
    source = path.read_text(encoding="utf-8")
    if "host %s+0x%llx (pc=0x%llx)" in source:
        return
    old = '''    const char *sym = "?";
    uint64_t pc = 0;
    mach_port_t port = pthread_mach_thread_np(t->host_thread);
    arm_thread_state64_t st;
    mach_msg_type_number_t cnt = ARM_THREAD_STATE64_COUNT;
    if (port != MACH_PORT_NULL &&
        thread_get_state(port, ARM_THREAD_STATE64, (thread_state_t)&st, &cnt) == KERN_SUCCESS) {
      pc = (uint64_t)arm_thread_state64_get_pc(st);
      Dl_info di;
      if (dladdr((void *)pc, &di) && di.dli_sname) sym = di.dli_sname;
    }'''
    new = '''    const char *sym = "?";
    uint64_t pc = 0;
    uint64_t symbol_pc = 0;
    mach_port_t port = pthread_mach_thread_np(t->host_thread);
    arm_thread_state64_t st;
    mach_msg_type_number_t cnt = ARM_THREAD_STATE64_COUNT;
    if (port != MACH_PORT_NULL &&
        thread_get_state(port, ARM_THREAD_STATE64, (thread_state_t)&st, &cnt) == KERN_SUCCESS) {
      pc = (uint64_t)arm_thread_state64_get_pc(st);
      Dl_info di;
      if (dladdr((void *)pc, &di) && di.dli_sname) {
        sym = di.dli_sname;
        symbol_pc = (uint64_t)(uintptr_t)di.dli_saddr;
      }
    }'''
    if source.count(old) != 1:
        raise SystemExit(f"could not find the stall thread PC lookup in {path}")
    source = source.replace(old, new, 1)
    old = '''    fprintf(stderr, "[stall]   %-28s last shim 0x%llx  mxcsr 0x%x%s  host %s\\n", t->name[0] ? t->name : "unnamed",
            (unsigned long long)run->rip, run->mxcsr, run != t->ctx ? " (fiber)" : "", sym);'''
    new = '''    fprintf(stderr, "[stall]   %-28s last shim 0x%llx  mxcsr 0x%x%s  host %s+0x%llx (pc=0x%llx)\\n",
            t->name[0] ? t->name : "unnamed", (unsigned long long)run->rip, run->mxcsr,
            run != t->ctx ? " (fiber)" : "", sym,
            (unsigned long long)(pc >= symbol_pc ? pc - symbol_pc : 0),
            (unsigned long long)pc);'''
    if source.count(old) != 1:
        raise SystemExit(f"could not find the stall thread report in {path}")
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def patch_pad_read_trace(path: Path) -> None:
    """Trace controller reads and button transitions while SDL/input scripts run."""
    source = path.read_text(encoding="utf-8")
    marker = "int32_t scePadReadState(int32_t handle, OrbisPadData *data) {\n"
    traced = marker + '''  static unsigned trace_count;
  if (getenv("UNCHARTED_INPUT_TRACE") && trace_count < 8) {
    fprintf(stderr, "[uncharted-arm] scePadReadState call %u handle=%d\\n",
            ++trace_count, handle);
    fflush(stderr);
  }
'''
    if traced not in source:
        if source.count(marker) != 1:
            raise SystemExit(f"could not find scePadReadState definition in {path}")
        source = source.replace(marker, traced, 1)
    button_marker = "  data->buttons = buttons;\n"
    button_trace = button_marker + '''  static uint32_t uncharted_last_buttons;
  static unsigned uncharted_button_trace_count;
  if (getenv("UNCHARTED_INPUT_TRACE") && uncharted_button_trace_count < 32 &&
      buttons != uncharted_last_buttons) {
    fprintf(stderr, "[uncharted-arm] pad buttons=0x%08x\\n", buttons);
    fflush(stderr);
    ++uncharted_button_trace_count;
  }
  uncharted_last_buttons = buttons;
'''
    if button_trace not in source:
        if source.count(button_marker) != 1:
            raise SystemExit(f"could not find final pad button assignment in {path}")
        source = source.replace(button_marker, button_trace, 1)
    path.write_text(source, encoding="utf-8")


def patch_aio_guest_read_writeback(path: Path) -> None:
    """Read AIO data through host memory before copying into GPU-tracked guest pages."""
    source = path.read_text(encoding="utf-8")
    marker = "static void execute_read_request(GuestContext *ctx, const OrbisKernelAioRWRequest *req) {"
    next_marker = "// Helper to execute write request"
    start = source.find(marker)
    if start < 0:
        if "recomp_guest_memory_write(ctx, req->buf" in source:
            return
        raise SystemExit(f"could not find AIO read request helper in {path}")
    end = source.find(next_marker, start)
    if end < 0:
        raise SystemExit(f"could not find the end of the AIO read request helper in {path}")
    existing = source[start:end]
    if "recomp_guest_memory_write(ctx, req->buf" in existing:
        return
    replacement = '''static void execute_read_request(GuestContext *ctx, const OrbisKernelAioRWRequest *req) {
    if (!req) return;
    int fd = req->fd;
    const uint64_t guest_buf = req->buf;
    const uint64_t guest_result = req->result;
    if (req->nbyte < 0) {
        if (guest_result) {
            const OrbisKernelAioResult result = {
                .returnValue = -EINVAL,
                .state = ORBIS_KERNEL_AIO_STATE_ABORTED,
            };
            (void)recomp_guest_memory_write(ctx, guest_result, &result, sizeof(result));
        }
        return;
    }
    const size_t nbyte = (size_t)req->nbyte;
    const off_t offset = (off_t)req->offset;
    const size_t bounce_size = nbyte < (4u << 20) ? nbyte : (4u << 20);
    unsigned char *bounce = bounce_size ? (unsigned char *)malloc(bounce_size) : NULL;
    size_t total = 0;
    int read_error = bounce_size && !bounce ? ENOMEM : 0;

    if (!read_error && nbyte) {
        recomp_notify_host_write(guest_buf, nbyte);
        while (total < nbyte) {
            const size_t want = nbyte - total < bounce_size ? nbyte - total : bounce_size;
            ssize_t ret;
            do {
                ret = pread(fd, bounce, want, offset + (off_t)total);
            } while (ret < 0 && errno == EINTR);
            if (ret < 0) {
                read_error = errno;
                break;
            }
            if (ret == 0) break;
            if (guest_buf > UINT64_MAX - total ||
                !recomp_guest_memory_write(ctx, guest_buf + total, bounce, (size_t)ret)) {
                read_error = EFAULT;
                break;
            }
            total += (size_t)ret;
            if ((size_t)ret < want) break;
        }
    }
    free(bounce);

    if (guest_result) {
        const OrbisKernelAioResult result = {
            .returnValue = read_error ? -(int64_t)read_error : (int64_t)total,
            .state = read_error ? ORBIS_KERNEL_AIO_STATE_ABORTED : ORBIS_KERNEL_AIO_STATE_COMPLETED,
        };
        (void)recomp_guest_memory_write(ctx, guest_result, &result, sizeof(result));
    }
    if (read_error) {
        static unsigned trace_count;
        if (getenv("UNCHARTED_AIO_TRACE") &&
            __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED) < 32) {
            fprintf(stderr,
                    "[uncharted-arm] AIO read failed: fd=%d guest=0x%llx bytes=%zu offset=%lld errno=%d\\n",
                    fd, (unsigned long long)guest_buf, nbyte,
                    (long long)offset, read_error);
            fflush(stderr);
        }
    }
}

'''
    source = source[:start] + replacement + source[end:]
    path.write_text(source, encoding="utf-8")


def patch_guest_read_syscalls(path: Path) -> None:
    """Bounce host read/readv results before copying them into protected guest pages."""
    source = path.read_text(encoding="utf-8")
    marker = "// POSIX writev(fd, iov, iovcnt)\n"
    helpers = r'''static ssize_t uncharted_read_guest_buffer(GuestContext *ctx, int fd,
                                              uint64_t guest_addr, size_t count,
                                              off_t offset, int positioned,
                                              int read_only_mapping) {
  static __thread unsigned char *bounce;
  static __thread size_t bounce_capacity;
  static const unsigned char empty_buffer;
  if (count > bounce_capacity) {
    unsigned char *grown = (unsigned char *)realloc(bounce, count);
    if (!grown) return -1;
    bounce = grown;
    bounce_capacity = count;
  }
  void *host_buffer = count ? (void *)bounce : (void *)&empty_buffer;
  recomp_notify_host_write(guest_addr, count);
  ssize_t ret;
  do {
    ret = positioned ? pread(fd, host_buffer, count, offset)
                     : read(fd, host_buffer, count);
  } while (ret < 0 && errno == EINTR);
  if (ret > 0) {
    const int copied = read_only_mapping
        ? recomp_guest_gpu_memory_write(ctx, guest_addr, host_buffer, (size_t)ret)
        : recomp_guest_memory_write(ctx, guest_addr, host_buffer, (size_t)ret);
    if (!copied) {
      errno = EFAULT;
      return -1;
    }
    if (read_only_mapping)
      recomp_notify_host_write(guest_addr, (size_t)ret);
  }
  return ret;
}

static ssize_t uncharted_read_guest_iov(GuestContext *ctx, int fd,
                                        const struct guest_iovec *guest_iov,
                                        int iovcnt, off_t offset,
                                        int positioned) {
  size_t total = 0;
  for (int i = 0; i < iovcnt; ++i) {
    if (guest_iov[i].iov_len > SIZE_MAX - total) {
      errno = EINVAL;
      return -1;
    }
    total += (size_t)guest_iov[i].iov_len;
  }
  unsigned char *bounce = (unsigned char *)malloc(total ? total : 1);
  if (!bounce) return -1;
  struct iovec host_iov[iovcnt];
  size_t cursor = 0;
  for (int i = 0; i < iovcnt; ++i) {
    const size_t length = (size_t)guest_iov[i].iov_len;
    host_iov[i].iov_base = bounce + cursor;
    host_iov[i].iov_len = length;
    recomp_notify_host_write(guest_iov[i].iov_base, length);
    cursor += length;
  }
  ssize_t ret;
  do {
    ret = positioned ? preadv(fd, host_iov, iovcnt, offset)
                     : readv(fd, host_iov, iovcnt);
  } while (ret < 0 && errno == EINTR);
  if (ret > 0) {
    size_t remaining = (size_t)ret;
    cursor = 0;
    for (int i = 0; i < iovcnt && remaining; ++i) {
      const size_t length = (size_t)guest_iov[i].iov_len;
      const size_t copied = remaining < length ? remaining : length;
      if (copied && !recomp_guest_memory_write(ctx, guest_iov[i].iov_base,
                                               bounce + cursor, copied)) {
        errno = EFAULT;
        ret = -1;
        break;
      }
      cursor += length;
      remaining -= copied;
    }
  }
  free(bounce);
  return ret;
}

'''
    if "uncharted_read_guest_buffer(" not in source:
        if source.count(marker) != 1:
            raise SystemExit(f"could not find guest iovec helper insertion point in {path}")
        source = source.replace(marker, helpers + marker, 1)

    mmap_read = '''      recomp_notify_host_write(alloc_addr, len);
      PS4_HITCH_TIMED(PS4_HITCH_IO, nread = pread(fd, ctx->mem_base + alloc_addr, len, offset));
      if (nread > 0) recomp_notify_host_write(alloc_addr, (size_t)nread);'''
    mmap_read_new = '''      PS4_HITCH_TIMED(PS4_HITCH_IO,
                      nread = uncharted_read_guest_buffer(ctx, fd, alloc_addr, len,
                                                          offset, 1, 1));'''
    if mmap_read in source:
        source = source.replace(mmap_read, mmap_read_new)
    syscall_mmap_read = "        PS4_HITCH_TIMED(PS4_HITCH_IO, nread = pread(fd, ctx->mem_base + alloc_addr, len, offset));"
    syscall_mmap_read_new = '''        PS4_HITCH_TIMED(PS4_HITCH_IO,
                        nread = uncharted_read_guest_buffer(ctx, fd, alloc_addr, len,
                                                            offset, 1, 1));'''
    if syscall_mmap_read in source:
        source = source.replace(syscall_mmap_read, syscall_mmap_read_new, 1)
    if source.count("nread = pread(fd, ctx->mem_base + alloc_addr, len, offset)"):
        raise SystemExit(f"unpatched direct mmap file reads remain in {path}")

    read_body = '''  ssize_t ret;
  recomp_notify_host_write(buf_addr, count);
  PS4_HITCH_TIMED(PS4_HITCH_IO, ret = read(fd, ctx->mem_base + buf_addr, count));
  if (ret > 0) recomp_notify_host_write(buf_addr, (size_t)ret);'''
    read_body_new = '''  ssize_t ret;
  PS4_HITCH_TIMED(PS4_HITCH_IO,
                  ret = uncharted_read_guest_buffer(ctx, fd, buf_addr, count,
                                                    0, 0, 0));'''
    if read_body in source:
        source = source.replace(read_body, read_body_new, 1)
    if read_body in source:
        raise SystemExit(f"second direct read body remains in {path}")

    pread_body = '''  ssize_t ret;
  recomp_notify_host_write(buf_addr, nbytes);
  PS4_HITCH_TIMED(PS4_HITCH_IO, ret = pread(fd, ctx->mem_base + buf_addr, nbytes, offset));
  if (ret > 0) recomp_notify_host_write(buf_addr, (size_t)ret);'''
    pread_body_new = '''  ssize_t ret;
  PS4_HITCH_TIMED(PS4_HITCH_IO,
                  ret = uncharted_read_guest_buffer(ctx, fd, buf_addr, nbytes,
                                                    offset, 1, 0));'''
    if pread_body in source:
        source = source.replace(pread_body, pread_body_new, 1)

    readv_body = '''  struct guest_iovec *guest_iov =
      (struct guest_iovec *)(ctx->mem_base + iov_addr);
  struct iovec host_iov[iovcnt];

  for (int i = 0; i < iovcnt; i++) {
    host_iov[i].iov_base = ctx->mem_base + guest_iov[i].iov_base;
    host_iov[i].iov_len = (size_t)guest_iov[i].iov_len;
    recomp_notify_host_write(guest_iov[i].iov_base, host_iov[i].iov_len);
  }

  ssize_t ret = readv(fd, host_iov, iovcnt);
  for (int i = 0; ret > 0 && i < iovcnt; i++)
    recomp_notify_host_write(guest_iov[i].iov_base, host_iov[i].iov_len);'''
    readv_body_new = '''  struct guest_iovec *guest_iov =
      (struct guest_iovec *)(ctx->mem_base + iov_addr);
  ssize_t ret;
  PS4_HITCH_TIMED(PS4_HITCH_IO,
                  ret = uncharted_read_guest_iov(ctx, fd, guest_iov,
                                                 iovcnt, 0, 0));'''
    if readv_body in source:
        source = source.replace(readv_body, readv_body_new, 1)

    # Use explicit function-block replacements for the vectored shims below.
    readv_start = source.find("void shim_readv(GuestContext *ctx) {")
    pread_start = source.find("void shim_sceKernelPreadv(GuestContext *ctx) {")
    if readv_start < 0 or pread_start < 0:
        raise SystemExit(f"could not find vectored read shims in {path}")
    readv_end = source.find("// sceKernelPread(fd,", readv_start)
    if readv_end < 0:
        raise SystemExit(f"could not find end of readv shim in {path}")
    readv_block = source[readv_start:readv_end]
    if "uncharted_read_guest_iov" not in readv_block:
        readv_block = readv_block.replace(readv_body, readv_body_new, 1)
        source = source[:readv_start] + readv_block + source[readv_end:]
    pread_start = source.find("void shim_sceKernelPreadv(GuestContext *ctx) {")
    pread_end = source.find("// fcntl", pread_start)
    if pread_end < 0:
        raise SystemExit(f"could not find end of preadv shim in {path}")
    preadv_block = source[pread_start:pread_end]
    if "uncharted_read_guest_iov" not in preadv_block:
        old_vectored = readv_body.replace(
            "ssize_t ret = readv(fd, host_iov, iovcnt);",
            "ssize_t ret;\n  PS4_HITCH_TIMED(PS4_HITCH_IO, ret = preadv(fd, host_iov, iovcnt, offset));",
        )
        new_vectored = '''  struct guest_iovec *guest_iov =
      (struct guest_iovec *)(ctx->mem_base + iov_addr);
  ssize_t ret;
  PS4_HITCH_TIMED(PS4_HITCH_IO,
                  ret = uncharted_read_guest_iov(ctx, fd, guest_iov,
                                                 iovcnt, offset, 1));'''
        if old_vectored not in preadv_block:
            raise SystemExit(f"could not patch direct preadv body in {path}")
        source = source[:pread_start] + preadv_block.replace(old_vectored, new_vectored, 1) + source[pread_end:]

    syscall_read = '''    ssize_t ret;
    recomp_notify_host_write(buf, count);
    PS4_HITCH_TIMED(PS4_HITCH_IO, ret = read(fd, ctx->mem_base + buf, count));
    if (ret > 0) recomp_notify_host_write(buf, (size_t)ret);'''
    syscall_read_new = '''    ssize_t ret;
    PS4_HITCH_TIMED(PS4_HITCH_IO,
                    ret = uncharted_read_guest_buffer(ctx, fd, buf, count,
                                                      0, 0, 0));'''
    if syscall_read in source:
        source = source.replace(syscall_read, syscall_read_new, 1)

    path.write_text(source, encoding="utf-8")


def patch_sce_cond_timedwait(path: Path) -> None:
    """Translate host ETIMEDOUT to the error value expected by scePthread callers."""
    source = path.read_text(encoding="utf-8")
    start_marker = "void shim_scePthreadCondTimedwait(GuestContext *ctx) {"
    end_marker = "void shim_scePthreadCondattrInit(GuestContext *ctx) {"
    if source.count(start_marker) != 1 or source.count(end_marker) != 1:
        raise SystemExit(f"could not isolate scePthreadCondTimedwait in {path}")
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    body = source[start:end]
    translated = "ctx->rax = (uint64_t)(int64_t)(ret == ETIMEDOUT ? (int32_t)0x8002003c : ret);"
    if translated not in body:
        old = "ctx->rax = (uint64_t)ret;"
        if body.count(old) != 1:
            raise SystemExit(f"could not find the scePthreadCondTimedwait result in {path}")
        body = body.replace(old, translated, 1)
        path.write_text(source[:start] + body + source[end:], encoding="utf-8")


def patch_sce_cond_trace(path: Path) -> None:
    """Add bounded opt-in traces to diagnose guest condition-variable wakeups."""
    source = path.read_text(encoding="utf-8")
    if "static int uncharted_sync_trace_enabled(void)" not in source:
        include_marker = "#include <time.h>\n"
        if source.count(include_marker) != 1:
            raise SystemExit(f"could not find time.h include in {path}")
        source = source.replace(include_marker, include_marker + "#include <stdio.h>\n#include <stdlib.h>\n", 1)
        helper_marker = "static pthread_mutex_t g_cond_map_lock = PTHREAD_MUTEX_INITIALIZER;\n"
        helper = helper_marker + '''
static pthread_once_t uncharted_sync_trace_once = PTHREAD_ONCE_INIT;
static int uncharted_sync_trace_enabled_value;

static void uncharted_sync_trace_init(void) {
  const char *value = getenv("UNCHARTED_SYNC_TRACE");
  uncharted_sync_trace_enabled_value = value && value[0] && value[0] != '0';
}

static int uncharted_sync_trace_enabled(void) {
  pthread_once(&uncharted_sync_trace_once, uncharted_sync_trace_init);
  return uncharted_sync_trace_enabled_value;
}
'''
        if source.count(helper_marker) != 1:
            raise SystemExit(f"could not find condition-variable map in {path}")
        source = source.replace(helper_marker, helper, 1)

    for kind, label in (("Signal", "signal"), ("Broadcast", "broadcast")):
        marker = f"void shim_scePthreadCond{kind}(GuestContext *ctx) {{\n"
        trace = marker + f'''  if (uncharted_sync_trace_enabled()) {{
    static unsigned trace_count;
    unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
    if (n < 96) {{
      uint64_t cond_addr = ctx->rdi;
      uint64_t cond_obj = resolve_cond_obj(ctx, cond_addr, 0);
      fprintf(stderr, "[uncharted-sync] {label} thread=%llu guest=0x%llx object=0x%llx\\n",
              (unsigned long long)ctx->thread_id, (unsigned long long)cond_addr,
              (unsigned long long)cond_obj);
      fflush(stderr);
    }}
  }}
'''
        if f"[uncharted-sync] {label}" not in source:
            if source.count(marker) != 1:
                raise SystemExit(f"could not find scePthreadCond{kind} wrapper in {path}")
            source = source.replace(marker, trace, 1)

    timedwait_marker = "  int ret = pthread_cond_timedwait(c, m, &ts);\n"
    timedwait_trace = timedwait_marker + '''  if (uncharted_sync_trace_enabled()) {
    static unsigned trace_count;
    unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
    if (n < 192) {
      const int32_t ps4_ret = ret == ETIMEDOUT ? (int32_t)0x8002003c : ret;
      fprintf(stderr,
              "[uncharted-sync] timedwait thread=%llu guest_cond=0x%llx object=0x%llx "
              "guest_mutex=0x%llx object=0x%llx usec=%llu host_ret=%d ps4_ret=0x%x\\n",
              (unsigned long long)ctx->thread_id, (unsigned long long)cond_addr,
              (unsigned long long)cond_obj,
              (unsigned long long)mtx_addr, (unsigned long long)mtx_obj,
              (unsigned long long)usec, ret, (unsigned int)ps4_ret);
      fflush(stderr);
    }
  }
'''
    if "[uncharted-sync] timedwait" not in source:
        if source.count(timedwait_marker) != 1:
            raise SystemExit(f"could not find timed condition wait in {path}")
        source = source.replace(timedwait_marker, timedwait_trace, 1)

    path.write_text(source, encoding="utf-8")


def patch_guest_callback_trace(root: Path) -> None:
    """Add an opt-in, register-preserving marker when scene job 0x9d690 is dispatched."""
    trampoline = root / "trampoline_arm64.s"
    source = trampoline.read_text(encoding="utf-8")
    marker = "    // UNCHARTED_JOB_CALLBACK_TRACE\n"
    if marker not in source:
        br_marker = "    br   x16\n.endm"
        if source.count(br_marker) != 1:
            raise SystemExit(f"could not locate the guest dispatch branch in {trampoline}")
        trace = '''    // UNCHARTED_JOB_CALLBACK_TRACE
    // Scene callback 0x9d690 should release main's per-job completion counter.
    movz x17, #0xd690
    movk x17, #0x9, lsl #16
    cmp  x0, x17
    b.ne 98f
    sub  sp, sp, #688
    stp  x0, x1, [sp, #0]
    stp  x2, x3, [sp, #16]
    stp  x4, x5, [sp, #32]
    stp  x6, x7, [sp, #48]
    stp  x8, x9, [sp, #64]
    stp  x10, x11, [sp, #80]
    stp  x12, x13, [sp, #96]
    stp  x14, x15, [sp, #112]
    stp  x16, x17, [sp, #128]
    stp  x18, x29, [sp, #144]
    stp  x30, xzr, [sp, #160]
    stp  q0, q1, [sp, #176]
    stp  q2, q3, [sp, #208]
    stp  q4, q5, [sp, #240]
    stp  q6, q7, [sp, #272]
    stp  q8, q9, [sp, #304]
    stp  q10, q11, [sp, #336]
    stp  q12, q13, [sp, #368]
    stp  q14, q15, [sp, #400]
    stp  q16, q17, [sp, #432]
    stp  q18, q19, [sp, #464]
    stp  q20, q21, [sp, #496]
    stp  q22, q23, [sp, #528]
    stp  q24, q25, [sp, #560]
    stp  q26, q27, [sp, #592]
    stp  q28, q29, [sp, #624]
    stp  q30, q31, [sp, #656]
    bl   _uncharted_trace_guest_callback
    ldp  q0, q1, [sp, #176]
    ldp  q2, q3, [sp, #208]
    ldp  q4, q5, [sp, #240]
    ldp  q6, q7, [sp, #272]
    ldp  q8, q9, [sp, #304]
    ldp  q10, q11, [sp, #336]
    ldp  q12, q13, [sp, #368]
    ldp  q14, q15, [sp, #400]
    ldp  q16, q17, [sp, #432]
    ldp  q18, q19, [sp, #464]
    ldp  q20, q21, [sp, #496]
    ldp  q22, q23, [sp, #528]
    ldp  q24, q25, [sp, #560]
    ldp  q26, q27, [sp, #592]
    ldp  q28, q29, [sp, #624]
    ldp  q30, q31, [sp, #656]
    ldp  x0, x1, [sp, #0]
    ldp  x2, x3, [sp, #16]
    ldp  x4, x5, [sp, #32]
    ldp  x6, x7, [sp, #48]
    ldp  x8, x9, [sp, #64]
    ldp  x10, x11, [sp, #80]
    ldp  x12, x13, [sp, #96]
    ldp  x14, x15, [sp, #112]
    ldp  x16, x17, [sp, #128]
    ldp  x18, x29, [sp, #144]
    ldp  x30, xzr, [sp, #160]
    add  sp, sp, #688
    and  x17, x0, #0xffff
98:
    br   x16
.endm'''
        source = source.replace(br_marker, trace, 1)
        trampoline.write_text(source, encoding="utf-8")

    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    if "void uncharted_trace_guest_callback(void)" not in source:
        if "#include <stdio.h>" not in source:
            include_marker = "#include <stdlib.h>\n"
            if source.count(include_marker) != 1:
                raise SystemExit(f"could not find standard library includes in {syscalls}")
            source = source.replace(include_marker, include_marker + "#include <stdio.h>\n", 1)
        source += '''

void uncharted_trace_guest_callback(void) {
  const char *enabled = getenv("UNCHARTED_JOB_CALLBACK_TRACE");
  if (!enabled || !*enabled || *enabled == '0') return;
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 32) {
    fprintf(stderr, "[uncharted-job] callback 0x9d690 entered thread=%s\\n",
            recomp_get_current_thread_name());
    fflush(stderr);
  }
}
'''
        syscalls.write_text(source, encoding="utf-8")


def _arm64_preserving_trace_call(symbol: str, args: list[str]) -> str:
    """Call a small C diagnostic from guest code without disturbing the emulated CPU state."""
    lines = [
        # q30/q31 occupy bytes 656..687; keep NZCV and FPCR in their own aligned
        # slots after them. 704 bytes accidentally placed NZCV over q31's high half.
        "    sub sp, sp, #720",
        "    stp x0, x1, [sp, #0]",
        "    stp x2, x3, [sp, #16]",
        "    stp x4, x5, [sp, #32]",
        "    stp x6, x7, [sp, #48]",
        "    stp x8, x9, [sp, #64]",
        "    stp x10, x11, [sp, #80]",
        "    stp x12, x13, [sp, #96]",
        "    stp x14, x15, [sp, #112]",
        "    stp x16, x17, [sp, #128]",
        "    stp x18, x29, [sp, #144]",
        "    stp x30, xzr, [sp, #160]",
        "    stp q0, q1, [sp, #176]",
        "    stp q2, q3, [sp, #208]",
        "    stp q4, q5, [sp, #240]",
        "    stp q6, q7, [sp, #272]",
        "    stp q8, q9, [sp, #304]",
        "    stp q10, q11, [sp, #336]",
        "    stp q12, q13, [sp, #368]",
        "    stp q14, q15, [sp, #400]",
        "    stp q16, q17, [sp, #432]",
        "    stp q18, q19, [sp, #464]",
        "    stp q20, q21, [sp, #496]",
        "    stp q22, q23, [sp, #528]",
        "    stp q24, q25, [sp, #560]",
        "    stp q26, q27, [sp, #592]",
        "    stp q28, q29, [sp, #624]",
        "    stp q30, q31, [sp, #656]",
        "    mrs x16, nzcv",
        "    str x16, [sp, #688]",
        "    mrs x16, fpcr",
        "    str x16, [sp, #696]",
    ]
    lines.extend(f"    mov x{index}, {register}" for index, register in enumerate(args))
    lines.extend(
        [
            f"    bl _{symbol}",
            "    ldr x16, [sp, #696]",
            "    msr fpcr, x16",
            "    ldr x16, [sp, #688]",
            "    msr nzcv, x16",
            "    ldp q0, q1, [sp, #176]",
            "    ldp q2, q3, [sp, #208]",
            "    ldp q4, q5, [sp, #240]",
            "    ldp q6, q7, [sp, #272]",
            "    ldp q8, q9, [sp, #304]",
            "    ldp q10, q11, [sp, #336]",
            "    ldp q12, q13, [sp, #368]",
            "    ldp q14, q15, [sp, #400]",
            "    ldp q16, q17, [sp, #432]",
            "    ldp q18, q19, [sp, #464]",
            "    ldp q20, q21, [sp, #496]",
            "    ldp q22, q23, [sp, #528]",
            "    ldp q24, q25, [sp, #560]",
            "    ldp q26, q27, [sp, #592]",
            "    ldp q28, q29, [sp, #624]",
            "    ldp q30, q31, [sp, #656]",
            "    ldp x0, x1, [sp, #0]",
            "    ldp x2, x3, [sp, #16]",
            "    ldp x4, x5, [sp, #32]",
            "    ldp x6, x7, [sp, #48]",
            "    ldp x8, x9, [sp, #64]",
            "    ldp x10, x11, [sp, #80]",
            "    ldp x12, x13, [sp, #96]",
            "    ldp x14, x15, [sp, #112]",
            "    ldp x16, x17, [sp, #128]",
            "    ldp x18, x29, [sp, #144]",
            "    ldp x30, xzr, [sp, #160]",
            "    add sp, sp, #720",
        ]
    )
    return "\n".join(lines) + "\n"


def _repair_trace_call_frame(source: str, marker: str, terminator: str, path: Path) -> str:
    """Repair an already-injected trace block so rerunning the patcher is safe."""
    start = source.find(marker)
    if start < 0:
        return source
    end = source.find(terminator, start + len(marker))
    if end < 0:
        raise SystemExit(f"could not find the end of trace block {marker.strip()} in {path}")
    block = source[start:end]
    repaired = block.replace("sub sp, sp, #704", "sub sp, sp, #720")
    repaired = repaired.replace("add sp, sp, #704", "add sp, sp, #720")
    repaired = repaired.replace("[sp, #672]", "[sp, #688]")
    repaired = repaired.replace("[sp, #680]", "[sp, #696]")
    return source[:start] + repaired + source[end:]


def patch_event_ring_trace(root: Path) -> None:
    """Trace the awaited GPU/event sequence and the guest interrupt-ring publisher."""
    wait_path = root / "code_013.opt.s"
    wait_source = wait_path.read_text(encoding="utf-8")
    wait_marker = "    // UNCHARTED_EVENT_WAIT_TRACE\n"
    if wait_marker not in wait_source:
        call_marker = "    // 0xf1da6: CALL .+2495861\n"
        if wait_source.count(call_marker) != 1:
            raise SystemExit(f"could not find event wait call at 0xf1da6 in {wait_path}")
        wait_source = wait_source.replace(
            call_marker,
            wait_marker
            + "    // Args: event object, target, compare mode, ring sequence.\n"
            + _arm64_preserving_trace_call(
                "uncharted_trace_event_wait", ["x24", "x23", "x22", "x20"]
            )
            + call_marker,
            1,
        )
    wait_source = _repair_trace_call_frame(
        wait_source, wait_marker, "    // 0xf1da6: CALL .+2495861\n", wait_path
    )

    tick_marker = "    // UNCHARTED_EOP_TICK_WAIT_TRACE\n"
    if tick_marker not in wait_source:
        loop_marker = "L_fn_0xf1c10_loc_0xf1dc0:\n"
        if wait_source.count(loop_marker) != 1:
            raise SystemExit(f"could not find frame EOP wait loop in {wait_path}")
        wait_source = wait_source.replace(
            loop_marker,
            loop_marker
            + tick_marker
            + "    // Args: guest frame object and observed zero EOP tick.\n"
            + _arm64_preserving_trace_call(
                "uncharted_trace_eop_tick_wait", ["x20", "x17"]
            ),
            1,
        )
    wait_source = _repair_trace_call_frame(
        wait_source, tick_marker, "    // 0xf1dc0: MOV EDI, 0x1\n", wait_path
    )
    wait_path.write_text(wait_source, encoding="utf-8")

    publisher_path = root / "code_052.opt.s"
    publisher_source = publisher_path.read_text(encoding="utf-8")
    entry_marker = "    // UNCHARTED_EVENT_HANDLER_TRACE\n"
    if entry_marker not in publisher_source:
        handler_label = "L_fn_0x40a510_loc_0x40a510:\n"
        if publisher_source.count(handler_label) != 1:
            raise SystemExit(f"could not find event handler entry in {publisher_path}")
        publisher_source = publisher_source.replace(
            handler_label,
            handler_label
            + entry_marker
            + "    // Entry args: event packet, subscriber context, arg3, arg4.\n"
            + _arm64_preserving_trace_call(
                "uncharted_trace_event_handler", ["x24", "x23", "x22", "x21"]
            ),
            1,
        )
    publisher_source = _repair_trace_call_frame(
        publisher_source, entry_marker, "    // 0x40a510: PUSH RBP\n", publisher_path
    )

    publish_marker = "    // UNCHARTED_EVENT_PUBLISH_TRACE\n"
    if publish_marker not in publisher_source:
        store_marker = "    // 0x40a737: MOV [RAX+0xa08], RCX\n"
        if publisher_source.count(store_marker) != 1:
            raise SystemExit(f"could not find event slot write at 0x40a737 in {publisher_path}")
        publisher_source = publisher_source.replace(
            store_marker,
            publish_marker
            + "    // Sequence, slot base, timestamp, ring offset, flags, queue/base pointer.\n"
            + _arm64_preserving_trace_call(
                "uncharted_trace_event_publish", ["x12", "x19", "x21", "x20", "x13", "x14"]
            )
            + store_marker,
            1,
        )
    publisher_source = _repair_trace_call_frame(
        publisher_source, publish_marker, "    // 0x40a737: MOV [RAX+0xa08], RCX\n", publisher_path
    )
    publish_after_marker = "    // UNCHARTED_EVENT_PUBLISH_AFTER_TRACE\n"
    publish_store = '''    stlr x21, [x7]\n'''
    store_comment = "    // 0x40a737: MOV [RAX+0xa08], RCX\n"
    if publisher_source.count(store_comment) != 1:
        raise SystemExit(f"could not locate the specific event timestamp store in {publisher_path}")
    store_comment_at = publisher_source.index(store_comment)
    target_store_at = publisher_source.find(publish_store, store_comment_at)
    if target_store_at < 0:
        raise SystemExit(f"could not find translated event timestamp store in {publisher_path}")
    if publish_after_marker not in publisher_source:
        publish_after = (
            publish_store
            + publish_after_marker
            + "    // Read the slot after the release store to verify the guest-visible value.\n"
            + _arm64_preserving_trace_call(
                "uncharted_trace_event_publish_after", ["x12", "x19", "x21"]
            )
        )
        publisher_source = (
            publisher_source[:target_store_at]
            + publish_after
            + publisher_source[target_store_at + len(publish_store):]
        )
    else:
        # Earlier diagnostic builds accidentally placed this readback call before the
        # release store. Move the marked block after that exact store when reapplying the
        # patcher to an already-generated tree.
        marker_at = publisher_source.index(publish_after_marker)
        if marker_at < target_store_at:
            marked_block = publisher_source[marker_at:target_store_at]
            publisher_source = (
                publisher_source[:marker_at]
                + publisher_source[target_store_at:]
            )
            store_end = marker_at + len(publish_store)
            publisher_source = publisher_source[:store_end] + marked_block + publisher_source[store_end:]
    publisher_path.write_text(publisher_source, encoding="utf-8")

    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    helper_marker = "void uncharted_trace_event_wait(uint64_t object, uint64_t target,"
    if helper_marker not in source:
        source += '''

static int uncharted_event_trace_enabled(void) {
  const char *enabled = getenv("UNCHARTED_EVENT_TRACE");
  return enabled && *enabled && *enabled != '0';
}

void uncharted_trace_event_wait(uint64_t object, uint64_t target, uint64_t mode,
                                uint64_t sequence) {
  if (!uncharted_event_trace_enabled()) return;
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 64) {
    fprintf(stderr,
            "[uncharted-event] wait thread=%s object=0x%llx target=0x%llx mode=%llu sequence=0x%llx\\n",
            recomp_get_current_thread_name(), (unsigned long long)object,
            (unsigned long long)target, (unsigned long long)mode,
            (unsigned long long)sequence);
    fflush(stderr);
  }
}

void uncharted_trace_event_handler(uint64_t packet, uint64_t context,
                                   uint64_t arg3, uint64_t arg4) {
  if (!uncharted_event_trace_enabled()) return;
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 64) {
    fprintf(stderr,
            "[uncharted-event] handler thread=%s packet=0x%llx context=0x%llx arg3=0x%llx arg4=0x%llx\\n",
            recomp_get_current_thread_name(), (unsigned long long)packet,
            (unsigned long long)context, (unsigned long long)arg3,
            (unsigned long long)arg4);
    fflush(stderr);
  }
}

void uncharted_trace_event_publish(uint64_t sequence, uint64_t slot,
                                   uint64_t timestamp, uint64_t ring_offset,
                                   uint64_t flags, uint64_t queue) {
  if (!uncharted_event_trace_enabled()) return;
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 128) {
    fprintf(stderr,
            "[uncharted-event] publish thread=%s sequence=0x%llx slot=0x%llx timestamp=0x%llx offset=0x%llx flags=0x%llx queue=0x%llx\\n",
            recomp_get_current_thread_name(), (unsigned long long)sequence,
            (unsigned long long)slot, (unsigned long long)timestamp,
            (unsigned long long)ring_offset, (unsigned long long)flags,
            (unsigned long long)queue);
    fflush(stderr);
  }
}
'''
    tick_helper_marker = "void uncharted_trace_eop_tick_wait(uint64_t frame_object,"
    if tick_helper_marker not in source:
        source += '''

void uncharted_trace_eop_tick_wait(uint64_t frame_object, uint64_t observed_tick) {
  const char *enabled = getenv("UNCHARTED_EOP_WAIT_TRACE");
  if (!enabled || !*enabled || *enabled == '0') return;
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 64) {
    fprintf(stderr,
            "[uncharted-eop-wait] thread=%s frame=0x%llx tick=0x%llx retry=%u\\n",
            recomp_get_current_thread_name(), (unsigned long long)frame_object,
            (unsigned long long)observed_tick, n + 1);
    fflush(stderr);
  }
}
'''
    syscalls.write_text(source, encoding="utf-8")


def patch_job_idle_sleep(root: Path) -> None:
    """Enable Naughty Dog's existing worker sleep/wake path for this ARM64 build."""
    # An earlier experiment targeted a nearby loop branch in code_003. Restore it
    # first so rerunning this script always produces the original guest control
    # flow, including when the supported override below disables idle sleeping.
    wrong_path = root / "code_003.s"
    lines = wrong_path.read_text(encoding="utf-8").splitlines(keepends=True)
    comment_re = re.compile(r"^(\s*)// 0x42438:.*$")
    hits = [i for i, line in enumerate(lines) if comment_re.match(line.rstrip("\n"))]
    if len(hits) != 1:
        raise SystemExit(f"expected one original loop branch at 0x42438 in {wrong_path}; found {len(hits)}")
    i = hits[0]
    indent = comment_re.match(lines[i].rstrip("\n")).group(1)
    j = i + 1
    while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("//")):
        j += 1
    if j >= len(lines):
        raise SystemExit(f"missing branch instruction after 0x42438 in {wrong_path}")
    instruction = lines[j].strip()
    original = "b.eq L_fn_0x420f0_loc_0x42127"
    if instruction == "nop" and "ARM64 worker sleep" in lines[i]:
        lines[i] = f"{indent}// 0x42438: JE .-791\n"
        lines[j] = f"{indent}{original}\n"
        wrong_path.write_text("".join(lines), encoding="utf-8")
    elif instruction != original:
        raise SystemExit(f"unexpected instruction at restored loop branch 0x42438 in {wrong_path}: {instruction}")

    if os.environ.get("UNCHARTED_JOB_IDLE_SLEEP", "1") == "0":
        _restore_job_idle_sleep_sites(root / "code_043.s")
        return

    sites = (
        ("code_043.s", 0x3677B4, "always enter the worker idle wait", None),
        ("code_043.s", 0x3677D8, "always enter the worker idle recheck", None),
        ("code_043.s", 0x366431, "always run the worker wake path", "L_fn_0x366350_loc_0x366460"),
    )
    for filename, guest_pc, description, expected_target in sites:
        path = root / filename
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        comment_re = re.compile(rf"^(\s*)// 0x{guest_pc:x}:.*$")
        hits = [i for i, line in enumerate(lines) if comment_re.match(line.rstrip("\n"))]
        if len(hits) != 1:
            raise SystemExit(f"expected one worker sleep branch at 0x{guest_pc:x} in {path}; found {len(hits)}")
        i = hits[0]
        indent = comment_re.match(lines[i].rstrip("\n")).group(1)
        j = i + 1
        while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("//")):
            j += 1
        if j >= len(lines):
            raise SystemExit(f"missing branch instruction after 0x{guest_pc:x} in {path}")
        instruction = lines[j].strip()
        if instruction == "nop" and "ARM64 worker sleep" in lines[i]:
            continue
        if not instruction.startswith("b.eq ") or (expected_target and instruction != f"b.eq {expected_target}"):
            raise SystemExit(f"unexpected worker sleep branch at 0x{guest_pc:x} in {path}: {instruction}")
        lines[i] = f"{indent}// 0x{guest_pc:x}: NOP (ARM64 worker sleep: {description})\n"
        lines[j] = f"{indent}nop\n"
        path.write_text("".join(lines), encoding="utf-8")


# Naughty Dog's job manager is the same code in all three games. These are the byte patterns
# upstream src/probe.c (patch_job_sleep) uses to find the three "sleep flag" tests:
# (name, pattern, offset of the je inside the pattern). The first set that matches is used.
JOB_SLEEP_PATTERN_SETS = (
    (
        ("always enter the worker idle wait", "4d8d7001 807f5900 74?? 4981f8e8030000 7c??", 8),
        ("always enter the worker idle recheck", "498b4500 80785900 74?? 4889c7 4883ef80", 8),
        ("always run the worker wake path", "807f5900 74?? 4883c760 beffffffff", 4),
    ),
    (
        ("always enter the worker idle wait", "4d8d7001 807f5900 74?? 4981f8e8030000 7c??", 8),
        ("always enter the worker idle recheck", "498b07 80785900 74?? 4889c7 4883ef80", 7),
        ("always run the worker wake path", "80785900 0f84????0000 4883c060", 4),
    ),
)


def _find_unique_pattern(image: bytes, pattern: str) -> int:
    """Offset of the single occurrence of a hex pattern ("??" = any byte), else -1."""
    compact = pattern.replace(" ", "")
    regex = b"".join(
        b"." if compact[i:i + 2] == "??" else re.escape(bytes.fromhex(compact[i:i + 2]))
        for i in range(0, len(compact), 2)
    )
    hits = [m.start() for m in re.finditer(regex, image, re.S)]
    return hits[0] if len(hits) == 1 else -1


def _guest_source_files(root: Path) -> list[Path]:
    return [path for path in sorted(root.glob("code_*.s")) if not path.name.endswith(".opt.s")]


def patch_job_idle_sleep_by_pattern(root: Path) -> None:
    """patch_job_idle_sleep for executables other than U1: the sites are found by byte pattern.

    guest_image.bin is the loaded image indexed by guest address (image base 0), so a pattern
    offset is the guest PC that PS4Recomp writes in its "// 0x<pc>: <insn>" comments.
    """
    if os.environ.get("UNCHARTED_JOB_IDLE_SLEEP", "1") == "0":
        return
    image = (root / "guest_image.bin").read_bytes()
    sites = None
    for pattern_set in JOB_SLEEP_PATTERN_SETS:
        found = [(_find_unique_pattern(image, pattern), offset, name) for name, pattern, offset in pattern_set]
        if all(at >= 0 for at, _, _ in found):
            sites = [(at + offset, name) for at, offset, name in found]
            break
    if sites is None:
        raise SystemExit(f"job worker sleep patterns not found in {root / 'guest_image.bin'}")
    remaining = dict(sites)
    for path in _guest_source_files(root):
        text = path.read_text(encoding="utf-8")
        if not any(f"// 0x{pc:x}:" in text for pc in remaining):
            continue
        lines = text.splitlines(keepends=True)
        for guest_pc, description in list(remaining.items()):
            comment_re = re.compile(rf"^(\s*)// 0x{guest_pc:x}:.*$")
            hits = [i for i, line in enumerate(lines) if comment_re.match(line.rstrip("\n"))]
            if not hits:
                continue
            if len(hits) != 1:
                raise SystemExit(f"expected one worker sleep branch at 0x{guest_pc:x} in {path}; found {len(hits)}")
            i = hits[0]
            indent = comment_re.match(lines[i].rstrip("\n")).group(1)
            j = i + 1
            while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("//")):
                j += 1
            instruction = lines[j].strip() if j < len(lines) else ""
            del remaining[guest_pc]
            if instruction == "nop" and "ARM64 worker sleep" in lines[i]:
                continue
            if not instruction.startswith("b.eq "):
                raise SystemExit(f"unexpected worker sleep branch at 0x{guest_pc:x} in {path}: {instruction}")
            lines[i] = f"{indent}// 0x{guest_pc:x}: NOP (ARM64 worker sleep: {description})\n"
            lines[j] = f"{indent}nop\n"
            print(f"job worker sleep: {description} at 0x{guest_pc:x} ({path.name})")
        if "".join(lines) != text:
            path.write_text("".join(lines), encoding="utf-8")
    if remaining:
        raise SystemExit(f"worker sleep sites not found in the translated code: {[hex(pc) for pc in remaining]}")


def patch_frame_begin_eop_wait(root: Path) -> None:
    """Wait for FrameBegin's EOP tick without spinning on an ARM processor hint.

    The existing guest check inspects the frame three frames back at +0xa08. A zero tick
    can mean the GPU event has not been handled yet, so give the host scheduler a chance to
    run the GPU and guest interrupt workers before checking again. This does not manufacture
    a tick; the event-data fix and the exact check/publisher traces establish whether it arrives.
    """
    target_cmp = "    // 0x3c6efa: CMP [RAX+0xa08], 0x0\n"
    label_cmp = "L_fn_0x3c6e10_loc_0x3c6efa:\n"
    old_assert = '''L_fn_0x3c6e10_loc_0x3c6f04:
    // 0x3c6f04: CALL .-405609
    sub x26, x26, #8
    movz x16, #0x6f09, lsl #0
    movk x16, #0x3c, lsl #16
    str x16, [x28, x26]
    bl _fn_0x363ea0
    // 0x3c6f09: TEST RAX, RAX
    tst x19, x19
    // 0x3c6f0c: JE .+39
    b.eq L_fn_0x3c6e10_loc_0x3c6f35'''
    old_spin = '''L_fn_0x3c6e10_loc_0x3c6f04:
    // 0x3c6f04: wait for GPU EOP tick instead of asserting
    yield
    b L_fn_0x3c6e10_loc_0x3c6efa'''
    new_wait = '''L_fn_0x3c6e10_loc_0x3c6f04:
    // 0x3c6f04: host-scheduler yield while waiting for the real GPU EOP tick
    // Args: frame object, observed tick, frame index minus three.
''' + _arm64_preserving_trace_call(
        "uncharted_frame_begin_eop_wait", ["x19", "x17", "x14"]
    ) + '''    b L_fn_0x3c6e10_loc_0x3c6efa'''

    for path in (root / "code_048.s", root / "code_048.opt.s"):
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        if "host-scheduler yield while waiting for the real GPU EOP tick" in text:
            continue
        if target_cmp not in text:
            raise SystemExit(f"could not find CMP [RAX+0xa08] at 0x3c6efa in {path}")
        if label_cmp not in text:
            text = text.replace(target_cmp, label_cmp + target_cmp, 1)
        if old_spin in text:
            text = text.replace(old_spin, new_wait, 1)
        elif old_assert in text:
            text = text.replace(old_assert, new_wait, 1)
        else:
            raise SystemExit(f"could not find EOP assertion/wait sequence at 0x3c6f04 in {path}")
        path.write_text(text, encoding="utf-8")
        print(f"Frame pacing: host scheduler yield at 0x3c6efa ({path.name})")

    _inject_frame_begin_helpers(root)


def _inject_frame_begin_helpers(root: Path, trace: bool = True) -> None:
    """C helpers called from the frame-begin EOP wait sites (shared by the U1 and the generic patch)."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    helper_marker = "void uncharted_frame_begin_eop_wait(uint64_t frame_object,"
    helper_v2 = "// v2: getenv cached once"
    if helper_v2 not in source:
        helper_text = r"""void uncharted_frame_begin_eop_wait(uint64_t frame_object, uint64_t observed_tick,
                                    uint64_t frame_index) {
  // v2: getenv cached once; a wait over 2 s is reported at most once per 2 s per thread.
  static int trace_setting = -1;
  static unsigned trace_count;
  if (trace_setting < 0) {
    const char *enabled = getenv("UNCHARTED_EOP_WAIT_TRACE");
    trace_setting = (enabled && *enabled && *enabled != '0') ? 1 : 0;
  }
  if (trace_setting) {
    unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
    if (n < 64) {
      fprintf(stderr,
              "[uncharted-eop-wait] thread=%s frame=0x%llx index=0x%llx tick=0x%llx retry=%u\n",
              recomp_get_current_thread_name(), (unsigned long long)frame_object,
              (unsigned long long)frame_index, (unsigned long long)observed_tick, n + 1);
      fflush(stderr);
    }
  }
  // A quiet gap of over 100 ms between calls starts a new wait on this thread.
  static _Thread_local uint64_t wait_start_ns, last_call_ns, last_report_ns;
  static _Thread_local unsigned retries;
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  const uint64_t now_ns = (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
  if (wait_start_ns == 0 || now_ns - last_call_ns > 100000000ull) {
    wait_start_ns = now_ns;
    last_report_ns = 0;
    retries = 0;
  }
  last_call_ns = now_ns;
  ++retries;
  if (now_ns - wait_start_ns >= 2000000000ull &&
      (last_report_ns == 0 || now_ns - last_report_ns >= 2000000000ull)) {
    last_report_ns = now_ns;
    fprintf(stderr,
            "[uncharted-eop-wait] slow wait thread=%s frame=0x%llx index=0x%llx tick=0x%llx "
            "retries=%u waited_ms=%llu\n",
            recomp_get_current_thread_name(), (unsigned long long)frame_object,
            (unsigned long long)frame_index, (unsigned long long)observed_tick, retries,
            (unsigned long long)((now_ns - wait_start_ns) / 1000000ull));
    fflush(stderr);
  }
  (void)sched_yield();
}
"""
        if helper_marker in source:
            start = source.index(helper_marker)
            end = source.index("\n}\n", start) + 3
            source = source[:start] + helper_text + source[end:]
        else:
            source += "\n\n" + helper_text
        syscalls.write_text(source, encoding="utf-8")
    source = syscalls.read_text(encoding="utf-8")
    publish_after_helper = "void uncharted_trace_event_publish_after(uint64_t sequence,"
    if trace and publish_after_helper not in source:
        source += '''

void uncharted_trace_event_publish_after(uint64_t sequence, uint64_t slot,
                                         uint64_t expected) {
  if (!uncharted_event_trace_enabled()) return;
  GuestContext *ctx = recomp_get_current_ctx();
  uint64_t observed = 0;
  int readable = ctx && ctx->mem_base && slot <= ctx->mem_size &&
                 ctx->mem_size - slot >= 0xa10;
  if (readable)
    memcpy(&observed, ctx->mem_base + slot + 0xa08, sizeof(observed));
  static unsigned trace_count;
  unsigned n = __atomic_fetch_add(&trace_count, 1, __ATOMIC_RELAXED);
  if (n < 64) {
    fprintf(stderr,
            "[uncharted-event] publish-after thread=%s sequence=0x%llx slot=0x%llx "
            "expected=0x%llx observed=0x%llx readable=%d\\n",
            recomp_get_current_thread_name(), (unsigned long long)sequence,
            (unsigned long long)slot, (unsigned long long)expected,
            (unsigned long long)observed, readable);
    fflush(stderr);
  }
}
'''
        syscalls.write_text(source, encoding="utf-8")


def patch_pthread_condattr_shims(path: Path) -> None:
    """Implement pthread_condattr_init/destroy beside the scePthread versions.

    Both were weak "unimplemented" defaults that returned 0 without initialising the attribute.
    The attribute is allocated and freed the same way shim_scePthreadCondattrInit/Destroy do it.
    """
    source = path.read_text(encoding="utf-8")
    if "void shim_pthread_condattr_init(GuestContext *ctx) {" in source:
        return
    anchor = "void shim_scePthreadCondattrDestroy(GuestContext *ctx) {"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find shim_scePthreadCondattrDestroy in {path}")
    start = source.index(anchor)
    end = source.index("\n}\n", start) + 3
    addition = r"""
void shim_pthread_condattr_init(GuestContext *ctx) {
  uint64_t attr_addr = ctx->rdi;
  if (!attr_addr) {
    ctx->rax = (uint64_t)EINVAL;
    SHIM_RETURN();
  }
  uint64_t attr_obj = alloc_guest_sync_mem(ctx, 128);
  *(uint64_t *)(ctx->mem_base + attr_addr) = attr_obj;
  ctx->rax = 0;
  SHIM_RETURN();
}

void shim_pthread_condattr_destroy(GuestContext *ctx) {
  shim_scePthreadCondattrDestroy(ctx);
}
"""
    path.write_text(source[:end] + addition + source[end:], encoding="utf-8")


def patch_gnm_unresolved_guards(path: Path) -> None:
    """Strong shims for GNM imports the games call that the runtime does not implement.

    Without a definition these reach the unresolved-import stub. They return 0 like the other
    trivial GNM shims, and route_unresolved_imports() points the import stubs at them.
    """
    source = path.read_text(encoding="utf-8")
    if "void shim_sceGnmValidateCommandBuffers(GuestContext *ctx) {" in source:
        return
    names = ("sceGnmValidateCommandBuffers", "sceRazorCaptureSinceLastFlip",
             "sceRazorCaptureCommandBuffersOnlyImmediate",
             "sceRazorCaptureCommandBuffersOnlySinceLastFlip")
    addition = ("\n// Imports the games call that the runtime does not implement: report success\n"
                "// instead of reaching the unresolved-import stub.\n")
    for name in names:
        addition += f"void shim_{name}(GuestContext *ctx) {{\n  ctx->rax = 0;\n  SHIM_RETURN();\n}}\n\n"
    path.write_text(source.rstrip("\n") + "\n" + addition, encoding="utf-8")


def patch_guest_iov_bounds(path: Path) -> None:
    """Reject guest iovec counts that cannot size the host iovec array (EINVAL, as shim_writev does)."""
    source = path.read_text(encoding="utf-8")
    check = "  if (iovcnt <= 0 || iovcnt > 1024) {\n    errno = EINVAL;\n    return -1;\n  }\n"
    if check in source:
        return
    anchor = "                                        int positioned) {\n  size_t total = 0;\n"
    if source.count(anchor) != 1:
        raise SystemExit(f"could not find uncharted_read_guest_iov in {path}")
    source = source.replace(anchor, anchor.replace("  size_t total = 0;\n", check + "  size_t total = 0;\n"), 1)
    path.write_text(source, encoding="utf-8")


def _restore_job_idle_sleep_sites(path: Path) -> None:
    """Undo the code_043 worker-sleep NOPs when UNCHARTED_JOB_IDLE_SLEEP=0.

    Only the wake-path branch at 0x366431 has its target recorded, so only it can be restored in
    place. The idle branches at 0x3677b4 and 0x3677d8 were NOPed without recording their original
    targets, so a tree that has them NOPed must be re-translated (build.sh) before disabling.
    """
    text = path.read_text(encoding="utf-8")
    stuck = [f"0x{pc:x}" for pc in (0x3677B4, 0x3677D8)
             if f"// 0x{pc:x}: NOP (ARM64 worker sleep:" in text]
    if stuck:
        raise SystemExit(
            f"UNCHARTED_JOB_IDLE_SLEEP=0 cannot restore the NOPed idle branches {', '.join(stuck)} "
            f"in {path}: their original targets were not recorded; re-translate the tree with "
            "build.sh and rerun")
    pattern = re.compile(
        r"^(\s*)// 0x366431: NOP \(ARM64 worker sleep: always run the worker wake path\)\n\1nop\n",
        re.M)
    text, count = pattern.subn(
        lambda m: (f"{m.group(1)}// 0x366431: JE (restored; UNCHARTED_JOB_IDLE_SLEEP=0)\n"
                   f"{m.group(1)}b.eq L_fn_0x366350_loc_0x366460\n"),
        text)
    if count:
        path.write_text(text, encoding="utf-8")
        print(f"Job idle sleep disabled: restored wake-path branch 0x366431 ({path.name})")


EOP_TICK_MESSAGE = b"GetRenderFrameParams(frameToFreeInstancesFor)->m_gfxEopTick\x00"
EOP_TICK_LEA = re.compile(rb"[\x48\x4c]\x8d[\x05\x0d\x15\x1d\x25\x2d\x35\x3d]")
JOB_LOCK_WAIT_PATTERN = ("488b7b20 4c89fe 4489f2 e8???????? 84c0 75?? 4584e4 74?? 0f1f440000 "
                         "4889df 4c89fe 4489f2 e8????????")
JOB_LOCK_TRY_PATTERN = "83fa01 7507 4839f7 0f9ec0 c3 85d2 7507 4839f7 0f94c0 c3"


def _comment_lines(lines: list[str], guest_pc: int) -> list[int]:
    comment = re.compile(rf"^\s*// 0x{guest_pc:x}:")
    return [i for i, line in enumerate(lines) if comment.match(line)]


def _eop_tick_check_sites(image: bytes) -> tuple[int, int] | None:
    """(cmp, path) guest addresses of FrameBegin's EOP tick check, found as src/probe.c finds them.

    The assertion message is loaded by a rip-relative lea, the int 0x41 trap follows it, and a
    cmp qword [reg+disp], 0 with a conditional jump past the trap comes before the trap. `path` is
    the assertion's first instruction: the fall-through of a jne, or the target of a je.
    """
    message = image.find(EOP_TICK_MESSAGE)
    if message < 0:
        return None
    if image.find(EOP_TICK_MESSAGE, message + 1) >= 0:
        raise SystemExit("the EOP tick assertion message occurs more than once in guest_image.bin")
    sites = []
    pos = 0
    while True:
        found = EOP_TICK_LEA.search(image, pos)
        if not found:
            break
        at = found.start()
        pos = at + 1
        if at + 7 > len(image):
            break
        if at + 7 + int.from_bytes(image[at + 3:at + 7], "little", signed=True) != message:
            continue
        trap = image.find(b"\xcd\x41", at + 7, min(at + 0x81, len(image)))
        if trap < 0:
            continue
        for c in range(trap - 2, 0, -1):
            if trap - c > 0x100:
                break
            if (image[c] & 0xF8) != 0x48 or image[c + 1] != 0x83 or ((image[c + 2] >> 3) & 7) != 7:
                continue
            mod = image[c + 2] >> 6
            if mod not in (1, 2):
                continue
            length = 3 + ((image[c + 2] & 7) == 4) + (4 if mod == 2 else 1)
            if image[c + length] != 0:
                continue
            j = c + length + 1
            if image[j] in (0x75, 0x74):
                target = j + 2 + int.from_bytes(image[j + 1:j + 2], "little", signed=True)
                after, jne = j + 2, image[j] == 0x75
            elif image[j] == 0x0F and image[j + 1] in (0x85, 0x84):
                target = j + 6 + int.from_bytes(image[j + 2:j + 6], "little", signed=True)
                after, jne = j + 6, image[j + 1] == 0x85
            else:
                continue
            path = after if jne else target
            if (target <= trap) if jne else (target <= c):
                continue
            if path < c or path + 7 > trap + 2:
                continue
            sites.append((c, path))
            break
    if not sites:
        return None
    if len(sites) != 1:
        raise SystemExit(f"EOP tick check matches {len(sites)} times in guest_image.bin")
    return sites[0]


def _arm64_preserving_call_result_x0(symbol: str, args: list[str]) -> str:
    """Like _arm64_preserving_trace_call, but x0 keeps the helper's return value (x0 is scratch here)."""
    text = _arm64_preserving_trace_call(symbol, args)
    restored = text.replace("    ldp x0, x1, [sp, #0]\n", "    ldr x1, [sp, #8]\n")
    if restored == text:
        raise SystemExit("could not keep the return value in x0 of the preserving call")
    return restored


def patch_eop_tick_wait(root: Path, required: bool = True) -> bool:
    """FrameBegin's EOP tick check, found by pattern in any of the three games (src/probe.c patch_eop_tick_wait).

    Upstream: when the tick at [frame+0xa08 or +0xa28] is 0 the game calls GetRenderFrameParams again and
    asserts; the patch turns that path into pause + jump back to the tick check, so FrameBegin waits for
    the GPU. Here that path becomes a call to uncharted_frame_begin_eop_wait (sched_yield, logs a slow
    wait every 2 s, never gives up, as upstream) and a jump back to the tick check. Returns False when
    not required and the check is absent. UNCHARTED_PATCH_EOP_TICK=0 leaves the game's check alone.
    """
    if os.environ.get("UNCHARTED_PATCH_EOP_TICK", "1") == "0":
        return True
    image = (root / "guest_image.bin").read_bytes()
    sites = _eop_tick_check_sites(image)
    if sites is None:
        if required:
            raise SystemExit(f"FrameBegin EOP tick check not found in {root / 'guest_image.bin'}")
        return False
    cmp_pc, path_pc = sites
    label = f"L_uncharted_eop_tick_0x{cmp_pc:x}"
    _inject_frame_begin_helpers(root, trace=False)
    for path in _guest_source_files(root):
        text = path.read_text(encoding="utf-8")
        if f"// 0x{path_pc:x}:" not in text:
            continue
        lines = text.splitlines(keepends=True)
        path_hits = _comment_lines(lines, path_pc)
        cmp_hits = _comment_lines(lines, cmp_pc)
        if len(path_hits) != 1 or len(cmp_hits) != 1:
            raise SystemExit(f"EOP tick check sites 0x{cmp_pc:x}/0x{path_pc:x} are not unique in {path}")
        i = path_hits[0]
        if "ARM64 EOP tick wait" in lines[i] or "host-scheduler yield" in lines[i]:
            return True
        if "CALL" not in lines[i]:
            raise SystemExit(f"unexpected assertion path at 0x{path_pc:x} in {path}: {lines[i].strip()}")
        end = i + 1
        while end < len(lines) and not re.match(r"^\s*// 0x[0-9a-f]+:", lines[end]):
            end += 1
        if "bl _fn_" not in "".join(lines[i + 1:end]):
            raise SystemExit(f"could not find the assertion call at 0x{path_pc:x} in {path}")
        indent = re.match(r"^(\s*)", lines[i]).group(1)
        lines[i:end] = [
            f"{indent}// 0x{path_pc:x}: ARM64 EOP tick wait (upstream: pause, then check the tick again)\n",
            _arm64_preserving_trace_call("uncharted_frame_begin_eop_wait", ["x19", "x17", "xzr"]),
            f"{indent}b {label}\n",
        ]
        lines.insert(cmp_hits[0], f"{label}:\n")
        path.write_text("".join(lines), encoding="utf-8")
        print(f"EOP tick wait: tick check 0x{cmp_pc:x}, assertion path 0x{path_pc:x} ({path.name})")
        return True
    raise SystemExit(f"FrameBegin assertion path 0x{path_pc:x} not found in the translated code")


def _inject_job_lock_helper(root: Path) -> None:
    """C helper for the job lock wait (src/probe.c job_lock_wait), appended to the syscalls file."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    if "int uncharted_job_lock_wait(uint64_t counter," in source:
        return
    source += r'''

static int uncharted_job_lock_test(GuestContext *ctx, uint64_t counter, uint64_t a, uint32_t mode) {
  /* The game's try (US 0x4ebba0): mode 1 is value <= a (signed), mode 0 is value == a, value = [counter+0x20]. */
  uint64_t value = 0;
  memcpy(&value, ctx->mem_base + counter + 0x20, sizeof(value));
  return mode ? (int64_t)value <= (int64_t)a : value == a;
}
/* Upstream job_lock_wait (src/probe.c): a worker whose job counter test failed polls the counter for up to
 * BB_JOB_LOCK_WAIT_MS (250) before its job is suspended. Here UNCHARTED_JOB_LOCK_WAIT_MS; default 0 (suspend at once)
 * until upstream's runtime_ndgi_open gate is ported: without it every worker blocks up to the wait.
 * Returns 1 when the test passes, 0 to suspend as the game does. */
int uncharted_job_lock_wait(uint64_t counter, uint64_t a, uint32_t mode) {
  static unsigned wait_ms = 0;
  static int configured = 0;
  static unsigned fallbacks;
  if (!configured) {
    const char *value = getenv("UNCHARTED_JOB_LOCK_WAIT_MS");
    if (value && *value) wait_ms = (unsigned)strtoul(value, NULL, 10);
    configured = 1;
  }
  GuestContext *ctx = recomp_get_current_ctx();
  if (!wait_ms || mode > 1 || !ctx || !ctx->mem_base || ctx->mem_size < 0x28 || counter > ctx->mem_size - 0x28)
    return 0;
  for (unsigned i = 0; i < wait_ms * 10u; ++i) {
    if (uncharted_job_lock_test(ctx, counter, a, mode)) return 1;
    usleep(100);
  }
  if (uncharted_job_lock_test(ctx, counter, a, mode)) return 1;
  unsigned n = __atomic_add_fetch(&fallbacks, 1, __ATOMIC_RELAXED);
  if (n <= 20) {
    fprintf(stderr, "[uncharted-job-lock] waited %u ms in vain, the job suspends (%u)\n", wait_ms, n);
    fflush(stderr);
  }
  return 0;
}
'''
    syscalls.write_text(source, encoding="utf-8")


def patch_job_lock_wait_by_pattern(root: Path) -> None:
    """Worker job lock wait (src/probe.c patch_job_lock_wait, its Windows-form pattern) for all three games.

    Upstream: a worker (r12b set) whose job counter test failed suspends its job at once. The patch
    waits first: the NOP at the worker branch becomes a call to uncharted_job_lock_wait (counter in
    rbx, a in r15, mode in r14d), and an acquired counter continues where the test succeeded. Not
    ported: upstream's runtime_ndgi_open gate (the ARM64 runtime has no such flag), so every worker
    waits. UNCHARTED_PATCH_JOB_LOCK_WAIT=0 leaves the suspend as it is.
    """
    if os.environ.get("UNCHARTED_PATCH_JOB_LOCK_WAIT", "1") == "0":
        return
    image = (root / "guest_image.bin").read_bytes()
    at = _find_unique_pattern(image, JOB_LOCK_WAIT_PATTERN)
    try_at = _find_unique_pattern(image, JOB_LOCK_TRY_PATTERN)
    if at < 0 or try_at < 0:
        raise SystemExit(f"job lock wait pattern (or its try) not found, or not unique, in {root / 'guest_image.bin'}")
    jne_pc, nop_pc = at + 17, at + 24
    _inject_job_lock_helper(root)
    for path in _guest_source_files(root):
        text = path.read_text(encoding="utf-8")
        if f"// 0x{nop_pc:x}:" not in text:
            continue
        lines = text.splitlines(keepends=True)
        nop_hits = _comment_lines(lines, nop_pc)
        jne_hits = _comment_lines(lines, jne_pc)
        if len(nop_hits) != 1 or len(jne_hits) != 1:
            raise SystemExit(f"job lock wait sites 0x{jne_pc:x}/0x{nop_pc:x} are not unique in {path}")
        n = nop_hits[0]
        if "ARM64 job lock wait" in lines[n]:
            return
        if "NOP" not in lines[n]:
            raise SystemExit(f"unexpected worker branch at 0x{nop_pc:x} in {path}: {lines[n].strip()}")
        j = n + 1
        while j < len(lines) and (not lines[j].strip() or lines[j].lstrip().startswith("//")):
            j += 1
        if j >= len(lines) or lines[j].strip() != "nop":
            raise SystemExit(f"expected nop after 0x{nop_pc:x} in {path}")
        branch = re.match(r"^\s*b\.ne (\S+)", lines[jne_hits[0] + 1]) if jne_hits[0] + 1 < len(lines) else None
        if not branch:
            raise SystemExit(f"expected b.ne after the job counter test at 0x{jne_pc:x} in {path}")
        indent = re.match(r"^(\s*)", lines[n]).group(1)
        lines[n:j + 1] = [
            f"{indent}// 0x{nop_pc:x}: ARM64 job lock wait (upstream job_lock_wait): poll the counter before suspending\n",
            _arm64_preserving_call_result_x0("uncharted_job_lock_wait", ["x20", "x15", "x14"]),
            f"{indent}cbnz w0, {branch.group(1)}\n",
        ]
        path.write_text("".join(lines), encoding="utf-8")
        print(f"job lock wait: worker branch 0x{nop_pc:x} ({path.name})")
        return
    raise SystemExit(f"job lock wait branch 0x{nop_pc:x} not found in the translated code")


def patch_trace_io_counter(root: Path) -> None:
    """UNCHARTED_TRACE_IO=1 (opt-in, off by default): once per second print one line
    "[uncharted-io] t=<s> bytes=<cumulative> reads=<cumulative> mbps=<that second> top=<path> top_read=<bytes>",
    where top is the open file with the largest single read in that second. Hooks: the guest read
    helpers (buffer and iov, which cover read, pread, readv, preadv) account successful reads, and
    shim_open records fd -> path only while the switch is on. A second with no reads is printed late,
    on the next read after it, as a zero line."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    raw = syscalls.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "UNCHARTED_TRACE_IO" in text:
        return
    block = r'''/* UNCHARTED_TRACE_IO=1 (opt-in): per-second guest read volume, see patch_trace_io_counter. */
#define UNCHARTED_IO_MAX_FD 4096
static int uncharted_io_enabled = -1;
static pthread_mutex_t uncharted_io_mutex = PTHREAD_MUTEX_INITIALIZER;
static char *uncharted_io_fd_path[UNCHARTED_IO_MAX_FD];
static unsigned long long uncharted_io_total_bytes, uncharted_io_total_reads;
static unsigned long long uncharted_io_sec_bytes, uncharted_io_sec_reads;
static unsigned long long uncharted_io_top_len;
static int uncharted_io_top_fd = -1;
static long long uncharted_io_t0_ns = -1, uncharted_io_sec_ns = -1;

static int uncharted_io_on(void) {
  if (uncharted_io_enabled < 0) {
    const char *e = getenv("UNCHARTED_TRACE_IO");
    uncharted_io_enabled = (e && e[0] == '1') ? 1 : 0;
  }
  return uncharted_io_enabled;
}

static long long uncharted_io_now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (long long)ts.tv_sec * 1000000000LL + (long long)ts.tv_nsec;
}

/* Called with uncharted_io_mutex held. */
static void uncharted_io_print_second(long long sec_start_ns) {
  const char *top = "(none)";
  if (uncharted_io_top_fd >= 0 && uncharted_io_top_fd < UNCHARTED_IO_MAX_FD &&
      uncharted_io_fd_path[uncharted_io_top_fd]) {
    top = uncharted_io_fd_path[uncharted_io_top_fd];
  }
  fprintf(stderr, "[uncharted-io] t=%lld bytes=%llu reads=%llu mbps=%.2f top=%s top_read=%llu\n",
          (sec_start_ns - uncharted_io_t0_ns) / 1000000000LL, uncharted_io_total_bytes,
          uncharted_io_total_reads, (double)uncharted_io_sec_bytes / 1048576.0, top,
          uncharted_io_top_len);
  fflush(stderr);
}

static void uncharted_io_account(int fd, ssize_t n) {
  if (n <= 0 || !uncharted_io_on()) return;
  long long now = uncharted_io_now_ns();
  pthread_mutex_lock(&uncharted_io_mutex);
  if (uncharted_io_t0_ns < 0) {
    uncharted_io_t0_ns = now;
    uncharted_io_sec_ns = now;
  }
  while (now - uncharted_io_sec_ns >= 1000000000LL) {
    uncharted_io_print_second(uncharted_io_sec_ns);
    uncharted_io_sec_ns += 1000000000LL;
    uncharted_io_sec_bytes = 0;
    uncharted_io_sec_reads = 0;
    uncharted_io_top_len = 0;
    uncharted_io_top_fd = -1;
  }
  uncharted_io_total_bytes += (unsigned long long)n;
  uncharted_io_total_reads++;
  uncharted_io_sec_bytes += (unsigned long long)n;
  uncharted_io_sec_reads++;
  if ((unsigned long long)n > uncharted_io_top_len) {
    uncharted_io_top_len = (unsigned long long)n;
    uncharted_io_top_fd = fd;
  }
  pthread_mutex_unlock(&uncharted_io_mutex);
}

static void uncharted_io_note_open(int fd, const char *path) {
  if (fd < 0 || fd >= UNCHARTED_IO_MAX_FD || !uncharted_io_on()) return;
  pthread_mutex_lock(&uncharted_io_mutex);
  free(uncharted_io_fd_path[fd]);
  uncharted_io_fd_path[fd] = path ? strdup(path) : NULL;
  pthread_mutex_unlock(&uncharted_io_mutex);
}

static ssize_t uncharted_read_guest_buffer(GuestContext *ctx, int fd,'''
    text = _once(text,
                 "static ssize_t uncharted_read_guest_buffer(GuestContext *ctx, int fd,",
                 block,
                 syscalls)
    text = _once(text,
                 "  if (ret > 0) {\n    const int copied = read_only_mapping",
                 "  if (ret > 0) {\n    uncharted_io_account(fd, ret);\n    const int copied = read_only_mapping",
                 syscalls)
    text = _once(text,
                 "  if (ret > 0) {\n    size_t remaining = (size_t)ret;",
                 "  if (ret > 0) {\n    uncharted_io_account(fd, ret);\n    size_t remaining = (size_t)ret;",
                 syscalls)
    text = _once(text,
                 r'''  printf("[ps4-sys] open: '%s' (resolved='%s', flags=0x%x) -> fd=%d\n",''',
                 r'''  uncharted_io_note_open(ret, actual_path);
  printf("[ps4-sys] open: '%s' (resolved='%s', flags=0x%x) -> fd=%d\n",''',
                 syscalls)
    if crlf:
        text = text.replace("\n", "\r\n")
    syscalls.write_bytes(text.encode("utf-8"))


SLOT_TRACE_READ_PC = 0xA93B65      # MOVSXD RSI,[R13+R14+0x55d8]: guarded read, checked at 0xa93b72 (JAE)
SLOT_TRACE_GUARD_USE_PC = 0xA93B6D  # first instruction after the guarded read
SLOT_TRACE_RELOAD_PC = 0xA93CEF     # MOV EAX,[R13+R14+0x55d8]: unguarded re-read feeding IMUL RSI,RAX,0x4b0
SLOT_TRACE_IMUL_PC = 0xA93CF7
# (site pc, call target register or immediate); the hook sits before the call's push (sub x26,x26,#8).
SLOT_TRACE_CALL_SITES = ((0xA93BC8, "x21"), (0xA93BEF, "x0"), (0xA93C79, "x19"), (0xA93CBC, "#0x4d7310"))


def _inject_slot_trace_helper(syscalls: Path) -> None:
    """C side of the fn_0xa93740 slot hooks, appended to the syscalls file (like _inject_job_lock_helper)."""
    source = syscalls.read_text(encoding="utf-8")
    if "void uncharted_slot_guard(uint64_t" in source:
        return
    source += r'''

/* fn_0xa93740 (U2) reads the 32-bit slot [R13+R14+0x55d8] twice: guarded at 0xa93b65 (checked against the
 * count at [RCX+8] at 0xa93b72), then again unguarded at 0xa93cef after indirect calls; the result feeds
 * IMUL RSI,RAX,0x4b0. The translated code calls these helpers only while uncharted_slot_guard_on is set.
 * UNCHARTED_TRACE_SLOT=1 logs a reload that differs from the guarded value or is out of range (with the
 * indirect calls made in between). UNCHARTED_SLOT_REUSE_GUARDED=1 (experiment, off by default) returns the
 * guarded value instead of the reload when it still passes the bounds check and the slot and RCX are unchanged. */
unsigned char uncharted_slot_guard_on = 0;
static unsigned char uncharted_slot_trace_on = 0;
static unsigned char uncharted_slot_reuse_on = 0;
static unsigned uncharted_slot_events = 0;

static _Thread_local struct {
  int armed;
  uint64_t slot, rcx, r13, r14, rbp;
  uint32_t value, count;
  unsigned ncalls;
  uint64_t call_site[8], call_target[8];
} uncharted_slot_rec;

/* Called from recomp_init_runtime (the runtime's constructors do not run in this binary: no __mod_init_func). */
void uncharted_slot_configure(void) {
  const char *trace = getenv("UNCHARTED_TRACE_SLOT");
  const char *reuse = getenv("UNCHARTED_SLOT_REUSE_GUARDED");
  uncharted_slot_trace_on = trace && trace[0] == '1';
  uncharted_slot_reuse_on = reuse && reuse[0] == '1';
  uncharted_slot_guard_on = uncharted_slot_trace_on || uncharted_slot_reuse_on;
  if (uncharted_slot_guard_on)
    fprintf(stderr, "[uncharted-slot] armed trace=%d reuse=%d (startup)\n",
            uncharted_slot_trace_on, uncharted_slot_reuse_on);
}

static uint32_t uncharted_slot_count(GuestContext *ctx, uint64_t rcx) {
  uint32_t count = 0xffffffffu;
  if (ctx && rcx + 12 <= ctx->mem_size) memcpy(&count, ctx->mem_base + rcx + 8, sizeof(count));
  return count;
}

void uncharted_slot_guard(uint64_t slot, uint64_t value, uint64_t rcx, uint64_t r13, uint64_t r14, uint64_t rbp) {
  GuestContext *ctx = recomp_get_current_ctx();
  static int uncharted_slot_announced = 0;
  if (!uncharted_slot_announced) {
    uncharted_slot_announced = 1;
    fprintf(stderr, "[uncharted-slot] armed trace=%d reuse=%d (first guarded read of fn_0xa93740 slot)\n",
            uncharted_slot_trace_on, uncharted_slot_reuse_on);
  }
  uncharted_slot_rec.armed = 1;
  uncharted_slot_rec.slot = slot;
  uncharted_slot_rec.rcx = rcx;
  uncharted_slot_rec.r13 = r13;
  uncharted_slot_rec.r14 = r14;
  uncharted_slot_rec.rbp = rbp;
  uncharted_slot_rec.value = (uint32_t)value;
  uncharted_slot_rec.count = uncharted_slot_count(ctx, rcx);
  uncharted_slot_rec.ncalls = 0;
}

void uncharted_slot_note_call(uint64_t target, uint64_t site) {
  if (!uncharted_slot_rec.armed || uncharted_slot_rec.ncalls >= 8) return;
  uncharted_slot_rec.call_site[uncharted_slot_rec.ncalls] = site;
  uncharted_slot_rec.call_target[uncharted_slot_rec.ncalls] = target;
  uncharted_slot_rec.ncalls++;
}

uint64_t uncharted_slot_reload(uint64_t slot, uint64_t value, uint64_t rcx) {
  GuestContext *ctx = recomp_get_current_ctx();
  if (!uncharted_slot_rec.armed) return value;
  uncharted_slot_rec.armed = 0;
  const uint32_t now = (uint32_t)value;
  const uint32_t count_now = uncharted_slot_count(ctx, rcx);
  const int changed = now != uncharted_slot_rec.value;
  const int out_of_range = now >= count_now;
  const int moved = slot != uncharted_slot_rec.slot || rcx != uncharted_slot_rec.rcx;
  if (uncharted_slot_trace_on && (changed || out_of_range || moved) && uncharted_slot_events < 200) {
    uncharted_slot_events++;
    uint64_t ret = 0;
    if (ctx && uncharted_slot_rec.rbp && uncharted_slot_rec.rbp + 16 <= ctx->mem_size)
      memcpy(&ret, ctx->mem_base + uncharted_slot_rec.rbp + 8, sizeof(ret));
    fprintf(stderr,
            "[uncharted-slot] reload event %u: slot=0x%llx guarded=0x%x now=0x%x count=0x%x changed=%d out_of_range=%d moved=%d "
            "rcx=0x%llx r13=0x%llx r14=0x%llx rbp=0x%llx caller=0x%llx thread=%llu reuse=%d calls=%u\n",
            uncharted_slot_events, (unsigned long long)slot, uncharted_slot_rec.value, now, count_now,
            changed, out_of_range, moved, (unsigned long long)rcx, (unsigned long long)uncharted_slot_rec.r13,
            (unsigned long long)uncharted_slot_rec.r14, (unsigned long long)uncharted_slot_rec.rbp,
            (unsigned long long)ret, (unsigned long long)(ctx ? ctx->thread_id : 0), uncharted_slot_reuse_on,
            uncharted_slot_rec.ncalls);
    for (unsigned i = 0; i < uncharted_slot_rec.ncalls; i++)
      fprintf(stderr, "[uncharted-slot]   call %u: site=0x%llx target=0x%llx\n", i,
              (unsigned long long)uncharted_slot_rec.call_site[i], (unsigned long long)uncharted_slot_rec.call_target[i]);
    if (ctx && slot >= 32 && slot + 32 <= ctx->mem_size) {
      /* 64 bytes around the slot (guest slot-32..slot+31), as words, to see what the object looks like */
      for (int w = 0; w < 16; w++) {
        uint32_t word = 0;
        memcpy(&word, ctx->mem_base + slot - 32 + 4 * w, sizeof(word));
        fprintf(stderr, "[uncharted-slot]   dump +%d (slot%+d): 0x%08x%s", 4 * w, 4 * w - 32, word,
                (w % 4 == 3) ? "\n" : "  ");
      }
    }
  }
  if (uncharted_slot_reuse_on) {
    static unsigned uses = 0, changed = 0;
    uses++;
    const int substitute = !out_of_range && slot == uncharted_slot_rec.slot &&
                           rcx == uncharted_slot_rec.rcx && uncharted_slot_rec.value < count_now;
    if (substitute && uncharted_slot_rec.value != now) {
      changed++;
      if (changed <= 5)
        fprintf(stderr, "[uncharted-slot] reuse substituted: reloaded=0x%x used=0x%x count=0x%x (change %u)\n",
                now, uncharted_slot_rec.value, count_now, changed);
    }
    if (uses % 1000 == 0)
      fprintf(stderr, "[uncharted-slot] reuse uses=%u substitutions_changed_value=%u\n", uses, changed);
    if (substitute) return uncharted_slot_rec.value;
  }
  return now;
}
'''
    syscalls.write_text(source, encoding="utf-8")


def _movz_movk(register: str, value: int) -> list[str]:
    """Load a 32-bit constant into a register (mov #imm is not encodable for these values)."""
    lines = [f"    movz {register}, #{value & 0xFFFF:#x}\n"]
    if value >> 16:
        lines.append(f"    movk {register}, #{(value >> 16) & 0xFFFF:#x}, lsl #16\n")
    return lines


def _slot_trace_hook(tag: str, symbol: str, args: list[str], keep_result: bool = False,
                     pre: list[str] | None = None) -> list[str]:
    """Guarded call of a slot helper: a single flag load and branch when the switches are off."""
    skip = f"L_uncharted_slot_{tag}_skip"
    body = _arm64_preserving_call_result_x0(symbol, args) if keep_result else _arm64_preserving_trace_call(symbol, args)
    lines = [
        "    // uncharted-slot hook (UNCHARTED_TRACE_SLOT / UNCHARTED_SLOT_REUSE_GUARDED; off costs one load and branch)\n",
        "    adrp x7, _uncharted_slot_guard_on@PAGE\n",
        "    ldrb w7, [x7, _uncharted_slot_guard_on@PAGEOFF]\n",
        f"    cbz w7, {skip}\n",
    ]
    lines += list(pre or [])
    lines += body.splitlines(keepends=True)
    if keep_result:
        lines.append("    mov w19, w0\n")
    lines.append(f"{skip}:\n")
    return lines


def patch_slot_trace_hooks(root: Path) -> None:
    """U2 fn_0xa93740 slot diagnostics and experiment (opt-in, off by default), see _inject_slot_trace_helper.

    The hooks go into code_*.s (the source; ninja regenerates code_*.opt.s with peephole_guest, which is what
    the link uses). Guard after the guarded read (0xa93b65), notes before each call in the window, and the
    reload check, which with UNCHARTED_SLOT_REUSE_GUARDED=1 keeps the guarded value (bounds-checked).
    """
    _inject_slot_trace_helper(root / "runtime/kernel/syscalls/ps4_syscalls.c")
    for path in _guest_source_files(root):
        text = path.read_text(encoding="utf-8")
        if f"// 0x{SLOT_TRACE_READ_PC:x}:" not in text:
            continue
        if "uncharted-slot hook" in text:
            return
        lines = text.splitlines(keepends=True)
        inserts: list[tuple[int, list[str]]] = []
        guard_hits = _comment_lines(lines, SLOT_TRACE_GUARD_USE_PC)
        if len(guard_hits) != 1:
            raise SystemExit(f"slot guard site 0x{SLOT_TRACE_GUARD_USE_PC:x} is not unique in {path}")
        inserts.append((guard_hits[0], _slot_trace_hook(
            "guard", "uncharted_slot_guard", ["x16", "x23", "x21", "x13", "x14", "x25"])))
        for pc, target in SLOT_TRACE_CALL_SITES:
            hits = _comment_lines(lines, pc)
            if len(hits) != 1:
                raise SystemExit(f"slot trace call site 0x{pc:x} is not unique in {path}")
            at = next((j for j in range(hits[0] + 1, min(hits[0] + 8, len(lines)))
                       if lines[j].lstrip().startswith("sub x26, x26, #8")), -1)
            if at < 0:
                raise SystemExit(f"call push not found after 0x{pc:x} in {path}")
            pre = _movz_movk("x16", pc)
            if target.startswith("#"):
                pre = _movz_movk("x0", int(target[1:], 0)) + pre
                target = "x0"
            inserts.append((at, _slot_trace_hook(f"call_{pc:x}", "uncharted_slot_note_call", [target, "x16"], pre=pre)))
        reload_hits = _comment_lines(lines, SLOT_TRACE_RELOAD_PC)
        imul_hits = _comment_lines(lines, SLOT_TRACE_IMUL_PC)
        if len(reload_hits) != 1 or len(imul_hits) != 1:
            raise SystemExit(f"slot reload site 0x{SLOT_TRACE_RELOAD_PC:x} is not unique in {path}")
        inserts.append((imul_hits[0], _slot_trace_hook("reload", "uncharted_slot_reload", ["x16", "x19", "x21"], keep_result=True)))
        for at, block in sorted(inserts, key=lambda item: item[0], reverse=True):
            lines[at:at] = block
        path.write_text("".join(lines), encoding="utf-8")
        print(f"slot trace hooks: {len(inserts)} sites ({path.name})")
        return
    raise SystemExit(f"slot trace guard site 0x{SLOT_TRACE_READ_PC:x} not found in the translated code")


PROTECT_HELPERS_ADAPTER = r'''/* uncharted-arm UNCHARTED_TRACE_PROTECT=1 (opt-in, zero cost off): logs the host protection of
 * GPU-tracked guest ranges. UNCHARTED_TRACE_PROTECT_ADDR=<hex> selects ranges that contain that
 * guest address; without it only requests with an unaligned guest address or end are logged. */
static int uncharted_env_flag(const char *name) {
  const char *value = getenv(name);
  return value && value[0] == '1';
}
static int uncharted_protect_trace_on(void) {
  static int on = -1;
  if (on < 0) on = uncharted_env_flag("UNCHARTED_TRACE_PROTECT");
  return on;
}
static int uncharted_protect_trace_match(uint64_t address, uint64_t size, uint64_t start,
                                         uint64_t end) {
  static int have = -1;
  static uint64_t focus;
  if (have < 0) {
    const char *value = getenv("UNCHARTED_TRACE_PROTECT_ADDR");
    have = value && value[0];
    focus = have ? strtoull(value, NULL, 16) : 0;
  }
  if (have) return focus >= start && focus < end;
  const uint64_t page = (uint64_t)sysconf(_SC_PAGESIZE);
  return (address & (page - 1)) != 0 || ((address + size) & (page - 1)) != 0;
}
static void uncharted_protect_trace_log(GuestContext *ctx, const char *stage, uint64_t address,
                                        uint64_t size, int read, int write, uint64_t start,
                                        uint64_t end, int result, int err) {
  fprintf(stderr,
          "[uncharted-trace-protect] %s gpu_protect req=%#llx+%#llx read=%d write=%d "
          "host=%#llx+%#llx result=%d errno=%d\n",
          stage, (unsigned long long)address, (unsigned long long)size, read, write,
          (unsigned long long)start, (unsigned long long)(end - start), result, err);
  GuestContext *proc = process_context(ctx);
  if (proc) {
    for (GuestVMExtent *e = proc->vm_extents; e; e = e->next) {
      if (e->is_free || e->addr >= end || e->addr + e->size <= start) continue;
      fprintf(stderr, "[uncharted-trace-protect]   vma=%#llx+%#llx guest_prot=%d\n",
              (unsigned long long)e->addr, (unsigned long long)e->size, e->prot);
    }
  }
  fflush(stderr);
}
'''

PROTECT_HELPERS_INWARD = r'''/* uncharted-arm UNCHARTED_PROTECT_INWARD=1 (opt-in): a request that removes access rounds inward
 * to whole host pages; partial host pages keep their current protection. Requests that add access
 * still round outward. */
static int uncharted_protect_inward_on(void) {
  static int on = -1;
  if (on < 0) on = uncharted_env_flag("UNCHARTED_PROTECT_INWARD");
  return on;
}
'''

GUEST_GPU_PROTECT_HEADER = "static int guest_gpu_protect(void *user_context, uint64_t address, uint64_t size,\n                             int read, int write) {\n"


def patch_protect_trace_adapter(root: Path) -> None:
    """UNCHARTED_TRACE_PROTECT: log every host protection change that guest_gpu_protect makes.

    The GPU tracker is the only caller that changes host page protection in this runtime (sceKernel
    Mprotect is bookkeeping only), so this covers every host-level RW/RO transition of guest memory.
    Logs the request, the rounded host range, the mprotect result and errno, and the guest VMAs that
    overlap the range with their guest protection (read under the lease). Idempotent.
    """
    path = root / "runtime/core/gow3gpu_runtime_adapter.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_protect_trace_on" in text:
        return
    text = _once(text, "#include <errno.h>\n", "#include <errno.h>\n#include <stdio.h>\n", path)
    text = _once(text, GUEST_GPU_PROTECT_HEADER, PROTECT_HELPERS_ADAPTER + GUEST_GPU_PROTECT_HEADER, path)
    text = _once(text,
                 "  if (!recomp_guest_gpu_memory_acquire(ctx, start, (size_t)(end - start),\n"
                 "                                       PROT_READ, &lease))\n"
                 "    return 0;\n",
                 "  if (!recomp_guest_gpu_memory_acquire(ctx, start, (size_t)(end - start),\n"
                 "                                       PROT_READ, &lease)) {\n"
                 "    if (uncharted_protect_trace_on() &&\n"
                 "        uncharted_protect_trace_match(address, size, start, end))\n"
                 "      uncharted_protect_trace_log(ctx, \"acquire-failed\", address, size, read, write,\n"
                 "                                  start, end, -1, 0);\n"
                 "    return 0;\n"
                 "  }\n",
                 path)
    text = _once(text,
                 "  const int result = mprotect(lease.host_pointer, (size_t)(end - start),\n"
                 "                              protection);\n"
                 "  recomp_guest_memory_release(&lease);\n"
                 "  return result == 0;\n",
                 "  const int result = mprotect(lease.host_pointer, (size_t)(end - start),\n"
                 "                              protection);\n"
                 "  const int saved_errno = errno;\n"
                 "  if (uncharted_protect_trace_on() &&\n"
                 "      uncharted_protect_trace_match(address, size, start, end))\n"
                 "    uncharted_protect_trace_log(ctx, \"mprotect\", address, size, read, write,\n"
                 "                                start, end, result, saved_errno);\n"
                 "  recomp_guest_memory_release(&lease);\n"
                 "  errno = saved_errno;\n"
                 "  return result == 0;\n",
                 path)
    path.write_text(text, encoding="utf-8")


def patch_protect_inward(root: Path) -> None:
    """UNCHARTED_PROTECT_INWARD=1: removals round inward to whole host pages (opt-in). Idempotent.

    Partial host pages at either end keep their protection; additions still round outward. Guest
    protection bookkeeping (sceKernelMprotect extents, sceKernelVirtualQuery) is unchanged, so the
    guest still sees the 4 KiB-granular request it made.
    """
    path = root / "runtime/core/gow3gpu_runtime_adapter.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_protect_inward_on" in text:
        return
    if "uncharted_protect_trace_on" not in text:
        patch_protect_trace_adapter(root)
        text = path.read_text(encoding="utf-8")
    text = _once(text, GUEST_GPU_PROTECT_HEADER, PROTECT_HELPERS_INWARD + GUEST_GPU_PROTECT_HEADER, path)
    text = _once(text,
                 "  const uint64_t start = address & ~(page_size - 1);\n"
                 "  const uint64_t end_unaligned = address + size;\n"
                 "  if (end_unaligned > UINT64_MAX - (page_size - 1)) return 0;\n"
                 "  const uint64_t end = (end_unaligned + page_size - 1) & ~(page_size - 1);\n",
                 "  uint64_t start = address & ~(page_size - 1);\n"
                 "  const uint64_t end_unaligned = address + size;\n"
                 "  if (end_unaligned > UINT64_MAX - (page_size - 1)) return 0;\n"
                 "  uint64_t end = (end_unaligned + page_size - 1) & ~(page_size - 1);\n"
                 "  if (uncharted_protect_inward_on() && (!read || !write)) {\n"
                 "    start = (address + page_size - 1) & ~(page_size - 1);\n"
                 "    end = end_unaligned & ~(page_size - 1);\n"
                 "    if (end <= start) return 1; /* no whole host page: partial pages keep their state */\n"
                 "  }\n",
                 path)
    path.write_text(text, encoding="utf-8")


def patch_protect_trace_mprotect(root: Path) -> None:
    """UNCHARTED_TRACE_PROTECT: log guest sceKernelMprotect requests and the extents they change.

    Bookkeeping only (no host call); shows which guest call set the protection of a tracked page.
    Idempotent.
    """
    path = root / "runtime/kernel/memory/ps4_direct_mem.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_mprotect_traced" in text:
        return
    helper = r'''/* uncharted-arm UNCHARTED_TRACE_PROTECT=1 (opt-in): see patch_protect_trace_mprotect. */
static int uncharted_mprotect_traced(uint64_t vaddr, uint64_t size, uint64_t start, uint64_t end) {
    static int on = -1;
    static int have;
    static uint64_t focus;
    if (on < 0) {
        const char *t = getenv("UNCHARTED_TRACE_PROTECT");
        on = t && t[0] == '1';
        const char *f = getenv("UNCHARTED_TRACE_PROTECT_ADDR");
        have = f && f[0];
        focus = have ? strtoull(f, NULL, 16) : 0;
    }
    if (!on) return 0;
    if (have) return focus >= start && focus < end;
    return (vaddr & 0x3fffULL) != 0 || ((vaddr + size) & 0x3fffULL) != 0;
}

int sceKernelMprotect(GuestContext *ctx, const void *addr, size_t size, int prot) {
'''
    text = _once(text, "int sceKernelMprotect(GuestContext *ctx, const void *addr, size_t size, int prot) {\n",
                 helper, path)
    text = _once(text,
                 "    size_t aligned_size = ((size + (vaddr - aligned_addr)) + 0x3fffULL) & ~0x3fffULL;\n",
                 "    size_t aligned_size = ((size + (vaddr - aligned_addr)) + 0x3fffULL) & ~0x3fffULL;\n"
                 "    const int traced = uncharted_mprotect_traced(vaddr, size, aligned_addr,\n"
                 "                                                 aligned_addr + aligned_size);\n"
                 "    if (traced)\n"
                 "        fprintf(stderr, \"[uncharted-trace-protect] guest sceKernelMprotect req=%#llx+%#llx prot=%d host=%#llx+%#llx\\n\",\n"
                 "                (unsigned long long)vaddr, (unsigned long long)size, prot,\n"
                 "                (unsigned long long)aligned_addr, (unsigned long long)aligned_size);\n",
                 path)
    text = _once(text,
                 "            curr->prot = prot;\n",
                 "            if (traced)\n"
                 "                fprintf(stderr, \"[uncharted-trace-protect]   vma=%#llx+%#llx prot %d -> %d\\n\",\n"
                 "                        (unsigned long long)curr->addr, (unsigned long long)curr->size,\n"
                 "                        curr->prot, prot);\n"
                 "            curr->prot = prot;\n",
                 path)
    path.write_text(text, encoding="utf-8")


CRASH_DUMP_HELPER = r'''static int crash_dump_enabled(void) {
  static int enabled = -1;
  if (enabled < 0) {
    const char *value = getenv("UNCHARTED_CRASH_DUMP");
    enabled = value && value[0] == '1';
  }
  return enabled;
}

/* UNCHARTED_CRASH_DUMP=1 (opt-in, zero cost off): hex and float dump of guest memory at a fatal fault. */
static void crash_dump_range(const char *label, uint64_t guest, uint64_t bytes) {
  GuestContext *ctx = g_current_ctx;
  if (!ctx || !ctx->mem_base || guest > ctx->mem_size || bytes > ctx->mem_size - guest) {
    fprintf(stderr, "[crash-dump] %s guest=0x%llx: outside guest memory\n", label, (unsigned long long)guest);
    return;
  }
  const uint8_t *p = ctx->mem_base + guest;
  fprintf(stderr, "[crash-dump] %s guest=0x%llx bytes=%llu\n", label, (unsigned long long)guest,
          (unsigned long long)bytes);
  for (uint64_t off = 0; off < bytes; off += 16) {
    uint32_t w[4] = {0, 0, 0, 0};
    const uint64_t n = (bytes - off < 16) ? bytes - off : 16;
    memcpy(w, p + off, n);
    float f[4];
    memcpy(f, w, sizeof(f));
    fprintf(stderr, "[crash-dump]  +%04llx: %08x %08x %08x %08x | %g %g %g %g\n", (unsigned long long)off,
            w[0], w[1], w[2], w[3], f[0], f[1], f[2], f[3]);
  }
}

'''

CRASH_DUMP_CALL = r'''      if (crash_dump_enabled()) {
        const uint64_t r13 = x[13], r14 = x[14], rcx = x[21], rsi = x[23];
        const uint64_t slot = r13 + r14 + 0x55d8;
        fprintf(stderr, "[crash-dump] R13=0x%llx R14=0x%llx R13+R14=0x%llx slot=0x%llx RCX=0x%llx RSI=0x%llx index=0x%llx\n",
                (unsigned long long)r13, (unsigned long long)r14, (unsigned long long)(r13 + r14),
                (unsigned long long)slot, (unsigned long long)rcx, (unsigned long long)rsi,
                (unsigned long long)(rsi / 0x4b0));
        crash_dump_range("slot-64..slot+64", slot - 64, 128);
        crash_dump_range("RCX+8 (count word)", rcx + 8, 4);
        crash_dump_range("RCX table head", rcx, 0x40);
        crash_dump_range("R13", r13, 64);
        crash_dump_range("R13+R14", r13 + r14, 64);
      }
'''


def patch_crash_dump(root: Path) -> None:
    """UNCHARTED_CRASH_DUMP=1 (opt-in): at a fatal fault in guest code, dump memory around the fn_0xa93740 slot.

    Inserted into runtime/core/recomp_runtime.c: a helper before crash_handler and a call inside the
    live-register block. Off costs one cached getenv at the fault, nothing on the hot path.
    """
    path = root / "runtime/core/recomp_runtime.c"
    text = path.read_text(encoding="utf-8")
    if "crash_dump_enabled" in text:
        return
    handler = "static void crash_handler(int sig, siginfo_t *si, void *ucontext) {\n"
    live = "      if (x[28] == (uint64_t)(uintptr_t)g_current_ctx->mem_base && x[26] < g_current_ctx->mem_size) {\n"
    if text.count(handler) != 1 or text.count(live) != 1:
        raise SystemExit(f"crash handler anchors are not unique in {path}")
    text = text.replace(handler, CRASH_DUMP_HELPER + handler)
    text = text.replace(live, CRASH_DUMP_CALL + live)
    path.write_text(text, encoding="utf-8")
    print(f"crash dump inserted ({path.name})")


UNCHARTED_WATCH_HELPER = r'''

/* UNCHARTED_WATCH=<hexaddr>:<len>[,<hexaddr>:<len>...] (opt-in, zero cost off): a host thread polls the guest
 * ranges every ~1 ms and prints one line per changed 32-bit word: CLOCK_MONOTONIC ms (the same clock as
 * "[flip-rate] ... mono_ms="), range, offset, old and new word (hex and float). At most 400 lines per range. */
#define UNCHARTED_WATCH_MAX 8
#define UNCHARTED_WATCH_LINES 5000
struct uncharted_watch_range {
  uint64_t addr, len;
  uint8_t *snap;
  unsigned lines;
};
static struct uncharted_watch_range uncharted_watch_ranges[UNCHARTED_WATCH_MAX];
static int uncharted_watch_count = 0;
static uint8_t *uncharted_watch_base = NULL;
static uint64_t uncharted_watch_size = 0;

static long long uncharted_watch_ms(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
}

static void *uncharted_watch_thread(void *arg) {
  (void)arg;
  for (;;) {
    usleep(1000);
    /* UNCHARTED_WATCH_DUMP=1: every 2 s print every word of every range (up to 60 dumps). */
    static int dump_on = -1;
    static long long next_dump_ms = 0;
    static int dumps = 0;
    if (dump_on < 0) {
      const char *d = getenv("UNCHARTED_WATCH_DUMP");
      dump_on = d && d[0] == '1';
    }
    if (dump_on && dumps < 60 && uncharted_watch_ms() >= next_dump_ms) {
      next_dump_ms = uncharted_watch_ms() + 2000;
      dumps++;
      for (int i = 0; i < uncharted_watch_count; i++) {
        struct uncharted_watch_range *r = &uncharted_watch_ranges[i];
        fprintf(stderr, "[uncharted-watch-dump] mono_ms=%lld range=0x%llx len=0x%llx\n", uncharted_watch_ms(),
                (unsigned long long)r->addr, (unsigned long long)r->len);
        for (uint64_t off = 0; off + 4 <= r->len; off += 16) {
          uint32_t w[4] = {0, 0, 0, 0};
          uint64_t n = r->len - off < 16 ? r->len - off : 16;
          memcpy(w, uncharted_watch_base + r->addr + off, (size_t)n);
          float f[4];
          memcpy(f, w, sizeof(f));
          fprintf(stderr, "[uncharted-watch-dump]  +%02llx: %08x %08x %08x %08x | %g %g %g %g\n",
                  (unsigned long long)off, w[0], w[1], w[2], w[3], f[0], f[1], f[2], f[3]);
        }
      }
    }
    for (int i = 0; i < uncharted_watch_count; i++) {
      struct uncharted_watch_range *r = &uncharted_watch_ranges[i];
      uint8_t *now = uncharted_watch_base + r->addr;
      if (memcmp(r->snap, now, (size_t)r->len) == 0) continue;
      for (uint64_t off = 0; off + 4 <= r->len; off += 4) {
        uint32_t oldw, neww;
        float oldf, newf;
        memcpy(&oldw, r->snap + off, 4);
        memcpy(&neww, now + off, 4);
        if (oldw == neww) continue;
        memcpy(&oldf, &oldw, 4);
        memcpy(&newf, &neww, 4);
        if (r->lines < UNCHARTED_WATCH_LINES) {
          r->lines++;
          fprintf(stderr, "[uncharted-watch] mono_ms=%lld range=0x%llx off=+0x%llx old=0x%08x (%g) new=0x%08x (%g)\n",
                  uncharted_watch_ms(), (unsigned long long)r->addr, (unsigned long long)off, oldw, oldf, neww, newf);
        }
      }
      memcpy(r->snap, now, (size_t)r->len);
    }
  }
  return NULL;
}

void uncharted_watch_start(uint8_t *mem_base, uint64_t mem_size) {
  const char *spec = getenv("UNCHARTED_WATCH");
  if (!spec || !*spec) return;
  uncharted_watch_base = mem_base;
  uncharted_watch_size = mem_size;
  const char *p = spec;
  while (*p && uncharted_watch_count < UNCHARTED_WATCH_MAX) {
    char *end = NULL;
    unsigned long long addr = strtoull(p, &end, 0);
    if (end == p || *end != ':') break;
    p = end + 1;
    unsigned long long len = strtoull(p, &end, 0);
    if (end == p) break;
    p = end;
    if (addr + len <= mem_size && len >= 4) {
      struct uncharted_watch_range *r = &uncharted_watch_ranges[uncharted_watch_count++];
      r->addr = addr;
      r->len = len;
      r->snap = (uint8_t *)malloc((size_t)len);
      if (r->snap) memcpy(r->snap, mem_base + addr, (size_t)len);
      fprintf(stderr, "[uncharted-watch] start range=0x%llx len=0x%llx first_word=0x%08x\n", addr, len,
              r->snap ? *(uint32_t *)r->snap : 0u);
    }
    if (*p == ',') p++;
  }
  pthread_t thread;
  if (uncharted_watch_count > 0 && pthread_create(&thread, NULL, uncharted_watch_thread, NULL) == 0)
    pthread_detach(thread);
}
'''


def patch_uncharted_watch(root: Path) -> None:
    """UNCHARTED_WATCH=<addr>:<len>[,...] (opt-in): poll guest ranges and print word changes (see the helper)."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    if "void uncharted_watch_start(uint8_t *mem_base" not in source:
        syscalls.write_text(source + UNCHARTED_WATCH_HELPER, encoding="utf-8")
    path = root / "runtime/core/recomp_runtime.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_watch_start(" in text:
        return
    anchor = "  ctx->mem_size = guest_mem_sz;\n"
    if text.count(anchor) != 1:
        raise SystemExit(f"guest memory size anchor is not unique in {path}")
    text = text.replace(anchor, anchor + "  {\n    void uncharted_watch_start(uint8_t *mem_base, uint64_t mem_size);\n"
                                 "    uncharted_watch_start(mem, guest_mem_sz);\n  }\n")
    path.write_text(text, encoding="utf-8")
    print(f"watch start inserted ({path.name})")


SLOT_SKIP_HELPER = r'''

/* Sentinel path of fn_0xa93740 (U2): the branch taken when slot_a = [R13+R14+0x55d4] == -1 reloads
 * slot_b = [R13+R14+0x55d8] with no bounds check, multiplies by 0x4b0 and uses the global record table.
 * In the crashes slot_b held float bit patterns. The translated code (code_148.s, before the IMUL at 0xa93cf7)
 * compares slot_b with uncharted_slot_skip_limit and, when it is at or above it, logs and jumps to the existing
 * continuation L_fn_0xa93740_loc_0xa93ed0 (the same continuation the guarded path uses for invalid indices).
 * UNCHARTED_SLOT_LIMIT=<n> sets the limit (default 0x1000); UNCHARTED_SLOT_SKIP_BAD=0 disables the check. */
uint32_t uncharted_slot_skip_limit = 0x1000u;

void uncharted_slot_skip_configure(void) {
  const char *skip = getenv("UNCHARTED_SLOT_SKIP_BAD");
  const char *limit = getenv("UNCHARTED_SLOT_LIMIT");
  if (skip && skip[0] == '0') uncharted_slot_skip_limit = 0xffffffffu;
  if (limit && *limit) uncharted_slot_skip_limit = (uint32_t)strtoul(limit, NULL, 0);
  fprintf(stderr, "[uncharted-skip] configured limit=0x%x skip_bad=%d\n", uncharted_slot_skip_limit,
          !(skip && skip[0] == '0'));
}

void uncharted_slot_skip_log(uint64_t value, uint64_t i, uint64_t r13, uint64_t r14, uint64_t slot) {
  static unsigned events = 0;
  events++;
  if (events > 20 && (events % 1000) != 0) return;
  GuestContext *ctx = recomp_get_current_ctx();
  uint32_t n = 0, big = 0, slot_a = 0;
  if (ctx) {
    if (r13 + 0x5524 <= ctx->mem_size) {
      memcpy(&n, ctx->mem_base + r13 + 0x10, 4);
      memcpy(&big, ctx->mem_base + r13 + 0x5520, 4);
    }
    const uint64_t a = r13 + r14 + 0x55d4;
    if (a + 4 <= ctx->mem_size) memcpy(&slot_a, ctx->mem_base + a, 4);
  }
  const uint32_t vb = (uint32_t)value;
  float fb, fa;
  memcpy(&fb, &vb, 4);
  memcpy(&fa, &slot_a, 4);
  fprintf(stderr,
          "[uncharted-skip] event=%u thread=%llu i=%llu slot_b=0x%08x (%g) limit=0x%x N=[R13+0x10]=%u "
          "R13=0x%llx R14=0x%llx slot=0x%llx slot_a=0x%08x (%g) [R13+0x5520]=0x%08x\n",
          events, (unsigned long long)(ctx ? ctx->thread_id : 0), (unsigned long long)i, vb, fb,
          uncharted_slot_skip_limit, n, (unsigned long long)r13, (unsigned long long)r14,
          (unsigned long long)slot, slot_a, fa, big);
}
'''

SLOT_SKIP_ASM = [
    "    // uncharted-slot skip check (sentinel path, no bounds check upstream; default limit 0x1000)\n",
    "    adrp x7, _uncharted_slot_skip_limit@PAGE\n",
    "    ldr w7, [x7, _uncharted_slot_skip_limit@PAGEOFF]\n",
    "    cmp w19, w7\n",
    "    b.lo L_uncharted_slot_skip_ok\n",
]


def patch_slot_skip_bad(root: Path) -> None:
    """Bounds the unguarded slot_b reload of fn_0xa93740 (U2), default ON. See SLOT_SKIP_HELPER.

    Three edits, each idempotent: the C helper in ps4_syscalls.c, the startup call in recomp_init_runtime,
    and the compare-and-branch in code_148.s before the IMUL (code_148.opt.s is regenerated by ninja).
    """
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    source = syscalls.read_text(encoding="utf-8")
    if "void uncharted_slot_skip_configure(void) {" not in source:
        syscalls.write_text(source + SLOT_SKIP_HELPER, encoding="utf-8")
    runtime = root / "runtime/core/recomp_runtime.c"
    text = runtime.read_text(encoding="utf-8")
    if "uncharted_slot_skip_configure();" not in text:
        anchor = "  uncharted_slot_configure();\n"
        if text.count(anchor) != 1:
            raise SystemExit(f"uncharted_slot_configure call is not unique in {runtime}")
        text = text.replace(anchor, anchor + "  { void uncharted_slot_skip_configure(void); uncharted_slot_skip_configure(); }\n")
        runtime.write_text(text, encoding="utf-8")
    path_s = [p for p in _guest_source_files(root) if f"// 0x{SLOT_TRACE_IMUL_PC:x}:" in p.read_text(encoding="utf-8")]
    if len(path_s) != 1:
        raise SystemExit(f"IMUL site 0x{SLOT_TRACE_IMUL_PC:x} not found once in the translated code")
    path = path_s[0]
    text = path.read_text(encoding="utf-8")
    if "uncharted-slot skip check" in text:
        return
    lines = text.splitlines(keepends=True)
    hits = _comment_lines(lines, SLOT_TRACE_IMUL_PC)
    if len(hits) != 1:
        raise SystemExit(f"IMUL site is not unique in {path}")
    call = _arm64_preserving_trace_call("uncharted_slot_skip_log", ["x19", "x15", "x13", "x14", "x16"])
    block = SLOT_SKIP_ASM + call.splitlines(keepends=True) + [
        "    b L_fn_0xa93740_loc_0xa93ed0\n",
        "L_uncharted_slot_skip_ok:\n",
    ]
    lines[hits[0]:hits[0]] = block
    path.write_text("".join(lines), encoding="utf-8")
    print(f"slot skip check inserted before 0x{SLOT_TRACE_IMUL_PC:x} ({path.name})")


SKIP_ELEMENT_DUMP_HELPER = r'''/* uncharted-skip element dump (with UNCHARTED_SLOT_SKIP_BAD, on each logged skip): the 0x400-byte element array at
 * R13+0x55d0 as 32-byte rows (words and floats), the fill source pointer [R13+0x55b0], and the first 0x40 source bytes. */
static void uncharted_skip_element_dump(uint64_t r13, uint64_t i) {
  GuestContext *ctx = recomp_get_current_ctx();
  if (!ctx || r13 + 0x55d0 + 0x400 > ctx->mem_size) return;
  uint64_t src = 0;
  memcpy(&src, ctx->mem_base + r13 + 0x55b0, 8);
  fprintf(stderr, "[uncharted-skip] element array R13+0x55d0 (i=%llu) [R13+0x55b0]=0x%llx\n", (unsigned long long)i,
          (unsigned long long)src);
  for (uint64_t row = 0; row < 0x400; row += 32) {
    uint32_t w[8];
    float f[8];
    memcpy(w, ctx->mem_base + r13 + 0x55d0 + row, sizeof(w));
    memcpy(f, w, sizeof(f));
    fprintf(stderr, "[uncharted-skip]  elem+0x%03llx:", (unsigned long long)row);
    for (int k = 0; k < 8; k++) fprintf(stderr, " %08x", w[k]);
    fprintf(stderr, " |");
    for (int k = 0; k < 8; k++) fprintf(stderr, " %g", f[k]);
    fprintf(stderr, "\n");
  }
  if (src && src + 0x40 <= ctx->mem_size) {
    uint32_t s[16];
    memcpy(s, ctx->mem_base + src, sizeof(s));
    fprintf(stderr, "[uncharted-skip] source 0x%llx:", (unsigned long long)src);
    for (int k = 0; k < 16; k++) fprintf(stderr, " %08x", s[k]);
    fprintf(stderr, "\n");
  } else {
    fprintf(stderr, "[uncharted-skip] source 0x%llx: outside guest memory\n", (unsigned long long)src);
  }
}

'''


def patch_skip_element_dump(root: Path) -> None:
    """Dump the element array and fill source at each logged skip event (see SKIP_ELEMENT_DUMP_HELPER)."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    text = syscalls.read_text(encoding="utf-8")
    if "uncharted_skip_element_dump" in text:
        return
    anchor = "void uncharted_slot_skip_log(uint64_t value, uint64_t i, uint64_t r13, uint64_t r14, uint64_t slot) {\n"
    call_anchor = "  uint32_t n = 0, big = 0, slot_a = 0;\n"
    if text.count(anchor) != 1 or text.count(call_anchor) != 1:
        raise SystemExit(f"skip log anchors are not unique in {syscalls}")
    text = text.replace(anchor, SKIP_ELEMENT_DUMP_HELPER + anchor)
    text = text.replace(call_anchor, call_anchor + "  uncharted_skip_element_dump(r13, i);\n")
    syscalls.write_text(text, encoding="utf-8")
    print(f"skip element dump inserted ({syscalls.name})")


WRITE_TRAP_HELPER = r'''#include <pthread.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
/* UNCHARTED_WRITE_TRAP=1 (opt-in, zero cost off): after the first skip event the page(s) holding the element
 * E (0x40 bytes, guest R13+R14+0x55d0) are made read-only. A store faults into uncharted_write_trap_handle,
 * which logs the writer (host PC, symbol, instruction word, decoded store and value) and makes the page writable;
 * a helper thread re-protects it ~100 us later. Only these pages are trapped. Capped at 200 lines. */
static int uncharted_wt_enabled = -1;
static int uncharted_wt_armed = 0;
static uintptr_t uncharted_wt_lo = 0, uncharted_wt_hi = 0, uncharted_wt_elem = 0;
static volatile int uncharted_wt_pending = 0;
static volatile int uncharted_wt_lines = 0;

static void *uncharted_wt_rearm_thread(void *arg) {
  (void)arg;
  for (;;) {
    usleep(100);
    if (uncharted_wt_pending) {
      uncharted_wt_pending = 0;
      mprotect((void *)uncharted_wt_lo, uncharted_wt_hi - uncharted_wt_lo, PROT_READ);
    }
  }
  return NULL;
}

void uncharted_write_trap_arm(uint64_t guest_elem) {
  if (uncharted_wt_enabled < 0) {
    const char *value = getenv("UNCHARTED_WRITE_TRAP");
    uncharted_wt_enabled = value && value[0] == '1';
  }
  GuestContext *ctx = g_current_ctx;
  if (!uncharted_wt_enabled || uncharted_wt_armed || !ctx || !ctx->mem_base) return;
  const uintptr_t page = (uintptr_t)sysconf(_SC_PAGESIZE);
  const uintptr_t elem = (uintptr_t)(ctx->mem_base + guest_elem);
  uncharted_wt_lo = elem & ~(page - 1);
  uncharted_wt_hi = (elem + 0x40 + page - 1) & ~(page - 1);
  uncharted_wt_elem = elem;
  if (mprotect((void *)uncharted_wt_lo, uncharted_wt_hi - uncharted_wt_lo, PROT_READ) != 0) {
    fprintf(stderr, "[uncharted-wt] mprotect failed for elem guest=0x%llx\n", (unsigned long long)guest_elem);
    return;
  }
  uncharted_wt_armed = 1;
  pthread_t thread;
  if (pthread_create(&thread, NULL, uncharted_wt_rearm_thread, NULL) == 0) pthread_detach(thread);
  fprintf(stderr, "[uncharted-wt] armed element guest=0x%llx host=%p pages=0x%llx..0x%llx\n",
          (unsigned long long)guest_elem, (void *)elem, (unsigned long long)uncharted_wt_lo,
          (unsigned long long)uncharted_wt_hi);
}

static int uncharted_write_trap_handle(void *addr, void *ucontext) {
  const uintptr_t a = (uintptr_t)addr;
  if (!uncharted_wt_armed || a < uncharted_wt_lo || a >= uncharted_wt_hi || !ucontext) return 0;
  mprotect((void *)uncharted_wt_lo, uncharted_wt_hi - uncharted_wt_lo, PROT_READ | PROT_WRITE);
  uncharted_wt_pending = 1;
  if (a < uncharted_wt_elem || a >= uncharted_wt_elem + 0x40 || uncharted_wt_lines >= 200) return 1;
  uncharted_wt_lines++;
  ucontext_t *uc = (ucontext_t *)ucontext;
  const uint64_t pc = uc->uc_mcontext->__ss.__pc;
  const uint32_t insn = *(const uint32_t *)(uintptr_t)pc;
  const unsigned rt = insn & 31;
  Dl_info di;
  const int named = dladdr((void *)(uintptr_t)pc, &di) && di.dli_sname;
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  const long long ms = (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000;
  GuestContext *ctx = g_current_ctx;
  fprintf(stderr, "[uncharted-wt] mono_ms=%lld thread=%llu pc=0x%llx sym=%s+0x%llx store_elem_off=+0x%llx insn=0x%08x",
          ms, (unsigned long long)(ctx ? ctx->thread_id : 0), (unsigned long long)pc,
          named ? di.dli_sname : "?", (unsigned long long)(named ? pc - (uint64_t)(uintptr_t)di.dli_saddr : 0),
          (unsigned long long)(a - uncharted_wt_elem), insn);
  if ((insn & 0xBFC00000u) == 0xB9000000u) {  /* STR Wt/Xt, [Xn, #imm] */
    const uint64_t v = uc->uc_mcontext->__ss.__x[rt];
    fprintf(stderr, " kind=str%s value=0x%llx\n", (insn >> 30) == 3 ? "64" : "32", (unsigned long long)v);
  } else if ((insn & 0x3FC00000u) == 0x3D800000u) {  /* STR Qt, [Xn, #imm] (16 bytes) */
    const __uint128_t q = uc->uc_mcontext->__ns.__v[rt];
    float f[4];
    memcpy(f, &q, sizeof(f));
    fprintf(stderr, " kind=str_q128 value=%g %g %g %g (bits %08x %08x %08x %08x)\n", f[0], f[1], f[2], f[3],
            (uint32_t)q, (uint32_t)(q >> 32), (uint32_t)(q >> 64), (uint32_t)(q >> 96));
  } else if ((insn & 0xFFE0FC00u) == 0xC89FFC00u || (insn & 0xFFE0FC00u) == 0x889FFC00u) {  /* STLR */
    fprintf(stderr, " kind=stlr value=0x%llx\n", (unsigned long long)uc->uc_mcontext->__ss.__x[rt]);
  } else if ((insn & 0x3A400000u) == 0x28000000u) {  /* STP/LDP family, store form */
    const unsigned rt2 = (insn >> 10) & 31;
    fprintf(stderr, " kind=stp x%u=0x%llx x%u=0x%llx\n", rt, (unsigned long long)uc->uc_mcontext->__ss.__x[rt], rt2,
            (unsigned long long)uc->uc_mcontext->__ss.__x[rt2]);
  } else {
    fprintf(stderr, " kind=other\n");
  }
  return 1;
}

'''

WRITE_TRAP_CALL = '''  if (uncharted_write_trap_handle(si ? si->si_addr : NULL, ucontext)) return;
'''


def patch_write_trap(root: Path) -> None:
    """UNCHARTED_WRITE_TRAP=1 (opt-in): trap writes to the skip element after the first skip event (see WRITE_TRAP_HELPER)."""
    runtime = root / "runtime/core/recomp_runtime.c"
    text = runtime.read_text(encoding="utf-8")
    if "uncharted_write_trap_handle(" not in text:
        handler = "static void crash_handler(int sig, siginfo_t *si, void *ucontext) {\n"
        if text.count(handler) != 1:
            raise SystemExit(f"crash_handler anchor is not unique in {runtime}")
        text = text.replace(handler, WRITE_TRAP_HELPER + handler + WRITE_TRAP_CALL)
        runtime.write_text(text, encoding="utf-8")
        print(f"write trap handler inserted ({runtime.name})")
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    stext = syscalls.read_text(encoding="utf-8")
    anchor = "  uncharted_skip_element_dump(r13, i);\n"
    if "uncharted_write_trap_arm" not in stext:
        if stext.count(anchor) != 1:
            raise SystemExit(f"skip dump call anchor is not unique in {syscalls}")
        stext = stext.replace(anchor, anchor + "  if (events == 1) {\n    void uncharted_write_trap_arm(uint64_t);\n"
                                      "    uncharted_write_trap_arm(r13 + r14 + 0x55d0);\n  }\n")
        syscalls.write_text(stext, encoding="utf-8")
        print(f"write trap arm inserted ({syscalls.name})")


def patch_slot_trace_configure(root: Path) -> None:
    """Call uncharted_slot_configure from recomp_init_runtime (the C constructor never runs in this binary).

    The slot switches (UNCHARTED_TRACE_SLOT, UNCHARTED_SLOT_REUSE_GUARDED) are read here, once, at startup.
    Without this call the guard flag stays 0 and every slot hook is skipped.
    """
    path = root / "runtime/core/recomp_runtime.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_slot_configure();" in text:
        return
    init = "GuestContext *recomp_init_runtime(size_t guest_mem_sz, const uint8_t *elf_image,\n"
    anchor = "  tso_crossing_start_report();\n"
    if text.count(init) != 1 or text.count(anchor) != 1:
        raise SystemExit(f"recomp_init_runtime or its tso_crossing_start_report anchor is not unique in {path}")
    text = text.replace(init, "void uncharted_slot_configure(void);\n\n" + init)
    text = text.replace(anchor, anchor + "  uncharted_slot_configure();\n")
    path.write_text(text, encoding="utf-8")
    print(f"slot trace configure call inserted ({path.name})")


READ_DEST_HELPER = r'''/* UNCHARTED_TRACE_READ_DEST=1 (opt-in, zero cost off): log every guest read of >= 64 KiB with fd, offset,
 * length and destination guest address, CLOCK_MONOTONIC ms (same clock as the flip-rate lines). fd->path: see the
 * "[ps4-sys] open" lines (fd numbers are reused; correlate by the open order). At most 4000 lines. */
static int uncharted_read_dest_on = -1;
static void uncharted_read_dest_log(int fd, int positioned, off_t offset, ssize_t ret, uint64_t guest_addr) {
  static unsigned lines = 0;
  if (uncharted_read_dest_on < 0) {
    const char *value = getenv("UNCHARTED_TRACE_READ_DEST");
    uncharted_read_dest_on = value && value[0] == '1';
  }
  if (!uncharted_read_dest_on || ret < 65536 || lines >= 4000) return;
  lines++;
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  fprintf(stderr, "[uncharted-readdest] mono_ms=%lld fd=%d %s offset=%lld len=%lld dest=0x%llx\n",
          (long long)ts.tv_sec * 1000 + ts.tv_nsec / 1000000, fd, positioned ? "pread" : "read",
          (long long)offset, (long long)ret, (unsigned long long)guest_addr);
}

'''
def patch_read_dest_trace(root: Path) -> None:
    """UNCHARTED_TRACE_READ_DEST=1 (opt-in): log guest reads >= 64 KiB (see READ_DEST_HELPER)."""
    path = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    text = path.read_text(encoding="utf-8")
    if "uncharted_read_dest_log(" in text:
        return
    helper_anchor = "static ssize_t uncharted_read_guest_buffer(GuestContext *ctx, int fd,\n"
    call_anchor = "  if (ret > 0) {\n    uncharted_io_account(fd, ret);\n"
    assert text.count(helper_anchor) == 1, "read helper anchor"
    assert text.count(call_anchor) == 2, "io account anchor"  # read helper, then iov helper
    text = text.replace(helper_anchor, READ_DEST_HELPER + helper_anchor)
    text = text.replace(call_anchor, call_anchor + "    uncharted_read_dest_log(fd, positioned, offset, ret, guest_addr);\n", 1)
    path.write_text(text, encoding="utf-8")
    print(f"read dest trace inserted ({path.name})")


GAME_MODE_PAD_MARKER = "// --- uncharted game mode (BEGIN) ---"
GAME_MODE_PAD_BLOCK = r'''
// --- uncharted game mode (BEGIN) ---
// Tells macOS this process is a real-time game. Switches (default ON, =0 disables):
//   UNCHARTED_GAME_ACTIVITY=0  no NSProcessInfo activity (App Nap and idle system sleep off)
//   UNCHARTED_GAME_QOS=0       no QoS or time-constraint change for the main and vblank threads
// Diagnostic (opt-in, nothing runs unless set):
//   UNCHARTED_THREAD_DUMP=<seconds>  every N seconds print each mach thread: name, QoS, policy,
//                                    importance, CPU% over the interval, run state
#include <mach/mach.h>
#include <mach/mach_time.h>
#include <mach/thread_act.h>
#include <mach/thread_policy.h>
#include <pthread/qos.h>

static int uncharted_gm_on(const char *name) {
  const char *v = getenv(name);
  return !(v && v[0] == '0');
}

static id g_uncharted_activity; // ARC-strong: the activity lasts as long as the process

static void uncharted_gm_activity(void) {
  if (g_uncharted_activity || !uncharted_gm_on("UNCHARTED_GAME_ACTIVITY")) return;
  g_uncharted_activity = [[NSProcessInfo processInfo]
      beginActivityWithOptions:(NSActivityUserInitiated | NSActivityLatencyCritical)
                        reason:@"Uncharted 2 real-time game loop"];
  fprintf(stderr, "[game-mode] activity begun: user-initiated (App Nap and idle sleep off), latency-critical\n");
}

static const char *uncharted_gm_qos_name(qos_class_t c) {
  switch (c) {
  case QOS_CLASS_USER_INTERACTIVE: return "user-interactive";
  case QOS_CLASS_USER_INITIATED: return "user-initiated";
  case QOS_CLASS_DEFAULT: return "default";
  case QOS_CLASS_UTILITY: return "utility";
  case QOS_CLASS_BACKGROUND: return "background";
  default: return "unspecified";
  }
}

// Time-constraint policy: the calling thread is guaranteed computation_ns of CPU per period_ns and
// is not preempted inside that budget.
static void uncharted_gm_time_constraint(uint64_t period_ns, uint64_t computation_ns) {
  mach_timebase_info_data_t tb;
  mach_timebase_info(&tb);
  thread_time_constraint_policy_data_t policy;
  policy.period = (uint32_t)(period_ns * tb.denom / tb.numer);
  policy.computation = (uint32_t)(computation_ns * tb.denom / tb.numer);
  policy.constraint = (uint32_t)(2 * computation_ns * tb.denom / tb.numer);
  policy.preemptible = 0;
  kern_return_t kr = thread_policy_set(pthread_mach_thread_np(pthread_self()),
                                       THREAD_TIME_CONSTRAINT_POLICY,
                                       (thread_policy_t)&policy,
                                       THREAD_TIME_CONSTRAINT_POLICY_COUNT);
  fprintf(stderr, "[game-mode] time-constraint period=%.2f ms computation=%.2f ms: %s\n",
          (double)period_ns / 1e6, (double)computation_ns / 1e6, kr == KERN_SUCCESS ? "set" : "FAILED");
}

void uncharted_game_mode_thread(const char *role) {
  if (!uncharted_gm_on("UNCHARTED_GAME_QOS")) return;
  if (strcmp(role, "main") == 0 && !uncharted_gm_on("PS4_GUEST_MAIN_QOS")) return;
  qos_class_t before = QOS_CLASS_UNSPECIFIED;
  int rel = 0;
  pthread_get_qos_class_np(pthread_self(), &before, &rel);
  int err = pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
  fprintf(stderr, "[game-mode] '%s': QoS %s -> user-interactive%s\n", role,
          uncharted_gm_qos_name(before), err ? " (failed)" : "");
  if (strcmp(role, "vblank") == 0) uncharted_gm_time_constraint(16666667ull, 1000000ull);
}

#define UNCHARTED_GM_MAX_THREADS 512
typedef struct { uint64_t tid; uint64_t cpu_us; } UnchartedGmPrev;

static void uncharted_gm_dump(unsigned seconds, UnchartedGmPrev *prev, unsigned *nprev) {
  thread_act_array_t list = NULL;
  mach_msg_type_number_t count = 0;
  if (task_threads(mach_task_self(), &list, &count) != KERN_SUCCESS) return;
  fprintf(stderr, "[gm-threads] %u mach threads, interval %us (first dump: cpu 0 by construction)\n",
          count, seconds);
  for (mach_msg_type_number_t i = 0; i < count; ++i) {
    thread_act_t th = list[i];
    thread_identifier_info_data_t id;
    mach_msg_type_number_t n = THREAD_IDENTIFIER_INFO_COUNT;
    thread_info(th, THREAD_IDENTIFIER_INFO, (thread_info_t)&id, &n);
    thread_basic_info_data_t bi;
    n = THREAD_BASIC_INFO_COUNT;
    thread_info(th, THREAD_BASIC_INFO, (thread_info_t)&bi, &n);
    thread_precedence_policy_data_t prec;
    memset(&prec, 0, sizeof prec);
    n = THREAD_PRECEDENCE_POLICY_COUNT;
    thread_info(th, THREAD_PRECEDENCE_POLICY, (thread_info_t)&prec, &n);
    pthread_t pt = pthread_from_mach_thread_np(th);
    char name[128] = "";
    qos_class_t qos = QOS_CLASS_UNSPECIFIED;
    int rel = 0;
    if (pt) {
      pthread_getname_np(pt, name, sizeof name);
      pthread_get_qos_class_np(pt, &qos, &rel);
    }
    uint64_t cpu_us = (uint64_t)(bi.user_time.seconds + bi.system_time.seconds) * 1000000ull +
                      (uint64_t)bi.user_time.microseconds + (uint64_t)bi.system_time.microseconds;
    double pct = 0.0;
    int found = -1;
    for (unsigned k = 0; k < *nprev; ++k)
      if (prev[k].tid == id.thread_id) { found = (int)k; break; }
    if (found >= 0) {
      pct = (double)(cpu_us - prev[found].cpu_us) / ((double)seconds * 1e6) * 100.0;
      prev[found].cpu_us = cpu_us;
    } else if (*nprev < UNCHARTED_GM_MAX_THREADS) {
      prev[*nprev].tid = id.thread_id;
      prev[*nprev].cpu_us = cpu_us;
      ++*nprev;
    }
    fprintf(stderr,
            "[gm-threads] tid=%llu cpu=%6.1f%% qos=%s rel=%d importance=%d policy=%d state=%d name='%s'\n",
            (unsigned long long)id.thread_id, pct, uncharted_gm_qos_name(qos), rel,
            prec.importance, bi.policy, bi.run_state, name);
    mach_port_deallocate(mach_task_self(), th);
  }
  vm_deallocate(mach_task_self(), (vm_address_t)list, count * sizeof(thread_t));
}

static void *uncharted_gm_dump_main(void *arg) {
  unsigned seconds = (unsigned)(uintptr_t)arg;
  pthread_setname_np("uc:thread-dump");
  pthread_set_qos_class_self_np(QOS_CLASS_UTILITY, 0);
  static UnchartedGmPrev prev[UNCHARTED_GM_MAX_THREADS];
  unsigned nprev = 0;
  for (;;) {
    sleep(seconds);
    uncharted_gm_dump(seconds, prev, &nprev);
  }
  return NULL;
}

void uncharted_game_mode_init(void) {
  static int done;
  if (done) return;
  done = 1;
  uncharted_gm_activity();
  uncharted_game_mode_thread("main");
  const char *dump = getenv("UNCHARTED_THREAD_DUMP");
  long seconds = dump ? atol(dump) : 0;
  if (seconds > 0) {
    pthread_t t;
    if (pthread_create(&t, NULL, uncharted_gm_dump_main, (void *)(uintptr_t)seconds) == 0)
      pthread_detach(t);
  }
}
// --- uncharted game mode (END) ---
'''


def patch_game_mode(root: Path) -> None:
    """Make the process a real-time game to macOS: an NSProcessInfo activity (no App Nap, no idle
    sleep), the main and vblank threads at USER_INTERACTIVE, the vblank thread on a time-constraint
    policy, and an opt-in per-thread dump (UNCHARTED_THREAD_DUMP=<s>). Switches: UNCHARTED_GAME_ACTIVITY=0,
    UNCHARTED_GAME_QOS=0. Idempotent."""
    pad = root / "runtime/modules/libScePad/ps4_pad.m"
    source = pad.read_text(encoding="utf-8")
    if GAME_MODE_PAD_MARKER not in source:
        pad.write_text(source.rstrip("\n") + "\n" + GAME_MODE_PAD_BLOCK, encoding="utf-8")
        print(f"game mode block appended ({pad.name})")

    core = root / "runtime/core/recomp_runtime.c"
    source = core.read_text(encoding="utf-8")
    if "uncharted_game_mode_init" not in source:
        old = ("GuestContext *recomp_init_runtime(size_t guest_mem_sz, const uint8_t *elf_image,\n"
               "                                  size_t image_size, const char *prog_name) {\n")
        if source.count(old) != 1:
            raise SystemExit(f"could not find recomp_init_runtime definition in {core}")
        new = ("// uncharted game mode (ps4_pad.m): see patch_game_mode.\n"
               "void uncharted_game_mode_init(void);\n" + old + "  uncharted_game_mode_init();\n")
        core.write_text(source.replace(old, new, 1), encoding="utf-8")
        print(f"game mode init call inserted ({core.name})")

    vblank = root / "runtime/modules/libSceVideoOut/ps4_videoout.c"
    source = vblank.read_text(encoding="utf-8")
    if "uncharted_game_mode_thread" not in source:
        old = "static void *vblank_thread_func(void *arg) {\n    (void)arg;\n"
        if source.count(old) != 1:
            raise SystemExit(f"could not find vblank_thread_func in {vblank}")
        new = ("void uncharted_game_mode_thread(const char *role); // ps4_pad.m: see patch_game_mode\n"
               + old + "    uncharted_game_mode_thread(\"vblank\");\n")
        vblank.write_text(source.replace(old, new, 1), encoding="utf-8")
        print(f"vblank thread game mode inserted ({vblank.name})")


GAME_MODE_WAIT_MARKER = "// --- uncharted wait and guest QoS (BEGIN) ---"
GAME_MODE_WAIT_BLOCK = r'''
// --- uncharted wait and guest QoS (BEGIN) ---
// UNCHARTED_WAIT_SPIN=1 (default OFF): the hot short waits (EOP spin in ps4_gnmdriver.c, timed mutex
// in ps4_sync.c, AIO poll in ps4_aio.c) spin on the clock with a yield instead of usleep().
// UNCHARTED_GM_GUEST_QOS=0 (default ON, needs UNCHARTED_GAME_QOS on): guest threads named
// "Frame Submission" and "FlipHandler" (the flip path) run at USER_INTERACTIVE, unless PS4_THREAD_QOS
// is set (explicit rules win). GPU Interrupts Handler threads are not raised: ~10 USER_INTERACTIVE
// threads is the limit the GoW3 port measured (raising more starved the GPU threads).
int uncharted_wait_spin_on(void) {
  static int v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_WAIT_SPIN");
    v = (e && e[0] == '1');
  }
  return v;
}

void uncharted_spin_us(uint64_t us) {
  struct timespec a, b;
  clock_gettime(CLOCK_MONOTONIC, &a);
  for (;;) {
#if defined(__aarch64__)
    __builtin_arm_yield();
#endif
    clock_gettime(CLOCK_MONOTONIC, &b);
    int64_t ns = (int64_t)(b.tv_sec - a.tv_sec) * 1000000000LL + (int64_t)(b.tv_nsec - a.tv_nsec);
    if (ns >= (int64_t)us * 1000) return;
  }
}

void uncharted_gm_guest_thread_qos(const char *name) {
  if (!uncharted_gm_on("UNCHARTED_GAME_QOS") || !uncharted_gm_on("UNCHARTED_GM_GUEST_QOS")) return;
  const char *rules = getenv("PS4_THREAD_QOS");
  if (rules && rules[0]) return;
  static const char *const prefixes[] = {"Frame Submission", "FlipHandler"};
  for (size_t i = 0; i < sizeof prefixes / sizeof prefixes[0]; ++i) {
    if (strncmp(name, prefixes[i], strlen(prefixes[i])) == 0) {
      int err = pthread_set_qos_class_self_np(QOS_CLASS_USER_INTERACTIVE, 0);
      fprintf(stderr, "[game-mode] '%s': guest render-path QoS -> user-interactive%s\n", name,
              err ? " (failed)" : "");
      return;
    }
  }
}
// --- uncharted wait and guest QoS (END) ---
'''


def _wait_edit(path: Path, marker: str, old: str, new: str, count: int = 1) -> None:
    source = path.read_text(encoding="utf-8")
    if marker in source:
        return
    if source.count(old) != count:
        raise SystemExit(f"anchor found {source.count(old)}x (want {count}) in {path}: {old[:60]!r}")
    path.write_text(source.replace(old, new), encoding="utf-8")


def patch_game_mode_waits(root: Path) -> None:
    """Opt-in spinning for the hot short waits (UNCHARTED_WAIT_SPIN=1, default off) and the guest
    render-path QoS (UNCHARTED_GM_GUEST_QOS=0 disables; default on). Idempotent."""
    pad = root / "runtime/modules/libScePad/ps4_pad.m"
    source = pad.read_text(encoding="utf-8")
    if GAME_MODE_WAIT_MARKER not in source:
        pad.write_text(source.rstrip("\n") + "\n" + GAME_MODE_WAIT_BLOCK, encoding="utf-8")
        print(f"wait/guest-QoS block appended ({pad.name})")

    thr = root / "runtime/kernel/threading/ps4_threading.c"
    _wait_edit(thr, "void uncharted_gm_guest_thread_qos(const char *name);",
               "static void *recomp_host_thread_runner(void *arg) {\n",
               "void uncharted_gm_guest_thread_qos(const char *name); // ps4_pad.m: patch_game_mode_waits\n"
               "static void *recomp_host_thread_runner(void *arg) {\n")
    _wait_edit(thr, "    uncharted_gm_guest_thread_qos(t->name);",
               "    guest_thread_apply_qos_rules(t->name);\n",
               "    guest_thread_apply_qos_rules(t->name);\n    uncharted_gm_guest_thread_qos(t->name);\n")

    gnm = root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c"
    _wait_edit(gnm, "int uncharted_wait_spin_on(void);",
               "void ps4_eop_spin_yield(uint64_t cur, uint64_t target) {\n",
               "int uncharted_wait_spin_on(void);\nvoid uncharted_spin_us(uint64_t us);\n"
               "void ps4_eop_spin_yield(uint64_t cur, uint64_t target) {\n")
    _wait_edit(gnm, "uncharted_spin_us(50);",
               "    if (s_spins > 500) {\n        usleep(100);\n    }\n",
               "    if (s_spins > 500) {\n        if (uncharted_wait_spin_on()) uncharted_spin_us(50);\n"
               "        else usleep(100);\n    }\n")

    sync = root / "runtime/kernel/sync/ps4_sync.c"
    _wait_edit(sync, "int uncharted_wait_spin_on(void);",
               "static int host_mutex_timedlock(pthread_mutex_t *m, uint64_t usec) {\n",
               "int uncharted_wait_spin_on(void);\nvoid uncharted_spin_us(uint64_t us);\n"
               "static int host_mutex_timedlock(pthread_mutex_t *m, uint64_t usec) {\n")
    _wait_edit(sync, "uncharted_spin_us(20);",
               "    if (usec - elapsed > 1000) {\n      usleep(50);\n    }\n",
               "    if (usec - elapsed > 1000) {\n      if (uncharted_wait_spin_on()) uncharted_spin_us(20);\n"
               "      else usleep(50);\n    }\n")

    aio = root / "runtime/kernel/aio/ps4_aio.c"
    source = aio.read_text(encoding="utf-8")
    if "int uncharted_wait_spin_on(void);" not in source:
        lines = source.splitlines(keepends=True)
        first_inc = next(i for i, l in enumerate(lines) if l.startswith("#include"))
        lines.insert(first_inc + 1, "int uncharted_wait_spin_on(void);\nvoid uncharted_spin_us(uint64_t us);\n")
        source = "".join(lines)
        if source.count("        usleep(10);\n") != 2:
            raise SystemExit(f"expected 2 AIO usleep(10) polls in {aio}")
        source = source.replace("        usleep(10);\n",
                                "        if (uncharted_wait_spin_on()) uncharted_spin_us(10);\n"
                                "        else usleep(10);\n")
        aio.write_text(source, encoding="utf-8")
    print(f"wait-spin and guest-QoS hooks applied ({root.name})")


def patch_qos_upgrade(root: Path) -> None:
    """Upgrade trees patched before the guest-main switch and the flip-path-only guest QoS list.
    Exact-text replacements; no-op when already applied."""
    pad = root / "runtime/modules/libScePad/ps4_pad.m"
    source = pad.read_text(encoding="utf-8")
    edits = [
        ('void uncharted_game_mode_thread(const char *role) {\n  if (!uncharted_gm_on("UNCHARTED_GAME_QOS")) return;\n',
         'void uncharted_game_mode_thread(const char *role) {\n  if (!uncharted_gm_on("UNCHARTED_GAME_QOS")) return;\n'
         '  if (strcmp(role, "main") == 0 && !uncharted_gm_on("PS4_GUEST_MAIN_QOS")) return;\n'),
        ('static const char *const prefixes[] = {"GPU Interrupts Handler", "Frame Submission", "FlipHandler"};',
         'static const char *const prefixes[] = {"Frame Submission", "FlipHandler"};'),
    ]
    for old, new in edits:
        if new in source:
            continue
        if source.count(old) != 1:
            raise SystemExit(f"qos upgrade anchor not found in {pad}: {old[:50]!r}")
        source = source.replace(old, new, 1)
    pad.write_text(source, encoding="utf-8")
    print(f"qos upgrade checked ({pad.name})")


def patch_u2_keyboard_movement(pad: Path) -> None:
    """Map WASD to analog movement and reserve the arrows for digital D-pad input."""
    source = pad.read_text(encoding="utf-8")
    original = source
    old = """  // --- Directional / Left Stick ---
  case 126: // Up Arrow
  case 13:  // W
    g_key_up = isDown ? 1 : 0;
    break;
  case 125: // Down Arrow
  case 1:   // S
    g_key_down = isDown ? 1 : 0;
    break;
  case 123: // Left Arrow
  case 0:   // A
    g_key_left = isDown ? 1 : 0;
    break;
  case 124: // Right Arrow
  case 2:   // D
    g_key_right = isDown ? 1 : 0;
    break;
"""
    new = """  // Arrow keys send D-pad buttons only.
  case 126: // Up Arrow
    btn = ORBIS_PAD_BUTTON_UP;
    break;
  case 125: // Down Arrow
    btn = ORBIS_PAD_BUTTON_DOWN;
    break;
  case 123: // Left Arrow
    btn = ORBIS_PAD_BUTTON_LEFT;
    break;
  case 124: // Right Arrow
    btn = ORBIS_PAD_BUTTON_RIGHT;
    break;

  // --- Left Stick ---
  case 13: // W
    g_key_up = isDown;
    break;
  case 1: // S
    g_key_down = isDown;
    break;
  case 0: // A
    g_key_left = isDown;
    break;
  case 2: // D
    g_key_right = isDown;
    break;
"""
    start = "  // Update digital D-pad button states\n"
    end = "  if (btn != 0) {\n"
    if new not in source:
        if source.count(old) != 1 or source.count(start) != 1:
            raise SystemExit(f"U2 keyboard mapping anchors not found in {pad}")
        first = source.index(start)
        last = source.find(end, first)
        if last == -1:
            raise SystemExit(f"U2 keyboard button update not found in {pad}")
        source = (source[:first] + source[last:]).replace(old, new, 1)
    stick = """      float stickX = gp.leftThumbstick.xAxis.value;
      float stickY = gp.leftThumbstick.yAxis.value;
      lx = (uint8_t)((stickX + 1.0f) * 127.5f);
      ly = (uint8_t)((-stickY + 1.0f) * 127.5f);
"""
    stick_merge = """      // Active keyboard movement owns the left stick even with a controller connected.
      if (lx == 128 && ly == 128) {
        float stickX = gp.leftThumbstick.xAxis.value;
        float stickY = gp.leftThumbstick.yAxis.value;
        lx = (uint8_t)((stickX + 1.0f) * 127.5f);
        ly = (uint8_t)((-stickY + 1.0f) * 127.5f);
      }
"""
    if stick_merge not in source:
        if source.count(stick) != 1:
            raise SystemExit(f"U2 controller stick anchor not found in {pad}")
        source = source.replace(stick, stick_merge, 1)
    if source != original:
        pad.write_text(source, encoding="utf-8")


def patch_uma_guest_base_loader(path: Path) -> None:
    """Publish the guest mapping base to the GPU library (gow3gpu_set_guest_host_base, optional).

    Used by GOW3_UMA_ALIAS=1 in the GPU library (patch_uma_alias): arena memory is imported from
    mem_base + guest address. The export is resolved with dlsym, so GPU builds without it still load.
    """
    source = path.read_text(encoding="utf-8")
    if 'gow3gpu_set_guest_host_base' in source:
        return
    anchor = "  if (ps4_gow3gpu_install_runtime_apis(ctx, set_memory_api, set_host_api,"
    if source.count(anchor) != 1:
        raise SystemExit(f"patch_uma_guest_base_loader: anchor not unique in {path}")
    block = (
        "  /* gow3 UMA alias: publish the guest mapping (guest A lives at mem_base + A). */\n"
        "  {\n"
        "    typedef int (*SetGuestHostBaseFn)(void *base, uint64_t size);\n"
        "    SetGuestHostBaseFn set_guest_host_base =\n"
        "        (SetGuestHostBaseFn)dlsym(g_candidate_library, \"gow3gpu_set_guest_host_base\");\n"
        "    if (set_guest_host_base && ctx->mem_base)\n"
        "      set_guest_host_base(ctx->mem_base, (uint64_t)ctx->mem_size);\n"
        "  }\n"
    )
    path.write_text(source.replace(anchor, block + anchor, 1), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", choices=("u1", "u2", "u3"), default="u1",
                        help="collection executable the build directory was translated from")
    parser.add_argument("--root", type=Path, required=True, help="PS4Recomp output directory")
    parser.add_argument("--game-dir", required=True, help="Host folder mapped to /app0")
    parser.add_argument("--width", type=int, default=2560)
    parser.add_argument("--height", type=int, default=1440)
    args = parser.parse_args()
    if args.width < 640 or args.height < 480 or args.width > 7680 or args.height > 7680:
        parser.error("output dimensions must be in the range 640..7680 by 480..7680")
    patch_main(args.root / "main.c", args.game_dir)
    patch_gpu_loader(args.root / "runtime/core/gow3gpu_runtime_loader.c", args.width, args.height)
    patch_uma_guest_base_loader(args.root / "runtime/core/gow3gpu_runtime_loader.c")
    patch_gnm_driver(args.root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c")
    patch_gnm_submit_trace(args.root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c")
    patch_gnm_eop_event_data(args.root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c")
    patch_stall_diagnostics(args.root / "runtime/kernel/threading/ps4_threading.c")
    patch_sce_cond_timedwait(args.root / "runtime/kernel/sync/ps4_sync.c")
    patch_sce_cond_trace(args.root / "runtime/kernel/sync/ps4_sync.c")
    patch_pthread_condattr_shims(args.root / "runtime/kernel/sync/ps4_sync.c")
    if args.game == "u1":
        # Diagnostics at fixed Uncharted 1 guest addresses.
        patch_guest_callback_trace(args.root)
        patch_event_ring_trace(args.root)
        if not patch_eop_tick_wait(args.root, required=False):
            patch_frame_begin_eop_wait(args.root)
    patch_pad_read_trace(args.root / "runtime/modules/libScePad/ps4_pad.m")
    if args.game == "u2":
        patch_u2_keyboard_movement(args.root / "runtime/modules/libScePad/ps4_pad.m")
    if args.game == "u1":
        patch_job_idle_sleep(args.root)
    else:
        patch_job_idle_sleep_by_pattern(args.root)
        patch_eop_tick_wait(args.root)
    patch_job_lock_wait_by_pattern(args.root)
    patch_wait_backtrace(args.root)
    patch_sync_object_trace(args.root)
    patch_flip_rate_trace(args.root)
    patch_gnm_unresolved_guards(args.root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c")
    patch_videodec2(args.root)
    patch_guest_read_syscalls(args.root / "runtime/kernel/syscalls/ps4_syscalls.c")
    patch_guest_iov_bounds(args.root / "runtime/kernel/syscalls/ps4_syscalls.c")
    patch_aio_guest_read_writeback(args.root / "runtime/kernel/aio/ps4_aio.c")
    patch_gpu_fault_safe_writeback(args.root / "runtime/core/gow3gpu_runtime_adapter.c")
    patch_gnm_compute_queues(args.root)
    patch_compute_queue_hardening(args.root / "runtime/core/gow3gpu_gnm_adapter.c")
    patch_eop_source_delivery(args.root)
    # Synchronisation and event-delivery hardening (audit items 6, 18-22, 29). UNCHARTED_LEGACY_SYNC=1
    # restores the previous behaviour where noted in each function.
    patch_equeue_refcount_growth(args.root)
    patch_gnm_eq_event_table(args.root)
    patch_ksem_timed_refcount(args.root)
    patch_evf_cancel_generation(args.root)
    patch_sync_lazy_init_cas(args.root)
    patch_sce_errno_wrappers(args.root)
    patch_cxa_guard_ordering(args.root)
    patch_thread_cancel_semantics(args.root)
    patch_videoout_close_drain(args.root)
    patch_compute_doorbell_order(args.root)
    patch_system_service_loadexec(args.root)
    patch_gnm_wait_semantics(args.root)
    patch_aio_wait_publication(args.root)
    patch_vfs_slot_reuse(args.root)
    patch_vfs_casefold(args.root)
    patch_direct_mem_validation(args.root)
    patch_direct_mem_legacy_switch(args.root)
    patch_protect_trace_adapter(args.root)
    patch_protect_trace_mprotect(args.root)
    patch_protect_inward(args.root)
    patch_audio_ajm_batches(args.root)
    patch_fiber_guest_ranges(args.root)
    patch_assert_trap_log(args.root)
    patch_frame_begin_wait_30s(args.root)
    patch_trace_io_counter(args.root)
    if args.game == "u2":
        patch_slot_trace_hooks(args.root)
        patch_slot_trace_configure(args.root)
        patch_crash_dump(args.root)
        patch_uncharted_watch(args.root)
        patch_slot_skip_bad(args.root)
        patch_skip_element_dump(args.root)
        patch_read_dest_trace(args.root)
    patch_direct_mem_exact_release(args.root)
    patch_evf_handle_under_table_lock(args.root)
    patch_aio_id_skip_inflight(args.root)
    patch_fiber_range_helper_order(args.root)
    patch_low_latency_sync(args.root)
    patch_game_mode(args.root)
    patch_game_mode_waits(args.root)
    patch_qos_upgrade(args.root)


# Upgrade path for trees generated before the unmap/trace fix. The same text is written into
# patch_gnm_compute_queues' implementation.
COMPUTE_UNMAP_OLD = r'''    result = g_compute_unmap(vqid);
    free(queue->shadow);
    free(queue->read_value);
    memset(queue, 0, sizeof(*queue));
'''
COMPUTE_UNMAP_NEW = r'''    result = g_compute_unmap(vqid);
    /* Free only on ORBIS_OK: the GPU library drops the queue then. On refusal it may still
     * reference the shadow ring and read pointer, so the queue stays as it is. */
    if (result == 0) {
      free(queue->shadow);
      free(queue->read_value);
      memset(queue, 0, sizeof(*queue));
    } else {
      fprintf(stderr, "[gow3gpu-route] compute queue %u unmap refused: 0x%x\n", vqid,
              (unsigned)result);
    }
'''
COMPUTE_MAP_TRACE_OLD = r'''  pthread_mutex_unlock(&g_compute_mutex);
  fprintf(stderr,
          "[gow3gpu-route] compute queue pipe %u queue %u ring 0x%llx (%u dw) read ptr 0x%llx "
          "-> vqueue %d\n",
          pipe_id, queue_id, (unsigned long long)ring_base_guest, ring_size_dw,
          (unsigned long long)read_ptr_guest, vqid);
'''
COMPUTE_MAP_TRACE_NEW = r'''  pthread_mutex_unlock(&g_compute_mutex);
  if (compute_trace()) {
    static unsigned traced_maps;
    if (traced_maps < 64) {
      ++traced_maps;
      fprintf(stderr,
              "[gow3gpu-route] sceGnmMapComputeQueue ok: pipe %u queue %u ring 0x%llx (%u dw) "
              "read ptr 0x%llx -> vqid %d\n",
              pipe_id, queue_id, (unsigned long long)ring_base_guest, ring_size_dw,
              (unsigned long long)read_ptr_guest, vqid);
    }
  }
'''


def patch_compute_queue_hardening(adapter: Path) -> None:
    """Free a compute queue's shadow storage only when the GPU library accepts the unmap, and
    trace a successful sceGnmMapComputeQueue under UNCHARTED_COMPUTE_TRACE. Idempotent."""
    text = adapter.read_text(encoding="utf-8")
    if COMPUTE_UNMAP_NEW not in text:
        if text.count(COMPUTE_UNMAP_OLD) != 1:
            raise SystemExit(f"could not find the compute unmap block in {adapter}")
        text = text.replace(COMPUTE_UNMAP_OLD, COMPUTE_UNMAP_NEW, 1)
    if COMPUTE_MAP_TRACE_NEW not in text:
        if text.count(COMPUTE_MAP_TRACE_OLD) != 1:
            raise SystemExit(f"could not find the compute map trace in {adapter}")
        text = text.replace(COMPUTE_MAP_TRACE_OLD, COMPUTE_MAP_TRACE_NEW, 1)
    adapter.write_text(text, encoding="utf-8")


EOP_SOURCE_GNM_FUNC = r'''/* Source-id delivery, used when the GPU library exports gow3gpu_set_eop_source_callback: fire
 * only the equeue events registered for source_id (0x40 graphics end-of-pipe, 0..6 for a
 * compute queue's ReleaseMem), as the kernel does per interrupt. */
void ps4_gnm_notify_eop_source(uint32_t source_id) {
    static unsigned trace_source_count;
    int matched = 0;
    pthread_mutex_lock(&s_gnm_eq_mutex);
    for (int i = 0; i < 16; i++) {
        if (!s_gnm_eq_events[i].active || s_gnm_eq_events[i].id != source_id) continue;
        matched = 1;
        if (getenv("UNCHARTED_GNM_TRACE") && trace_source_count < 64) {
            ++trace_source_count;
            fprintf(stderr, "[uncharted-arm] GNM EOP source=0x%x -> eq=%d event id=0x%llx\n",
                    (unsigned)source_id, (int)s_gnm_eq_events[i].eq,
                    (unsigned long long)s_gnm_eq_events[i].id);
        }
        ps4_equeue_trigger_event(s_gnm_eq_events[i].eq, s_gnm_eq_events[i].id, ORBIS_KERNEL_EVFILT_GRAPHICS_CORE, (int64_t)s_gnm_eq_events[i].id, s_gnm_eq_events[i].udata);
    }
    if (!matched && getenv("UNCHARTED_GNM_TRACE") && trace_source_count < 64) {
        ++trace_source_count;
        fprintf(stderr, "[uncharted-arm] GNM EOP source=0x%x -> no registered equeue event\n",
                (unsigned)source_id);
    }
    pthread_mutex_unlock(&s_gnm_eq_mutex);
}

'''

EOP_SOURCE_LOADER_CB_OLD = "int ps4_gow3gpu_notify(const char *text, int milliseconds) {\n"
EOP_SOURCE_LOADER_CB_NEW = r'''/* GPU library EOP source channel: forwards each completion (source id) to the guest equeues. */
void ps4_gnm_notify_eop_source(uint32_t source_id);
static void ps4_gow3gpu_eop_source(void *user, uint32_t source_id) {
  (void)user;
  ps4_gnm_notify_eop_source(source_id);
}

''' + EOP_SOURCE_LOADER_CB_OLD
EOP_SOURCE_LOADER_REG_OLD = "  SetKeyboardCallbackFn set_keyboard_callback =\n"
EOP_SOURCE_LOADER_REG_NEW = r'''  /* Per-source EOP delivery: each graphics EOP (0x40) and compute completion (pipe id) fires
   * only its own guest equeue event. UNCHARTED_EOP_LEGACY=1 keeps the all-events notify and
   * no compute forwarding, for bisecting regressions. */
  {
    typedef int (*SetEopSourceCallbackFn)(void (*callback)(void *, uint32_t), void *user);
    SetEopSourceCallbackFn set_eop_source =
        (SetEopSourceCallbackFn)dlsym(g_candidate_library, "gow3gpu_set_eop_source_callback");
    const char *legacy = getenv("UNCHARTED_EOP_LEGACY");
    if (set_eop_source && !(legacy && legacy[0] && legacy[0] != '0')) {
      set_eop_source(ps4_gow3gpu_eop_source, NULL);
      fprintf(stderr, "[uncharted-arm] EOP delivery: per-source equeue events\n");
    } else {
      fprintf(stderr, "[uncharted-arm] EOP delivery: legacy all-events (%s)\n",
              set_eop_source ? "UNCHARTED_EOP_LEGACY" : "GPU library has no source export");
    }
  }
''' + EOP_SOURCE_LOADER_REG_OLD


def patch_eop_source_delivery(root: Path) -> None:
    """Register the GPU library's EOP source callback so each completion fires only its own
    guest equeue event (0x40 for graphics, 0..6 for compute). Idempotent."""
    gnm = root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c"
    loader = root / "runtime/core/gow3gpu_runtime_loader.c"
    gnm_text = gnm.read_text(encoding="utf-8")
    if "void ps4_gnm_notify_eop_source(uint32_t source_id) {" not in gnm_text:
        anchor = "void ps4_gnm_notify_eop(void) {\n"
        if gnm_text.count(anchor) != 1:
            raise SystemExit(f"could not find ps4_gnm_notify_eop in {gnm}")
        gnm.write_text(gnm_text.replace(anchor, EOP_SOURCE_GNM_FUNC + anchor, 1), encoding="utf-8")
    loader_text = loader.read_text(encoding="utf-8")
    if "gow3gpu_set_eop_source_callback" not in loader_text:
        for old, new in ((EOP_SOURCE_LOADER_CB_OLD, EOP_SOURCE_LOADER_CB_NEW),
                         (EOP_SOURCE_LOADER_REG_OLD, EOP_SOURCE_LOADER_REG_NEW)):
            if loader_text.count(old) != 1:
                raise SystemExit(f"could not find loader anchor in {loader}")
            loader_text = loader_text.replace(old, new, 1)
        loader.write_text(loader_text, encoding="utf-8")


# Item 33 (game switching). The PC port (src/runtime_services.c load_exec) writes the request to a
# handoff file and exits with 101; the launcher starts the next executable. The ARM64 stub discarded
# path and argv. scripts/arm64/run.sh reads UNCHARTED_LOADEXEC_FILE, starts the matching build and
# passes it the argv recorded here.
LOADEXEC_STUB_OLD = r'''int32_t sceSystemServiceLoadExec(const char *path, const char *argv[]) {
    (void)path;
    (void)argv;
    fprintf(stderr, "[ps4-recomp] sceSystemServiceLoadExec called for path: %s\n", path ? path : "(null)");
    return 0;
}
'''
LOADEXEC_STUB_NEW = r'''/* Game switching, the PC contract (src/runtime_services.c load_exec): the request is written to the
 * handoff file named by UNCHARTED_LOADEXEC_FILE (guest path, then one argument per line) and the
 * process ends with exit code 101. scripts/arm64/run.sh then starts the build of the named game. */
#define UNCHARTED_LOADEXEC_EXIT 101
int32_t sceSystemServiceLoadExec(const char *path, const char *argv[]) {
    fprintf(stderr, "[ps4-recomp] sceSystemServiceLoadExec path: %s\n", path ? path : "(null)");
    if (!path || !*path) return -EINVAL;
    const char *handoff = getenv("UNCHARTED_LOADEXEC_FILE");
    if (!handoff || !*handoff) {
        fprintf(stderr, "[ps4-recomp] sceSystemServiceLoadExec: UNCHARTED_LOADEXEC_FILE is not set, request ignored\n");
        return 0;
    }
    char tmp_path[4200];
    snprintf(tmp_path, sizeof tmp_path, "%s.tmp", handoff);
    FILE *f = fopen(tmp_path, "wb");
    if (!f) return -EIO;
    fprintf(f, "%s\n", path);
    for (int i = 0; argv && argv[i] && i < 32; ++i) fprintf(f, "%s\n", argv[i]);
    if (fclose(f) != 0 || rename(tmp_path, handoff) != 0) {
        remove(tmp_path);
        return -EIO;
    }
    fprintf(stderr, "[ps4-recomp] sceSystemServiceLoadExec: handoff written, exiting with %d\n",
            UNCHARTED_LOADEXEC_EXIT);
    fflush(NULL);
    /* _exit: exit() would run the GPU library's destructors, which can wait for the GPU. */
    _exit(UNCHARTED_LOADEXEC_EXIT);
}
'''
LOADEXEC_INCLUDE_OLD = "#include <errno.h>\n"
LOADEXEC_INCLUDE_NEW = "#include <errno.h>\n#include <stdlib.h>\n#include <unistd.h>\n"
LOADEXEC_SHIM_OLD = r'''    const char **argv = argvGuest ? (const char **)(ctx->mem_base + argvGuest) : NULL;
    ctx->rax = (uint64_t)(int64_t)sceSystemServiceLoadExec(path, argv);
'''
LOADEXEC_SHIM_NEW = r'''    /* argv is a guest array of guest pointers: translate up to 32 entries, stopping at NULL. */
    const char *host_argv[33];
    memset(host_argv, 0, sizeof host_argv);
    if (argvGuest && ctx->mem_base) {
        for (int i = 0; i < 32; ++i) {
            uint64_t entry = argvGuest + (uint64_t)i * 8u;
            if (entry + 8 > ctx->mem_size) break;
            uint64_t strGuest;
            memcpy(&strGuest, ctx->mem_base + entry, sizeof strGuest);
            if (!strGuest || strGuest >= ctx->mem_size) break;
            host_argv[i] = (const char *)(ctx->mem_base + strGuest);
        }
    }
    ctx->rax = (uint64_t)(int64_t)sceSystemServiceLoadExec(path, host_argv);
'''


def patch_system_service_loadexec(root: Path) -> None:
    """Item 33: sceSystemServiceLoadExec writes the handoff file and exits; argv is translated from
    guest memory. Idempotent."""
    path = root / "runtime/modules/libSceSystemService/ps4_system_service.c"
    source = path.read_text(encoding="utf-8")
    if "UNCHARTED_LOADEXEC_FILE" in source:
        return
    for old, new in ((LOADEXEC_INCLUDE_OLD, LOADEXEC_INCLUDE_NEW),
                     (LOADEXEC_STUB_OLD, LOADEXEC_STUB_NEW),
                     (LOADEXEC_SHIM_OLD, LOADEXEC_SHIM_NEW)):
        if source.count(old) != 1:
            raise SystemExit(f"could not find LoadExec anchor in {path}")
        source = source.replace(old, new, 1)
    path.write_text(source, encoding="utf-8")


# ---------------------------------------------------------------------------------------------
# Synchronisation and event delivery (audit items 6, 18-22, 29). Each patch is idempotent: it
# checks its marker first and raises SystemExit when an anchor no longer matches.
# UNCHARTED_LEGACY_SYNC=1 restores the previous observable behaviour for items 18-22 and 29
# (drop at 64 events, no coalescing of posts, no waiter drain, no cancel generation, timed wait
# returns on the first ETIMEDOUT, raw errno from scePthread*, plain guard publication). The
# deferred free of objects still in use is kept in both modes: the old immediate destroy was
# undefined behaviour, not a behaviour anyone relies on.
# ---------------------------------------------------------------------------------------------

SYNC_LEGACY_HELPER = r'''#include <stdlib.h>
#include <unistd.h>
#include <time.h>
static int uncharted_legacy_sync(void) {
  static int mode = -1;
  if (mode < 0) {
    const char *v = getenv("UNCHARTED_LEGACY_SYNC");
    mode = v && v[0] && v[0] != '0';
  }
  return mode;
}

'''

SYNC_MONO_HELPERS = r'''static void uncharted_mono_deadline(struct timespec *mono, uint64_t usec) {
  clock_gettime(CLOCK_MONOTONIC, mono);
  mono->tv_sec += (time_t)(usec / 1000000ULL);
  mono->tv_nsec += (long)((usec % 1000000ULL) * 1000ULL);
  if (mono->tv_nsec >= 1000000000L) {
    mono->tv_sec += 1;
    mono->tv_nsec -= 1000000000L;
  }
}

static int uncharted_mono_expired(const struct timespec *mono) {
  struct timespec now;
  clock_gettime(CLOCK_MONOTONIC, &now);
  return now.tv_sec > mono->tv_sec || (now.tv_sec == mono->tv_sec && now.tv_nsec >= mono->tv_nsec);
}

/* pthread_cond_timedwait takes a wall-clock deadline on this host. Derive it from the monotonic
 * deadline on every wait, so a clock step cannot shorten or stretch the timeout. */
static void uncharted_mono_to_realtime(const struct timespec *mono, struct timespec *rt) {
  struct timespec now_m, now_r;
  clock_gettime(CLOCK_MONOTONIC, &now_m);
  clock_gettime(CLOCK_REALTIME, &now_r);
  int64_t rem = (int64_t)(mono->tv_sec - now_m.tv_sec) * 1000000000LL +
                (int64_t)(mono->tv_nsec - now_m.tv_nsec);
  if (rem < 0) rem = 0;
  int64_t ns = (int64_t)now_r.tv_nsec + rem;
  rt->tv_sec = now_r.tv_sec + (time_t)(ns / 1000000000LL);
  rt->tv_nsec = (long)(ns % 1000000000LL);
}

'''


def _region(text: str, start: str, end: str | None, new: str, path: Path,
            end_inclusive: bool = False) -> str:
    """Replace [start, end) with new. end=None means to the end of the file."""
    if text.count(start) != 1:
        raise SystemExit(f"{path}: anchor missing or not unique: {start[:70]!r}")
    s = text.index(start)
    if end is None:
        e = len(text)
    else:
        e = text.find(end, s + len(start))
        if e < 0:
            raise SystemExit(f"{path}: end anchor missing after {start[:50]!r}: {end[:50]!r}")
        if end_inclusive:
            e += len(end)
    return text[:s] + new + text[e:]


def _once(text: str, old: str, new: str, path: Path) -> str:
    """Exact single replacement; a no-op when the new text is already present."""
    if new in text:
        return text
    if text.count(old) != 1:
        raise SystemExit(f"{path}: anchor missing or not unique: {old[:70]!r}")
    return text.replace(old, new, 1)


EQUEUE_CORE = r'''#include <time.h>
#include <unistd.h>
#define MAX_EQUEUES 128
#define EQUEUE_CAPACITY 64 /* initial ring size: a full ring grows, it does not drop events */

typedef struct {
    int32_t id;
    int in_use;     /* slot owned; freed when a deleted queue has no users left */
    int is_deleted;
    int refs;       /* operations and waiters inside the queue (table mutex) */
    char name[64];
    pthread_mutex_t mutex;
    pthread_cond_t cond;
    OrbisKernelEvent *events;
    int capacity;
    int overflow_logged;
    int head;
    int tail;
    int count;
} KernelEqueueInternal;

static KernelEqueueInternal g_equeues[MAX_EQUEUES];
static pthread_mutex_t g_eq_table_mutex = PTHREAD_MUTEX_INITIALIZER;
static int32_t g_next_eq_id = 1;

''' + SYNC_LEGACY_HELPER + SYNC_MONO_HELPERS + r'''/* Live queue only (a deleted queue stays allocated while users remain). Table mutex held. */
static KernelEqueueInternal *find_equeue_locked(OrbisKernelEqueue id) {
    if (id <= 0) return NULL;
    for (int i = 0; i < MAX_EQUEUES; i++) {
        if (g_equeues[i].in_use && !g_equeues[i].is_deleted && g_equeues[i].id == id) {
            return &g_equeues[i];
        }
    }
    return NULL;
}

/* Table mutex held and no user inside the queue. */
static void free_equeue_slot_locked(KernelEqueueInternal *eq) {
    if (!eq->in_use) return;
    pthread_mutex_destroy(&eq->mutex);
    pthread_cond_destroy(&eq->cond);
    free(eq->events);
    eq->events = NULL;
    eq->capacity = 0;
    eq->in_use = 0;
}

/* Table mutex held. Pins the queue for one operation; paired with equeue_unpin. */
static KernelEqueueInternal *equeue_pin_locked(OrbisKernelEqueue id) {
    KernelEqueueInternal *eq = find_equeue_locked(id);
    if (eq) eq->refs++;
    return eq;
}

static void equeue_unpin(KernelEqueueInternal *eq) {
    pthread_mutex_lock(&g_eq_table_mutex);
    if (--eq->refs == 0 && eq->is_deleted) free_equeue_slot_locked(eq);
    pthread_mutex_unlock(&g_eq_table_mutex);
}

/* Event mutex held. Doubles the ring, keeping the events in order. */
static int equeue_grow_locked(KernelEqueueInternal *eq) {
    int newcap = eq->capacity * 2;
    OrbisKernelEvent *grown = (OrbisKernelEvent *)malloc(sizeof(OrbisKernelEvent) * (size_t)newcap);
    if (!grown) {
        fprintf(stderr, "[equeue] queue %d: cannot grow past %d pending events, event dropped\n",
                (int)eq->id, eq->capacity);
        return 0;
    }
    for (int i = 0; i < eq->count; i++) {
        grown[i] = eq->events[(eq->head + i) % eq->capacity];
    }
    free(eq->events);
    eq->events = grown;
    eq->capacity = newcap;
    eq->head = 0;
    eq->tail = eq->count;
    if (!eq->overflow_logged) {
        eq->overflow_logged = 1;
        fprintf(stderr, "[equeue] queue %d: more than %d pending events, growing (none dropped)\n",
                (int)eq->id, newcap / 2);
    }
    return 1;
}

/* Event mutex held. One live entry per (ident, filter): a repeat updates the pending entry's
 * data and udata instead of taking a second slot. Returns 0 only when the event was dropped. */
static int equeue_insert_locked(KernelEqueueInternal *eq, uint64_t ident, int16_t filter,
                                int64_t data, void *udata, int is_trigger) {
    if (is_trigger || !uncharted_legacy_sync()) {
        for (int i = 0; i < eq->count; i++) {
            OrbisKernelEvent *ev = &eq->events[(eq->head + i) % eq->capacity];
            if (ev->ident == ident && ev->filter == filter) {
                ev->data = data;
                ev->udata = udata;
                if (is_trigger) ev->fflags++;
                return 1;
            }
        }
    }
    if (eq->count == eq->capacity) {
        if (uncharted_legacy_sync() || !equeue_grow_locked(eq)) return 0;
    }
    OrbisKernelEvent *ev = &eq->events[eq->tail];
    ev->ident = ident;
    ev->filter = filter;
    ev->flags = 0;
    ev->fflags = is_trigger ? 1 : 0;
    ev->data = data;
    ev->udata = udata;
    eq->tail = (eq->tail + 1) % eq->capacity;
    eq->count++;
    return 1;
}

int sceKernelCreateEqueue(OrbisKernelEqueue *eqOut, const char *name) {
    if (!eqOut) return -EINVAL;

    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = NULL;
    for (int i = 0; i < MAX_EQUEUES; i++) {
        if (!g_equeues[i].in_use) {
            eq = &g_equeues[i];
            break;
        }
    }

    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -ENOMEM;
    }
    eq->events = (OrbisKernelEvent *)malloc(sizeof(OrbisKernelEvent) * EQUEUE_CAPACITY);
    if (!eq->events) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -ENOMEM;
    }
    eq->capacity = EQUEUE_CAPACITY;
    eq->overflow_logged = 0;
    eq->id = g_next_eq_id++;
    eq->in_use = 1;
    eq->is_deleted = 0;
    eq->refs = 0;
    eq->head = 0;
    eq->tail = 0;
    eq->count = 0;
    if (name) {
        strncpy(eq->name, name, sizeof(eq->name) - 1);
        eq->name[sizeof(eq->name) - 1] = '\0';
    } else {
        eq->name[0] = '\0';
    }

    pthread_mutex_init(&eq->mutex, NULL);
    pthread_cond_init(&eq->cond, NULL);

    *eqOut = eq->id;
    pthread_mutex_unlock(&g_eq_table_mutex);
    return 0;
}

int sceKernelDeleteEqueue(OrbisKernelEqueue id) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = find_equeue_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&eq->mutex);
    eq->is_deleted = 1;
    pthread_cond_broadcast(&eq->cond);
    pthread_mutex_unlock(&eq->mutex);

    /* Waiters still inside wake, see is_deleted and leave; the last one frees the objects. */
    if (eq->refs == 0) free_equeue_slot_locked(eq);
    pthread_mutex_unlock(&g_eq_table_mutex);
    return 0;
}

void ps4_equeue_destroy(void) {
    pthread_mutex_lock(&g_eq_table_mutex);
    for (int i = 0; i < MAX_EQUEUES; i++) {
        KernelEqueueInternal *eq = &g_equeues[i];
        if (!eq->in_use || eq->is_deleted) continue;
        pthread_mutex_lock(&eq->mutex);
        eq->is_deleted = 1;
        pthread_cond_broadcast(&eq->cond);
        pthread_mutex_unlock(&eq->mutex);
        if (eq->refs == 0) free_equeue_slot_locked(eq);
    }
    pthread_mutex_unlock(&g_eq_table_mutex);
}

int ps4_equeue_post_event(OrbisKernelEqueue id, uint64_t ident, int16_t filter, int64_t data, void *udata) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    int rc = eq->is_deleted ? -EINVAL : 0;
    if (rc == 0 && equeue_insert_locked(eq, ident, filter, data, udata, 0)) {
        pthread_cond_signal(&eq->cond);
    }
    pthread_mutex_unlock(&eq->mutex);
    equeue_unpin(eq);
    return rc;
}

int ps4_equeue_exists(OrbisKernelEqueue id) {
    pthread_mutex_lock(&g_eq_table_mutex);
    int ok = find_equeue_locked(id) ? 1 : 0;
    pthread_mutex_unlock(&g_eq_table_mutex);
    return ok;
}

int ps4_equeue_trigger_event(OrbisKernelEqueue id, uint64_t ident, int16_t filter, int64_t data, void *udata) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    int rc = eq->is_deleted ? -EINVAL : 0;
    if (rc == 0) {
        (void)equeue_insert_locked(eq, ident, filter, data, udata, 1);
        // Broadcast: several threads may be blocked on the same queue.
        pthread_cond_broadcast(&eq->cond);
    }
    pthread_mutex_unlock(&eq->mutex);
    equeue_unpin(eq);
    return rc;
}

static void remove_events_locked(KernelEqueueInternal *eq, uint64_t ident, int16_t filter) {
    int write_idx = 0;
    int original_count = eq->count;
    for (int i = 0; i < original_count; i++) {
        int idx = (eq->head + i) % eq->capacity;
        if (eq->events[idx].filter == filter && eq->events[idx].ident == ident) {
            continue;
        }
        if (write_idx != i) {
            int target_idx = (eq->head + write_idx) % eq->capacity;
            eq->events[target_idx] = eq->events[idx];
        }
        write_idx++;
    }
    eq->count = write_idx;
    eq->tail = (eq->head + write_idx) % eq->capacity;
}

int ps4_equeue_remove_events(OrbisKernelEqueue id, uint64_t ident, int16_t filter) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }
    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);
    if (!eq->is_deleted) remove_events_locked(eq, ident, filter);
    pthread_mutex_unlock(&eq->mutex);
    equeue_unpin(eq);
    return 0;
}

int sceKernelWaitEqueue(OrbisKernelEqueue id, OrbisKernelEvent *eventsOut, int numEvents, int *outCount, const uint32_t *timeout) {
    if (outCount) {
        *outCount = 0;
    }
    if (numEvents <= 0) {
        return ORBIS_KERNEL_ERROR_EINVAL;
    }
    if (!eventsOut) {
        return ORBIS_KERNEL_ERROR_EFAULT;
    }

    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return ORBIS_KERNEL_ERROR_EBADF;
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    if (eq->is_deleted) {
        pthread_mutex_unlock(&eq->mutex);
        equeue_unpin(eq);
        return ORBIS_KERNEL_ERROR_EBADF;
    }

    /* timeout 0 is poll mode: take only events already present. */
    struct timespec mono = {0, 0};
    if (timeout && *timeout != 0) uncharted_mono_deadline(&mono, *timeout);
    if (!(timeout && *timeout == 0)) {
        while (eq->count == 0 && !eq->is_deleted) {
            if (timeout) {
                if (uncharted_mono_expired(&mono)) break;
                struct timespec rt;
                uncharted_mono_to_realtime(&mono, &rt);
                (void)pthread_cond_timedwait(&eq->cond, &eq->mutex, &rt);
            } else {
                pthread_cond_wait(&eq->cond, &eq->mutex);
            }
        }
    }

    if (eq->is_deleted) {
        pthread_mutex_unlock(&eq->mutex);
        equeue_unpin(eq);
        return ORBIS_KERNEL_ERROR_EBADF;
    }

    int n = 0;
    while (eq->count > 0 && n < numEvents) {
        eventsOut[n] = eq->events[eq->head];
        eq->head = (eq->head + 1) % eq->capacity;
        eq->count--;
        n++;
    }

    if (outCount) {
        *outCount = n;
    }

    pthread_mutex_unlock(&eq->mutex);
    equeue_unpin(eq);

    if (n == 0) {
        return ORBIS_KERNEL_ERROR_ETIMEDOUT;
    }
    return 0;
}

'''

EQUEUE_USER_DELETE = r'''int sceKernelDeleteUserEvent(OrbisKernelEqueue id, int ident) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return 0x80020009; // ORBIS_KERNEL_ERROR_EBADF
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    int write_idx = 0;
    int original_count = eq->count;
    for (int i = 0; i < original_count; i++) {
        int idx = (eq->head + i) % eq->capacity;
        if (eq->events[idx].filter == ORBIS_KERNEL_EVFILT_USER && (int)eq->events[idx].ident == ident) {
            continue;
        }
        if (write_idx != i) {
            int target_idx = (eq->head + write_idx) % eq->capacity;
            eq->events[target_idx] = eq->events[idx];
        }
        write_idx++;
    }
    eq->count = write_idx;
    eq->tail = (eq->head + write_idx) % eq->capacity;

    pthread_mutex_unlock(&eq->mutex);
    equeue_unpin(eq);
    return 0;
}

'''

EQUEUE_MARK = "static int32_t g_next_eq_id = 1;"


def patch_equeue_refcount_growth(root: Path) -> None:
    """Item 18 (equeue). One live entry per (ident, filter); the ring grows instead of dropping at
    64; a deleted queue's mutex and cond are freed only after the last operation or waiter leaves.
    Legacy (UNCHARTED_LEGACY_SYNC=1): drop at capacity and no coalescing of posts."""
    path = root / "runtime/kernel/equeue/ps4_equeue.c"
    text = path.read_text(encoding="utf-8")
    if "equeue_grow_locked" not in text:
        text = _region(text, "#define MAX_EQUEUES 128", "// Shims for guest execution",
                       EQUEUE_CORE, path)
    if "equeue_pin_locked(id);\n    if (!eq) {\n        pthread_mutex_unlock(&g_eq_table_mutex);\n        return 0x80020009" not in text:
        text = _region(text, "int sceKernelDeleteUserEvent(OrbisKernelEqueue id, int ident) {",
                       "uint64_t sceKernelGetEventId(const OrbisKernelEvent *ev) {",
                       EQUEUE_USER_DELETE, path)
    path.write_text(text, encoding="utf-8")


GNM_ADD_EQ = r'''static int gnm_eq_legacy_sync(void) {
    const char *v = getenv("UNCHARTED_LEGACY_SYNC");
    return v && v[0] && v[0] != '0';
}

/* One registration per (eq, id): a repeat updates its slot instead of taking another. A full
 * table is reported as a failure, not accepted silently. */
int32_t sceGnmAddEqEvent(uint64_t eq, uint64_t id, void *udata) {
    pthread_mutex_lock(&s_gnm_eq_mutex);
    int slot = -1;
    int updated = 0;
    if (!gnm_eq_legacy_sync()) {
        for (int i = 0; i < 16; i++) {
            if (s_gnm_eq_events[i].active && s_gnm_eq_events[i].eq == (OrbisKernelEqueue)eq &&
                s_gnm_eq_events[i].id == id) {
                slot = i;
                updated = 1;
                break;
            }
        }
    }
    if (slot < 0) {
        for (int i = 0; i < 16; i++) {
            if (!s_gnm_eq_events[i].active) {
                slot = i;
                break;
            }
        }
    }
    if (slot >= 0) {
        s_gnm_eq_events[slot].eq = (OrbisKernelEqueue)eq;
        s_gnm_eq_events[slot].id = id;
        s_gnm_eq_events[slot].udata = udata;
        s_gnm_eq_events[slot].active = true;
    }
    pthread_mutex_unlock(&s_gnm_eq_mutex);
    if (slot < 0) {
        fprintf(stderr, "[gnm] sceGnmAddEqEvent: all 16 event slots in use, eq=%d id=0x%llx NOT registered\n",
                (int)eq, (unsigned long long)id);
    }
    fprintf(stderr, "[gnm] sceGnmAddEqEvent: registered eq=%d id=0x%llx udata=%p (%s)\n",
            (int)eq, (unsigned long long)id, udata,
            slot < 0 ? "table full" : updated ? "updated" : "added");
    return slot >= 0 ? ORBIS_GNM_OK : ORBIS_GNM_ERROR_FAILURE;
}

'''

GNM_DELETE_EQ = r'''int32_t sceGnmDeleteEqEvent(uint64_t eq, uint64_t id) {
    pthread_mutex_lock(&s_gnm_eq_mutex);
    for (int i = 0; i < 16; i++) {
        if (s_gnm_eq_events[i].active && s_gnm_eq_events[i].eq == (OrbisKernelEqueue)eq && s_gnm_eq_events[i].id == id) {
            s_gnm_eq_events[i].active = false;
            if (gnm_eq_legacy_sync()) break;
        }
    }
    pthread_mutex_unlock(&s_gnm_eq_mutex);
    return ORBIS_GNM_OK;
}
'''


def patch_gnm_eq_event_table(root: Path) -> None:
    """Item 18 (GNM). sceGnmAddEqEvent updates an existing (eq, id) instead of taking a second slot;
    sceGnmDeleteEqEvent removes every match. Legacy: first-match delete, new slot per add."""
    path = root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c"
    text = path.read_text(encoding="utf-8")
    if "gnm_eq_legacy_sync" not in text:
        text = _region(text, "int32_t sceGnmAddEqEvent(uint64_t eq, uint64_t id, void *udata) {",
                       "int32_t sceGnmDeleteEqEvent(uint64_t eq, uint64_t id) {", GNM_ADD_EQ, path)
        text = _region(text, "int32_t sceGnmDeleteEqEvent(uint64_t eq, uint64_t id) {", "\n}\n",
                       GNM_DELETE_EQ, path, end_inclusive=True)
    path.write_text(text, encoding="utf-8")


KSEM_CORE = r'''
''' + SYNC_LEGACY_HELPER + SYNC_MONO_HELPERS + r'''static RecompKernelSema *get_ksem(OrbisKernelSema id) {
  if (id <= 0 || id >= MAX_KSEMS) return NULL;
  RecompKernelSema *s = &g_ksem_table[id];
  if (!s->in_use || s->magic != KSEM_MAGIC) return NULL;
  return s;
}

/* Each operation pins the semaphore (refs) for its whole run. Delete leaves the mutex and cond
 * in place until the last pinned user has left. */
static RecompKernelSema *ksem_acquire(OrbisKernelSema id) {
  pthread_mutex_lock(&g_ksem_table_lock);
  RecompKernelSema *s = get_ksem(id);
  if (s) s->refs++;
  pthread_mutex_unlock(&g_ksem_table_lock);
  return s;
}

static void ksem_release(RecompKernelSema *s) {
  pthread_mutex_lock(&g_ksem_table_lock);
  if (--s->refs == 0 && s->magic == 0 && s->in_use) {
    pthread_mutex_destroy(&s->mutex);
    pthread_cond_destroy(&s->cond);
    s->in_use = 0;
  }
  pthread_mutex_unlock(&g_ksem_table_lock);
}

'''

KSEM_OPS = r'''int sceKernelDeleteSema(OrbisKernelSema sem) {
  pthread_mutex_lock(&g_ksem_table_lock);
  RecompKernelSema *s = get_ksem(sem);
  if (!s) {
    pthread_mutex_unlock(&g_ksem_table_lock);
    return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
  }

  pthread_mutex_lock(&s->mutex);
  s->magic = 0;
  pthread_cond_broadcast(&s->cond);
  pthread_mutex_unlock(&s->mutex);

  /* Waiters still inside wake, see magic 0 and leave; the last one frees the objects. */
  if (s->refs == 0) {
    pthread_mutex_destroy(&s->mutex);
    pthread_cond_destroy(&s->cond);
    s->in_use = 0;
  }
  pthread_mutex_unlock(&g_ksem_table_lock);
  return 0;
}

int sceKernelSignalSema(OrbisKernelSema sem, int32_t signalCount) {
  if (signalCount <= 0) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH

  int rc = 0;
  pthread_mutex_lock(&s->mutex);
  if (s->magic != KSEM_MAGIC) {
    rc = 0x80020003;
  } else if (s->current_count + signalCount > s->max_count) {
    rc = 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  } else {
    s->current_count += signalCount;
    if (sema_stats_on()) s->last_signal_ns = sema_now_ns();
    // Wakes as many waiters as units arrived (each needs one), not all of them: God of War III's
    // job workers wait on one semaphore and a broadcast per job woke all five, four to sleep
    // again. A waiter needing more than one unit could miss its turn that way: then all wake.
    if (s->multi_waiters > 0 || signalCount >= s->num_waiters) {
      pthread_cond_broadcast(&s->cond);
    } else {
      for (int32_t i = 0; i < signalCount; i++) {
        pthread_cond_signal(&s->cond);
      }
    }
  }
  pthread_mutex_unlock(&s->mutex);
  ksem_release(s);
  return rc;
}

/* Runs with the semaphore pinned. Item 19: after a timed wake the count is checked again, so a
 * unit that arrived with the timeout is consumed rather than reported as a timeout. The deadline is
 * monotonic. Legacy: the first ETIMEDOUT is a timeout. */
static int ksem_wait_pinned(RecompKernelSema *s, int32_t needCount, uint32_t *pTimeout) {
  const int legacy = uncharted_legacy_sync();
  pthread_mutex_lock(&s->mutex);
  if (s->magic != KSEM_MAGIC) {
    pthread_mutex_unlock(&s->mutex);
    return 0x80020003;
  }
  if (s->current_count >= needCount) {
    s->current_count -= needCount;
    pthread_mutex_unlock(&s->mutex);
    return 0;
  }

  if (pTimeout && *pTimeout == 0) {
    pthread_mutex_unlock(&s->mutex);
    return 0x8002003c; // ORBIS_KERNEL_ERROR_ETIMEDOUT
  }

  const int64_t spin = sema_spin_ns();
  if (spin > 0 && !pTimeout) { // a timed wait keeps its exact timeout
    pthread_mutex_unlock(&s->mutex);
    const int caught = sema_watch(&s->current_count, needCount, spin);
    pthread_mutex_lock(&s->mutex);
    if (s->magic != KSEM_MAGIC) {
      pthread_mutex_unlock(&s->mutex);
      return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
    }
    if (caught && s->current_count >= needCount) {
      s->current_count -= needCount;
      pthread_mutex_unlock(&s->mutex);
      if (sema_stats_on()) {
        pthread_mutex_lock(&g_sema_stats_lock);
        ++g_sema_spin_hits;
        pthread_mutex_unlock(&g_sema_stats_lock);
      }
      return 0;
    }
  }

  struct timespec mono_deadline = {0, 0};
  if (pTimeout) uncharted_mono_deadline(&mono_deadline, *pTimeout);
  int timed_out = 0;
  s->num_waiters++;
  if (needCount > 1) s->multi_waiters++;
  while (s->magic == KSEM_MAGIC && s->current_count < needCount) {
    if (pTimeout) {
      if (uncharted_mono_expired(&mono_deadline)) {
        timed_out = 1;
        break;
      }
      struct timespec rt;
      uncharted_mono_to_realtime(&mono_deadline, &rt);
      if (pthread_cond_timedwait(&s->cond, &s->mutex, &rt) == ETIMEDOUT && legacy) {
        timed_out = 1;
        break;
      }
    } else {
      pthread_cond_wait(&s->cond, &s->mutex);
    }
  }

  s->num_waiters--;
  if (needCount > 1) s->multi_waiters--;
  if (timed_out && (legacy || s->current_count < needCount)) {
    if (pTimeout) *pTimeout = 0;
    pthread_mutex_unlock(&s->mutex);
    return 0x8002003c; // ORBIS_KERNEL_ERROR_ETIMEDOUT
  }
  if (s->magic != KSEM_MAGIC) {
    pthread_mutex_unlock(&s->mutex);
    return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
  }

  s->current_count -= needCount;
  const uint64_t signal_ns = s->last_signal_ns;
  pthread_mutex_unlock(&s->mutex);
  if (sema_stats_on()) sema_note_wake(signal_ns);
  return 0;
}

int sceKernelWaitSema(OrbisKernelSema sem, int32_t needCount, uint32_t *pTimeout) {
  if (needCount <= 0) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
  int rc = ksem_wait_pinned(s, needCount, pTimeout);
  ksem_release(s);
  return rc;
}

int sceKernelPollSema(OrbisKernelSema sem, int32_t needCount) {
  if (needCount <= 0) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH

  int rc = 0x80020010; // ORBIS_KERNEL_ERROR_EBUSY
  pthread_mutex_lock(&s->mutex);
  if (s->magic != KSEM_MAGIC) {
    rc = 0x80020003;
  } else if (s->current_count >= needCount) {
    s->current_count -= needCount;
    rc = 0;
  }
  pthread_mutex_unlock(&s->mutex);
  ksem_release(s);
  return rc;
}

int sceKernelCancelSema(OrbisKernelSema sem, int32_t setCount, int32_t *pNumWaitThreads) {
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH

  pthread_mutex_lock(&s->mutex);
  if (pNumWaitThreads) {
    *pNumWaitThreads = s->num_waiters;
  }
  s->current_count = (setCount < 0) ? s->init_count : setCount;
  pthread_cond_broadcast(&s->cond);
  pthread_mutex_unlock(&s->mutex);
  ksem_release(s);
  return 0;
}

'''


def patch_ksem_timed_refcount(root: Path) -> None:
    """Item 19 (kernel semaphores). Timed wait rechecks the count after a timeout and uses a
    monotonic deadline; delete defers freeing the mutex and cond to the last pinned user.
    Legacy: the first ETIMEDOUT is a timeout."""
    path = root / "runtime/kernel/sync/ps4_semaphore.c"
    text = path.read_text(encoding="utf-8")
    text = _once(text, "} RecompKernelSema;", "  int refs; // pinned operations (g_ksem_table_lock)\n} RecompKernelSema;", path)
    text = _once(text, "  s->last_signal_ns = 0;\n  pthread_mutex_init(&s->mutex, NULL);",
                 "  s->last_signal_ns = 0;\n  s->refs = 0;\n  pthread_mutex_init(&s->mutex, NULL);", path)
    if "ksem_wait_pinned(" not in text:
        text = _region(text, "static RecompKernelSema *get_ksem(OrbisKernelSema id) {",
                       "int sceKernelCreateSema(OrbisKernelSema *sem,", KSEM_CORE, path)
        text = _region(text, "int sceKernelDeleteSema(OrbisKernelSema sem) {",
                       "// Guest shims for Kernel Semaphores", KSEM_OPS, path)
    path.write_text(text, encoding="utf-8")


EVF_HELPERS = r'''/* Table lock, then the flag's mutex (the order used by the rest of this file). */
#define UNCHARTED_EVF_CANCELED ((int32_t)0x80020055) /* ORBIS ECANCELED (85): HYPOTHESIS, no PC reference */
'''

EVF_DELETE = SYNC_LEGACY_HELPER + SYNC_MONO_HELPERS + EVF_HELPERS + r'''int32_t sceKernelDeleteEventFlag(OrbisKernelEventFlag id) {
    pthread_mutex_lock(&g_evf_table_lock);
    RecompInternalEventFlag *f = get_evf(id);
    if (!f) {
        pthread_mutex_unlock(&g_evf_table_lock);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }

    pthread_mutex_lock(&f->mutex);
    f->magic = 0;
    pthread_cond_broadcast(&f->cond);
    /* Waiters inside the wait leave on the broadcast (magic is 0); the objects go after the last. */
    while (f->waiters > 0) {
        pthread_mutex_unlock(&f->mutex);
        usleep(200);
        pthread_mutex_lock(&f->mutex);
        pthread_cond_broadcast(&f->cond);
    }
    pthread_mutex_unlock(&f->mutex);
    pthread_mutex_destroy(&f->mutex);
    pthread_cond_destroy(&f->cond);
    f->in_use = 0;
    pthread_mutex_unlock(&g_evf_table_lock);

    return 0;
}

'''

EVF_WAIT = r'''int32_t sceKernelWaitEventFlag(OrbisKernelEventFlag id, uint64_t bitPattern, uint32_t waitMode, uint64_t *resultPattern, OrbisKernelUseconds *timeout) {
    const int legacy = uncharted_legacy_sync();
    pthread_mutex_lock(&g_evf_table_lock);
    RecompInternalEventFlag *f = get_evf(id);
    if (!f) {
        pthread_mutex_unlock(&g_evf_table_lock);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }
    pthread_mutex_lock(&f->mutex);
    pthread_mutex_unlock(&g_evf_table_lock);

    if (timeout && *timeout == 0) {
        if (check_evf_condition(f->pattern, bitPattern, waitMode)) {
            if (resultPattern) {
                *resultPattern = f->pattern;
            }
            if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_ALL) {
                f->pattern = 0;
            } else if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_PAT) {
                f->pattern &= ~bitPattern;
            }
            pthread_mutex_unlock(&f->mutex);
            return 0;
        }
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_ETIMEDOUT;
    }

    /* Item 20: a cancel bumps cancel_gen; waiters that see it leave with the cancel status. */
    struct timespec mono_deadline = {0, 0};
    if (timeout) uncharted_mono_deadline(&mono_deadline, *timeout);
    const uint32_t gen = f->cancel_gen;
    int timed_out = 0;
    f->waiters++;
    while (f->magic == EVF_MAGIC && (legacy || f->cancel_gen == gen) &&
           !check_evf_condition(f->pattern, bitPattern, waitMode)) {
        if (timeout) {
            if (uncharted_mono_expired(&mono_deadline)) {
                timed_out = 1;
                break;
            }
            struct timespec rt;
            uncharted_mono_to_realtime(&mono_deadline, &rt);
            if (pthread_cond_timedwait(&f->cond, &f->mutex, &rt) == ETIMEDOUT && legacy) {
                timed_out = 1;
                break;
            }
        } else {
            pthread_cond_wait(&f->cond, &f->mutex);
        }
    }
    f->waiters--;

    if (f->magic != EVF_MAGIC) {
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }
    if (!legacy && f->cancel_gen != gen) {
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        pthread_mutex_unlock(&f->mutex);
        return UNCHARTED_EVF_CANCELED;
    }
    if (timed_out && (legacy || !check_evf_condition(f->pattern, bitPattern, waitMode))) {
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        if (timeout) {
            *timeout = 0;
        }
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_ETIMEDOUT;
    }

    if (resultPattern) {
        *resultPattern = f->pattern;
    }
    if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_ALL) {
        f->pattern = 0;
    } else if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_PAT) {
        f->pattern &= ~bitPattern;
    }

    pthread_mutex_unlock(&f->mutex);
    return 0;
}

'''

EVF_CANCEL = r'''int32_t sceKernelCancelEventFlag(OrbisKernelEventFlag id, uint64_t setPattern, int32_t *pNumWaitThreads) {
    const int legacy = uncharted_legacy_sync();
    pthread_mutex_lock(&g_evf_table_lock);
    RecompInternalEventFlag *f = get_evf(id);
    if (!f) {
        pthread_mutex_unlock(&g_evf_table_lock);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }
    pthread_mutex_lock(&f->mutex);
    pthread_mutex_unlock(&g_evf_table_lock);

    if (pNumWaitThreads) {
        *pNumWaitThreads = legacy ? 0 : f->waiters;
    }
    f->pattern = setPattern;
    f->cancel_gen++;
    pthread_cond_broadcast(&f->cond);
    pthread_mutex_unlock(&f->mutex);
    return 0;
}

'''


def patch_evf_cancel_generation(root: Path) -> None:
    """Item 20 (event flags). Cancel reports the waiter count, sets the pattern, bumps a generation
    and wakes the waiters, which return the cancel status. Delete waits for waiters to leave.
    Legacy: cancel reports zero waiters and waiters ignore the generation."""
    path = root / "runtime/kernel/sync/ps4_event_flag.c"
    text = path.read_text(encoding="utf-8")
    text = _once(text, "} RecompInternalEventFlag;",
                 "    uint32_t cancel_gen; /* bumped by each cancel */\n    int waiters;         /* threads inside sceKernelWaitEventFlag */\n} RecompInternalEventFlag;", path)
    text = _once(text, "    *idOut = (OrbisKernelEventFlag)slot;",
                 "    f->cancel_gen = 0;\n    f->waiters = 0;\n    *idOut = (OrbisKernelEventFlag)slot;", path)
    if "UNCHARTED_EVF_CANCELED" not in text:
        text = _region(text, "int32_t sceKernelDeleteEventFlag(OrbisKernelEventFlag id) {",
                       "int32_t sceKernelSetEventFlag(OrbisKernelEventFlag id, uint64_t bitPattern) {",
                       EVF_DELETE, path)
        text = _region(text, "int32_t sceKernelWaitEventFlag(", "\n// Guest shims\n", EVF_WAIT, path)
        text = _region(text, "int32_t sceKernelCancelEventFlag(OrbisKernelEventFlag id, uint64_t setPattern, int32_t *pNumWaitThreads) {",
                       "void shim_sceKernelCancelEventFlag(GuestContext *ctx) {", EVF_CANCEL, path)
    path.write_text(text, encoding="utf-8")


SCE_ERRNO_HELPER = r'''/* Orbis ABI for scePthread*: 0x80020000 | errno (PC ERR() in src/runtime_thread.c). The shims
 * return positive errno, and SHIM_RETURN is a plain return, so the shim runs on a copy of the
 * context and its result is encoded afterwards. Legacy: the raw errno is returned. */
static void sce_errno_call(GuestContext *ctx, void (*fn)(GuestContext *)) {
  if (uncharted_legacy_sync()) {
    fn(ctx);
    return;
  }
  GuestContext tmp = *ctx;
  fn(&tmp);
  ctx->rsp = tmp.rsp;
  ctx->rax = tmp.rax ? (uint64_t)(int64_t)(int32_t)(0x80020000u | (uint32_t)tmp.rax) : 0;
}

'''

SCE_WRAPPED = ["shim_pthread_mutex_init", "shim_pthread_mutex_lock", "shim_pthread_mutex_trylock",
               "shim_pthread_mutex_unlock", "shim_pthread_mutex_destroy", "shim_pthread_mutexattr_init",
               "shim_pthread_mutexattr_destroy", "shim_pthread_mutexattr_settype",
               "shim_pthread_cond_init", "shim_pthread_cond_destroy"]


def patch_sce_errno_wrappers(root: Path) -> None:
    """Item 21 (errors). scePthread* wrappers return Orbis-encoded errors; posix_* keep positive
    errno. Legacy (UNCHARTED_LEGACY_SYNC=1): raw errno."""
    path = root / "runtime/kernel/sync/ps4_sync.c"
    text = path.read_text(encoding="utf-8")
    if "sce_errno_call(" not in text:
        text = _once(text, "void shim_scePthreadMutexInit(GuestContext *ctx) {",
                     SCE_ERRNO_HELPER + "void shim_scePthreadMutexInit(GuestContext *ctx) {", path)
        for name in SCE_WRAPPED:
            text = _once(text, f"  {name}(ctx);\n}}\n", f"  sce_errno_call(ctx, {name});\n}}\n", path)
        text = _once(text, "void shim_scePthreadMutexTimedlock(GuestContext *ctx) {",
                     "static void sce_mutex_timedlock_raw(GuestContext *ctx) {", path)
        text = _once(text, "void shim_scePthreadMutexUnlock(GuestContext *ctx) {",
                     "void shim_scePthreadMutexTimedlock(GuestContext *ctx) {\n"
                     "  sce_errno_call(ctx, sce_mutex_timedlock_raw);\n}\n\n"
                     "void shim_scePthreadMutexUnlock(GuestContext *ctx) {", path)
    path.write_text(text, encoding="utf-8")


CXA_ACQUIRE = r'''void shim_cxa_guard_acquire(GuestContext *ctx) {
  uint64_t guard_addr = ctx->rdi;
  if (!guard_addr) {
    ctx->rax = 0;
    SHIM_RETURN();
  }
  uint8_t *guard = (uint8_t *)(ctx->mem_base + guard_addr);
  // Fast path: byte 0 is the completion flag. shim_cxa_guard_release publishes it with release
  // ordering after the object is built, so this read needs acquire ordering to see the object.
  const uint8_t done = uncharted_legacy_sync() ? *guard : __atomic_load_n(guard, __ATOMIC_ACQUIRE);
  if (done & 1) {
    ctx->rax = 0;
    SHIM_RETURN();
  }

  pthread_mutex_lock(&g_cxa_guard_mutex);
  while (1) {
    if (__atomic_load_n(guard, __ATOMIC_ACQUIRE) & 1) {
      pthread_mutex_unlock(&g_cxa_guard_mutex);
      ctx->rax = 0;
      SHIM_RETURN();
    }
    // If byte 1 is set, initialization is in progress
    if (guard[1] != 0) {
      // We store thread_id in bytes 4..7
      uint32_t holder = *(uint32_t *)(guard + 4);
      uint32_t my_tid = (uint32_t)(ctx->thread_id ? ctx->thread_id : 1);
      if (holder == my_tid) {
        // The same thread re-entered its own initialiser. The Itanium ABI leaves that undefined;
        // the shim has always returned 0 here. Keep that, but say so (bounded).
        static unsigned recursive_logs;
        if (recursive_logs++ < 16) {
          fprintf(stderr, "[cxa-guard] recursive static initialisation on thread %u, guard 0x%llx\n",
                  my_tid, (unsigned long long)guard_addr);
        }
        pthread_mutex_unlock(&g_cxa_guard_mutex);
        ctx->rax = 0;
        SHIM_RETURN();
      }
      // Held by another thread: wait for release/abort
      pthread_cond_wait(&g_cxa_guard_cond, &g_cxa_guard_mutex);
      continue;
    }

    // Mark as in-progress
    guard[1] = 1;
    uint32_t my_tid = (uint32_t)(ctx->thread_id ? ctx->thread_id : 1);
    *(uint32_t *)(guard + 4) = my_tid;
    pthread_mutex_unlock(&g_cxa_guard_mutex);
    ctx->rax = 1; // Proceed with initialization
    SHIM_RETURN();
  }
}

'''

LAZY_MUTEX_OLD = ("    uint64_t new_obj = alloc_guest_sync_mem(ctx, 128);\n    *p_mtx = new_obj;\n"
                  "    uint32_t *m_flags = (uint32_t *)(ctx->mem_base + new_obj + 0x20);\n"
                  "    uint32_t f_type = (obj == 1) ? 4 : (guest_type ? (uint32_t)guest_type : 1);\n"
                  "    *m_flags = f_type;\n    return new_obj;")
LAZY_MUTEX_NEW = ("    uint64_t new_obj = alloc_guest_sync_mem(ctx, 128);\n"
                  "    uint32_t *m_flags = (uint32_t *)(ctx->mem_base + new_obj + 0x20);\n"
                  "    uint32_t f_type = (obj == 1) ? 4 : (guest_type ? (uint32_t)guest_type : 1);\n"
                  "    if (uncharted_legacy_sync()) {\n      *p_mtx = new_obj;\n      *m_flags = f_type;\n      return new_obj;\n    }\n"
                  "    /* Flags are complete before the object is published. Publication is a CAS on the\n"
                  "     * guest word: a first user that loses adopts the winner's object. */\n"
                  "    *m_flags = f_type;\n"
                  "    uint64_t expected = obj;\n"
                  "    if (__atomic_compare_exchange_n(p_mtx, &expected, new_obj, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))\n"
                  "      return new_obj;\n"
                  "    return (expected == 0 || expected == 1 || expected == 2) ? 0 : expected;")
LAZY_COND_OLD = ("    uint64_t new_obj = alloc_guest_sync_mem(ctx, 128);\n    *p_cond = new_obj;\n    return new_obj;")
LAZY_COND_NEW = ("    uint64_t new_obj = alloc_guest_sync_mem(ctx, 128);\n"
                 "    if (uncharted_legacy_sync()) {\n      *p_cond = new_obj;\n      return new_obj;\n    }\n"
                 "    /* Publish with a CAS, as for mutexes: a loser adopts the winner's object. */\n"
                 "    uint64_t expected = 0;\n"
                 "    if (__atomic_compare_exchange_n(p_cond, &expected, new_obj, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))\n"
                 "      return new_obj;\n"
                 "    return expected == 1 ? 0 : expected;")


def patch_sync_lazy_init_cas(root: Path) -> None:
    """Item 21 (lazy init). A first user publishes the new mutex/cond with a compare-and-swap, after
    the flags are written. Legacy: plain store."""
    path = root / "runtime/kernel/sync/ps4_sync.c"
    text = path.read_text(encoding="utf-8")
    text = _once(text, "static pthread_mutex_t g_sync_pool_lock = PTHREAD_MUTEX_INITIALIZER;",
                 SYNC_LEGACY_HELPER + "static pthread_mutex_t g_sync_pool_lock = PTHREAD_MUTEX_INITIALIZER;", path)
    text = _once(text, LAZY_MUTEX_OLD, LAZY_MUTEX_NEW, path)
    text = _once(text, LAZY_COND_OLD, LAZY_COND_NEW, path)
    path.write_text(text, encoding="utf-8")


def patch_cxa_guard_ordering(root: Path) -> None:
    """Item 22 (C++ guards). Acquire load on the fast path, release publication, and a log line on a
    recursive entry. Legacy: plain byte reads and writes."""
    path = root / "runtime/kernel/sync/ps4_sync.c"
    text = path.read_text(encoding="utf-8")
    if "recursive_logs" not in text:
        text = _region(text, "void shim_cxa_guard_acquire(GuestContext *ctx) {",
                       "void shim_cxa_guard_release(GuestContext *ctx) {", CXA_ACQUIRE, path)
    text = _once(text, "    *guard = 1; // Mark completed\n",
                 "    if (uncharted_legacy_sync()) *guard = 1;\n"
                 "    else __atomic_store_n(guard, 1, __ATOMIC_RELEASE); // Mark completed\n", path)
    path.write_text(text, encoding="utf-8")


THREAD_SETCANCELTYPE = r'''static int uncharted_legacy_sync(void) {
  static int mode = -1;
  if (mode < 0) {
    const char *v = getenv("UNCHARTED_LEGACY_SYNC");
    mode = v && v[0] && v[0] != '0';
  }
  return mode;
}

void shim_pthread_setcanceltype(GuestContext *ctx) {
  int type = (int)ctx->rdi;   /* 0 deferred, 1 asynchronous (HYPOTHESIS: FreeBSD values) */
  uint64_t old_addr = ctx->rsi;
  if (uncharted_legacy_sync()) {
    if (old_addr) {
      *(int *)(ctx->mem_base + old_addr) = 0;
    }
    ctx->rax = 0;
    SHIM_RETURN();
  }
  if (type != 0 && type != 1) {
    ctx->rax = EINVAL;
    SHIM_RETURN();
  }
  RecompThread *t = g_current_thread;
  int old = t ? t->cancel_type : 0;
  if (old_addr && ctx->mem_base) {
    *(int *)(ctx->mem_base + old_addr) = old;
  }
  if (t) {
    t->cancel_type = type;
  }
  ctx->rax = 0;
  SHIM_RETURN();
}

'''

THREAD_CANCEL = r'''void shim_pthread_cancel(GuestContext *ctx) {
  uint64_t thread_handle = ctx->rdi;
  RecompThread *t = find_thread(thread_handle);
  if (!t || !t->host_thread) {
    /* No such thread: POSIX ESRCH. Legacy returned success. */
    ctx->rax = uncharted_legacy_sync() ? 0 : ESRCH;
    SHIM_RETURN();
  }
  pthread_cancel(t->host_thread);
  ctx->rax = 0;
  SHIM_RETURN();
}

'''


def patch_thread_cancel_semantics(root: Path) -> None:
    """Item 22 (threads). pthread_setcanceltype stores the requested type; pthread_cancel returns
    ESRCH for an unknown thread. Legacy: old results."""
    thread = root / "runtime/kernel/threading/ps4_threading.c"
    header = root / "runtime/kernel/threading/ps4_threading.h"
    h = header.read_text(encoding="utf-8")
    h = _once(h, "  int cancel_state;", "  int cancel_state;\n  int cancel_type;", header)
    header.write_text(h, encoding="utf-8")
    text = thread.read_text(encoding="utf-8")
    if "uncharted_legacy_sync" not in text:
        text = _region(text, "void shim_pthread_setcanceltype(GuestContext *ctx) {",
                       "void shim_pthread_setcancelstate(GuestContext *ctx) {", THREAD_SETCANCELTYPE, thread)
        text = _region(text, "void shim_pthread_cancel(GuestContext *ctx) {",
                       "void shim_scePthreadSetcancelstate(GuestContext *ctx) {", THREAD_CANCEL, thread)
    thread.write_text(text, encoding="utf-8")


VO_HANDLE_FIELD_OLD = "    int vblankQueueCount;\n} VideoOutHandle;"
VO_HANDLE_FIELD_NEW = "    int vblankQueueCount;\n    int waiters; /* sceVideoOutWaitVblank callers inside the cond wait */\n} VideoOutHandle;"

VO_CLOSE = r'''#include <unistd.h>
static int uncharted_legacy_sync(void) {
    static int mode = -1;
    if (mode < 0) {
        const char *v = getenv("UNCHARTED_LEGACY_SYNC");
        mode = v && v[0] && v[0] != '0';
    }
    return mode;
}

int32_t sceVideoOutClose(int32_t handle) {
    if (gow3gpu_videoout_active()) {
        Gow3GpuVideoOutCloseFn candidate_close =
            (Gow3GpuVideoOutCloseFn)gow3gpu_videoout_symbol("uquVH4-Du78");
        if (candidate_close) (void)candidate_close(handle);
    }
    pthread_mutex_lock(&g_video_table_mutex);
    VideoOutHandle *vh = find_video_handle_locked(handle);
    if (!vh) {
        pthread_mutex_unlock(&g_video_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&vh->mutex);
    vh->in_use = 0;
    pthread_cond_broadcast(&vh->vblankCond);
    if (!uncharted_legacy_sync()) {
        /* Waiters in sceVideoOutWaitVblank re-acquire the mutex when they wake: keep the objects
         * until none is inside. The waiter count only changes under the mutex. */
        while (vh->waiters > 0) {
            pthread_mutex_unlock(&vh->mutex);
            usleep(200);
            pthread_mutex_lock(&vh->mutex);
            pthread_cond_broadcast(&vh->vblankCond);
        }
    }
    pthread_mutex_unlock(&vh->mutex);
    pthread_mutex_destroy(&vh->mutex);
    pthread_cond_destroy(&vh->vblankCond);

    pthread_mutex_unlock(&g_video_table_mutex);
    return 0;
}

'''

VO_WAIT = r'''int32_t sceVideoOutWaitVblank(int32_t handle) {
    pthread_mutex_lock(&g_video_table_mutex);
    VideoOutHandle *vh = find_video_handle_locked(handle);
    if (!vh) {
        pthread_mutex_unlock(&g_video_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&vh->mutex);
    pthread_mutex_unlock(&g_video_table_mutex);

    uint64_t cur_count = vh->vblankStatus.count;
    vh->waiters++;
    while (vh->in_use && vh->vblankStatus.count == cur_count) {
        pthread_cond_wait(&vh->vblankCond, &vh->mutex);
    }
    vh->waiters--;
    pthread_mutex_unlock(&vh->mutex);
    return 0;
}

'''


def patch_videoout_close_drain(root: Path) -> None:
    """Item 29 (VideoOut close). Close marks the handle closed, wakes the vblank waiters and frees the
    mutex and cond only when no waiter is inside. The vblank clock is not changed here. Legacy:
    destroy right after the broadcast."""
    path = root / "runtime/modules/libSceVideoOut/ps4_videoout.c"
    text = path.read_text(encoding="utf-8")
    text = _once(text, VO_HANDLE_FIELD_OLD, VO_HANDLE_FIELD_NEW, path)
    text = _once(text, "    vh->vblankQueueCount = 0;\n", "    vh->vblankQueueCount = 0;\n    vh->waiters = 0;\n", path)
    if "uncharted_legacy_sync" not in text:
        text = _region(text, "int32_t sceVideoOutClose(int32_t handle) {", "void ps4_videoout_destroy(void) {",
                       VO_CLOSE, path)
        text = _region(text, "int32_t sceVideoOutWaitVblank(int32_t handle) {",
                       "int32_t sceVideoOutGetVblankStatus(", VO_WAIT, path)
    path.write_text(text, encoding="utf-8")


DING_DONG_NEW = r'''void ps4_gow3gpu_ding_dong(uint32_t vqid, uint32_t next_offs_dw) {
  if (!ps4_gow3gpu_compute_backend_active() || !vqid || vqid > GOW3GPU_MAX_COMPUTE_QUEUES)
    return;
  /* Item 6: one doorbell at a time per queue, from the cursor update through the backend call. The
   * backend therefore sees a queue's doorbells in the order the cursor advanced; the old code called
   * it after dropping g_compute_mutex, so two doorbells could arrive reversed. Lock order: the
   * per-queue lock, then g_compute_mutex. */
  pthread_mutex_lock(&g_compute_deliver[vqid]);
  pthread_mutex_lock(&g_compute_mutex);
  ComputeQueue *queue = &g_compute_queues[vqid];
  if (!queue->mapped || next_offs_dw >= queue->ring_size_dw ||
      next_offs_dw == queue->next_offs_dw) {
    pthread_mutex_unlock(&g_compute_mutex);
    pthread_mutex_unlock(&g_compute_deliver[vqid]);
    return;
  }
  /* Copy [previous end, new end) of the guest ring, in two parts when it wraps. */
  const uint32_t begin = queue->next_offs_dw;
  const uint32_t first_end =
      (next_offs_dw > begin) ? next_offs_dw : queue->ring_size_dw;
  int ok = read_guest(&g_backend_memory_api,
                      queue->ring_guest + (uint64_t)begin * sizeof(uint32_t),
                      queue->shadow + begin,
                      (uint64_t)(first_end - begin) * sizeof(uint32_t));
  if (ok && next_offs_dw < begin && next_offs_dw != 0)
    ok = read_guest(&g_backend_memory_api, queue->ring_guest, queue->shadow,
                    (uint64_t)next_offs_dw * sizeof(uint32_t));
  if (!ok) {
    pthread_mutex_unlock(&g_compute_mutex);
    pthread_mutex_unlock(&g_compute_deliver[vqid]);
    fprintf(stderr, "[gow3gpu-route] compute queue %u: ring read failed (%u -> %u)\n", vqid,
            begin, next_offs_dw);
    return;
  }
  queue->next_offs_dw = next_offs_dw;
  static unsigned traced;
  if (compute_trace() && traced < 64) {
    ++traced;
    fprintf(stderr, "[gow3gpu-route] DingDong vqueue %u: %u -> %u (first words %08x %08x)\n",
            vqid, begin, next_offs_dw, queue->shadow[begin],
            queue->shadow[(begin + 1) % queue->ring_size_dw]);
  }
  pthread_mutex_unlock(&g_compute_mutex);
  /* Still under the per-queue lock, so this queue's next doorbell waits for the library to return:
   * the library may wait here for the GPU to finish the previous frame. */
  g_compute_ding_dong(vqid, next_offs_dw);
  pthread_mutex_unlock(&g_compute_deliver[vqid]);
}
'''

UNMAP_NEW = r'''int32_t ps4_gow3gpu_unmap_compute_queue(uint32_t vqid) {
  if (!ps4_gow3gpu_compute_backend_active() || !vqid || vqid > GOW3GPU_MAX_COMPUTE_QUEUES)
    return (int32_t)GOW3GPU_GNM_ERROR;
  /* Same per-queue lock as the doorbell: an unmap never runs under a doorbell in flight. */
  pthread_mutex_lock(&g_compute_deliver[vqid]);
  pthread_mutex_lock(&g_compute_mutex);
  ComputeQueue *queue = &g_compute_queues[vqid];
  int32_t result = (int32_t)GOW3GPU_GNM_ERROR;
  if (queue->mapped) {
    /* Everything handed over is read before the storage goes away. */
    if (g_backend_wait_idle) (void)g_backend_wait_idle();
    compute_mirror_read_pointers_locked();
    result = g_compute_unmap(vqid);
    /* Free only on ORBIS_OK: the GPU library drops the queue then. On refusal it may still
     * reference the shadow ring and read pointer, so the queue stays as it is. */
    if (result == 0) {
      free(queue->shadow);
      free(queue->read_value);
      memset(queue, 0, sizeof(*queue));
    } else {
      fprintf(stderr, "[gow3gpu-route] compute queue %u unmap refused: 0x%x\n", vqid,
              (unsigned)result);
    }
  }
  pthread_mutex_unlock(&g_compute_mutex);
  pthread_mutex_unlock(&g_compute_deliver[vqid]);
  return result;
}

'''


def patch_compute_doorbell_order(root: Path) -> None:
    """Item 6 (runtime side of the compute ring). Doorbells for one queue are delivered in cursor
    order under a per-queue lock. The read-pointer publication in the GPU library is not changed
    here (outside this runtime)."""
    path = root / "runtime/core/gow3gpu_gnm_adapter.c"
    text = path.read_text(encoding="utf-8")
    text = _once(text, "static int compute_trace(void) {\n",
                 "static pthread_mutex_t g_compute_deliver[GOW3GPU_MAX_COMPUTE_QUEUES + 1];\n\n"
                 "static int compute_trace(void) {\n", path)
    text = _once(text, "  g_compute_ding_dong = ding_dong;\n",
                 "  g_compute_ding_dong = ding_dong;\n"
                 "  for (uint32_t i = 0; i <= GOW3GPU_MAX_COMPUTE_QUEUES; ++i)\n"
                 "    pthread_mutex_init(&g_compute_deliver[i], NULL);\n", path)
    if "Item 6: one doorbell at a time" not in text:
        text = _region(text, "int32_t ps4_gow3gpu_unmap_compute_queue(uint32_t vqid) {",
                       "void ps4_gow3gpu_ding_dong(uint32_t vqid, uint32_t next_offs_dw) {",
                       UNMAP_NEW, path)
        text = _region(text, "void ps4_gow3gpu_ding_dong(uint32_t vqid, uint32_t next_offs_dw) {",
                       None, DING_DONG_NEW, path)
    path.write_text(text, encoding="utf-8")


# Item 28 (GNM waits). The PC port waits on the VideoOut buffer label (gnmdriver.cpp
# sceGnmInsertWaitFlipDone) and polls the caller's address (sceGnmComputeWaitOnAddress). The ARM64
# bodies emitted an always-true wait. Labels live in guest memory (the GPU library polls them):
# 1 while a display buffer is on screen, 0 otherwise. UNCHARTED_GNM_REAL_WAITS=1 enables the real waits (default: old
# bodies.
VO_LABEL_BLOCK = r'''/* Item 28: display buffer labels (PC sceVideoOutGetBufferLabelAddress). One 8-byte label per
 * display buffer in guest memory: 1 while the buffer is on screen, 0 otherwise. Registration sets
 * its labels to 0; a flip sets its buffer to 1 and resets the previous one. The GNM wait polls them. */
static pthread_mutex_t g_vo_label_mutex = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_vo_label_guest;
static uint64_t *g_vo_label_host;
static int32_t g_vo_label_shown = -1;

uint64_t ps4_videoout_label_guest_addr(GuestContext *ctx, int32_t handle, uint32_t index) {
    (void)handle;
    if (!ctx || index >= MAX_FRAME_BUFFERS) return 0;
    pthread_mutex_lock(&g_vo_label_mutex);
    if (!g_vo_label_guest) {
        GuestContext *proc = ctx->process_ctx ? ctx->process_ctx : ctx;
        uint64_t addr = recomp_vm_alloc_named_aligned(proc, 0x1000, 0x1000, PROT_READ | PROT_WRITE, 0,
                                                      "videoout_labels");
        if (addr && proc->mem_base) {
            g_vo_label_guest = addr;
            g_vo_label_host = (uint64_t *)(proc->mem_base + addr);
        }
    }
    uint64_t result = g_vo_label_guest ? g_vo_label_guest + (uint64_t)index * 8u : 0;
    pthread_mutex_unlock(&g_vo_label_mutex);
    return result;
}

static void vo_label_store_locked(uint32_t index, uint64_t value) {
    if (g_vo_label_host && index < MAX_FRAME_BUFFERS)
        __atomic_store_n(&g_vo_label_host[index], value, __ATOMIC_RELEASE);
}

void ps4_videoout_labels_on_register(int32_t startIndex, int32_t count) {
    pthread_mutex_lock(&g_vo_label_mutex);
    for (int32_t i = 0; i < count; ++i) {
        if (startIndex + i == g_vo_label_shown) g_vo_label_shown = -1;
        vo_label_store_locked((uint32_t)(startIndex + i), 0);
    }
    pthread_mutex_unlock(&g_vo_label_mutex);
}

void ps4_videoout_labels_on_flip(GuestContext *ctx, int32_t index) {
    if (index < 0 || index >= MAX_FRAME_BUFFERS) return;
    (void)ps4_videoout_label_guest_addr(ctx, 0, 0); /* ensures the label block exists */
    pthread_mutex_lock(&g_vo_label_mutex);
    if (g_vo_label_shown >= 0 && g_vo_label_shown != index)
        vo_label_store_locked((uint32_t)g_vo_label_shown, 0);
    vo_label_store_locked((uint32_t)index, 1);
    g_vo_label_shown = index;
    pthread_mutex_unlock(&g_vo_label_mutex);
}

'''
VO_LABEL_BLOCK_ANCHOR = "int32_t sceVideoOutOpen(int32_t userId, int32_t busType, int32_t index, const void *param) {\n"
VO_INCLUDE_OLD = "#include <errno.h>\n"
VO_INCLUDE_NEW = "#include <errno.h>\n#include <sys/mman.h>\n#include \"../../core/recomp_runtime.h\"\n"
VO_REGISTER_OLD = '''    if (bufferArray && bufferCount > 0) {
        for (int i = 0; i < bufferCount && (startIndex + i) < MAX_FRAME_BUFFERS; i++) {
'''
VO_REGISTER_NEW = "    ps4_videoout_labels_on_register(startIndex, bufferCount);\n" + VO_REGISTER_OLD
VO_CANDIDATE_OLD = '''        ps4_stall_watchdog_note_present();
        return 0;
    }

    PendingFlip *pf = (PendingFlip *)malloc(sizeof(PendingFlip));'''
VO_CANDIDATE_NEW = '''        ps4_videoout_labels_on_flip(ctx, bufferIndex);
''' + VO_CANDIDATE_OLD
VO_QUEUED_OLD = '''    if (!queued) {
        const PendingFlip now = {handle, bufferIndex, flipArg};'''
VO_QUEUED_NEW = "    ps4_videoout_labels_on_flip(ctx, bufferIndex);\n" + VO_QUEUED_OLD

GNM_WAIT_BLOCK = r'''/* Item 28: optional PC-style GNM waits on real addresses. */
uint64_t ps4_videoout_label_guest_addr(GuestContext *ctx, int32_t handle, uint32_t index);
int32_t sceGnmComputeWaitOnAddress(uint32_t *cmdbuf, uint32_t size, uint64_t addr, uint32_t mask,
                                   uint32_t cmp_func, uint32_t ref);
/* Real waits are opt-in (UNCHARTED_GNM_REAL_WAITS=1). UNCHARTED_LEGACY_GNM_WAITS is accepted as a no-op. */
static int uncharted_real_gnm_waits(void) {
    static int value = -1;
    if (value < 0) {
        const char *env = getenv("UNCHARTED_GNM_REAL_WAITS");
        value = (env && env[0] == '1') ? 1 : 0;
    }
    return value;
}

int32_t uncharted_gnm_insert_wait_flip_done(GuestContext *ctx, uint32_t *cmdbuf, uint32_t size,
                                            int32_t vo_handle, uint32_t buf_idx) {
    if (!uncharted_real_gnm_waits()) return sceGnmInsertWaitFlipDone(cmdbuf, size, vo_handle, buf_idx);
    if (!cmdbuf || size < 7) return -1;
    uint64_t label = ps4_videoout_label_guest_addr(ctx, vo_handle, buf_idx);
    if (!label) {
        fprintf(stderr, "[uncharted-arm] sceGnmInsertWaitFlipDone: no label for handle %d buffer %u\n",
                vo_handle, (unsigned)buf_idx);
        return -1;
    }
    cmdbuf[0] = PM4_TYPE3_HEADER(PM4_IT_WAIT_REG_MEM, 5, 0, 0);
    cmdbuf[1] = 0x13u;                      /* memory space | function EQUAL: wait until label == 0 */
    cmdbuf[2] = (uint32_t)(label & ~0x3ull);
    cmdbuf[3] = (uint32_t)(label >> 32);
    cmdbuf[4] = 0u;                         /* reference */
    cmdbuf[5] = 0xffffffffu;                /* mask */
    cmdbuf[6] = 10u;                        /* poll interval */
    return ORBIS_GNM_OK;
}

int32_t uncharted_gnm_compute_wait_on_address(uint32_t *cmdbuf, uint32_t size, uint64_t addr,
                                              uint32_t mask, uint32_t cmp_func, uint32_t ref) {
    if (!uncharted_real_gnm_waits())
        return sceGnmComputeWaitOnAddress(cmdbuf, size, addr, mask, cmp_func, ref);
    if (!cmdbuf || size < 0xeu) return -1;
    /* Same layout as PC: NOP (4 dwords), WAIT_REG_MEM (7 dwords), trailing NOP (3 dwords). */
    cmdbuf[0] = PM4_TYPE3_HEADER(PM4_IT_NOP, 3, 1, 0);
    cmdbuf[1] = 0u;
    cmdbuf[2] = 0u;
    cmdbuf[3] = 0u;
    const uint32_t is_mem = addr > 0xffffu;
    const uint32_t addr_mask = is_mem ? 0xfffffffcu : 0xffffu;
    cmdbuf[4] = PM4_TYPE3_HEADER(PM4_IT_WAIT_REG_MEM, 5, 1, 0);
    cmdbuf[5] = (is_mem << 4u) | (cmp_func & 7u);
    cmdbuf[6] = (uint32_t)(addr & addr_mask);
    cmdbuf[7] = (uint32_t)(addr >> 32u);
    cmdbuf[8] = ref;
    cmdbuf[9] = mask;
    cmdbuf[10] = 10u;
    cmdbuf[11] = PM4_TYPE3_HEADER(PM4_IT_NOP, 2, 1, 0);
    cmdbuf[12] = 0u;
    cmdbuf[13] = 0u;
    return ORBIS_GNM_OK;
}

'''
GNM_LEGACY_WAIT_HELPER = r'''static int uncharted_legacy_gnm_waits(void) {
    static int value = -1;
    if (value < 0) {
        const char *env = getenv("UNCHARTED_LEGACY_GNM_WAITS");
        value = (env && env[0] == '1') ? 1 : 0;
    }
    return value;
}
'''

GNM_WAIT_ANCHOR = "// Resource registration & ownership\n"
GNM_FLIP_SHIM_OLD = "    ctx->rax = (uint64_t)(int64_t)sceGnmInsertWaitFlipDone(cmdbuf, (uint32_t)ctx->rsi, (int32_t)ctx->rdx, (uint32_t)ctx->rcx);\n"
GNM_FLIP_SHIM_NEW = "    ctx->rax = (uint64_t)(int64_t)uncharted_gnm_insert_wait_flip_done(ctx, cmdbuf, (uint32_t)ctx->rsi, (int32_t)ctx->rdx, (uint32_t)ctx->rcx);\n"
GNM_CWOA_SHIM_OLD = '''    uint32_t cmp_func = (uint32_t)ctx->r9;
    uint32_t ref = 0;
    if (ctx->rsp && ctx->mem_base) {
        ref = *(uint32_t *)recomp_guest_to_host(ctx, ctx->rsp + 8);
    }
    ctx->rax = (uint64_t)(int64_t)sceGnmComputeWaitOnAddress(cmdbuf, (uint32_t)ctx->rsi, ctx->rdx, (uint32_t)ctx->rcx, cmp_func, ref);
'''
GNM_CWOA_SHIM_NEW = '''    /* SysV: the 5th and 6th arguments are r8 and r9 (cmp_func, ref). */
    uint32_t cmp_func = (uint32_t)ctx->r8;
    uint32_t ref = (uint32_t)ctx->r9;
    ctx->rax = (uint64_t)(int64_t)uncharted_gnm_compute_wait_on_address(cmdbuf, (uint32_t)ctx->rsi, ctx->rdx, (uint32_t)ctx->rcx, cmp_func, ref);
'''


def _replace_once(source: str, old: str, new: str, path: Path, what: str) -> str:
    if source.count(old) != 1:
        raise SystemExit(f"could not find {what} anchor in {path}")
    return source.replace(old, new, 1)


def patch_gnm_wait_semantics(root: Path) -> None:
    """Item 28: VideoOut display labels, PC-style sceGnmInsertWaitFlipDone and sceGnmComputeWaitOnAddress
    (with the r8/r9 argument fix). Idempotent per file."""
    vo = root / "runtime/modules/libSceVideoOut/ps4_videoout.c"
    gnm = root / "runtime/modules/libSceGnmDriver/ps4_gnmdriver.c"
    vo_source = vo.read_text(encoding="utf-8")
    if "ps4_videoout_labels_on_flip" not in vo_source:
        vo_source = _replace_once(vo_source, VO_INCLUDE_OLD, VO_INCLUDE_NEW, vo, "errno include")
        vo_source = _replace_once(vo_source, VO_LABEL_BLOCK_ANCHOR, VO_LABEL_BLOCK + VO_LABEL_BLOCK_ANCHOR, vo, "OpenVideoOut")
        vo_source = _replace_once(vo_source, VO_REGISTER_OLD, VO_REGISTER_NEW, vo, "RegisterBuffers")
        vo_source = _replace_once(vo_source, VO_CANDIDATE_OLD, VO_CANDIDATE_NEW, vo, "candidate flip")
        vo_source = _replace_once(vo_source, VO_QUEUED_OLD, VO_QUEUED_NEW, vo, "queued flip")
        vo.write_text(vo_source, encoding="utf-8")
    gnm_source = gnm.read_text(encoding="utf-8")
    if "uncharted_gnm_insert_wait_flip_done" not in gnm_source:
        gnm_source = _replace_once(gnm_source, GNM_WAIT_ANCHOR, GNM_WAIT_BLOCK + GNM_WAIT_ANCHOR, gnm, "resource section")
        gnm_source = _replace_once(gnm_source, GNM_FLIP_SHIM_OLD, GNM_FLIP_SHIM_NEW, gnm, "InsertWaitFlipDone shim")
        gnm_source = _replace_once(gnm_source, GNM_CWOA_SHIM_OLD, GNM_CWOA_SHIM_NEW, gnm, "ComputeWaitOnAddress shim")
        gnm.write_text(gnm_source, encoding="utf-8")
    elif "uncharted_legacy_gnm_waits" in gnm_source:
        start = GNM_WAIT_BLOCK.index("/* Real waits are opt-in")
        end = GNM_WAIT_BLOCK.index("\nint32_t uncharted_gnm_insert_wait_flip_done", start)
        gnm_source = _replace_once(
            gnm_source, GNM_LEGACY_WAIT_HELPER, GNM_WAIT_BLOCK[start:end], gnm, "legacy wait helper")
        legacy_guard = "if (uncharted_legacy_gnm_waits())"
        if gnm_source.count(legacy_guard) != 2:
            raise SystemExit(f"expected two legacy wait guards in {gnm}")
        gnm_source = gnm_source.replace(legacy_guard, "if (!uncharted_real_gnm_waits())")
        gnm.write_text(gnm_source, encoding="utf-8")


# Items 30, 31, 16, 32: AIO waits and result publication, VFS slot reuse and SaveData mount rollback,
# direct-memory map/release validation, AudioOut batch room check, AJM batch lifetime and error output.
AIO_SPAN_START = "void shim_sceKernelAioWaitRequest(GuestContext *ctx) {\n"
AIO_SPAN_END = "// Helper to execute read request\n"
AIO_WAIT_NEW = r'''static uint64_t aio_now_us(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)ts.tv_nsec / 1000ULL;
}

/* Item 30: a read whose result block cannot be written publishes ABORTED, not COMPLETED. */
static _Thread_local int g_aio_result_write_failed;
static void aio_write_result(GuestContext *ctx, uint64_t guest_result, const void *src, size_t len) {
    if (!recomp_guest_memory_write(ctx, guest_result, src, len)) g_aio_result_write_failed = 1;
}
static int32_t aio_publish_state(void) {
    int failed = g_aio_result_write_failed;
    g_aio_result_write_failed = 0;
    return failed ? ORBIS_KERNEL_AIO_STATE_ABORTED : ORBIS_KERNEL_AIO_STATE_COMPLETED;
}

/* Item 30: waits use a monotonic deadline (not a nominal sleep count). */
void shim_sceKernelAioWaitRequest(GuestContext *ctx) {
    aio_ensure_init();
    OrbisKernelAioSubmitId id = (OrbisKernelAioSubmitId)ctx->rdi;
    uint64_t state_guest_addr = ctx->rsi;
    uint64_t usec_guest_addr = ctx->rdx;

    if (!state_guest_addr) {
        ctx->rax = (uint64_t)ORBIS_KERNEL_ERROR_EFAULT;
        SHIM_RETURN();
    }

    uint32_t max_usec = 0;
    if (usec_guest_addr) {
        max_usec = *(const uint32_t *)(ctx->mem_base + usec_guest_addr);
    }

    const uint64_t start = aio_now_us();
    int32_t timed_out = 0;
    int32_t cur_state;
    for (;;) {
        pthread_mutex_lock(&g_aio_mutex);
        cur_state = (id >= 0 && id < ORBIS_KERNEL_AIO_MAX_QUEUES) ? g_id_state[id] : ORBIS_KERNEL_AIO_STATE_COMPLETED;
        pthread_mutex_unlock(&g_aio_mutex);
        if (cur_state != ORBIS_KERNEL_AIO_STATE_PROCESSING && cur_state != ORBIS_KERNEL_AIO_STATE_SUBMITTED) {
            break;
        }
        if (max_usec > 0 && aio_now_us() - start >= max_usec) {
            timed_out = 1;
            break;
        }
        usleep(10);
    }

    int32_t *state_ptr = (int32_t *)(ctx->mem_base + state_guest_addr);
    *state_ptr = cur_state;
    ctx->rax = timed_out ? (uint64_t)ORBIS_KERNEL_ERROR_ETIMEDOUT : 0;
    SHIM_RETURN();
}

// sceKernelAioWaitRequests(OrbisKernelAioSubmitId id[], s32 num, s32 state[], u32 mode, u32 *usec) -> s32
// Item 30: every request is checked on each pass (no blocking on an earlier pending id while a later
// one has completed). Mode 0x02 returns at the first completion; other modes wait for all of them.
// States are published on return, including on timeout.
void shim_sceKernelAioWaitRequests(GuestContext *ctx) {
    aio_ensure_init();
    uint64_t id_arr_addr = ctx->rdi;
    int32_t num = (int32_t)ctx->rsi;
    uint64_t state_arr_addr = ctx->rdx;
    uint32_t mode = (uint32_t)ctx->rcx;
    uint64_t usec_guest_addr = ctx->r8;

    if (!id_arr_addr || !state_arr_addr) {
        ctx->rax = (uint64_t)ORBIS_KERNEL_ERROR_EFAULT;
        SHIM_RETURN();
    }
    if (num <= 0 || num > ORBIS_KERNEL_AIO_MAX_QUEUES) {
        ctx->rax = (uint64_t)ORBIS_KERNEL_ERROR_EINVAL;
        SHIM_RETURN();
    }

    uint32_t max_usec = 0;
    if (usec_guest_addr) {
        max_usec = *(const uint32_t *)(ctx->mem_base + usec_guest_addr);
    }

    const OrbisKernelAioSubmitId *ids = (const OrbisKernelAioSubmitId *)(ctx->mem_base + id_arr_addr);
    int32_t *states = (int32_t *)(ctx->mem_base + state_arr_addr);
    int32_t *cur = (int32_t *)calloc((size_t)num, sizeof(int32_t));
    if (!cur) {
        ctx->rax = (uint64_t)0x8002000cULL; /* ORBIS_KERNEL_ERROR_ENOMEM */
        SHIM_RETURN();
    }

    const uint64_t start = aio_now_us();
    int32_t timed_out = 0;
    for (;;) {
        int any_completed = 0;
        int all_done = 1;
        pthread_mutex_lock(&g_aio_mutex);
        for (int32_t i = 0; i < num; i++) {
            OrbisKernelAioSubmitId id = ids[i];
            int32_t st = (id >= 0 && id < ORBIS_KERNEL_AIO_MAX_QUEUES) ? g_id_state[id] : ORBIS_KERNEL_AIO_STATE_COMPLETED;
            cur[i] = st;
            if (st == ORBIS_KERNEL_AIO_STATE_COMPLETED) any_completed = 1;
            if (st == ORBIS_KERNEL_AIO_STATE_PROCESSING || st == ORBIS_KERNEL_AIO_STATE_SUBMITTED) all_done = 0;
        }
        pthread_mutex_unlock(&g_aio_mutex);
        if (mode == 0x02 ? (any_completed || all_done) : all_done) break;
        if (max_usec > 0 && aio_now_us() - start >= max_usec) {
            timed_out = 1;
            break;
        }
        usleep(10);
    }
    for (int32_t i = 0; i < num; i++) states[i] = cur[i];
    free(cur);
    ctx->rax = timed_out ? (uint64_t)ORBIS_KERNEL_ERROR_ETIMEDOUT : 0;
    SHIM_RETURN();
}

'''


def patch_aio_wait_publication(root: Path) -> None:
    """Item 30: AIO waits (any-order, monotonic deadline, states published) and result publication.
    Idempotent (marker: aio_publish_state)."""
    path = root / "runtime/kernel/aio/ps4_aio.c"
    source = path.read_text(encoding="utf-8")
    if "aio_publish_state" in source:
        return
    start = source.find(AIO_SPAN_START)
    end = source.find(AIO_SPAN_END)
    if start < 0 or end < 0 or source.count(AIO_SPAN_START) != 1 or source.count(AIO_SPAN_END) != 1 or end < start:
        raise SystemExit(f"could not find the AIO wait span in {path}")
    source = source[:start] + AIO_WAIT_NEW + source[end:]
    write_old = "(void)recomp_guest_memory_write(ctx, guest_result, &result, sizeof(result));"
    if source.count(write_old) < 1:
        raise SystemExit(f"could not find AIO result write in {path}")
    source = source.replace(write_old, "aio_write_result(ctx, guest_result, &result, sizeof(result));")
    publish_old = "g_id_state[curr_id] = ORBIS_KERNEL_AIO_STATE_COMPLETED;"
    if source.count(publish_old) < 1:
        raise SystemExit(f"could not find AIO completion publish in {path}")
    source = source.replace(publish_old, "g_id_state[curr_id] = aio_publish_state();")
    path.write_text(source, encoding="utf-8")


def patch_vfs_slot_reuse(root: Path) -> None:
    """Item 31: VFS mount slots are reused after unmount. Idempotent (marker: Reuse an inactive slot)."""
    vfs = root / "runtime/kernel/vfs/ps4_vfs.c"
    source = vfs.read_text(encoding="utf-8")
    if "Reuse an inactive slot" not in source:
        old = '''    if (g_mount_count >= MAX_VFS_MOUNTS) {
        pthread_mutex_unlock(&g_vfs_mutex);
        return -ENOMEM;
    }

    VfsMount *m = &g_mounts[g_mount_count++];
'''
        new = '''    /* Reuse an inactive slot (unmounted) before growing the table. */
    int slot = -1;
    for (int i = 0; i < g_mount_count; i++) {
        if (!g_mounts[i].active) { slot = i; break; }
    }
    if (slot < 0) {
        if (g_mount_count >= MAX_VFS_MOUNTS) {
            pthread_mutex_unlock(&g_vfs_mutex);
            return -ENOMEM;
        }
        slot = g_mount_count++;
    }
    VfsMount *m = &g_mounts[slot];
'''
        source = _replace_once(source, old, new, vfs, "VFS mount slot")
        vfs.write_text(source, encoding="utf-8")
    sd = root / "runtime/modules/libSceSaveData/ps4_savedata.c"
    sd_source = sd.read_text(encoding="utf-8")
    if "VFS mount %s failed" not in sd_source:
        old = "    ps4_vfs_mount(slot->mount_point, slot->host_path);\n"
        new = '''    int vfs_rc = ps4_vfs_mount(slot->mount_point, slot->host_path);
    if (vfs_rc != 0) {
        /* Roll back: a mount point the VFS does not serve must not be published. */
        fprintf(stderr, "[ps4-savedata] Mount2: VFS mount %s failed (%d)\\n", slot->mount_point, vfs_rc);
        memset(slot, 0, sizeof(*slot));
        pthread_mutex_unlock(&g_savedata_mutex);
        return SD_ERR_INTERNAL;
    }
'''
        sd_source = _replace_once(sd_source, old, new, sd, "SaveDataMount2 VFS call")
        sd.write_text(sd_source, encoding="utf-8")


def patch_direct_mem_validation(root: Path) -> None:
    """Item 16: map/release validation and rollback in ps4_direct_mem.c. Idempotent (marker: rolled back)."""
    path = root / "runtime/kernel/memory/ps4_direct_mem.c"
    source = path.read_text(encoding="utf-8")
    if "rolled back" in source:
        return
    old_align = r'''    if (alignment == 0) alignment = 4096;
    size_t aligned_len = (length + alignment - 1) & ~(alignment - 1);

    ps4_direct_mem_init();

    dm_lock();
    DirectMemBlock *curr = g_direct_blocks;
    DirectMemBlock *found = NULL;
'''
    new_align = r'''    if (alignment == 0) alignment = 4096;
    /* Item 16: alignment must be a power of two; the VM extent is a whole 16 KiB alias granule. */
    if (alignment & (alignment - 1)) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
    if (alignment < 0x4000) alignment = 0x4000;
    size_t aligned_len = (length + alignment - 1) & ~(alignment - 1);

    ps4_direct_mem_init();

    dm_lock();
    DirectMemBlock *curr = g_direct_blocks;
    DirectMemBlock *found = NULL;
'''
    source = _replace_once(source, old_align, new_align, path, "map alignment")
    old_fixed = r'''    // If no fixed address requested or fixed mapping failed, allocate dynamically with alignment
    if (vaddr == (uint64_t)-1) {
'''
    new_fixed = r'''    // SCE_KERNEL_MAP_FIXED (0x10): a failed fixed mapping is an error, not a relocation.
    if (vaddr == (uint64_t)-1 && *addrInOut != NULL && (flags & 0x10)) {
        fprintf(stderr, "[ps4-mem] ERROR: sceKernelMapDirectMemory fixed mapping at %p failed (len=%zu)\n",
                *addrInOut, aligned_len);
        dm_unlock();
        return 0x8002000c; // ORBIS_KERNEL_ERROR_ENOMEM
    }

    // If no fixed address requested (or a non-fixed hint failed), allocate dynamically with alignment
    if (vaddr == (uint64_t)-1) {
'''
    source = _replace_once(source, old_fixed, new_fixed, path, "map fixed fallback")
    old_alias = r'''    found->mapped_guest_vaddr = vaddr;
    *addrInOut = (void *)vaddr;
    if (dm_alias(ctx, vaddr, (uint64_t)physAddr, (length + 0x3fffULL) & ~0x3fffULL) != 0 && g_phys_base) {
        fprintf(stderr, "[ps4-mem] WARNING: direct mapping 0x%llx (phys 0x%llx) is not physically aliased\n",
                (unsigned long long)vaddr, (unsigned long long)physAddr);
    }
'''
    new_alias = r'''    if (dm_alias(ctx, vaddr, (uint64_t)physAddr, aligned_len) != 0 && g_phys_base) {
        /* Item 16: the same length as the VM extent; a failed alias is rolled back, not reported as success.
         * recomp_vm_free re-enters the direct-memory lock, so it runs after the unlock. */
        dm_unlock();
        recomp_vm_free(ctx, vaddr, aligned_len);
        fprintf(stderr, "[ps4-mem] ERROR: direct mapping 0x%llx (phys 0x%llx) could not alias, rolled back\n",
                (unsigned long long)vaddr, (unsigned long long)physAddr);
        return 0x8002000c; // ORBIS_KERNEL_ERROR_ENOMEM
    }
    found->mapped_guest_vaddr = vaddr;
    *addrInOut = (void *)vaddr;
'''
    source = _replace_once(source, old_alias, new_alias, path, "map alias")
    old_rel = r'''        if (!curr->is_free && curr->phys_offset == physAddr) {
            curr->is_free = 1;
'''
    new_rel = r'''        if (!curr->is_free && curr->phys_offset == physAddr) {
            /* Item 16: a release cannot be longer than the block. Partial release is not split: the
             * whole block is freed, as before. */
            if (length == 0 || length > curr->size) {
                dm_unlock();
                return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
            }
            curr->is_free = 1;
'''
    source = _replace_once(source, old_rel, new_rel, path, "release")
    path.write_text(source, encoding="utf-8")


def patch_audio_ajm_batches(root: Path) -> None:
    """Item 32: AudioOut batch re-checks room after the lock is released; AJM batch waiters pin the batch
    and the batch error output is written. Idempotent (markers: Item 32)."""
    audio = root / "runtime/modules/libSceAudioOut/ps4_audioout.c"
    a_source = audio.read_text(encoding="utf-8")
    if "Item 32: room is re-checked" not in a_source:
        a_source = _replace_once(
            a_source,
            "    if (!port || port->generation != generations[i]) {\n",
            "    /* Item 32: room is re-checked as well: the lock was released while waiting. */\n"
            "    if (!port || port->generation != generations[i] || !audio_port_wait_room(port, handle)) {\n",
            audio, "AudioOut revalidation")
        audio.write_text(a_source, encoding="utf-8")
    ajm = root / "runtime/modules/libSceAjm/ps4_ajm.c"
    j_source = ajm.read_text(encoding="utf-8")
    if "Item 32: the batch is released" not in j_source:
        j_source = _replace_once(j_source, "    struct AjmBatch *next;\n} AjmBatch;",
                                 "    struct AjmBatch *next;\n    int waiters; /* Item 32: concurrent sceAjmBatchWait calls pin the batch */\n} AjmBatch;",
                                 ajm, "AjmBatch struct")
        j_source = _replace_once(j_source,
                                 "    pthread_mutex_unlock(&g_ajm_lock);\n\n    pthread_mutex_lock(&b->mutex);\n    int ret = 0;\n",
                                 "    b->waiters++;\n    pthread_mutex_unlock(&g_ajm_lock);\n\n    pthread_mutex_lock(&b->mutex);\n    int ret = 0;\n",
                                 ajm, "AJM wait entry")
        j_source = _replace_once(j_source, '''    bool was_canceled = b->canceled;
    pthread_mutex_unlock(&b->mutex);

    if (ret == 0) {
        pthread_mutex_lock(&g_ajm_lock);
        pthread_mutex_destroy(&b->mutex);
        pthread_cond_destroy(&b->cond);
        b->in_use = false;
        pthread_mutex_unlock(&g_ajm_lock);
    }
''', '''    bool was_canceled = b->canceled;
    pthread_mutex_unlock(&b->mutex);

    /* Item 32: the batch is released only after the last waiter has left (lookups pin it). */
    pthread_mutex_lock(&g_ajm_lock);
    b->waiters--;
    if (ret == 0 && b->waiters == 0) {
        pthread_mutex_destroy(&b->mutex);
        pthread_cond_destroy(&b->cond);
        b->in_use = false;
    }
    pthread_mutex_unlock(&g_ajm_lock);
    if (batch_err_gaddr && ret == 0) {
        int32_t *batch_err = (int32_t *)guest_to_host(ctx, batch_err_gaddr);
        if (batch_err) *batch_err = was_canceled ? ORBIS_AJM_ERROR_CANCELLED : 0;
    }
''', ajm, "AJM wait exit")
        ajm.write_text(j_source, encoding="utf-8")


def patch_fiber_guest_ranges(root: Path) -> None:
    """Audit item 23: validate guest fiber object, name and context ranges before dereferencing.

    Guest addresses are offsets into ctx->mem_base; a bad pointer previously faulted inside the
    host process. Returns ORBIS_FIBER_ERROR_INVALID for ranges outside guest memory."""
    path = root / "runtime/modules/libSceFiber/ps4_fiber.c"
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "UNCHARTED_FIBER_RANGE" in text:
        return
    text = _once(text, "static int32_t fiber_attach_context(OrbisFiberObject *f, uint64_t addr_context, uint64_t size_context) {\n",
                 r'''/* UNCHARTED_FIBER_RANGE: guest memory size, set by fiber_initialize. */
static size_t g_fiber_guest_mem_size;
static bool fiber_guest_range_ok(uint64_t addr, uint64_t len) {
  if (!g_fiber_guest_mem_size) return false;
  return addr <= g_fiber_guest_mem_size && len <= g_fiber_guest_mem_size - addr;
}

static int32_t fiber_attach_context(OrbisFiberObject *f, uint64_t addr_context, uint64_t size_context) {
  if (!fiber_guest_range_ok(addr_context, size_context)) return (int32_t)ORBIS_FIBER_ERROR_INVALID;
''', path)
    text = _once(text,
                 "  if (!fiber_addr || !name_addr || !entry) return (int32_t)ORBIS_FIBER_ERROR_NULL;\n",
                 "  if (!fiber_addr || !name_addr || !entry) return (int32_t)ORBIS_FIBER_ERROR_NULL;\n"
                 "  /* UNCHARTED_FIBER_RANGE: the object, the name (bounded to its max length) and the\n"
                 "   * context must lie inside guest memory before any host dereference. */\n"
                 "  g_fiber_guest_mem_size = ctx->mem_size;\n"
                 "  if (!fiber_guest_range_ok(fiber_addr, ORBIS_FIBER_OBJECT_SIZE)) return (int32_t)ORBIS_FIBER_ERROR_INVALID;\n"
                 "  if (!fiber_guest_range_ok(name_addr, 1)) return (int32_t)ORBIS_FIBER_ERROR_INVALID;\n"
                 "  if (addr_context && !fiber_guest_range_ok(addr_context, size_context)) return (int32_t)ORBIS_FIBER_ERROR_INVALID;\n",
                 path)
    text = _once(text,
                 "  f->size_context = size_context;\n  strncpy(f->name, (const char *)(ctx->mem_base + name_addr), ORBIS_FIBER_MAX_NAME_LENGTH);\n",
                 "  f->size_context = size_context;\n  {\n"
                 "    uint64_t room = (uint64_t)ctx->mem_size - name_addr;\n"
                 "    strncpy(f->name, (const char *)(ctx->mem_base + name_addr),\n"
                 "            room < ORBIS_FIBER_MAX_NAME_LENGTH ? (size_t)room : ORBIS_FIBER_MAX_NAME_LENGTH);\n"
                 "  }\n",
                 path)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


ASSERT_LOG_C = r'''
/* UNCHARTED_ASSERT_LOG: diagnostics for guest INT 0x41 (debugger break, used as the assertion
 * trap). Opt-in: UNCHARTED_ASSERT_LOG=1. Logs each guest PC once. No guest state is changed.
 * Register mapping at the trap (translator): rcx=x21, rdx=x22, rsi=x23, rdi=x24. The assertion
 * message pointer is the guest address passed in rdx (HYPOTHESIS, see the report). */
void uncharted_assert_log(uint64_t rcx, uint64_t rdx, uint64_t rsi, uint64_t rdi, uint64_t pc) {
  static int enabled = -1;
  static uint64_t seen[256];
  static int nseen;
  if (enabled < 0) {
    const char *e = getenv("UNCHARTED_ASSERT_LOG");
    enabled = (e && e[0] == '1');
  }
  if (!enabled) return;
  for (int i = 0; i < nseen; i++) {
    if (seen[i] == pc) return;
  }
  if (nseen < 256) seen[nseen++] = pc;
  fprintf(stderr,
          "[uncharted-assert] INT 0x41 guest pc=0x%llx msg?(rdx)=0x%llx rdi=0x%llx rsi=0x%llx rcx=0x%llx\n",
          (unsigned long long)pc, (unsigned long long)rdx, (unsigned long long)rdi,
          (unsigned long long)rsi, (unsigned long long)rcx);
}
'''


def patch_assert_trap_log(root: Path) -> None:
    """Audit item 25: opt-in UNCHARTED_ASSERT_LOG=1 logging at each INT 0x41 assertion trap.

    The translator emits INT 0x41 as a comment only (behaviour: no-op). The inserted call saves and
    restores all host registers through _arm64_preserving_trace_call, so guest state is unchanged."""
    clib = root / "runtime/core/ps4_log.c"
    raw = clib.read_bytes().decode("utf-8")
    if "uncharted_assert_log" not in raw:
        crlf = "\r\n" in raw
        body = ASSERT_LOG_C.replace("\n", "\r\n") if crlf else ASSERT_LOG_C
        clib.write_bytes((raw + body).encode("utf-8"))
    site = re.compile(
        r"(    // 0x([0-9a-f]+): INT 0x41\n"
        r"    // int 0x41: debugger break, no debugger attached\n)")
    for path in sorted(list(root.glob("code_*.s")) + list(root.glob("code_*.opt.s"))):
        text = path.read_bytes().decode("utf-8")
        if "UNCHARTED_ASSERT_LOG site" in text:
            continue
        def insert(m: re.Match) -> str:
            pc = int(m.group(2), 16)
            if pc >= 1 << 32:
                raise SystemExit(f"{path}: guest pc out of range: {m.group(2)}")
            helper = _arm64_preserving_trace_call("uncharted_assert_log", ["x21", "x22", "x23", "x24", "x9"])
            return (m.group(1)
                    + "    // UNCHARTED_ASSERT_LOG site (opt-in diagnostic, no guest state change)\n"
                    + f"    movz x9, #0x{pc & 0xffff:x}\n"
                    + f"    movk x9, #0x{pc >> 16:x}, lsl #16\n"
                    + helper)
        new, n = site.subn(insert, text)
        if n:
            path.write_bytes(new.encode("utf-8"))


def patch_frame_begin_wait_30s(root: Path) -> None:
    """Audit item 27: after a 30 s FrameBegin EOP wait, log one clear diagnostic per wait.

    The wait itself is unchanged (it keeps yielding and never gives up). Previously the helper
    reported every 2 s. Now it reports once per wait, at 30 s, with the frame object, the observed
    tick and the retry count. Injected register arguments (verified in the u2 translation):
    x19 = frame object (the RAX of the guest CMP [RAX+0xa28]), x17 = observed tick (ldapr x17 right
    before the CMP), frame index = xzr on the generic u2/u3 path (x14 is clobbered by the call that
    precedes the check); the u1 fixed-address site passes x14."""
    syscalls = root / "runtime/kernel/syscalls/ps4_syscalls.c"
    raw = syscalls.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "UNCHARTED_FRAME_WAIT_30S" in text:
        return
    if "// v2: getenv cached once" not in text:
        raise SystemExit(f"{syscalls}: frame-begin EOP wait helper (v2) is missing; run the helper patch first")
    text = _once(text,
                 "  // v2: getenv cached once; a wait over 2 s is reported at most once per 2 s per thread.\n",
                 "  // v2: getenv cached once. UNCHARTED_FRAME_WAIT_30S: a wait over 30 s is reported once per wait.\n",
                 syscalls)
    text = _once(text,
                 "  if (now_ns - wait_start_ns >= 2000000000ull &&\n"
                 "      (last_report_ns == 0 || now_ns - last_report_ns >= 2000000000ull)) {\n",
                 "  if (now_ns - wait_start_ns >= 30000000000ull && last_report_ns == 0) {\n"
                 "    /* UNCHARTED_FRAME_WAIT_30S: one diagnostic per wait; the wait keeps going. */\n",
                 syscalls)
    text = _once(text,
                 '    fprintf(stderr,\n            "[uncharted-eop-wait] slow wait thread=%s frame=0x%llx index=0x%llx tick=0x%llx "\n',
                 '    fprintf(stderr,\n            "[uncharted-eop-wait] WAITED 30s+ for the GPU EOP tick: thread=%s frame=0x%llx index=0x%llx tick=0x%llx "\n',
                 syscalls)
    if crlf:
        text = text.replace("\n", "\r\n")
    syscalls.write_bytes(text.encode("utf-8"))


def patch_direct_mem_exact_release(root: Path) -> None:
    """Audit item 16 (remaining part): a direct-memory release must match its block exactly.

    sceKernelReleaseDirectMemory used to free the whole block for any length up to its size, so a
    partial release destroyed memory the guest still used. Splitting a block that may still be
    aliased is not implemented, so a partial release is rejected with EINVAL and the block is kept.
    Full-size releases behave as before."""
    path = root / "runtime/kernel/memory/ps4_direct_mem.c"
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "UNCHARTED_EXACT_RELEASE" in text:
        return
    if "uncharted_legacy_direct_mem() ? length > curr->size : length != curr->size" in text:
        return  # patch_direct_mem_legacy_switch already wrote the exact rule (plus the legacy switch)
    text = _once(text,
                 "            if (length == 0 || length > curr->size) {\n",
                 "            /* UNCHARTED_EXACT_RELEASE: partial release is rejected (no split): the block stays. */\n"
                 "            if (length == 0 || length != curr->size) {\n",
                 path)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


def patch_evf_handle_under_table_lock(root: Path) -> None:
    """Audit item 20 (remaining part): sceKernelSet/Clear/PollEventFlag looked the flag up and locked
    its mutex without the table lock, so a concurrent sceKernelDeleteEventFlag (which destroys that
    mutex under the table lock) could race them. Each now takes the table lock for the lookup and
    the flag's mutex, then drops the table lock, the same order sceKernelWaitEventFlag uses."""
    path = root / "runtime/kernel/sync/ps4_event_flag.c"
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "UNCHARTED_EVF_TABLE_LOCK" in text:
        return
    lookup_locked = (
        "    pthread_mutex_lock(&g_evf_table_lock);\n"
        "    RecompInternalEventFlag *f = get_evf(id);\n"
        "    if (!f) {\n"
        "        pthread_mutex_unlock(&g_evf_table_lock);\n"
        "        return (int32_t)SCE_KERNEL_ERROR_EINVAL;\n"
        "    }\n"
        "    /* UNCHARTED_EVF_TABLE_LOCK: the flag cannot be deleted between the lookup and the lock. */\n"
        "    pthread_mutex_lock(&f->mutex);\n"
        "    pthread_mutex_unlock(&g_evf_table_lock);\n")
    for old_tail in (
        "    RecompInternalEventFlag *f = get_evf(id);\n"
        "    if (!f) return (int32_t)SCE_KERNEL_ERROR_EINVAL;\n\n"
        "    pthread_mutex_lock(&f->mutex);\n"
        "    f->pattern |= bitPattern;\n",
        "    RecompInternalEventFlag *f = get_evf(id);\n"
        "    if (!f) return (int32_t)SCE_KERNEL_ERROR_EINVAL;\n\n"
        "    pthread_mutex_lock(&f->mutex);\n"
        "    f->pattern &= bitPattern;\n",
        "    RecompInternalEventFlag *f = get_evf(id);\n"
        "    if (!f) return (int32_t)SCE_KERNEL_ERROR_EINVAL;\n\n"
        "    pthread_mutex_lock(&f->mutex);\n"
        "    if (check_evf_condition(f->pattern, bitPattern, waitMode)) {\n",
    ):
        new_head = lookup_locked
        text = _once(text, old_tail, new_head + old_tail.split("pthread_mutex_lock(&f->mutex);\n", 1)[1], path)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


def patch_aio_id_skip_inflight(root: Path) -> None:
    """Audit item 30 (partial): AIO request IDs were handed out by a plain cursor modulo 512, so a
    new submit could reuse an ID whose request was still in flight, and the in-flight request's
    state was overwritten. All four submit paths now take the next ID through aio_alloc_id_locked,
    which skips IDs in PROCESSING state (caller holds g_aio_mutex).

    Not done: a completed request whose ID the guest has not yet waited on is still recycled after
    511 later submits. Fixing that needs a per-ID reaped flag set by the wait/poll/cancel paths."""
    path = root / "runtime/kernel/aio/ps4_aio.c"
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    if "aio_alloc_id_locked" in text:
        return
    site = re.compile(
        r"int32_t curr_id = g_id_index;\n([ \t]*)g_id_state\[curr_id\] = ORBIS_KERNEL_AIO_STATE_PROCESSING;\n")
    text, n = site.subn(lambda m: "int32_t curr_id = aio_alloc_id_locked();\n"
                        f"{m.group(1)}g_id_state[curr_id] = ORBIS_KERNEL_AIO_STATE_PROCESSING;\n", text)
    if n != 4:
        raise SystemExit(f"{path}: expected 4 AIO submit ID sites, found {n}")
    advance = re.compile(
        r"\n[ \t]*g_id_index = \(g_id_index \+ 1\) % ORBIS_KERNEL_AIO_MAX_QUEUES;\n"
        r"[ \t]*if \(g_id_index == 0\) g_id_index = 1;\n")
    text, n = advance.subn("\n", text)
    if n != 4:
        raise SystemExit(f"{path}: expected 4 AIO cursor advances, found {n}")
    text = _once(text,
                 "static int32_t g_id_index = 1;\n",
                 "static int32_t g_id_index = 1;\n"
                 "/* UNCHARTED_AIO_ID_INFLIGHT: the next ID whose request is not in flight (PROCESSING).\n"
                 " * Caller holds g_aio_mutex. Advances the cursor past the chosen ID. If every ID is in\n"
                 " * flight, the cursor's ID is returned (not reached in practice: 511 requests at once). */\n"
                 "static int32_t aio_alloc_id_locked(void) {\n"
                 "  for (int tries = 0; tries < ORBIS_KERNEL_AIO_MAX_QUEUES; tries++) {\n"
                 "    int32_t cand = g_id_index;\n"
                 "    g_id_index = (g_id_index + 1) % ORBIS_KERNEL_AIO_MAX_QUEUES;\n"
                 "    if (g_id_index == 0) g_id_index = 1;\n"
                 "    if (g_id_state[cand] != ORBIS_KERNEL_AIO_STATE_PROCESSING) return cand;\n"
                 "  }\n"
                 "  return g_id_index;\n"
                 "}\n",
                 path)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))


def patch_fiber_range_helper_order(root: Path) -> None:
    """Upgrade for patch_fiber_guest_ranges (item 23): its helper was inserted before
    fiber_attach_context, after fiber_initialize, which already calls it. Move the helper block to
    just before fiber_initialize so the file compiles. Idempotent."""
    path = root / "runtime/modules/libSceFiber/ps4_fiber.c"
    raw = path.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    text = raw.replace("\r\n", "\n")
    start_marker = "/* UNCHARTED_FIBER_RANGE: guest memory size, set by fiber_initialize. */\n"
    init_marker = "static int32_t fiber_initialize(GuestContext *ctx"
    if start_marker not in text or init_marker not in text:
        return
    if text.index(start_marker) < text.index(init_marker):
        return
    start = text.index(start_marker)
    end_anchor = "static int32_t fiber_attach_context("
    end = text.index(end_anchor, start)
    block = text[start:end]
    text = text[:start] + text[end:]
    text = text.replace(init_marker, block + init_marker, 1)
    if crlf:
        text = text.replace("\n", "\r\n")
    path.write_bytes(text.encode("utf-8"))

DM_RELEASE_COMBINED = "            if (length == 0 || (uncharted_legacy_direct_mem() ? length > curr->size : length != curr->size)) {"
DM_RELEASE_OLD_FORMS = (
    "            if (!uncharted_legacy_direct_mem() && (length == 0 || length > curr->size)) {",  # item 16 + switch
    "            if (length == 0 || length != curr->size) {",  # UNCHARTED_EXACT_RELEASE (u2 tree)
    "            if (length == 0 || length > curr->size) {",  # item 16 only
)


def _upgrade_direct_mem_release(path: Path, source: str) -> str:
    """Rewrites whichever release-check form an earlier patch left into the combined legacy/exact rule.
    Returns the new text; idempotent (the combined form is left alone)."""
    if DM_RELEASE_COMBINED in source:
        return source
    for old in DM_RELEASE_OLD_FORMS:
        if source.count(old) == 1:
            return source.replace(old, DM_RELEASE_COMBINED, 1)
    raise SystemExit(f"could not find the direct-memory release check in {path}")


def patch_direct_mem_legacy_switch(root: Path) -> None:
    """UNCHARTED_LEGACY_DIRECT_MEM=1 restores the pre-item-16 direct-memory behaviour (alignment rules,
    fixed-address relocation, alias length and rollback, release length check). Idempotent."""
    path = root / "runtime/kernel/memory/ps4_direct_mem.c"
    source = path.read_text(encoding="utf-8")
    if "uncharted_legacy_direct_mem" in source:
        path.write_text(_upgrade_direct_mem_release(path, source), encoding="utf-8")
        return
    helper = r"""/* UNCHARTED_LEGACY_DIRECT_MEM=1: the direct-memory behaviour before the item 16 checks. */
static int uncharted_legacy_direct_mem(void) {
    static int value = -1;
    if (value < 0) {
        const char *env = getenv("UNCHARTED_LEGACY_DIRECT_MEM");
        value = (env && env[0] == '1') ? 1 : 0;
    }
    return value;
}

"""
    source = _replace_once(source, "int sceKernelMapDirectMemory(GuestContext *ctx, void **addrInOut",
                           helper + "int sceKernelMapDirectMemory(GuestContext *ctx, void **addrInOut", path, "map entry")
    source = _replace_once(source,
        "    if (alignment & (alignment - 1)) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL\n    if (alignment < 0x4000) alignment = 0x4000;\n",
        "    if (!uncharted_legacy_direct_mem()) {\n    if (alignment & (alignment - 1)) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL\n    if (alignment < 0x4000) alignment = 0x4000;\n    }\n",
        path, "alignment rules")
    source = _replace_once(source,
        "    if (vaddr == (uint64_t)-1 && *addrInOut != NULL && (flags & 0x10)) {",
        "    if (vaddr == (uint64_t)-1 && *addrInOut != NULL && (flags & 0x10) && !uncharted_legacy_direct_mem()) {",
        path, "fixed failure")
    source = _replace_once(source,
        "    if (dm_alias(ctx, vaddr, (uint64_t)physAddr, aligned_len) != 0 && g_phys_base) {",
        "    if (uncharted_legacy_direct_mem()) {\n        if (dm_alias(ctx, vaddr, (uint64_t)physAddr, (length + 0x3fffULL) & ~0x3fffULL) != 0 && g_phys_base) {\n            fprintf(stderr, \"[ps4-mem] WARNING: direct mapping 0x%llx (phys 0x%llx) is not physically aliased\\n\",\n                    (unsigned long long)vaddr, (unsigned long long)physAddr);\n        }\n    } else if (dm_alias(ctx, vaddr, (uint64_t)physAddr, aligned_len) != 0 && g_phys_base) {",
        path, "alias")
    source = _upgrade_direct_mem_release(path, source)
    path.write_text(source, encoding="utf-8")


def patch_vfs_casefold(root: Path) -> None:
    """Case-insensitive fallback for mapped guest paths (UNCHARTED_VFS_CASEFOLD=0 disables, default on).

    The PC port resolves guest paths whose case differs from the file on disk (runtime_file.c fix_case).
    ps4_vfs_resolve built a literal host path, so such opens failed with ENOENT. The literal resolver is
    renamed and wrapped: when a mapped path (mount, /app0, /data) does not exist, each existing component
    is matched case-insensitively against a cached directory listing (at most 256 directories, cleared on
    overflow). Each corrected guest path is logged once. Every caller of ps4_vfs_resolve gets the fallback.
    Idempotent (marker: ps4_vfs_resolve_literal)."""
    vfs = root / "runtime/kernel/vfs/ps4_vfs.c"
    source = vfs.read_text(encoding="utf-8")
    if "ps4_vfs_resolve_literal" in source:
        return
    source = _replace_once(source, "#include <unistd.h>\n",
        "#include <unistd.h>\n#include <dirent.h>\n#include <limits.h>\n#include <strings.h>\n#include <sys/stat.h>\n",
        vfs, "VFS includes")
    source = _replace_once(source,
        "int ps4_vfs_resolve(const char *guest_path, char *host_path, size_t host_path_sz) {\n",
        "static int ps4_vfs_resolve_literal(const char *guest_path, char *host_path, size_t host_path_sz) {\n",
        vfs, "VFS resolver definition")
    helper = r'''/* UNCHARTED_VFS_CASEFOLD=0 disables the case-insensitive fallback below (default on). */
static int uncharted_vfs_casefold_enabled(void) {
    static int value = -1;
    if (value < 0) {
        const char *env = getenv("UNCHARTED_VFS_CASEFOLD");
        value = (env && env[0] == '0') ? 0 : 1;
    }
    return value;
}

#define CASEFOLD_MAX_DIRS 256
#define CASEFOLD_MAX_LOGGED 1024
typedef struct {
    char *dir;
    char **names;
    size_t count;
} CasefoldDir;
static pthread_mutex_t g_casefold_mutex = PTHREAD_MUTEX_INITIALIZER;
static CasefoldDir g_casefold_dirs[CASEFOLD_MAX_DIRS];
static size_t g_casefold_dir_count = 0;
static char *g_casefold_logged[CASEFOLD_MAX_LOGGED];
static size_t g_casefold_logged_count = 0;

/* Caller holds g_casefold_mutex. */
static void casefold_cache_clear(void) {
    for (size_t i = 0; i < g_casefold_dir_count; i++) {
        for (size_t j = 0; j < g_casefold_dirs[i].count; j++) free(g_casefold_dirs[i].names[j]);
        free(g_casefold_dirs[i].names);
        free(g_casefold_dirs[i].dir);
        g_casefold_dirs[i].names = NULL;
        g_casefold_dirs[i].dir = NULL;
        g_casefold_dirs[i].count = 0;
    }
    g_casefold_dir_count = 0;
}

/* Caller holds g_casefold_mutex. Returns the cached listing of dir (read once), or NULL. */
static CasefoldDir *casefold_listing(const char *dir) {
    for (size_t i = 0; i < g_casefold_dir_count; i++) {
        if (strcmp(g_casefold_dirs[i].dir, dir) == 0) return &g_casefold_dirs[i];
    }
    if (g_casefold_dir_count >= CASEFOLD_MAX_DIRS) casefold_cache_clear();
    CasefoldDir *d = &g_casefold_dirs[g_casefold_dir_count];
    d->dir = strdup(dir);
    d->names = NULL;
    d->count = 0;
    if (!d->dir) return NULL;
    g_casefold_dir_count++;
    DIR *dp = opendir(dir);
    if (dp) {
        size_t cap = 0;
        struct dirent *de;
        while ((de = readdir(dp)) != NULL) {
            if (strcmp(de->d_name, ".") == 0 || strcmp(de->d_name, "..") == 0) continue;
            if (d->count == cap) {
                size_t ncap = cap ? cap * 2 : 64;
                char **grown = realloc(d->names, ncap * sizeof(char *));
                if (!grown) break;
                d->names = grown;
                cap = ncap;
            }
            char *copy = strdup(de->d_name);
            if (!copy) break;
            d->names[d->count++] = copy;
        }
        closedir(dp);
    }
    return d;
}

/* Caller holds g_casefold_mutex. Copies the real entry name matching comp case-insensitively. */
static int casefold_find(const char *dir, const char *comp, char *name, size_t namesz) {
    CasefoldDir *d = casefold_listing(dir);
    if (!d) return -1;
    for (size_t i = 0; i < d->count; i++) {
        if (strcasecmp(d->names[i], comp) == 0) {
            if (strlen(d->names[i]) >= namesz) return -1;
            strcpy(name, d->names[i]);
            return 0;
        }
    }
    return -1;
}

static int casefold_join(char *out, size_t outsz, const char *base, const char *name) {
    int w;
    if (!*base) {
        w = snprintf(out, outsz, "%s", name);
    } else if (base[strlen(base) - 1] == '/') {
        w = snprintf(out, outsz, "%s%s", base, name);
    } else {
        w = snprintf(out, outsz, "%s/%s", base, name);
    }
    return (w < 0 || (size_t)w >= outsz) ? -1 : 0;
}

/* Caller holds g_casefold_mutex. Returns 0 when at least one component was corrected. Components that
   exist are kept as they are; a missing component is matched case-insensitively, else kept literal. */
static int casefold_path(const char *in, char *out, size_t outsz) {
    char cur[PATH_MAX];
    char cand[PATH_MAX];
    char name[PATH_MAX];
    char comp[PATH_MAX];
    int changed = 0;
    if (strlen(in) >= sizeof(cur)) return -1;
    cur[0] = '\0';
    if (in[0] == '/') strcpy(cur, "/");
    const char *p = in;
    while (*p) {
        while (*p == '/') p++;
        if (!*p) break;
        const char *end = p;
        while (*end && *end != '/') end++;
        size_t len = (size_t)(end - p);
        if (len >= sizeof(comp)) return -1;
        memcpy(comp, p, len);
        comp[len] = '\0';
        p = end;
        if (casefold_join(cand, sizeof(cand), cur, comp) != 0) return -1;
        struct stat st;
        if (stat(cand, &st) == 0) {
            strcpy(cur, cand);
            continue;
        }
        if (casefold_find(cur[0] ? cur : ".", comp, name, sizeof(name)) == 0) {
            if (casefold_join(cand, sizeof(cand), cur, name) != 0) return -1;
            changed = 1;
        }
        strcpy(cur, cand);
    }
    if (!changed || strlen(cur) >= outsz) return -1;
    strcpy(out, cur);
    return 0;
}

/* Caller holds g_casefold_mutex. Returns 1 the first time a guest path is corrected (log once). */
static int casefold_log_first(const char *guest) {
    for (size_t i = 0; i < g_casefold_logged_count; i++) {
        if (strcmp(g_casefold_logged[i], guest) == 0) return 0;
    }
    if (g_casefold_logged_count >= CASEFOLD_MAX_LOGGED) return 0;
    char *copy = strdup(guest);
    if (!copy) return 0;
    g_casefold_logged[g_casefold_logged_count++] = copy;
    return 1;
}

int ps4_vfs_resolve(const char *guest_path, char *host_path, size_t host_path_sz) {
    int rc = ps4_vfs_resolve_literal(guest_path, host_path, host_path_sz);
    if (rc != 0 || !guest_path || !uncharted_vfs_casefold_enabled()) return rc;
    if (strcmp(host_path, guest_path) == 0) return rc; /* direct copy, not a mapped guest path */
    struct stat st;
    if (stat(host_path, &st) == 0 || errno != ENOENT) return rc;

    char fixed[PATH_MAX];
    int logged = 0;
    pthread_mutex_lock(&g_casefold_mutex);
    if (casefold_path(host_path, fixed, sizeof(fixed)) != 0 || strlen(fixed) >= host_path_sz) {
        pthread_mutex_unlock(&g_casefold_mutex);
        return rc;
    }
    logged = casefold_log_first(guest_path);
    if (logged) printf("[uncharted-vfs] casefold: %s -> %s\n", guest_path, fixed);
    pthread_mutex_unlock(&g_casefold_mutex);
    if (logged) fflush(stdout);
    strcpy(host_path, fixed);
    return 0;
}

'''
    source = _replace_once(source, "void ps4_vfs_destroy(void) {\n", helper + "void ps4_vfs_destroy(void) {\n",
                           vfs, "VFS destroy anchor")
    vfs.write_text(source, encoding="utf-8")


# ---------------------------------------------------------------------------------------------
# Low-latency sync (UNCHARTED_LOW_LATENCY_SYNC). Spin before blocking, signal after unlock, and
# opt-in wait statistics (UNCHARTED_TRACE_WAITS=1) for semaphores, event flags, equeues, condvars
# and timed mutex locks. Every edit is an exact anchor; the whole set is applied per file once.
# ---------------------------------------------------------------------------------------------

LL_HEADER = r'''// Generated by scripts/arm64/patch_generated_runtime.py (patch_low_latency_sync).
// Low-latency wait, spin and signal helpers for the kernel primitives: semaphores, event flags,
// equeues, condvars and timed mutex locks. Switches are read once from the environment:
//   UNCHARTED_LOW_LATENCY_SYNC=0        restore the previous wait, signal and poll behaviour (default 1).
//   UNCHARTED_SPIN_US=<n>               a waiter whose predicate is not yet true spins this long before
//                                       it blocks in the kernel (default 30, max 1000, 0 = off). A timed
//                                       wait spins only when its timeout is under 1 ms, never longer than it.
//   UNCHARTED_LL_SPIN_CONDVAR=0         no spin before condvar waits (the spin is on by default).
//   UNCHARTED_LL_SIGNAL_AFTER_UNLOCK=0  semaphore and equeue wake-ups issued while the mutex is held (old).
//   UNCHARTED_TRACE_WAITS=1             opt-in statistics, one line per primitive type every 5 s:
//     [uncharted-waits] type=sema calls=N spun=N blocked=N blocked_ms=N avg_us=N wake_n=N wake_avg_us=N wake_max_us=N
//   calls: waits entered; spun: satisfied while spinning; blocked: entered the kernel wait;
//   blocked_ms: total time inside the waits; avg_us: blocked_ms / calls; wake_*: time from the last
//   signal of the object (during the wait) to the waiter resuming.
#pragma once
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

static inline int ull_master(void) {
  static int v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_LOW_LATENCY_SYNC");
    v = !(e && e[0] == '0');
  }
  return v;
}

static inline int64_t ull_spin_ns(void) {
  static int64_t v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_SPIN_US");
    int64_t us = (e && e[0]) ? strtoll(e, NULL, 10) : 30;
    if (us < 0) us = 0;
    if (us > 1000) us = 1000;
    v = ull_master() ? us * 1000 : 0;
  }
  return v;
}

static inline int ull_signal_after_unlock(void) {
  static int v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_LL_SIGNAL_AFTER_UNLOCK");
    v = ull_master() && !(e && e[0] == '0');
  }
  return v;
}

static inline int ull_cond_spin_on(void) {
  static int v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_LL_SPIN_CONDVAR");
    v = ull_master() && !(e && e[0] == '0');
  }
  return v;
}

static inline int ull_trace_waits(void) {
  static int v = -1;
  if (v < 0) {
    const char *e = getenv("UNCHARTED_TRACE_WAITS");
    v = !!(e && e[0] && e[0] != '0');
  }
  return v;
}

static inline uint64_t ull_now_ns(void) {
  struct timespec ts;
  clock_gettime(CLOCK_MONOTONIC, &ts);
  return (uint64_t)ts.tv_sec * 1000000000ull + (uint64_t)ts.tv_nsec;
}

static inline void ull_relax(void) {
#if defined(__aarch64__) || defined(__arm64__)
  __asm__ volatile("yield" ::: "memory");
#else
  __asm__ volatile("" ::: "memory");
#endif
}

/* Spin budget in ns for a wait. Untimed: the full spin. Timed: none for a timer of 1 ms or more
 * (the exact deadline is what it waits for); under 1 ms, at most the timeout itself. */
static inline int64_t ull_spin_budget(int timed, uint64_t timeout_us) {
  const int64_t s = ull_spin_ns();
  if (!timed) return s;
  if (!ull_master() || timeout_us >= 1000) return 0;
  const int64_t cap = (int64_t)timeout_us * 1000;
  return s < cap ? s : cap;
}

static inline int64_t ull_cond_spin_budget(int timed, uint64_t timeout_us) {
  return ull_cond_spin_on() ? ull_spin_budget(timed, timeout_us) : 0;
}

typedef struct {
  const char *type;
  pthread_mutex_t lock;
  uint64_t calls, spun, blocked, wait_ns, wake_n, wake_ns, wake_max_ns, report_ns;
} UllStats;

typedef struct {
  int blocked;        /* entered the kernel wait */
  int spun;           /* satisfied while spinning */
  uint64_t signal_ns; /* last signal of the object when the waiter resumed (0: none traced) */
} UllWait;

/* One finished wait. Prints the 5 s table when due (a table is the counters since the last one). */
static inline void ull_note(UllStats *st, uint64_t t0, const UllWait *w) {
  const uint64_t now = ull_now_ns();
  pthread_mutex_lock(&st->lock);
  st->calls++;
  if (w->spun) st->spun++;
  if (w->blocked) st->blocked++;
  st->wait_ns += now - t0;
  if (w->blocked && w->signal_ns && w->signal_ns >= t0 && w->signal_ns <= now) {
    const uint64_t lat = now - w->signal_ns;
    st->wake_n++;
    st->wake_ns += lat;
    if (lat > st->wake_max_ns) st->wake_max_ns = lat;
  }
  if (!st->report_ns) st->report_ns = now;
  if (now - st->report_ns >= 5000000000ull) {
    const double calls = st->calls ? (double)st->calls : 1.0;
    const double wake_calls = st->wake_n ? (double)st->wake_n : 1.0;
    fprintf(stderr,
            "[uncharted-waits] type=%s calls=%llu spun=%llu blocked=%llu blocked_ms=%.1f avg_us=%.1f "
            "wake_n=%llu wake_avg_us=%.1f wake_max_us=%.1f\n",
            st->type, (unsigned long long)st->calls, (unsigned long long)st->spun,
            (unsigned long long)st->blocked, (double)st->wait_ns / 1e6,
            (double)st->wait_ns / 1e3 / calls, (unsigned long long)st->wake_n,
            (double)st->wake_ns / 1e3 / wake_calls, (double)st->wake_max_ns / 1e3);
    fflush(stderr);
    st->calls = st->spun = st->blocked = st->wait_ns = st->wake_n = st->wake_ns = st->wake_max_ns = 0;
    st->report_ns = now;
  }
  pthread_mutex_unlock(&st->lock);
}
'''

LL_SEMA_SIGNAL = r'''int sceKernelSignalSema(OrbisKernelSema sem, int32_t signalCount) {
  if (signalCount <= 0) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH

  int rc = 0;
  int wake = 0; /* 0 none, 1 broadcast, 2 signalCount single wake-ups */
  pthread_mutex_lock(&s->mutex);
  if (s->magic != KSEM_MAGIC) {
    rc = 0x80020003;
  } else if (s->current_count + signalCount > s->max_count) {
    rc = 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  } else {
    s->current_count += signalCount;
    if (sema_stats_on() || ull_trace_waits()) s->last_signal_ns = sema_now_ns();
    // Wakes as many waiters as units arrived (each needs one), not all of them: God of War III's
    // job workers wait on one semaphore and a broadcast per job woke all five, four to sleep
    // again. A waiter needing more than one unit could miss its turn that way: then all wake.
    wake = (s->multi_waiters > 0 || signalCount >= s->num_waiters) ? 1 : 2;
    if (!ull_signal_after_unlock()) ksem_wake(s, wake, signalCount);
  }
  pthread_mutex_unlock(&s->mutex);
  /* UNCHARTED_LL_SIGNAL_AFTER_UNLOCK: the woken waiter does not find the mutex still held. The
   * semaphore is pinned (ksem_acquire) until ksem_release, so the condvar cannot be destroyed here. */
  if (wake && ull_signal_after_unlock()) ksem_wake(s, wake, signalCount);
  ksem_release(s);
  return rc;
}

'''

LL_SEMA_WAKE_HELPER = r'''static void ksem_wake(RecompKernelSema *s, int mode, int32_t n) {
  if (mode == 1) {
    pthread_cond_broadcast(&s->cond);
  } else {
    for (int32_t i = 0; i < n; i++) pthread_cond_signal(&s->cond);
  }
}

'''

LL_SEMA_WAIT = r'''static UllStats g_ull_sema = {"sema", PTHREAD_MUTEX_INITIALIZER};

/* The wait itself (runs with the semaphore pinned). UNCHARTED_LOW_LATENCY_SYNC: the count is watched
 * for up to UNCHARTED_SPIN_US before the waiter blocks; the deadline of a timed wait is fixed first. */
static int ksem_wait_impl(RecompKernelSema *s, int32_t needCount, uint32_t *pTimeout, UllWait *w) {
  const int legacy = uncharted_legacy_sync();
  struct timespec mono_deadline = {0, 0};
  if (pTimeout) uncharted_mono_deadline(&mono_deadline, *pTimeout);
  pthread_mutex_lock(&s->mutex);
  if (s->magic != KSEM_MAGIC) {
    pthread_mutex_unlock(&s->mutex);
    return 0x80020003;
  }
  if (s->current_count >= needCount) {
    s->current_count -= needCount;
    pthread_mutex_unlock(&s->mutex);
    return 0;
  }

  if (pTimeout && *pTimeout == 0) {
    pthread_mutex_unlock(&s->mutex);
    return 0x8002003c; // ORBIS_KERNEL_ERROR_ETIMEDOUT
  }

  const int64_t spin = pTimeout ? (ull_master() ? ull_spin_budget(1, *pTimeout) : 0) : sema_spin_ns();
  if (spin > 0) {
    pthread_mutex_unlock(&s->mutex);
    const int caught = sema_watch(&s->current_count, needCount, spin);
    pthread_mutex_lock(&s->mutex);
    if (s->magic != KSEM_MAGIC) {
      pthread_mutex_unlock(&s->mutex);
      return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
    }
    if (caught && s->current_count >= needCount) {
      s->current_count -= needCount;
      pthread_mutex_unlock(&s->mutex);
      w->spun = 1;
      if (sema_stats_on()) {
        pthread_mutex_lock(&g_sema_stats_lock);
        ++g_sema_spin_hits;
        pthread_mutex_unlock(&g_sema_stats_lock);
      }
      return 0;
    }
  }

  int timed_out = 0;
  s->num_waiters++;
  if (needCount > 1) s->multi_waiters++;
  w->blocked = 1;
  while (s->magic == KSEM_MAGIC && s->current_count < needCount) {
    if (pTimeout) {
      if (uncharted_mono_expired(&mono_deadline)) {
        timed_out = 1;
        break;
      }
      struct timespec rt;
      uncharted_mono_to_realtime(&mono_deadline, &rt);
      if (pthread_cond_timedwait(&s->cond, &s->mutex, &rt) == ETIMEDOUT && legacy) {
        timed_out = 1;
        break;
      }
    } else {
      pthread_cond_wait(&s->cond, &s->mutex);
    }
  }

  s->num_waiters--;
  if (needCount > 1) s->multi_waiters--;
  if (timed_out && (legacy || s->current_count < needCount)) {
    if (pTimeout) *pTimeout = 0;
    pthread_mutex_unlock(&s->mutex);
    return 0x8002003c; // ORBIS_KERNEL_ERROR_ETIMEDOUT
  }
  if (s->magic != KSEM_MAGIC) {
    pthread_mutex_unlock(&s->mutex);
    return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
  }

  s->current_count -= needCount;
  const uint64_t signal_ns = s->last_signal_ns;
  w->signal_ns = signal_ns;
  pthread_mutex_unlock(&s->mutex);
  if (sema_stats_on()) sema_note_wake(signal_ns);
  return 0;
}

/* Runs with the semaphore pinned. Item 19: after a timed wake the count is checked again, so a
 * unit that arrived with the timeout is consumed rather than reported as a timeout. The deadline is
 * monotonic. Legacy: the first ETIMEDOUT is a timeout. */
static int ksem_wait_pinned(RecompKernelSema *s, int32_t needCount, uint32_t *pTimeout) {
  const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;
  UllWait w = {0, 0, 0};
  const int rc = ksem_wait_impl(s, needCount, pTimeout, &w);
  if (t0) ull_note(&g_ull_sema, t0, &w);
  return rc;
}

int sceKernelWaitSema(OrbisKernelSema sem, int32_t needCount, uint32_t *pTimeout) {
  if (needCount <= 0) return 0x80020016; // ORBIS_KERNEL_ERROR_EINVAL
  RecompKernelSema *s = ksem_acquire(sem);
  if (!s) return 0x80020003; // ORBIS_KERNEL_ERROR_ESRCH
  int rc = ksem_wait_pinned(s, needCount, pTimeout);
  ksem_release(s);
  return rc;
}

'''

LL_EVF_WAIT = r'''static UllStats g_ull_evf = {"evf", PTHREAD_MUTEX_INITIALIZER};

/* UNCHARTED_LOW_LATENCY_SYNC: watches the flag with its mutex released. The waiter is already counted
 * in f->waiters, so the flag cannot be freed under the watch. The caller re-checks under the mutex. */
static int evf_watch(RecompInternalEventFlag *f, uint64_t bitPattern, uint32_t waitMode, uint32_t gen, int64_t ns) {
    const uint64_t deadline = ull_now_ns() + (uint64_t)ns;
    do {
        if (check_evf_condition(__atomic_load_n(&f->pattern, __ATOMIC_ACQUIRE), bitPattern, waitMode)) return 1;
        if (__atomic_load_n(&f->cancel_gen, __ATOMIC_ACQUIRE) != gen) return 1;
        if (__atomic_load_n(&f->magic, __ATOMIC_ACQUIRE) != EVF_MAGIC) return 1;
        ull_relax();
    } while (ull_now_ns() < deadline);
    return 0;
}

static int32_t evf_wait_impl(OrbisKernelEventFlag id, uint64_t bitPattern, uint32_t waitMode, uint64_t *resultPattern, OrbisKernelUseconds *timeout, UllWait *w) {
    const int legacy = uncharted_legacy_sync();
    pthread_mutex_lock(&g_evf_table_lock);
    RecompInternalEventFlag *f = get_evf(id);
    if (!f) {
        pthread_mutex_unlock(&g_evf_table_lock);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }
    pthread_mutex_lock(&f->mutex);
    pthread_mutex_unlock(&g_evf_table_lock);

    if (timeout && *timeout == 0) {
        if (check_evf_condition(f->pattern, bitPattern, waitMode)) {
            if (resultPattern) {
                *resultPattern = f->pattern;
            }
            if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_ALL) {
                f->pattern = 0;
            } else if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_PAT) {
                f->pattern &= ~bitPattern;
            }
            pthread_mutex_unlock(&f->mutex);
            return 0;
        }
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_ETIMEDOUT;
    }

    /* Item 20: a cancel bumps cancel_gen; waiters that see it leave with the cancel status. */
    struct timespec mono_deadline = {0, 0};
    if (timeout) uncharted_mono_deadline(&mono_deadline, *timeout);
    const uint32_t gen = f->cancel_gen;
    int timed_out = 0;
    f->waiters++;
    {
        const int64_t spin = ull_spin_budget(timeout != NULL, timeout ? (uint64_t)*timeout : 0);
        if (spin > 0 && !check_evf_condition(f->pattern, bitPattern, waitMode)) {
            pthread_mutex_unlock(&f->mutex);
            (void)evf_watch(f, bitPattern, waitMode, gen, spin);
            pthread_mutex_lock(&f->mutex);
            if (check_evf_condition(f->pattern, bitPattern, waitMode)) w->spun = 1;
        }
    }
    while (f->magic == EVF_MAGIC && (legacy || f->cancel_gen == gen) &&
           !check_evf_condition(f->pattern, bitPattern, waitMode)) {
        w->blocked = 1;
        if (timeout) {
            if (uncharted_mono_expired(&mono_deadline)) {
                timed_out = 1;
                break;
            }
            struct timespec rt;
            uncharted_mono_to_realtime(&mono_deadline, &rt);
            if (pthread_cond_timedwait(&f->cond, &f->mutex, &rt) == ETIMEDOUT && legacy) {
                timed_out = 1;
                break;
            }
        } else {
            pthread_cond_wait(&f->cond, &f->mutex);
        }
    }
    f->waiters--;

    if (f->magic != EVF_MAGIC) {
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_EINVAL;
    }
    if (!legacy && f->cancel_gen != gen) {
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        pthread_mutex_unlock(&f->mutex);
        return UNCHARTED_EVF_CANCELED;
    }
    if (timed_out && (legacy || !check_evf_condition(f->pattern, bitPattern, waitMode))) {
        if (resultPattern) {
            *resultPattern = f->pattern;
        }
        if (timeout) {
            *timeout = 0;
        }
        pthread_mutex_unlock(&f->mutex);
        return (int32_t)SCE_KERNEL_ERROR_ETIMEDOUT;
    }

    if (resultPattern) {
        *resultPattern = f->pattern;
    }
    if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_ALL) {
        f->pattern = 0;
    } else if (waitMode & SCE_KERNEL_EVF_WAITMODE_CLEAR_PAT) {
        f->pattern &= ~bitPattern;
    }

    w->signal_ns = f->last_set_ns;
    pthread_mutex_unlock(&f->mutex);
    return 0;
}

int32_t sceKernelWaitEventFlag(OrbisKernelEventFlag id, uint64_t bitPattern, uint32_t waitMode, uint64_t *resultPattern, OrbisKernelUseconds *timeout) {
    const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;
    UllWait w = {0, 0, 0};
    const int32_t rc = evf_wait_impl(id, bitPattern, waitMode, resultPattern, timeout, &w);
    if (t0) ull_note(&g_ull_evf, t0, &w);
    return rc;
}


'''

LL_EQ_POST = r'''int ps4_equeue_post_event(OrbisKernelEqueue id, uint64_t ident, int16_t filter, int64_t data, void *udata) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    int rc = eq->is_deleted ? -EINVAL : 0;
    const int wake = rc == 0 && equeue_insert_locked(eq, ident, filter, data, udata, 0);
    if (wake && ull_trace_waits()) eq->last_post_ns = ull_now_ns();
    if (wake && !ull_signal_after_unlock()) pthread_cond_signal(&eq->cond);
    pthread_mutex_unlock(&eq->mutex);
    /* UNCHARTED_LL_SIGNAL_AFTER_UNLOCK: the queue is still pinned, so it cannot be freed before this. */
    if (wake && ull_signal_after_unlock()) pthread_cond_signal(&eq->cond);
    equeue_unpin(eq);
    return rc;
}

'''

LL_EQ_TRIGGER = r'''int ps4_equeue_trigger_event(OrbisKernelEqueue id, uint64_t ident, int16_t filter, int64_t data, void *udata) {
    pthread_mutex_lock(&g_eq_table_mutex);
    KernelEqueueInternal *eq = equeue_pin_locked(id);
    if (!eq) {
        pthread_mutex_unlock(&g_eq_table_mutex);
        return -EINVAL;
    }

    pthread_mutex_lock(&eq->mutex);
    pthread_mutex_unlock(&g_eq_table_mutex);

    int rc = eq->is_deleted ? -EINVAL : 0;
    if (rc == 0) {
        (void)equeue_insert_locked(eq, ident, filter, data, udata, 1);
        if (ull_trace_waits()) eq->last_post_ns = ull_now_ns();
        // Broadcast: several threads may be blocked on the same queue.
        if (!ull_signal_after_unlock()) pthread_cond_broadcast(&eq->cond);
    }
    pthread_mutex_unlock(&eq->mutex);
    if (rc == 0 && ull_signal_after_unlock()) pthread_cond_broadcast(&eq->cond);
    equeue_unpin(eq);
    return rc;
}

'''

LL_EQ_WATCH = r'''/* UNCHARTED_LOW_LATENCY_SYNC: watches the queue with its mutex released (the waiter is pinned). */
static void equeue_watch(KernelEqueueInternal *eq, int64_t ns) {
    const uint64_t deadline = ull_now_ns() + (uint64_t)ns;
    do {
        if (__atomic_load_n(&eq->count, __ATOMIC_ACQUIRE) > 0 || __atomic_load_n(&eq->is_deleted, __ATOMIC_ACQUIRE)) return;
        ull_relax();
    } while (ull_now_ns() < deadline);
}

static UllStats g_ull_equeue = {"equeue", PTHREAD_MUTEX_INITIALIZER};
'''

LL_EQ_WAIT_WRAP = r'''int sceKernelWaitEqueue(OrbisKernelEqueue id, OrbisKernelEvent *eventsOut, int numEvents, int *outCount, const uint32_t *timeout) {
    const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;
    UllWait w = {0, 0, 0};
    const int rc = equeue_wait_impl(id, eventsOut, numEvents, outCount, timeout, &w);
    if (t0) ull_note(&g_ull_equeue, t0, &w);
    return rc;
}

'''

LL_COND_HELPERS = r'''/* UNCHARTED_LOW_LATENCY_SYNC: every signal and broadcast moves the node's generation. A waiter that
 * spins sees the move and returns as if woken: the guest re-checks its predicate under the mutex, the
 * way POSIX requires for condvars, and a signal that wakes a blocked waiter still goes out too. */
static CondNode *cond_node_of(pthread_cond_t *c) {
  return (CondNode *)((char *)c - offsetof(CondNode, host_cond));
}

static void cond_note_signal(pthread_cond_t *c) {
  CondNode *n = cond_node_of(c);
  __atomic_add_fetch(&n->gen, 1, __ATOMIC_RELEASE);
  if (ull_trace_waits()) __atomic_store_n(&n->last_signal_ns, ull_now_ns(), __ATOMIC_RELAXED);
}

static int cond_gen_watch(uint64_t *gen, uint64_t gen0, int64_t ns) {
  const uint64_t deadline = ull_now_ns() + (uint64_t)ns;
  do {
    if (__atomic_load_n(gen, __ATOMIC_ACQUIRE) != gen0) return 1;
    ull_relax();
  } while (ull_now_ns() < deadline);
  return 0;
}

/* Called with m held. spin_ns > 0 releases m and spins first; the guest's mutex is held again on return. */
static int cond_wait_ll(pthread_cond_t *c, pthread_mutex_t *m, const struct timespec *ts, int64_t spin_ns, UllWait *w) {
  if (spin_ns > 0) {
    CondNode *n = cond_node_of(c);
    const uint64_t gen0 = __atomic_load_n(&n->gen, __ATOMIC_ACQUIRE);
    pthread_mutex_unlock(m);
    const int hit = cond_gen_watch(&n->gen, gen0, spin_ns);
    pthread_mutex_lock(m);
    if (hit) {
      w->spun = 1;
      return 0;
    }
  }
  w->blocked = 1;
  const int ret = ts ? pthread_cond_timedwait(c, m, ts) : pthread_cond_wait(c, m);
  w->signal_ns = __atomic_load_n(&cond_node_of(c)->last_signal_ns, __ATOMIC_RELAXED);
  return ret;
}

'''

LL_CONDNODE = r'''typedef struct CondNode {
  uint64_t guest_addr;
  pthread_cond_t host_cond;
  struct CondNode *next;
  uint64_t gen;            /* UNCHARTED_LOW_LATENCY_SYNC: signal generation, see cond_note_signal */
  uint64_t last_signal_ns; /* UNCHARTED_TRACE_WAITS: last signal time */
} CondNode;

static UllStats g_ull_cond = {"cond", PTHREAD_MUTEX_INITIALIZER};'''

LL_MUTEX_SPIN = r'''  if (usec == 0) {
    return EBUSY;
  }
  /* UNCHARTED_LOW_LATENCY_SYNC: a lock that is released within the spin is taken at once; the sleeps
   * below are the fallback. The spin is never longer than the timeout. */
  {
    int64_t spin = ull_spin_ns();
    if (spin > (int64_t)usec * 1000) spin = (int64_t)usec * 1000;
    if (spin > 0) {
      const uint64_t until = ull_now_ns() + (uint64_t)spin;
      do {
        ull_relax();
        if (pthread_mutex_trylock(m) == 0) return 0;
      } while (ull_now_ns() < until);
    }
  }
  struct timespec start, now;
'''


def patch_low_latency_sync(root: Path) -> None:
    """Low-latency sync (see runtime/core/uncharted_low_latency.h for the switches). Spin before the
    kernel wait for semaphores, event flags, equeues, condvars and timed mutex locks; semaphore and
    equeue wake-ups after the mutex is released; opt-in wait statistics. Idempotent per file."""
    (root / "runtime/core/uncharted_low_latency.h").write_text(LL_HEADER, encoding="utf-8")
    include = '#include "../../core/uncharted_low_latency.h"\n'

    sema = root / "runtime/kernel/sync/ps4_semaphore.c"
    text = sema.read_text(encoding="utf-8")
    if include not in text:
        text = _once(text, '#include "../../core/uncharted_wait_bt.h"\n',
                     '#include "../../core/uncharted_wait_bt.h"\n' + include, sema)
        text = _once(text, "static int64_t sema_spin_ns(void) {\n",
                     "static int64_t sema_spin_ns(void) {\n  if (ull_master()) return ull_spin_ns(); /* UNCHARTED_SPIN_US */\n",
                     sema)
        text = _region(text, "int sceKernelSignalSema(OrbisKernelSema sem, int32_t signalCount) {",
                       "/* Runs with the semaphore pinned.", LL_SEMA_WAKE_HELPER + LL_SEMA_SIGNAL, sema)
        text = _region(text, "static int ksem_wait_pinned(", "int sceKernelPollSema(", LL_SEMA_WAIT, sema)
        sema.write_text(text, encoding="utf-8")

    evf = root / "runtime/kernel/sync/ps4_event_flag.c"
    text = evf.read_text(encoding="utf-8")
    if include not in text:
        text = _once(text, "#define MAX_EVENT_FLAGS 1024\n", include + "#define MAX_EVENT_FLAGS 1024\n", evf)
        text = _once(text, "    int waiters;         /* threads inside sceKernelWaitEventFlag */\n} RecompInternalEventFlag;",
                     "    int waiters;         /* threads inside sceKernelWaitEventFlag */\n"
                     "    uint64_t last_set_ns; /* UNCHARTED_TRACE_WAITS: last set, for the wake-up latency */\n"
                     "} RecompInternalEventFlag;", evf)
        text = _once(text, "    f->pattern |= bitPattern;\n    pthread_cond_broadcast(&f->cond);",
                     "    f->pattern |= bitPattern;\n    if (ull_trace_waits()) f->last_set_ns = ull_now_ns();\n"
                     "    pthread_cond_broadcast(&f->cond);", evf)
        text = _region(text, "int32_t sceKernelWaitEventFlag(", "// Guest shims", LL_EVF_WAIT, evf)
        evf.write_text(text, encoding="utf-8")

    eq = root / "runtime/kernel/equeue/ps4_equeue.c"
    text = eq.read_text(encoding="utf-8")
    if include not in text:
        text = _once(text, "#include <sys/time.h>\n", "#include <sys/time.h>\n" + include, eq)
        text = _once(text, "    int count;\n} KernelEqueueInternal;",
                     "    int count;\n    uint64_t last_post_ns; /* UNCHARTED_TRACE_WAITS: last post, for the wake-up latency */\n"
                     "} KernelEqueueInternal;", eq)
        text = _once(text, "static KernelEqueueInternal g_equeues[MAX_EQUEUES];",
                     LL_EQ_WATCH + "static KernelEqueueInternal g_equeues[MAX_EQUEUES];", eq)
        text = _region(text, "int ps4_equeue_post_event(", "int ps4_equeue_exists(", LL_EQ_POST, eq)
        text = _region(text, "int ps4_equeue_trigger_event(", "static void remove_events_locked(", LL_EQ_TRIGGER, eq)
        text = _once(text, "int sceKernelWaitEqueue(OrbisKernelEqueue id, OrbisKernelEvent *eventsOut, int numEvents, int *outCount, const uint32_t *timeout) {",
                     "static int equeue_wait_impl(OrbisKernelEqueue id, OrbisKernelEvent *eventsOut, int numEvents, int *outCount, const uint32_t *timeout, UllWait *w) {", eq)
        text = _once(text, "void shim_sceKernelCreateEqueue(GuestContext *ctx) {",
                     LL_EQ_WAIT_WRAP + "void shim_sceKernelCreateEqueue(GuestContext *ctx) {", eq)
        text = _once(text, "    if (!(timeout && *timeout == 0)) {\n        while (eq->count == 0 && !eq->is_deleted) {\n",
                     "    if (!(timeout && *timeout == 0)) {\n"
                     "        /* UNCHARTED_LOW_LATENCY_SYNC: spin (queue unlocked, still pinned) before the kernel wait. */\n"
                     "        const int64_t spin = ull_spin_budget(timeout != NULL, timeout ? (uint64_t)*timeout : 0);\n"
                     "        if (spin > 0 && eq->count == 0 && !eq->is_deleted) {\n"
                     "            pthread_mutex_unlock(&eq->mutex);\n"
                     "            equeue_watch(eq, spin);\n"
                     "            pthread_mutex_lock(&eq->mutex);\n"
                     "            if (eq->count > 0) w->spun = 1;\n"
                     "        }\n"
                     "        if (eq->count == 0 && !eq->is_deleted) w->blocked = 1;\n"
                     "        while (eq->count == 0 && !eq->is_deleted) {\n", eq)
        text = _once(text, "    if (outCount) {\n        *outCount = n;\n    }\n\n    pthread_mutex_unlock(&eq->mutex);\n",
                     "    if (outCount) {\n        *outCount = n;\n    }\n    w->signal_ns = eq->last_post_ns;\n\n    pthread_mutex_unlock(&eq->mutex);\n", eq)
        eq.write_text(text, encoding="utf-8")

    cond = root / "runtime/kernel/sync/ps4_sync.c"
    text = cond.read_text(encoding="utf-8")
    if include not in text:
        text = _once(text, '#include "../../core/uncharted_wait_bt.h"\n', '#include "../../core/uncharted_wait_bt.h"\n' + include, cond)
        text = _once(text, "typedef struct CondNode {\n  uint64_t guest_addr;\n  pthread_cond_t host_cond;\n  struct CondNode *next;\n} CondNode;",
                     LL_CONDNODE, cond)
        text = _once(text, "static uint64_t resolve_cond_obj(GuestContext *ctx, uint64_t cond_addr, int auto_create) {",
                     LL_COND_HELPERS + "static uint64_t resolve_cond_obj(GuestContext *ctx, uint64_t cond_addr, int auto_create) {", cond)
        text = _once(text, "  int ret = pthread_cond_wait(c, m);\n",
                     "  UllWait w = {0, 0, 0};\n  const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;\n"
                     "  const int ret = cond_wait_ll(c, m, NULL, ull_cond_spin_budget(0, 0), &w);\n"
                     "  if (t0) ull_note(&g_ull_cond, t0, &w);\n", cond)
        text = _once(text, "  int ret = pthread_cond_timedwait(c, m, abstime_addr ? &ts : NULL);\n",
                     "  UllWait w = {0, 0, 0};\n  const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;\n"
                     "  const int ret = cond_wait_ll(c, m, abstime_addr ? &ts : NULL, 0, &w);\n"
                     "  if (t0) ull_note(&g_ull_cond, t0, &w);\n", cond)
        text = _once(text, "  ctx->rax = (uint64_t)pthread_cond_signal(c);\n",
                     "  ctx->rax = (uint64_t)pthread_cond_signal(c);\n  cond_note_signal(c);\n", cond)
        text = _once(text, "  ctx->rax = (uint64_t)pthread_cond_broadcast(c);\n",
                     "  ctx->rax = (uint64_t)pthread_cond_broadcast(c);\n  cond_note_signal(c);\n", cond)
        text = _once(text, "  int ret = pthread_cond_timedwait(c, m, &ts);\n",
                     "  UllWait w = {0, 0, 0};\n  const uint64_t t0 = ull_trace_waits() ? ull_now_ns() : 0;\n"
                     "  const int ret = cond_wait_ll(c, m, &ts, ull_cond_spin_budget(1, usec), &w);\n"
                     "  if (t0) ull_note(&g_ull_cond, t0, &w);\n", cond)
        text = _once(text, "  if (usec == 0) {\n    return EBUSY;\n  }\n  struct timespec start, now;\n", LL_MUTEX_SPIN, cond)
        cond.write_text(text, encoding="utf-8")

if __name__ == "__main__":
    main()
