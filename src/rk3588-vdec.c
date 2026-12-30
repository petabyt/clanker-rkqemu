/* Experimental VDPU381 front end: host-backed H.264 and VP9 decode. */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/host-utils.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "hw/core/sysbus.h"
#include "hw/core/irq.h"
#include "system/address-spaces.h"
#include "trace/trace-hw_arm.h"
#include "qapi/error.h"
#include "rk3588-vdec.h"
#include <dlfcn.h>

#if __has_include(<libavcodec/avcodec.h>) && __has_include(<libavutil/frame.h>)
#include <libavcodec/avcodec.h>
#include <libavutil/frame.h>
#define RK_VDEC_HAVE_AV_HEADERS 1
#else
#define RK_VDEC_HAVE_AV_HEADERS 0
#endif

#define TYPE_RK3588_VDEC "rk3588-vdec-experimental"
OBJECT_DECLARE_SIMPLE_TYPE(RkVdecState, RK3588_VDEC)

/* VDPU381 register interface used by the vendor Linux driver's reset path. */
#define RK_VDEC_IMPORTANT       0x2c
#define RK_VDEC_SOFT_RESET      (1u << 20)
#define RK_VDEC_INT_STATUS      0x380
#define RK_VDEC_RESET_READY     (1u << 9)
#define RK_VDEC_DEBUG_INT       0x440
#define RK_VDEC_BUS_IDLE        (1u << 0)

struct RkVdecState {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    qemu_irq irq;
    RkIommuState *iommu;
    uint32_t regs[0x500 / 4];
#if RK_VDEC_HAVE_AV_HEADERS
/* Bound host allocations independently of guest register and SPS values.
 * H.264 Level 6 allows 139264 macroblocks; 8K UHD fits within this budget. */
#define RK_VDEC_MAX_DIMENSION   8192u
#define RK_VDEC_MAX_PIXELS      (139264u * 16 * 16)
#define RK_VDEC_MAX_STREAM     (16u * MiB)

    AVCodecContext *session_ctx;
    AVFrame *session_last;
    void *session_lib, *session_util;
    void (*session_free_ctx)(AVCodecContext **);
    void (*session_free_frame)(AVFrame **);
    unsigned session_count;
    bool session_packed;

    AVCodecContext *vp9_ctx;
    void *vp9_lib, *vp9_util;
    void (*vp9_free_ctx)(AVCodecContext **);
    uint32_t vp9_refs[8];
    unsigned vp9_valid_refs;
#endif
    uint32_t idr_dst, idr_pps;
    uint8_t idr_params[48];
};

static void rk_vdec_reset(DeviceState *dev);

#if RK_VDEC_HAVE_AV_HEADERS
static void rk_vdec_session_clear(RkVdecState *s)
{
    if (s->session_last) s->session_free_frame(&s->session_last);
    if (s->session_ctx) s->session_free_ctx(&s->session_ctx);
    if (s->session_util) dlclose(s->session_util);
    if (s->session_lib) dlclose(s->session_lib);
    s->session_lib = s->session_util = NULL;
    s->session_count = 0;
    s->session_packed = false;
}

/* Small bounded RBSP reader, for checking the narrow two-picture subset. */
typedef struct RkVdecBits {
    uint8_t data[128];
    unsigned size, pos;
    bool error;
} RkVdecBits;

static void rk_vdec_bits_init(RkVdecBits *b, const uint8_t *p, size_t len)
{
    unsigned zeros = 0;
    memset(b, 0, sizeof(*b));
    for (size_t i = 0; i < len && b->size < sizeof(b->data); i++) {
        if (zeros >= 2 && p[i] == 3) {
            zeros = 0;
            continue;
        }
        b->data[b->size++] = p[i];
        zeros = p[i] == 0 ? zeros + 1 : 0;
    }
}

static unsigned rk_vdec_bits_get(RkVdecBits *b, unsigned n)
{
    unsigned v = 0;
    if (n > 24 || b->pos + n > b->size * 8) {
        b->error = true;
        return 0;
    }
    while (n--) {
        v = (v << 1) | ((b->data[b->pos / 8] >> (7 - b->pos % 8)) & 1);
        b->pos++;
    }
    return v;
}

static unsigned rk_vdec_bits_ue(RkVdecBits *b)
{
    unsigned n = 0;
    while (!b->error && !rk_vdec_bits_get(b, 1)) {
        if (++n > 20) {
            b->error = true;
            return 0;
        }
    }
    return ((1u << n) - 1) + rk_vdec_bits_get(b, n);
}

/* Fixed-size writer for the synthetic baseline SPS, not guest-supplied RBSP. */
static void rk_vdec_put_bits(RkVdecBits *b, unsigned value, unsigned n)
{
    while (n--) {
        b->data[b->pos / 8] |= ((value >> n) & 1) << (7 - b->pos % 8);
        b->pos++;
    }
}

static void rk_vdec_put_ue(RkVdecBits *b, unsigned value)
{
    unsigned bits = 32 - clz32(value + 1);

    rk_vdec_put_bits(b, value + 1, 2 * bits - 1);
}

static unsigned rk_vdec_packed_get(const uint8_t *p, unsigned *pos, unsigned n)
{
    unsigned value = 0;

    for (unsigned i = 0; i < n; i++, (*pos)++) {
        value |= ((p[*pos / 8] >> (*pos % 8)) & 1) << i;
    }
    return value;
}

static void rk_vdec_put_se(RkVdecBits *b, unsigned raw, unsigned n)
{
    unsigned sign = 1u << (n - 1);

    rk_vdec_put_ue(b, raw & sign ? ((sign << 1) - raw) * 2 :
                                 raw ? raw * 2 - 1 : 0);
}

static size_t rk_vdec_h264_nal(uint8_t *out, uint8_t type, RkVdecBits *b)
{
    unsigned zeros = 0;
    size_t len = 4;

    rk_vdec_put_bits(b, 1, 1); /* rbsp_stop_one_bit */
    memcpy(out, (uint8_t[]){ 0, 0, 1, type }, len);
    for (unsigned i = 0; i < (b->pos + 7) / 8; i++) {
        if (zeros == 2 && b->data[i] <= 3) {
            out[len++] = 3;
            zeros = 0;
        }
        out[len++] = b->data[i];
        zeros = b->data[i] ? 0 : zeros + 1;
    }
    return len;
}

