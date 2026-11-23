# WorkRecord schema: field-to-source mapping

Schema: `metal/workrecord/work_record.h`. Serializer: `metal/workrecord/replay_bundle.cpp`.

Source paths are relative to `work/gow3gpu-source-g0/gpu/shadps4/`. Shorthand used below:
`VC` is `video_core/`, `SR` is `shader_recompiler/`, `GD` is `core/libraries/gnmdriver/`.
Line numbers were read from the tree at the time of writing. Each entry names the line where the
renderer reads or writes the field. "range" means the whole block that handles it.

Status values:
- **renderer**: the field is read or written by the renderer path named.
- **RFC-only**: no consumer in the renderer. Kept because the RFC names it. Also listed under
  "Fields not sourced" below.

## Common

| Field | Status | Source / note |
|---|---|---|
| `WorkRecordHeader.work_seq`, `frame_gen`, `queue_id` | RFC-only | Ordering is the DrawPipe queue order, `VC/renderer_vulkan/vk_rasterizer.cpp:1008` (RunDrawPacket). No renderer field carries these values. |
| `WorkRecordHeader.op` | renderer | Selects the PM4 handler: `VC/amdgpu/liverpool.cpp:1164` (DrawIndirect), `:1266` (DispatchDirect), `:1285` (DispatchIndirect), `:437` (RunDmaData), `:335` (RunEventWriteEop), `:973` (PatchedFlip). |

## Image view (`ImageViewKey`)

Built the way the texture cache builds `ImageInfo` and `ImageViewInfo`. The constructors are at
`VC/texture_cache/texture_cache.h:84-93` (ImageDesc overloads), `VC/texture_cache/image_info.cpp`
(ImageInfo), and `VC/texture_cache/image_view.cpp` (ImageViewInfo).

