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

static ReplayBundle make_synthetic() {
  ReplayBundle b;

  WorkRecord draw;
  draw.hdr = {1001, 7, 0, WorkOp::Draw};
  DrawPayload d;
  d.vs_hash = 0x1111;
  d.ps_hash = 0x2222;
  d.rt_mask = 0x01;
  d.cb[0] = {0x103a810000ull, 3, 9, 1920, 1080, 1, 1};
  d.db = {0x114ad70000ull, 3, 4, 1920, 1080, 1, 1};
  d.state.viewport_w = 1920;
  d.state.viewport_h = 1080;
  d.state.scissor_w = 1920;
  d.state.scissor_h = 1080;
  d.state.depth_test = 1;
  d.state.depth_write = 1;
  d.bufs.push_back({0x2d215c3b00ull, 4096, 3, 1000, kAccessRead});
  d.bufs.push_back({0x6a6422a900ull, 256, 3, 999, kAccessWrite});
  d.imgs.push_back({d.cb[0], kAccessWrite});
  draw.payload = d;
  b.records.push_back(draw);

  WorkRecord rb;
  rb.hdr = {1002, 7, 0, WorkOp::ReadbackReq};
  rb.payload = ReadbackReq{0x103a810000ull, 512, 1001, 0xdeadbeef000ull, 42};
  b.records.push_back(rb);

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

int main() {
  CHECK(crc32(reinterpret_cast<const uint8_t*>("123456789"), 9) == 0xCBF43926u);

  const ReplayBundle src = make_synthetic();
  const std::vector<uint8_t> wire = serialize_bundle(src);

  // 1. Round-trip: decode, re-encode, and require byte-identical output plus spot-checked fields.
  ReplayBundle dst;
  std::string err;
  CHECK(deserialize_bundle(wire.data(), wire.size(), &dst, &err));
  CHECK(serialize_bundle(dst) == wire);
  CHECK(dst.records.size() == 2);
  const auto* d = dst.records.size() == 2 ? std::get_if<DrawPayload>(&dst.records[0].payload) : nullptr;
  CHECK(d != nullptr);
  CHECK(d && d->bufs.size() == 2 && d->imgs.size() == 1);
  CHECK(d && d->bufs[1].producer_seq == 999 && d->cb[0].guest_va == 0x103a810000ull);
  const auto* rb = dst.records.size() == 2 ? std::get_if<ReadbackReq>(&dst.records[1].payload) : nullptr;
  CHECK(rb != nullptr && rb->eop_val == 42);
  CHECK(dst.pages.size() == 1 && dst.pages[0].bytes.size() == 512 && dst.pages[0].bytes[0] == 0xAB);
  CHECK(dst.passes.size() == 2 && dst.passes[1].crc32 == 0x12345678u);
  std::printf("%s: round-trip is byte-identical\n", g_fail == 0 ? "PASS" : "FAIL");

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

  // 5. Unknown op: record 0 op field sits at offset 20 (header) + 8 + 4 + 2 = 34.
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

  // 6. The serializer must not drop an op it cannot encode.
  expect_abort("serializer aborts on unencodable WorkOp", [] {
    ReplayBundle t;
    WorkRecord w;
    w.hdr.op = WorkOp::Dispatch;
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
