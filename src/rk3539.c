/*
 * Minimal RK3539 machine for RK3538 DDR firmware bring-up.
 * The reset hook is a BootROM substitute, not an eMMC controller model.
 *
 * SPDX-License-Identifier: GPL-2.0-or-later
 */
#include "qemu/osdep.h"
#include "qapi/error.h"
#include "qapi/visitor.h"
#include "qemu/error-report.h"
#include "qemu/units.h"
#include "hw/core/boards.h"
#include "hw/core/cpu.h"
#include "hw/core/qdev-properties.h"
#include "hw/core/sysbus.h"
#include "hw/arm/bsa.h"
#include "hw/intc/arm_gic_common.h"
#include "hw/intc/arm_gic.h"
#include "hw/misc/unimp.h"
#include "system/address-spaces.h"
#include "system/block-backend-global-state.h"
#include "system/block-backend-io.h"
#include "system/physmem.h"
#include "system/reset.h"
#include "system/runstate.h"
#include "system/system.h"
#include "target/arm/cpu.h"
#include "target/arm/cpu-qom.h"
#include "target/arm/gtimer.h"
#include "dw-apb-uart.h"
#include "rk3588-sdhci.h"
#include "rk3588-sfc.h"
#include "rk3588-timer.h"
#include "rk3588-i2c.h"
#include "rk3588-dwmshc.h"
#include "rk3588-iommu.h"
#include "rk3588-hdmi.h"
#include "rk3588-display.h"
#include "rk3588-stubs.h"

#define RK3539_SRAM_BASE    0xfafd0000ULL
#define RK3539_DDR_ENTRY    0xfafd1000ULL
#define RK3539_STACK_TOP    0xfafe4000ULL
#define RK3539_SRAM_END     0xfaff0000ULL /* Datasheet: 128 KiB system SRAM. */
/* Preserve the existing synthetic eMMC loader's reserved stack boundary. */
#define RK3539_RUNTIME_STACK_BASE 0xfafe8000ULL
#define RK3539_BOOT_IDLE    0xffff0000ULL
#define RK3539_BOOT_GATE    (RK3539_BOOT_IDLE + 0x1000)
#define RK3539_SPL_ENTRY    0x03d00000ULL /* rkbin RK3538MINIALL.ini */
#define RK3539_ATAGS        0x001fe000ULL
#define RK3539_RAM_SIZE     GiB
#define RK3539_UART_BASE    0xfdc50000ULL
#define RK3539_BOOT_MODE_REG  0xfd181000ULL
#define RK3539_BOOT_BROM_DOWNLOAD 0xef08a53cu
#define RK3539_GLOBAL_RESET   0xfd000c08ULL
#define RK3539_IDB_OFFSET   (64 * 512)
#define RK3539_IDB_MAGIC    0x534e4b52U /* RKNS */
#define RK3539_IDB_SIZE     2048
#define RK3539_DDR_GRF      0xfd130000ULL
#define RK3539_DDR_PHY      0xfd720000ULL
#define RK3539_DDR_CTL      0xfd730000ULL
#define RK3539_OTP          0xfd9e0000ULL

/* An external xHCI peer for qtests, not a model of an RK3539 host port. */
static bool rk3539_dwc3_test_host;
/* Opt-in USB/IP export of the shared OTG gadget (localhost by default). */
static bool rk3539_usbip_server;

static void rk3539_get_dwc3_test_host(Object *obj, Visitor *v,
                                      const char *name, void *opaque,
                                      Error **errp)
{
    bool value = rk3539_dwc3_test_host;
    visit_type_bool(v, name, &value, errp);
}

static void rk3539_set_dwc3_test_host(Object *obj, Visitor *v,
                                      const char *name, void *opaque,
                                      Error **errp)
{
    visit_type_bool(v, name, &rk3539_dwc3_test_host, errp);
}

static void rk3539_get_usbip_server(Object *obj, Visitor *v,
                                    const char *name, void *opaque,
                                    Error **errp)
{
    bool value = rk3539_usbip_server;
    visit_type_bool(v, name, &value, errp);
}

static void rk3539_set_usbip_server(Object *obj, Visitor *v,
                                    const char *name, void *opaque,
                                    Error **errp)
{
    visit_type_bool(v, name, &rk3539_usbip_server, errp);
}
#define RK3539_GIC_SPIS     256 /* EVB FIQ debugger signal is SPI 243. */
#define RK3539_GIC_CPU_IFS  4
#define RK3539_GPIO_FIRST   0xfc300000ULL
#define RK3539_GPIO_STRIDE  0x100000

