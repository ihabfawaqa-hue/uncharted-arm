// test_roundtrip.cpp - round-trip and rejection tests for the WorkRecord bundle format.
//
// Build (from the worktree root):
//   clang++ -std=c++17 -Wall -Wextra -Werror -o OUT/test_roundtrip \
//     metal/workrecord/test_roundtrip.cpp metal/workrecord/replay_bundle.cpp
// Run:
//   OUT/test_roundtrip
#include <sys/wait.h>
#include <unistd.h>

#include <csignal>
#include <cstdio>
#include <string>
#include <vector>

#include "replay_bundle.h"

using namespace workrecord;

static int g_fail = 0;

#define CHECK(cond)                                                          \
  do {                                                                       \
    if (!(cond)) {                                                           \
      std::fprintf(stderr, "FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);   \
      ++g_fail;                                                              \
    }                                                                        \
  } while (0)

template <typename T>
static const T* payload_as(const WorkRecord& rec) {
  return std::get_if<T>(&rec.payload);
}

static ImageViewKey make_texture_key(uint64_t va) {
  ImageViewKey k;
  k.guest_va = va;
  k.width = 1920;
  k.height = 1080;
  k.depth = 1;
  k.pitch = 1920;
  k.binding = static_cast<uint8_t>(ImageBinding::Texture);
  k.data_format = 9;
  k.num_format = 0;
  k.tile_mode = 13;
  k.image_type = 8;
  k.dst_sel = {4, 5, 6, 7};
  k.base_level = 0;
  k.last_level = 3;
  k.base_array = 0;
  k.last_array = 5;
  k.min_lod = 0x0100;
  k.flags = kImgIsArray | kImgPow2Pad;
  return k;
}

static ImageViewKey make_depth_key(uint64_t va) {
  ImageViewKey k;
  k.guest_va = va;
  k.htile_va = 0x114b000000ull;
  k.stencil_va = 0;
  k.width = 1920;
  k.height = 1080;
  k.depth = 1;
  k.pitch = 1920;
  k.slice_tile_max = 511;
  k.binding = static_cast<uint8_t>(ImageBinding::DepthTarget);
  k.z_format = 3;  // Z32Float (regs_depth.h DepthBuffer::ZFormat)
  k.stencil_format = 0;
  k.tile_mode = 4;
  k.base_array = 0;
  k.last_array = 0;
  k.flags = kImgIsDepth;
  return k;
}

static GuestSpanLease make_span(uint64_t va, uint64_t bytes, uint32_t stride, uint8_t access) {
  GuestSpanLease s;
  s.guest_va = va;
  s.bytes = bytes;
  s.mapping_gen = 3;
  s.producer_seq = 999;
  s.stride = stride;
  s.num_records = stride ? static_cast<uint32_t>(bytes / stride) : static_cast<uint32_t>(bytes);
  s.access = access;
  s.dst_sel = {4, 5, 6, 7};
  s.data_format = 4;
  s.num_format = 7;
  s.stage = 0;
  s.slot = 1;
  return s;
}

static ReplayBundle make_synthetic() {
  ReplayBundle b;

  // Record 0 must stay a Draw: the unknown-op test below patches its op field.
  WorkRecord draw;
  draw.hdr = {1001, 7, 0, WorkOp::Draw};
  DrawPayload d;
  d.stages[0].present = 1;  // Shader::SwStage::Fragment
  d.stages[0].pgm_hash = 0x2222;
  d.stages[0].pgm_address = 0x7f0000ull;
  d.stages[0].user_data[0] = 0xAA;
  d.stages[3].present = 1;  // Shader::SwStage::Vertex
  d.stages[3].pgm_hash = 0x1111;
  d.stages[3].pgm_address = 0x7e0000ull;
  d.stages[3].user_data[1] = 0xBB;
  d.patch_control_points = 0;
  d.mrt_mask = 0x01;
  d.num_samples = 1;
  d.cb[0].bound = 1;
  d.cb[0].view = make_texture_key(0x103a810000ull);
  d.cb[0].view.binding = static_cast<uint8_t>(ImageBinding::RenderTarget);
  d.cb[0].view.flags = 0;
  d.cb[0].export_format = 4;
  d.cb[0].num_conversion = 0;
  d.cb[0].swizzle = {4, 5, 6, 7};
  d.db_bound = 1;
  d.db = make_depth_key(0x114ad70000ull);
  d.call.is_indexed = 1;
  d.call.index_size = 2;
  d.call.index_offset = 0;
  d.call.index_va = 0x3000ull;
  d.call.num_indices = 36;
  d.call.num_instances = 1;
  d.call.draw_initiator = 2;
  d.call.max_index_size = 0xFFFF;
  d.state.viewports[0].xscale = 960.0f;
  d.state.viewports[0].xoffset = 960.0f;
  d.state.viewports[0].yscale = -540.0f;
  d.state.viewports[0].yoffset = 540.0f;
  d.state.viewports[0].zscale = 1.0f;
  d.state.viewports[0].zmax = 1.0f;
  d.state.viewports[0].scissor = {0, 0, 1920, 1080};
  d.state.screen_scissor = {0, 0, 1920, 1080};
  d.state.window_offset_x = -4;
  d.state.depth_control = 0x2;
  d.state.color_target_mask = 0xF;
  d.state.blend_constants = {0.5f, 0.25f, 0.0f, 1.0f};
  d.state.blend_control[0] = 0x80000001u;
  d.bufs.push_back(make_span(0x2d215c3b00ull, 4096, 16, kAccessRead));
  d.bufs.push_back(make_span(0x6a6422a900ull, 256, 0, kAccessWrite));
  d.imgs.push_back({make_texture_key(0x103a810000ull), kAccessWrite, 0, 2});
  draw.payload = d;
  b.records.push_back(draw);

  WorkRecord rb;
  rb.hdr = {1002, 7, 0, WorkOp::ReadbackReq};
  rb.payload = ReadbackReq{0x103a810000ull, 512, 1001, 0xdeadbeef000ull, 42};
  b.records.push_back(rb);

  WorkRecord dr;
  dr.hdr = {1003, 7, 0, WorkOp::DrawIndirect};
  DrawIndirectPayload di;
  di.draw = d;
  di.draw.call.is_indexed = 0;
  di.draw.call.index_size = 4;
  di.indirect.args_va = 0x5000ull;
  di.indirect.count_va = 0x5100ull;
  di.indirect.stride = 20;
  di.indirect.max_count = 50;
  di.indirect.vertex_sgpr_offset = 4;
  di.indirect.instance_sgpr_offset = 6;
  dr.payload = di;
  b.records.push_back(dr);

  WorkRecord ds;
  ds.hdr = {1004, 7, 0, WorkOp::Dispatch};
  DispatchPayload dp;
  dp.cs.cs.present = 1;
  dp.cs.cs.pgm_hash = 0x3333;
  dp.cs.cs.pgm_address = 0x7d0000ull;
  dp.cs.cs.user_data[2] = 0xCC;
  dp.cs.dispatch_initiator = 1;
  dp.cs.bufs.push_back(make_span(0x7000ull, 1024, 4, kAccessWrite));
  dp.dim_x = 64;
  dp.dim_y = 8;
  dp.dim_z = 1;
  ds.payload = dp;
  b.records.push_back(ds);

  WorkRecord di2;
  di2.hdr = {1005, 7, 0, WorkOp::DispatchIndirect};
  DispatchIndirectPayload dip;
  dip.cs.cs.present = 1;
  dip.cs.cs.pgm_hash = 0x4444;
  dip.cs.dispatch_initiator = 1;
  dip.args_va = 0x5000ull;
  dip.args_size = 12;
  di2.payload = dip;
  b.records.push_back(di2);

  WorkRecord cp;
  cp.hdr = {1006, 7, 0, WorkOp::CopyBuffer};
  cp.payload = CopyBufferPayload{0x1000ull, 0x40ull, 256, 0, 1};  // dst is GDS offset
  b.records.push_back(cp);

  WorkRecord fb;
  fb.hdr = {1007, 7, 0, WorkOp::FillBuffer};
  fb.payload = FillBufferPayload{0x80ull, 16, 0xDEADBEEFu, 1};
  b.records.push_back(fb);

  WorkRecord eop;
  eop.hdr = {1008, 7, 0, WorkOp::EopPublish};
  EopPayload e;
  e.label_va = 0x1234ull;
  e.data = 42;
  e.data_sel = 2;   // Data64
  e.int_sel = 2;    // IrqWhenWriteConfirm
  e.event_type = 0x14;
  e.event_index = 0;
  eop.payload = e;
  b.records.push_back(eop);

  WorkRecord fl;
  fl.hdr = {1009, 7, 0, WorkOp::Flip};
  FlipPayload f;
  f.vo_handle = 1;
  f.buf_idx = 2;
  f.flip_mode = 1;
  f.flip_arg = -7;
  f.label_va = 0x9000ull;
  f.label_value = 1;
  fl.payload = f;
  b.records.push_back(fl);

  GuestPageSnapshot page;
  page.guest_va = 0x103a810000ull;
  page.bytes.assign(512, 0xAB);
  b.pages.push_back(page);

  b.passes.push_back({0, crc32(page.bytes.data(), page.bytes.size())});
  b.passes.push_back({1, 0x12345678u});
  return b;
}

static void put_le32(std::vector<uint8_t>& v, size_t off, uint32_t x) {
  for (size_t i = 0; i < 4; ++i) v[off + i] = static_cast<uint8_t>(x >> (8 * i));
}

// Recompute the trailer so a deliberately edited bundle passes the CRC gate.
static void resign(std::vector<uint8_t>& v) {
  put_le32(v, v.size() - 4, crc32(v.data(), v.size() - 4));
}

// Runs body in a child process and checks that it terminates via SIGABRT.
template <typename F>
static void expect_abort(const char* name, F body) {
  std::fflush(stdout);
  std::fflush(stderr);
  pid_t pid = fork();
  if (pid == 0) {
    body();
    _exit(0);  // reached only if body did not abort
  }
  int status = 0;
  waitpid(pid, &status, 0);
  const bool aborted = WIFSIGNALED(status) && WTERMSIG(status) == SIGABRT;
  std::printf("%s: %s\n", aborted ? "PASS" : "FAIL", name);
  if (!aborted) ++g_fail;
}

static void check_payloads(const ReplayBundle& dst) {
  CHECK(dst.records.size() == 9);
  if (dst.records.size() != 9) return;

  // Draw
  const auto* d = payload_as<DrawPayload>(dst.records[0]);
  CHECK(d != nullptr);
  if (d) {
    CHECK(d->stages[3].pgm_hash == 0x1111 && d->stages[0].user_data[0] == 0xAA);
    CHECK(d->stages[3].user_data[1] == 0xBB && d->stages[1].present == 0);
    CHECK(d->cb[0].bound == 1 && d->cb[0].view.guest_va == 0x103a810000ull);
    CHECK(d->cb[0].view.binding == static_cast<uint8_t>(ImageBinding::RenderTarget));
    CHECK(d->db_bound == 1 && d->db.z_format == 3 && d->db.htile_va == 0x114b000000ull);
    CHECK(d->call.is_indexed == 1 && d->call.index_size == 2 && d->call.num_indices == 36);
    CHECK(d->state.viewports[0].xscale == 960.0f && d->state.viewports[0].yscale == -540.0f);
    CHECK(d->state.window_offset_x == -4 && d->state.depth_control == 0x2);
    CHECK(d->state.blend_constants[0] == 0.5f && d->state.blend_control[0] == 0x80000001u);
    CHECK(d->bufs.size() == 2 && d->bufs[1].producer_seq == 999);
    CHECK(d->bufs[0].stride == 16 && d->bufs[0].num_records == 256);
    CHECK(d->imgs.size() == 1 && d->imgs[0].slot == 2 && d->imgs[0].access == kAccessWrite);
    CHECK(d->imgs[0].view.dst_sel[3] == 7 && d->imgs[0].view.last_array == 5);
    CHECK(d->imgs[0].view.min_lod == 0x0100);
  }

  // ReadbackReq
  const auto* rb = payload_as<ReadbackReq>(dst.records[1]);
  CHECK(rb != nullptr && rb->eop_val == 42);

  // DrawIndirect
  const auto* di = payload_as<DrawIndirectPayload>(dst.records[2]);
  CHECK(di != nullptr);
  if (di) {
    CHECK(di->draw.call.is_indexed == 0 && di->draw.bufs.size() == 2);
    CHECK(di->indirect.args_va == 0x5000ull && di->indirect.count_va == 0x5100ull);
    CHECK(di->indirect.stride == 20 && di->indirect.max_count == 50);
    CHECK(di->indirect.vertex_sgpr_offset == 4 && di->indirect.instance_sgpr_offset == 6);
  }

  // Dispatch
  const auto* ds = payload_as<DispatchPayload>(dst.records[3]);
  CHECK(ds != nullptr);
  if (ds) {
    CHECK(ds->cs.cs.pgm_hash == 0x3333 && ds->cs.cs.user_data[2] == 0xCC);
    CHECK(ds->cs.dispatch_initiator == 1 && ds->cs.bufs.size() == 1);
    CHECK(ds->dim_x == 64 && ds->dim_y == 8 && ds->dim_z == 1);
  }

  // DispatchIndirect
  const auto* dip = payload_as<DispatchIndirectPayload>(dst.records[4]);
  CHECK(dip != nullptr);
  if (dip) {
    CHECK(dip->cs.cs.pgm_hash == 0x4444 && dip->args_va == 0x5000ull && dip->args_size == 12);
  }

  // CopyBuffer
  const auto* cp = payload_as<CopyBufferPayload>(dst.records[5]);
  CHECK(cp != nullptr && cp->src_va == 0x1000ull && cp->dst_va == 0x40ull);
  CHECK(cp && cp->num_bytes == 256 && cp->src_gds == 0 && cp->dst_gds == 1);

  // FillBuffer
  const auto* fb = payload_as<FillBufferPayload>(dst.records[6]);
  CHECK(fb != nullptr && fb->value == 0xDEADBEEFu && fb->is_gds == 1 && fb->num_bytes == 16);

  // EopPublish
  const auto* eop = payload_as<EopPayload>(dst.records[7]);
  CHECK(eop != nullptr && eop->label_va == 0x1234ull && eop->data == 42);
  CHECK(eop && eop->data_sel == 2 && eop->int_sel == 2 && eop->event_type == 0x14);

  // Flip
  const auto* fl = payload_as<FlipPayload>(dst.records[8]);
  CHECK(fl != nullptr && fl->vo_handle == 1 && fl->buf_idx == 2 && fl->flip_arg == -7);
  CHECK(fl && fl->label_va == 0x9000ull && fl->label_value == 1);
}

int main() {
  CHECK(crc32(reinterpret_cast<const uint8_t*>("123456789"), 9) == 0xCBF43926u);

  const ReplayBundle src = make_synthetic();
  const std::vector<uint8_t> wire = serialize_bundle(src);

  // 1. Round-trip: decode, re-encode, and require byte-identical output plus spot-checked fields.
  ReplayBundle dst;
  std::string err;
  CHECK(deserialize_bundle(wire.data(), wire.size(), &dst, &err));
  CHECK(serialize_bundle(dst) == wire);
  check_payloads(dst);
  CHECK(dst.pages.size() == 1 && dst.pages[0].bytes.size() == 512 && dst.pages[0].bytes[0] == 0xAB);
  CHECK(dst.passes.size() == 2 && dst.passes[1].crc32 == 0x12345678u);
  std::printf("%s: round-trip is byte-identical for all nine ops\n", g_fail == 0 ? "PASS" : "FAIL");

  // 2. Flipped byte in the body is rejected by the CRC gate.
  ReplayBundle tmp;
  std::vector<uint8_t> bad = wire;
  bad[wire.size() / 2] ^= 0x5A;
  CHECK(!deserialize_bundle(bad.data(), bad.size(), &tmp, &err));
  CHECK(err.find("CRC") != std::string::npos);

  // 3. Truncated bundle is rejected.
  const std::vector<uint8_t> cut(wire.begin(), wire.end() - 10);
  CHECK(!deserialize_bundle(cut.data(), cut.size(), &tmp, &err));

  // 4. Unsupported version is rejected even when the CRC is valid.
  bad = wire;
  bad[4] = 2;
  resign(bad);
  CHECK(!deserialize_bundle(bad.data(), bad.size(), &tmp, &err));
  CHECK(err.find("version") != std::string::npos);
  std::printf("PASS: corrupted, truncated and bad-version bundles rejected\n");

  // 5. A record whose payload is cut short, with a valid CRC, is rejected without aborting.
  //    Single CopyBuffer record: header 20 bytes + record 38 bytes.
  {
    ReplayBundle one;
    WorkRecord w;
    w.hdr = {1, 1, 0, WorkOp::CopyBuffer};
    w.payload = CopyBufferPayload{1, 2, 3, 0, 0};
    one.records.push_back(w);
    std::vector<uint8_t> v = serialize_bundle(one);
    CHECK(v.size() == 20 + 38 + 4);
    v.erase(v.end() - 4 - 5, v.end() - 4);  // drop 5 payload bytes before the trailer
    resign(v);
    ReplayBundle t;
    CHECK(!deserialize_bundle(v.data(), v.size(), &t, &err));
    std::printf("PASS: CRC-valid truncated payload rejected\n");
  }

  // 6. Unknown op: record 0 op field sits at offset 20 (header) + 8 + 4 + 2 = 34.
  CHECK(wire[34] == 0 && wire[35] == 0);  // Draw
  bad = wire;
  bad[34] = 0x99;
  bad[35] = 0x00;
  resign(bad);
  expect_abort("unknown WorkOp in bundle aborts the reader", [&bad] {
    ReplayBundle t;
    std::string e;
    deserialize_bundle(bad.data(), bad.size(), &t, &e);
  });

  // 7. The serializer must not encode an op outside WorkOp.
  expect_abort("serializer aborts on out-of-range WorkOp", [] {
    ReplayBundle t;
    WorkRecord w;
    w.hdr.op = static_cast<WorkOp>(0x99);
    t.records.push_back(w);
    serialize_bundle(t);
  });

  // 8. The serializer must not encode a payload that does not match its op.
  expect_abort("serializer aborts on Dispatch op with a Draw payload", [] {
    ReplayBundle t;
    WorkRecord w;
    w.hdr.op = WorkOp::Dispatch;
    w.payload = DrawPayload{};
    t.records.push_back(w);
    serialize_bundle(t);
  });
  expect_abort("serializer aborts on Flip op with no payload", [] {
    ReplayBundle t;
    WorkRecord w;
    w.hdr.op = WorkOp::Flip;
    t.records.push_back(w);
    serialize_bundle(t);
  });

  if (g_fail == 0) {
    std::printf("ALL TESTS PASSED\n");
    return 0;
  }
  std::printf("%d FAILURE(S)\n", g_fail);
  return 1;
}