/* MPP's VDPU38x legacy parameter table stores fields LSB-first and
 * substitutes all-ones for the SPS/PPS IDs (see hal_h264d_vdpu382.c).
 * Recover the PPS ID from the slice. The SPS ID can be chosen locally.
 * Only progressive 8-bit 4:2:0 with flat scaling matrices is supported. */
static size_t rk_vdec_packed_headers(const uint8_t *p, unsigned pps,
                                    unsigned stride, unsigned rows,
                                    uint8_t out[64])
{
    unsigned pos = 0;
    RkVdecBits b = { 0 };
#define GET(n) rk_vdec_packed_get(p, &pos, n)
    unsigned marker = GET(13);
    unsigned chroma = GET(2);
    unsigned depth = GET(7);
    unsigned framebits = GET(4);
    unsigned refs = GET(5);
    unsigned poc = GET(2);
    unsigned pocbits = GET(4);
    unsigned delta = GET(1);
    unsigned w = GET(12);
    unsigned h = GET(12);
    unsigned progressive = GET(1);
    unsigned mbaff = GET(1);
    unsigned direct = GET(1);
    unsigned mvc = GET(1);
    unsigned views = GET(2);
    unsigned view_ids = GET(20);
    unsigned anchors = GET(22);
    unsigned other_anchors = GET(22);

    if (marker != 8191 || chroma != 1 || depth || refs > 16 ||
        framebits > 12 || (poc != 0 && poc != 2) || pocbits > 12 || delta ||
        !w || !h || w * 16 > stride || h * 16 > rows ||
        w * h > RK_VDEC_MAX_PIXELS / 256 || !progressive || mbaff ||
        !mvc || views != 1 || view_ids || anchors || other_anchors) {
        return 0;
    }

    pos = 256;
    marker = GET(13);
    unsigned entropy = GET(1);
    unsigned bottom = GET(1);
    unsigned l0 = GET(5);
    unsigned l1 = GET(5);
    unsigned weighted = GET(1);
    unsigned bipred = GET(2);
    unsigned qp = GET(7);
    unsigned qs = GET(6);
    unsigned chroma_qp = GET(5);
    unsigned filter = GET(1);
    unsigned constrained = GET(1);
    unsigned redundant = GET(1);
    unsigned transform = GET(1);
    unsigned second_qp = GET(5);
    unsigned scaling = GET(1);
#undef GET
    if (marker != 8191 || pps > 255 || bipred > 2 || scaling) {
        return 0;
    }

    rk_vdec_put_bits(&b, 100, 8); /* High is a superset of Main/Baseline. */
    rk_vdec_put_bits(&b, 0, 8);
    rk_vdec_put_bits(&b, 60, 8);
    rk_vdec_put_ue(&b, 0); /* SPS ID */
    rk_vdec_put_ue(&b, 1); /* 4:2:0 */
    rk_vdec_put_ue(&b, 0);
    rk_vdec_put_ue(&b, 0);
    rk_vdec_put_bits(&b, 0, 2); /* transform bypass / scaling matrix */
    rk_vdec_put_ue(&b, framebits);
    rk_vdec_put_ue(&b, poc);
    if (!poc) {
        rk_vdec_put_ue(&b, pocbits);
    }
    rk_vdec_put_ue(&b, refs);
    rk_vdec_put_bits(&b, 0, 1); /* no gaps */
    rk_vdec_put_ue(&b, w - 1);
    rk_vdec_put_ue(&b, h - 1);
    rk_vdec_put_bits(&b, 1, 1);
    rk_vdec_put_bits(&b, direct, 1);
    rk_vdec_put_bits(&b, 0, 2); /* coded dimensions, no crop or VUI */
    size_t bytes = rk_vdec_h264_nal(out, 0x67, &b);

    b = (RkVdecBits){ 0 };
    rk_vdec_put_ue(&b, pps);
    rk_vdec_put_ue(&b, 0);
    rk_vdec_put_bits(&b, entropy, 1);
    rk_vdec_put_bits(&b, bottom, 1);
    rk_vdec_put_ue(&b, 0); /* slice groups */
    rk_vdec_put_ue(&b, l0);
    rk_vdec_put_ue(&b, l1);
    rk_vdec_put_bits(&b, weighted, 1);
    rk_vdec_put_bits(&b, bipred, 2);
    rk_vdec_put_se(&b, qp, 7);
    rk_vdec_put_se(&b, qs, 6);
    rk_vdec_put_se(&b, chroma_qp, 5);
    rk_vdec_put_bits(&b, filter, 1);
    rk_vdec_put_bits(&b, constrained, 1);
    rk_vdec_put_bits(&b, redundant, 1);
    rk_vdec_put_bits(&b, transform, 1);
    rk_vdec_put_bits(&b, 0, 1);
    rk_vdec_put_se(&b, second_qp, 5);
    return bytes + rk_vdec_h264_nal(out + bytes, 0x68, &b);
}

typedef struct RkVdecH264Capture {
    AVFrame *picture;
    int (*ref)(AVFrame *, const AVFrame *);
    unsigned rows;
    bool failed;
} RkVdecH264Capture;

/* The hardware completes a picture in submission order; FFmpeg's normal
 * output is in display order. Hold the current picture's buffers until the
 * synchronous decode finishes, then DMA the completed picture to this job's
 * destination. Never flush the codec between jobs: it owns the H.264 DPB. */
static void rk_vdec_h264_band(AVCodecContext *ctx, const AVFrame *pic,
                             int offset[AV_NUM_DATA_POINTERS], int y,
                             int type, int height)
{
    RkVdecH264Capture *capture = ctx->opaque;

    if (!capture || capture->failed || height <= 0) {
        return;
    }
    if (y < 0 || y > capture->rows || y + height > pic->height ||
        (capture->picture->buf[0] && capture->picture->data[0] != pic->data[0])) {
        capture->failed = true;
        return;
    }
    if (!capture->picture->buf[0] && capture->ref(capture->picture, pic) < 0) {
        capture->failed = true;
        return;
    }
    capture->rows = MAX(capture->rows, y + height);
}

