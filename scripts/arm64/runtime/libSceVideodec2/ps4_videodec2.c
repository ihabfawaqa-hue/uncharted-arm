// SPDX-License-Identifier: GPL-2.0-or-later
// libSceVideodec2 for the ARM64 host runtime: H.264/HEVC access units decoded by FFmpeg into the
// game's NV12 frame buffers. Structures, sizes and behaviour follow shadPS4's videodec2 as used
// by the Uncharted PC port (gpu/shadps4/core/libraries/videodec/videodec2*.cpp); every guest
// pointer is range-checked and a picture larger than the game's frame buffer is an error code
// instead of an overflow.
//
// Guest memory is written only through recomp_guest_memory_write(), which notifies the GPU page
// tracker. Pictures are staged in host memory under g_vdec2_mutex and copied to the guest after
// the mutex is released.
//
// Installed into runtime/modules/libSceVideodec2 by scripts/arm64/patch_generated_runtime.py.
#include "recomp_runtime.h"

#include <libavcodec/avcodec.h>
#include <libavutil/error.h>
#include <libavutil/frame.h>
#include <libswscale/swscale.h>

#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define VDEC2_OK 0
#define VDEC2_ERROR_API_FAIL ((int32_t)0x811D0100)
#define VDEC2_ERROR_STRUCT_SIZE ((int32_t)0x811D0101)
#define VDEC2_ERROR_ARGUMENT_POINTER ((int32_t)0x811D0102)
#define VDEC2_ERROR_DECODER_INSTANCE ((int32_t)0x811D0103)
#define VDEC2_ERROR_MEMORY_POINTER ((int32_t)0x811D0105)
#define VDEC2_ERROR_FRAME_BUFFER_SIZE ((int32_t)0x811D0106)
#define VDEC2_ERROR_FRAME_BUFFER_POINTER ((int32_t)0x811D0107)
#define VDEC2_ERROR_ACCESS_UNIT_SIZE ((int32_t)0x811D010D)
#define VDEC2_ERROR_ACCESS_UNIT_POINTER ((int32_t)0x811D010E)
#define VDEC2_ERROR_CONFIG_INFO ((int32_t)0x811D0200)
#define VDEC2_ERROR_COMPUTE_PIPE_ID ((int32_t)0x811D0201)
#define VDEC2_ERROR_COMPUTE_QUEUE_ID ((int32_t)0x811D0202)

#define VDEC2_CODEC_AVC 1u
#define VDEC2_CODEC_HEVC 974921u
#define VDEC2_MIN_MEMORY (16ull * 1024ull * 1024ull)
#define VDEC2_MAX_ACCESS_UNIT (64ull * 1024ull * 1024ull)
#define VDEC2_MAX_PICTURE_DIM 8192u
#define VDEC2_PITCH_ALIGN 64u
#define VDEC2_HEIGHT_ALIGN 64u
#define VDEC2_MAX_DECODERS 8
// Handle layout: bits 0-7 slot, bits 8-31 generation (bumped on every create of the slot),
// bits 32-63 tag "VDEC". The tag keeps every handle far above any guest address.
#define VDEC2_HANDLE_TAG 0x5644454300000000ull
#define VDEC2_HANDLE_TAG_HI 0x56444543u
#define VDEC2_HANDLE_GEN_SHIFT 8
#define VDEC2_HANDLE_GEN_MASK 0xffffffu
// Decoded pictures waiting for the game's Decode/Flush calls (one is returned per call).
#define VDEC2_QUEUE_CAP 64

typedef struct {
  uint64_t this_size;
  uint32_t resource_type, codec_type, profile, max_level;
  int32_t max_frame_width, max_frame_height, max_dpb_frame_count;
  uint32_t decode_pipeline_depth;
  uint64_t compute_queue, cpu_affinity_mask;
  int32_t cpu_thread_priority;
  uint8_t optimize_progressive_video, check_memory_type, reserved0, reserved1;
  uint64_t extra_config_info;
} Vdec2ConfigInfo;

typedef struct {
  uint64_t this_size, cpu_memory_size, cpu_memory, gpu_memory_size, gpu_memory;
  uint64_t cpu_gpu_memory_size, cpu_gpu_memory, max_frame_buffer_size;
  uint32_t frame_buffer_alignment, reserved0;
} Vdec2MemoryInfo;

