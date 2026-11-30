/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Secure RKCE register interface and opt-in AES-ECB datapath. */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/module.h"
#include "qemu/units.h"
#include "crypto/cipher.h"
#include "hw/core/sysbus.h"
#include "hw/core/qdev-properties.h"
#include "system/address-spaces.h"

#define TYPE_RK3539_RKCE "rk3539-rkce"
OBJECT_DECLARE_SIMPLE_TYPE(RK3539Rkce, RK3539_RKCE)

enum {
    RST_CTL = 0x004,
    TD_ADDR = 0x200,
    TD_LOAD_CTRL = 0x204,
    SYMM_INT_EN = 0x210,
    SYMM_INT_ST = 0x214,
    SYMM_CONTEXT_SIZE = 0x224,
    HASH_INT_EN = 0x230,
    HASH_INT_ST = 0x234,
    HASH_CONTEXT_SIZE = 0x244,
    KL_TO_CE_PADDR = 0x270,
    AES_VER = 0x680,
    DES_VER = 0x684,
    SM4_VER = 0x688,
    HASH_VER = 0x68c,
    HMAC_VER = 0x690,
    PKA_VER = 0x698,
    EXTRA_FEATURE = 0x69c,
    CE_VER = 0x6f0,
    KL_APB_CMD = 0x450,
    KL_APB_PADDR = 0x454,
    KL_APB_PWDATA = 0x458,
    KL_OTP_KEY_REQ = 0x640,
    KL_KEY_CLEAR = 0x644,
    KL_OTP_KEY_LEN = 0x648,
    KL_OTP_CTRL = 0x610,
    /* Emulator-local APB destination; not a CPU address or silicon value. */
    SYNTH_KEY_DEST = 0x1000,
};

typedef struct RK3539RkceChannel {
    uint32_t symm_int_en, hash_int_en;
    uint32_t td_addr, symm_status;
} RK3539RkceChannel;

struct RK3539Rkce {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    MemoryRegion keylad;
    MemoryRegion keyreader;
    RK3539RkceChannel secure, ladder;
    bool synthetic_keylad;
    bool keyreader_armed;
    uint32_t kl_addr, kl_data, kl_request, kl_len, kl_ctrl;
    uint32_t key_words[32];
};

static bool rkce_dma(hwaddr addr, void *buf, size_t len, bool write)
{
    const MemTxAttrs attrs = { .secure = true, .memory = true };

    return address_space_rw(&address_space_memory, addr, attrs, buf, len,
                            write) == MEMTX_OK;
}

static bool rkce_ecb(RK3539Rkce *s, uint32_t td_addr)
{
    uint8_t td[256], key[32];
    g_autoptr(QCryptoCipher) cipher = NULL;
    g_autofree uint8_t *src = NULL;
    g_autofree uint8_t *dst = NULL;
    static const QCryptoCipherAlgo algs[] = {
        QCRYPTO_CIPHER_ALGO_AES_128, QCRYPTO_CIPHER_ALGO_AES_192,
        QCRYPTO_CIPHER_ALGO_AES_256,
    };
    uint32_t ctrl, len, src_addr, dst_addr, key_size, sel;
    size_t key_len;
    int ret;

    if (!td_addr || (td_addr & 3) ||
        !rkce_dma(td_addr, td, sizeof(td), false)) {
        return false;
    }
    ctrl = ldl_le_p(td + 4);
    key_size = (ctrl >> 12) & 3;
    sel = (ctrl >> 16) & 7;
    /* Single, final AES-ECB task with one scatter/gather entry. */
    if ((ctrl & ~0x8007f004U) || (ctrl & 0xc000) != 0xc000 ||
        key_size >= ARRAY_SIZE(algs) || sel > 2 || ldl_le_p(td + 0xfc) ||
        ldl_le_p(td + 0x24) || ldl_le_p(td + 0x30)) {
        return false;
    }
    for (unsigned i = 0x38; i < 0xe0; i += 4) {
        if (ldl_le_p(td + i)) {
            return false;
        }
    }
    len = ldl_le_p(td + 0x20);
    src_addr = ldl_le_p(td + 0x28);
    dst_addr = ldl_le_p(td + 0x34);
    if (!len || len > 64 * KiB || (len & 15) || len != ldl_le_p(td + 0x2c)) {
        return false;
    }
    key_len = qcrypto_cipher_get_key_len(algs[key_size]);
    if (sel) {
        for (unsigned i = 0; i < sizeof(key) / 4; i++) {
            stl_le_p(key + i * 4, s->key_words[(sel - 1) * 8 + i]);
        }
    } else if (!rkce_dma(ldl_le_p(td + 0xc), key, key_len, false)) {
        return false;
    }
    cipher = qcrypto_cipher_new(algs[key_size], QCRYPTO_CIPHER_MODE_ECB,
                                key, key_len, NULL);
    if (!cipher) {
        return false;
    }
    src = g_malloc(len);
    dst = g_malloc(len);
    if (!rkce_dma(src_addr, src, len, false)) {
        return false;
    }
    ret = ctrl & 4 ? qcrypto_cipher_decrypt(cipher, src, dst, len, NULL) :
                     qcrypto_cipher_encrypt(cipher, src, dst, len, NULL);
    return ret == 0 && rkce_dma(dst_addr, dst, len, true);
}

