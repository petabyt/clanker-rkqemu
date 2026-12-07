# RK3539: execute the RK3538 DDR blob from eMMC in QEMU

## TV stick: duplicate early boot blocks

The physical stick's `tv_rk3539_stick_dump.bin` contains two identical
512 KiB regions beginning with `RKNS`, at sector 0x40 (64, byte offset
0x8000) and sector 0x440 (1088, byte offset 0x88000), respectively. Both
regions have SHA-256
`79efb846b6320b886f316367568defe9c174221646b279891986f20252b58b31`.
The separate U-Boot FIT begins at sector 0x4000 (byte offset 0x800000).
Sectors here are 512 bytes. The original `android_boot.txt` reports IDB
address 0x40 and SPL loading the FIT from sector 0x4000.

The user reported that `xrock flash erase 0 1000` left the stick booting
U-Boot; that range covers the first header but not the second or the FIT.
After the user erased the sectors containing both headers, the stick no
longer booted. This supports redundant early boot copies; the post-erase
IDB selection and physical recovery were not independently verified here.
SPI NOR selection via `rkdeveloptool cs 9` returned storage unavailable;
the original SPL log also reported unrecognized all-zero SPI IDs, neither
of which alone proves that no SPI chip exists.

## Experimental DWC3 device-mode model

The RK3539 machine maps the shared RK3588 experimental DWC3 gadget model at
`0xfc000000`, with SPI 201 from the stick DT. Its register, event-ring DMA,
endpoint-command and IRQ behavior passes
`python3 scripts/test-rk-dwc3-idle.py build/qemu/qemu-system-aarch64 rk3539`.
`python3 scripts/test-rk-dwc3-control.py build/qemu/qemu-system-aarch64 rk3539`
also passes host-driven SET_ADDRESS, descriptors, configuration, control OUT,
bulk IN/OUT, short packets and stall. That test uses the opt-in
`dwc3-test-host=on` synthetic external xHCI peer at `0xfb000000`, not a
physical RK3539 host controller. The existing RK3588 variants also pass.
The device-mode core is the same experimental model as RK3588; this is not
yet an RK3539 Maskrom USB boot. The synthetic eMMC ROM has no inherited USB
session, and physical RK3539 ROM addresses and configuration remain
unverified. An executing guest receiver, full DWC3 host mode and stock
Android driver operation on RK3539 have not been tested.