typedef struct {
  uint64_t this_size, au_data, au_size, pts_data, dts_data, attached_data;
} Vdec2InputData;

typedef struct {
  uint64_t this_size;
  uint8_t is_valid, is_error_frame, picture_count;
  uint32_t codec_type, frame_width, frame_pitch, frame_height;
  uint64_t frame_buffer, frame_buffer_size;
  uint32_t frame_format, frame_pitch_in_bytes;
} Vdec2OutputInfo;

typedef struct {
  uint64_t this_size, frame_buffer, frame_buffer_size;
  uint8_t is_accepted;
} Vdec2FrameBuffer;

typedef struct {
  uint64_t this_size, cpu_gpu_memory_size, cpu_gpu_memory;
} Vdec2ComputeMemoryInfo;

typedef struct {
  uint64_t this_size;
  uint16_t compute_pipe_id, compute_queue_id;
  uint8_t check_memory_type, reserved0;
  uint16_t reserved1;
} Vdec2ComputeConfigInfo;

// Common prefix of the AVC (0x78 bytes) and HEVC (0xB8 bytes) picture info blocks.
typedef struct {
  uint64_t this_size;
  uint8_t is_valid;
  uint64_t pts_data, dts_data, attached_data;
} Vdec2PictureInfoHead;

#define VDEC2_AVC_INFO_SIZE 0x78u
#define VDEC2_HEVC_INFO_SIZE 0xB8u
// Offsets of frame_crop_left_offset in each block (shadPS4 layouts).
#define VDEC2_AVC_CROP_LEFT 56u
#define VDEC2_HEVC_CROP_LEFT 0xA8u

_Static_assert(sizeof(Vdec2ConfigInfo) == 0x48 && sizeof(Vdec2MemoryInfo) == 0x48 &&
                   sizeof(Vdec2InputData) == 0x30 && sizeof(Vdec2OutputInfo) == 0x38 &&
                   sizeof(Vdec2FrameBuffer) == 0x20 && sizeof(Vdec2ComputeMemoryInfo) == 0x18 &&
                   sizeof(Vdec2ComputeConfigInfo) == 0x10 && sizeof(Vdec2PictureInfoHead) == 40,
               "Videodec2 guest layouts");

typedef struct {
  int in_use;
  int draining;  // end of stream has been sent to the codec (Flush)
  int eof;       // the codec returned AVERROR_EOF: every frame of the drain is queued
  AVCodecContext *codec;
  AVPacket *packet;
  AVFrame *queue[VDEC2_QUEUE_CAP];  // decoded frames in output order
  unsigned queue_head, queue_count;
  AVFrame *nv12;
  struct SwsContext *sws;
  uint64_t decoded, calls;
} Vdec2Decoder;

static Vdec2Decoder g_decoders[VDEC2_MAX_DECODERS];
static uint32_t g_slot_generation[VDEC2_MAX_DECODERS];
static pthread_mutex_t g_vdec2_mutex = PTHREAD_MUTEX_INITIALIZER;

static void *guest_ptr(GuestContext *ctx, uint64_t addr, uint64_t size) {
  if (!ctx || !ctx->mem_base || !addr || addr > ctx->mem_size || size > ctx->mem_size - addr)
    return NULL;
  return ctx->mem_base + addr;
}

static void finish(GuestContext *ctx, int32_t result) {
  ctx->rax = (uint64_t)(int64_t)result;
  ctx->rsp += 8;
}

static uint32_t align_up(uint32_t value, uint32_t to) { return (value + to - 1) & ~(to - 1); }

// Must be called with g_vdec2_mutex held.
static Vdec2Decoder *decoder_from_handle(uint64_t handle) {
  if ((handle >> 32) != VDEC2_HANDLE_TAG_HI) return NULL;
  const uint64_t slot = handle & 0xff;
  const uint32_t generation = (uint32_t)((handle >> VDEC2_HANDLE_GEN_SHIFT) & VDEC2_HANDLE_GEN_MASK);
  if (slot >= VDEC2_MAX_DECODERS || !g_decoders[slot].in_use ||
      g_slot_generation[slot] != generation)
    return NULL;
  return &g_decoders[slot];
}

