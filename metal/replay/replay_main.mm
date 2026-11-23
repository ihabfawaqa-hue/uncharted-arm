// replay_main.mm - G1 offscreen Metal compute replay harness (command line).
//
// Modes:
//   replay --src K.metal|--lib K.metallib --kernel NAME [bindings] --grid X[,Y[,Z]]
//          [--tg X[,Y[,Z]]] [--warm N] [--iters N]
//     bindings, in order (buffer index = next free index, or the value of a
//     preceding --at N):
//       --in FILE          shared buffer initialised from FILE
//       --out FILE:BYTES   zeroed shared buffer, dumped to FILE after the run
//       --u32 VALUE        4-byte constant (setBytes)
//       --at N             the next binding uses buffer index N
//       --init FILE        initial contents for the preceding --out (same size)
//       --ptrs N:T0,T1,..  argument buffer at index N; slot k (8 bytes) holds
//                          token Tk: rK = GPU address of the K-th --in/--out
//                          (0-based), tWxH[@FILE] = new RGBA32Float 2D texture
//                          (its gpuResourceID; with @FILE its raw texels are
//                          dumped to FILE after the run), s = default sampler,
//                          bare K = rK. Matches spirv-cross --msl
//                          --msl-argument-buffers member ids (id(k) -> slot k).
//                          Every --in/--out buffer and texture is made resident
//                          with useResource so indirect access works.
//     Prints device/compile info, CPU encode and GPU time p50/p95 over the
//     measured iterations, and the CRC32 of every output buffer.
//
//   replay --compare ACTUAL EXPECTED [--type f32|u32] [--tol T]
//     Compares two files. f32: element passes if |a-e| <= T*(1+|e|) (NaN==NaN,
//     exact equal passes). u32: bitwise exact. Reports first mismatch.
//
// Exit codes: 0 ok, 1 mismatch / compare failure, 2 usage or setup error.

#import <Foundation/Foundation.h>
#import <Metal/Metal.h>
#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

