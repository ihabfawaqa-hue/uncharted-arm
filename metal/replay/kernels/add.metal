// Self-test kernel for the G1 replay harness: out[i] = a[i] + b[i] for i < n.
#include <metal_stdlib>
using namespace metal;

kernel void buf_add(device const float* a   [[buffer(0)]],
                    device const float* b   [[buffer(1)]],
                    device float*       out [[buffer(2)]],
                    constant uint&      n   [[buffer(3)]],
                    uint                gid [[thread_position_in_grid]])
{
    if (gid < n) {
        out[gid] = a[gid] + b[gid];
    }
}