static uint32_t next_generation(unsigned slot) {
  uint32_t generation = (g_slot_generation[slot] + 1) & VDEC2_HANDLE_GEN_MASK;
  if (generation == 0) generation = 1;
  g_slot_generation[slot] = generation;
  return generation;
}

static void queue_clear(Vdec2Decoder *d) {
  while (d->queue_count) {
    av_frame_free(&d->queue[d->queue_head]);
    d->queue_head = (d->queue_head + 1) % VDEC2_QUEUE_CAP;
    d->queue_count--;
  }
  d->queue_head = 0;
}

// Returns the oldest queued frame (ownership passes to the caller) or NULL.
static AVFrame *queue_pop(Vdec2Decoder *d) {
  if (!d->queue_count) return NULL;
  AVFrame *frame = d->queue[d->queue_head];
  d->queue[d->queue_head] = NULL;
  d->queue_head = (d->queue_head + 1) % VDEC2_QUEUE_CAP;
  d->queue_count--;
  return frame;
}

// Receives one frame from the codec into the queue. Returns 1 when a frame was queued, 0 when
// the codec needs more input (or the queue is full), -1 at end of stream, -2 on a codec error.
static int pull_frame(Vdec2Decoder *d) {
  if (d->eof) return -1;
  if (d->queue_count == VDEC2_QUEUE_CAP) return 0;
  AVFrame *frame = av_frame_alloc();
  if (!frame) return -2;
  const int ret = avcodec_receive_frame(d->codec, frame);
  if (ret == 0) {
    d->queue[(d->queue_head + d->queue_count) % VDEC2_QUEUE_CAP] = frame;
    d->queue_count++;
    return 1;
  }
  av_frame_free(&frame);
  if (ret == AVERROR(EAGAIN)) return 0;
  if (ret == AVERROR_EOF) {
    d->eof = 1;
    return -1;
  }
  return -2;
}

// Sends a packet (NULL starts the drain). On EAGAIN the codec's output is moved into the queue
// and the same packet is sent again, so no access unit is dropped. Returns the last send result.
static int send_to_codec(Vdec2Decoder *d, const AVPacket *packet) {
  for (;;) {
    const int ret = avcodec_send_packet(d->codec, packet);
    if (ret != AVERROR(EAGAIN)) return ret;
    if (pull_frame(d) != 1) return ret;
  }
}

static void decoder_release(Vdec2Decoder *d) {
  queue_clear(d);
  avcodec_free_context(&d->codec);
  av_packet_free(&d->packet);
  av_frame_free(&d->nv12);
  sws_freeContext(d->sws);
  memset(d, 0, sizeof(*d));
}

void shim_sceVideodec2QueryComputeMemoryInfo(GuestContext *ctx) {
  const Vdec2ComputeMemoryInfo *guest = guest_ptr(ctx, ctx->rdi, sizeof(*guest));
  if (!guest) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  if (guest->this_size != sizeof(*guest)) return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  Vdec2ComputeMemoryInfo info = *guest;
  info.cpu_gpu_memory = 0;
  info.cpu_gpu_memory_size = VDEC2_MIN_MEMORY;
  if (!recomp_guest_memory_write(ctx, ctx->rdi, &info, sizeof(info)))
    return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  finish(ctx, VDEC2_OK);
}

void shim_sceVideodec2AllocateComputeQueue(GuestContext *ctx) {
  const Vdec2ComputeConfigInfo *cfg = guest_ptr(ctx, ctx->rdi, sizeof(*cfg));
  const Vdec2ComputeMemoryInfo *mem = guest_ptr(ctx, ctx->rsi, sizeof(*mem));
  const void *queue = guest_ptr(ctx, ctx->rdx, sizeof(uint64_t));
  if (!cfg || !mem || !queue) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  if (cfg->this_size != sizeof(*cfg) || mem->this_size != sizeof(*mem))
    return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  if (cfg->reserved0 || cfg->reserved1) return finish(ctx, VDEC2_ERROR_CONFIG_INFO);
  if (cfg->compute_pipe_id > 4) return finish(ctx, VDEC2_ERROR_COMPUTE_PIPE_ID);
  if (cfg->compute_queue_id > 7) return finish(ctx, VDEC2_ERROR_COMPUTE_QUEUE_ID);
  if (!mem->cpu_gpu_memory) return finish(ctx, VDEC2_ERROR_MEMORY_POINTER);
  // The real library returns a pointer to memory inside cpuGpuMemory.
  const uint64_t result_queue = mem->cpu_gpu_memory;
  if (!recomp_guest_memory_write(ctx, ctx->rdx, &result_queue, sizeof(result_queue)))
    return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  finish(ctx, VDEC2_OK);
}