static size_t rk_vdec_idr_headers(const uint8_t params[48], uint8_t out[64])
{
    static const uint8_t hw_sps[] = { 0x20, 0x24, 0x00, 0x04, 0x01,
                                      0x1e, 0x10, 0x41, 0x07, 0x00 };
    static const uint8_t hw_pps[] = { 0x00, 0x00, 0x00, 0x00, 0x00, 0x40, 0x00 };
    static const uint8_t mpp_sps[] = { 0xff, 0x3f, 0x00, 0x00, 0x01,
                                       0x1e, 0x10, 0x41, 0x07, 0x00 };
    static const uint8_t mpp_pps[] = { 0xff, 0x1f, 0x00, 0xd0, 0x07, 0x40, 0x00 };
    static const uint8_t hw_pps_nal[] = { 0, 0, 1, 0x68, 0xce, 0x3c, 0x80 };
    static const uint8_t mpp_pps_nal[] = { 0, 0, 1, 0x68, 0xce, 0x0f, 0xc8 };
    const uint64_t size_mask = UINT64_C(0xffffff) << 38;
    uint64_t packed = ldq_le_p(params);
    unsigned w = (packed >> 38) & 0xfff, h = (packed >> 50) & 0xfff;
    unsigned refs, zeros = 0;
    const uint8_t *pps;
    RkVdecBits b = { 0 };
    size_t len = 4;

    if (!w || !h || w > RK_VDEC_MAX_DIMENSION / 16 ||
        h > RK_VDEC_MAX_DIMENSION / 16 || w * h > RK_VDEC_MAX_PIXELS / 256) {
        return 0;
    }
    if ((packed & ~size_mask) == (ldq_le_p(hw_sps) & ~size_mask) &&
        !memcmp(params + 8, hw_sps + 8, 2) &&
        !memcmp(params + 32, hw_pps, sizeof(hw_pps))) {
        pps = hw_pps_nal;
        refs = 1;
    } else if ((packed & ~size_mask) == (ldq_le_p(mpp_sps) & ~size_mask) &&
               !memcmp(params + 8, mpp_sps + 8, 2) &&
               !memcmp(params + 32, mpp_pps, sizeof(mpp_pps))) {
        pps = mpp_pps_nal;
        refs = 0;
    } else {
        return 0;
    }

    rk_vdec_put_bits(&b, 66, 8);    /* baseline */
    rk_vdec_put_bits(&b, 0xc0, 8);  /* constraint flags */
    rk_vdec_put_bits(&b, 60, 8);
    rk_vdec_put_ue(&b, 0);          /* SPS ID */
    rk_vdec_put_ue(&b, 0);          /* log2_max_frame_num_minus4 */
    rk_vdec_put_ue(&b, 2);          /* POC type */
    rk_vdec_put_ue(&b, refs);
    rk_vdec_put_bits(&b, 0, 1);     /* gaps_in_frame_num_value_allowed_flag */
    rk_vdec_put_ue(&b, w - 1);
    rk_vdec_put_ue(&b, h - 1);
    rk_vdec_put_bits(&b, 3, 2);     /* progressive, direct_8x8_inference */
    /* No crop rectangle in the hardware block: write the coded frame. */
    rk_vdec_put_bits(&b, 1, 3);     /* no crop, no VUI, RBSP stop bit */
    memcpy(out, (uint8_t[]){ 0, 0, 1, 0x67 }, len);
    for (unsigned i = 0; i < (b.pos + 7) / 8; i++) {
        if (zeros == 2 && b.data[i] <= 3) {
            out[len++] = 3;
            zeros = 0;
        }
        out[len++] = b.data[i];
        zeros = b.data[i] ? 0 : zeros + 1;
    }
    memcpy(out + len, pps, sizeof(hw_pps_nal));
    return len + sizeof(hw_pps_nal);
}

static bool rk_vdec_simple_sps(const uint8_t *p, size_t n)
{
    RkVdecBits b;
    unsigned profile, id, framebits, poc, refs, gaps, width, height, progressive;
    rk_vdec_bits_init(&b, p, n);
    profile = rk_vdec_bits_get(&b, 8);
    rk_vdec_bits_get(&b, 16); /* constraints and level */
    id = rk_vdec_bits_ue(&b);
    framebits = rk_vdec_bits_ue(&b);
    poc = rk_vdec_bits_ue(&b);
    if (poc != 2) return false;
    refs = rk_vdec_bits_ue(&b);
    gaps = rk_vdec_bits_get(&b, 1);
    width = rk_vdec_bits_ue(&b);
    height = rk_vdec_bits_ue(&b);
    progressive = rk_vdec_bits_get(&b, 1);
    return !b.error && profile == 66 && id == 0 && framebits == 0 &&
           refs == 1 && !gaps && width < RK_VDEC_MAX_DIMENSION / 16 &&
           height < RK_VDEC_MAX_DIMENSION / 16 && progressive;
}

static bool rk_vdec_simple_p(const uint8_t *p, size_t n, unsigned expected_frame)
{
    RkVdecBits b;
    unsigned first, type, pps, frame, override, modify, adaptive;
    rk_vdec_bits_init(&b, p, n);
    first = rk_vdec_bits_ue(&b);
    type = rk_vdec_bits_ue(&b);
    pps = rk_vdec_bits_ue(&b);
    frame = rk_vdec_bits_get(&b, 4);
    override = rk_vdec_bits_get(&b, 1);
    if (override) return false;
    modify = rk_vdec_bits_get(&b, 1);
    if (modify) return false;
    adaptive = rk_vdec_bits_get(&b, 1);
    return !b.error && first == 0 && type % 5 == 0 && pps == 0 &&
           frame == expected_frame && !adaptive;
}