/* Register windows touched by the v1.03 blob. No physical training. */
static const struct {
    hwaddr base;
    unsigned size;
    const char *name;
} rk3539_windows[] = {
    { 0xfd000000, 0x91000, "cru" },
    { 0xfd100000, 0x1000, "bl31-sys-grf" },
    { 0xfd110000, 0x1000, "bl31-grf" },
    { RK3539_DDR_GRF, 0x1000, "ddr-grf" },
    { 0xfd170000, 0x1000, "vo-grf" },
    { 0xfd180000, 0x2000, "system-grf" },
    { 0xfd190000, 0x10000, "phpl-grf" },
    { 0xfdb80000, 0x10000, "hdmi-phy" },
    { 0xfd1b0000, 0x80000, "ioc-grf" },
    { 0xfd300000, 0x1000, "secure-cru" },
    { 0xfd310000, 0x1000, "spl-security" },
    { 0xfd320000, 0x1000, "secure-grf" },
    { 0xfd330000, 0x1000, "bl31-security" },
    /* SCMI clock-rate changes program these PVTPLL windows. */
    { 0xfd500000, 0x100, "core0-pvtpll" },
    { 0xfd510000, 0x100, "core1-pvtpll" },
    { 0xfd520000, 0x100, "bl31-pvtpll" },
    { 0xfd600000, 0x100, "gpu-pvtpll" },
    { RK3539_DDR_PHY, 0x1000, "ddr-phy" },
    { RK3539_DDR_CTL, 0x5000, "ddr-controller" },
    { 0xfdba0000, 0x1000, "spl-board-setup" },
    { 0xfdbc0000, 0x1000, "macphy" },
    { 0xfdc74000, 0x5000, "bl31-pmu" },
    { 0xfde30000, 0x1000, "empty-nand" },
};

typedef struct RK3539Regs {
    MemoryRegion iomem;
    hwaddr base;
    uint32_t *regs;
    uint32_t *ddr_grf;
} RK3539Regs;

typedef struct RK3539Boot {
    uint8_t *ddr;
    size_t ddr_len;
    uint8_t *spl;
    size_t spl_len;
    bool spl_ready;
    hwaddr entry;
    RK3539Regs windows[ARRAY_SIZE(rk3539_windows)];
} RK3539Boot;

static uint64_t rk3539_regs_read(void *opaque, hwaddr off, unsigned size)
{
    RK3539Regs *s = opaque;
    uint32_t *regs = s->regs;

    switch (s->base + off) {
    case 0xfd180408: /* PMU_GRF HDMI HPD: fixed attached sink. */
        return 1 << 3;
    case 0xfdb80000 + 4 * 0xa9: /* Innosilicon pre-PLL lock. */
        return !(regs[0xa0] & 1) && regs[0xa1] && (regs[0xb0] & 4);
    case 0xfdb80000 + 4 * 0xaf: /* Post-PLL locks before TMDS driver enable. */
        return !(regs[0xaa] & 1) && regs[0xab] && regs[0xac];
    case 0xfdc78080: /* Secondary cores are powered off. */
        return regs[off / 4] | 0xe;
    case 0xfde30000:
        return regs[0] | (1 << 9); /* NFC ready even without a chip. */
    case 0xfd070004: /* PLL CON1 lock for the SPL clock driver. */
    case 0xfd070044:
    case 0xfd028024: /* DDR PLL CON1, also polled by the BSP clock driver. */
        return regs[off / 4] | (1 << 10);
    case RK3539_DDR_CTL + 0x324: /* SWSTAT acknowledges SWCTL. */
        return regs[0x320 / 4] & 1;
    case RK3539_DDR_CTL + 0x04: /* Normal mode or requested self-refresh. */
        return regs[0x30 / 4] & 0x20 ? 0x23 : 1;
    case RK3539_DDR_CTL + 0x1bc: /* DFISTAT init complete. */
        return !(s->ddr_grf[0] & 2);
    case RK3539_DDR_PHY + 0x20c: /* Write leveling / rank detection. */
        if ((regs[0x04 / 4] & 0x3c) == 0x34) {
            return 0; /* No second rank. */
        }
        return (regs[0] & 0x1f00) | ((regs[0] >> 8) & 0x1f);
    case RK3539_DDR_PHY + 0x1f0:
        return 0x81; /* Read/write training reports completion. */
    default:
        return regs[off / 4];
    }
}