void shim_sceVideodec2ReleaseComputeQueue(GuestContext *ctx) { finish(ctx, VDEC2_OK); }

void shim_sceVideodec2QueryDecoderMemoryInfo(GuestContext *ctx) {
  const Vdec2ConfigInfo *cfg = guest_ptr(ctx, ctx->rdi, sizeof(*cfg));
  const Vdec2MemoryInfo *guest = guest_ptr(ctx, ctx->rsi, sizeof(*guest));
  if (!cfg || !guest) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  if (cfg->this_size != sizeof(*cfg) || guest->this_size != sizeof(*guest))
    return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  int32_t width = 1920, height = 1080;
  if (cfg->max_frame_width > 0 && cfg->max_frame_height > 0) {
    width = cfg->max_frame_width;
    height = cfg->max_frame_height;
  } else if (cfg->max_level >= 150) {
    width = 3840;
    height = 2160;
  }
  if (width > (int32_t)VDEC2_MAX_PICTURE_DIM || height > (int32_t)VDEC2_MAX_PICTURE_DIM)
    return finish(ctx, VDEC2_ERROR_CONFIG_INFO);
  const uint64_t pixels = (uint64_t)align_up((uint32_t)width, 64) * align_up((uint32_t)height, 64);
  const uint64_t frame_size = pixels * 3 / 2;
  Vdec2MemoryInfo mem = *guest;
  mem.cpu_memory = 0;
  mem.gpu_memory = 0;
  mem.cpu_gpu_memory = 0;
  mem.cpu_memory_size = VDEC2_MIN_MEMORY;
  mem.gpu_memory_size = VDEC2_MIN_MEMORY;
  mem.cpu_gpu_memory_size = VDEC2_MIN_MEMORY;
  mem.max_frame_buffer_size = ((frame_size + 255) & ~255ull) + 0x4000;
  mem.frame_buffer_alignment = 0x100;
  if (!recomp_guest_memory_write(ctx, ctx->rsi, &mem, sizeof(mem)))
    return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  finish(ctx, VDEC2_OK);
}