static bool rk_vdec_simple_pps(const uint8_t *p, size_t n)
{
    RkVdecBits b;
    unsigned id, sps, entropy, bottom, groups, l0, l1, weighted, bipred, redundant;
    rk_vdec_bits_init(&b, p, n);
    id = rk_vdec_bits_ue(&b);
    sps = rk_vdec_bits_ue(&b);
    entropy = rk_vdec_bits_get(&b, 1);
    bottom = rk_vdec_bits_get(&b, 1);
    groups = rk_vdec_bits_ue(&b);
    if (groups) return false;
    l0 = rk_vdec_bits_ue(&b);
    l1 = rk_vdec_bits_ue(&b);
    weighted = rk_vdec_bits_get(&b, 1);
    bipred = rk_vdec_bits_get(&b, 2);
    rk_vdec_bits_ue(&b); /* signed pic_init_qp_minus26 */
    rk_vdec_bits_ue(&b); /* signed pic_init_qs_minus26 */
    rk_vdec_bits_ue(&b); /* signed chroma_qp_index_offset */
    rk_vdec_bits_get(&b, 2); /* deblocking and constrained intra */
    redundant = rk_vdec_bits_get(&b, 1);
    return !b.error && !id && !sps && !entropy && !bottom && !l0 && !l1 &&
           !weighted && !bipred && !redundant;
}

static bool rk_vdec_frame_fits(const AVFrame *f, uint32_t addr,
                              unsigned stride, unsigned ysize)
{
    return f->width >= 2 && f->height >= 2 &&
           f->width <= RK_VDEC_MAX_DIMENSION &&
           f->height <= RK_VDEC_MAX_DIMENSION &&
           !((f->width | f->height) & 1) &&
           f->format == AV_PIX_FMT_YUV420P && stride >= f->width &&
           ysize / stride >= f->height &&
           (uint64_t)addr + ysize + (uint64_t)stride * (f->height / 2 - 1) +
               f->width <= (UINT64_C(1) << 32);
}

static bool rk_vdec_write_nv12(RkVdecState *s, const AVFrame *frame,
                              uint32_t dst, unsigned stride, unsigned ysize)
{
    g_autofree uint8_t *row = NULL;

    if (!rk_vdec_frame_fits(frame, dst, stride, ysize) ||
        frame->decode_error_flags || (frame->flags & AV_FRAME_FLAG_CORRUPT)) {
        return false;
    }
    for (unsigned y = 0; y < frame->height; y++) {
        if (rk3588_iommu_dma_write(s->iommu, dst + y * stride,
                                  frame->data[0] + y * frame->linesize[0],
                                  frame->width) != MEMTX_OK) {
            return false;
        }
    }
    row = g_malloc(frame->width);
    for (unsigned y = 0; y < frame->height / 2; y++) {
        for (unsigned x = 0; x < frame->width / 2; x++) {
            row[2 * x] = frame->data[1][y * frame->linesize[1] + x];
            row[2 * x + 1] = frame->data[2][y * frame->linesize[2] + x];
        }
        if (rk3588_iommu_dma_write(s->iommu, dst + ysize + y * stride,
                                  row, frame->width) != MEMTX_OK) {
            return false;
        }
    }
    return true;
}

static bool rk_vdec_reference_matches(RkVdecState *s, AVFrame *f,
                                      uint32_t addr, unsigned stride,
                                      unsigned ysize)
{
    g_autofree uint8_t *row = NULL;
    if (!rk_vdec_frame_fits(f, addr, stride, ysize)) {
        return false;
    }
    row = g_malloc(f->width);
    for (unsigned y = 0; y < f->height; y++) {
        if (rk3588_iommu_dma_read(s->iommu, addr + y * stride, row, f->width) != MEMTX_OK ||
            memcmp(row, f->data[0] + y * f->linesize[0], f->width)) return false;
    }
    for (unsigned y = 0; y < f->height / 2; y++) {
        if (rk3588_iommu_dma_read(s->iommu, addr + ysize + y * stride, row, f->width) != MEMTX_OK) return false;
        for (unsigned x = 0; x < f->width / 2; x++) {
            if (row[2 * x] != f->data[1][y * f->linesize[1] + x] ||
                row[2 * x + 1] != f->data[2][y * f->linesize[2] + x]) return false;
        }
    }
    return true;
}
#endif

