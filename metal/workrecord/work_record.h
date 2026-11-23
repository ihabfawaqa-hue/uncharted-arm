// work_record.h - typed WorkRecord schema for the Liverpool -> backend seam.
// RFC rev3 section 03 (G0/G1 contract). Header-only, C++17.
//
// Every payload field is taken from what the renderer in work/gow3gpu-source-g0 reads
// when it executes the op. SCHEMA_MAPPING.md gives the file:line of each field.
//
// Conventions:
//  - Control registers are carried as their raw 32-bit image (the bitfield structs in
//    video_core/amdgpu/regs_*.h). The replayer decodes them with the same structs.
//  - Guest addresses are byte addresses in the guest VA space. For GDS transfers the
//    address field is a GDS byte offset, and the matching is_gds flag is set.
//  - Fields marked "RFC-only" have no consumer in the renderer. They are kept because the
//    RFC contract names them, and they are reported as unsourced.
//
// Field order here documents the schema only. replay_bundle.cpp serializes
// every field explicitly, so no struct layout or padding ever reaches disk.
#pragma once

#include <array>
#include <cstdint>
#include <variant>
#include <vector>

namespace workrecord {

// Sizes mirror the renderer (see SCHEMA_MAPPING.md for the source of each).
constexpr uint32_t kMaxStages = 6;        // Shader::SwStage::NumLogicalStages (runtime_info.h)
constexpr uint32_t kNumColorBuffers = 8;  // AmdGpu::NUM_COLOR_BUFFERS (regs_color.h)
constexpr uint32_t kNumViewports = 16;    // AmdGpu::NUM_VIEWPORTS (regs_primitive.h)
constexpr uint32_t kNumUserData = 16;     // AmdGpu::NUM_USER_DATA (regs_shader.h)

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

// Same split as TextureCache::BindingType (texture_cache/texture_cache.h).
// VideoOut is not an op input and is not encoded.
enum class ImageBinding : uint8_t {
  Texture = 0,
  Storage = 1,
  RenderTarget = 2,
  DepthTarget = 3,
};

// ImageViewKey::flags bits.
constexpr uint8_t kImgIsDepth = 1u << 0;  // Shader::ImageResource::is_depth
constexpr uint8_t kImgIsArray = 1u << 1;  // Shader::ImageResource::is_array (view type)
constexpr uint8_t kImgPow2Pad = 1u << 2;  // T# pow2pad
constexpr uint8_t kImgAltTile = 1u << 3;  // T# / CB alt_tile_mode (Neo mode only)

// Identity and layout of one image view. Built the way ImageInfo and ImageViewInfo are built
// from a T# (texture or storage), a CB_COLOR target, or a DB depth target.
struct ImageViewKey {
  uint64_t guest_va = 0;     // T# Address(), CB Address(), DB DepthAddress()
  uint64_t mapping_gen = 0;  // RFC-only: mapping generation (no renderer consumer)
  uint64_t cmask_va = 0;     // CB fast-clear meta: ImageInfo meta_info.cmask_addr
  uint64_t fmask_va = 0;     // CB compression meta: ImageInfo meta_info.fmask_addr
  uint64_t htile_va = 0;     // DB HTILE: ImageInfo meta_info.htile_addr
  uint64_t stencil_va = 0;   // DB stencil plane: ImageInfo stencil_addr
  uint32_t width = 0;        // texels. T#: width+1. CB/DB: CbDbExtent hint, else pitch/height
  uint32_t height = 0;
  uint32_t depth = 0;        // T# depth+1 for volumes, else 1
  uint32_t pitch = 0;        // texels per row (T# Pitch(), CB/DB Pitch())
  uint32_t slice_tile_max = 0;  // CB slice.tile_max / DB depth_slice.tile_max (slice size)
  uint8_t binding = 0;       // ImageBinding
  uint8_t data_format = 0;   // AmdGpu::DataFormat (T# data_format, CB info.format, DB z/stencil)
  uint8_t num_format = 0;    // AmdGpu::NumberFormat (T# num_format, CB info.number_type)
  uint8_t num_samples_log2 = 0;  // CB attrib.num_samples_log2 (DB: z_info.num_samples)
  uint8_t tile_mode = 0;     // AmdGpu::TileMode index: T# tiling_index, CB attrib.tile_mode_index,
                             // DB z_info.tile_mode_index
  uint8_t image_type = 0;    // AmdGpu::ImageType (T# GetBaseType; CB/DB Color2D or Color2DArray)
  uint8_t comp_swap = 0;     // CB info.comp_swap
  uint8_t z_format = 0;      // DB z_info.format (AmdGpu::DepthBuffer::ZFormat)
  uint8_t stencil_format = 0;  // DB stencil_info.format
  std::array<uint8_t, 4> dst_sel{};  // T# dst_sel_x..w (AmdGpu::CompSwizzle)
  uint8_t base_level = 0;    // T# base_level (mip range, inclusive)
  uint8_t last_level = 0;    // T# last_level (mip range, inclusive)
  uint16_t base_array = 0;   // T# base_array; CB view slice_start; DB view slice_start
  uint16_t last_array = 0;   // T# last_array; CB view slice_max; DB view slice_max
  uint16_t min_lod = 0;      // T# min_lod (8.8 fixed point)
  uint8_t flags = 0;         // kImg* bits
};

// Image access from a shader stage (sampled, storage read or write).
struct ImageAccess {
  ImageViewKey view;
  uint8_t access = kAccessRead;  // kAccessRead / kAccessWrite (Shader::ImageResource::is_written)
  uint8_t stage = 0;             // Shader::SwStage index
  uint16_t slot = 0;             // index into the stage's image resource list
};

// One guest buffer resource (buffer V#) as the renderer binds it: storage, texel or vertex.
struct GuestSpanLease {
  uint64_t guest_va = 0;      // V# base_address (40-bit)
  uint64_t bytes = 0;         // V# GetSize(): stride*num_records, or num_records when stride == 0
  uint64_t mapping_gen = 0;   // RFC-only: mapping generation (no renderer consumer)
  uint64_t producer_seq = 0;  // RFC-only: work_seq of the last GPU writer (no renderer consumer)
  uint32_t stride = 0;        // V# stride (vertex stride for vertex fetch)
  uint32_t num_records = 0;   // V# num_records
  uint8_t access = kAccessRead;  // kAccessRead / kAccessWrite (Shader::BufferResource::is_written)
  std::array<uint8_t, 4> dst_sel{};  // V# dst_sel_x..w (AmdGpu::CompSwizzle)
  uint8_t data_format = 0;    // V# data_format (vertex attribute and texel format)
  uint8_t num_format = 0;     // V# num_format
  uint8_t is_formatted = 0;   // Shader::BufferResource::is_formatted (texel buffer)
  uint8_t stage = 0;          // Shader::SwStage index
  uint16_t slot = 0;          // index into the stage's buffer resource list
};

// Scissor rectangle: top-left and bottom-right corners (Scissor / ViewportScissor).
struct ScissorRect {
  int16_t tl_x = 0;
  int16_t tl_y = 0;
  int16_t br_x = 0;
  int16_t br_y = 0;
};

// One viewport: scale/offset (ViewportBounds), depth range (ViewportDepth), and its scissor.
struct ViewportState {
  float xscale = 0, xoffset = 0;
  float yscale = 0, yoffset = 0;
  float zscale = 0, zoffset = 0;
  float zmin = 0, zmax = 0;
  ScissorRect scissor{};  // ViewportScissor corners
};

// Dynamic state captured at record time: the register fields the renderer reads when it
// binds pipeline state. Control words are raw 32-bit images of the bitfield structs named.
struct DynState {
  std::array<ViewportState, kNumViewports> viewports{};
  ScissorRect screen_scissor{};   // regs.screen_scissor (Scissor)
  ScissorRect window_scissor{};   // regs.window_scissor (ViewportScissor corners)
  ScissorRect generic_scissor{};  // regs.generic_scissor (ViewportScissor corners)
  int16_t window_offset_x = 0;    // regs.window_offset.window_x_offset (WindowOffset)
  int16_t window_offset_y = 0;    // regs.window_offset.window_y_offset
  uint8_t window_offset_disable = 0;  // regs.window_scissor.window_offset_disable