void shim_sceVideodec2CreateDecoder(GuestContext *ctx) {
  const Vdec2ConfigInfo *cfg = guest_ptr(ctx, ctx->rdi, sizeof(*cfg));
  const Vdec2MemoryInfo *mem = guest_ptr(ctx, ctx->rsi, sizeof(*mem));
  const void *out = guest_ptr(ctx, ctx->rdx, sizeof(uint64_t));
  if (!cfg || !mem || !out) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  if (cfg->this_size != sizeof(*cfg) || mem->this_size != sizeof(*mem))
    return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  if (cfg->codec_type != VDEC2_CODEC_AVC && cfg->codec_type != VDEC2_CODEC_HEVC)
    return finish(ctx, VDEC2_ERROR_CONFIG_INFO);

  int32_t result = VDEC2_ERROR_API_FAIL;
  uint64_t handle = 0;
  pthread_mutex_lock(&g_vdec2_mutex);
  int slot = -1;
  for (int i = 0; i < VDEC2_MAX_DECODERS; ++i) {
    if (!g_decoders[i].in_use) {
      slot = i;
      break;
    }
  }
  if (slot >= 0) {
    Vdec2Decoder *d = &g_decoders[slot];
    const AVCodec *codec = avcodec_find_decoder(
        cfg->codec_type == VDEC2_CODEC_AVC ? AV_CODEC_ID_H264 : AV_CODEC_ID_HEVC);
    d->codec = codec ? avcodec_alloc_context3(codec) : NULL;
    d->packet = av_packet_alloc();
    if (d->codec && d->packet) {
      if (cfg->max_frame_width > 0 && cfg->max_frame_height > 0) {
        d->codec->width = cfg->max_frame_width;
        d->codec->height = cfg->max_frame_height;
      }
      d->codec->flags |= AV_CODEC_FLAG_COPY_OPAQUE;
      if (avcodec_open2(d->codec, codec, NULL) == 0) {
        d->in_use = 1;
        handle = VDEC2_HANDLE_TAG | ((uint64_t)next_generation((unsigned)slot)
                                     << VDEC2_HANDLE_GEN_SHIFT) |
                 (uint64_t)slot;
        result = VDEC2_OK;
      }
    }
    if (result != VDEC2_OK) decoder_release(d);
  }
  pthread_mutex_unlock(&g_vdec2_mutex);

  if (result == VDEC2_OK && !recomp_guest_memory_write(ctx, ctx->rdx, &handle, sizeof(handle))) {
    // The game never learned the handle: undo the create.
    pthread_mutex_lock(&g_vdec2_mutex);
    Vdec2Decoder *d = decoder_from_handle(handle);
    if (d) decoder_release(d);
    pthread_mutex_unlock(&g_vdec2_mutex);
    result = VDEC2_ERROR_ARGUMENT_POINTER;
  }
  fprintf(stderr, "[videodec2] create codec=%u %dx%d -> 0x%x\n", cfg->codec_type,
          cfg->max_frame_width, cfg->max_frame_height, (uint32_t)result);
  finish(ctx, result);
}

void shim_sceVideodec2DeleteDecoder(GuestContext *ctx) {
  int32_t result = VDEC2_ERROR_DECODER_INSTANCE;
  pthread_mutex_lock(&g_vdec2_mutex);
  Vdec2Decoder *d = decoder_from_handle(ctx->rdi);
  if (d) {
    fprintf(stderr, "[videodec2] delete: %llu pictures from %llu calls\n",
            (unsigned long long)d->decoded, (unsigned long long)d->calls);
    decoder_release(d);
    result = VDEC2_OK;
  }
  pthread_mutex_unlock(&g_vdec2_mutex);
  finish(ctx, result);
}

// Convert a decoded frame to NV12 when needed; returns the frame to copy from.
static AVFrame *as_nv12(Vdec2Decoder *d, AVFrame *frame) {
  if (frame->format == AV_PIX_FMT_NV12) return frame;
  if (d->nv12 && (d->nv12->width != frame->width || d->nv12->height != frame->height))
    av_frame_free(&d->nv12);
  if (!d->nv12) {
    d->nv12 = av_frame_alloc();
    if (!d->nv12) return NULL;
    d->nv12->format = AV_PIX_FMT_NV12;
    d->nv12->width = frame->width;
    d->nv12->height = frame->height;
    if (av_frame_get_buffer(d->nv12, 0) < 0) {
      av_frame_free(&d->nv12);
      return NULL;
    }
  }
  d->sws = sws_getCachedContext(d->sws, frame->width, frame->height,
                                (enum AVPixelFormat)frame->format, frame->width, frame->height,
                                AV_PIX_FMT_NV12, SWS_FAST_BILINEAR, NULL, NULL, NULL);
  if (!d->sws || sws_scale(d->sws, (const uint8_t *const *)frame->data, frame->linesize, 0,
                           frame->height, d->nv12->data, d->nv12->linesize) < 0)
    return NULL;
  return d->nv12;
}

