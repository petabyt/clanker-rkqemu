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
    --disable USE_PREBOOT --disable UNIT_TEST --set-val BOOTDELAY -1

# QEMU virt's cached low-memory map does not describe RK3539.
python3 - "$tmp/src/board/emulation/qemu-arm/qemu-arm.c" <<'PY'
from pathlib import Path
import sys
p = Path(sys.argv[1])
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
PY

make -s -C "$tmp/src" O="$tmp/out" CROSS_COMPILE="$cross" olddefconfig
make -s -C "$tmp/src" O="$tmp/out" CROSS_COMPILE="$cross" \
    EXT_DTB="$tmp/out/rk3539.dtb" -j"${JOBS:-8}" u-boot.bin
mkdir -p "$root/build/rk3539"
cp "$tmp/out/u-boot.bin" "$tmp/out/rk3539.dtb" "$tmp/out/u-boot" "$root/build/rk3539/"
printf 'Built RK3539 BL33 from U-Boot %s\n' "$(git -C "$src" rev-parse HEAD)"
