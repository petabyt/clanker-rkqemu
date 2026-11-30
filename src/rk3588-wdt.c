/* RK3588 WDT0: reset-mode subset of the DesignWare APB watchdog. */
#include "qemu/osdep.h"
#include "hw/core/sysbus.h"
#include "qemu/timer.h"
#include "system/watchdog.h"
#include "system/address-spaces.h"
#include "hw/core/qdev-properties.h"

#define TYPE_RK3588_WDT "rk3588-wdt"
OBJECT_DECLARE_SIMPLE_TYPE(RK3588WdtState, RK3588_WDT)

#define WDT_HZ 24000000

struct RK3588WdtState {
    SysBusDevice parent_obj;
    MemoryRegion iomem;
    QEMUTimer *timer;
    int64_t deadline_ns;
    uint32_t control;
    uint32_t top;
    bool check_routing;
};

static void rk3588_wdt_reload(RK3588WdtState *s)
{
    uint64_t ticks = 1ULL << (16 + s->top);

    s->deadline_ns = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL) +
                     DIV_ROUND_UP(ticks * NANOSECONDS_PER_SECOND, WDT_HZ);
    timer_mod_ns(s->timer, s->deadline_ns);
}

static void rk3588_wdt_expired(void *opaque)
{
    RK3588WdtState *s = opaque;

    if (s->check_routing) {
        uint32_t cru = ldl_le_phys(&address_space_memory, 0xfd7c0c10);
        uint32_t sgrf = ldl_le_phys(&address_space_memory, 0xfd586008);

        /* The observed GenBook reset used first-global WDT routing and
         * both BUSSGRF watchdog reset gates. Other routes are not modeled. */
        if ((cru & 0x840) != 0x840 || (sgrf & 0xc00) != 0xc00) {
            rk3588_wdt_reload(s);
            return;
        }
    }
    watchdog_perform_action();
}

static uint64_t rk3588_wdt_read(void *opaque, hwaddr off, unsigned size)
{
    RK3588WdtState *s = opaque;

    switch (off) {
    case 0x00:
        return s->control;
    case 0x04:
        return s->top;
    case 0x08:
        if (timer_pending(s->timer)) {
            int64_t ns = s->deadline_ns - qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);

            return ns > 0 ? ns * WDT_HZ / NANOSECONDS_PER_SECOND : 0;
        }
        return 0;
    default:
        return 0;
    }
}

static void rk3588_wdt_write(void *opaque, hwaddr off, uint64_t val,
                            unsigned size)
{
    RK3588WdtState *s = opaque;

    switch (off) {
    case 0x00: {
        bool was_enabled = s->control & 1;

        /* Enable is sticky until reset. No interrupt response modeled. */
        s->control = (val & 0x1d) | was_enabled;
        if (!was_enabled && (s->control & 1)) {
            rk3588_wdt_reload(s);
        }
        break;
    }
    case 0x04:
        s->top = val & 0xf;
        break;
    case 0x0c:
        if ((s->control & 1) && val == 0x76) {
            rk3588_wdt_reload(s);
        }
        break;
    }
}

static const MemoryRegionOps rk3588_wdt_ops = {
    .read = rk3588_wdt_read,
    .write = rk3588_wdt_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid.min_access_size = 4,
    .valid.max_access_size = 4,
};

static void rk3588_wdt_init(Object *obj)
{
    RK3588WdtState *s = RK3588_WDT(obj);

    memory_region_init_io(&s->iomem, obj, &rk3588_wdt_ops, s,
                          TYPE_RK3588_WDT, 0x100);
    sysbus_init_mmio(SYS_BUS_DEVICE(obj), &s->iomem);
    s->timer = timer_new_ns(QEMU_CLOCK_VIRTUAL, rk3588_wdt_expired, s);
}

static void rk3588_wdt_finalize(Object *obj)
{
    timer_free(RK3588_WDT(obj)->timer);
}

static void rk3588_wdt_reset_hold(Object *obj, ResetType type)
{
    RK3588WdtState *s = RK3588_WDT(obj);

    timer_del(s->timer);
    s->control = 0;
    s->top = 0;
}

static const Property rk3588_wdt_properties[] = {
    DEFINE_PROP_BOOL("check-routing", RK3588WdtState, check_routing, false),
};

static void rk3588_wdt_class_init(ObjectClass *oc, const void *data)
{
    RESETTABLE_CLASS(oc)->phases.hold = rk3588_wdt_reset_hold;
    DEVICE_CLASS(oc)->desc = "RK3588 WDT0 (reset mode)";
    DEVICE_CLASS(oc)->user_creatable = false;
    device_class_set_props(DEVICE_CLASS(oc), rk3588_wdt_properties);
}

static const TypeInfo rk3588_wdt_types[] = {
    {
        .name = TYPE_RK3588_WDT,
        .parent = TYPE_SYS_BUS_DEVICE,
        .instance_size = sizeof(RK3588WdtState),
        .instance_init = rk3588_wdt_init,
        .instance_finalize = rk3588_wdt_finalize,
        .class_init = rk3588_wdt_class_init,
    },
};

DEFINE_TYPES(rk3588_wdt_types)
