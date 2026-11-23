// replay_bundle.h - versioned binary container for a frozen replay capture.
// A bundle holds the WorkRecord stream, initial guest page snapshots, and the
// expected CRC32 per pass (RFC rev3 section 03).
//
// Wire format v1 (little-endian):
//   magic "UBRB" | u32 version | u32 record_count | u32 page_count | u32 pass_count
//   records:  u64 work_seq, u32 frame_gen, u16 queue_id, u16 op, payload
//             Draw:        u64 vs_hash, u64 ps_hash, u8 rt_mask, ImageViewKey cb[8], ImageViewKey db,
//                          DynState, u16 num_bufs, u16 num_imgs, GuestSpanLease[], ImageAccess[]
//             ReadbackReq: u64 guest_va, u32 bytes, u64 producer_seq, u64 eop_label_va, u64 eop_val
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