| Field | Source |
|---|---|
| `guest_va` | T#: `VC/amdgpu/resource.h:203` (Image::Address), `VC/texture_cache/image_info.cpp:141` (guest_address = image.Address()); CB: `image_info.cpp:72`; DB: `image_info.cpp:106` (DepthAddress or DepthWriteAddress). |
| `cmask_va` | CB: `image_info.cpp:69` (CmaskAddress when fast_clear). |
| `fmask_va` | CB: `image_info.cpp:70` (FmaskAddress when compression). |
| `htile_va` | DB: `image_info.cpp:101` (htile_addr when tile_surface_enable). |
| `stencil_va` | DB: `image_info.cpp:103` (StencilAddress / StencilWriteAddress). |
| `width`, `height` | T#: `image_info.cpp:131-132` (`image.width + 1`, `image.height + 1`). CB/DB: `image_info.cpp:64-65`, `:96-97` (CbDbExtent hint, else pitch/height). |
| `depth` | T#: `image_info.cpp:133` (volumes only). |
| `pitch` | T#: `image_info.cpp:134` (Image::Pitch, `resource.h:221`). CB: `:67`. DB: `:99`. |
| `slice_tile_max` | CB: `VC/amdgpu/regs_color.h:143-145` (slice.tile_max), used by GetColorSliceSize `:235`. DB: `regs_depth.h:225` (depth_slice), used by GetDepthSliceSize `:275`. |
| `binding` | `VC/texture_cache/texture_cache.h:70-76` (BindingType). Set at `:84-93`. |
| `data_format`, `num_format` | T#: `resource.h:147-148` (fields) read at `image_info.cpp:121`, `image_view.cpp:57`. CB: `regs_color.h:250` (GetDataFmt), `:267` (GetNumberFmt), used at `image_info.cpp:60`. |
| `num_samples_log2` | CB: `regs_color.h:175-185` (Color0Attrib::num_samples_log2), via NumSamples `:223`, used at `image_info.cpp:61`. DB: `regs_depth.h:267`, `image_info.cpp:94`. |
| `tile_mode` | T#: `resource.h:161` (tiling_index), read at `image_info.cpp:119` (GetTileMode `resource.h:275`). CB: `image_info.cpp:58` (GetTileMode `regs_color.h:241`). DB: `image_info.cpp:87`. |
| `image_type` | T#: `resource.h:165` (type), read at `image_info.cpp:126` (GetBaseType `resource.h:297`); view type `image_view.cpp:66`. CB/DB: Color2D or Color2DArray, `image_view.cpp:77`, `:89`. |
| `comp_swap` | CB: `regs_color.h:153-171` (info.comp_swap) read via `Swizzle` / SwapMode path. Not read by `image_info.cpp`; carried for the replayer. |
| `z_format`, `stencil_format` | DB: `regs_depth.h:199` (z_info.format), `:214` (stencil_info.format), read at `image_info.cpp:89` and `image_view.cpp:84`. |
| `dst_sel[4]` | T#: `resource.h:155-158` (dst_sel_x..w), DstSelect at `resource.h:211`. Consumers: `image_view.cpp:70` (ComponentMapping), `SR/specialization.h:113-140`, `SR/ir/passes/resource_patching_pass.cpp:932`. |
| `base_level`, `last_level` | T#: `resource.h:159-160`. Read at `image_view.cpp:62` (base level) and `image_info.cpp:135` (NumLevels `resource.h:241`). |
| `base_array`, `last_array` | T#: `resource.h:170-171`, `image_view.cpp:63` (base layer), `:65` (NumViewLayers). CB: `regs_color.h:147-149` (view.slice_start / slice_max), read via `:228`, `:232`. DB: `regs_depth.h:116-118` (DepthView), read at `image_view.cpp:87-88`. |
| `min_lod` | T#: `resource.h:146`, read at `image_view.cpp:67`. |
| `flags`: `kImgIsDepth` | `SR/resource.h:133` (ImageResource::is_depth), read at `image_info.cpp:122-124`. |
| `flags`: `kImgIsArray` | `SR/resource.h:135` (is_array), read at `image_view.cpp:64-66`. |
| `flags`: `kImgPow2Pad` | T#: `resource.h:162` (pow2pad), read at `image_info.cpp:129`. |
| `flags`: `kImgAltTile` | T#: `resource.h:183`, read at `image_info.cpp:143`. CB: `image_info.cpp:82`. |
| `mapping_gen` | RFC-only. |

## Stage and pipeline key

| Field | Source |
|---|---|
| `stages[s].present`, `pgm_hash` | `VC/renderer_vulkan/vk_pipeline_cache.cpp:1179-1199` (`key.stage_hashes[stage_out_idx]`). Stage index `SR/runtime_info.h:28-37` (SwStage). Stage 1 is TCS, 2 TES, 3 Vertex, 4 Geometry, 0 Fragment. |
| `stages[s].pgm_address` | `VC/amdgpu/regs_shader.h:270-272` (GetParams base = `sh.AddressValue()`), `SR/params.h:17-22` (ShaderParams::base_address). |
| `stages[s].user_data[16]` | `VC/amdgpu/regs_shader.h:84` (ShaderProgram::user_data), `:300-318` (ShaderParams built from `sh.user_data`). |
| `patch_control_points` | `VC/renderer_vulkan/vk_pipeline_cache.cpp:1012`. |
| `mrt_mask` | `vk_pipeline_cache.cpp:1220`. |
| `num_samples` | `vk_pipeline_cache.cpp:1016` (depth), `:1138` and `:1161` (max of color samples). |
| `cb[i].bound` | `VC/renderer_vulkan/vk_rasterizer.cpp:482` (skip if `!col_buf` or `!target_mask` or not in mrt_mask). Mask: `regs.h:68` (color_target_mask). |
| `cb[i].export_format` | `vk_pipeline_cache.cpp:1051` (`regs.color_export_format.GetFormat(cb)`), `regs.h:99`. |
| `cb[i].num_conversion` | `vk_pipeline_cache.cpp:1050` (GetNumberConversion `regs_color.h:258`). |
| `cb[i].swizzle` | `vk_pipeline_cache.cpp:1052` (Swizzle `regs_color.h:262`). |
| `cb[i].view` | `vk_rasterizer.cpp:479-489` (cb_descs ImageDesc from `regs.color_buffers[cb]`), `texture_cache.h:87-88`. |
| `db_bound`, `db` | `vk_rasterizer.cpp:498-506` (db ImageDesc from `regs.depth_buffer`, `depth_view`, `depth_control`), `regs_depth.h:228` (DepthValid), `texture_cache.h:89-93`. |
| `GraphicsPipelineKey` other fields (blend, write masks, prim type, polygon, clip, logic op, cb shader mask) | `vk_pipeline_cache.cpp:1000-1017` (z/stencil format, prim type, polygon mode, logic op, cb_shader_mask), `:1127` (blend_controls), `:1131` (write_masks), `:1017` (cb_shader_mask). |