// Stage a decoded frame as NV12 plus its picture info block, in host memory, for copying to the
// guest frame buffer at fb_base. Must be called with g_vdec2_mutex held. On success *staged owns
// the bytes (picture then info block) and out describes the picture (frame_buffer is set by the
// caller).
static int32_t build_picture(Vdec2Decoder *d, AVFrame *frame, uint64_t fb_base, uint64_t capacity,
                             uint8_t **staged, size_t *staged_size, Vdec2OutputInfo *out) {
  AVFrame *src = as_nv12(d, frame);
  if (!src || src->width <= 0 || src->height <= 0) return VDEC2_ERROR_API_FAIL;
  if ((uint32_t)src->width > VDEC2_MAX_PICTURE_DIM || (uint32_t)src->height > VDEC2_MAX_PICTURE_DIM)
    return VDEC2_ERROR_API_FAIL;
  const int is_avc = d->codec->codec_id == AV_CODEC_ID_H264;
  const uint32_t info_size = is_avc ? VDEC2_AVC_INFO_SIZE : VDEC2_HEVC_INFO_SIZE;
  const uint32_t width = (uint32_t)src->width, height = (uint32_t)src->height;
  const uint32_t pitch = align_up(width, VDEC2_PITCH_ALIGN);
  const uint32_t rows = align_up(height, VDEC2_HEIGHT_ALIGN);
  const uint64_t picture_size = (uint64_t)pitch * rows * 3 / 2;
  if (!fb_base) return VDEC2_ERROR_FRAME_BUFFER_POINTER;
  if (picture_size + info_size > capacity) return VDEC2_ERROR_FRAME_BUFFER_SIZE;
  uint8_t *buf = calloc(1, (size_t)(picture_size + info_size));
  if (!buf) return VDEC2_ERROR_API_FAIL;

  uint8_t *luma = buf, *chroma = buf + (uint64_t)pitch * rows;
  for (uint32_t y = 0; y < rows; ++y) {
    const uint32_t sy = y < height ? y : height - 1; // extend the last row into the crop space
    memcpy(luma + (uint64_t)y * pitch, src->data[0] + (size_t)sy * src->linesize[0], width);
  }
  const uint32_t chroma_rows = rows / 2, src_chroma_rows = (height + 1) / 2;
  for (uint32_t y = 0; y < chroma_rows; ++y) {
    const uint32_t sy = y < src_chroma_rows ? y : src_chroma_rows - 1;
    memcpy(chroma + (uint64_t)y * pitch, src->data[1] + (size_t)sy * src->linesize[1],
           (width + 1) & ~1u);
  }

  // The picture info block lives right after the picture, where sceVideodec2GetPictureInfo reads it.
  uint8_t *info = buf + picture_size;
  Vdec2PictureInfoHead head = {0};
  head.is_valid = 1;
  head.pts_data = (uint64_t)frame->pts;
  head.dts_data = frame->pkt_dts < 0 ? 0 : (uint64_t)frame->pkt_dts;
  head.attached_data = (uint64_t)(uintptr_t)frame->opaque;
  memcpy(info, &head, sizeof(head));
  const uint32_t crop[4] = {0, pitch - width, 0, rows - height}; // left, right, top, bottom
  memcpy(info + (is_avc ? VDEC2_AVC_CROP_LEFT : VDEC2_HEVC_CROP_LEFT), crop, sizeof(crop));

  out->is_valid = 1;
  out->is_error_frame = 0;
  out->picture_count = 1;
  out->codec_type = is_avc ? VDEC2_CODEC_AVC : VDEC2_CODEC_HEVC;
  out->frame_width = align_up(width, 16);
  out->frame_pitch = pitch;
  out->frame_height = rows;
  out->frame_buffer_size = picture_size;
  if (out->this_size == sizeof(*out)) {
    out->frame_format = 0;
    out->frame_pitch_in_bytes = pitch;
  }
  *staged = buf;
  *staged_size = (size_t)(picture_size + info_size);
  d->decoded++;
  return VDEC2_OK;
}

