# RK3539: execute the RK3538 DDR blob from eMMC in QEMU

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
from the BL33 probe. OP-TEE is not included. U-Boot proper and Linux are
not yet tested.