namespace {

typedef std::chrono::steady_clock Clock;

double ms_between(Clock::time_point a, Clock::time_point b) {
    return std::chrono::duration<double, std::milli>(b - a).count();
}

uint32_t crc32_bytes(const uint8_t* p, size_t n) {
    static uint32_t table[256];
    static bool ready = false;
    if (!ready) {
        for (uint32_t i = 0; i < 256; i++) {
            uint32_t c = i;
            for (int k = 0; k < 8; k++) c = (c & 1) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
            table[i] = c;
        }
        ready = true;
    }
    uint32_t c = 0xFFFFFFFFu;
    for (size_t i = 0; i < n; i++) c = table[(c ^ p[i]) & 0xFFu] ^ (c >> 8);
    return c ^ 0xFFFFFFFFu;
}

bool read_file(const std::string& path, std::vector<uint8_t>& out) {
    FILE* f = fopen(path.c_str(), "rb");
    if (!f) return false;
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    if (n < 0) { fclose(f); return false; }
    out.resize((size_t)n);
    size_t got = n ? fread(out.data(), 1, (size_t)n, f) : 0;
    fclose(f);
    return got == (size_t)n;
}

bool write_file(const std::string& path, const void* p, size_t n) {
    FILE* f = fopen(path.c_str(), "wb");
    if (!f) return false;
    size_t put = n ? fwrite(p, 1, n, f) : 0;
    fclose(f);
    return put == n;
}

bool parse_dims(const char* s, MTLSize& out) {
    unsigned long v[3] = {1, 1, 1};
    int count = 0;
    const char* p = s;
    for (;;) {
        char* end = nullptr;
        unsigned long x = strtoul(p, &end, 10);
        if (end == p || x == 0 || count >= 3) return false;
        v[count++] = x;
        if (*end == '\0') break;
        if (*end != ',') return false;
        p = end + 1;
    }
    out = MTLSizeMake(v[0], v[1], v[2]);
    return true;
}

double percentile(std::vector<double> v, double p) {
    if (v.empty()) return 0.0;
    std::sort(v.begin(), v.end());
    size_t rank = (size_t)std::ceil(p * (double)v.size());
    if (rank < 1) rank = 1;
    if (rank > v.size()) rank = v.size();
    return v[rank - 1];
}

int usage() {
    fprintf(stderr,
        "usage:\n"
        "  replay --src K.metal|--lib K.metallib --kernel NAME --grid X[,Y[,Z]]\n"
        "         [--tg X[,Y[,Z]]] [--warm N] [--iters N]\n"
        "         bindings: --in FILE | --out FILE:BYTES | --u32 VALUE (in order)\n"
        "  replay --compare ACTUAL EXPECTED [--type f32|u32] [--tol T]\n");
    return 2;
}

// ---------------------------------------------------------------- compare mode

int run_compare(const std::string& actual_path, const std::string& expected_path,
                const std::string& type, double tol) {
    std::vector<uint8_t> a, e;
    if (!read_file(actual_path, a) || !read_file(expected_path, e)) {
        fprintf(stderr, "compare: cannot read input files\n");
        return 2;
    }
    if (a.size() != e.size()) {
        printf("COMPARE FAIL size actual=%zu expected=%zu\n", a.size(), e.size());
        return 1;
    }
    if (type == "u32") {
        if (a.size() % 4) { fprintf(stderr, "compare: size not multiple of 4\n"); return 2; }
        size_t n = a.size() / 4, bad = 0;
        long first = -1;
        for (size_t i = 0; i < n; i++) {
            if (memcmp(&a[i * 4], &e[i * 4], 4) != 0) {
                if (first < 0) first = (long)i;
                bad++;
            }
        }
        if (bad == 0) {
            printf("COMPARE OK type=u32 elements=%zu\n", n);
            return 0;
        }
        uint32_t av, ev;
        memcpy(&av, &a[first * 4], 4);
        memcpy(&ev, &e[first * 4], 4);
        printf("FIRST_MISMATCH index=%ld actual=0x%08x expected=0x%08x\n", first, av, ev);
        printf("COMPARE FAIL type=u32 mismatches=%zu of %zu\n", bad, n);
        return 1;
    }
    if (type != "f32") { fprintf(stderr, "compare: unknown --type %s\n", type.c_str()); return 2; }
    if (a.size() % 4) { fprintf(stderr, "compare: size not multiple of 4\n"); return 2; }

    size_t n = a.size() / 4, bad = 0;
    long first = -1;
    double max_diff = 0.0, first_diff = 0.0;
    float first_a = 0.f, first_e = 0.f;
    for (size_t i = 0; i < n; i++) {
        float fa, fe;
        memcpy(&fa, &a[i * 4], 4);
        memcpy(&fe, &e[i * 4], 4);
        bool ok;
        double d = 0.0;
        if (std::isnan(fa) || std::isnan(fe)) {
            ok = std::isnan(fa) && std::isnan(fe);
        } else if (fa == fe) {
            ok = true;  // exact, including +0/-0 and matching infinities
        } else {
            d = std::fabs((double)fa - (double)fe);
            if (std::isinf(d)) {
                ok = false;
            } else {
                ok = d <= tol * (1.0 + std::fabs((double)fe));
                if (d > max_diff) max_diff = d;
            }
        }
        if (!ok) {
            if (first < 0) { first = (long)i; first_a = fa; first_e = fe; first_diff = d; }
            bad++;
        }
    }
    if (bad == 0) {
        printf("COMPARE OK type=f32 elements=%zu max_abs_diff=%.9g tol=%g\n", n, max_diff, tol);
        return 0;
    }
    printf("FIRST_MISMATCH index=%ld actual=%.9g expected=%.9g abs_diff=%.9g\n",
           first, first_a, first_e, first_diff);
    printf("COMPARE FAIL type=f32 mismatches=%zu of %zu tol=%g\n", bad, n, tol);
    return 1;
}

// ---------------------------------------------------------------- replay mode

struct Binding {
    enum Kind { In, Out, U32, Ptrs } kind;
    std::string path;      // In / Out
    size_t bytes = 0;      // Out
    uint32_t value = 0;    // U32
    struct Tok { char kind; long ord; long w, h; std::string path; };  // Ptrs slot token
    std::vector<Tok> toks;
    std::string init_path; // Out: optional initial contents
    NSUInteger index = 0;  // buffer index
    id<MTLBuffer> buf = nil;
};

struct RunResult {
    double cpu_encode_ms = 0, gpu_ms = 0, wall_ms = 0;
    bool ok = false;
};

// One command buffer, one compute encoder, one dispatch, wait for completion.
RunResult run_once(id<MTLCommandQueue> queue, id<MTLComputePipelineState> pso,
                   const std::vector<Binding>& binds, const std::vector<id<MTLResource>>& resources,
                   MTLSize grid, MTLSize tg) {
    RunResult r;
    dispatch_semaphore_t sem = dispatch_semaphore_create(0);
    __block double gpu_start = 0, gpu_end = 0;
    __block int status = 0;
    __block NSString* err_text = nil;

    Clock::time_point t0 = Clock::now();
    id<MTLCommandBuffer> cb = [queue commandBuffer];
    id<MTLComputeCommandEncoder> enc = [cb computeCommandEncoder];
    [enc setComputePipelineState:pso];
    for (const Binding& b : binds) {
        if (b.kind == Binding::U32) {
            uint32_t v = b.value;
            [enc setBytes:&v length:sizeof(v) atIndex:b.index];
        } else {
            [enc setBuffer:b.buf offset:0 atIndex:b.index];
        }
    }
    for (id<MTLResource> r : resources)  // pointers in argument buffers reach these indirectly
        [enc useResource:r usage:(MTLResourceUsageRead | MTLResourceUsageWrite)];
    [enc dispatchThreads:grid threadsPerThreadgroup:tg];
    [enc endEncoding];
    [cb addCompletedHandler:^(id<MTLCommandBuffer> c) {
        gpu_start = c.GPUStartTime;
        gpu_end = c.GPUEndTime;
        status = (int)c.status;
        if (c.error) err_text = [c.error description];
        dispatch_semaphore_signal(sem);
    }];
    [cb commit];
    Clock::time_point t1 = Clock::now();
    dispatch_semaphore_wait(sem, DISPATCH_TIME_FOREVER);
    Clock::time_point t2 = Clock::now();

    if (status != MTLCommandBufferStatusCompleted) {
        fprintf(stderr, "command buffer failed: status=%d error=%s\n", status,
                err_text ? [err_text UTF8String] : "(none)");
        return r;
    }
    r.cpu_encode_ms = ms_between(t0, t1);
    r.wall_ms = ms_between(t0, t2);
    r.gpu_ms = (gpu_end - gpu_start) * 1000.0;
    r.ok = true;
    return r;
}

int run_replay(int argc, char** argv) {
    std::string src, lib_path, kernel;
    MTLSize grid = MTLSizeMake(0, 0, 0), tg = MTLSizeMake(0, 0, 0);
    int warm = 10, iters = 100;
    std::vector<Binding> binds;
    long pending_at = -1;     // set by --at (or --ptrs N:), consumed by the next binding
    NSUInteger next_index = 0;
    auto push_binding = [&](Binding b) {
        b.index = pending_at >= 0 ? (NSUInteger)pending_at : next_index;
        next_index = b.index + 1;
        pending_at = -1;
        binds.push_back(b);
    };

    for (int i = 1; i < argc; i++) {
        std::string a = argv[i];
        auto next = [&](void) -> const char* {
            if (i + 1 >= argc) { fprintf(stderr, "missing value after %s\n", a.c_str()); exit(2); }
            return argv[++i];
        };
        if (a == "--src") src = next();
        else if (a == "--lib") lib_path = next();
        else if (a == "--kernel") kernel = next();
        else if (a == "--grid") { if (!parse_dims(next(), grid)) { fprintf(stderr, "bad --grid\n"); return 2; } }
        else if (a == "--tg") { if (!parse_dims(next(), tg)) { fprintf(stderr, "bad --tg\n"); return 2; } }
        else if (a == "--warm") warm = atoi(next());
        else if (a == "--iters") iters = atoi(next());
        else if (a == "--at") {
            pending_at = (long)strtol(next(), nullptr, 10);
            if (pending_at < 0) { fprintf(stderr, "--at wants N >= 0\n"); return 2; }
        } else if (a == "--in") {
            Binding b; b.kind = Binding::In; b.path = next(); push_binding(b);
        } else if (a == "--out") {
            std::string spec = next();
            size_t colon = spec.rfind(':');
            if (colon == std::string::npos || colon == 0) { fprintf(stderr, "--out wants FILE:BYTES\n"); return 2; }
            Binding b; b.kind = Binding::Out; b.path = spec.substr(0, colon);
            b.bytes = (size_t)strtoull(spec.c_str() + colon + 1, nullptr, 10);
            if (b.bytes == 0) { fprintf(stderr, "--out BYTES must be > 0\n"); return 2; }
            push_binding(b);
        } else if (a == "--init") {
            if (binds.empty() || binds.back().kind != Binding::Out) { fprintf(stderr, "--init must follow --out\n"); return 2; }
            binds.back().init_path = next();
        } else if (a == "--ptrs") {
            std::string spec = next();
            size_t colon = spec.find(':');
            if (colon == std::string::npos || colon == 0) { fprintf(stderr, "--ptrs wants N:R0,R1,...\n"); return 2; }
            Binding b; b.kind = Binding::Ptrs;
            pending_at = (long)strtol(spec.c_str(), nullptr, 10);
            const char* p = spec.c_str() + colon + 1;
            for (;;) {
                Binding::Tok t{'r', 0, 0, 0, ""};
                char* end = nullptr;
                if (*p == 's') { t.kind = 's'; end = (char*)p + 1; }
                else if (*p == 't') {
                    t.kind = 't';
                    t.w = strtol(p + 1, &end, 10);
                    if (*end != 'x') { fprintf(stderr, "--ptrs: texture token is tWxH\n"); return 2; }
                    t.h = strtol(end + 1, &end, 10);
                    if (t.w <= 0 || t.h <= 0) { fprintf(stderr, "--ptrs: bad texture size\n"); return 2; }
                    if (*end == '@') {
                        const char* q = end + 1;
                        size_t n = strcspn(q, ",");
                        t.path.assign(q, n);
                        end = (char*)q + n;
                    }
                } else {
                    if (*p == 'r') p++;
                    t.ord = strtol(p, &end, 10);
                    if (end == p || t.ord < 0) { fprintf(stderr, "--ptrs: bad resource ordinal\n"); return 2; }
                }
                b.toks.push_back(t);
                if (*end == '\0') break;
                if (*end != ',') { fprintf(stderr, "--ptrs: bad list\n"); return 2; }
                p = end + 1;
            }
            push_binding(b);
        } else if (a == "--u32") {
            Binding b; b.kind = Binding::U32; b.value = (uint32_t)strtoul(next(), nullptr, 0); push_binding(b);
        } else {
            fprintf(stderr, "unknown argument: %s\n", a.c_str());
            return usage();
        }
    }
    if (src.empty() == lib_path.empty()) { fprintf(stderr, "give exactly one of --src or --lib\n"); return usage(); }
    if (kernel.empty() || grid.width == 0) { fprintf(stderr, "--kernel and --grid are required\n"); return usage(); }
    if (iters < 1 || warm < 0) { fprintf(stderr, "need --iters >= 1 and --warm >= 0\n"); return 2; }

    id<MTLDevice> dev = MTLCreateSystemDefaultDevice();
    if (!dev) { fprintf(stderr, "no Metal device\n"); return 2; }
    id<MTLCommandQueue> queue = [dev newCommandQueue];  // the ONE queue for this process
    if (!queue) { fprintf(stderr, "could not create command queue\n"); return 2; }

    // Compile / load library.
    NSError* err = nil;
    id<MTLLibrary> library = nil;
    Clock::time_point c0 = Clock::now();
    if (!src.empty()) {
        NSString* text = [NSString stringWithContentsOfFile:[NSString stringWithUTF8String:src.c_str()]
                                                   encoding:NSUTF8StringEncoding error:&err];
        if (!text) { fprintf(stderr, "cannot read %s: %s\n", src.c_str(), [[err description] UTF8String]); return 2; }
        library = [dev newLibraryWithSource:text options:nil error:&err];
    } else {
        NSURL* url = [NSURL fileURLWithPath:[NSString stringWithUTF8String:lib_path.c_str()]];
        library = [dev newLibraryWithURL:url error:&err];
    }
    if (!library) { fprintf(stderr, "library load failed: %s\n", [[err description] UTF8String]); return 2; }
    double compile_ms = ms_between(c0, Clock::now());

    id<MTLFunction> fn = [library newFunctionWithName:[NSString stringWithUTF8String:kernel.c_str()]];
    if (!fn) { fprintf(stderr, "kernel '%s' not found\n", kernel.c_str()); return 2; }
    id<MTLComputePipelineState> pso = [dev newComputePipelineStateWithFunction:fn error:&err];
    if (!pso) { fprintf(stderr, "pipeline failed: %s\n", [[err description] UTF8String]); return 2; }

    if (tg.width == 0) {
        NSUInteger w = std::min<NSUInteger>(pso.maxTotalThreadsPerThreadgroup, grid.width);
        tg = MTLSizeMake(std::max<NSUInteger>(w, 1), 1, 1);
    }

    // Shared-storage buffers.
    std::vector<id<MTLBuffer>> res_bufs;  // In/Out resources in list order (for --ptrs)
    for (size_t bi = 0; bi < binds.size(); bi++) {
        Binding& b = binds[bi];
        if (b.kind == Binding::U32 || b.kind == Binding::Ptrs) continue;
        size_t bytes = 0;
        std::vector<uint8_t> data;
        if (b.kind == Binding::In) {
            if (!read_file(b.path, data) || data.empty()) { fprintf(stderr, "cannot read input %s\n", b.path.c_str()); return 2; }
            bytes = data.size();
        } else {
            bytes = b.bytes;
        }
        b.buf = [dev newBufferWithLength:bytes options:MTLResourceStorageModeShared];
        if (!b.buf) { fprintf(stderr, "buffer alloc failed (%zu bytes)\n", bytes); return 2; }
        if (b.kind == Binding::In) memcpy(b.buf.contents, data.data(), bytes);
        else if (!b.init_path.empty()) {
            std::vector<uint8_t> init;
            if (!read_file(b.init_path, init) || init.size() != bytes) {
                fprintf(stderr, "--init %s: size must be %zu bytes\n", b.init_path.c_str(), bytes);
                return 2;
            }
            memcpy(b.buf.contents, init.data(), bytes);
        } else memset(b.buf.contents, 0, bytes);
        res_bufs.push_back(b.buf);
    }

    struct TexDump { id<MTLTexture> tex; std::string path; long w, h; };
    std::vector<TexDump> tex_dumps;
    // Every resident object (buffers and textures) for useResource.
    std::vector<id<MTLResource>> resources;
    for (id<MTLBuffer> rb : res_bufs) resources.push_back(rb);

    // Argument buffers: slot k is built from token k (see --ptrs).
    for (Binding& b : binds) {
        if (b.kind != Binding::Ptrs) continue;
        size_t bytes = 8 * b.toks.size();
        b.buf = [dev newBufferWithLength:bytes options:MTLResourceStorageModeShared];
        if (!b.buf) { fprintf(stderr, "buffer alloc failed (%zu bytes)\n", bytes); return 2; }
        uint64_t* slots = (uint64_t*)b.buf.contents;
        for (size_t k = 0; k < b.toks.size(); k++) {
            const Binding::Tok& t = b.toks[k];
            if (t.kind == 'r') {
                if (t.ord >= (long)res_bufs.size()) {
                    fprintf(stderr, "--ptrs: resource ordinal %ld out of range (have %zu)\n", t.ord, res_bufs.size());
                    return 2;
                }
                slots[k] = (uint64_t)res_bufs[t.ord].gpuAddress;
            } else if (t.kind == 't') {
                MTLTextureDescriptor* td = [MTLTextureDescriptor texture2DDescriptorWithPixelFormat:MTLPixelFormatRGBA32Float
                                                                                              width:(NSUInteger)t.w
                                                                                             height:(NSUInteger)t.h
                                                                                          mipmapped:NO];
                td.usage = MTLTextureUsageShaderRead | MTLTextureUsageShaderWrite;
                td.storageMode = MTLStorageModeShared;
                id<MTLTexture> tex = [dev newTextureWithDescriptor:td];
                if (!tex) { fprintf(stderr, "texture alloc failed\n"); return 2; }
                // Deterministic in-range contents: small non-negative floats.
                std::vector<float> px((size_t)t.w * t.h * 4);
                for (size_t q = 0; q < px.size(); q++) px[q] = (float)((q * 2654435761u) % 997) / 997.0f;
                [tex replaceRegion:MTLRegionMake2D(0, 0, (NSUInteger)t.w, (NSUInteger)t.h)
                       mipmapLevel:0 withBytes:px.data() bytesPerRow:(NSUInteger)t.w * 16];
                resources.push_back(tex);
                if (!t.path.empty()) tex_dumps.push_back(TexDump{tex, t.path, t.w, t.h});
                slots[k] = (uint64_t)tex.gpuResourceID._impl;
            } else {  // 's'
                MTLSamplerDescriptor* sd = [[MTLSamplerDescriptor alloc] init];
                sd.minFilter = MTLSamplerMinMagFilterNearest;
                sd.magFilter = MTLSamplerMinMagFilterNearest;
                id<MTLSamplerState> samp = [dev newSamplerStateWithDescriptor:sd];
                if (!samp) { fprintf(stderr, "sampler alloc failed\n"); return 2; }
                slots[k] = (uint64_t)samp.gpuResourceID._impl;
            }
        }
        printf("PTRS index=%lu slots=%zu\n", (unsigned long)b.index, b.toks.size());
    }

    printf("DEVICE name=\"%s\" queue=1 compile_ms=%.3f kernel=%s grid=%lux%lux%lu tg=%lux%lux%lu\n",
           [[dev name] UTF8String], compile_ms, kernel.c_str(),
           (unsigned long)grid.width, (unsigned long)grid.height, (unsigned long)grid.depth,
           (unsigned long)tg.width, (unsigned long)tg.height, (unsigned long)tg.depth);

    for (int i = 0; i < warm; i++) {
        if (!run_once(queue, pso, binds, resources, grid, tg).ok) return 1;
    }
    std::vector<double> cpu, gpu, wall;
    for (int i = 0; i < iters; i++) {
        RunResult r = run_once(queue, pso, binds, resources, grid, tg);
        if (!r.ok) return 1;
        cpu.push_back(r.cpu_encode_ms);
        gpu.push_back(r.gpu_ms);
        wall.push_back(r.wall_ms);
    }
    printf("TIMING warm=%d iters=%d encoders_per_iter=1 "
           "cpu_encode_ms_p50=%.4f cpu_encode_ms_p95=%.4f "
           "gpu_ms_p50=%.4f gpu_ms_p95=%.4f "
           "wall_ms_p50=%.4f wall_ms_p95=%.4f\n",
           warm, iters,
           percentile(cpu, 0.50), percentile(cpu, 0.95),
           percentile(gpu, 0.50), percentile(gpu, 0.95),
           percentile(wall, 0.50), percentile(wall, 0.95));

    // Dump outputs (last measured iteration; GPU work has completed).
    int rc = 0;
    for (const TexDump& d : tex_dumps) {
        size_t bytes = (size_t)d.w * d.h * 16;
        std::vector<uint8_t> px(bytes);
        [d.tex getBytes:px.data() bytesPerRow:(NSUInteger)d.w * 16
             fromRegion:MTLRegionMake2D(0, 0, (NSUInteger)d.w, (NSUInteger)d.h) mipmapLevel:0];
        if (!write_file(d.path, px.data(), bytes)) { fprintf(stderr, "cannot write %s\n", d.path.c_str()); rc = 2; }
        printf("CRC32 %s 0x%08x bytes=%zu\n", d.path.c_str(), crc32_bytes(px.data(), bytes), bytes);
    }
    for (const Binding& b : binds) {
        if (b.kind != Binding::Out) continue;
        const uint8_t* p = (const uint8_t*)b.buf.contents;
        uint32_t crc = crc32_bytes(p, b.bytes);
        if (!write_file(b.path, p, b.bytes)) { fprintf(stderr, "cannot write %s\n", b.path.c_str()); rc = 2; }
        printf("CRC32 %s 0x%08x bytes=%zu\n", b.path.c_str(), crc, b.bytes);
    }
    return rc;
}

}  // namespace

int main(int argc, char** argv) {
    @autoreleasepool {
        std::string actual, expected, type = "f32";
        double tol = 1e-5;
        bool compare = false;
        for (int i = 1; i < argc; i++) {
            std::string a = argv[i];
            if (a == "--compare" && i + 2 < argc) {
                compare = true;
                actual = argv[++i];
                expected = argv[++i];
            } else if (a == "--type" && i + 1 < argc) {
                type = argv[++i];
            } else if (a == "--tol" && i + 1 < argc) {
                tol = strtod(argv[++i], nullptr);
            }
        }
        if (compare) return run_compare(actual, expected, type, tol);
        return run_replay(argc, argv);
    }
}
