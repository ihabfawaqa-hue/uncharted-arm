# UNCHARTED_BARRIER_NARROW review (read-only)

Scope: the two default-off patches in `scripts/arm64/patch_gow3_gpu.py`
(`patch_barrier_narrow`, `patch_barrier_narrow_attach`; trace helper `patch_barrier_trace`).
Reviewed against the staged tree `out/u1-translation/gow3gpu-source/gpu/shadps4/video_core/renderer_vulkan/`,
which already contains both patches (`BARRIER_NARROW` markers in vk_runtime.h/.cpp, vk_scheduler.h, vk_rasterizer.cpp).
Nothing was built, run, or edited. The lock file was not touched.

Code locations (staged tree, approximate line numbers):
- `vk_runtime.cpp`: `NativeAccessOnly` ~244, `Transit` ~251, `ImageBarriersKeepPassOpen` / `FlushBarriers(caller, may_stay_open)` ~962 and the keep-open test just before `scheduler.Record`.
- `vk_rasterizer.cpp`: `DrawRecord` flush site ~1486 (`FlushBarriers(..., true)`, after `BeginRendering(pipeline)` and `EmitVertexBuffers`, before `scheduler.BeginRendering(state)` ~1595); `BeginRenderingFull` ~3988; colour skip ~4126; depth skip ~4208; `ObjectMotion::Attach` and `IsRenderingWith` tail ~4423.
- `vk_scheduler.h`: `RenderStateContinues` ~930, `IsRenderingWith` ~936, `RenderingAttaches` ~941. `vk_scheduler.cpp`: `BeginRendering` ~81 (returns early when the scope continues), `EndRendering` ~197.
- `texture_cache/image.cpp` `Image::GetBarriers` ~284; `texture_cache/image_view.cpp` ~86 (`is_storage = ctl.depth_write_enable`).
- `vk_scene_resolution.cpp`: `NativeAccess` ~179, `Copy` ~209 (calls `scheduler.EndRendering()` at ~211), `Transition` ~196 (also ends the scope).
- `vk_object_motion.cpp`: `Attach` ~199 (motion attachment, transitioned outside the runtime tracker).

## Facts established from the code

1. `GetBarriers` emits a barrier when the layout changes OR when the last access was a write, even at the same layout. So same-layout write-then-read (for example GENERAL after imageStore) always produces a barrier with oldLayout GENERAL, which patch 1 refuses to keep open.
2. Patch 1 admits only oldLayout in {Undefined, ShaderReadOnly, TransferSrc, TransferDst}. None of those is an attachment layout, so an admitted barrier can only target images that are not attachments of the open scope, provided the tracker is accurate.
3. `RenderStateContinues` compares the full RenderState (including image views, layouts, width/height, num_layers). A draw with clears never continues. `ObjectMotion::Attach` appends the motion attachment after the colour loop; the scope-continuation test includes it.
4. Patch 2 skips a same-layout Transit only when `RenderingAttaches(view)` is true, i.e. the same view handle is already an attachment of the open scope, and the tracked layout equals the new layout. The skipped state is still bookkept through `NativeAccessOnly`. The deferred `Transit` is queued at the end of `BeginRenderingFull` whenever the scope does not continue, so a cross-scope WAW barrier is still emitted.
5. Depth layout is derived from `view_info.is_storage = ctl.depth_write_enable` (raw register). The dynamic depth-write state is `effective_depth_write && !depth_clear`, and `effective_depth_write` requires `depth_write_enable`. So a read-only view (DRO/DSRO/DROSA) can never have dynamic depth writes on. The "DSRO same layout implies no depth write" claim holds.
6. `SceneTargets::NativeAccess` may call `Copy`, which calls `scheduler.EndRendering()`. The scene-proxy paths therefore always end the scope, whether through patch 1 or 2.
7. The draw path between the flush and `BeginRendering` records no transfer or compute work. `ObjectMotion::PrepareDraw` only records inside `Attach`, which ends the scope first when it needs a barrier. `TemporalUpscaler::Run` / `RunScaled` call `EndRendering` before `RecordMotion`.

## Patch 1: keep the pass open at the draw-path flush

