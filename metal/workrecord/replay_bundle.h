// replay_bundle.h - versioned binary container for a frozen replay capture.
// A bundle holds the WorkRecord stream, initial guest page snapshots, and the
// expected CRC32 per pass (RFC rev3 section 03).
//
// Wire format v1 (little-endian):
//   magic "UBRB" | u32 version | u32 record_count | u32 page_count | u32 pass_count
//   records:  u64 work_seq, u32 frame_gen, u16 queue_id, u16 op, payload
//     Every payload starts with the op-specific fields shown in work_record.h. Shared blocks:
//       StageRecord   u8 present, u64 pgm_hash, u64 pgm_address, u32 user_data[16]
//       ImageViewKey  6 x u64, 5 x u32, 9 x u8, u8 dst_sel[4], u8 base/last_level,
//                     u16 base/last_array, u16 min_lod, u8 flags
//       ColorTarget   ImageViewKey, u8 bound, u8 export_format, u8 num_conversion, u8 swizzle[4]
//       DrawCall      u8 is_indexed, u8 index_size, u32 index_offset, u64 index_va,
//                     u32 num_indices, num_instances, draw_initiator, max_index_size
//       DynState      viewports[16] (8 f32 + scissor), screen/window/generic scissor,
//                     window offset, raw control words and floats (work_record.h)
//       Resources     u16 num_bufs, u16 num_imgs, GuestSpanLease[], ImageAccess[]
//     Draw:               StageRecord[6], u32 patch_control_points, u8 mrt_mask, u8 num_samples,
//                         ColorTarget[8], u8 db_bound, ImageViewKey db, DrawCall, DynState, Resources
//     DrawIndirect:       Draw payload, u64 args_va, u64 count_va, u32 stride, u32 max_count,
//                         u16 vertex_sgpr_offset, u32 instance_sgpr_offset
//     Dispatch:           StageRecord, u32 dispatch_initiator, Resources, u32 dim_x, dim_y, dim_z
//     DispatchIndirect:   StageRecord, u32 dispatch_initiator, Resources, u64 args_va, u32 args_size
//     CopyBuffer:         u64 src_va, u64 dst_va, u32 num_bytes, u8 src_gds, u8 dst_gds
//     FillBuffer:         u64 dst_va, u32 num_bytes, u32 value, u8 is_gds
//     ReadbackReq:        u64 guest_va, u32 bytes, u64 producer_seq, u64 eop_label_va, u64 eop_val
//     EopPublish:         u64 label_va, u64 data, u8 data_sel, u8 int_sel, u8 event_type, u8 event_index
//     Flip:               u32 vo_handle, u32 buf_idx, u32 flip_mode, i64 flip_arg,
//                         u64 label_va, u32 label_value
//   pages:    u64 guest_va, u64 length, bytes
//   passes:   u32 pass_id, u32 crc32
//   trailer:  u32 crc32 of every byte before the trailer
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "work_record.h"

namespace workrecord {

constexpr uint32_t kBundleVersion = 1;

struct GuestPageSnapshot {
  uint64_t guest_va = 0;
  std::vector<uint8_t> bytes;
};

struct ExpectedPassCrc {
  uint32_t pass_id = 0;
  uint32_t crc32 = 0;
};

struct ReplayBundle {
  std::vector<WorkRecord> records;
  std::vector<GuestPageSnapshot> pages;
  std::vector<ExpectedPassCrc> passes;
};

// IEEE 802.3 CRC32 (reflected, poly 0xEDB88320).
uint32_t crc32(const uint8_t* data, size_t size);

// Aborts (never drops) if a record uses an op that v1 cannot encode.
std::vector<uint8_t> serialize_bundle(const ReplayBundle& bundle);

// Returns false and sets *err on truncation, bad magic, unsupported version, or CRC mismatch.
// Aborts on an unknown or unsupported WorkOp packet, because the stream cannot be skipped safely.
bool deserialize_bundle(const uint8_t* data, size_t size, ReplayBundle* out, std::string* err);

}  // namespace workrecord