static void rk3539_regs_write(void *opaque, hwaddr off, uint64_t val,
                              unsigned size)
{
    RK3539Regs *s = opaque;

    if (s->base + off == RK3539_DDR_CTL + 0x10) {
        val &= ~(1u << 31); /* MRCTRL0.mr_wr self-clears. */
    } else if (s->base + off == RK3539_GLOBAL_RESET &&
               val == 0xfdb9u) {
        /* rk3539_reset_to_maskrom(): boot mode is written first. Honor the
         * full sequence instead of a stray global-reset register write. */
        uint32_t mode = 0;

        physical_memory_read(RK3539_BOOT_MODE_REG, &mode, sizeof(mode));
        if (mode == RK3539_BOOT_BROM_DOWNLOAD) {
            qemu_system_reset_request(SHUTDOWN_CAUSE_GUEST_RESET);
            return;
        }
    } else if (s->base == RK3539_DDR_GRF ||
               (s->base == 0xfdbc0000 &&
                (off == 0xa0 || off == 0xb0 || off == 0xb4))) {
        /* rockchip-fephy uses hiword masks for these PHY controls. */
        uint32_t mask = val >> 16;

        val = (s->regs[off / 4] & ~mask) | (val & mask);
    }
    s->regs[off / 4] = val;
}

static const MemoryRegionOps rk3539_regs_ops = {
    .read = rk3539_regs_read,
    .write = rk3539_regs_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 4, .max_access_size = 4 },
};