// Decode one access unit. The unit is always consumed (sent to the codec, retried after the
// queue is emptied on EAGAIN), so it is never dropped. Output is queued and popped by the caller.
// Must be called with g_vdec2_mutex held.
static int32_t feed_access_unit(Vdec2Decoder *d, GuestContext *ctx,
                                const Vdec2InputData *input) {
  if (!input->au_data) return VDEC2_ERROR_ACCESS_UNIT_POINTER;
  if (input->au_size == 0 || input->au_size > VDEC2_MAX_ACCESS_UNIT)
    return VDEC2_ERROR_ACCESS_UNIT_SIZE;
  uint8_t *au = guest_ptr(ctx, input->au_data, input->au_size);
  if (!au) return VDEC2_ERROR_ACCESS_UNIT_POINTER;

  if (d->draining) {
    // The codec takes no input after end of stream. Keep its remaining frames (in order) in the
    // queue, then reopen it for the new data.
    int pulled;
    do {
      pulled = pull_frame(d);
    } while (pulled == 1);
    if (!d->eof) return VDEC2_ERROR_API_FAIL;
    avcodec_flush_buffers(d->codec);
    d->eof = 0;
    d->draining = 0;
  }

  av_packet_unref(d->packet);
  d->packet->data = au;
  d->packet->size = (int)input->au_size;
  d->packet->pts = (int64_t)input->pts_data;
  d->packet->dts = (int64_t)input->dts_data;
  d->packet->opaque = (void *)(uintptr_t)input->attached_data;
  const int ret = send_to_codec(d, d->packet);
  d->packet->data = NULL; // the guest buffer is only valid for this call
  d->packet->size = 0;
  if (ret < 0) {
    if (d->calls < 8)
      fprintf(stderr, "[videodec2] decode failed (ffmpeg %d)\n", ret);
    return VDEC2_ERROR_API_FAIL;
  }

  int pulled;
  do {
    pulled = pull_frame(d);
  } while (pulled == 1);
  if (pulled == -2 && d->queue_count == 0) return VDEC2_ERROR_API_FAIL;
  return VDEC2_OK;
}

// Start (once) or continue the drain. Each call queues at most one new frame, so one picture is
// returned per Flush call until the codec reports end of stream.
// Must be called with g_vdec2_mutex held.
static int32_t flush_step(Vdec2Decoder *d) {
  if (!d->draining) {
    const int ret = send_to_codec(d, NULL);
    if (ret < 0 && ret != AVERROR_EOF) return VDEC2_ERROR_API_FAIL;
    d->draining = 1;
  }
  if (d->queue_count == 0) pull_frame(d);
  return VDEC2_OK;
}

// Writes an output block of out_size bytes (0x30 for the older struct, 0x38 otherwise).
static int32_t decode_or_flush(GuestContext *ctx, uint64_t handle, uint64_t input_addr,
                               uint64_t fb_addr, uint64_t out_addr, int flush) {
  const Vdec2FrameBuffer *fb_guest = guest_ptr(ctx, fb_addr, sizeof(*fb_guest));
  // Older SDKs pass an output block without the two trailing fields (0x30 bytes).
  const Vdec2OutputInfo *out_guest = guest_ptr(ctx, out_addr, 0x30);
  const Vdec2InputData *input = flush ? NULL : guest_ptr(ctx, input_addr, sizeof(*input));
  if (!fb_guest || !out_guest || (!flush && !input)) return VDEC2_ERROR_ARGUMENT_POINTER;
  if (fb_guest->this_size != sizeof(*fb_guest) ||
      (out_guest->this_size | 8) != sizeof(*out_guest) ||
      (!flush && input->this_size != sizeof(*input)))
    return VDEC2_ERROR_STRUCT_SIZE;
  const uint32_t out_size = out_guest->this_size == sizeof(*out_guest) ? sizeof(*out_guest) : 0x30;
  if (!guest_ptr(ctx, out_addr, out_size)) return VDEC2_ERROR_ARGUMENT_POINTER;

  // Work on host copies; the guest structs are written back once, after the mutex is released.
  const Vdec2FrameBuffer fb = *fb_guest;
  if (!fb.frame_buffer) return VDEC2_ERROR_FRAME_BUFFER_POINTER;
  Vdec2OutputInfo out = {0};
  memcpy(&out, out_guest, out_size);
  out.is_valid = 0;
  out.picture_count = 0;

  int32_t result = VDEC2_OK;
  uint8_t *staged = NULL;
  size_t staged_size = 0;
  uint8_t accepted = 0;
  pthread_mutex_lock(&g_vdec2_mutex);
  Vdec2Decoder *d = decoder_from_handle(handle);
  if (!d) {
    result = VDEC2_ERROR_DECODER_INSTANCE;
  } else {
    d->calls++;
    result = flush ? flush_step(d) : feed_access_unit(d, ctx, input);
    if (result == VDEC2_OK) {
      AVFrame *picture = queue_pop(d);
      if (picture) {
        result = build_picture(d, picture, fb.frame_buffer, fb.frame_buffer_size, &staged,
                               &staged_size, &out);
        av_frame_free(&picture);
        if (result == VDEC2_OK) out.frame_buffer = fb.frame_buffer;
      }
    }
    if (result != VDEC2_OK && d->calls < 8)
      fprintf(stderr, "[videodec2] %s failed: 0x%x\n", flush ? "flush" : "decode",
              (uint32_t)result);
  }
  pthread_mutex_unlock(&g_vdec2_mutex);

  if (staged) {
    // One write covers the picture and its info block; recomp_guest_memory_write notifies the
    // GPU tracker of the bytes it wrote.
    if (recomp_guest_memory_write(ctx, fb.frame_buffer, staged, staged_size)) {
      accepted = 1;
    } else {
      result = VDEC2_ERROR_FRAME_BUFFER_POINTER;
      out.is_valid = 0;
      out.picture_count = 0;
    }
    free(staged);
  }
  if (!recomp_guest_memory_write(ctx, fb_addr + offsetof(Vdec2FrameBuffer, is_accepted),
                                 &accepted, sizeof(accepted)))
    result = VDEC2_ERROR_ARGUMENT_POINTER;
  if (!recomp_guest_memory_write(ctx, out_addr, &out, out_size))
    result = VDEC2_ERROR_ARGUMENT_POINTER;
  return result;
}