(a) RAW of an image written in the same pass, then sampled later in the same pass.
Writes by attachment or storage leave the tracked layout at CA, DA/DSA, FB or GENERAL. Any later sample needs a transition to SRO or GENERAL from one of those, which is not admitted, so the pass splits. Same-layout GENERAL write-then-read is also not admitted (fact 1). Verdict on this case: the split is preserved. Not a new hazard.

(b) Transitions that must not be skipped.
Patch 1 does not skip any transition. It only changes where the barrier is recorded (inside the still-open scope instead of after EndRendering). The barrier is recorded before the draw's BeginRendering, so the attachment LOAD ops of a new scope come after it. The only question is whether an in-scope image-layout barrier is legal. For VkRenderPass legacy restrictions do not apply to dynamic rendering, but the transitioned image must not be an attachment of the open instance. That holds for runtime-tracked images, because attachments are always tracked at attachment layouts. It is not enforced explicitly, though. Paths that bypass Transit (upscaler depth redirect, motion attachment, proxy attachments) are not visible to the admission test. Condition C1 below.

(c) Pending buffer barriers.
Not delayed. The memory barrier is still recorded by the same `scheduler.Record` call, before the draw, and the keep-open path does not drop it. The memory barrier is recorded inside the open scope. Its srcStage and srcAccess are unchanged (AccessBuffer). Compute writes come from a dispatch recorded earlier and ended, so they are ordered before it. Indirect draws still use the default (pass-ending) flush. Verdict: correct. The only risk is platform lowering (see f).

(d) Depth/stencil. Patch 1 admits no depth layout (DSRO/DRO/DROSA/DA/DSA are not admitted), so it is not involved.

(e) Resolve/MSAA, scene targets, backing swaps, upscaler, presenter.
- Resolve (`ResolveImage`), `SetBackingSamples`, copies and clears call `FlushBarriers()` with the default, so they still end the scope.
- Scene proxy write-back (`Copy`) and `Transition` end the scope.
- The upscaler ends the scope before recording motion work.
- Depth redirect (`depth_redirect.view/layout`) and the ObjectMotion attachment are attachments the tracker does not see. Their images are not in the admission test. If a redirected or motion image were also an admitted barrier target, the barrier would hit an attachment. Condition C1.

(f) MoltenVK / KosmicKrisp and validation.
A skipped same-layout transition emits nothing, so it adds nothing for MoltenVK to lower. An in-scope memory barrier must be lowered to a Metal encoder-level barrier on the render encoder; whether the scopes requested (compute-to-fragment and compute-to-vertex, input) are fully covered depends on the MoltenVK lowering, which I could not check here. Synchronization validation should not flag the transition itself, but it may flag a missing hazard if MoltenVK or the driver treats in-scope barriers as weaker. Not verified.

Verdict for patch 1: **SAFE WITH CONDITIONS** (not default-on yet).

- C1: in `ImageBarriersKeepPassOpen`, also refuse when any pending image barrier's `image` (VkImage, not view) is used by the open scope's colour, depth or motion attachments or any redirect view. This closes the bypass paths.
- C2: confirm MoltenVK's in-scope memory-barrier lowering, or keep the memory-only path off on MoltenVK.
- C3: run Vulkan synchronization validation over title and gameplay with the flag on.

Concrete failing scenario (if C1 is missing): an image the scope attaches through the depth redirect or motion path, whose tracked layout is SRO or Undefined (stale, because it was never tracked by the runtime), is sampled by a later draw in the same scope. The admitted SRO-to-attachment barrier would then be recorded on an active attachment. This is a hypothetical path that the code does not rule out. I did not reproduce it.

## Patch 2: skip same-layout attachment transitions inside an open, continuing scope

Colour (`BeginRenderingFull` ~4126):

(a) Same-pass RAW/WAW. The skip applies only when the same view is already an attachment of the open scope at the same CA layout. Write-after-write between two draws of one instance on the same attachment is ordered in primitive/API order by Vulkan for fixed-function attachment writes (blending, depth test, store). A later read of that attachment in the same scope needs a sample or storage transition (SRO, GENERAL, FB), which is not the same layout, so it does not skip and it splits. Input-attachment use is not used by this code path. Verdict on ordering: holds for fixed-function attachment writes only. A fragment-shader storage write to the same image cannot reach this branch (`is_bound` takes the earlier branch and splits).