static MemTxResult rkce_read(RK3539Rkce *s, RK3539RkceChannel *ch,
                             hwaddr off, uint64_t *val, MemTxAttrs attrs)
{
    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }

    switch (off) {
    case KL_TO_CE_PADDR:
        if (!s->synthetic_keylad) {
            return MEMTX_DECODE_ERROR;
        }
        *val = SYNTH_KEY_DEST;
        break;
    case RST_CTL: /* Software resets complete synchronously. */
    case TD_LOAD_CTRL:
    case HASH_INT_ST:
    case DES_VER:
    case SM4_VER:
    case HASH_VER:
    case HMAC_VER:
    case PKA_VER:
    case EXTRA_FEATURE:
        *val = 0;
        break;
    case AES_VER:
        *val = s->synthetic_keylad ? 0x70001 : 0; /* AES-128/192/256 ECB */
        break;
    case TD_ADDR:
        *val = ch->td_addr;
        break;
    case SYMM_INT_ST:
        *val = ch->symm_status;
        break;
    case CE_VER:
        /* RKCE IP family, revision unspecified (not an RK3539 die ID). */
        *val = 0x10000000;
        break;
    case SYMM_CONTEXT_SIZE:
        *val = 0x20;
        break;
    case HASH_CONTEXT_SIZE:
        *val = 0xd0;
        break;
    case SYMM_INT_EN:
        *val = ch->symm_int_en;
        break;
    case HASH_INT_EN:
        *val = ch->hash_int_en;
        break;
    default:
        return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static MemTxResult rkce_write(RK3539Rkce *s, RK3539RkceChannel *ch,
                              hwaddr off, uint64_t val, MemTxAttrs attrs)
{
    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }

    switch (off) {
    case RST_CTL:
        val &= val >> 16;
        if (val & 1) {
            ch->symm_int_en = 0;
            ch->symm_status = 0;
            ch->td_addr = 0;
        }
        if (val & 2) {
            ch->hash_int_en = 0;
        }
        break;
    case TD_ADDR:
        if (!s->synthetic_keylad) {
            return MEMTX_DECODE_ERROR;
        }
        ch->td_addr = val;
        break;
    case TD_LOAD_CTRL:
        if (!s->synthetic_keylad || (val & (val >> 16)) != 1) {
            return MEMTX_DECODE_ERROR;
        }
        ch->symm_status |= rkce_ecb(s, ch->td_addr) ? 1 : 1 << 3;
        break;
    case SYMM_INT_ST:
        ch->symm_status &= ~val;
        break;
    case HASH_INT_ST:
        break;
    case SYMM_INT_EN:
        ch->symm_int_en = val;
        break;
    case HASH_INT_EN:
        ch->hash_int_en = val;
        break;
    default:
        return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static MemTxResult rk3539_rkce_read(void *opaque, hwaddr off, uint64_t *val,
                                   unsigned size, MemTxAttrs attrs)
{
    RK3539Rkce *s = opaque;

    return rkce_read(s, &s->secure, off, val, attrs);
}

static MemTxResult rk3539_rkce_write(void *opaque, hwaddr off, uint64_t val,
                                    unsigned size, MemTxAttrs attrs)
{
    RK3539Rkce *s = opaque;

    return rkce_write(s, &s->secure, off, val, attrs);
}

static const MemoryRegionOps rk3539_rkce_ops = {
    .read_with_attrs = rk3539_rkce_read,
    .write_with_attrs = rk3539_rkce_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static MemTxResult rk3539_keylad_read(void *opaque, hwaddr off, uint64_t *val,
                                     unsigned size, MemTxAttrs attrs)
{
    RK3539Rkce *s = opaque;

    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }
    switch (off) {
    case KL_APB_CMD:
    case KL_KEY_CLEAR:
        *val = 0; /* The supported commands complete synchronously. */
        break;
    case KL_OTP_KEY_REQ:
        *val = s->kl_request;
        break;
    default:
        return rkce_read(s, &s->ladder, off, val, attrs);
    }
    return MEMTX_OK;
}

static MemTxResult rk3539_keylad_write(void *opaque, hwaddr off, uint64_t val,
                                      unsigned size, MemTxAttrs attrs)
{
    RK3539Rkce *s = opaque;

    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }
    switch (off) {
    case KL_APB_PADDR:
        s->kl_addr = val;
        break;
    case KL_APB_PWDATA:
        s->kl_data = val;
        break;
    case KL_APB_CMD:
        if (val != 1 || s->kl_addr < SYNTH_KEY_DEST || (s->kl_addr & 3) ||
            s->kl_addr - SYNTH_KEY_DEST >= sizeof(s->key_words)) {
            return MEMTX_ERROR;
        }
        s->key_words[(s->kl_addr - SYNTH_KEY_DEST) / 4] = s->kl_data;
        break;
    case KL_OTP_CTRL:
        s->kl_ctrl = val;
        break;
    case KL_OTP_KEY_LEN:
        s->kl_len = val;
        break;
    case KL_OTP_KEY_REQ: {
        unsigned int word = val >> 16;
        unsigned int slot = val & 3;

        /* The same unprovisioned, all-zero OTP array as the OTP model. */
        if (!s->keyreader_armed || s->kl_ctrl || s->kl_len != 32 || slot >= 2 ||
            (val & 0xfffc) != 0x110 || word + 16 > 0x1a0) {
            return MEMTX_ERROR;
        }
        s->keyreader_armed = false;
        memset(&s->key_words[slot * 8], 0, 32);
        s->kl_request = val & ~(1 << 8);
        break;
    }
    case KL_KEY_CLEAR:
        if (val != 1) {
            return MEMTX_ERROR;
        }
        memset(s->key_words, 0, sizeof(s->key_words));
        s->kl_data = 0;
        s->keyreader_armed = false;
        break;
    default:
        return rkce_write(s, &s->ladder, off, val, attrs);
    }
    return MEMTX_OK;
}

static const MemoryRegionOps rk3539_keylad_ops = {
    .read_with_attrs = rk3539_keylad_read,
    .write_with_attrs = rk3539_keylad_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static MemTxResult rk3539_keyreader_write(void *opaque, hwaddr off,
                                         uint64_t val, unsigned size,
                                         MemTxAttrs attrs)
{
    RK3539Rkce *s = opaque;

    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }
    if (off != 0 || val != 1) {
        return MEMTX_DECODE_ERROR;
    }
    /* Synthetic handoff from the OTP setup to the next key-ladder request. */
    s->keyreader_armed = true;
    return MEMTX_OK;
}

static MemTxResult rk3539_keyreader_read(void *opaque, hwaddr off,
                                        uint64_t *val, unsigned size,
                                        MemTxAttrs attrs)
{
    return MEMTX_ACCESS_ERROR;
}

static const MemoryRegionOps rk3539_keyreader_ops = {
    .read_with_attrs = rk3539_keyreader_read,
    .write_with_attrs = rk3539_keyreader_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void rk3539_rkce_reset(Object *obj, ResetType type)
{
    RK3539Rkce *s = RK3539_RKCE(obj);

    s->secure = (RK3539RkceChannel) { 0 };
    s->ladder = (RK3539RkceChannel) { 0 };
    s->kl_addr = s->kl_data = s->kl_request = s->kl_len = s->kl_ctrl = 0;
    s->keyreader_armed = false;
    memset(s->key_words, 0, sizeof(s->key_words));
}

static void rk3539_rkce_init(Object *obj)
{
    RK3539Rkce *s = RK3539_RKCE(obj);

    memory_region_init_io(&s->iomem, obj, &rk3539_rkce_ops, s,
                          TYPE_RK3539_RKCE, 0x2000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    memory_region_init_io(&s->keylad, obj, &rk3539_keylad_ops, s,
                          "rk3539-keylad", 0x10000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->keylad);
    memory_region_init_io(&s->keyreader, obj, &rk3539_keyreader_ops, s,
                          "rk3539-keyreader", 0x10000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->keyreader);
}

static const Property rk3539_rkce_props[] = {
    DEFINE_PROP_BOOL("synthetic-keylad", RK3539Rkce, synthetic_keylad, false),
};

static void rk3539_rkce_class_init(ObjectClass *oc, const void *data)
{
    RESETTABLE_CLASS(oc)->phases.hold = rk3539_rkce_reset;
    DEVICE_CLASS(oc)->desc = "Rockchip RK3539 secure RKCE register interface";
    DEVICE_CLASS(oc)->user_creatable = false;
    device_class_set_props(DEVICE_CLASS(oc), rk3539_rkce_props);
}

static const TypeInfo rk3539_rkce_type = {
    .name = TYPE_RK3539_RKCE,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RK3539Rkce),
    .instance_init = rk3539_rkce_init,
    .class_init = rk3539_rkce_class_init,
};

static void rk3539_rkce_register_types(void)
{
    type_register_static(&rk3539_rkce_type);
}
type_init(rk3539_rkce_register_types)
