#!/bin/sh
# Build a minimal QEMU-specific BL33 without modifying the U-Boot checkout.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
src=${RK3539_UBOOT_SRC:-$root/experiments/u-boot}
tmp=$(mktemp -d "${TMPDIR:-/tmp/opencode}/rk3539-uboot.XXXXXXXX")
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
mkdir "$tmp/src" "$tmp/out"
git -C "$src" archive HEAD | tar -x -C "$tmp/src"
cross=${CROSS_COMPILE:-aarch64-linux-gnu-}
dtc -I dts -O dtb -o "$tmp/out/rk3539.dtb" "$root/scripts/rk3539-uboot.dts"
make -s -C "$tmp/src" O="$tmp/out" CROSS_COMPILE="$cross" qemu_arm64_defconfig
"$tmp/src/scripts/config" --file "$tmp/out/.config" \
    --set-val TEXT_BASE 0x200000 --set-val CUSTOM_SYS_INIT_SP_ADDR 0x3000000 \
    --set-val SYS_LOAD_ADDR 0x4000000 --set-val BAUDRATE 115200 \
    --disable OF_SEPARATE --enable OF_EMBED --disable OF_BOARD --disable OF_HAS_PRIOR_STAGE \
    --disable DEBUG_UART --enable SYS_NS16550 \
    --disable SYS_EARLY_PCI_INIT --disable PCI --disable USB --disable NET \
    --disable SCSI --disable NVME --disable MTD --disable DM_MTD \
    --disable CFI_FLASH --disable SYS_FLASH_CFI --disable ENV_IS_IN_FLASH \
    --enable ENV_IS_NOWHERE --disable VIDEO --disable DM_RNG --disable DM_RTC \
    --disable EFI_LOADER --disable SMBIOS --disable TPM --disable BOOTSTD \
    --disable BLOBLIST --disable VIRTIO --disable PRE_CONSOLE_BUFFER \
    --enable CLK --enable MMC --enable DM_MMC --enable MMC_SDHCI \
    --enable MMC_SDHCI_SNPS --enable MMC_SDHCI_SDMA --enable CMD_MMC \
    --enable EFI_PARTITION --enable CMD_PART --enable CMD_BOOTM \
    --disable USE_PREBOOT --disable UNIT_TEST --set-val BOOTDELAY -1

out=$root/build/rk3539
case ${1:-} in
    '') ;;
    --android32)
        out=$out/android32
        "$tmp/src/scripts/config" --file "$tmp/out/.config" --enable ARMV8_SWITCH_TO_EL1
        ;;
    --rootfs)
        out=$out/rootfs
        bootcmd='mmc dev 0 && part uuid mmc 0:3 rootuuid && part start mmc 0 linux linux_lba && part size mmc 0 linux linux_blocks && mmc read 0x10000000 ${linux_lba} ${linux_blocks} && setenv bootargs console=ttyFIQ0,1500000 earlycon=uart8250,mmio32,0xfdc50000 maxcpus=1 cpuidle.off=1 root=PARTUUID=${rootuuid} rootwait rootfstype=ext4 rw && bootm 0x10000000'
        "$tmp/src/scripts/config" --file "$tmp/out/.config" \
            --set-val BOOTDELAY 2 --enable USE_BOOTCOMMAND --undefine BOOTCOMMAND
        # scripts/config's sed replacement treats '&' as a backreference.
        printf 'CONFIG_BOOTCOMMAND="%s"\n' "$bootcmd" >> "$tmp/out/.config"
        ;;
    --ram-fit|--ram-arm32)
        # QEMU diagnostic only: never enumerate storage or fall back to it.
        out=${RK3539_UBOOT_OUT:-$out/ram-fit}
        # Reserve the qtest xHCI rings in U-Boot's own control tree too.
        sed '/\/dts-v1\/;/a /memreserve/ 0x20000000 0x100000;\n/memreserve/ 0x710000 0x2000;' \
            "$root/scripts/rk3539-uboot.dts" > "$tmp/out/ram-fit.dts"
        dtc -I dts -O dtb -o "$tmp/out/rk3539.dtb" "$tmp/out/ram-fit.dts"
        mem_limit=${RK3539_RAM_LIMIT_MB:-1008}
        case $mem_limit in ''|*[!0-9]*) echo 'Invalid RK3539_RAM_LIMIT_MB' >&2; exit 2;; esac
        bootargs=${RK3539_BOOTARGS:-"rdinit=/init initramfs_async=0 maxcpus=1 cpuidle.off=1 clk_ignore_unused earlycon=uart8250,mmio32,0xfdc50000 console=ttyS0,115200 video=HDMI-A-1:3840x2160@30 mem=${mem_limit}M"}
        case $bootargs in *[!a-zA-Z0-9_=,:./@+\ -]*|'') echo 'Invalid RK3539_BOOTARGS' >&2; exit 2;; esac
        bootcmd="setenv bootargs $bootargs; bootm 0x10000000"
        "$tmp/src/scripts/config" --file "$tmp/out/.config" \
            --disable MMC --disable DM_MMC --disable CMD_MMC --disable CMD_PART \
            --set-val BOOTDELAY 0 --enable USE_BOOTCOMMAND --undefine BOOTCOMMAND
        if [ "$1" = --ram-arm32 ]; then
            "$tmp/src/scripts/config" --file "$tmp/out/.config" --enable ARMV8_SWITCH_TO_EL1 \
                --set-val BAUDRATE 1500000
            fdtput -t s "$tmp/out/rk3539.dtb" /chosen stdout-path 'serial0:1500000n8'
            initramfs_size=${RK3539_INITRAMFS_HEX_SIZE:?set RK3539_INITRAMFS_HEX_SIZE}
            case $initramfs_size in *[!0-9a-fA-F]*|'') echo 'Invalid initramfs size' >&2; exit 2;; esac
            bootcmd="setenv bootargs $bootargs; bootz 0x10000800 0x07000000:$initramfs_size 0x0a100000"
        fi
        printf 'CONFIG_BOOTCOMMAND="%s"\n' "$bootcmd" >> "$tmp/out/.config"
        ;;
    *) echo 'usage: build-rk3539-uboot.sh [--rootfs|--android32|--ram-fit|--ram-arm32]' >&2; exit 2 ;;