## Draw state (`DynState`, `DrawCall`)

| Field | Source |
|---|---|
| `viewports[i].xscale..zoffset` | `VC/amdgpu/regs.h:84` (viewports), `regs_primitive.h:191-198` (ViewportBounds), read in UpdateViewportScissorState `vk_rasterizer.cpp:4770`. |
| `viewports[i].zmin`, `zmax` | `regs.h` (viewport depths `regs_primitive.h:186-189`), used with the viewport loop at `vk_rasterizer.cpp:4770-4790`. |
| `viewports[i].scissor` | `regs.h:72` (viewport_scissors), read at `vk_rasterizer.cpp:4826-4832`. |
| `screen_scissor` | `regs.h:59`, read at `vk_rasterizer.cpp:4743-4757`. |
| `window_scissor` | `regs.h:66`, read at `vk_rasterizer.cpp:4743-4757`. |
| `generic_scissor` | `regs.h:70`, read at `vk_rasterizer.cpp:4744-4757`. |
| `window_offset_x`, `window_offset_y` | `regs.h:65` (window_offset), read at `vk_rasterizer.cpp:4745-4757`. |
| `window_offset_disable` | `regs.h:66` (window_scissor), read at `vk_rasterizer.cpp:4739`. |
| `viewport_control` | `regs.h:113`, read at `vk_rasterizer.cpp:4768`. |
| `clipper_control` | `regs.h:111`, read at `vk_rasterizer.cpp:4785` (clip_space) and `:5037` (dx_rasterization_kill). |
| `polygon_control` | `regs.h:112`, read at `vk_rasterizer.cpp:4762`, `:4941`, `:5031-5034`. |
| `poly_*` (offset/scale) | `regs.h:150` (poly_offset), read at `vk_rasterizer.cpp:4946-4948`. |
| `line_control` | `regs.h:116`, read at `vk_rasterizer.cpp:5045`. |
| `primitive_type` | `regs.h:163`, read at `vk_rasterizer.cpp:5025`; key at `vk_pipeline_cache.cpp:1010`. |
| `index_buffer_type` | `regs.h:131`, read at `vk_rasterizer.cpp:1504-1505` and `:3043`. |
| `enable_primitive_restart` | `regs.h:135`, read at `vk_rasterizer.cpp:5024`. |
| `primitive_restart_index` | `regs.h:76`, read at `vk_rasterizer.cpp:5027-5028`. |
| `stage_enable` | `regs.h:145`, read at `VC/renderer_vulkan/vk_pipeline_cache.cpp:188`, `:279`, `:1034`. |
| `vgt_strmout_config` | `regs.h:152`, read at `vk_rasterizer.cpp:1332` (IsInvisibleDraw). |
| `depth_control` | `regs.h:107`, read at `vk_rasterizer.cpp:4887-4889`, `:4929-4932`, `:4958`, `:4960`. |
| `stencil_control` | `regs.h:80`, read at `vk_rasterizer.cpp:4955-4957`, `:4974`. |
| `stencil_ref_front`, `stencil_ref_back` | `regs.h:81-82`, read at `vk_rasterizer.cpp:4969-4971`. |
| `depth_render_control` | `regs.h:48`, read at `vk_rasterizer.cpp:4926`, `:4968`. |
| `depth_render_override` | `regs.h:51`, read at `vk_rasterizer.cpp:398-400`. |
| `depth_bounds_min`, `depth_bounds_max` | `regs.h:55-56`, read at `vk_rasterizer.cpp:4938`. |
| `blend_control[8]` | `regs.h:101`, key at `vk_pipeline_cache.cpp:1127`. |
| `blend_constants[4]` | `regs.h:78`, read at `vk_rasterizer.cpp:5051`. |
| `color_control` | `regs.h:109` (rop3, mode), key at `vk_pipeline_cache.cpp:1014`. |
| `color_target_mask` | `regs.h:68`, read at `vk_rasterizer.cpp:482`, `:1763`. |
| `color_shader_mask` | `regs.h:69`, read at `vk_pipeline_cache.cpp:1017`. |