/* NAND READ ID uses a byte-wide port. Zero identifies no chip. */
static const MemoryRegionOps rk3539_empty_nand_ops = {
    .read = rk3539_regs_read,
    .write = rk3539_regs_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static bool rk3539_fix_ddr_tag(void)
{
    uint8_t tags[0x2000];

    physical_memory_read(RK3539_ATAGS, tags, sizeof(tags));
    for (size_t off = 0; off + 8 <= sizeof(tags);) {
        uint8_t *tag = tags + off;
        uint32_t words = ldl_le_p(tag);

        if (words < 2 || words > (sizeof(tags) - off) / 4) {
            break;
        }
        if (ldl_le_p(tag + 4) == 0x54410052) { /* ATAG_DDR_MEM */
            uint32_t hash = 0x47c6a7e6;

            /* The v1.03 blob emits one bank at 0, with the size at +24. */
            if (words != 0x30 || ldl_le_p(tag + 8) != 1 || ldq_le_p(tag + 16)) {
                return false;
            }
            stq_le_p(tag + 24, RK3539_RAM_SIZE);
            for (size_t i = 0; i < words * 4 - 4; i++) {
                hash ^= (hash << 5) + tag[i] + (hash >> 2);
            }
            stl_le_p(tag + words * 4 - 4, hash);
            physical_memory_write(RK3539_ATAGS + off, tag, words * 4);
            return true;
        }
        off += words * 4;
    }
    return false;
}

static void rk3539_boot_gate_write(void *opaque, hwaddr off, uint64_t val,
                                   unsigned size)
{
    RK3539Boot *boot = opaque;

    if (off || val || !boot->spl || boot->spl_ready) {
        return;
    }
    if (!rk3539_fix_ddr_tag()) {
        error_report("rk3539: no usable DDR memory tag; not starting SPL");
        return;
    }
    physical_memory_write(RK3539_SPL_ENTRY, boot->spl, boot->spl_len);
    boot->spl_ready = true;
}

static uint64_t rk3539_boot_gate_read(void *opaque, hwaddr off, unsigned size)
{
    RK3539Boot *boot = opaque;

    return !off && boot->spl_ready ? RK3539_SPL_ENTRY : 0;
}

static const MemoryRegionOps rk3539_boot_gate_ops = {
    .read = rk3539_boot_gate_read,
    .write = rk3539_boot_gate_write,
    .endianness = DEVICE_LITTLE_ENDIAN,
    .valid = { .min_access_size = 1, .max_access_size = 4 },
};

static void rk3539_boot_reset(void *opaque)
{
    RK3539Boot *boot = opaque;
    ARMCPU *cpu = ARM_CPU(first_cpu);
    uint8_t bootdata[32] = { 0 };

    boot->spl_ready = false;
    for (size_t i = 0; i < ARRAY_SIZE(rk3539_windows); i++) {
        memset(boot->windows[i].regs, 0, rk3539_windows[i].size);
    }
    if (!boot->ddr) {
        cpu_set_pc(CPU(cpu), RK3539_BOOT_IDLE);
        return;
    }

    /* Provisional BootROM ABI; the blob copies 32 bytes from x0. */
    physical_memory_write(RK3539_SRAM_BASE, bootdata, sizeof(bootdata));
    physical_memory_write(boot->entry, boot->ddr, boot->ddr_len);
    cpu->env.xregs[0] = RK3539_SRAM_BASE;
    cpu->env.xregs[1] = 8;
    cpu->env.xregs[30] = RK3539_BOOT_IDLE;
    cpu->env.xregs[31] = RK3539_STACK_TOP;
    cpu_set_pc(CPU(cpu), boot->entry);
}

static void rk3539_load_idb(RK3539Boot *boot, BlockBackend *emmc)
{
    uint8_t header[RK3539_IDB_SIZE];
    int64_t capacity = blk_getlength(emmc);
    unsigned offset, len, load;

    /* QEMU convention: v2 ID block at LBA 64 of the eMMC user area. */
    if (capacity < RK3539_IDB_OFFSET + RK3539_IDB_SIZE ||
        blk_pread(emmc, RK3539_IDB_OFFSET, sizeof(header), header, 0) < 0 ||
        ldl_le_p(header) != RK3539_IDB_MAGIC ||
        lduw_le_p(header + 0xa) < 1 || lduw_le_p(header + 0xa) > 4) {
        error_report("rk3539: no valid Rockchip v2 header at eMMC LBA 64");
        exit(1);
    }

    /* First v2 image entry: offset and size in 512-byte sectors. The load
     * address mirrors the vendor download header: 0xffffffff selects the
     * chip default (0xfafd1000); any explicit address is honored. */
    offset = RK3539_IDB_OFFSET + lduw_le_p(header + 0x78) * 512;
    len = lduw_le_p(header + 0x7a) * 512;
    load = ldl_le_p(header + 0x7c);
    boot->entry = load == 0xffffffffU ? RK3539_DDR_ENTRY : load;
    hwaddr image_limit = boot->entry >= RK3539_STACK_TOP ?
                         RK3539_SRAM_END - 4 * KiB :
                         RK3539_RUNTIME_STACK_BASE;
    if (boot->entry < RK3539_DDR_ENTRY ||
        boot->entry >= image_limit || len > image_limit - boot->entry ||
        offset < RK3539_IDB_OFFSET + sizeof(header) || !len ||
        offset > capacity || len > capacity - offset) {
        error_report("rk3539: eMMC DDR image is outside the boot area or SRAM");
        exit(1);
    }

    boot->ddr = g_malloc(len);
    boot->ddr_len = len;
    if (blk_pread(emmc, offset, len, boot->ddr, 0) < 0) {
        error_report("rk3539: could not read the eMMC DDR payload");
        exit(1);
    }

    if (lduw_le_p(header + 0xa) >= 2 && lduw_le_p(header + 0xd2)) {
        unsigned spl_off = RK3539_IDB_OFFSET + lduw_le_p(header + 0xd0) * 512;
        unsigned spl_len = lduw_le_p(header + 0xd2) * 512;

        if (spl_off < offset + len || spl_off > capacity ||
            spl_len > capacity - spl_off || spl_len > MiB) {
            error_report("rk3539: invalid eMMC SPL bounds");
            exit(1);
        }
        boot->spl = g_malloc(spl_len);
        boot->spl_len = spl_len;
        if (blk_pread(emmc, spl_off, spl_len, boot->spl, 0) < 0) {
            error_report("rk3539: could not read the eMMC SPL payload");
            exit(1);
        }
    }
}

static DeviceState *rk3539_create_gic(DeviceState *cpu)
{
    DeviceState *gic = qdev_new(TYPE_ARM_GIC);
    SysBusDevice *bus = SYS_BUS_DEVICE(gic);
    const unsigned inputs[] = { ARM_CPU_IRQ, ARM_CPU_FIQ,
                                ARM_CPU_VIRQ, ARM_CPU_VFIQ };
    const unsigned timers[] = {
        [GTIMER_PHYS] = ARCH_TIMER_NS_EL1_IRQ,
        [GTIMER_VIRT] = ARCH_TIMER_VIRT_IRQ,
        [GTIMER_HYP] = ARCH_TIMER_NS_EL2_IRQ,
        [GTIMER_SEC] = ARCH_TIMER_S_EL1_IRQ,
    };

    qdev_prop_set_uint32(gic, "revision", 2);
    /* The SoC has four GIC CPU interfaces even when only CPU0 runs.
     * QEMU's UP GIC makes ITARGETSR RAZ/WI, so this SMP guest would
     * otherwise find no target for a CPU0 software interrupt.
     */
    qdev_prop_set_uint32(gic, "num-cpu", RK3539_GIC_CPU_IFS);
    qdev_prop_set_uint32(gic, "num-irq", RK3539_GIC_SPIS + GIC_INTERNAL);
    qdev_prop_set_bit(gic, "has-security-extensions", true);
    qdev_prop_set_bit(gic, "has-virtualization-extensions", true);
    sysbus_realize_and_unref(bus, &error_fatal);
    sysbus_mmio_map(bus, 0, 0xfdf11000);
    sysbus_mmio_map(bus, 1, 0xfdf12000);
    sysbus_mmio_map(bus, 2, 0xfdf14000);
    sysbus_mmio_map(bus, 3, 0xfdf16000);
    for (size_t i = 0; i < ARRAY_SIZE(inputs); i++) {
        qdev_connect_gpio_out(cpu, i, qdev_get_gpio_in(gic, RK3539_GIC_SPIS + timers[i]));
        /* Each output class has one line per interface; wire CPU0 only. */
        sysbus_connect_irq(bus, i * RK3539_GIC_CPU_IFS,
                           qdev_get_gpio_in(cpu, inputs[i]));
    }
    return gic;
}

static void rk3539_create_hdmi(DeviceState *gic)
{
    static const unsigned spis[] = { 162, 163, 164, 165, 144 };
    SysBusDevice *hdmi = SYS_BUS_DEVICE(qdev_new(TYPE_RK3588_HDMI));

    sysbus_realize_and_unref(hdmi, &error_fatal);
    sysbus_mmio_map(hdmi, 0, 0xfdb00000);
    for (size_t i = 0; i < ARRAY_SIZE(spis); i++) {
        sysbus_connect_irq(hdmi, i, qdev_get_gpio_in(gic, spis[i]));
    }
}

static void rk3539_create_vop(DeviceState *gic)
{
    DeviceState *dev = qdev_new(TYPE_RK3588_VOP2);
    SysBusDevice *vop = SYS_BUS_DEVICE(dev);
    RkIommuState *iommu = rk3588_create_iommu_window(0xfdbe7e00, 0x100);

    qdev_prop_set_bit(dev, "rk3538", true);
    sysbus_realize_and_unref(vop, &error_fatal);
    sysbus_mmio_map(vop, 0, 0xfdbe0000);
    sysbus_connect_irq(vop, 0, qdev_get_gpio_in(gic, 160));
    create_unimplemented_device("rk3539.vop-post", 0xfdbe6400, 0x900);
    rk3539_display_init(RK3588_VOP2(dev), iommu);
}

static void rk3539_init(MachineState *ms)
{
    static const struct { hwaddr base; unsigned spi; } sd_hosts[] = {
        { 0xfdd00000, 184 }, { 0xfdd10000, 183 }, { 0xfde00000, 182 },
    };
    Object *cpu = object_new(ms->cpu_type);
    MemoryRegion *sysmem = get_system_memory();
    MemoryRegion *sram = g_new0(MemoryRegion, 1);
    MemoryRegion *pmu_sram = g_new0(MemoryRegion, 1);
    MemoryRegion *idle = g_new0(MemoryRegion, 1);
    MemoryRegion *gate = g_new0(MemoryRegion, 1);
    RK3539Boot *boot = g_new0(RK3539Boot, 1);
    BlockBackend *emmc = blk_by_name("emmc");
    DeviceState *uart, *sfc, *gic, *timer, *i2c, *otp;
    SysBusDevice *ehci, *ohci;
    DeviceState *rkce;
    RK3539Regs *ddr_ctl = NULL;
    uint32_t *ddr_grf = NULL;
    uint8_t *idle_code;

    if (ms->ram_size != RK3539_RAM_SIZE) {
        error_report("rk3539: synthetic DDR probing requires 1 GiB of RAM");
        exit(1);
    }
    memory_region_add_subregion(sysmem, 0, ms->ram);
    /* High address bits wrap at the synthetic rank during size probing. */
    for (hwaddr addr = ms->ram_size; addr < 0xfc000000; addr += ms->ram_size) {
        MemoryRegion *alias = g_new0(MemoryRegion, 1);
        memory_region_init_alias(alias, OBJECT(ms), "rk3539.dram-wrap", ms->ram,
                                 0, MIN(ms->ram_size, 0xfc000000 - addr));
        memory_region_add_subregion_overlap(sysmem, addr, alias, -1);
    }
    memory_region_init_ram(sram, NULL, "rk3539.sram",
                           RK3539_SRAM_END - RK3539_SRAM_BASE, &error_fatal);
    memory_region_add_subregion(sysmem, RK3539_SRAM_BASE, sram);
    /* BL31's second load segment (.text_pmusram). */
    memory_region_init_ram(pmu_sram, NULL, "rk3539.pmu-sram", 8 * KiB,
                           &error_fatal);
    memory_region_add_subregion(sysmem, 0xfaff0000, pmu_sram);
    /* Synthetic 32 KiB bootrom window: the boot-return code at zero, then a
     * self-identifying address pattern the USB dump test can verify. */
    memory_region_init_rom(idle, NULL, "rk3539.boot-return", 0x8000,
                           &error_fatal);
    idle_code = memory_region_get_ram_ptr(idle);
    /* Stage SPL only after DDR succeeds; use the same provisional ABI. */
    stl_le_p(idle_code + 0x00, 0x35000100); /* cbnz w0, idle */
    stl_le_p(idle_code + 0x04, 0xb0000002); /* adrp x2, boot_gate */
    stl_le_p(idle_code + 0x08, 0xb9000040); /* str w0, [x2] */
    stl_le_p(idle_code + 0x0c, 0xb9400042); /* ldr w2, [x2] */
    stl_le_p(idle_code + 0x10, 0xb4000082); /* cbz x2, idle */
    stl_le_p(idle_code + 0x14, 0xd2bf5fa0); /* mov x0, #0xfafd0000 */
    stl_le_p(idle_code + 0x18, 0xd2800101); /* mov x1, #8 */
    stl_le_p(idle_code + 0x1c, 0xd61f0040); /* br x2 */
    stl_le_p(idle_code + 0x20, 0xd503207f); /* idle: wfi */
    stl_le_p(idle_code + 0x24, 0x17ffffff); /* b idle */
    for (unsigned off = 0x28; off < 0x8000; off += 4) {
        stl_le_p(idle_code + off, RK3539_BOOT_IDLE + off);
    }
    memory_region_add_subregion(sysmem, RK3539_BOOT_IDLE, idle);
    memory_region_init_io(gate, OBJECT(ms), &rk3539_boot_gate_ops, boot,
                          "rk3539.boot-gate", 4);
    memory_region_add_subregion_overlap(sysmem, RK3539_BOOT_GATE, gate, 1);

    /* Cortex-A55 advertises AArch32 debug, but QEMU leaves DBGDIDR absent.
     * Match its six breakpoints and four watchpoints (ID_AA64DFR0_EL1).
     */
    if (object_dynamic_cast(cpu, ARM_CPU_TYPE_NAME("cortex-a55"))) {
        ARM_CPU(cpu)->isar.dbgdidr = 0x3516d000;
    }
    object_property_set_bool(cpu, "has_el3", true, &error_fatal);
    object_property_set_int(cpu, "cntfrq", 24000000, &error_fatal);
    qdev_realize(DEVICE(cpu), NULL, &error_fatal);
    gic = rk3539_create_gic(DEVICE(cpu));
    object_unref(cpu);

    uart = qdev_new(TYPE_DW_APB_UART);
    if (serial_hd(0)) {
        qdev_prop_set_chr(uart, "chardev", serial_hd(0));
    }
    sysbus_realize_and_unref(SYS_BUS_DEVICE(uart), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(uart), 0, RK3539_UART_BASE);
    sysbus_connect_irq(SYS_BUS_DEVICE(uart), 0, qdev_get_gpio_in(gic, 54));

    /* The EVB enables UART2 as well as the UART0 debug console. */
    uart = qdev_new(TYPE_DW_APB_UART);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(uart), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(uart), 0, 0xfe060000);
    sysbus_connect_irq(SYS_BUS_DEVICE(uart), 0, qdev_get_gpio_in(gic, 56));

    /* EVB timer has the same rk3288 register layout as the RK3588 timer. */
    timer = qdev_new(TYPE_RK3588_TIMER);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(timer), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(timer), 0, 0xfce00000);
    sysbus_connect_irq(SYS_BUS_DEVICE(timer), 0, qdev_get_gpio_in(gic, 67));

    /* EVB I2C2, with no external devices attached. */
    i2c = qdev_new(TYPE_RK3588_I2C);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(i2c), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(i2c), 0, 0xfe010000);
    sysbus_connect_irq(SYS_BUS_DEVICE(i2c), 0, qdev_get_gpio_in(gic, 50));

    /* BSP debug probes read EDDEVID; no external debug features are modeled. */
    create_unimplemented_device("rk3539.cpu-debug", 0xfc204000, 0x4000);
    create_unimplemented_device("rk3539.cspmu", 0xfc20c000, 0x4000);
    create_unimplemented_device("rk3539.tsadc", 0xfdd90000, 0x400);
    create_unimplemented_device("rk3539.acodec", 0xfdb90000, 0x1000);
    rk3539_create_hdmi(gic);
    create_unimplemented_device("rk3539.hdmi-earc", 0xfdc80000, 0x10000);
    rk3539_create_vop(gic);
    create_unimplemented_device("rk3539.tve", 0xfdbf0000, 0x4000);
    create_unimplemented_device("rk3539.vdac", 0xfdbb0000, 0x300);
    create_unimplemented_device("rk3539.pwm0", 0xfca00000, 0x1000);
    create_unimplemented_device("rk3539.pwm2", 0xfca20000, 0x1000);
    create_unimplemented_device("rk3539.pwm3", 0xfca30000, 0x1000);
    create_unimplemented_device("rk3539.rkdma", 0xfdfd0000, 0x2000);
    /* No hardware entropy: never report data ready. */
    create_unimplemented_device("rk3539.rng", 0xfd900000, 0x200);
    create_unimplemented_device("rk3539.crypto", 0xfd910000, 0x2000);
    rkce = sysbus_create_simple("rk3539-rkce", 0xfd940000, NULL);
    if (object_property_get_bool(OBJECT(rkce), "synthetic-keylad", &error_fatal)) {
        sysbus_mmio_map(SYS_BUS_DEVICE(rkce), 1, 0xfd930000);
        sysbus_mmio_map(SYS_BUS_DEVICE(rkce), 2, 0xfd980000);
    }
    sysbus_create_simple("rk3539-rng", 0xfd920000, NULL);
    sysbus_create_simple("rk3539-saradc", 0xfdda0000, qdev_get_gpio_in(gic, 195));
    create_unimplemented_device("rk3539.pdm", 0xfdf70000, 0x1000);
    create_unimplemented_device("rk3539.sai", 0xfdb30000, 0x1000);
    create_unimplemented_device("rk3539.sai", 0xfdb40000, 0x1000);
    create_unimplemented_device("rk3539.sai", 0xfdd20000, 0x1000);
    create_unimplemented_device("rk3539.sai", 0xfdf30000, 0x1000);
    create_unimplemented_device("rk3539.spdif-rx", 0xfdb20000, 0x1000);
    create_unimplemented_device("rk3539.spdif-tx", 0xfdf50000, 0x1000);
    create_unimplemented_device("rk3539.mac", 0xfdb50000, 0x10000);
    create_unimplemented_device("rk3539.gmac", 0xfdd80000, 0x10000);
    rk3588_create_iommu_window(0xfd800800, 0x40);
    rk3588_create_iommu_window(0xfd810f00, 0x100);
    rk3588_create_iommu_window(0xfd820f00, 0xc8);
    rk3588_create_iommu_window(0xfd830800, 0x100);
    rk3588_create_iommu_window(0xfda10a00, 0x100);
    create_unimplemented_device("rk3539.rga", 0xfd810000, 0xf00);
    create_unimplemented_device("rk3539.vdpu", 0xfd800400, 0x400);
    create_unimplemented_device("rk3539.jpegd", 0xfd820000, 0x400);
    create_unimplemented_device("rk3539.iep", 0xfd830000, 0x700);
    create_unimplemented_device("rk3539.vdpp", 0xfd831000, 0x500);
    create_unimplemented_device("rk3539.vdpp-coeff", 0xfd832800, 0x50);
    create_unimplemented_device("rk3539.rkvdec", 0xfda10000, 0x700);
    /* Shares the experimental device-mode core with RK3588.  The stick's
     * DT assigns SPI 201 and permits high-speed operation only. */
    rk_dwc3_create_otg(sysmem, 0xfc000000, 0x100000,
                       qdev_get_gpio_in(gic, 201));
    if (rk3539_dwc3_test_host) {
        DeviceState *peer = qdev_new("sysbus-xhci");

        peer->id = g_strdup("rk3539-test-usb");
        qdev_prop_set_uint32(peer, "p2", 1);
        qdev_prop_set_uint32(peer, "p3", 0);
        qdev_prop_set_uint32(peer, "intrs", 1);
        qdev_prop_set_uint32(peer, "slots", 32);
        sysbus_realize_and_unref(SYS_BUS_DEVICE(peer), &error_fatal);
        /* Test harness peer, not a guest SoC device.  Keep it outside the
         * stick's 32-bit MMIO and the GPU window at 0xfb000000. */
        sysbus_mmio_map(SYS_BUS_DEVICE(peer), 0, 0x200000000ULL);
    }
    if (rk3539_usbip_server) {
        DeviceState *usbip = qdev_new("rk-usbip-bridge");

        usbip->id = g_strdup("rk3539-usbip");
        sysbus_realize_and_unref(SYS_BUS_DEVICE(usbip), &error_fatal);
    }
    ehci = SYS_BUS_DEVICE(qdev_new("platform-ehci-usb"));
    ohci = SYS_BUS_DEVICE(qdev_new("sysbus-ohci"));
    sysbus_realize_and_unref(ehci, &error_fatal);
    sysbus_mmio_map(ehci, 0, 0xfc100000);
    sysbus_connect_irq(ehci, 0, qdev_get_gpio_in(gic, 191));
    sysbus_realize_and_unref(ohci, &error_fatal);
    sysbus_mmio_map(ohci, 0, 0xfc180000);
    sysbus_connect_irq(ohci, 0, qdev_get_gpio_in(gic, 192));

    /* Early DDR firmware probes and pinmux writes, before training. */
    for (unsigned i = 0; i < 7; i++) {
        create_unimplemented_device("rk3539.gpio-bank",
                                    RK3539_GPIO_FIRST + i * RK3539_GPIO_STRIDE,
                                    0x200);
    }
    create_unimplemented_device("rk3539.ddr-early", 0xfd740000, 4 * KiB);
    create_unimplemented_device("rk3539.ddr-early-grf", 0xfdfb0000, 4 * KiB);
    /* The architectural counter already runs; accept firmware timer setup. */
    create_unimplemented_device("rk3539.counter-setup", 0xfd9b0000, 0x1000);
    create_unimplemented_device("rk3539.ns-counter-setup", 0xfdc10000, 0x1000);
    otp = qdev_new("rk3539-otp");
    qdev_prop_set_bit(otp, "secure-only", true);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(otp), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(otp), 0, 0xfd9c0000);
    sysbus_create_simple("rk3539-otp", RK3539_OTP, NULL);

    for (size_t i = 0; i < ARRAY_SIZE(rk3539_windows); i++) {
        RK3539Regs *s = &boot->windows[i];
        unsigned size = rk3539_windows[i].size;

        s->base = rk3539_windows[i].base;
        s->regs = g_new0(uint32_t, size / 4);
        memory_region_init_io(&s->iomem, OBJECT(ms),
                              s->base == 0xfde30000 ? &rk3539_empty_nand_ops :
                              &rk3539_regs_ops, s,
                              rk3539_windows[i].name, size);
        memory_region_add_subregion(sysmem, s->base, &s->iomem);
        if (s->base == RK3539_DDR_CTL) {
            ddr_ctl = s;
        } else if (s->base == RK3539_DDR_GRF) {
            ddr_grf = s->regs;
        }
    }
    ddr_ctl->ddr_grf = ddr_grf;

    if (emmc) {
        rk3539_load_idb(boot, emmc);
    }
    rk35xx_create_emmc(0xfde10000, gic, 185, emmc);
    for (size_t i = 0; i < ARRAY_SIZE(sd_hosts); i++) {
        SysBusDevice *host = SYS_BUS_DEVICE(qdev_new(TYPE_RK3588_DWMSHC));

        sysbus_realize_and_unref(host, &error_fatal);
        sysbus_mmio_map(host, 0, sd_hosts[i].base);
        sysbus_connect_irq(host, 0, qdev_get_gpio_in(gic, sd_hosts[i].spi));
    }
    /* SPL probes for SPI flash even when booting from eMMC; leave it empty. */
    sfc = qdev_new(TYPE_RK3588_SFC);
    sysbus_realize_and_unref(SYS_BUS_DEVICE(sfc), &error_fatal);
    sysbus_mmio_map(SYS_BUS_DEVICE(sfc), 0, 0xfde20000);
    qemu_register_reset(rk3539_boot_reset, boot);
}