void shim_sceVideodec2Decode(GuestContext *ctx) {
  if (!ctx->rdi) return finish(ctx, VDEC2_ERROR_DECODER_INSTANCE);
  finish(ctx, decode_or_flush(ctx, ctx->rdi, ctx->rsi, ctx->rdx, ctx->rcx, 0));
}

void shim_sceVideodec2Flush(GuestContext *ctx) {
  if (!ctx->rdi) return finish(ctx, VDEC2_ERROR_DECODER_INSTANCE);
  finish(ctx, decode_or_flush(ctx, ctx->rdi, 0, ctx->rsi, ctx->rdx, 1));
}

void shim_sceVideodec2Reset(GuestContext *ctx) {
  int32_t result = VDEC2_ERROR_DECODER_INSTANCE;
  pthread_mutex_lock(&g_vdec2_mutex);
  Vdec2Decoder *d = decoder_from_handle(ctx->rdi);
  if (d) {
    // Pictures queued before the reset belong to the old stream.
    queue_clear(d);
    avcodec_flush_buffers(d->codec);
    d->draining = 0;
    d->eof = 0;
    result = VDEC2_OK;
  }
  pthread_mutex_unlock(&g_vdec2_mutex);
  finish(ctx, result);
}

void shim_sceVideodec2GetPictureInfo(GuestContext *ctx) {
  const Vdec2OutputInfo *out = guest_ptr(ctx, ctx->rdi, 0x30);
  if (!out) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  if ((out->this_size | 8) != sizeof(*out)) return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  if (out->picture_count == 0 || !ctx->rsi) return finish(ctx, VDEC2_OK);
  const uint64_t info_addr = out->frame_buffer + out->frame_buffer_size;
  if (info_addr < out->frame_buffer) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER); // wrapped
  const uint64_t *first = guest_ptr(ctx, ctx->rsi, sizeof(uint64_t));
  if (!first) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  const uint64_t size = *first;
  if (size < sizeof(uint64_t) || size > VDEC2_HEVC_INFO_SIZE)
    return finish(ctx, VDEC2_ERROR_STRUCT_SIZE);
  const uint8_t *src = guest_ptr(ctx, info_addr, size);
  if (!src || !guest_ptr(ctx, ctx->rsi, size)) return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  // Copy the requested picture data, keeping the caller's size field.
  uint8_t copy[VDEC2_HEVC_INFO_SIZE];
  memcpy(copy, src, size);
  if (size > sizeof(uint64_t) &&
      !recomp_guest_memory_write(ctx, ctx->rsi + sizeof(uint64_t), copy + sizeof(uint64_t),
                                 size - sizeof(uint64_t)))
    return finish(ctx, VDEC2_ERROR_ARGUMENT_POINTER);
  finish(ctx, VDEC2_OK);
}