static bool rk_vdec_decode_h264(RkVdecState *s, uint32_t addr, size_t len)
{
#if RK_VDEC_HAVE_AV_HEADERS
    void *lib = NULL, *util = NULL;
    AVCodecContext *ctx = NULL;
    AVPacket *packet = NULL;
    AVFrame *frame = NULL;
    RkVdecH264Capture capture = { 0 };
    uint8_t *input = NULL;
    uint8_t prefix[64];
    size_t prefix_len = 0;
    uint32_t dst = s->regs[0x208 / 4];
    unsigned stride = (s->regs[0x48 / 4] & 0xffff) * 16;
    unsigned uvstride = (s->regs[0x4c / 4] & 0xffff) * 16;
    unsigned ysize = (s->regs[0x50 / 4] & 0x0fffffff) * 16;
    unsigned sps = 0, pps = 0, idr = 0, idr_starts = 0, pcount = 0;
    bool other_vcl = false, ok = false, simple_sps = false, simple_pps = false;
    bool simple_p = false, is_p = false, borrowed_ctx = false;
    bool packed = false;
    unsigned first_slices = 0, slice_pps = UINT_MAX;
    const AVCodec *(*find_decoder)(enum AVCodecID);
    AVCodecContext *(*alloc_context)(const AVCodec *);
    int (*open_decoder)(AVCodecContext *, const AVCodec *, AVDictionary **);
    int (*send_packet)(AVCodecContext *, const AVPacket *);
    int (*receive_frame)(AVCodecContext *, AVFrame *);
    void (*free_context)(AVCodecContext **) = NULL;
    AVPacket *(*packet_alloc)(void);
    int (*new_packet)(AVPacket *, int);
    void (*packet_free)(AVPacket **) = NULL;
    AVFrame *(*frame_alloc)(void);
    AVFrame *(*frame_clone)(const AVFrame *);
    void (*frame_free)(AVFrame **) = NULL;
    const AVCodec *codec;

    if ((s->regs[0x24 / 4] & 0x3ff) != 1 || len < 8 ||
        len > RK_VDEC_MAX_STREAM || stride < 16 ||
        stride > RK_VDEC_MAX_DIMENSION || uvstride != stride ||
        !ysize || ysize % stride || ysize / stride > RK_VDEC_MAX_DIMENSION) {
        goto out;
    }
    input = g_malloc(len);
    if (rk3588_iommu_dma_read(s->iommu, addr, input, len) != MEMTX_OK) {
        goto out;
    }
    /* VDPU381 clients may submit slice-only IDRs. Synthesize headers only
     * for the known packed parameter layouts, using their coded dimensions. */
    size_t start = input[2] == 0 ? 1 : 0;
    if (input[start] == 0 && input[start + 1] == 0 &&
        input[start + 2] == 1 && (input[start + 3] & 31) == 5) {
        uint8_t params[48];
        if (rk3588_iommu_dma_read(s->iommu, s->regs[0x284 / 4], params,
                                  sizeof(params)) == MEMTX_OK) {
            prefix_len = rk_vdec_idr_headers(params, prefix);
        }
        if (prefix_len) {
            uint8_t *full = g_malloc(len + prefix_len);
            memcpy(full, prefix, prefix_len);
            memcpy(full + prefix_len, input, len);
            g_free(input);
            input = full;
            len += prefix_len;
            prefix_len = 0;
        }
    }
    for (size_t i = 0; i + 4 < len; i++) {
        if (input[i] == 0 && input[i + 1] == 0 && input[i + 2] == 1) {
            unsigned type = input[i + 3] & 31;
            sps += type == 7;
            pps += type == 8;
            if (type == 1 || type == 5) {
                RkVdecBits b;
                unsigned first, st, id;

                rk_vdec_bits_init(&b, input + i + 4, len - i - 4);
                first = rk_vdec_bits_ue(&b);
                st = rk_vdec_bits_ue(&b);
                id = rk_vdec_bits_ue(&b);
                if (b.error || st > 9 || id > 255 ||
                    (slice_pps != UINT_MAX && slice_pps != id)) {
                    goto out;
                }
                slice_pps = id;
                first_slices += !first;
            }
            if (type == 5) {
                RkVdecBits b;
                unsigned first_mb;

                rk_vdec_bits_init(&b, input + i + 4, len - i - 4);
                first_mb = rk_vdec_bits_ue(&b);
                if (b.error || (!idr && first_mb)) {
                    goto out;
                }
                idr_starts += first_mb == 0;
                idr++;
            }
            pcount += type == 1;
            if (type == 7) simple_sps = rk_vdec_simple_sps(input + i + 4, len - i - 4);
            if (type == 8) simple_pps = rk_vdec_simple_pps(input + i + 4, len - i - 4);
            if (type == 1 && (input[i + 3] & 0x60))
                simple_p = s->session_ctx && s->session_count < 100000 &&
                    rk_vdec_simple_p(input + i + 4, len - i - 4, s->session_count % 16);
            other_vcl |= (type >= 2 && type <= 4) ||
                         (type >= 19 && type <= 21);
        }
    }
    if (!sps && !pps && !other_vcl && first_slices == 1 && !(idr && pcount)) {
        uint8_t params[48];

        if (rk3588_iommu_dma_read(s->iommu, s->regs[0x284 / 4], params,
                                 sizeof(params)) == MEMTX_OK) {
            prefix_len = rk_vdec_packed_headers(params, slice_pps, stride,
                                                ysize / stride, prefix);
        }
        packed = prefix_len != 0;
    }
    is_p = !packed && !sps && !pps && !idr && pcount == 1 && simple_p && !other_vcl;
    if (packed) {
        if (!idr && (!s->session_ctx || !s->session_packed)) {
            goto out;
        }
    } else if (is_p) {
        uint8_t params[sizeof(s->idr_params)];
        if (!s->session_ctx || !s->session_last || s->idr_pps != s->regs[0x284 / 4] ||
            s->idr_dst != s->regs[0x290 / 4] || dst == s->idr_dst ||
            s->regs[0x104 / 4] != 2 * s->session_count ||
            s->regs[0x108 / 4] != 2 * s->session_count ||
            s->regs[0x10c / 4] != 2 * (s->session_count - 1) ||
            s->regs[0x110 / 4] != 2 * (s->session_count - 1) ||
            (s->regs[0x18c / 4] & 0xff) != 0xe ||
            (s->regs[0x18c / 4] & 0xffffff00) ||
            s->regs[0x190 / 4] || s->regs[0x194 / 4] || s->regs[0x198 / 4] ||
            rk3588_iommu_dma_read(s->iommu, s->idr_pps, params, sizeof(params)) != MEMTX_OK ||
            memcmp(params, s->idr_params, sizeof(params))) goto out;
    } else if (sps != 1 || pps != 1 || idr_starts != 1 || pcount || other_vcl) {
        goto out;
    }
    lib = dlopen("libavcodec.so." G_STRINGIFY(LIBAVCODEC_VERSION_MAJOR), RTLD_NOW | RTLD_LOCAL);
    util = dlopen("libavutil.so." G_STRINGIFY(LIBAVUTIL_VERSION_MAJOR), RTLD_NOW | RTLD_LOCAL);
    if (!lib || !util) {
        goto out;
    }
#define LOAD(handle, var, name) do { *(void **)(&(var)) = dlsym(handle, name); if (!(var)) goto out; } while (0)
    LOAD(lib, find_decoder, "avcodec_find_decoder");
    LOAD(lib, alloc_context, "avcodec_alloc_context3");
    LOAD(lib, open_decoder, "avcodec_open2");
    LOAD(lib, send_packet, "avcodec_send_packet");
    LOAD(lib, receive_frame, "avcodec_receive_frame");
    LOAD(lib, free_context, "avcodec_free_context");
    LOAD(lib, packet_alloc, "av_packet_alloc");
    LOAD(lib, new_packet, "av_new_packet");
    LOAD(lib, packet_free, "av_packet_free");
    LOAD(util, frame_alloc, "av_frame_alloc");
    LOAD(util, frame_clone, "av_frame_clone");
    LOAD(util, frame_free, "av_frame_free");
    if (packed) {
        LOAD(util, capture.ref, "av_frame_ref");
    }
#undef LOAD
    if (is_p || (packed && !idr)) {
        if (is_p && !rk_vdec_reference_matches(s, s->session_last, s->idr_dst,
                                               stride, ysize)) goto out;
        ctx = s->session_ctx;
        borrowed_ctx = true;
    } else {
        rk_vdec_session_clear(s);
        codec = find_decoder(AV_CODEC_ID_H264);
        if (!codec || !(ctx = alloc_context(codec))) goto out;
        ctx->max_pixels = RK_VDEC_MAX_PIXELS;
        ctx->thread_count = 1;
        ctx->err_recognition = AV_EF_EXPLODE;
        if (packed) {
            ctx->draw_horiz_band = rk_vdec_h264_band;
        }
        if (open_decoder(ctx, codec, NULL) < 0) goto out;
    }
    if (!(packet = packet_alloc()) || !(frame = frame_alloc())) goto out;
    if (new_packet(packet, prefix_len + len) < 0) goto out;
    memcpy(packet->data, prefix, prefix_len);
    memcpy(packet->data + prefix_len, input, len);
    if (packed) {
        capture.picture = frame_alloc();
        if (!capture.picture) goto out;
        ctx->opaque = &capture;
    }
    int ret = send_packet(ctx, packet);
    if (ret >= 0) {
        ret = receive_frame(ctx, frame);
    }
    ctx->opaque = NULL;
    if (packed) {
        if ((ret < 0 && ret != AVERROR(EAGAIN)) || capture.failed ||
            !capture.rows || capture.rows != capture.picture->height ||
            !rk_vdec_write_nv12(s, capture.picture, dst, stride, ysize)) {
            goto out;
        }
        if (idr) {
            s->session_ctx = ctx;
            s->session_lib = lib;
            s->session_util = util;
            s->session_free_ctx = free_context;
            s->session_packed = true;
            ctx = NULL;
            lib = util = NULL;
        }
        ok = true;
        goto out;
    }
    if (ret < 0 || (is_p && frame->pict_type != AV_PICTURE_TYPE_P) ||
        !rk_vdec_write_nv12(s, frame, dst, stride, ysize)) {
        goto out;
    }
    ok = true;
    if (is_p) {
        AVFrame *last = frame_clone(frame);
        if (!last) { ok = false; goto out; }
        s->session_free_frame(&s->session_last);
        s->session_last = last;
        s->session_count++;
        s->idr_dst = dst;
    }
    if (!is_p && simple_sps && simple_pps &&
        rk3588_iommu_dma_read(s->iommu, s->regs[0x284 / 4], s->idr_params,
                              sizeof(s->idr_params)) == MEMTX_OK) {
        s->session_last = frame_clone(frame);
        if (s->session_last) {
            s->session_ctx = ctx;
            s->session_lib = lib;
            s->session_util = util;
            s->session_free_ctx = free_context;
            s->session_free_frame = frame_free;
            s->session_count = 1;
            s->idr_dst = dst;
            s->idr_pps = s->regs[0x284 / 4];
            ctx = NULL;
            lib = util = NULL;
        }
    }
out:
    if (capture.picture) frame_free(&capture.picture);
    if (frame) frame_free(&frame);
    if (packet) packet_free(&packet);
    if (ctx && !borrowed_ctx) free_context(&ctx);
    if (!ok) {
        rk_vdec_session_clear(s);
    }
    if (util) dlclose(util);
    if (lib) dlclose(lib);
    g_free(input);
    return ok;
#else
    return false;
#endif
}