static void rk3539_machine_init(MachineClass *mc)
{
    ObjectClass *oc = OBJECT_CLASS(mc);

    mc->desc = "Rockchip RK3539 (experimental eMMC DDR boot)";
    mc->init = rk3539_init;
    mc->default_cpu_type = ARM_CPU_TYPE_NAME("cortex-a55");
    mc->max_cpus = 1;
    mc->default_ram_size = GiB;
    mc->default_ram_id = "rk3539.ram";
    mc->no_floppy = true;
    mc->no_cdrom = true;
    mc->no_parallel = true;
    object_class_property_add(oc, "dwc3-test-host", "bool",
                              rk3539_get_dwc3_test_host,
                              rk3539_set_dwc3_test_host, NULL, NULL);
    object_class_property_set_description(oc, "dwc3-test-host",
        "Create a synthetic xHCI peer for DWC3 gadget testing");
    object_class_property_add(oc, "usbip-server", "bool",
                              rk3539_get_usbip_server,
                              rk3539_set_usbip_server, NULL, NULL);
    object_class_property_set_description(oc, "usbip-server",
        "Create a USB/IP server bridge exporting the OTG gadget "
        "(bus rk3539-usbip.0, 127.0.0.1:3240)");
}
DEFINE_MACHINE("rk3539", rk3539_machine_init)
