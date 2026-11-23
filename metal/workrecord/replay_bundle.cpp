// replay_bundle.cpp - versioned binary (de)serializer for ReplayBundle. See replay_bundle.h.
#include "replay_bundle.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <utility>

namespace workrecord {
namespace {

constexpr uint8_t kMagic[4] = {'U', 'B', 'R', 'B'};
constexpr size_t kTrailerBytes = 4;

[[noreturn]] void fatal(const char* what, uint64_t value) {
  std::fprintf(stderr, "workrecord FATAL: %s (value=%llu)\n", what,
               static_cast<unsigned long long>(value));
  std::abort();
}

// v1 encodes only the ops whose payloads the schema defines.
bool op_is_encodable(WorkOp op) { return op == WorkOp::Draw || op == WorkOp::ReadbackReq; }

class Writer {
 public:
  void u8(uint8_t v) { buf_.push_back(v); }
  void u16(uint16_t v) { le(v, 2); }
  void u32(uint32_t v) { le(v, 4); }
  void u64(uint64_t v) { le(v, 8); }
  void raw(const uint8_t* p, size_t n) { buf_.insert(buf_.end(), p, p + n); }
  std::vector<uint8_t> take() { return std::move(buf_); }

 private:
  void le(uint64_t v, int n) {
    for (int i = 0; i < n; ++i) buf_.push_back(static_cast<uint8_t>(v >> (8 * i)));
  }
  std::vector<uint8_t> buf_;
};

// Bounds-checked reader. An overrun latches ok_ to false and yields zeros.
class Reader {
 public:
  Reader(const uint8_t* p, size_t n) : p_(p), n_(n) {}
  bool ok() const { return ok_; }
  size_t remaining() const { return n_ - off_; }
  uint8_t u8() { return static_cast<uint8_t>(le(1)); }
  uint16_t u16() { return static_cast<uint16_t>(le(2)); }
  uint32_t u32() { return static_cast<uint32_t>(le(4)); }
  uint64_t u64() { return le(8); }
  void raw(uint8_t* dst, size_t n) {
    if (!need(n)) return;
    std::memcpy(dst, p_ + off_, n);
    off_ += n;
  }
  std::vector<uint8_t> bytes(size_t n) {
    std::vector<uint8_t> v;
    if (need(n)) {
      v.assign(p_ + off_, p_ + off_ + n);
      off_ += n;
    }
    return v;
  }

