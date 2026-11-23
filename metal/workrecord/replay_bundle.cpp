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

// v1 encodes every op in WorkOp. An out-of-range value is not encodable.
bool op_is_encodable(WorkOp op) {
  return static_cast<uint16_t>(op) <= static_cast<uint16_t>(WorkOp::Flip);
}

class Writer {
 public:
  void u8(uint8_t v) { buf_.push_back(v); }
  void u16(uint16_t v) { le(v, 2); }
  void u32(uint32_t v) { le(v, 4); }
  void u64(uint64_t v) { le(v, 8); }
  void i16(int16_t v) { u16(static_cast<uint16_t>(v)); }
  void i64(int64_t v) { u64(static_cast<uint64_t>(v)); }
  void f32(float v) {
    uint32_t bits;
    std::memcpy(&bits, &v, sizeof bits);
    u32(bits);
  }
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
  int16_t i16() { return static_cast<int16_t>(u16()); }
  int64_t i64() { return static_cast<int64_t>(u64()); }
  float f32() {
    const uint32_t bits = u32();
    float v;
    std::memcpy(&v, &bits, sizeof v);
    return v;
  }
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

// ---- small helpers -------------------------------------------------------------------------

template <size_t N>
void put_u8s(Writer& w, const std::array<uint8_t, N>& a) {
  for (uint8_t v : a) w.u8(v);
}
template <size_t N>
void get_u8s(Reader& r, std::array<uint8_t, N>& a) {
  for (auto& v : a) v = r.u8();
}

void put_rect(Writer& w, const ScissorRect& s) {
  w.i16(s.tl_x);
  w.i16(s.tl_y);
  w.i16(s.br_x);
  w.i16(s.br_y);
}
ScissorRect get_rect(Reader& r) {
  ScissorRect s;
  s.tl_x = r.i16();
  s.tl_y = r.i16();
  s.br_x = r.i16();
  s.br_y = r.i16();
  return s;
}

// ---- ImageViewKey / ImageAccess / GuestSpanLease -------------------------------------------

void put_key(Writer& w, const ImageViewKey& k) {
  w.u64(k.guest_va);
  w.u64(k.mapping_gen);
  w.u64(k.cmask_va);
  w.u64(k.fmask_va);
  w.u64(k.htile_va);
  w.u64(k.stencil_va);
  w.u32(k.width);
  w.u32(k.height);
  w.u32(k.depth);
  w.u32(k.pitch);
  w.u32(k.slice_tile_max);
  w.u8(k.binding);
  w.u8(k.data_format);
  w.u8(k.num_format);
  w.u8(k.num_samples_log2);
  w.u8(k.tile_mode);
  w.u8(k.image_type);
  w.u8(k.comp_swap);
  w.u8(k.z_format);
  w.u8(k.stencil_format);
  put_u8s(w, k.dst_sel);
  w.u8(k.base_level);
  w.u8(k.last_level);
  w.u16(k.base_array);
  w.u16(k.last_array);
  w.u16(k.min_lod);
  w.u8(k.flags);
}

ImageViewKey get_key(Reader& r) {
  ImageViewKey k;
  k.guest_va = r.u64();
  k.mapping_gen = r.u64();
  k.cmask_va = r.u64();
  k.fmask_va = r.u64();
  k.htile_va = r.u64();
  k.stencil_va = r.u64();
  k.width = r.u32();
  k.height = r.u32();
  k.depth = r.u32();
  k.pitch = r.u32();
  k.slice_tile_max = r.u32();
  k.binding = r.u8();
  k.data_format = r.u8();
  k.num_format = r.u8();
  k.num_samples_log2 = r.u8();
  k.tile_mode = r.u8();
  k.image_type = r.u8();
  k.comp_swap = r.u8();
  k.z_format = r.u8();
  k.stencil_format = r.u8();
  get_u8s(r, k.dst_sel);
  k.base_level = r.u8();
  k.last_level = r.u8();
  k.base_array = r.u16();
  k.last_array = r.u16();
  k.min_lod = r.u16();
  k.flags = r.u8();
  return k;
}

void put_access(Writer& w, const ImageAccess& a) {
  put_key(w, a.view);
  w.u8(a.access);
  w.u8(a.stage);
  w.u16(a.slot);
}

ImageAccess get_access(Reader& r) {
  ImageAccess a;
  a.view = get_key(r);
  a.access = r.u8();
  a.stage = r.u8();
  a.slot = r.u16();
  return a;
}

void put_span(Writer& w, const GuestSpanLease& s) {
  w.u64(s.guest_va);
  w.u64(s.bytes);
  w.u64(s.mapping_gen);
  w.u64(s.producer_seq);
  w.u32(s.stride);
  w.u32(s.num_records);
  w.u8(s.access);
  put_u8s(w, s.dst_sel);
  w.u8(s.data_format);
  w.u8(s.num_format);
  w.u8(s.is_formatted);
  w.u8(s.stage);
  w.u16(s.slot);
}

GuestSpanLease get_span(Reader& r) {
  GuestSpanLease s;
  s.guest_va = r.u64();
  s.bytes = r.u64();
  s.mapping_gen = r.u64();
  s.producer_seq = r.u64();
  s.stride = r.u32();
  s.num_records = r.u32();
  s.access = r.u8();
  get_u8s(r, s.dst_sel);
  s.data_format = r.u8();
  s.num_format = r.u8();
  s.is_formatted = r.u8();
  s.stage = r.u8();
  s.slot = r.u16();
  return s;
}

// ---- DynState and draw call ----------------------------------------------------------------

void put_state(Writer& w, const DynState& s) {
  for (const auto& vp : s.viewports) {
    w.f32(vp.xscale);
    w.f32(vp.xoffset);
    w.f32(vp.yscale);
    w.f32(vp.yoffset);
    w.f32(vp.zscale);
    w.f32(vp.zoffset);
    w.f32(vp.zmin);
    w.f32(vp.zmax);
    put_rect(w, vp.scissor);
  }
  put_rect(w, s.screen_scissor);
  put_rect(w, s.window_scissor);
  put_rect(w, s.generic_scissor);
  w.i16(s.window_offset_x);
  w.i16(s.window_offset_y);
  w.u8(s.window_offset_disable);
  w.u32(s.viewport_control);
  w.u32(s.clipper_control);
  w.u32(s.polygon_control);
  w.f32(s.poly_depth_bias);
  w.f32(s.poly_front_scale);
  w.f32(s.poly_front_offset);
  w.f32(s.poly_back_scale);
  w.f32(s.poly_back_offset);
  w.u32(s.line_control);
  w.u32(s.primitive_type);
  w.u32(s.index_buffer_type);
  w.u32(s.enable_primitive_restart);
  w.u32(s.primitive_restart_index);
  w.u32(s.stage_enable);
  w.u32(s.vgt_strmout_config);
  w.u32(s.depth_control);
  w.u32(s.stencil_control);
  w.u32(s.stencil_ref_front);
  w.u32(s.stencil_ref_back);
  w.u32(s.depth_render_control);
  w.u32(s.depth_render_override);
  w.f32(s.depth_bounds_min);
  w.f32(s.depth_bounds_max);
  for (uint32_t v : s.blend_control) w.u32(v);
  for (float v : s.blend_constants) w.f32(v);
  w.u32(s.color_control);
  w.u32(s.color_target_mask);
  w.u32(s.color_shader_mask);
}

DynState get_state(Reader& r) {
  DynState s;
  for (auto& vp : s.viewports) {
    vp.xscale = r.f32();
    vp.xoffset = r.f32();
    vp.yscale = r.f32();
    vp.yoffset = r.f32();
    vp.zscale = r.f32();
    vp.zoffset = r.f32();
    vp.zmin = r.f32();
    vp.zmax = r.f32();
    vp.scissor = get_rect(r);
  }
  s.screen_scissor = get_rect(r);
  s.window_scissor = get_rect(r);
  s.generic_scissor = get_rect(r);
  s.window_offset_x = r.i16();
  s.window_offset_y = r.i16();
  s.window_offset_disable = r.u8();
  s.viewport_control = r.u32();
  s.clipper_control = r.u32();
  s.polygon_control = r.u32();
  s.poly_depth_bias = r.f32();
  s.poly_front_scale = r.f32();
  s.poly_front_offset = r.f32();
  s.poly_back_scale = r.f32();
  s.poly_back_offset = r.f32();
  s.line_control = r.u32();
  s.primitive_type = r.u32();
  s.index_buffer_type = r.u32();
  s.enable_primitive_restart = r.u32();
  s.primitive_restart_index = r.u32();
  s.stage_enable = r.u32();
  s.vgt_strmout_config = r.u32();
  s.depth_control = r.u32();
  s.stencil_control = r.u32();
  s.stencil_ref_front = r.u32();
  s.stencil_ref_back = r.u32();
  s.depth_render_control = r.u32();
  s.depth_render_override = r.u32();
  s.depth_bounds_min = r.f32();
  s.depth_bounds_max = r.f32();
  for (auto& v : s.blend_control) v = r.u32();
  for (auto& v : s.blend_constants) v = r.f32();
  s.color_control = r.u32();
  s.color_target_mask = r.u32();
  s.color_shader_mask = r.u32();
  return s;
}

void put_call(Writer& w, const DrawCall& c) {
  w.u8(c.is_indexed);
  w.u8(c.index_size);
  w.u32(c.index_offset);
  w.u64(c.index_va);
  w.u32(c.num_indices);
  w.u32(c.num_instances);
  w.u32(c.draw_initiator);
  w.u32(c.max_index_size);
}

DrawCall get_call(Reader& r) {
  DrawCall c;
  c.is_indexed = r.u8();
  c.index_size = r.u8();
  c.index_offset = r.u32();
  c.index_va = r.u64();
  c.num_indices = r.u32();
  c.num_instances = r.u32();
  c.draw_initiator = r.u32();
  c.max_index_size = r.u32();
  return c;
}

// ---- stages, color targets, draw and compute payloads --------------------------------------

void put_stage(Writer& w, const StageRecord& s) {
  w.u8(s.present);
  w.u64(s.pgm_hash);
  w.u64(s.pgm_address);
  for (uint32_t v : s.user_data) w.u32(v);
}

StageRecord get_stage(Reader& r) {
  StageRecord s;
  s.present = r.u8();
  s.pgm_hash = r.u64();
  s.pgm_address = r.u64();
  for (auto& v : s.user_data) v = r.u32();
  return s;
}

void put_color(Writer& w, const ColorTarget& c) {
  put_key(w, c.view);
  w.u8(c.bound);
  w.u8(c.export_format);
  w.u8(c.num_conversion);
  put_u8s(w, c.swizzle);
}

ColorTarget get_color(Reader& r) {
  ColorTarget c;
  c.view = get_key(r);
  c.bound = r.u8();
  c.export_format = r.u8();
  c.num_conversion = r.u8();
  get_u8s(r, c.swizzle);
  return c;
}

// Counts are u16 on the wire. Larger lists cannot be encoded.
uint16_t count16(size_t n, uint64_t op_val) {
  if (n > UINT16_MAX) fatal("serialize: too many resources for one record", op_val);
  return static_cast<uint16_t>(n);
}

void put_resources(Writer& w, const std::vector<GuestSpanLease>& bufs,
                   const std::vector<ImageAccess>& imgs, uint64_t op_val) {
  w.u16(count16(bufs.size(), op_val));
  w.u16(count16(imgs.size(), op_val));
  for (const auto& s : bufs) put_span(w, s);
  for (const auto& a : imgs) put_access(w, a);
}

void get_resources(Reader& r, std::vector<GuestSpanLease>& bufs, std::vector<ImageAccess>& imgs) {
  const uint16_t nbufs = r.u16();
  const uint16_t nimgs = r.u16();
  for (uint16_t i = 0; i < nbufs && r.ok(); ++i) bufs.push_back(get_span(r));
  for (uint16_t i = 0; i < nimgs && r.ok(); ++i) imgs.push_back(get_access(r));
}

void put_draw(Writer& w, const DrawPayload& d, uint64_t op_val) {
  for (const auto& s : d.stages) put_stage(w, s);
  w.u32(d.patch_control_points);
  w.u8(d.mrt_mask);
  w.u8(d.num_samples);
  for (const auto& c : d.cb) put_color(w, c);
  w.u8(d.db_bound);
  put_key(w, d.db);
  put_call(w, d.call);
  put_state(w, d.state);
  put_resources(w, d.bufs, d.imgs, op_val);
}

DrawPayload get_draw(Reader& r) {
  DrawPayload d;
  for (auto& s : d.stages) s = get_stage(r);
  d.patch_control_points = r.u32();
  d.mrt_mask = r.u8();
  d.num_samples = r.u8();
  for (auto& c : d.cb) c = get_color(r);
  d.db_bound = r.u8();
  d.db = get_key(r);
  d.call = get_call(r);
  d.state = get_state(r);
  get_resources(r, d.bufs, d.imgs);
  return d;
}

void put_indirect(Writer& w, const IndirectArgs& a) {
  w.u64(a.args_va);
  w.u64(a.count_va);
  w.u32(a.stride);
  w.u32(a.max_count);
  w.u16(a.vertex_sgpr_offset);
  w.u32(a.instance_sgpr_offset);
}

IndirectArgs get_indirect(Reader& r) {
  IndirectArgs a;
  a.args_va = r.u64();
  a.count_va = r.u64();
  a.stride = r.u32();
  a.max_count = r.u32();
  a.vertex_sgpr_offset = r.u16();
  a.instance_sgpr_offset = r.u32();
  return a;
}

void put_compute(Writer& w, const ComputeState& c, uint64_t op_val) {
  put_stage(w, c.cs);
  w.u32(c.dispatch_initiator);
  put_resources(w, c.bufs, c.imgs, op_val);
}

ComputeState get_compute(Reader& r) {
  ComputeState c;
  c.cs = get_stage(r);
  c.dispatch_initiator = r.u32();
  get_resources(r, c.bufs, c.imgs);
  return c;
}

// ---- record encode and decode --------------------------------------------------------------

template <typename T>
const T& expect(const WorkRecord& rec) {
  const auto* p = std::get_if<T>(&rec.payload);
  if (!p) fatal("serialize: payload does not match WorkOp", static_cast<uint64_t>(rec.hdr.op));
  return *p;
}

void put_record(Writer& w, const WorkRecord& rec) {
  const WorkOp op = rec.hdr.op;
  const uint64_t op_val = static_cast<uint64_t>(op);
  if (!op_is_encodable(op)) fatal("serialize: WorkOp not encodable in bundle v1", op_val);
  w.u64(rec.hdr.work_seq);
  w.u32(rec.hdr.frame_gen);
  w.u16(rec.hdr.queue_id);
  w.u16(static_cast<uint16_t>(op));

  switch (op) {
    case WorkOp::Draw:
      put_draw(w, expect<DrawPayload>(rec), op_val);
      break;
    case WorkOp::DrawIndirect: {
      const auto& d = expect<DrawIndirectPayload>(rec);
      put_draw(w, d.draw, op_val);
      put_indirect(w, d.indirect);
      break;
    }
    case WorkOp::Dispatch: {
      const auto& d = expect<DispatchPayload>(rec);
      put_compute(w, d.cs, op_val);
      w.u32(d.dim_x);
      w.u32(d.dim_y);
      w.u32(d.dim_z);
      break;
    }
    case WorkOp::DispatchIndirect: {
      const auto& d = expect<DispatchIndirectPayload>(rec);
      put_compute(w, d.cs, op_val);
      w.u64(d.args_va);
      w.u32(d.args_size);
      break;
    }
    case WorkOp::CopyBuffer: {
      const auto& c = expect<CopyBufferPayload>(rec);
      w.u64(c.src_va);
      w.u64(c.dst_va);
      w.u32(c.num_bytes);
      w.u8(c.src_gds);
      w.u8(c.dst_gds);
      break;
    }
    case WorkOp::FillBuffer: {
      const auto& f = expect<FillBufferPayload>(rec);
      w.u64(f.dst_va);
      w.u32(f.num_bytes);
      w.u32(f.value);
      w.u8(f.is_gds);
      break;
    }
    case WorkOp::ReadbackReq: {
      const auto& q = expect<ReadbackReq>(rec);
      w.u64(q.guest_va);
      w.u32(q.bytes);
      w.u64(q.producer_seq);
      w.u64(q.eop_label_va);
      w.u64(q.eop_val);
      break;
    }
    case WorkOp::EopPublish: {
      const auto& e = expect<EopPayload>(rec);
      w.u64(e.label_va);
      w.u64(e.data);
      w.u8(e.data_sel);
      w.u8(e.int_sel);
      w.u8(e.event_type);
      w.u8(e.event_index);
      break;
    }
    case WorkOp::Flip: {
      const auto& f = expect<FlipPayload>(rec);
      w.u32(f.vo_handle);
      w.u32(f.buf_idx);
      w.u32(f.flip_mode);
      w.i64(f.flip_arg);
      w.u64(f.label_va);
      w.u32(f.label_value);
      break;
    }
  }
}

// Decodes one record. Aborts on an op outside WorkOp, because the rest of the stream cannot
// be parsed after an unknown packet.
bool get_record(Reader& r, WorkRecord* out) {
  out->hdr.work_seq = r.u64();
  out->hdr.frame_gen = r.u32();
  out->hdr.queue_id = r.u16();
  const uint16_t op_raw = r.u16();
  if (!r.ok()) return false;

  const WorkOp op = static_cast<WorkOp>(op_raw);
  if (!op_is_encodable(op))
    fatal("unknown or unsupported WorkOp packet in bundle (v1 encodes all nine WorkOp values)",
          op_raw);
  out->hdr.op = op;

  switch (op) {
    case WorkOp::Draw:
      out->payload = get_draw(r);
      break;
    case WorkOp::DrawIndirect: {
      DrawIndirectPayload d;
      d.draw = get_draw(r);
      d.indirect = get_indirect(r);
      out->payload = std::move(d);
      break;
    }
    case WorkOp::Dispatch: {
      DispatchPayload d;
      d.cs = get_compute(r);
      d.dim_x = r.u32();
      d.dim_y = r.u32();
      d.dim_z = r.u32();
      out->payload = std::move(d);
      break;
    }
    case WorkOp::DispatchIndirect: {
      DispatchIndirectPayload d;
      d.cs = get_compute(r);
      d.args_va = r.u64();
      d.args_size = r.u32();
      out->payload = std::move(d);
      break;
    }
    case WorkOp::CopyBuffer: {
      CopyBufferPayload c;
      c.src_va = r.u64();
      c.dst_va = r.u64();
      c.num_bytes = r.u32();
      c.src_gds = r.u8();
      c.dst_gds = r.u8();
      out->payload = c;
      break;
    }
    case WorkOp::FillBuffer: {
      FillBufferPayload f;
      f.dst_va = r.u64();
      f.num_bytes = r.u32();
      f.value = r.u32();
      f.is_gds = r.u8();
      out->payload = f;
      break;
    }
    case WorkOp::ReadbackReq: {
      ReadbackReq q;
      q.guest_va = r.u64();
      q.bytes = r.u32();
      q.producer_seq = r.u64();
      q.eop_label_va = r.u64();
      q.eop_val = r.u64();
      out->payload = q;
      break;
    }
    case WorkOp::EopPublish: {
      EopPayload e;
      e.label_va = r.u64();
      e.data = r.u64();
      e.data_sel = r.u8();
      e.int_sel = r.u8();
      e.event_type = r.u8();
      e.event_index = r.u8();
      out->payload = e;
      break;
    }
    case WorkOp::Flip: {
      FlipPayload f;
      f.vo_handle = r.u32();
      f.buf_idx = r.u32();
      f.flip_mode = r.u32();
      f.flip_arg = r.i64();
      f.label_va = r.u64();
      f.label_value = r.u32();
      out->payload = f;
      break;
    }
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
