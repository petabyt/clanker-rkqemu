/* SPDX-License-Identifier: GPL-2.0-or-later */
/* RK3539 SARADC single conversions, using the Rockchip v2 register layout. */
#include "qemu/osdep.h"
#include "qemu/module.h"
#include "hw/core/irq.h"
#include "hw/core/sysbus.h"

#define TYPE_RK3539_SARADC "rk3539-saradc"
OBJECT_DECLARE_SIMPLE_TYPE(RK3539Saradc, RK3539_SARADC)

enum {
    CONV = 0x000, T_PD = 0x004, T_DAS = 0x00c, T_SEL = 0x010,
    INT_EN = 0x104, STATUS = 0x10c, INT_ST = 0x110, DATA = 0x120,
    START = 1 << 4, SINGLE = 1 << 5,
};

struct RK3539Saradc {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    qemu_irq irq;
    uint32_t conv, t_pd, t_das, t_sel, int_en, int_st;
    uint32_t samples[8];
};

static uint64_t saradc_read(void *opaque, hwaddr off, unsigned size)
{
    RK3539Saradc *s = opaque;

    switch (off) {
    case CONV: return s->conv;
    case T_PD: return s->t_pd;
    case T_DAS: return s->t_das;
    case T_SEL: return s->t_sel;
    case INT_EN: return s->int_en;
    case STATUS: return 0; /* Synchronous model is never busy. */
    case INT_ST: return s->int_st;
    default:
        if (off >= DATA && off < DATA + sizeof(s->samples)) {
            return s->samples[(off - DATA) / 4];
        }
        return 0;
    }
}

static void saradc_update_irq(RK3539Saradc *s)
{
    qemu_set_irq(s->irq, (s->int_en & s->int_st) != 0);
}

static void saradc_write(void *opaque, hwaddr off, uint64_t val, unsigned size)
{
    RK3539Saradc *s = opaque;
    uint32_t mask = val >> 16;

    switch (off) {
    case CONV:
        s->conv = (s->conv & ~mask) | (val & mask);
        if (s->conv & START) {
            unsigned ch = s->conv & 0xf;

            s->conv &= ~START;
            if ((s->conv & SINGLE) && ch < ARRAY_SIZE(s->samples)) {
                /* Unconnected virtual input, no external buttons or sensors. */
                s->samples[ch] = 0x1fff;
                s->int_st |= 1;
            }
        }
        break;
    case T_PD: s->t_pd = val; break;
    case T_DAS: s->t_das = val; break;
    case T_SEL: s->t_sel = val; break;
    case INT_EN: s->int_en = (s->int_en & ~mask) | (val & mask & 1); break;
    case INT_ST: s->int_st &= ~val; break;
    }
    saradc_update_irq(s);
}

static const MemoryRegionOps saradc_ops = {
    .read = saradc_read,
    .write = saradc_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

static void saradc_reset(Object *obj, ResetType type)
{
    RK3539Saradc *s = RK3539_SARADC(obj);

    s->conv = s->t_pd = s->t_das = s->t_sel = s->int_en = s->int_st = 0;
    memset(s->samples, 0, sizeof(s->samples));
    saradc_update_irq(s);
}

static void saradc_init(Object *obj)
{
    RK3539Saradc *s = RK3539_SARADC(obj);

    memory_region_init_io(&s->iomem, obj, &saradc_ops, s,
                          TYPE_RK3539_SARADC, 0x10000);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    sysbus_init_irq(SYS_BUS_DEVICE(obj), &s->irq);
}

static void saradc_class_init(ObjectClass *oc, const void *data)
{
    RESETTABLE_CLASS(oc)->phases.hold = saradc_reset;
    DEVICE_CLASS(oc)->desc = "Rockchip RK3539 SARADC";
    DEVICE_CLASS(oc)->user_creatable = false;
}

static const TypeInfo saradc_type = {
    .name = TYPE_RK3539_SARADC,
    .parent = TYPE_SYS_BUS_DEVICE,
    .instance_size = sizeof(RK3539Saradc),
    .instance_init = saradc_init,
    .class_init = saradc_class_init,
};

static void saradc_register_types(void)
{
    type_register_static(&saradc_type);
}
type_init(saradc_register_types)