(b) Required transitions. The skip requires same layout (CA to CA). Any change (FB, GENERAL, SRO, depth layouts) takes the normal Transit and splits. A clear makes `ContinuesWith` false, so the deferred Transit runs at the end of `BeginRenderingFull`.

(c) Buffers. Not affected; patch 2 only touches image attachments.

(d) Depth (`BeginRenderingFull` ~4208). New layouts come from `is_storage` (fact 5). Writes use DA/DSA, read-only uses DRO/DSRO/DROSA. Same layout DSRO implies no depth or stencil write. Same layout DA/DSA means depth writes on both draws; primitive order orders them and the depth test reads the earlier value in order. Same-layout DROSA means stencil writes on both draws (the layout encodes stencil_write). Verdict: the "DSRO same-layout" claim holds.

(e) Resolve/MSAA, scene targets, backing swaps, upscaler, presenter.
- Scene proxies: when `reduced`, the attachment is a proxy view, so `RenderingAttaches` on the native view is false and the skip does not apply. Copy/Transition end the scope anyway.
- Depth redirect: the attachment is replaced after the decision. The skipped native transit is either not continued (deferred Transit is queued) or the state differs, so the barrier is emitted. Correct, but worth a test.
- Motion attachment (ObjectMotion) is appended after the colour loop and is part of the continuation test. Its own barrier is unchanged.
- `NativeAccessOnly` followed by the deferred `Transit` calls `NativeAccess` twice on a cross-scope change. `NativeWrite` is idempotent, so this is harmless but untidy.
- Backing swaps end the scope via the default flush.

(f) MoltenVK / validation. A skipped same-layout write emits no barrier, and writes to the same render target in one Metal encoder are ordered, so this path should be safer on MoltenVK than patch 1. Synchronization validation should not flag ordered attachment writes. Not verified on hardware.

Verdict for patch 2: **SAFE WITH CONDITIONS** (not default-on yet).

- C4: identify attachments by image as well as view in `RenderingAttaches`, or confirm aliased views of one image always fail the view-handle test (they do fail it, so this is defensive).
- C5: validation run (synchronization and core) on title and gameplay, with `UNCHARTED_BARRIER_NARROW=1` on vs off, comparing frame hashes for deterministic frames.

No concrete failing scenario was found for patch 2 in the code as written.

## Summary of verdicts

| Patch | Verdict | Minimum guard |
|---|---|---|
| 1. keep pass open for UNDEF/SRO/TS/TD barriers | SAFE WITH CONDITIONS | Refuse when a pending barrier's VkImage is used by any open-scope attachment (colour, depth, motion, redirect). MoltenVK memory-barrier check. |
| 2. skip same-layout attachment transit in open scope | SAFE WITH CONDITIONS | Validation run; defensive image-level identity check. |

Neither should be default-on until the validation run in C3 and C5 passes.

## Visual symptoms to look for when testing with the flag on

- Sampled render targets or G-buffers that show last frame or partial data in the frame they were written (stale reads after a split was removed). Watch lighting passes and screen-space effects.
- Temporal artefacts (ghosting, trailing, shimmer) in TAA or the upscaler, if motion or depth history is read before it is written in the same scope.
- Garbage, black, or stretched geometry on objects whose vertex or index data is written by compute (skinning, particles). That points at a lost memory barrier.
- Z-fighting or wrong occlusion after depth-only or read-only depth passes.
- Wrong blending or accumulation in HUD or overlay layers drawn over the same target (WAW ordering assumption).
- Flicker that appears only on one GPU family (MoltenVK lowering), or only under the upscaler.
- Frame-capture and debug target dumps showing stale images, since pass boundaries moved.

## Not verified

- Nothing was built or run, per the task constraints. The pass-count and fps numbers were not reproduced.
- Vulkan validation output, MoltenVK barrier lowering and KosmicKrisp behaviour were reasoned about, not tested.
- The unmodified baseline was reconstructed from the patch text and the staged code. The reference copy under `third_party/gow3gpu` is not a pristine pre-patch source (it also carries unrelated patches), so it was used only for orientation.