esac

# QEMU virt's cached low-memory map does not describe RK3539.
python3 - "$tmp/src" "${1:-}" <<'PY'
from pathlib import Path
import sys
src = Path(sys.argv[1])
if sys.argv[2] in ('--android32', '--ram-arm32'):
    # bootz uses an ARM zImage; without this flag the ARM64 boot path
    # interprets its first AArch32 instruction in AArch64 state.
    p = src / 'cmd/bootz.c'
    s = p.read_text()
    needle = '\timages.os.os = IH_OS_LINUX;'
    assert s.count(needle) == 1
    p.write_text(s.replace(needle, needle + '\n\timages.os.arch = IH_ARCH_ARM;'))
    # SCTLR_EL1 bit 20 is RES1 in AArch64 but UWXN in AArch32.  Leaving
    # it set makes the zImage decompressor's user-writable mappings XN.
    p = src / 'arch/arm/include/asm/macro.h'
    s = p.read_text()
    needle = '\t/* Return to AArch32 Supervisor mode from EL2 */'
    assert s.count(needle) == 1
    p.write_text(s.replace(needle, '''\tmrs\t\\tmp, sctlr_el1
\tbic\t\\tmp, \\tmp, #(1 << 20)
\tmsr\tsctlr_el1, \\tmp
\tisb

''' + needle))
p = src / 'board/emulation/qemu-arm/qemu-arm.c'
s = p.read_text()
start = s.index('static struct mm_region qemu_arm64_mem_map[] = {')
end = s.index('\n};', start)
p.write_text(s[:start] + '''static struct mm_region qemu_arm64_mem_map[] = {
	{ .virt = 0, .phys = 0, .size = SZ_1G,
	  .attrs = PTE_BLOCK_MEMTYPE(MT_NORMAL) | PTE_BLOCK_INNER_SHARE },
	{ .virt = SZ_1G, .phys = SZ_1G, .size = 3UL * SZ_1G,
	  .attrs = PTE_BLOCK_MEMTYPE(MT_DEVICE_NGNRNE) | PTE_BLOCK_NON_SHARE |
		   PTE_BLOCK_PXN | PTE_BLOCK_UXN },
	{ 0 },''' + s[end:])

# The stock EVB tree expects firmware to reserve BL31's runtime memory.
# Keep the input DTB stock and add the reservation at handoff.
p = src / 'arch/arm/lib/bootm-fdt.c'
s = p.read_text()
needle = '\tret = fdt_fixup_memory_banks(blob, start, size, CONFIG_NR_DRAM_BANKS);'
assert s.count(needle) == 1
p.write_text(s.replace(needle, '''	if (!fdt_node_check_compatible(blob, 0, "rockchip,rk3539-evb1-ddr4-v10")) {
		ret = fdt_add_mem_rsv(blob, 0x40000, 0x52000);
		if (ret)
			return ret;
	}
''' + needle))

# The emulated SDHCI core needs no TH1520-specific PHY programming.
p = src / 'drivers/mmc/snps_sdhci.c'
s = p.read_text()
s = s.replace('host->ops = &snps_sdhci_ops;',
              'if (!device_is_compatible(dev, "qemu,rk3539-dwcmshc"))\n'
              '\t\thost->ops = &snps_sdhci_ops;')
s = s.replace('{ .compatible = "thead,th1520-dwcmshc" }',
              '{ .compatible = "thead,th1520-dwcmshc" },\n'
              '\t{ .compatible = "qemu,rk3539-dwcmshc" },\n\t{ }')
p.write_text(s)
PY

make -s -C "$tmp/src" O="$tmp/out" CROSS_COMPILE="$cross" olddefconfig
make -s -C "$tmp/src" O="$tmp/out" CROSS_COMPILE="$cross" \
    EXT_DTB="$tmp/out/rk3539.dtb" -j"${JOBS:-8}" u-boot.bin
mkdir -p "$out"
cp "$tmp/out/u-boot.bin" "$tmp/out/rk3539.dtb" "$tmp/out/u-boot" "$out/"
printf 'Built RK3539 BL33 from U-Boot %s\n' "$(git -C "$src" rev-parse HEAD)"