#if RK_VDEC_HAVE_AV_HEADERS
static void rk_vdec_vp9_clear(RkVdecState *s)
{
    if (s->vp9_ctx) {
        s->vp9_free_ctx(&s->vp9_ctx);
    }
    if (s->vp9_util) {
        dlclose(s->vp9_util);
    }
    if (s->vp9_lib) {
        dlclose(s->vp9_lib);
    }
    s->vp9_lib = s->vp9_util = NULL;
    s->vp9_valid_refs = 0;
}

static unsigned rk_vdec_vp9_bits(const uint8_t *p, unsigned *pos, unsigned n)
{
    unsigned v = 0;

    while (n--) {
        v = (v << 1) | ((p[*pos / 8] >> (7 - *pos % 8)) & 1);
        ++*pos;
    }
    return v;
}
#endif

static bool rk_vdec_decode_vp9(RkVdecState *s, uint32_t addr, size_t len)
{
#if RK_VDEC_HAVE_AV_HEADERS
    AVPacket *packet = NULL;
    AVFrame *frame = NULL;
    uint32_t dst = s->regs[130];
    unsigned stride = (s->regs[18] & 0xffff) * 16;
    unsigned uvstride = (s->regs[19] & 0xffff) * 16;
    unsigned ysize = (s->regs[20] & 0x0fffffff) * 16;
    unsigned pos = 8, refresh;
    bool ok = false, key, visible, intra;
    const AVCodec *(*find_decoder)(enum AVCodecID);
    AVCodecContext *(*alloc_context)(const AVCodec *);
    int (*open_decoder)(AVCodecContext *, const AVCodec *, AVDictionary **);
    int (*send_packet)(AVCodecContext *, const AVPacket *);
    int (*receive_frame)(AVCodecContext *, AVFrame *);
    AVPacket *(*packet_alloc)(void);
    int (*new_packet)(AVPacket *, int);
    void (*packet_unref)(AVPacket *);
    void (*packet_free)(AVPacket **) = NULL;
    AVFrame *(*frame_alloc)(void);
    void (*frame_free)(AVFrame **) = NULL;

    /* VDPU34x MPP supplies one complete VP9 frame (superframes split in
     * userspace), aligned up to 16 bytes, followed by 128 bytes of padding.
     * VP9's last tile tolerates the remaining alignment bytes. */
    if (len < 144 || len > RK_VDEC_MAX_STREAM || len % 16 ||
        (s->regs[12] & ((1u << 2) | (1u << 9))) || /* FBC / scaling */
        (s->regs[15] & (0x7f << 5)) || /* nonzero stream bit offset */
        !stride || stride > RK_VDEC_MAX_DIMENSION || uvstride != stride ||
        !ysize || ysize % stride || ysize / stride > RK_VDEC_MAX_DIMENSION) {
        goto out;
    }
    len -= 128;
    if (!s->vp9_lib) {
        s->vp9_lib = dlopen("libavcodec.so." G_STRINGIFY(LIBAVCODEC_VERSION_MAJOR),
                            RTLD_NOW | RTLD_LOCAL);
        s->vp9_util = dlopen("libavutil.so." G_STRINGIFY(LIBAVUTIL_VERSION_MAJOR),
                             RTLD_NOW | RTLD_LOCAL);
        if (!s->vp9_lib || !s->vp9_util) {
            goto out;
        }
    }
#define LOAD(handle, var, name) do { *(void **)(&(var)) = dlsym(handle, name); if (!(var)) goto out; } while (0)
    LOAD(s->vp9_lib, find_decoder, "avcodec_find_decoder");
    LOAD(s->vp9_lib, alloc_context, "avcodec_alloc_context3");
    LOAD(s->vp9_lib, open_decoder, "avcodec_open2");
    LOAD(s->vp9_lib, s->vp9_free_ctx, "avcodec_free_context");
    LOAD(s->vp9_lib, send_packet, "avcodec_send_packet");
    LOAD(s->vp9_lib, receive_frame, "avcodec_receive_frame");
    LOAD(s->vp9_lib, packet_alloc, "av_packet_alloc");
    LOAD(s->vp9_lib, new_packet, "av_new_packet");
    LOAD(s->vp9_lib, packet_unref, "av_packet_unref");
    LOAD(s->vp9_lib, packet_free, "av_packet_free");
    LOAD(s->vp9_util, frame_alloc, "av_frame_alloc");
    LOAD(s->vp9_util, frame_free, "av_frame_free");
#undef LOAD
    packet = packet_alloc();
    frame = frame_alloc();
    if (!packet || !frame || new_packet(packet, len) < 0 ||
        rk3588_iommu_dma_read(s->iommu, addr, packet->data, len) != MEMTX_OK ||
        (packet->data[0] & 0xf8) != 0x80) {
        /* Marker 2, profile 0, not show_existing_frame (handled by MPP). */
        goto out;
    }

    key = !(packet->data[0] & 4);
    visible = packet->data[0] & 2;
    /* Only the first 44 bits are inspected here, with at least 16 bytes
     * present. libavcodec parses the full header and compressed payload. */
    intra = !key && !visible && rk_vdec_vp9_bits(packet->data, &pos, 1);
    if (key) {
        const AVCodec *codec = find_decoder(AV_CODEC_ID_VP9);

        if (s->vp9_ctx) {
            s->vp9_free_ctx(&s->vp9_ctx);
        }
        s->vp9_valid_refs = 0;
        if (!codec || !(s->vp9_ctx = alloc_context(codec))) {
            goto out;
        }
        s->vp9_ctx->max_pixels = RK_VDEC_MAX_PIXELS;
        s->vp9_ctx->thread_count = 1;
        s->vp9_ctx->err_recognition = AV_EF_EXPLODE;
        if (open_decoder(s->vp9_ctx, codec, NULL) < 0) {
            goto out;
        }
        refresh = 0xff;
    } else {
        if (!s->vp9_ctx) {
            goto out;
        }
        if (!(packet->data[0] & 1)) {
            pos += 2; /* reset_frame_context */
        }
        if (intra) {
            pos += 24; /* sync code; profile 0 has no color config here */
        }
        refresh = rk_vdec_vp9_bits(packet->data, &pos, 8);
        if (!intra) {
            for (unsigned i = 0; i < 3; i++) {
                unsigned ref = rk_vdec_vp9_bits(packet->data, &pos, 3);

                pos++; /* sign bias */
                if (!(s->vp9_valid_refs & (1u << ref)) ||
                    s->regs[164 + i] != s->vp9_refs[ref] || dst == s->vp9_refs[ref]) {
                    goto out;
                }
            }
        }
    }
    if ((!visible && !refresh) || send_packet(s->vp9_ctx, packet) < 0) {
        goto out;
    }
    if (!visible) {
        uint8_t show = 0x88 | ctz32(refresh);

        /* Decode still has to write invisible references into guest memory.
         * Ask libavcodec to expose the just-refreshed slot without changing
         * the VP9 reference map or submitting another guest job. */
        if (receive_frame(s->vp9_ctx, frame) != AVERROR(EAGAIN)) {
            goto out;
        }
        packet_unref(packet);
        if (new_packet(packet, 1) < 0) {
            goto out;
        }
        packet->data[0] = show;
        if (send_packet(s->vp9_ctx, packet) < 0) {
            goto out;
        }
    }
    if (receive_frame(s->vp9_ctx, frame) < 0 ||
        !rk_vdec_write_nv12(s, frame, dst, stride, ysize)) {
        goto out;
    }
    for (unsigned i = 0; i < 8; i++) {
        if (refresh & (1u << i)) {
            s->vp9_refs[i] = dst;
        } else if (s->vp9_refs[i] == dst) {
            s->vp9_valid_refs &= ~(1u << i);
        }
    }
    s->vp9_valid_refs |= refresh;
    ok = true;
out:
    if (frame) {
        frame_free(&frame);
    }
    if (packet) {
        packet_free(&packet);
    }
    if (!ok) {
        rk_vdec_vp9_clear(s);
    }
    return ok;
#else
    return false;
#endif
}