| `DrawCall` field | Source |
|---|---|
| `is_indexed` | `vk_rasterizer.cpp:1224` (Draw arg). PM4: `VC/amdgpu/liverpool.cpp:740` (DrawIndex2), `:753` (DrawIndexOffset2), `:763` (DrawIndexAuto). |
| `index_size` | `vk_rasterizer.cpp:1504-1505`, `:3043-3045`. |
| `index_offset` | `vk_rasterizer.cpp:1224` (Draw arg), `:1507`. |
| `index_va` | `regs.h:103` (index_base_address), `VC/amdgpu/regs_vertex.h:31-36` (IndexBufferBase::Address), `liverpool.cpp:776-782` (IndexBase). |
| `num_indices` | `regs.h:165`, `liverpool.cpp:740-752` (DrawIndex2 count), `:783` (IndexBufferSize). |
| `num_instances` | `regs.h:166`, `liverpool.cpp:771-775` (NumInstances). |
| `draw_initiator` | `regs.h:105`, `liverpool.cpp:740-752`. |
| `max_index_size` | `regs.h:130`, `liverpool.cpp:740-752` (DrawIndex2 max_size). |

## Buffer resources (`GuestSpanLease`, buffer V#)

| Field | Source |
|---|---|
| `guest_va` | `VC/amdgpu/resource.h:16` (base_address). Ranges: `vk_draw_prep.cpp:173-174`, `vk_rasterizer.cpp:2961-2962`. |
| `bytes` | `resource.h:90-92` (GetSize). Read at `vk_rasterizer.cpp:1520`, `:3013`. |
| `stride` | `resource.h:18` (stride), `:82-84` (GetStride). Read at `vk_graphics_pipeline.cpp:482`, `vk_rasterizer.cpp:3014`. |
| `num_records` | `resource.h:21`. |
| `access` | `SR/resource.h:84` (BufferResource::is_written). |
| `dst_sel[4]` | `resource.h:22-25` (dst_sel_x..w), DstSelect `resource.h:60`. Consumers: `SR/frontend/translate/translate.cpp:1192`, `SR/specialization.h:113-140`. |
| `data_format` | `resource.h:27`, read at `vk_graphics_pipeline.cpp:477`, `vk_draw_prep.cpp:150-152`. |
| `num_format` | `resource.h:26`, read at `vk_graphics_pipeline.cpp:477`, `vk_draw_prep.cpp:150`. |
| `is_formatted` | `SR/resource.h:85` (BufferResource::is_formatted). |
| `stage`, `slot` | Index into the stage buffer list: `vk_rasterizer.cpp:1516-1521` (loop over `vs.buffers`), `SR/resource.h:80` (BufferResource). |

