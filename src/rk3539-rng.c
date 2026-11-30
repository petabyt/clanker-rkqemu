/* SPDX-License-Identifier: GPL-2.0-or-later */
/* RK3539 secure RKRNG, backed by QEMU's guest entropy API. */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/guest-random.h"
#include "qemu/module.h"
#include "hw/core/sysbus.h"

#define TYPE_RK3539_RNG "rk3539-rng"
OBJECT_DECLARE_SIMPLE_TYPE(RK3539Rng, RK3539_RNG)

enum {
    RNG_CTRL = 0x10, RNG_STATE = 0x14,
    RNG_DRNG = 1 << 3, RNG_TRNG = 1 << 4,
    RNG_TRNG_DATA = 0x50, RNG_DRNG_DATA = 0x70,
};

struct RK3539Rng {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    uint16_t ctrl;
    uint32_t status, config[4];
    uint8_t trng[32], drng[32];
};

static int rng_config_index(hwaddr off)
{
    switch (off) {
    case 0xac: return 0;
    case 0xb8: return 1;
    case 0xbc: return 2;
    case 0xc0: return 3;
    default: return -1;
    }
}

static MemTxResult rk3539_rng_read(void *opaque, hwaddr off, uint64_t *val,
                                  unsigned size, MemTxAttrs attrs)
{
    RK3539Rng *s = opaque;
    int index = rng_config_index(off);

    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }
    if (off == RNG_CTRL) {
        *val = s->ctrl;
    } else if (off == RNG_STATE) {
        *val = s->status;
    } else if (off >= RNG_TRNG_DATA && off < RNG_TRNG_DATA + sizeof(s->trng)) {
        *val = ldl_le_p(s->trng + off - RNG_TRNG_DATA);
    } else if (off >= RNG_DRNG_DATA && off < RNG_DRNG_DATA + sizeof(s->drng)) {
        *val = ldl_le_p(s->drng + off - RNG_DRNG_DATA);
    } else if (index >= 0) {
        *val = s->config[index];
    } else {
        return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static void rng_request(RK3539Rng *s, uint32_t bit, uint8_t *data)
{
    s->status &= ~bit;
    if (qemu_guest_getrandom(data, 32, NULL) == 0) {
        s->status |= bit;
    } else {
        memset(data, 0, 32);
    }
}

static MemTxResult rk3539_rng_write(void *opaque, hwaddr off, uint64_t val,
                                   unsigned size, MemTxAttrs attrs)
{
    RK3539Rng *s = opaque;
    int index = rng_config_index(off);

    if (!attrs.secure || attrs.unspecified) {
        return MEMTX_ACCESS_ERROR;
    }
    if (off == RNG_CTRL) {
        uint32_t mask = val >> 16;
        uint32_t requests = val & mask & (RNG_TRNG | RNG_DRNG);

        s->ctrl = ((s->ctrl & ~mask) | (val & mask)) & ~(RNG_TRNG | RNG_DRNG);
        if (requests & RNG_TRNG) {
            rng_request(s, RNG_TRNG, s->trng);
        }
        if (requests & RNG_DRNG) {
            rng_request(s, RNG_DRNG, s->drng);
        }
    } else if (off == RNG_STATE) {
        s->status &= ~val;
    } else if (index >= 0) {
        s->config[index] = val;
    } else {
        return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static const MemoryRegionOps rk3539_rng_ops = {
    .read_with_attrs = rk3539_rng_read,
    .write_with_attrs = rk3539_rng_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void rk3539_rng_reset(Object *obj, ResetType type)
{
    RK3539Rng *s = RK3539_RNG(obj);

    s->ctrl = s->status = 0;
    memset(s->trng, 0, sizeof(s->trng));
    memset(s->drng, 0, sizeof(s->drng));
    memset(s->config, 0, sizeof(s->config));
}

static void rk3539_rng_init(Object *obj)
{
    RK3539Rng *s = RK3539_RNG(obj);

    memory_region_init_io(&s->iomem, obj, &rk3539_rng_ops, s,
                          TYPE_RK3539_RNG, 0x10000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
}

static void rk3539_rng_class_init(ObjectClass *oc, const void *data)
{
    RESETTABLE_CLASS(oc)->phases.hold = rk3539_rng_reset;
    DEVICE_CLASS(oc)->desc = "Rockchip RK3539 secure random generator";
    DEVICE_CLASS(oc)->user_creatable = false;
}

static const TypeInfo rk3539_rng_type = {
    .name = TYPE_RK3539_RNG,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RK3539Rng),
    .instance_init = rk3539_rng_init,
    .class_init = rk3539_rng_class_init,
};

static void rk3539_rng_register_types(void)
{
    type_register_static(&rk3539_rng_type);
}
type_init(rk3539_rng_register_types)