static uint64_t rk_vdec_read(void *opaque, hwaddr off, unsigned size)
{
    RkVdecState *s = opaque;

    /* Work is synchronous: no DMA remains in flight between MMIO accesses. */
    if (off == RK_VDEC_DEBUG_INT) {
        return RK_VDEC_BUS_IDLE;
    }
    return s->regs[off / 4];
}

static void rk_vdec_write(void *opaque, hwaddr off, uint64_t value,
                          unsigned size)
{
    RkVdecState *s = opaque;

    if (off == RK_VDEC_IMPORTANT && (value & RK_VDEC_SOFT_RESET)) {
        rk_vdec_reset(DEVICE(s));
        s->regs[RK_VDEC_INT_STATUS / 4] = RK_VDEC_RESET_READY;
        return;
    }

    s->regs[off / 4] = value;
    if (off == RK_VDEC_INT_STATUS) {
        /* Linux acknowledges by writing zero. */
        if (!value) {
            qemu_set_irq(s->irq, 0);
        }
    } else if (off == 0x28 && (value & 1)) {
        uint32_t addr = s->regs[0x200 / 4]; /* reg128: rlc_base */
        size_t len = MIN(s->regs[0x40 / 4], 16u); /* reg16: stream length */
        uint8_t data[16] = { 0 };
        MemTxResult result = len ? rk3588_iommu_dma_read(s->iommu, addr,
                                                        data, len) : MEMTX_ERROR;
        uint32_t sum = 0;

        if (result == MEMTX_OK) {
            for (size_t i = 0; i < len; i++) {
                sum += data[i];
            }
        }
        trace_rk3588_vdec_dma_probe(addr, len, result, sum);
        trace_rk3588_vdec_reference(s->regs[0x208 / 4], s->regs[0x290 / 4],
                                    s->regs[0x18c / 4] & 0xff);
        if (trace_event_get_state(TRACE_RK3588_VDEC_JOB_DATA)) {
            uint8_t prefix[32] = { 0 }, params[48] = { 0 };
            char prefix_hex[65], params_hex[97];
            size_t prefix_len = MIN(s->regs[0x40 / 4], sizeof(prefix));
            uint32_t pps_addr = s->regs[0x284 / 4];
            MemTxResult ir = prefix_len ? rk3588_iommu_dma_read(s->iommu, addr, prefix, prefix_len) : MEMTX_ERROR;
            MemTxResult pr = rk3588_iommu_dma_read(s->iommu, pps_addr, params, sizeof(params));
            for (size_t i = 0; i < sizeof(prefix); i++) {
                snprintf(prefix_hex + 2 * i, 3, "%02x", prefix[i]);
            }
            for (size_t i = 0; i < sizeof(params); i++) {
                snprintf(params_hex + 2 * i, 3, "%02x", params[i]);
            }
            trace_rk3588_vdec_job_data(s->regs[0x40 / 4], pps_addr, ir, pr, prefix_hex, params_hex);
        }
        bool decoded = (s->regs[9] & 0x3ff) == 2 ?
            rk_vdec_decode_vp9(s, addr, s->regs[16]) :
            rk_vdec_decode_h264(s, addr, s->regs[16]);
        trace_rk3588_vdec_result(decoded);
        /* Unsupported jobs and failed DMA are errors, never fake success. */
        s->regs[0x28 / 4] = 0;
        /* The vendor IRQ handler checks IRQ_RAW before reading READY/ERROR. */
        s->regs[0x380 / 4] = (decoded ? 1u << 2 : 1u << 4) | (1u << 1);
        if (!(s->regs[RK_VDEC_IMPORTANT / 4] & (1u << 4))) {
            s->regs[0x380 / 4] |= 1u;
            qemu_set_irq(s->irq, 1);
        }
    }
}