## Dispatch

| Field | Source |
|---|---|
| `cs.cs.pgm_hash`, `pgm_address`, `user_data` | `VC/renderer_vulkan/vk_pipeline_cache.cpp:1324-1334` (RefreshComputeKey: `GetParams(cs_pgm)`), `regs_shader.h:196` (ComputeProgram::address), `:217` (user_data), `:270-272`. |
| `cs.dispatch_initiator` | `regs_shader.h:183`. Gate: `liverpool.cpp:1277` and `:1295` (`dispatch_initiator & 1`). |
| `dim_x`, `dim_y`, `dim_z` | PM4: `liverpool.cpp:1269-1272` (writes cs regs). Split: `vk_rasterizer.cpp:2299-2300` (`dim_x * workgroup_split`). Dispatch: `:2432`. PM4 struct: `VC/amdgpu/pm4_cmds.h:874-880`. |
| `cs.bufs`, `cs.imgs` | `vk_rasterizer.cpp:2292` (BindResources for compute). |
| `args_va` | `liverpool.cpp:1288` (data_offset), `vk_rasterizer.cpp:2509` (address + offset), `:2524` (ObtainBuffer). |
| `args_size` | `liverpool.cpp:1289` (`sizeof(PM4CmdDispatchIndirect::GroupDimensions)`), `pm4_cmds.h:1043-1048`. |

## Indirect draw

| Field | Source |
|---|---|
| `args_va` | `liverpool.cpp:1166` (data_offset), `:1312` (indirect_args_addr from SET_BASE). Renderer: `vk_rasterizer.cpp:2037-2060` (`arg_address + offset`), `:2106` (ObtainBuffer). |
| `count_va` | `liverpool.cpp:1243-1262` (count_addr when count_indirect_enable), `vk_rasterizer.cpp:2111-2113`. |
| `stride` | `liverpool.cpp:1167` (DrawIndirectArgs), `:1194-1195` (multi stride), `pm4_cmds.h:1067` (DrawIndirectArgs), `:1109` (DrawIndexedIndirectArgs). ASSERT at `vk_rasterizer.cpp:2137`. |
| `max_count` | `liverpool.cpp:1177` (count 1), `:1196` (count for multi). Renderer: `vk_rasterizer.cpp:2106`, `:2153-2161`. |
| `vertex_sgpr_offset`, `instance_sgpr_offset` | `liverpool.cpp:1177-1178` (base_vtx_loc, start_inst_loc), `VC/renderer_vulkan/vk_pipeline_cache.h:85-88` (DrawIndirectParams). |
| `draw.call.is_indexed` for indirect | `liverpool.cpp:1217` (DrawIndexIndirect passes true). Renderer: `vk_rasterizer.cpp:2069-2170` (DrawIndirectRecord). |

## DMA and fill

| Field | Source |
|---|---|
| `FillBufferPayload.dst_va` | `liverpool.cpp:455` (GDS fill, dst_addr_lo), `:464` (memory fill, DstAddress). Renderer: `vk_rasterizer.cpp:4538-4553`. |
| `FillBufferPayload.num_bytes` | `liverpool.cpp:455`, `:465` (NumBytes). |
| `FillBufferPayload.value` | `liverpool.cpp:455`, `:465` (dma_data->data). |
| `FillBufferPayload.is_gds` | `liverpool.cpp:453-455` (src Data, dst Gds). |
| `CopyBufferPayload.src_va`, `dst_va` | `liverpool.cpp:459-460` (GDS dst), `:469-470` (GDS src), `:475-477` (memory). Renderer: `vk_rasterizer.cpp:4555-4575`. |
| `CopyBufferPayload.num_bytes` | `liverpool.cpp:460` (NumBytes in the CopyBuffer call), `vk_rasterizer.cpp:4571-4574`. |
| `CopyBufferPayload.src_gds`, `dst_gds` | `liverpool.cpp:459-460` (true, false), `:469-470` (false, true), `:475-477` (false, false). |