  uint32_t viewport_control = 0;     // ViewportControl (regs_primitive.h)
  uint32_t clipper_control = 0;      // ClipperControl (regs_primitive.h)
  uint32_t polygon_control = 0;      // PolygonControl (regs_primitive.h): cull, front face, mode
  float poly_depth_bias = 0;         // PolygonOffset (regs_vertex.h)
  float poly_front_scale = 0;
  float poly_front_offset = 0;
  float poly_back_scale = 0;
  float poly_back_offset = 0;
  uint32_t line_control = 0;         // LineControl (regs_primitive.h)

  uint32_t primitive_type = 0;       // regs.primitive_type (AmdGpu::PrimitiveType)
  uint32_t index_buffer_type = 0;    // IndexBufferType (regs_vertex.h): index_type
  uint32_t enable_primitive_restart = 0;
  uint32_t primitive_restart_index = 0;
  uint32_t stage_enable = 0;         // ShaderStageEnable (regs_vertex.h)
  uint32_t vgt_strmout_config = 0;   // StreamOutConfig (regs_vertex.h)

  uint32_t depth_control = 0;        // DepthControl (regs_depth.h)
  uint32_t stencil_control = 0;      // StencilControl (regs_depth.h)
  uint32_t stencil_ref_front = 0;    // StencilRefMask (regs_depth.h)
  uint32_t stencil_ref_back = 0;
  uint32_t depth_render_control = 0;   // DepthRenderControl (regs_depth.h)
  uint32_t depth_render_override = 0;  // DepthRenderOverride (regs_depth.h)
  float depth_bounds_min = 0;
  float depth_bounds_max = 0;

