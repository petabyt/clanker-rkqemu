/* SPDX-License-Identifier: GPL-2.0-or-later */
/* RK3539 OTP, read-only SBPI and nonsecure user paths. */
#include "qemu/osdep.h"
#include "qemu/log.h"
#include "qemu/module.h"
#include "hw/core/sysbus.h"
#include "hw/core/qdev-properties.h"

#define TYPE_RK3539_OTP "rk3539-otp"
OBJECT_DECLARE_SIMPLE_TYPE(RK3539Otp, RK3539_OTP)

/* Offsets from the secure-bank table in the RK3539 vendor OP-TEE driver. */
enum {
    CMD_VALID = 0x02c,
    SBPI_STATUS = 0x030,
    USER_CTRL = 0x154,
    SBPI_CTRL = 0x17c,
    CS_VALID = 0x198,
    INT_STATUS = 0x2b8,
    PHY_CTRL = 0x2c8,
    CMD_BASE = 0x1000,
    ECC_STATUS = 0x2008,
    DATA_LO = 0x2020,
    DATA_HI = 0x2024,
    NS_USER_ADDR = 0x1d8,
    NS_USER_START = 0xac,
    NS_USER_ECC = 0x144,
    NS_USER_DATA = 0x2d8,
};

struct RK3539Otp {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    uint16_t ctrl, cmd_valid, cs_valid, user, phy, status, data;
    uint8_t cmd[8];
    unsigned addr;
    bool addr_valid, standby;
    bool secure_only;
    uint16_t user_addr;
};

static hwaddr rk3539_otp_offset(RK3539Otp *s, hwaddr off)
{
    if (s->secure_only) {
        switch (off) {
        case 0x2e4: return NS_USER_ADDR;
        case 0x0b8: return NS_USER_START;
        case NS_USER_ADDR:
        case NS_USER_START:
        case NS_USER_ECC:
        case NS_USER_DATA:
            return (hwaddr)-1;
        default: return off;
        }
    }
    switch (off) {
    case 0x1f8: return SBPI_CTRL;
    case 0x2c0: return CMD_VALID;
    case 0x048: return CS_VALID;
    case 0x2a4: return SBPI_STATUS;
    case 0x1c4: return PHY_CTRL;
    case 0x0e4: return USER_CTRL;
    case 0x16c: return INT_STATUS;
    default:
        /* Secure-only register offsets are not decoded in this bank. */
        return off >= 0x1000 || off == NS_USER_ADDR ||
               off == NS_USER_START || off == NS_USER_ECC ||
               off == NS_USER_DATA ? off : (hwaddr)-1;
    }
}

static uint16_t hiword_update(uint16_t old, uint32_t val)
{
    uint16_t mask = val >> 16;

    return (old & ~mask) | (val & mask);
}

static void rk3539_otp_command(RK3539Otp *s)
{
    static const uint8_t read_cycle[] = { 0, 0, 0x40, 0x40, 0, 2, 0x80, 0x81 };

    if ((s->cmd_valid == 1 && s->cmd[0] == 0xbf) ||
        (s->cmd_valid == 2 && s->cmd[1] == 0xbf &&
         (s->cmd[0] == 1 || s->cmd[0] == 2))) {
        /* Reset / standby transitions do not program the fuse array. */
        s->standby = s->cmd_valid == 2 && s->cmd[0] == 2;
        s->addr_valid = false;
    } else if (s->cmd_valid == 1 && s->cmd[0] == 0xfa &&
               (s->cmd[1] == 0 || s->cmd[1] == 9)) {
        /* ECC selection has no effect on the unprovisioned array. */
    } else if (s->cmd_valid == 2 && s->cmd[0] == 0xfc) {
        s->addr = s->cmd[1] | (s->cmd[2] << 8);
        s->addr_valid = s->secure_only ? s->addr < 0x1a0 :
                        s->addr >= 0x1a0 && s->addr < 0x200;
        if (!s->addr_valid) {
            return;
        }
    } else if (s->cmd_valid == 7 && s->addr_valid &&
               !memcmp(s->cmd, read_cycle, sizeof(read_cycle))) {
        s->data = 0; /* Unprovisioned, immutable virtual fuse array. */
    } else if (s->cmd_valid == 1 && s->cmd[0] == 0xa0 && !s->cmd[1]) {
        s->addr_valid = false;
    } else {
        qemu_log_mask(LOG_UNIMP, "rk3539-otp: unsupported %s SBPI command "
                      "0x%02x (count field %u)\n", s->secure_only ? "secure" :
                      "nonsecure", s->cmd[0], s->cmd_valid);
        return;
    }
    s->status |= 1 << 1;
}