## End-of-pipe (`EopPublish`)

| Field | Source |
|---|---|
| `label_va` | `VC/amdgpu/pm4_cmds.h:455-457` (AddressValue), `liverpool.cpp:307-309` (SignalEop write callback address). |
| `data` | `pm4_cmds.h:459-465` (DataDWord, DataQWord), write at `liverpool.cpp:313-320`. |
| `data_sel` | `pm4_cmds.h:325-332` (DataSelect), switch at `pm4_cmds.h:469-486`. |
| `int_sel` | `pm4_cmds.h:334-339` (InterruptSelect), switch after the write at `pm4_cmds.h:488-`. |
| `event_type`, `event_index` | `pm4_cmds.h:440-443` (event_control union). |
| Renderer order | `liverpool.cpp:335-367` (RunEventWriteEop: ProcessDownloadImages, ReadBackSmallWrittenBuffers, Finish, then SignalEop). |

## Flip

| Field | Source |
|---|---|
| `vo_handle`, `buf_idx`, `flip_mode`, `flip_arg` | `GD/gnmdriver.cpp:2114` (PatchFlipRequest parameters), `:2127` (sceVideoOutSubmitEopFlip call). |
| `label_va` | `GD/gnmdriver.cpp:2147` (`(label_addr + buf_idx * 8) & ~3`). |
| `label_value` | `GD/gnmdriver.cpp:2149` (`write_lock->data[0] = 1`). |
| Renderer consumer | `VC/amdgpu/liverpool.cpp:973-983` (PatchedFlip NOP) and `:484-487` (SignalFlip: waits deferred signals, raises the flip IRQ). The renderer reads none of the VO fields. |

## ReadbackReq

Unchanged from the RFC placeholder. No PM4 op or renderer call maps to this struct.
Renderer readback is internal: `VC/renderer_vulkan/vk_rasterizer.cpp:4653` (ReadBackSmallWrittenBuffers),
called from `liverpool.cpp:339`. See "Fields not sourced".

## Fields not sourced

These fields have no consumer in the renderer paths read in this pass.

1. `WorkRecordHeader.work_seq`, `frame_gen`, `queue_id`: RFC ordering. The renderer orders work by DrawPipe queue position.
2. `ImageViewKey.mapping_gen`, `GuestSpanLease.mapping_gen`: the renderer has no mapping generation counter in these paths.
3. `GuestSpanLease.producer_seq`: no per-span producer sequence in the renderer. Ordering uses barriers (`needs_barrier`, `vk_rasterizer.cpp:2106-2107`).
4. `ReadbackReq` (all fields): no PM4 op or renderer call produces this request. The renderer's readback is internal.
5. `EopPayload.data` when `data_sel` is 3 (GpuClock64) or 4 (PerfCounter): the value is produced at signal time (`pm4_cmds.h:341-345`, `:475-482`), so it cannot be captured at record time and cannot replay.
6. `FlipPayload.vo_handle`, `buf_idx`, `flip_mode`, `flip_arg`: sourced from gnmdriver, but their consumer is the VideoOut presenter. That consumer was not traced in this pass.
7. `IndirectArgs.vertex_sgpr_offset`, `instance_sgpr_offset`: sourced from PM4, but the shader-side consumer (how the stage reads these SGPRs) was not traced.

## Notes

- Layout. Control words are the raw 32-bit image of a bitfield struct. Replay decodes them with the same header.
- Version. The wire layout of `Draw` and the new ops changed inside bundle v1 (`kBundleVersion` is still 1). Bundles written before this change do not parse. Confirm before a bump, because `test_roundtrip.cpp` relies on version 2 being rejected.
- Dispatch dims are recorded before the workgroup split (`vk_rasterizer.cpp:2300`). The replayer must apply the same split.