 private:
  bool need(size_t n) {
    if (!ok_ || n > n_ - off_) ok_ = false;
    return ok_;
  }
  uint64_t le(int n) {
    if (!need(static_cast<size_t>(n))) return 0;
    uint64_t v = 0;
    for (int i = 0; i < n; ++i) v |= static_cast<uint64_t>(p_[off_ + i]) << (8 * i);
    off_ += static_cast<size_t>(n);
    return v;
  }
  const uint8_t* p_;
  size_t n_;
  size_t off_ = 0;
  bool ok_ = true;
};

void put_key(Writer& w, const ImageViewKey& k) {
  w.u64(k.guest_va);
  w.u64(k.mapping_gen);
  w.u32(k.format);
  w.u32(k.width);
  w.u32(k.height);
  w.u16(k.mip_count);
  w.u16(k.layer_count);
}

ImageViewKey get_key(Reader& r) {
  ImageViewKey k;
  k.guest_va = r.u64();
  k.mapping_gen = r.u64();
  k.format = r.u32();
  k.width = r.u32();
  k.height = r.u32();
  k.mip_count = r.u16();
  k.layer_count = r.u16();
  return k;
}

void put_state(Writer& w, const DynState& s) {
  w.u32(s.viewport_w);
  w.u32(s.viewport_h);
  w.u32(s.scissor_w);
  w.u32(s.scissor_h);
  w.u8(s.cull_mode);
  w.u8(s.front_face);
  w.u8(s.depth_test);
  w.u8(s.depth_write);
  w.u8(s.stencil_test);
  w.u8(s.blend_enable);
}

DynState get_state(Reader& r) {
  DynState s;
  s.viewport_w = r.u32();
  s.viewport_h = r.u32();
  s.scissor_w = r.u32();
  s.scissor_h = r.u32();
  s.cull_mode = r.u8();
  s.front_face = r.u8();
  s.depth_test = r.u8();
  s.depth_write = r.u8();
  s.stencil_test = r.u8();
  s.blend_enable = r.u8();
  return s;
}

void put_span(Writer& w, const GuestSpanLease& s) {
  w.u64(s.guest_va);
  w.u64(s.bytes);
  w.u64(s.mapping_gen);
  w.u64(s.producer_seq);
  w.u8(s.access);
}

GuestSpanLease get_span(Reader& r) {
  GuestSpanLease s;
  s.guest_va = r.u64();
  s.bytes = r.u64();
  s.mapping_gen = r.u64();
  s.producer_seq = r.u64();
  s.access = r.u8();
  return s;
}

void put_access(Writer& w, const ImageAccess& a) {
  put_key(w, a.view);
  w.u8(a.access);
}

ImageAccess get_access(Reader& r) {
  ImageAccess a;
  a.view = get_key(r);
  a.access = r.u8();
  return a;
}

void put_record(Writer& w, const WorkRecord& rec) {
  const WorkOp op = rec.hdr.op;
  const uint64_t op_val = static_cast<uint64_t>(op);
  if (!op_is_encodable(op)) fatal("serialize: WorkOp not encodable in bundle v1", op_val);
  w.u64(rec.hdr.work_seq);
  w.u32(rec.hdr.frame_gen);
  w.u16(rec.hdr.queue_id);
  w.u16(static_cast<uint16_t>(op));

  if (op == WorkOp::Draw) {
    const auto* d = std::get_if<DrawPayload>(&rec.payload);
    if (!d) fatal("serialize: payload does not match Draw", op_val);
    if (d->bufs.size() > UINT16_MAX || d->imgs.size() > UINT16_MAX)
      fatal("serialize: too many spans or images for one draw", op_val);
    w.u64(d->vs_hash);
    w.u64(d->ps_hash);
    w.u8(d->rt_mask);
    for (const auto& k : d->cb) put_key(w, k);
    put_key(w, d->db);
    put_state(w, d->state);
    w.u16(static_cast<uint16_t>(d->bufs.size()));
    w.u16(static_cast<uint16_t>(d->imgs.size()));
    for (const auto& s : d->bufs) put_span(w, s);
    for (const auto& a : d->imgs) put_access(w, a);
  } else {
    const auto* q = std::get_if<ReadbackReq>(&rec.payload);
    if (!q) fatal("serialize: payload does not match ReadbackReq", op_val);
    w.u64(q->guest_va);
    w.u32(q->bytes);
    w.u64(q->producer_seq);
    w.u64(q->eop_label_va);
    w.u64(q->eop_val);
  }
}

bool get_record(Reader& r, WorkRecord* out) {
  out->hdr.work_seq = r.u64();
  out->hdr.frame_gen = r.u32();
  out->hdr.queue_id = r.u16();
  const uint16_t op_raw = r.u16();
  if (!r.ok()) return false;

  // Never skip an unknown packet: the rest of the stream cannot be parsed after it.
  const WorkOp op = static_cast<WorkOp>(op_raw);
  if (!op_is_encodable(op))
    fatal("unknown or unsupported WorkOp packet in bundle (v1 encodes Draw, ReadbackReq)", op_raw);
  out->hdr.op = op;

  if (op == WorkOp::Draw) {
    DrawPayload d;
    d.vs_hash = r.u64();
    d.ps_hash = r.u64();
    d.rt_mask = r.u8();
    for (auto& k : d.cb) k = get_key(r);
    d.db = get_key(r);
    d.state = get_state(r);
    const uint16_t nbufs = r.u16();
    const uint16_t nimgs = r.u16();
    for (uint16_t i = 0; i < nbufs && r.ok(); ++i) d.bufs.push_back(get_span(r));
    for (uint16_t i = 0; i < nimgs && r.ok(); ++i) d.imgs.push_back(get_access(r));
    out->payload = std::move(d);
  } else {
    ReadbackReq q;
    q.guest_va = r.u64();
    q.bytes = r.u32();
    q.producer_seq = r.u64();
    q.eop_label_va = r.u64();
    q.eop_val = r.u64();
    out->payload = q;
  }
  return r.ok();
}

}  // namespace

uint32_t crc32(const uint8_t* data, size_t size) {
  uint32_t crc = 0xFFFFFFFFu;
  for (size_t i = 0; i < size; ++i) {
    crc ^= data[i];
    for (int k = 0; k < 8; ++k) crc = (crc >> 1) ^ (0xEDB88320u & (0u - (crc & 1u)));
  }
  return ~crc;
}

std::vector<uint8_t> serialize_bundle(const ReplayBundle& bundle) {
  Writer w;
  w.raw(kMagic, sizeof kMagic);
  w.u32(kBundleVersion);
  w.u32(static_cast<uint32_t>(bundle.records.size()));
  w.u32(static_cast<uint32_t>(bundle.pages.size()));
  w.u32(static_cast<uint32_t>(bundle.passes.size()));
  for (const auto& rec : bundle.records) put_record(w, rec);
  for (const auto& p : bundle.pages) {
    w.u64(p.guest_va);
    w.u64(p.bytes.size());
    w.raw(p.bytes.data(), p.bytes.size());
  }
  for (const auto& e : bundle.passes) {
    w.u32(e.pass_id);
    w.u32(e.crc32);
  }
  std::vector<uint8_t> out = w.take();
  const uint32_t crc = crc32(out.data(), out.size());
  for (size_t i = 0; i < kTrailerBytes; ++i) out.push_back(static_cast<uint8_t>(crc >> (8 * i)));
  return out;
}

bool deserialize_bundle(const uint8_t* data, size_t size, ReplayBundle* out, std::string* err) {
  auto fail = [err](const char* msg) {
    if (err) *err = msg;
    return false;
  };
  constexpr size_t kMinSize = 4 + 4 + 4 * 3 + kTrailerBytes;
  if (size < kMinSize) return fail("bundle too short");

  // Verify integrity before parsing anything, so a corrupted op byte is reported as a CRC error.
  const size_t body = size - kTrailerBytes;
  Reader trailer(data + body, kTrailerBytes);
  if (trailer.u32() != crc32(data, body)) return fail("CRC mismatch: bundle is corrupted");

  Reader r(data, body);
  uint8_t magic[4] = {};
  r.raw(magic, sizeof magic);
  if (std::memcmp(magic, kMagic, sizeof kMagic) != 0) return fail("bad magic");
  if (r.u32() != kBundleVersion) return fail("unsupported bundle version");
  const uint32_t nrec = r.u32();
  const uint32_t npage = r.u32();
  const uint32_t npass = r.u32();

  out->records.clear();
  out->pages.clear();
  out->passes.clear();
  for (uint32_t i = 0; i < nrec; ++i) {
    WorkRecord rec;
    if (!get_record(r, &rec)) return fail("truncated or malformed record");
    out->records.push_back(std::move(rec));
  }
  for (uint32_t i = 0; i < npage; ++i) {
    GuestPageSnapshot p;
    p.guest_va = r.u64();
    const uint64_t len = r.u64();
    if (!r.ok() || len > r.remaining()) return fail("truncated page snapshot");
    p.bytes = r.bytes(static_cast<size_t>(len));
    out->pages.push_back(std::move(p));
  }
  for (uint32_t i = 0; i < npass; ++i) {
    ExpectedPassCrc e;
    e.pass_id = r.u32();
    e.crc32 = r.u32();
    out->passes.push_back(e);
  }
  if (!r.ok() || r.remaining() != 0) return fail("truncated or trailing bytes in bundle");
  return true;
}

}  // namespace workrecord