Use the unmodified `rk3538_ddr_1184MHz_v1.03.bin` named in rkbin's
[`RK3538MINIALL.ini`](https://github.com/rockchip-linux/rkbin/blob/master/RKBOOT/RK3538MINIALL.ini).
The firmware is not distributed here. Run the milestone test with:

```sh
make test-rk3539-emmc RK3538_DDR=/path/to/rk3538_ddr_1184MHz_v1.03.bin
```

Set `RK3539_MKIMAGE=/path/to/mkimage` if the tool isn't built in
`experiments/u-boot/tools/`. The build pins the blob hash, uses `mkimage -n
rk3568 -T rksd` for the v2 header, and verifies that the first payload has
not been changed. It places the ID block at LBA 64 of `build/rk3539/emmc.img`.

The `rk3539` machine reads the first ID block payload from the named eMMC
backend and enters it in EL3 at `0xfafd1000`. QEMU substitutes for BootROM;
this is a raw eMMC user-area layout, not an emulated eMMC controller or a
claim that hardware uses the same boot convention. The test attaches only
the disk in snapshot mode (no `-bios` or `-device loader`). It requires the final
`out` marker and checks `x0 == 0` at the BootROM return address using QEMU's
CPU trace. Expected output:

```text
DDR 44195ae297 huan.he 26/01/21-11:14:05,fwver: v1.03
ddrconf 9
BW=32 Col=12 Bk=8 CS0 Row=14/13 CS=1 Size=1536MB
change to: 1056MHz(final freq)
out
RK3539 BootROM return: x0=0
PASS: RK3539 DDR blob returned success from eMMC; blank eMMC rejected
```

`src/rk3539.c` uses bounded register windows for the empty OTP, DDR
controller and PHY. SWCTL/DFI and mode-register commands acknowledge
immediately, and the PHY reports completion for the enabled data lanes of
one rank. Timing and calibration results are synthetic. The physical
address space wraps at the backed 1 GiB during firmware sizing; the
blob's geometry heuristic reports 1536 MB; the DDR-only test leaves that
report unchanged.

## Vendor SPL handoff

```sh
make test-rk3539-spl \
    RK3538_DDR=/path/to/rk3538_ddr_1184MHz_v1.03.bin \
    RK3538_SPL=/path/to/rk3538_spl_v1.02.bin
```

The unmodified vendor SPL is the second ID block entry in
`build/rk3539/emmc-spl.img`. After a successful DDR return, the BootROM
substitute changes the DDR_MEM tag to one bank of 1 GiB, recomputes its
checksum, and dispatches SPL at `0x03d00000` as listed in rkbin. The test
checks that the CPU reaches that address after DDR returns and that SPL
prints its board-init and RK3538 EVB model banners. GDB at SPL entry also
confirmed the bank size and checksum.

## SPL disk reads and FIT dispatch

Run `make test-rk3539-fit` with the same two firmware inputs. The image
builder puts the FIT in a GPT partition named `uboot` at LBA `0x4000`.
SPL uses the emulated DWCMSHC at `0xfde10000` to read the GPT and FIT,
checks the probe's SHA-256, and jumps to it. The backing image is not
written; the QEMU card is attached through a temporary snapshot.

The FIT smoke payload is a UART probe, not TF-A.

## TF-A handoff to BL33

```sh
make test-rk3539-atf \
    RK3538_DDR=/path/to/rk3538_ddr_1184MHz_v1.03.bin \
    RK3538_SPL=/path/to/rk3538_spl_v1.02.bin \
    RK3538_BL31=/path/to/rk3538_bl31_v1.04.elf
```

This uses both load segments from vendor BL31, a raw BL33 probe linked to
run at `0x200000`, and the control DTB embedded in the pinned vendor SPL.
The packer aligns BL33 so SPL can read the appended DTB. QEMU provides
the GICv2 at `0xfdf11000`/`0xfdf12000`, PMU SRAM at `0xfaff0000`, and
reports the absent secondary cores as powered down. The smoke test checks
the BL31 banner, QEMU's EL3-to-EL2 return at `0x200000`, and UART output
from the BL33 probe. OP-TEE is not included.

## U-Boot serial prompt

Run `make test-rk3539-uboot` with the same three firmware inputs. The
test builds a QEMU-specific U-Boot from `experiments/u-boot` at its
committed `HEAD` (override with `RK3539_UBOOT_SRC`) and replaces the BL33
probe in the FIT. It boots `build/rk3539/emmc-uboot.img` without a direct
loader, checks that U-Boot sees 1 GiB of DRAM, then sends
`echo RK3539_UBOOT_OK` at the serial prompt and verifies the reply.

## Linux and BusyBox from the same eMMC image

Run `make test-rk3539-linux` with the same firmware inputs. The build uses
`linux/linux-7.2.9/arch/arm64/boot/Image` and
`experiments/initramfs/initramfs.cpio.gz` by default. Override these with
`RK3539_KERNEL` (an uncompressed ARM64 `Image`) and `RK3539_INITRAMFS`
(an initramfs with an ARM64 BusyBox and `/dev/console`).

The 128 MiB image at `build/rk3539/emmc-linux.img` has the firmware FIT in
the `uboot` GPT partition and a second FIT (kernel, DTB, and initramfs) in
the `linux` GPT partition. U-Boot reads the latter using the emulated
DWCMSHC controller. Nothing is injected with QEMU's direct kernel loader.

To boot it manually, run:

```sh
build/qemu/qemu-system-aarch64 -M rk3539 -nographic -monitor none \
    -drive if=none,id=emmc,format=raw,snapshot=on,file=build/rk3539/emmc-linux.img
```

At the U-Boot prompt:

```text
mmc dev 0 && part start mmc 0 linux linux_lba && part size mmc 0 linux linux_blocks && mmc read 0x10000000 ${linux_lba} ${linux_blocks}
setenv bootargs console=ttyS0,115200 earlycon rdinit=/bin/busybox -- sh
bootm 0x10000000
```

BusyBox runs as PID 1, bypassing the RK3588-specific initramfs demo. The
serial shell supports input (`/bin/busybox uname -m` reports `aarch64`),
but does not have job control. Linux uses the initramfs as its root; the
eMMC driver is enabled in U-Boot, not in the guest's DTB for Linux.
Exit QEMU with `Ctrl-a x`.

## Rockchip BSP and RK3539 EVB1 DDR4

The generic test above is not an EVB boot. Use Rockchip's `develop-6.12`
kernel at `470f9dccbdc42e7b8a824d0a5c5640a10e9457d2`, which contains
`arch/arm64/boot/dts/rockchip/rk3539-evb1-ddr4-v10.dts`.
The kernel build needs the usual Linux host tools, including `bc`, and an
AArch64 cross compiler.

```sh
git clone --branch develop-6.12 https://github.com/rockchip-linux/kernel.git linux/rockchip-linux
git -C linux/rockchip-linux checkout --detach 470f9dccbdc42e7b8a824d0a5c5640a10e9457d2
make -j12 test-rk3539-evb \
    RK3538_DDR=/path/to/rk3538_ddr_1184MHz_v1.03.bin \
    RK3538_SPL=/path/to/rk3538_spl_v1.02.bin \
    RK3538_BL31=/path/to/rk3538_bl31_v1.04.elf
```

This target builds Rockchip's `rockchip_linux_defconfig` and packs the vendor
EVB DTB and kernel into `build/rk3539/emmc-evb.img`. U-Boot still uses the
small QEMU control DTB internally; the kernel gets the EVB DTB from the Linux
FIT. U-Boot adds the BL31 runtime memory reservation at handoff; the DTB
in the FIT is unchanged. The test requires the EVB model string from Linux
and checks an interactive shell on the vendor `ttyFIQ0` console.

The QEMU map follows the EVB DTB for UART0 (SPI 54) and the Rockchip timer
at `0xfce00000` (SPI 67), which reuses the RK3588 timer model.
The boot uses `maxcpus=1 cpuidle.off=1` because secondary-core bring-up
and PSCI idle are not emulated. Linux enumerates the emulated eMMC and
both GPT partitions, but BusyBox still runs from the initramfs. Several
peripheral windows only prevent aborts during probe; successful boot does
not imply that graphics, audio, networking, or accelerators work.

### Persistent eMMC root filesystem

Run the same build command above with `test-rk3539-rootfs` in place of
`test-rk3539-evb`. This also needs `mke2fs` (e2fsprogs) and a static AArch64
BusyBox (`RK3539_BUSYBOX`, default `experiments/initramfs/rootfs/bin/busybox`).

The build creates `build/rk3539/emmc-rootfs.img`. Its third GPT partition
contains a 64 MiB ext4 filesystem. U-Boot resolves that partition's UUID and
autoboots the vendor kernel without an initramfs. Linux mounts the partition
by `PARTUUID` and starts `/sbin/init` on `ttyFIQ0`. The test writes and syncs
a fresh marker, cold-starts QEMU again with the same writable copy, and checks
the marker and root mount. It does not modify the original image.

To try it manually, use a writable copy (omit `snapshot=on` if you want to keep
changes across QEMU exits):

```sh
cp --sparse=always build/rk3539/emmc-rootfs.img /tmp/opencode/rk3539-rootfs.img
build/qemu/qemu-system-aarch64 -M rk3539 -nographic -monitor none \
    -drive if=none,id=emmc,format=raw,file=/tmp/opencode/rk3539-rootfs.img
```

### Native VOP2 / HDMI test

Use `test-rk3539-hdmi` in place of `test-rk3539-evb` in the build command
above. In addition to the rootfs tools, the test needs `debugfs`, DRM UAPI
headers (e.g. `libdrm-dev`), and a static AArch64 libc for the KMS probe.
Override `RK3539_KMS_CFLAGS` if the headers or cross sysroot are elsewhere.

The test installs the probe in a scratch copy of the eMMC image. It modesets
the native HDMI output to 1920×1080, flips between two fullscreen framebuffers,
and validates the `hdmi` QMP screenshots. Only one unscaled linear XRGB8888
primary plane at fixed 60 Hz is covered; HDMI audio, hotplug transitions,
overlays and desktop acceleration are not covered.