static const MemoryRegionOps rk_vdec_ops = {
    .read = rk_vdec_read,
    .write = rk_vdec_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void rk_vdec_reset(DeviceState *dev)
{
    RkVdecState *s = RK3588_VDEC(dev);
#if RK_VDEC_HAVE_AV_HEADERS
    rk_vdec_session_clear(s);
    rk_vdec_vp9_clear(s);
#endif
    memset(s->regs, 0, sizeof(s->regs));
    s->idr_dst = s->idr_pps = 0;
    memset(s->idr_params, 0, sizeof(s->idr_params));
    qemu_set_irq(s->irq, 0);
}

static void rk_vdec_init(Object *obj)
{
    RkVdecState *s = RK3588_VDEC(obj);
    memory_region_init_io(&s->iomem, obj, &rk_vdec_ops, s,
                          "rk3588.vdec0", sizeof(s->regs));
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}

static void rk_vdec_finalize(Object *obj)
{
    RkVdecState *s = RK3588_VDEC(obj);
#if RK_VDEC_HAVE_AV_HEADERS
    rk_vdec_session_clear(s);
    rk_vdec_vp9_clear(s);
#endif
}

static void rk_vdec_class_init(ObjectClass *oc, const void *data)
{
    device_class_set_legacy_reset(DEVICE_CLASS(oc), rk_vdec_reset);
}

static const TypeInfo rk_vdec_type = {
    .name = TYPE_RK3588_VDEC,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RkVdecState),
    .instance_init = rk_vdec_init,
    .instance_finalize = rk_vdec_finalize,
    .class_init = rk_vdec_class_init,
};

static void rk_vdec_register(void)
{
    type_register_static(&rk_vdec_type);
}
type_init(rk_vdec_register)

void rk3588_create_vdec(DeviceState *gic, RkIommuState *iommu,
                       hwaddr base, unsigned spi)
{
    DeviceState *dev = qdev_new(TYPE_RK3588_VDEC);
    SysBusDevice *sbd = SYS_BUS_DEVICE(dev);

    RK3588_VDEC(dev)->iommu = iommu;
    sysbus_realize_and_unref(sbd, &error_fatal);
    memory_region_add_subregion_overlap(get_system_memory(), base,
                                        sysbus_mmio_get_region(sbd, 0), 1);
    sysbus_connect_irq(sbd, 0, qdev_get_gpio_in(gic, spi));
}