  std::array<uint32_t, kNumColorBuffers> blend_control{};  // BlendControl (regs_color.h)
  std::array<float, 4> blend_constants{};                  // BlendConstants (regs_color.h)
  uint32_t color_control = 0;        // ColorControl (regs_color.h): rop3, mode
  uint32_t color_target_mask = 0;    // ColorBufferMask (regs_color.h): 4 bits per target
  uint32_t color_shader_mask = 0;    // ColorBufferMask (regs_color.h): shader export mask
};

// Indexed or direct draw arguments that come from the register file.
struct DrawCall {
  uint8_t is_indexed = 0;
  uint8_t index_size = 4;         // 2 or 4 bytes (from IndexBufferType index_type)
  uint32_t index_offset = 0;      // index_offset argument of the draw
  uint64_t index_va = 0;          // regs.index_base_address (IndexBufferBase), before offset
  uint32_t num_indices = 0;       // regs.num_indices (also the DrawIndexAuto count)
  uint32_t num_instances = 0;     // regs.num_instances (VgtNumInstances)
  uint32_t draw_initiator = 0;    // regs.draw_initiator
  uint32_t max_index_size = 0;    // regs.max_index_size
};

// One pipeline stage as the renderer keys it: the stage hash, the guest code address, and
// the user data words the stage reads at record time.
struct StageRecord {
  uint8_t present = 0;
  uint64_t pgm_hash = 0;      // GraphicsPipelineKey::stage_hashes[stage] (ShaderProgram hash)
  uint64_t pgm_address = 0;   // ShaderProgram::address (40-bit) or ComputeProgram::address
  std::array<uint32_t, kNumUserData> user_data{};  // ShaderProgram::user_data
};

// Color target i: the attachment view and the pixel-shader format state per target.
struct ColorTarget {
  ImageViewKey view{};
  uint8_t bound = 0;            // color_buffers[i] valid and color_target_mask(i) != 0
  uint8_t export_format = 0;    // color_export_format.GetFormat(i) (AmdGpu::ShaderExportFormat)
  uint8_t num_conversion = 0;   // ColorBuffer::GetNumberConversion()
  std::array<uint8_t, 4> swizzle{};  // ColorBuffer::Swizzle() (AmdGpu::CompMapping)
};

// Graphics draw (Draw op). The pipeline key comes from stages, mrt_mask, num_samples, cb and
// db. The rest of the state comes from state and call.
struct DrawPayload {
  std::array<StageRecord, kMaxStages> stages{};  // indexed by Shader::SwStage
  uint32_t patch_control_points = 0;             // GraphicsPipelineKey::patch_control_points
  uint8_t mrt_mask = 0;                          // GraphicsPipelineKey::mrt_mask
  uint8_t num_samples = 1;                       // GraphicsPipelineKey::num_samples
  std::array<ColorTarget, kNumColorBuffers> cb{};
  uint8_t db_bound = 0;                          // depth target valid (DepthValid())
  ImageViewKey db{};                             // depth target view
  DrawCall call{};
  DynState state{};
  std::vector<GuestSpanLease> bufs;   // buffer V# resources, in the order the renderer binds them
  std::vector<ImageAccess> imgs;      // image resources
};

// Indirect draw arguments (DrawIndirect op). The argument buffer is read on the GPU.
struct IndirectArgs {
  uint64_t args_va = 0;           // indirect_args_addr (SET_BASE) + data_offset
  uint64_t count_va = 0;          // count buffer VA, or 0 for max_count draws
  uint32_t stride = 0;            // bytes between argument structs (DrawIndirectArgs etc.)
  uint32_t max_count = 0;         // max draws (1 for the single-draw forms)
  uint16_t vertex_sgpr_offset = 0;    // base vertex SGPR slot (DrawIndirectParams)
  uint32_t instance_sgpr_offset = 0;  // start instance SGPR slot (DrawIndirectParams)
};

struct DrawIndirectPayload {
  DrawPayload draw;        // pipeline and state; draw.call.is_indexed selects the indexed form
  IndirectArgs indirect;
};

// Compute state shared by the direct and indirect dispatch ops.
struct ComputeState {
  StageRecord cs{};                 // ComputeProgram address and user data
  uint32_t dispatch_initiator = 0;  // ComputeProgram::dispatch_initiator
  std::vector<GuestSpanLease> bufs;
  std::vector<ImageAccess> imgs;
};

// DispatchDirect (Dispatch op). dim_* are the PM4 values before workgroup splitting.
struct DispatchPayload {
  ComputeState cs;
  uint32_t dim_x = 0;
  uint32_t dim_y = 0;
  uint32_t dim_z = 0;
};

// DispatchIndirect (DispatchIndirect op). The group counts are read from GPU memory.
struct DispatchIndirectPayload {
  ComputeState cs;
  uint64_t args_va = 0;    // indirect args address (data_offset applied)
  uint32_t args_size = 0;  // bytes of the group dimension struct (12)
};

// DMA copy (CopyBuffer op). src_gds/dst_gds select the GDS offset form of the address.
struct CopyBufferPayload {
  uint64_t src_va = 0;   // source VA, or GDS byte offset when src_gds
  uint64_t dst_va = 0;   // destination VA, or GDS byte offset when dst_gds
  uint32_t num_bytes = 0;
  uint8_t src_gds = 0;
  uint8_t dst_gds = 0;
};

// DMA fill (FillBuffer op). is_gds selects the GDS offset form of dst_va.
struct FillBufferPayload {
  uint64_t dst_va = 0;
  uint32_t num_bytes = 0;
  uint32_t value = 0;   // DMA data word
  uint8_t is_gds = 0;
};

// End-of-pipe label write (EopPublish op), from PM4 EVENT_WRITE_EOP.
struct EopPayload {
  uint64_t label_va = 0;   // AddressValue(): label address
  uint64_t data = 0;       // DataDWord() or DataQWord(): value for data_sel 1 or 2
  uint8_t data_sel = 0;    // DataSelect. 3 and 4 are GPU time, not replayable
  uint8_t int_sel = 0;     // InterruptSelect
  uint8_t event_type = 0;  // event_control.event_type (6 bits)
  uint8_t event_index = 0; // event_control.event_index (4 bits)
};

// Display flip (Flip op). Written by gnmdriver PatchFlipRequest. The renderer only consumes the
// IRQ (SignalFlip), so the VO fields are for the presenter and the label write.
struct FlipPayload {
  uint32_t vo_handle = 0;
  uint32_t buf_idx = 0;
  uint32_t flip_mode = 0;
  int64_t flip_arg = 0;
  uint64_t label_va = 0;     // (label_addr + buf_idx * 8) & ~3
  uint32_t label_value = 1;  // value written at label_va
};

// Explicit readback / EOP request. Copies guest bytes once producer_seq has landed,
// then publishes eop_val to eop_label_va. (Unchanged from the RFC placeholder.)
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
// monostate is used by ops that carry no payload.
using WorkPayload = std::variant<std::monostate, DrawPayload, DrawIndirectPayload,
                                 DispatchPayload, DispatchIndirectPayload, CopyBufferPayload,
                                 FillBufferPayload, ReadbackReq, EopPayload, FlipPayload>;

struct WorkRecord {
  WorkRecordHeader hdr;
  WorkPayload payload;
};

}  // namespace workrecord
