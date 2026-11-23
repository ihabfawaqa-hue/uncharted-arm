// work_record.h - typed WorkRecord schema for the Liverpool -> backend seam.
// RFC rev3 section 03 (G0/G1 contract). Header-only, C++17.
//
// Field order here documents the schema only. replay_bundle.cpp serializes
// every field explicitly, so no struct layout or padding ever reaches disk.
#pragma once

#include <cstdint>
#include <variant>
#include <vector>

namespace workrecord {

enum class WorkOp : uint16_t {
  Draw = 0,
  DrawIndirect,
  Dispatch,
  DispatchIndirect,
  CopyBuffer,
  FillBuffer,
  ReadbackReq,
  EopPublish,
  Flip,
};

struct WorkRecordHeader {
  uint64_t work_seq = 0;  // monotonic, one ordered queue for the first live backend
  uint32_t frame_gen = 0;
  uint16_t queue_id = 0;
  WorkOp op = WorkOp::Draw;
};

// Access bit flags, shared by GuestSpanLease and ImageAccess.
constexpr uint8_t kAccessRead = 1u << 0;
constexpr uint8_t kAccessWrite = 1u << 1;

// Identity of one image view. mapping_gen makes a stale view detectable after remap/unmap.
struct ImageViewKey {
  uint64_t guest_va = 0;
  uint64_t mapping_gen = 0;
  uint32_t format = 0;  // Liverpool format enum; the adapter maps it to a backend format
  uint32_t width = 0;
  uint32_t height = 0;
  uint16_t mip_count = 1;
  uint16_t layer_count = 1;
};

// Dynamic state captured at record time. Fields are open for extension (RFC leaves them unspecified).
struct DynState {
  uint32_t viewport_w = 0, viewport_h = 0;
  uint32_t scissor_w = 0, scissor_h = 0;
  uint8_t cull_mode = 0;
  uint8_t front_face = 0;
  uint8_t depth_test = 0;
  uint8_t depth_write = 0;
  uint8_t stencil_test = 0;
  uint8_t blend_enable = 0;
};

// Guest byte span that must stay mapped and host-visible while the record is in flight.
struct GuestSpanLease {
  uint64_t guest_va = 0;
  uint64_t bytes = 0;
  uint64_t mapping_gen = 0;
  uint64_t producer_seq = 0;  // work_seq of the last GPU writer of this span (0 = none)
  uint8_t access = kAccessRead;
};

struct ImageAccess {
  ImageViewKey view;
  uint8_t access = kAccessRead;
};

// Draw/dispatch payload. On the wire, num_bufs and num_imgs are bufs.size() and imgs.size().
struct DrawPayload {
  uint64_t vs_hash = 0;
  uint64_t ps_hash = 0;
  uint8_t rt_mask = 0;
  ImageViewKey cb[8];
  ImageViewKey db;
  DynState state;
  std::vector<GuestSpanLease> bufs;
  std::vector<ImageAccess> imgs;
};

// Explicit readback / EOP request. Copies guest bytes once producer_seq has landed,
// then publishes eop_val to eop_label_va.
struct ReadbackReq {
  uint64_t guest_va = 0;
  uint32_t bytes = 0;
  uint64_t producer_seq = 0;
  uint64_t eop_label_va = 0;
  uint64_t eop_val = 0;
};

// Pin counter per mapped span (RFC 04: MappingLease{refcount, last_tick}).
struct MappingLease {
  uint32_t refcount = 0;
  uint64_t last_tick = 0;
};

// Payload must match hdr.op. The serializer checks this and aborts on a mismatch.
// monostate is used by ops that have no payload defined in this schema version.
using WorkPayload = std::variant<std::monostate, DrawPayload, ReadbackReq>;

struct WorkRecord {
  WorkRecordHeader hdr;
  WorkPayload payload;
};

}  // namespace workrecord