static MemTxResult rk3539_otp_read(void *opaque, hwaddr off, uint64_t *val,
                                  unsigned size, MemTxAttrs attrs)
{
    RK3539Otp *s = opaque;

    if (s->secure_only && (!attrs.secure || attrs.unspecified)) {
        return MEMTX_ACCESS_ERROR;
    }
    switch (rk3539_otp_offset(s, off)) {
    case CMD_VALID: *val = s->cmd_valid; break;
    case CS_VALID: *val = s->cs_valid; break;
    case SBPI_CTRL: *val = s->ctrl; break;
    case PHY_CTRL: *val = s->phy; break;
    case USER_CTRL: *val = s->user; break;
    case INT_STATUS: *val = s->status; break;
    case SBPI_STATUS: *val = s->standby ? 1 << 4 : 0; break;
    case ECC_STATUS: *val = 0; break;
    case DATA_LO: *val = s->data & 0xff; break;
    case DATA_HI: *val = s->data >> 8; break;
    case NS_USER_ECC:
    case NS_USER_DATA: *val = 0; break;
    default: return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static MemTxResult rk3539_otp_write(void *opaque, hwaddr off, uint64_t val,
                                   unsigned size, MemTxAttrs attrs)
{
    RK3539Otp *s = opaque;

    if (s->secure_only && (!attrs.secure || attrs.unspecified)) {
        return MEMTX_ACCESS_ERROR;
    }
    /* Packaged U-Boot uses the legacy offset only to exit user mode. */
    if (!s->secure_only && off == 0x100 && val == 0x10000) {
        s->user &= ~1;
        return MEMTX_OK;
    }
    switch (rk3539_otp_offset(s, off)) {
    case CMD_VALID: s->cmd_valid = hiword_update(s->cmd_valid, val); break;
    case CS_VALID: s->cs_valid = hiword_update(s->cs_valid, val); break;
    case PHY_CTRL: s->phy = hiword_update(s->phy, val); break;
    case USER_CTRL: s->user = hiword_update(s->user, val); break;
    case INT_STATUS:
        /* The NS kernel driver uses plain W1C; firmware also uses a mask. */
        if (s->secure_only || (val >> 16)) {
            val &= val >> 16;
        }
        s->status &= ~val;
        break;
    case NS_USER_ADDR: s->user_addr = hiword_update(s->user_addr, val); break;
    case NS_USER_START:
        if ((val & 0x10001) == 0x10001 && (s->user & 1) &&
            s->user_addr < (s->secure_only ? 0x1a0 : 0x60)) {
            s->status |= 1 << 2;
        }
        break;
    case SBPI_CTRL:
        s->ctrl = hiword_update(s->ctrl, val);
        if (s->ctrl & 1) {
            s->ctrl &= ~1;
            rk3539_otp_command(s);
        }
        break;
    default:
        if (off >= CMD_BASE && off < CMD_BASE + 4 * ARRAY_SIZE(s->cmd)) {
            s->cmd[(off - CMD_BASE) / 4] = val;
            break;
        }
        return MEMTX_DECODE_ERROR;
    }
    return MEMTX_OK;
}

static const MemoryRegionOps rk3539_otp_ops = {
    .read_with_attrs = rk3539_otp_read,
    .write_with_attrs = rk3539_otp_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void rk3539_otp_reset(Object *obj, ResetType type)
{
    RK3539Otp *s = RK3539_OTP(obj);

    s->ctrl = s->cmd_valid = s->cs_valid = s->user = s->phy = 0;
    s->status = s->data = s->addr = 0;
    s->user_addr = 0;
    s->addr_valid = s->standby = false;
    memset(s->cmd, 0, sizeof(s->cmd));
}

static void rk3539_otp_init(Object *obj)
{
    RK3539Otp *s = RK3539_OTP(obj);

    memory_region_init_io(&s->iomem, obj, &rk3539_otp_ops, s,
                          TYPE_RK3539_OTP, 0x10000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
}

static const Property rk3539_otp_props[] = {
    DEFINE_PROP_BOOL("secure-only", RK3539Otp, secure_only, false),
};

static void rk3539_otp_class_init(ObjectClass *oc, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(oc);

    RESETTABLE_CLASS(oc)->phases.hold = rk3539_otp_reset;
    dc->desc = "Rockchip RK3539 OTP controller";
    dc->user_creatable = false;
    device_class_set_props(dc, rk3539_otp_props);
}

static const TypeInfo rk3539_otp_type = {
    .name = TYPE_RK3539_OTP,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RK3539Otp),
    .instance_init = rk3539_otp_init,
    .class_init = rk3539_otp_class_init,
};

static void rk3539_otp_register_types(void)
{
    type_register_static(&rk3539_otp_type);
}
type_init(rk3539_otp_register_types)
